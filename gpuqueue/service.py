from copy import deepcopy
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from .core import Store, HOME, DEFAULT_ROOT, TERMINAL, atomic_json, read_json, canonical, document_digest, now
from .platform import Markflow, PlatformError, lane_of
from .feishu import FeishuAuthError
from .resources import (
    allocation_closure, gpu_work_pending, original_dispatch, published_resources,
    recover_closed_dispatch, terminal_time,
)
from .resume import AutoResume
from .events import TaskEvents
from .runner import verify_handoff_outputs
from .task_status import display_time, execution_progress

from .control import Control, EXECUTION_HEARTBEAT_TIMEOUT, QueueChanged, STOP_CONFIRM_SECONDS, ensure_stop_marker

def redact(text):
    text = re.sub(r'(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+', r'\1[redacted]', text)
    text = re.sub(
        r"""(?i)((?:api[_-]?key|(?:access|refresh)[_-]?token|device[_-]?code|password|secret)["']?\s*[=:]\s*)("[^"]*"|'[^']*'|[^\s,;]+)""",
        r'\1[redacted]', text)
    return re.sub(r'\bsk-[A-Za-z0-9_-]{15,}', '[redacted]', text)

def tail(path, limit=8000):
    return log_snapshot(path, limit)[0]

def log_snapshot(path, limit=8000):
    try:
        with path.open('rb') as stream:
            info = os.fstat(stream.fileno())
            stream.seek(max(0, info.st_size-limit))
            return redact(stream.read(limit).decode(errors='replace')), display_time(info.st_mtime)
    except FileNotFoundError:
        return '', None

class RunnerStatusError(ValueError):
    pass

def has_cpu_tail(task):
    return any(step.get('executor') == 'cpu' for step in task['doc'].get('steps', []))

def runner_status(path):
    try:
        status = read_json(path)
        if status is None and not path.exists():
            return None
        if not isinstance(status, dict) or not isinstance(status.get('state'), str):
            raise ValueError('执行状态必须是 JSON 对象')
        return status
    except (OSError, ValueError) as error:
        # Keep the corrupt file intact and distinguish it from a missing file.
        raise RunnerStatusError('任务执行状态文件不可读，状态待核查（'+type(error).__name__+'）') from error

def execution_check(request, job):
    return (f'请在 CPU 运行 mf-gpu status {request}，核对作业 {job}，'
            '并在飞书核查同一申请的回收通知。')

