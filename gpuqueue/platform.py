"""Personal Markflow adapter. GPU requests require a queue start approval."""
import csv
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
import time
import uuid
from .core import HOME, atomic_json, read_json, now
from .control import unresolved_exception
from .feishu import FeishuAuthError, PlatformError, auth_error, command, verify_user
from .runner import parse_smi_telemetry, validate_telemetry
from .serverbox import FRESH_TTL_S, publish as publish_serverbox
from .resources import allocation_closure, gpu_work_pending, record_terminal, terminal_time

FORM = 'shrcn3qH6A3KPzzS07UzvgAUAkh'
TRUSTED_SENDER = 'cli_aa59fbf9c878dd0b'
RUNNER_FRESH_TTL = 45
RUNNER_HEARTBEAT_TTL = 90
PROBE_CLAIM_TIMEOUT = 180
PARALLEL_SAMPLE_WINDOW = 900
PARALLEL_MAX_GAP = 190
PARALLEL_IDLE_LOOKBACK = 330


def telemetry_is_fresh(resource):
    stamp = (resource.get('telemetry') or {}).get('at', 0)
    return stamp > 0 and -5 <= time.time()-stamp <= FRESH_TTL_S


def sustained_low_utilization(samples, current):
    # Only the latest continuous idle period counts toward parallel admission.
    recent = sorted((s for s in samples if -5 <= current-s['at'] < PARALLEL_SAMPLE_WINDOW),
                    key=lambda sample: sample['at'], reverse=True)
    if not recent:
        return False
    if any(current-s['at'] < PARALLEL_IDLE_LOOKBACK and s['utilization'] >= 30 for s in recent):
        return False
    latest = previous = recent[0]['at']
    for count, sample in enumerate(recent, 1):
        stamp = sample['at']
        if sample['utilization'] >= 30 or previous-stamp > PARALLEL_MAX_GAP:
            break
        if count >= 5 and latest-stamp >= 270:
            return True
        previous = stamp
    return False


def record_telemetry(resource, telemetry):
    stamp = telemetry['at']
    previous = (resource.get('telemetry') or {}).get('at', 0)
    if stamp > previous:
        resource['telemetry'] = telemetry
        samples = resource.setdefault('samples', [])
        samples.append({'at': stamp, 'utilization': max(g['utilization'] for g in telemetry['gpus'])})
        resource['samples'] = [sample for sample in samples if stamp-sample['at'] < PARALLEL_SAMPLE_WINDOW]
    resource['status'] = 'online'
    resource.pop('error', None)
    resource.pop('probe_invalid', None)
    if stamp >= resource.get('sample_requested_at', 0):
        resource.pop('sample_requested_at', None)
        resource.pop('monitor', None)
    if resource.get('probe_timeout'):
        resource['last_probe_timeout'] = resource.pop('probe_timeout')


def memory_mb(resources):
    # Manifests use decimal GB; nvidia-smi reports binary MiB.
    return (resources['memory_gb'] or 0) * 1_000_000_000 / (1024 * 1024)

def reserve_mb(gpu, parallel=False):
    # Serial tasks need a fixed driver/runtime reserve. The larger sharing
    # margin applies only when admitting another task onto an occupied GPU.
    return max(2048, gpu['total_mb'] * .1) if parallel else 2048

PROBE_SCRIPT = '''import subprocess,json,time,socket,sys
def query(fields,kind='gpu'):
 p=subprocess.run(['nvidia-smi','--query-'+kind+'='+fields,'--format=csv,noheader,nounits'],capture_output=True,text=True,timeout=20)
 if p.returncode:raise RuntimeError('nvidia-smi query failed')
 return p.stdout.strip()
try:
 gpus=query('index,uuid,name,memory.total,memory.used,utilization.gpu,temperature.gpu')
 at=time.time()
 apps=query('gpu_uuid,pid','compute-apps')
except subprocess.TimeoutExpired:
 print('GPUQ_PROBE_TIMEOUT=1',flush=True)
 sys.exit(124)
print('GPUQ_TELEMETRY='+json.dumps({'gpus':gpus,'apps':apps,'at':at,'host':socket.gethostname()}))
'''

def lane_of(task):
    return ((task.get('doc') or {}).get('resources') or {}).get('type')


def same_lane(resource, required):
    """A request of unrecorded type is treated as belonging to every lane."""
    return resource.get('type') in (None, required['type'])