class Service:
    def __init__(self, config, store=None, platform=None):
        self.config = config
        self.store = store or Store()
        self.platform = platform or Markflow(self.store, config)
        self.remote_revision = None
        self.error = None
        self.checked_at = None
        self._control = None
        self.cpu_processes = {}
        self.automation_error = None

    @property
    def control(self):
        if self._control is None:
            self._control = Control(self.store)
        return self._control

    def remote(self, path, payload):
        control = self.control
        if path == '/api/worker/sync':
            return control.sync(payload['heartbeat'])
        if path == '/api/worker/claim':
            return control.claim(payload['id'], payload['digest'], payload['revision'])
        raise ValueError('Unknown internal queue operation')

    def sync(self):
        resources = []
        for resource in published_resources(self.platform.resources).values():
            view = {key: resource.get(key) for key in ['id', 'status', 'type', 'gpus', 'telemetry', 'error', 'release', 'monitor', 'recorded_phase', 'ownership']}
            view['probe_started_at'] = display_time((resource.get('probe') or {}).get('at'))
            view['probe_timeout_at'] = display_time((resource.get('probe_timeout') or {}).get('at'))
            resources.append(view)
        response = self.remote('/api/worker/sync', {'heartbeat': {
            'service': 'online', 'error': self.error, 'resources': resources,
            'resource_policy': self.store.metadata('resource_policy'), 'updated_at': now(),
            'feishu_auth': self.store.metadata('feishu_auth'),
            'checked_at': self.checked_at,
            'last_success_at': self.store.metadata('queue_last_success_at'),
        }})
        self.remote_revision = response['revision']
        for remote in response['tasks']:
            local = self.store.get(remote['id'])
            if not local or local['digest'] != remote['digest'] or local['internal'].get('owner_closed'):
                continue
            previous = deepcopy(local)
            if remote.get('approved_at') and not local['internal'].get('approved_at'):
                local['internal']['approved_at'] = remote['approved_at']
                local['public']['approved_at'] = remote['approved_at']
                if local['public']['state'] == 'ready':
                    local['public']['state'] = 'queued'
                receipt_id = remote.get('approval_receipt_id')
                if receipt_id:
                    local['internal']['approval_receipt_id'] = receipt_id
                    local['internal']['approval_digest'] = remote['approval_digest']
                    local['public']['approval_receipt_id'] = receipt_id
                    local['public']['events'].append('你在飞书对话确认了这一版任务的启动授权')
                else:
                    source = remote.get('approval_source')
                    if source:
                        local['internal']['approval_source'] = source
                    local['public']['events'].append({
                        'auto': 'Auto 模式自动同意，授权执行这一版完整流程',
                        'resume': '按你启动时的自动续跑授权，从检查点继续',
                    }.get(source, '你在网页点击了开始，授权执行这一版完整流程'))
            if remote.get('claimed_at'):
                local['internal']['claimed_at'] = remote['claimed_at']
            if remote.get('stopped_at'):
                local['internal']['stop_confirmed'] = True
            if (not local['internal'].get('dispatch')
                    and not local['internal'].get('job_uuid')
                    and not local['internal'].get('stop_confirmed')
                    and (remote.get('claimed_at') and local['public']['state'] not in TERMINAL - {'blocked'}
                         or remote['state'] == 'stopping')):
                local['internal']['dispatch'] = 'unknown'
                local['public'].update(state='blocked', failureReason='任务已被领取，正在核对计算投放记录')
            local['internal']['position'] = remote['position']
            if remote.get('stop_requested_at'):
                at = remote['stop_requested_at']
                if not local['internal'].get('stop_requested_at'):
                    local['public']['events'].append('你在网页请求停止任务；已有产物保留，后续步骤不再执行')
                if (local['internal'].get('stop_requested_at') != at or
                        not local['internal'].get('stop_confirmed') and remote['state'] not in ['completed', 'cancelled']):
                    ensure_stop_marker(self.store, local['id'], local['digest'], at)
                local['internal']['stop_requested_at'] = at
                if remote['state'] != 'completed':
                    phase = ('已移出队列' if remote['state']=='cancelled' else
                             '任务已停止，已有产物保留' if remote['state']=='stopped' else
                             local['internal'].get('stop_phase') or
                             (local['public'].get('phase') if local['public']['state']=='stopping' else None))
                    phase = phase or '正在确认任务进程退出；已有产物保留'
                    reason = local['public'].get('failureReason')
                    if (remote['state'] == 'stopping' and not local['internal'].get('stop_phase')
                            and reason and reason not in phase):
                        phase += '；'+reason
                    local['public'].update(state=remote['state'], phase=phase)
                    if remote['state'] == 'stopped':
                        local['public'].pop('failureReason', None)
                        for step in local['public'].get('step_records', []):
                            if step.get('state') == 'running': step['state'] = 'stopped'
            self.save_if_changed(local, previous)

    def save_if_changed(self, task, previous):
        public, old = task['public'], previous['public']
        if any(public.get(key) != old.get(key) for key in ('state', 'phase', 'failureReason')):
            public['phase_updated_at'] = now()
        if task != previous:
            return self.store.save(task)
        return True

    def execution_identity(self, task, request, job):
        if not request or not job:
            return None
        try:
            original, expected = original_dispatch(self.store.root, task)
            if original != request:
                return None
            spec_path = self.platform.job_folder(request)/(job+'.json')
            missing = object()
            receipt = read_json(spec_path, missing)
            # The saved dispatch tuple also covers older jobs without a
            # retained spec. A present spec must agree with the original argv.
            if receipt is not missing and (not isinstance(receipt, dict) or
                                           not expected or receipt.get('argv') != expected):
                return None
        except (OSError, ValueError, TypeError):
            return None
        return {'digest': task['digest'], 'request': request, 'job': job}

    def refresh_task(self, task):
        internal = task['internal']
        if internal.get('owner_closed'):
            return
        if internal.get('stop_requested_at') and not internal.get('stop_confirmed'):
            # A crash can leave the confirmation committed in controls before
            # the task snapshot records it. Recover it before any result I/O.
            with self.store.connect() as db:
                row = db.execute('SELECT controls.stopped_at FROM controls JOIN tasks ON tasks.id=controls.id '
                                 'WHERE tasks.id=? AND tasks.digest=? AND controls.stop_at=?',
                                 (task['id'], task['digest'], internal['stop_requested_at'])).fetchone()
            if row and row['stopped_at']:
                internal['stop_confirmed'] = True
        if (internal.get('execution_closure') and task['public']['state'] == 'interrupted'
                and not internal.get('stop_confirmed')):
            return self.refresh_closed_result(task)
        if not internal.get('stop_confirmed'):
            previous = deepcopy(task)
            try:
                return self._refresh_task(task)
            except RunnerStatusError as error:
                public = task['public']
                if public['state'] in TERMINAL - {'blocked'} and not internal.get('stop_requested_at'):
                    return
                message = str(error)+'。原文件保留供排查，原任务保持单次投放'
                request, job = internal.get('request_uuid'), internal.get('job_uuid')
                if request and job:
                    message += '。缺少可核验的执行终止回执。'+execution_check(request, job)
                if public.get('result_refresh_error') != message:
                    public['events'].append(message)
                public.update(state='stopping' if internal.get('stop_requested_at') else 'execution_unknown',
                              failureReason=message, result_refresh_error=message)
                self.save_if_changed(task, previous)
                return
        # Late results are optional enrichment after a confirmed stop. Work on
        # a copy so malformed metadata or unreadable logs cannot partially
        # overwrite the saved result or stop other tasks from being scheduled.
        candidate = deepcopy(task)
        try:
            self._refresh_task(candidate)
        except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError) as error:
            previous = deepcopy(task)
            public = task['public']
            message = '迟到结果读取失败，保留已确认停止；稍后重试：'+redact(type(error).__name__+': '+str(error))[:400]
            if public.get('result_refresh_error') != message:
                public['events'].append(message)
            public['result_refresh_error'] = message
            if public['state'] != 'completed':
                public.update(state='stopped', phase='任务已停止，已有产物保留')
            self.save_if_changed(task, previous)
        else:
            task.update(candidate)

    def record_runner(self, task, status, folder, *, best_effort_logs=False):
        internal, public = task['internal'], task['public']
        previous_steps = public.get('step_records', [])
        public.update(state=status['state'], stage=status.get('stage', 0), step_records=status.get('steps', []))
        if status['state'] == 'completed':
            public.pop('failureReason', None)
        if status.get('error'):
            public['failureReason'] = redact(status['error'])[:1200]
        if status.get('gpu_verified') and public.get('checks'):
            public['checks'][-1] = 'GPU 设备已核验'
        end = status.get('finished_at', status.get('updated_at', time.time()) if best_effort_logs else time.time())
        public['elapsed'] = str(max(0, int((end-status['started_at'])/60)))+' 分钟'
        logs = []
        for index, step in enumerate(public['step_records']):
            try:
                log, updated_at = log_snapshot(folder/'run'/f'step-{index}.log')
                step['log'] = log
                logs.append((index, log, updated_at))
            except OSError:
                if not best_effort_logs:
                    raise
                if index < len(previous_steps) and previous_steps[index].get('log'):
                    step['log'] = previous_steps[index]['log']
        runner_time = display_time(status.get('updated_at') or status.get('finished_at') or status.get('started_at'))
        if runner_time:
            internal['runner_heartbeat_at'] = runner_time
        public['progress'] = execution_progress(public.get('progress'), logs, runner_time)
        if status['state'] in ['completed', 'failed'] and not internal.get('finished_recorded'):
            event = '当前步骤失败，后续步骤停止；已有产物保留'
            if status['state'] == 'completed':
                event = '全部步骤成功完成'
            elif status.get('timed_out'):
                event = '任务达到运行硬时限；进程已退出，已有产物和日志保留'
            public['events'].append(event)
            internal['finished_recorded'] = True

    def record_closed_runner(self, task, status, folder):
        if not status:
            return False
        candidate = deepcopy(task)
        candidate['public'].pop('failureReason', None)
        try:
            self.record_runner(candidate, status, folder, best_effort_logs=True)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            return False
        task['public'].update(candidate['public'])
        if 'failureReason' not in candidate['public']:
            task['public'].pop('failureReason', None)
        task['internal'].update(candidate['internal'])
        return True

    def refresh_closed_result(self, task):
        internal, public = task['internal'], task['public']
        folder = self.store.root/'tasks'/task['id']
        try:
            status = runner_status(folder/'run/status.json')
        except RunnerStatusError:
            return
        if not status or status['state'] not in ['completed', 'failed']:
            return
        request, job = internal.get('request_uuid'), internal.get('job_uuid')
        if self.execution_identity(task, request, job) != internal['execution_closure']['identity']:
            return
        previous = deepcopy(task)
        if self.record_closed_runner(task, status, folder):
            public['phase'] = '已收到原任务的最终执行结果'
            self.save_if_changed(task, previous)

    def _refresh_task(self, task):
        internal, public = task['internal'], task['public']
        previous = deepcopy(task)
        confirmed = internal.get('stop_confirmed')
        if confirmed and public['state'] == 'completed':
            return
        request_id, job_id = internal.get('request_uuid'), internal.get('job_uuid')
        recovering_job = not job_id
        if (confirmed or internal.get('dispatch') in ['submitting', 'unknown']) and not job_id:
            matches = []
            try:
                request_id, expected = original_dispatch(self.store.root, task)
                if request_id and not confirmed:
                    internal['request_uuid'] = request_id
                if request_id and expected:
                    if not confirmed:
                        internal['argv'] = expected
                    for file in self.platform.job_folder(request_id).glob('*.json'):
                        receipt = read_json(file, {})
                        if not isinstance(receipt, dict):
                            raise ValueError('Invalid compute receipt')
                        if receipt.get('argv') == expected:
                            matches.append(file.stem)
            except (OSError, ValueError, TypeError):
                matches = []
            if len(matches) == 1:
                job_id = matches[0]
                if not confirmed:
                    internal.update(request_uuid=request_id, job_uuid=job_id, dispatch='submitted')
                    if public['state'] not in TERMINAL - {'blocked'}:
                        public.update(state='dispatching', phase='等待 GPU 执行入口领取任务')
            else:
                if confirmed:
                    # Late receipts may enrich results, but cannot undo the
                    # confirmed stop or rewrite the original dispatch record.
                    public.update(state='stopped', phase='任务已停止，已有产物保留')
                    public.pop('failureReason', None)
                    for step in public.get('step_records', []):
                        if step.get('state') == 'running': step['state'] = 'stopped'
                else:
                    internal['dispatch'] = 'unknown'
                    reason = 'GPU 提交曾中断，无法唯一确认原作业回执。自动重试已停止'
                    if request_id:
                        reason += f'。请在 CPU 运行 mf-gpu status {request_id}，并在飞书核查同一申请的回收通知。'
                    public.update(state='stopping' if internal.get('stop_requested_at') else 'blocked',
                                  failureReason=reason)
                self.save_if_changed(task, previous)
                return
        if not job_id or not request_id:
            return
        folder = self.store.root/'tasks'/task['id']
        cpu = internal.get('cpu_handoff')
        job_folder = folder/'run' if cpu else self.platform.job_folder(request_id)/job_id
        status, status_error = None, None
        try:
            status = runner_status(folder/'run/status.json')
            if cpu:
                cpu_status = runner_status(folder/'run/cpu-status.json')
                if cpu_status and status and len(cpu_status.get('steps', [])) < len(status.get('steps', [])):
                    cpu_status.update(steps=status['steps'], stage=status['stage'], started_at=status['started_at'], gpu_verified=True)
                status = cpu_status or status
        except RunnerStatusError as error:
            status_error = error
        job_error = None
        try:
            if cpu:
                exit_receipt = self.executor_receipt(task, job_folder/'cpu-exit.json')
                job_status = {'state': 'finished'} if exit_receipt else {}
            else:
                job_status = read_json(job_folder/'status.json', {})
            if not isinstance(job_status, dict):
                raise ValueError('Invalid compute job status')
        except (OSError, ValueError) as error:
            # An unreadable receipt is not evidence that execution has ended.
            job_error = error
            job_status = {}
        resource = {} if cpu else self.platform.resources.get(request_id, {})
        evidence = allocation_closure(resource, request_id)
        reported_closed = resource.get('status') == 'closed'
        job_finished = job_status.get('state') in ['finished', 'failed'] and job_status.get('uid', os.getuid()) == os.getuid()
        identity = self.execution_identity(task, request_id, job_id) if evidence or (job_finished and not cpu) else None
        job_finished = job_finished and bool(cpu or identity)
        closed = evidence and identity and not confirmed
        if job_error and not closed and (confirmed or recovering_job or internal.get('stop_requested_at')):
            raise job_error
        if not cpu and (closed or job_finished or (confirmed and evidence)):
            # The runner may have finished after the first status snapshot.
            # Read again after observing exit before recording the outcome.
            try:
                status = runner_status(folder/'run/status.json')
                status_error = None
            except RunnerStatusError as error:
                status, status_error = None, error
        if (status and public['state'] in {'failed', 'interrupted'} and not recovering_job
                and status['state'] not in {'completed', 'failed'}):
            # A legacy terminal row can import the final runner result.
            # A live snapshot arriving after it cannot reopen the execution.
            status = None
        if closed and status and status['state'] == 'gpu_finished':
            self.record_runner(task, status, folder, best_effort_logs=True)
            public.update(state='execution_unknown', phase='等待 GPU 执行器交接回执',
                          failureReason='平台已回收实例；等待核对 GPU 执行器与共享产物，CPU 收尾尚未启动')
        elif closed:
            protected_terminal = public['state'] in ['failed', 'stopped']
            if not protected_terminal or (status and status['state'] in ['completed', 'failed']):
                self.record_closed_runner(task, status, folder)
            if public['state'] not in ['completed', 'failed', 'stopped']:
                public.update(state='interrupted', phase='GPU 已回收，原任务已中断',
                              failureReason=f'已确认原 GPU 实例回收。续训请核对原任务日志和已有检查点，任务产物目录为 {folder/"outputs"}。')
                for step in public.get('step_records', []):
                    if step.get('state') == 'running':
                        step['state'] = 'interrupted'
                try:
                    if entry_log := tail(job_folder/'output.log'):
                        public['entry_log'] = entry_log
                except OSError:
                    pass
                if (not internal.get('execution_closure')
                        and previous['public']['state'] not in TERMINAL - {'blocked'}):
                    public['events'].append('已按原计算投放记录确认实例回收，保留原任务日志和检查点')
                    internal['execution_closure'] = {
                        'identity': identity, 'evidence': evidence, 'at': resource.get('terminal_at') or now()}
            internal['dispatch'] = 'submitted'
        elif status_error:
            raise status_error
        elif status:
            self.record_runner(task, status, folder)
            if status['state'] == 'gpu_finished':
                public.update(state='running', phase='GPU 步骤已完成；等待执行器归还设备并确认产物')
                if public.get('gpu_handoff') == 'artifacts_pending':
                    public['phase'] = '设备已归还；共享产物待核验'
                elif cpu:
                    public['phase'] = 'GPU 设备已归还；等待 CPU 收尾执行器'
                    if job_finished or time.time()-cpu > EXECUTION_HEARTBEAT_TIMEOUT:
                        public.update(state='execution_unknown', failureReason='CPU 收尾执行状态待核查；不会自动重跑')
                elif internal.get('gpu_return', {}).get('exit_code') not in (None, 0) and not internal.get('stop_requested_at'):
                    public.update(state='interrupted', failureReason='GPU 执行器异常退出；CPU 收尾未启动')
            elif cpu:
                public['phase'] = 'CPU 收尾阶段；GPU 设备已归还'
            if status['state'] in ['starting', 'running'] and (
                    time.time()-status.get('updated_at', 0) > EXECUTION_HEARTBEAT_TIMEOUT or reported_closed):
                if job_finished:
                    public.update(state='interrupted', phase='任务中断，已有产物和日志保留', failureReason='执行进程已退出，未自动重跑；已有产物和日志保留')
                else:
                    public['state'] = 'execution_unknown'
            elif public['state'] in ['starting', 'running'] and previous['public']['state'] == 'execution_unknown' and not status.get('error'):
                public.pop('failureReason', None)
        elif job_finished and public['state'] not in {'failed', 'interrupted'}:
            public.update(state='failed', failureReason='执行入口退出，尚未开始步骤。请查看任务日志。', entry_log=tail(job_folder/'output.log'))
        elif public['state'] not in TERMINAL and (
                time.time()-internal.get('dispatched_at', job_status.get('at', 0)) > EXECUTION_HEARTBEAT_TIMEOUT
                or reported_closed):
            public['state'] = 'execution_unknown'
        if public['state'] == 'execution_unknown' and cpu:
            public['failureReason'] = 'CPU 收尾执行状态待核查；不会自动重跑'
        elif public['state'] == 'execution_unknown' and not (status and status['state'] == 'gpu_finished'):
            missing = ('缺少匹配原任务版本的投放回执' if evidence and not identity
                       else '缺少原作业终态或平台回收回执')
            if status and status.get('timed_out'):
                missing = '达到运行硬时限，进程退出待核查'
            public['failureReason'] = missing+'。'+execution_check(request_id, job_id)
        public['request_uuid'], public['job_uuid'] = request_id, job_id
        public['execution'] = {'instance_id': request_id, 'job_id': job_id,
                               'workspace': str(folder/'code'),
                               'host': (resource.get('telemetry') or {}).get('host')}

        if internal.get('stop_confirmed') and public['state'] != 'completed':
            public.update(state='stopped',phase='任务已停止，已有产物保留')
            public.pop('failureReason',None)
            for step in public.get('step_records',[]):
                if step.get('state') == 'running': step['state'] = 'stopped'
        if public.get('result_refresh_error') and public.get('failureReason') == public['result_refresh_error']:
            public.pop('failureReason', None)
        public.pop('result_refresh_error', None)
        if (public['state'] in ['completed', 'failed', 'interrupted', 'stopped'] and (
                (status or {}).get('state') in ['completed', 'failed']
                or job_finished or closed or internal.get('stop_confirmed'))):
            # Persist the check so old tentative terminal snapshots get one
            # reconciliation, while verified history stays idle after restart.
            internal['terminal_reconciled'] = True
        self.save_if_changed(task, previous)

    def executor_receipt(self, task, path):
        internal = task['internal']
        try:
            with path.open() as stream:
                if os.fstat(stream.fileno()).st_uid != os.getuid():
                    return None
                proof = json.load(stream)
        except (OSError, ValueError):
            return None
        expected = {'task': task['id'], 'digest': task['digest'], 'request': internal.get('request_uuid'),
                    'approved_at': internal.get('approved_at'), 'gpu_uuids': internal.get('gpu_uuids')}
        if isinstance(proof, dict) and all(proof.get(key) == value for key, value in expected.items()):
            at = terminal_time(proof.get('at'), time.time()+5)
            if at is not None and type(proof.get('exit_code')) is int:
                return {**proof, 'at': at}
        return None

    def reconcile_gpu(self, task):
        internal, public = task['internal'], task['public']
        owner_closed = internal.get('owner_closed')
        if (owner_closed and not internal.get('gpu_return')
                and (not internal.get('request_uuid') or owner_closed.get('dispatch_unverified'))):
            previous = deepcopy(task)
            recover_closed_dispatch(self.store.root, task)
            self.save_if_changed(task, previous)
        request, job = internal.get('request_uuid'), internal.get('job_uuid')
        if (not job or not request or not internal.get('approved_at')
                or internal.get('gpu_return', {}).get('source') in {'executor', 'stop'}):
            return
        folder = self.store.root/'tasks'/task['id']
        resource = self.platform.resources.get(request, {})
        previous = deepcopy(task)
        if not self.execution_identity(task, request, job) or resource.get('ownership_conflict'):
            return
        try:
            job_status = read_json(self.platform.job_folder(request)/job/'status.json', {})
            if not isinstance(job_status, dict):
                job_status = {}
        except (OSError, ValueError):
            job_status = {}
        at = terminal_time(job_status.get('at'), time.time()+5)
        finished = (job_status.get('state') in ('finished', 'failed') and job_status.get('uid') == os.getuid()
                    and type(job_status.get('exit_code')) is int and at is not None
                    and at >= internal.get('dispatched_at', 0)-5)
        if internal.get('return_protocol'):
            proof = self.executor_receipt(task, folder/'run/gpu-return.json')
            finished = (finished and proof and proof['exit_code'] == job_status['exit_code']
                        and internal.get('gpu_uuids') and internal.get('dispatched_at', 0)-5 <= proof['at'] <= at+5)
        if finished:
            if internal.get('return_protocol'):
                at = max(at, proof['at'])
            internal['gpu_return'] = {'at': at, 'source': 'executor', 'exit_code': job_status['exit_code']}
            public['gpu_handoff'] = 'returned'
        elif allocation_closure(resource, request):
            at = terminal_time(resource.get('terminal_at'), time.time()+5) or time.time()
            internal.setdefault('gpu_return', {'at': at, 'source': 'platform_closed'})
            public['gpu_handoff'] = 'closed'
            # The closure can settle the device reservation, but does not validate the artifacts.
            if public['state'] == 'running' and public.get('phase', '').startswith('GPU 步骤已完成'):
                public.update(state='execution_unknown', failureReason='平台已回收实例；GPU 执行器交接回执缺失，CPU 收尾暂不启动')
        elif not internal.get('owner_closed') and (
                public['state'] in TERMINAL or public.get('phase', '').startswith('GPU 步骤已完成')):
            public['gpu_handoff'] = 'awaiting_receipt'
        self.save_if_changed(task, previous)

    def advance_cpu(self, task):
        internal = task['internal']
        gpu_return = internal.get('gpu_return') or {}
        if (internal.get('owner_closed') or not internal.get('return_protocol')
                or gpu_return.get('source') != 'executor' or gpu_return.get('exit_code') != 0
                or task['public']['state'] not in {'running', 'stopping', 'execution_unknown'}
                or not has_cpu_tail(task)):
            return
        folder = self.store.root/'tasks'/task['id']
        run = folder/'run'
        if task['id'] in self.cpu_processes or (run/'cpu-supervisor.claim').exists():
            return
        stop_requested = internal.get('stop_requested_at')
        if stop_requested and not internal.get('cpu_handoff'):
            return
        previous = deepcopy(task)
        if not stop_requested:
            try:
                verify_handoff_outputs(folder, task['doc'], runner_status(run/'status.json') or {})
            except (OSError, ValueError, RuntimeError, KeyError, TypeError):
                task['public'].update(gpu_handoff='artifacts_pending', phase='设备已归还；共享产物待核验')
                self.save_if_changed(task, previous)
                return
        task['public'].update(gpu_handoff='returned', phase='GPU 设备已归还；等待 CPU 收尾执行器')
        internal.setdefault('cpu_handoff', time.time())
        if not self.save_if_changed(task, previous):
            return
        # A restart may repeat the local spawn until the supervisor claims it.
        # The exclusive claim precedes all execution, including stop handling.
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            closed = db.execute("SELECT json_extract(internal, '$.owner_closed') FROM tasks WHERE id=?",
                                (task['id'],)).fetchone()
            if closed[0]:
                return
            atomic_json(run/'cpu-handoff.json', {'digest': task['digest'], 'job': internal['job_uuid'],
                                                'approved_at': internal['approved_at']})
            control = self.stop_control(folder)
            with (run/'cpu-entry.log').open('ab') as log:
                self.cpu_processes[task['id']] = subprocess.Popen(
                    ['/usr/bin/python3', '-I', str(control), 'cpu', str(folder)],
                    stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)

    def stop_control(self, folder):
        target = folder/'run/stop-control.py'
        if not target.exists():
            shutil.copyfile(Path(__file__).with_name('stop_control.py'), target)
            target.chmod(0o400)
        return target

    def stop_pending(self, task, phase, previous):
        if task['internal'].get('stop_retry_consumed_at') is not None:
            phase += '；已用完一次自动重发机会'
        task['internal']['stop_phase'] = phase
        task['public'].update(state='stopping', phase=phase)
        return self.save_if_changed(task, previous)

    def submit_stop(self, task, request):
        previous = deepcopy(task)
        internal = task['internal']
        try:
            job = self.platform.submit_job(request, internal['stop_argv'], internal.get('stop_cwd', task['doc']['project']))
        except Exception as error:
            # The shared platform error describes compute's no-retry policy.
            # Stop control has its own persisted, one-retry policy.
            internal['stop_submit_error'] = redact(str(error))[:400]
            phase = '停止请求提交回执待核查'
            if internal.get('stop_retry_consumed_at') is None:
                phase += '；等待满 60 秒后核对，满足条件时最多自动重发一次'
            self.stop_pending(task, phase, previous)
            raise PlatformError(task['public']['phase']) from error
        internal.pop('stop_submit_error', None)
        internal.update(stop_dispatch='submitted', stop_job_uuid=job)
        internal['stop_receipts'] = sorted(set(internal.get('stop_receipts', [])) | {job})
        self.stop_pending(task, '已核对停止命令回执，等待进程退出确认', previous)

    def process_stop(self, task):
        internal, public = task['internal'], task['public']
        cpu = internal.get('cpu_handoff')
        settled = internal.get('stop_confirmed') or public['state'] == 'completed'
        needs_legacy_return = not cpu and internal.get('return_protocol') and not internal.get('gpu_return')
        if (internal.get('owner_closed') or not internal.get('stop_requested_at') or public['state'] == 'cancelled'
                or (settled and not needs_legacy_return)):
            return
        previous = deepcopy(task)
        folder = self.store.root/'tasks'/task['id']
        request, job = internal.get('request_uuid'), internal.get('job_uuid')
        try:
            original_request, original_argv = original_dispatch(self.store.root, task)
        except (OSError, ValueError, TypeError):
            original_request, original_argv = None, None
        try:
            proof = read_json(folder/'run/stop-result.json',{})
            if not isinstance(proof, dict):
                proof = {}
        except (OSError, ValueError, TypeError):
            proof = {}
        supervisor = ['/usr/bin/python3', '-I', str(folder/'run/stop-control.py'), 'supervise', str(folder)]
        valid = (bool(request and job) and original_request == request and
                 proof.get('task')==task['id'] and proof.get('digest')==task['digest'] and
                 proof.get('stop_at')==internal['stop_requested_at'] and proof.get('uid')==os.getuid() and
                 proof.get('request')==request and (proof.get('job')==job or
                 proof.get('job') is None and (cpu or proof.get('mode')=='supervisor' and original_argv == supervisor)) and
                 (proof.get('mode') == 'cpu') == bool(cpu))
        stopped = valid and proof.get('state') == 'stopped'
        legacy_stopped = stopped and proof.get('mode') == 'legacy'
        if settled and not legacy_stopped:
            return
        resource = self.platform.resources.get(request, {})
        allocation_closed = (not cpu and original_request == request and allocation_closure(resource, request)
                             and (not job or self.execution_identity(task, request, job)))
        stopped_before_cpu = (not cpu and has_cpu_tail(task) and
                              internal.get('gpu_return', {}).get('source') == 'executor')
        if stopped or allocation_closed or stopped_before_cpu:
            if not cpu and not internal.get('gpu_return') and (not internal.get('return_protocol') or legacy_stopped):
                internal['gpu_return'] = {'at': terminal_time(proof.get('at'), time.time()+5) or time.time(),
                                          'source': 'platform_closed' if allocation_closed else 'stop'}
                public['gpu_handoff'] = 'closed' if allocation_closed else 'returned'
            if settled:
                self.save_if_changed(task, previous)
                return
            if stopped_before_cpu:
                public['gpu_handoff'] = 'returned'
            if job:
                # Matching stop proof is written after the process exits. A
                # natural completion since tick's first refresh takes priority.
                self.refresh_task(task)
                if public['state'] == 'completed':
                    self.save_if_changed(task, previous)
                    return
            self.control.confirm_stop(
                task['id'], task['digest'], stop_at=internal['stop_requested_at'],
                evidence={'source': 'allocation_closed' if allocation_closed else 'process_exit',
                          'request': request, 'job': job})
            internal['stop_confirmed'] = True
            internal['terminal_reconciled'] = True
            public.update(state='stopped',phase='任务已停止，已有产物保留')
            public.pop('failureReason',None)
            public['events'].append('已确认任务停止；不会自动重跑；停止任务不等于释放 GPU')
            for step in public.get('step_records',[]):
                if step.get('state') == 'running': step['state'] = 'stopped'
            self.save_if_changed(task, previous);return
        if valid and proof.get('state')=='unverified':
            self.stop_pending(task, '停止状态待核查：'+redact(proof.get('error','未能确认所有任务进程退出')), previous)
            return
        if cpu:
            self.stop_pending(task, '已通知 CPU 收尾执行器停止，等待进程退出确认', previous)
            return
        if not request or not job:
            reason = public.get('failureReason', '执行状态待核查')
            self.stop_pending(task, '停止状态待核查：正在核对原计算任务回执，停止请求已保存；'+reason, previous)
            return
        stop_argv = internal.get('stop_argv')
        if (original_request != request or internal.get('stop_request_uuid', request) != request or
                stop_argv and (not isinstance(stop_argv, list) or stop_argv[-1] != job)):
            self.stop_pending(task, '原计算投放记录与任务版本不匹配，停止状态待核查', previous)
            return
        if 'supervise' in internal.get('argv',[]) and not internal.get('stop_dispatch'):
            # The new control layer observes the marker itself. A separate GPU
            # command is only a fallback if that layer does not confirm in time.
            started = internal.setdefault('stop_supervisor_wait_started',time.time())
            if time.time()-started<15:
                self.stop_pending(task, '已通知执行器停止，等待进程退出确认', previous)
                return
        if internal.get('stop_dispatch'):
            stop_request = internal.get('stop_request_uuid', request)
            bound = internal.get('stop_job_uuid')
            if internal['stop_dispatch'] == 'submitting' and not bound and 'stop_submitted_at' not in internal:
                # Legacy records get a full wait window from first takeover.
                internal['stop_submitted_at'] = time.time()
                if not self.store.save(task):
                    return
            seen = set(internal.get('stop_receipts', []))
            if bound:
                seen.add(bound)
            matches = []
            receipt_errors = {}
            try:
                # Continue even after binding: the other submission may arrive
                # later. glob may hide directory errors, which are not zero.
                for path in self.platform.job_folder(stop_request).iterdir():
                    if path.suffix != '.json':
                        continue
                    try:
                        receipt = json.loads(path.read_text())
                        if not isinstance(receipt, dict) or not isinstance(receipt.get('argv'), list):
                            raise ValueError('停止命令回执格式无效')
                    except (OSError, ValueError) as error:
                        receipt_errors[path.name] = redact(str(error))[:400]
                        continue
                    if receipt['argv'] == internal['stop_argv']:
                        matches.append(path.stem)
                        seen.add(path.stem)
            except OSError as error:
                receipt_errors['directory'] = redact(str(error))[:400]
            read_failed = bool(receipt_errors)
            if read_failed:
                internal['stop_receipt_error'] = canonical(receipt_errors)
            else:
                internal.pop('stop_receipt_error', None)
            # Receipt errors cannot hide independently readable job states.
            # Each job and log also has its own error boundary.
            states = internal.setdefault('stop_job_states', {})
            status_errors, log_errors = {}, {}
            for stop_job in sorted(seen):
                try:
                    stop_folder = self.platform.job_folder(stop_request)/stop_job
                    stop_status = read_json(stop_folder/'status.json', {})
                    if not isinstance(stop_status, dict):
                        raise ValueError('停止命令状态格式无效')
                    if stop_status.get('state'):
                        states[stop_job] = stop_status['state']
                except (OSError, ValueError) as error:
                    status_errors[stop_job] = redact(str(error))[:400]
            exited = [job for job in sorted(seen) if states.get(job) in ['finished', 'failed']]
            logs = internal.setdefault('stop_job_logs', {})
            for stop_job in exited:
                try:
                    logs[stop_job] = tail(self.platform.job_folder(stop_request)/stop_job/'output.log')
                except OSError as error:
                    log_errors[stop_job] = redact(str(error))[:400]
            readable_logs = [(job, logs[job]) for job in exited if job in logs]
            if readable_logs:
                public['stop_log'] = readable_logs[0][1] if len(readable_logs) == 1 else '\n\n'.join(job+':\n'+log for job, log in readable_logs)
            for key, errors in [('stop_status_errors', status_errors), ('stop_log_errors', log_errors)]:
                if errors:
                    internal[key] = errors
                else:
                    internal.pop(key, None)
            internal['stop_receipts'] = sorted(seen)
            if not read_failed and len(matches) == 1 and len(seen) == 1 and not bound:
                bound = matches[0]
                internal.update(stop_job_uuid=bound, stop_dispatch='submitted')
            if exited:
                phase = '停止命令已退出但未获得有效确认，状态待核查'
                if len(seen) > 1:
                    phase += '；停止请求提交回执无法唯一确认'
                if read_failed:
                    phase += '；停止请求提交回执读取失败'
            elif read_failed:
                phase = '停止请求提交回执读取失败，状态待核查'
            elif status_errors:
                phase = '停止作业状态读取失败，状态待核查'
            elif len(seen) > 1 or seen and not bound:
                phase = '停止请求提交回执无法唯一确认，状态待核查'
            elif bound:
                phase = '已核对停止命令回执，等待进程退出确认'
            elif internal['stop_dispatch'] != 'submitting':
                phase = '停止请求提交回执待核查'
            elif time.time()-internal['stop_submitted_at'] < STOP_CONFIRM_SECONDS:
                phase = '停止请求提交回执待核查，等待满 60 秒后再核对'
            elif internal.get('stop_retry_consumed_at') is not None:
                phase = '停止请求提交回执待核查'
            else:
                # Commit the budget and audit together before platform I/O.
                # A crash even before the call must never allow a third send.
                internal['stop_retry_consumed_at'] = time.time()
                phase = '停止请求已自动重发，提交回执及进程退出状态待核查；已用完一次自动重发机会'
                internal['stop_phase'] = phase
                public.update(state='stopping', phase=phase)
                with self.store.connect() as db:
                    if not self.store.write_snapshot(db, task):
                        return
                    db.execute('INSERT INTO queue_audit(task_id,action,at) VALUES (?,?,?)',
                               (task['id'], 'stop_retry:'+task['digest']+':'+internal['stop_requested_at'], now()))
                self.submit_stop(task, stop_request)
                return
            if status_errors and exited:
                phase += '；停止作业状态读取失败'
            if log_errors:
                phase += '；停止日志读取失败'
            self.stop_pending(task, phase, previous)
            return
        control = self.stop_control(folder)
        argv = ['/usr/bin/python3','-I',str(control),'stop',str(folder),request,job]
        internal.update(stop_dispatch='submitting', stop_argv=argv, stop_submitted_at=time.time(),
                        stop_request_uuid=request, stop_cwd=task['doc']['project'])
        if self.stop_pending(task, '停止请求已发送，提交回执及进程退出状态待核查', previous):
            # Same allocation, a control-only command.
            self.submit_stop(task, request)

    def dispatch(self, task, selection):
        if not task['internal'].get('approved_at') or task['internal'].get('dispatch'):
            return
        resource, devices = selection
        folder = self.store.root/'tasks'/task['id']
        self.remote('/api/worker/claim', {'id': task['id'], 'digest': task['digest'], 'revision': self.remote_revision})
        control = self.stop_control(folder)
        argv = ['/usr/bin/python3', '-I', str(control), 'supervise', str(folder)]
        internal = task['internal']
        internal.update(request_uuid=resource['id'], dispatch='submitting', argv=argv, dispatched_at=time.time(),
                        gpu_uuids=devices, return_protocol=1)
        internal['gpu_admission_sample_at'] = (resource.get('telemetry') or {}).get('at')
        task['public'].update(state='dispatching', phase='正在提交计算，等待投放回执',
                              request_uuid=resource['id'], phase_updated_at=now())
        atomic_json(folder/'run/approval.json', {'digest': task['digest'], 'approved_at': internal['approved_at'], 'gpu_uuids': devices})
        atomic_json(folder/'run/dispatch.json', {'task':task['id'],'digest':task['digest'],'request':resource['id'],'argv':argv})
        if not self.store.save(task):
            return
        # A crash after the command writes a job is reconciled by exact argv.
        try:
            job = self.platform.submit_job(resource['id'], argv, task['doc']['project'])
        except BaseException:
            self.refresh_task(task)
            raise
        internal.update(job_uuid=job, dispatch='submitted')
        task['public'].update(job_uuid=job, phase='等待 GPU 执行入口领取任务', phase_updated_at=now())
        atomic_json(folder/'run/dispatch.json', {'task':task['id'],'digest':task['digest'],'request':resource['id'],'job':job,'argv':argv})
        task['public']['events'].append('复用可用 GPU，完整流程已提交；每一步成功后才进入下一步')
        self.store.save(task)
        self.platform.begin_task_sampling(task)

    def tick(self):
        self.cpu_processes = {task_id: process for task_id, process in self.cpu_processes.items()
                              if process.poll() is None}
        for task in self.store.tasks():
            internal, public = task['internal'], task['public']
            if internal.get('owner_closed'):
                continue
            # blocked and ambiguous submissions still need receipt reconciliation.
            pending_stop = (internal.get('stop_requested_at') and not internal.get('stop_confirmed')
                            and public['state'] not in ['completed', 'cancelled'])
            legacy_terminal = (internal.get('job_uuid') and not internal.get('terminal_reconciled')
                               and public['state'] in ['failed', 'interrupted', 'stopped'])
            awaiting_closed_result = internal.get('execution_closure') and public['state'] == 'interrupted'
            if (public['state'] not in TERMINAL or public['state'] == 'blocked'
                    or internal.get('dispatch') in ['submitting', 'unknown'] or pending_stop
                    or legacy_terminal or awaiting_closed_result):
                self.refresh_task(task)
        # Synchronize authorization and order before any platform operation.
        self.sync()
        for task in self.store.tasks():
            self.reconcile_gpu(task)
            self.advance_cpu(task)
            self.process_stop(task)
        tasks = self.store.tasks()
        active = [t for t in tasks if gpu_work_pending(t) and not t['internal'].get('owner_closed')]
        pending = sorted([t for t in tasks if t['internal'].get('approved_at')
                          and not t['internal'].get('dispatch') and not t['internal'].get('job_uuid')
                          and t['public']['state'] in ['queued', 'waiting_gpu', 'checking_resources']], key=lambda t: t['internal']['position'])
        self.platform.refresh(active=bool(active or pending))
        self.record_release_intents(tasks)
        # One head per resource type, so a waiting H card request does not
        # hold up a 4090 task or the reverse. A lane's failure is reported
        # after the other lane has had its turn.
        heads, failure = {}, None
        for task in pending:
            heads.setdefault(lane_of(task), task)
        for task in heads.values():
            try:
                if self.start_head(task, active):
                    active.append(task)
            except QueueChanged:
                raise
            except Exception as error:
                failure = failure or error
        if failure:
            raise failure

    def start_head(self, task, active):
        if task['internal'].get('approval_receipt_id') and (
                task['internal'].get('approval_digest') != task['digest']
                or document_digest(task['doc']) != task['digest']):
            raise PlatformError('任务快照或资源预算已变化，无法按原对话授权启动')
        selection, reason = self.platform.select(task, active)
        if selection:
            self.dispatch(task, selection)
            return True
        previous = deepcopy(task)
        task['public'].update(state='waiting_gpu', phase=reason)
        self.save_if_changed(task, previous)
        if not any(lane_of(t) in (None, lane_of(task)) for t in active):
            request_id = self.platform.request(task)
            if request_id:
                previous = deepcopy(task)
                task['public'].update(phase=f'{reason}；GPU 申请 {request_id} 已保存，等待平台就绪通知',
                                      request_uuid=request_id)
                self.save_if_changed(task, previous)
        return False

    def record_release_intents(self, tasks):
        """Track the user's intent without pretending an unsupported release ran."""
        policy = self.store.metadata('resource_policy') or {}
        if not policy.get('release_when_queue_idle'):
            return
        # A failed/blocked submission may still be running. It must be reconciled
        # before any future release adapter can act on this intent.
        busy = any(t['internal'].get('approved_at') and (
            gpu_work_pending(t) or not t['internal'].get('gpu_return') and t['public']['state'] not in TERMINAL
        ) for t in tasks)
        changed = False
        for resource in self.platform.resources.values():
            if (not resource.get('owned_by_gpuq') or resource.get('ownership') == 'unknown'
                    or not resource.get('release_when_done') or resource['status'] == 'failed'):
                continue
            closed = allocation_closure(resource, resource['id'])
            intended = 'confirmed' if closed else 'armed' if busy else 'pending_interface'
            if resource.get('release', {}).get('state') == intended:
                continue
            reasons = {'armed': '等待已批准任务完成 GPU 阶段并确认归还设备',
                       'pending_interface': '释放意图已保存；成员端无主动释放入口，等待平台回收回执',
                       'confirmed': '平台已确认回收该实例'}
            release = {'state': intended, 'at': now(), 'released': intended == 'confirmed',
                       'reason': reasons[intended]}
            resource['release'] = release
            atomic_json(self.store.root/'release-intents'/(resource['id']+'.json'), {'request': resource['id'], **release})
            changed = True
        if changed:
            self.platform.persist()

    def automate(self):
        """Standing consents. A failure here must not hold up reconciliation."""
        message = None
        for run in (lambda: self.control.approve_ready(), AutoResume(self).process, TaskEvents(self).process):
            try:
                run()
            except Exception as error:
                message = redact(type(error).__name__+': '+str(error))[:400]
                if message != self.automation_error:
                    print('Queue automation: '+message, flush=True)
        self.automation_error = message

    def cycle(self):
        try:
            self.tick()
            self.error = None
            self.store.metadata('queue_last_success_at', now())
        except QueueChanged:
            pass
        except Exception as error:
            message = redact(str(error))[:400]
            if isinstance(error, FeishuAuthError):
                if self.platform.auth.get('code') != error.code:
                    self.platform.record_auth(error)
                message = '等待飞书本人授权，尚未投放计算。'+str(error)
            if message != self.error:
                print('Queue service: '+message, flush=True)
            self.error = message
            for task in self.store.tasks():
                if task['internal'].get('approved_at') and task['public']['state'] in ['queued', 'waiting_gpu', 'checking_resources']:
                    previous = deepcopy(task)
                    task['public']['phase'] = message if isinstance(error, FeishuAuthError) else 'GPU 申请或状态核查未完成；已暂停新增申请：'+message
                    self.save_if_changed(task, previous)
        if self._control is not None:
            self.automate()
        # tick publishes before platform I/O to read start decisions. Publish
        # again afterwards so failures and recovered states reach the UI now.
        self.checked_at = now()
        try:
            self.sync()
        except Exception as error:
            self.error = redact(str(error))[:400]
        atomic_json(self.store.root/'service-status.json', {'at': now(), 'error': self.error, 'pid': os.getpid()})

    def serve(self):
        lock = (self.store.root/'service.lock').open('a')
        fcntl.flock(lock, fcntl.LOCK_EX|fcntl.LOCK_NB)
        print('GPU queue service started; explicit start approval is required.', flush=True)
        while True:
            self.cycle()
            time.sleep(5)