class Markflow:
    def __init__(self, store, config):
        self.store, self.config = store, config
        self.home = Path(config.get('home', HOME))
        self.resources = store.metadata('resources') or {}
        self.auth_checked = 0
        self.auth = store.metadata('feishu_auth') or {}

    def run(self, argv, timeout=40, cwd=None):
        result = subprocess.run(argv, cwd=cwd or self.home, capture_output=True, text=True, timeout=timeout)
        return result

    def lark(self, args, timeout=45):
        try:
            result = self.run(command(self.config, [*args, '--as', 'user']), timeout=timeout)
            data = json.loads(result.stdout if result.returncode == 0 else result.stderr)
        except subprocess.TimeoutExpired:
            raise PlatformError('飞书请求超时，请核查原回执和网关网络') from None
        except (OSError, ValueError, TypeError):
            raise PlatformError('飞书 CLI 无法读取结果，请核查本人登录和网络') from None
        if not isinstance(data, dict):
            raise PlatformError('飞书 CLI 返回格式无效')
        if result.returncode != 0 or data.get('ok') is not True:
            raise auth_error(data.get('error') or {}) or PlatformError('飞书操作未成功，请核查服务和网络')
        if data.get('identity') != 'user':
            raise FeishuAuthError('wrong_identity')
        return data.get('data', {})

    def record_auth(self, error=None):
        self.auth_checked = time.monotonic()
        checked = now()
        self.auth = {
            'state': 'blocked' if error else 'ready',
            'code': error.code if error else None,
            'message': str(error) if error else None,
            'checked_at': checked,
            'last_success_at': self.auth.get('last_success_at') if error else checked,
        }
        self.store.metadata('feishu_auth', self.auth)

    def check_auth(self, *, force=False):
        blocked = self.auth.get('state') == 'blocked'
        if self.auth_checked and time.monotonic()-self.auth_checked < (30 if blocked else 15):
            if blocked:
                raise FeishuAuthError(self.auth['code'])
            if not force:
                return
        try:
            verify_user(self.config, self.run)
        except FeishuAuthError as error:
            self.record_auth(error)
            raise
        self.record_auth()

    def persist(self):
        for resource in self.resources.values():
            record_terminal(resource)
        self.store.metadata('resources', self.resources)

    @staticmethod
    def probe_timed_out(resource):
        # The error prefix recognizes timeout evidence written before this
        # policy existed. Unknown states and notification failures do not count.
        return resource.get('status') == 'unknown' and bool(
            resource.get('probe_timeout') or
            resource.get('error', '').startswith('GPU 检查超时'))

    def replacement_candidates(self, task):
        internal = task['internal']
        if not (self.store.metadata('resource_policy') or {}).get('replace_timed_out_gpu'):
            return []
        if not internal.get('approved_at') or internal.get('timeout_replacement') or internal.get('job_uuid') or internal.get('dispatch') in ['submitting', 'submitted', 'unknown']:
            return []
        return [r for r in self.resources.values() if self.probe_timed_out(r)
                and same_lane(r, task['doc']['resources'])
                and r.get('ownership') != 'unknown'
                and r.get('recorded_phase') not in ['submitting', 'submission_unknown']
                and (r.get('ready_message') or r.get('ready_notice_consumed') or r.get('telemetry'))]

    def discover(self):
        base = self.home / '.local/state/markflow-gpu-requests'
        for resource in self.resources.values():
            resource['ownership'] = 'unknown'
        for folder in sorted(base.iterdir() if base.exists() else []):
            try:
                request_id = str(uuid.UUID(folder.name))
                document = read_json(folder/'request.json', {})
                local = read_json(folder/'state.json', {})
                fields = document.get('fields', {})
                if not isinstance(fields, dict) or not isinstance(local, dict):
                    continue
                if (not fields or fields.get('服务器用户名') != self.config['username']
                        or fields.get('申请标识', request_id) != request_id
                        or local.get('request', request_id) != request_id):
                    if request_id in self.resources:
                        self.resources[request_id]['ownership_conflict'] = True
                    continue
                if local.get('state') in ['submitting', 'submission_unknown']:
                    receipt = read_json(folder/'receipt.json', {})
                    if receipt.get('record_id') or type(receipt.get('can_submit_again')) is bool or receipt.get('accepted') is True:
                        local.update(state='submitted', submitted_at=local.get('submitted_at') or now())
                        atomic_json(folder/'state.json', local)
                initial = 'pending' if local.get('state') in ['submitted', 'submitting', 'queued', 'submission_unknown'] else 'unknown'
                resource = self.resources.setdefault(request_id, {'id': request_id, 'status': initial, 'samples': []})
                resource.update(type=fields.get('资源类型'), gpus=fields.get('卡数'), purpose=fields.get('用途', '')[:180])
                if created_at := terminal_time(local.get('created_at'), time.time()):
                    resource['request_created_at'] = created_at
                resource['ownership'] = 'queue' if resource.get('owned_by_gpuq') is True else 'member'
                resource.pop('ownership_conflict', None)
                if local.get('state') in ['closed', 'failed', 'rejected', 'cancelled'] and resource['status'] != 'closed':
                    resource['status'] = 'closed' if local.get('state') == 'closed' else 'failed'
                    if resource['status'] == 'closed':
                        resource['closure'] = {'source': 'request_state', 'request': request_id}
                    record_terminal(resource, local.get('closed_recorded_at'), local.get('closed_recorded_utc'))
                # A submission receipt is historical, not evidence that a
                # previously online allocation is applying again after failure.
                resource['recorded_phase'] = local.get('state', 'unknown')
            except (ValueError, OSError):
                continue
        self.persist()

    def refresh_notice(self, resource):
        if resource['status'] in ['closed', 'failed'] or time.time() - resource.get('notice_checked', 0) < 60:
            return
        resource['notice_checked'] = time.time()
        data = self.lark(['im', '+messages-search', '--query', resource['id'], '--no-reactions'], timeout=8)
        messages = data.get('messages', [])
        terminal_evidence = []
        for message in reversed(messages):
            if message.get('sender', {}).get('id') != TRUSTED_SENDER or message.get('deleted'):
                continue
            content = message.get('content', '')
            if not isinstance(content, str) or resource['id'] not in content:
                continue
            if not re.search(r'申请[：:\s]+'+re.escape(resource['id'])+r'(?![\w-])', content):
                continue
            # The policy footer also contains "回收"; classify the title only.
            title = content.splitlines()[0].strip()
            if title.startswith('GPU已启动并通过成员权限与共享盘检查'):
                # Search returns historical notices on every poll. Once a ready
                # notice has been consumed, it cannot undo a failed/timed-out
                # probe and enqueue more work on an unresponsive allocation.
                if resource.get('ready_notice_consumed') or resource.get('ready_message'):
                    continue
                if resource['status'] not in ['online', 'closed', 'failed']:
                    resource['status'] = 'ready'
                resource['ready_message'] = message.get('message_id')
                resource['ready_notice_consumed'] = True
                # Observed, so never earlier than the instance really started.
                resource['ready_at'] = time.time()
                continue
            elif re.fullmatch(r'GPU\s*(?:(?:实例|资源)\s*)?已\s*(?:自动)?(?:回收|关闭|终止|销毁)[。！!]?', title):
                requests = re.findall(r'(?m)^[ \t]*申请[：: \t]+(\S+)[ \t]*\r?$', content)
                if set(requests) != {resource['id']}:
                    continue
                resource['status'] = 'closed'
                resource.setdefault('closure', {'source': 'feishu_notice', 'request': resource['id'],
                                                'message': message.get('message_id')})
            elif title.startswith('本次GPU申请失败') or re.match(r'^GPU.*(申请失败|启动失败|申请被拒)', title):
                if resource['status'] == 'closed':
                    continue
                resource['status'] = 'failed'
            else:
                continue
            # Only the authenticated, matching terminal notice can date this
            # transition. Feishu's numeric create_time is epoch milliseconds.
            stamp = message.get('update_time' if message.get('updated') else 'create_time')
            if type(stamp) in (int, float) or isinstance(stamp, str) and stamp.isdecimal():
                stamp = float(stamp) / 1000
            terminal_evidence.append(stamp)
        # Consider every matching terminal notice before falling back to the
        # observation time. A duplicate without a time must not mask evidence
        # later in this response; ready and unrelated notices cannot date it.
        record_terminal(resource, *terminal_evidence)

    def job_folder(self, request_id):
        return self.home/'.local/state/markflow-gpu'/request_id/'jobs'

    def submit_job(self, request_id, argv, cwd):
        result = self.run([self.config.get('mf_gpu', '/usr/local/bin/mf-gpu'), 'submit', '--cwd', str(cwd), request_id, '--', *argv])
        if result.returncode:
            raise PlatformError('GPU 任务提交结果不明，已停止自动重试')
        try:
            value = json.loads(result.stdout)
            uuid.UUID(value['job'])
        except (ValueError, KeyError):
            raise PlatformError('GPU 任务回执不完整，已停止自动重试')
        return value['job']

    def begin_task_sampling(self, task):
        """Bind sampling to each actual dispatch, including reused allocations."""
        internal = task['internal']
        if (not internal.get('approved_at') or internal.get('dispatch') != 'submitted'
                or not internal.get('job_uuid') or internal.get('stop_requested_at')
                or task['public']['state'] not in ['dispatching', 'starting', 'running']):
            return
        resource = self.resources.get(internal.get('request_uuid'))
        if not resource or resource['status'] not in ['online', 'ready']:
            return
        previous = resource.get('sampling_start') or {}
        if previous.get('task') == task['id'] and previous.get('job') == internal['job_uuid']:
            return
        started = time.time()
        resource.update(sampling_start={'task': task['id'], 'job': internal['job_uuid'], 'at': started},
                        sample_requested_at=started, probe_checked=0,
                        monitor={'state': 'sampling', 'attempts': 0, 'at': started})
        self.persist()
        try:
            self.refresh_probe(resource)
        except (PlatformError, OSError, subprocess.SubprocessError) as error:
            # Computation has already been dispatched. Monitoring failure must
            # not turn a successful submission into a failed/repeated attempt.
            resource['monitor'].update(state='retry', error=type(error).__name__)
        finally:
            self.persist()
            publish_serverbox(self.resources, self.home)

    def active_runners(self, resource):
        for task in self.store.tasks():
            internal = task['internal']
            if (internal.get('request_uuid') != resource['id'] or not internal.get('approved_at')
                    or internal.get('dispatch') != 'submitted' or not internal.get('job_uuid')
                    or internal.get('stop_requested_at') or internal.get('stop_confirmed')
                    or task['public']['state'] not in ['dispatching', 'starting', 'running']):
                continue
            path = self.store.root/'tasks'/task['id']/'run/status.json'
            try:
                with path.open() as stream:
                    if os.fstat(stream.fileno()).st_uid != os.getuid():
                        continue
                    runner = json.load(stream)
            except (OSError, ValueError):
                continue
            if (isinstance(runner, dict) and runner.get('gpu_verified') is True
                    and runner.get('state') in ['starting', 'running']):
                yield task, runner

    def recover_active_probe(self, resource, runners):
        """Retry diagnostics when a legacy runner still has a fresh heartbeat."""
        if not (self.probe_timed_out(resource) or
                resource['status'] == 'unknown' and resource.get('probe_invalid')) or resource.get('probe'):
            return
        monitor = resource.get('monitor') or {}
        if monitor.get('attempts', 0) >= 3 or time.time()-monitor.get('at', 0) < 30:
            return
        for task, runner in runners:
            at = runner.get('updated_at')
            if (runner['state'] != 'running' or type(at) not in (int, float)
                    or not -5 <= time.time()-at < RUNNER_HEARTBEAT_TTL):
                continue
            old_job = (resource.get('probe_timeout') or {}).get('job')
            if old_job and old_job != (resource.get('probe_invalid') or {}).get('job'):
                folder = self.job_folder(resource['id'])
                receipt = read_json(folder/old_job/'status.json', {})
                if (folder/(old_job+'.json')).exists() or receipt.get('state') == 'running':
                    resource['probe'] = {'job': old_job, 'at': time.time()}
                    resource['monitor'] = dict(monitor, state='reconciling')
                    return
            resource['monitor'] = dict(state='sampling', attempts=monitor.get('attempts', 0)+1,
                                       at=time.time(), task=task['id'])
            resource['probe_checked'] = 0
            return

    def refresh_probe(self, resource, *, active=True):
        if resource.get('ownership_conflict') or resource['status'] not in ['ready', 'online', 'unknown']:
            return
        runners = list(self.active_runners(resource))
        current = time.time()
        runner_telemetry = None
        for _, runner in runners:
            try:
                telemetry = validate_telemetry(runner['telemetry'], current)
            except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
                continue
            stamp = telemetry['at']
            if current-stamp < RUNNER_FRESH_TTL and (runner_telemetry is None or stamp > runner_telemetry['at']):
                runner_telemetry = telemetry
        if runner_telemetry:
            if runner_telemetry['at'] > (resource.get('telemetry') or {}).get('at', 0):
                record_telemetry(resource, runner_telemetry)
            if not resource.get('probe'):
                return
        else:
            self.recover_active_probe(resource, runners)
        if resource['status'] == 'unknown' and not (resource.get('probe') or
                (resource.get('monitor') or {}).get('state') == 'sampling'):
            return
        probe = resource.get('probe')
        if probe:
            folder = self.job_folder(resource['id']) / probe['job']
            status = read_json(folder/'status.json', {})
            if status.get('state') == 'finished' and status.get('exit_code') == 0:
                try:
                    output = (folder/'output.log').read_text(errors='replace')
                    line = next((line for line in output.splitlines() if line.startswith('GPUQ_TELEMETRY=')), None)
                    if not line:
                        raise PlatformError('GPU 检查已结束但没有有效遥测')
                    payload = json.loads(line.split('=', 1)[1])
                    telemetry = parse_smi_telemetry(payload, time.time())
                except (PlatformError, OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, csv.Error) as error:
                    resource['probe'] = None
                    if not runner_telemetry:
                        resource.update(status='unknown', probe_invalid={'at': now(), 'job': probe['job']},
                                        error='GPU 检查已结束，但遥测输出缺失、损坏或采样时间无效；资源可用性待核查（'+type(error).__name__+'）')
                        if resource.get('monitor'):
                            resource['monitor']['state'] = 'retry'
                        # A malformed receipt resolves the outstanding probe.
                        if resource.get('probe_timeout'):
                            resource['last_probe_timeout'] = resource.pop('probe_timeout')
                    return
                resource.update(probe=None, probe_checked=time.time())
                record_telemetry(resource, telemetry)
                return
            if status.get('state') in ['failed', 'finished']:
                if runner_telemetry:
                    resource['probe'] = None
                    return
                output = folder/'output.log'
                timed_out = (status.get('exit_code') == 124 and output.is_file() and
                             'GPUQ_PROBE_TIMEOUT=1' in output.read_text(errors='replace').splitlines())
                resource.update(status='unknown', probe=None,
                                error='GPU 检查超时；旧实例是否回收尚未确认' if timed_out else 'GPU 只读检查失败，无法确认资源可用')
                if resource.get('monitor'):
                    resource['monitor']['state'] = 'retry'
                if timed_out:
                    resource['probe_timeout'] = {'at': now(), 'job': probe['job']}
                return
            if not runner_telemetry and time.time()-probe['at'] > PROBE_CLAIM_TIMEOUT:
                # A slow claim is not a failed query. Keep this exact probe so
                # a late receipt is reconciled instead of submitting duplicates.
                resource.update(status='unknown',
                                probe_timeout={'at': now(), 'job': probe['job']},
                                error='GPU 检查超时；旧实例是否回收尚未确认')
                resource.setdefault('monitor', {})['state'] = 'waiting'
            return
        # Count from the GPU sample, not when a delayed receipt was consumed.
        # Keep the active delay short enough to catch the next platform poll.
        last_sample = (resource.get('telemetry') or {}).get('at', resource.get('probe_checked', 0))
        interval = 60 if not active and resource['status'] in ['ready', 'online'] else 2
        if (not resource.get('probe_checked') or time.time()-last_sample >= interval
                or resource.get('sample_requested_at', 0) > last_sample):
            job = self.submit_job(resource['id'], ['/usr/bin/python3', '-c', PROBE_SCRIPT], self.home)
            resource['probe'] = {'job': job, 'at': time.time()}
            self.persist()

    def refresh(self, active=False):
        try:
            self.discover()
            # Resource monitoring outlives compute jobs. These existing read-only
            # probes never request GPUs or authorize model execution.
            errors = []
            replaceable = set()
            for task in self.store.tasks():
                replaceable.update(r['id'] for r in self.replacement_candidates(task))
                replaceable.update(task['internal'].get('timeout_replacement', {}).get('prior_requests', []))
            resources = list(self.resources.values())
            due = [r for r in resources if r['status'] not in ['closed', 'failed']
                   and time.time() - r.get('notice_checked', 0) >= 60]
            try:
                if active or due:
                    self.check_auth()
            except FeishuAuthError as error:
                errors.append(error)
                due = []
            # Slow historical notification searches must not serially delay
            # current GPU samples beyond their freshness window.
            with ThreadPoolExecutor(max_workers=4) as pool:
                notices = [(resource, pool.submit(self.refresh_notice, resource)) for resource in due]
                for resource, future in notices:
                    try:
                        future.result()
                    except (PlatformError, OSError, subprocess.SubprocessError) as error:
                        if isinstance(error, FeishuAuthError):
                            errors.insert(0, error)
                        elif resource['id'] in replaceable and self.probe_timed_out(resource):
                            resource['notice_error'] = str(error)[:400]
                        else:
                            errors.append(error)
            for resource in resources:
                # A failed notification query must not prevent reading a probe
                # already completed in shared HOME, or skip other allocations.
                try:
                    self.refresh_probe(resource, active=active)
                except (PlatformError, OSError, subprocess.SubprocessError) as error:
                    errors.append(error)
            if errors:
                # Keep the scheduler fail-closed while publishing any real
                # samples recovered above; never refresh their GPU timestamp.
                raise errors[0]
        finally:
            self.persist()
            publish_serverbox(self.resources, self.home)

    def request(self, task):
        if not task['internal'].get('approved_at'):
            raise PlatformError('任务还没有启动授权')
        if task['internal'].get('job_uuid') or task['internal'].get('dispatch') in ['submitting', 'submitted', 'unknown']:
            return None
        replacements = self.replacement_candidates(task)
        replacement_ids = [r['id'] for r in replacements]
        required = task['doc']['resources']
        unresolved = [r for r in self.resources.values() if r['status'] not in ['closed', 'failed']
                      and r.get('id') not in replacement_ids and same_lane(r, required)]
        # A known smaller allocation may be insufficient. Unknown or busy usable
        # allocations must be reconciled rather than treated as absent.
        if any(r['status'] != 'online' or r.get('ownership') == 'unknown' or not telemetry_is_fresh(r) or len([g for g in r.get('telemetry', {}).get('gpus', []) if g['total_mb'] >= memory_mb(required)+reserve_mb(g)]) >= required['gpus'] and r.get('type') == required['type'] for r in unresolved):
            return None
        if read_json(self.store.root/'tasks'/task['id']/'run/stop.json',{}).get('digest') == task['digest']:
            return None
        prior_request = task['internal'].get('request_uuid')
        request_id = prior_request if prior_request and prior_request not in replacement_ids else str(uuid.uuid4())
        folder = self.home/'.local/state/markflow-gpu-requests'/request_id
        state_file = folder/'state.json'
        if read_json(state_file, {}).get('state'):
            return None
        self.check_auth()
        data = self.lark(['base', '+form-detail', '--share-token', FORM])
        self.check_auth(force=True)
        if read_json(self.store.root/'tasks'/task['id']/'run/stop.json',{}).get('digest') == task['digest']:
            return None
        resource = task['doc']['resources']
        fields = {'申请标识': request_id, '服务器用户名': self.config['username'], '用途': task['doc']['title']+'；'+task['doc']['description'], '资源类型': resource['type'], '卡数': resource['gpus'], '预计小时': resource['estimated_hours'], '工作目录': task['doc']['project'], '规则确认': '已阅读并同意'}
        questions = data.get('questions', [])
        for question in questions:
            title = question['title']
            if question.get('required') and title not in fields or question.get('filter'):
                raise PlatformError('申请表结构有变化，需更新适配器后再申请')
            if title in fields and question.get('options') and fields[title] not in [o['name'] for o in question['options']]:
                raise PlatformError('申请表选项有变化，已停止申请')
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_json(folder/'request.json', {'fields': fields})
        release_when_done = bool((self.store.metadata('resource_policy') or {}).get('release_when_queue_idle'))
        replacement = {'prior_requests': replacement_ids, 'request': request_id, 'at': now(), 'reason': '旧 GPU 只读探测超时，按用户偏好补申请一次'} if replacement_ids else None
        source = task['internal'].get('approval_source', 'browser')
        authorization = {'source': f'gpuq_{source}_start', 'at': task['internal']['approved_at'],
                         'digest': task['digest']}
        if task['internal'].get('approval_receipt_id'):
            authorization.update(source='gpuq_chat_start', receipt_id=task['internal']['approval_receipt_id'])
        created_at = now()
        atomic_json(state_file, {'state': 'submitting', 'request': request_id, 'task': task['id'], 'created_at': created_at, 'release_when_done': release_when_done, 'authorization': authorization, 'timeout_replacement': replacement})
        task['internal']['request_uuid'] = request_id
        task['public']['request_uuid'] = request_id
        if replacement:
            task['internal']['timeout_replacement'] = replacement
            task['public'].update(phase='旧 GPU 只读探测超时，正在提交补申请，等待平台回执',
                                  phase_updated_at=replacement['at'])
            task['public']['events'].append(replacement['reason']+'；不代表旧实例已回收')
        self.store.save(task)
        self.resources[request_id] = {'id': request_id, 'status': 'pending', 'recorded_phase': 'submitting', 'type': resource['type'], 'gpus': resource['gpus'], 'samples': [], 'ownership': 'queue', 'owned_by_gpuq': True, 'release_when_done': release_when_done,
                                      'request_created_at': created_at}
        self.persist()
        try:
            relative = str((folder/'request.json').relative_to(self.home))
            receipt = self.lark(['base', '+form-submit', '--share-token', FORM, '--json', '@'+relative, '--yes'], timeout=90)
            safe_receipt = {}
            if isinstance(receipt.get('record_id'), str) and re.fullmatch(r'[a-zA-Z0-9_-]{1,100}', receipt['record_id']):
                safe_receipt['record_id'] = receipt['record_id']
            if type(receipt.get('can_submit_again')) is bool:
                safe_receipt['can_submit_again'] = receipt['can_submit_again']
            atomic_json(folder/'receipt.json', safe_receipt or {'accepted': True})
            atomic_json(state_file, {**read_json(state_file), 'state': 'submitted', 'submitted_at': now()})
            self.resources[request_id]['recorded_phase'] = 'submitted'
            self.persist()
        except BaseException:
            atomic_json(state_file, {**read_json(state_file), 'state': 'submission_unknown', 'updated_at': now()})
            self.resources[request_id]['recorded_phase'] = 'submission_unknown'
            self.persist()
            raise
        return request_id

    def select(self, task, active):
        required = task['doc']['resources']
        # Each resource type is its own lane: H cards and 4090s are separate
        # instances, so work or requests of one type do not hold up the other.
        # The limit of two running tasks stays global.
        lane = [t for t in active if lane_of(t) in (None, required['type'])]
        if any(t['public'].get('gpu_handoff') == 'artifacts_pending' for t in lane):
            return None, '等待核验前序任务的共享产物；暂不交接 GPU'
        if any(t['public']['state'] in ['execution_unknown', 'stopping', 'blocked']
               or unresolved_exception(t['public']['state'], t['internal'])
               or t['internal'].get('dispatch') in ['submitting', 'unknown'] for t in lane):
            return None, '原任务执行状态待核查，暂不增加并行'
        if any(t['public'].get('gpu_handoff') == 'awaiting_receipt' for t in lane):
            return None, '等待前序任务的 GPU 设备归还回执；暂不投放'
        for resource in self.resources.values():
            if (resource['status'] not in ['closed', 'failed'] and same_lane(resource, required)
                    and resource.get('recorded_phase') in ['submitting', 'submission_unknown']):
                return None, f"申请 {resource['id']} 的提交回执待核查；已暂停新增申请，避免重复提交"
        if len(active) >= 2 or lane and (required['memory_gb'] is None or any(t['doc']['resources']['memory_gb'] is None for t in lane)):
            return None, '默认顺序执行；未满足安全并行条件'
        reserved = set()
        for running in active:
            devices = running['internal'].get('gpu_uuids')
            if not devices or len(set(devices)) != running['doc']['resources']['gpus']:
                if running in lane:
                    return None, '前序任务的 GPU 设备归属待核查；暂不投放'
                continue
            reserved.update(devices)
        device_returns, allocation_returns = {}, {}
        unverified_allocations = set()
        closed_devices = {}
        current = time.time()
        unbound_closed_at = 0
        for prior in self.store.tasks():
            internal = prior['internal']
            request = internal.get('request_uuid') or prior['public'].get('request_uuid')
            owner_closed = internal.get('owner_closed')
            if owner_closed and gpu_work_pending(prior) and lane_of(prior) in (None, required['type']):
                if not request or owner_closed.get('dispatch_unverified'):
                    closed_at = terminal_time(owner_closed.get('at'), current)
                    unbound_closed_at = max(unbound_closed_at, closed_at or current)
                elif not allocation_closure(self.resources.get(request, {}), request):
                    unverified_allocations.add(request)
                    # Missing close time stays conservative: treated as closed now.
                    closed_at = terminal_time(owner_closed.get('at'), current) or current
                    for device in internal.get('gpu_uuids') or ():
                        closed_devices[device] = max(closed_at, closed_devices.get(device, 0))
            if not (receipt := internal.get('gpu_return')):
                continue
            at = receipt['at']
            allocation_returns[request] = max(at, allocation_returns.get(request, 0))
            for device in internal.get('gpu_uuids') or ():
                device_returns[device] = max(at, device_returns.get(device, 0))
        # Confirmed pending applications do not preclude reusing an allocation.
        # Uncertain submissions above still require reconciliation before reuse.
        waiting_reason = None
        most_available = None
        for resource in self.resources.values():
            telemetry = resource.get('telemetry') or {}
            if resource['status'] != 'online' or resource.get('type') != required['type']:
                continue
            # A request recorded after an unidentified execution was closed
            # cannot be its original allocation. A fresh sample alone does
            # not establish when the request was created.
            requested_at = terminal_time(resource.get('request_created_at'), current)
            if (resource['id'] in unverified_allocations
                    or unbound_closed_at and (requested_at is None or requested_at <= unbound_closed_at)):
                waiting_reason = '已异常结案的任务仍缺少 GPU 归还回执；暂不复用相关实例'
                continue
            if resource.get('ownership') == 'unknown':
                waiting_reason = 'GPU 申请归属待核查；暂不复用'
                continue
            if not telemetry_is_fresh(resource):
                continue
            if telemetry['at'] <= allocation_returns.get(resource['id'], 0):
                waiting_reason = '等待设备归还后的新 GPU 采样'
                continue
            gpus = telemetry.get('gpus', [])
            # An owner-closed task keeps its old allocation blocked (above) and its
            # devices reserved, except in an allocation requested after the close:
            # the platform has then handed the physical card out again.
            blocked = reserved | {device for device, closed_at in closed_devices.items()
                                  if requested_at is None or requested_at <= closed_at}
            if blocked.intersection(g['uuid'] for g in gpus) and sum(g['uuid'] not in blocked for g in gpus) < required['gpus']:
                waiting_reason = '等待前序任务归还 GPU；所需设备仍被占用'
                continue
            if lane:
                if not sustained_low_utilization(resource.get('samples', []), time.time()):
                    continue
                if time.time()-max(t['internal'].get('dispatched_at', time.time()) for t in lane) < 300:
                    continue
            occupied = blocked | {row[0] for row in telemetry.get('apps', [])}
            stale = {gpu['uuid'] for gpu in gpus
                     if telemetry['at'] <= device_returns.get(gpu['uuid'], 0)}
            if stale:
                waiting_reason = '等待设备归还后的新 GPU 采样'
            required_mb = memory_mb(required)
            unavailable = occupied | stale
            available = [g for g in gpus if g['uuid'] not in unavailable and g['total_mb']-g['used_mb'] >= required_mb+reserve_mb(g, parallel=bool(lane))]
            available.sort(key=lambda gpu: gpu['total_mb']-gpu['used_mb'], reverse=True)
            if len(available) >= required['gpus']:
                return (resource, [g['uuid'] for g in available[:required['gpus']]]), ''
            most_available = max(most_available or 0, len(available))
        if waiting_reason:
            return None, waiting_reason
        if most_available is not None:
            return None, f'GPU 已就绪；同一实例需要 {required["gpus"]} 卡，当前最多 {most_available} 卡满足空闲和显存要求'
        if any(r['status'] == 'online' and r.get('type') == required['type'] and telemetry_is_fresh(r) for r in self.resources.values()):
            return None, 'GPU 已就绪；当前空闲显存或并行条件尚不满足任务要求'
        replaceable = {r['id'] for r in self.replacement_candidates(task)}
        for resource in self.resources.values():
            if resource['status'] in ['closed', 'failed'] or not same_lane(resource, required):
                continue
            if resource['id'] in replaceable:
                continue
            request_id = resource['id']
            if resource.get('recorded_phase') in ['submitting', 'submission_unknown']:
                return None, f'申请 {request_id} 的提交回执待核查；已暂停新增申请，避免重复提交'
            if resource['status'] == 'pending':
                return None, f'已有 GPU 申请 {request_id} 等待平台就绪通知；未新增申请'
            if task['internal'].get('timeout_replacement') and self.probe_timed_out(resource):
                continue
            return None, f'旧申请 {request_id} 的可用状态待核查；已暂停新增申请。'+resource.get('error', '等待有效 GPU 探测回执')
        if task['internal'].get('timeout_replacement'):
            return None, '本任务已补申请一次；等待新申请回执或核查新资源，不再自动补申请'
        if replaceable:
            return None, '旧 GPU 查询超时；将按已保存偏好为本任务补申请一次，旧实例未确认回收'
        return None, '等待可复用 GPU；持续低占用且显存充足时最多并行两个任务'
