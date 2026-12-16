"""Continue an owner-approved task after its GPU instance reaches the platform limit."""
from datetime import datetime, timedelta, timezone
import glob
from pathlib import Path
import re
import time

from .core import HOME, atomic_json, now, read_json
from .resources import terminal_time

INSTANCE_LIMIT = 18*3600
# An exit this close to the limit is the platform's reclaim, not a task failure.
RECLAIM_WINDOW = INSTANCE_LIMIT - 1800
SILENCE = 900
MAX_ATTEMPTS = 5
MAX_DAYS = 7
CHECKPOINT_FILES = 20000


def validate_resume(value, project):
    if not isinstance(value, dict) or value.keys() - {'checkpoints', 'max_attempts', 'expires_days'}:
        raise ValueError('resume 只接受 checkpoints、max_attempts 和 expires_days')
    checkpoints = value.get('checkpoints')
    if not isinstance(checkpoints, list) or not 1 <= len(checkpoints) <= 20:
        raise ValueError('resume.checkpoints 需要 1–20 个检查点路径')
    paths = []
    for item in checkpoints:
        if not isinstance(item, str) or '\0' in item or '**' in item:
            raise ValueError('resume.checkpoints 必须是文件路径，可用 * 匹配，不支持 **')
        if '{outputs}' in item or '{code}' in item:
            raise ValueError('每一段续跑有自己的 {outputs} 和 {code}，检查点须写到 {project} 等固定目录')
        path = item.replace('{project}', str(project)).replace('{home}', str(HOME))
        fixed = re.split(r'[*?\[]', path, maxsplit=1)[0]
        if (not Path(path).is_absolute() or '{' in path or '..' in Path(path).parts
                or not Path(fixed).resolve().is_relative_to(HOME) or Path(fixed).resolve() == HOME):
            raise ValueError('resume.checkpoints 须为本人 HOME 子目录内的绝对路径')
        paths.append(path)
    attempts, days = value.get('max_attempts', MAX_ATTEMPTS), value.get('expires_days', MAX_DAYS)
    if type(attempts) is not int or not 1 <= attempts <= MAX_ATTEMPTS:
        raise ValueError(f'resume.max_attempts 必须是 1–{MAX_ATTEMPTS} 的整数')
    if type(days) is not int or not 1 <= days <= MAX_DAYS:
        raise ValueError(f'resume.expires_days 必须是 1–{MAX_DAYS} 的整数')
    return {'checkpoints': paths, 'max_attempts': attempts, 'expires_days': days}


def checkpoint_time(policy):
    latest = None
    for pattern in policy['checkpoints']:
        for count, name in enumerate(glob.iglob(pattern)):
            if count >= CHECKPOINT_FILES:
                break
            try:
                stamp = Path(name).stat().st_mtime
            except OSError:
                continue
            latest = max(latest or 0, stamp)
    return latest


def expires_at(approved_at, policy):
    start = datetime.fromisoformat(approved_at.replace('Z', '+00:00'))
    return start + timedelta(days=policy['expires_days'])


class AutoResume:
    """Runs inside the scheduler, so it needs neither the app nor an Agent."""
    def __init__(self, service):
        self.service = service
        self.store = service.store

    @property
    def control(self):
        return self.service.control

    def process(self):
        tasks = self.store.tasks()
        for task in tasks:
            internal, public = task['internal'], task['public']
            policy = task['doc'].get('resume')
            if (not policy or internal.get('resume_result') or not internal.get('approved_at')
                    or internal.get('stop_requested_at') or not internal.get('job_uuid')):
                continue
            if public['state'] == 'execution_unknown' and self.lost(task, tasks):
                if not self.settle(task):
                    continue
                task = self.store.get(task['id'])
                internal, public = task['internal'], task['public']
            if public['state'] != 'interrupted' or not internal.get('terminal_reconciled'):
                continue
            closed = internal.get('owner_closed')
            if closed and not closed.get('automatic'):
                continue
            if not closed and not self.reached_limit(task, tasks):
                self.finish(task, 'stopped', '任务在平台时限之前中断，需要先查明原因')
                continue
            self.continue_chain(task)

    def started(self, task, tasks):
        """Never earlier than the instance really started, so its age is a lower bound."""
        request = task['internal'].get('request_uuid')
        resource = self.service.platform.resources.get(request, {})
        stamps = [t['internal'].get('dispatched_at') for t in tasks if t['internal'].get('request_uuid') == request]
        stamps = [stamp for value in [resource.get('ready_at'), *stamps]
                  if (stamp := terminal_time(value, time.time())) is not None]
        return min(stamps, default=None)

    def heartbeat(self, task):
        try:
            status = read_json(self.store.root/'tasks'/task['id']/'run/status.json', {})
            return status.get('state'), terminal_time(status.get('updated_at'), time.time()+5)
        except (OSError, ValueError, AttributeError):
            return None, None

    def lost(self, task, tasks):
        """All of: past the platform limit, silent, and unanswered by a later read-only probe."""
        internal = task['internal']
        if internal.get('owner_closed') or internal.get('cpu_handoff') or internal.get('dispatch') != 'submitted':
            return False
        started = self.started(task, tasks)
        state, beat = self.heartbeat(task)
        current = time.time()
        if started is None or current-started < INSTANCE_LIMIT or state not in {'starting', 'running'} or beat is None:
            return False
        resource = self.service.platform.resources.get(internal['request_uuid'], {})
        probe = terminal_time((resource.get('probe_timeout') or {}).get('at'), current)
        return current-beat >= SILENCE and resource.get('status') == 'unknown' and probe is not None and probe > beat

    def settle(self, task):
        # Fence first. Should the instance come back, its supervisor reads this
        # marker and exits before it can write beside the next attempt.
        at = now()
        atomic_json(self.store.root/'tasks'/task['id']/'run/stop.json',
                    {'task': task['id'], 'digest': task['digest'], 'at': at, 'reason': 'auto_resume'})
        if self.heartbeat(task)[0] not in {'starting', 'running'}:
            return False
        return self.control.settle_lost(
            task['id'], task['digest'],
            '自动核查：实例已超过平台 18 小时时限，执行心跳停止超过 15 分钟，其后的只读探测无回应。')

    def reached_limit(self, task, tasks):
        started, (_, beat) = self.started(task, tasks), self.heartbeat(task)
        return started is not None and beat is not None and beat-started >= RECLAIM_WINDOW

    def continue_chain(self, task):
        policy = task['doc']['resume']
        chain = self.control.resume_chain(task['id'])
        checkpoint = checkpoint_time(policy)
        progressed = checkpoint is not None and checkpoint > task['internal'].get('dispatched_at', 0)
        previous = self.store.get(chain['previous_id']) if chain['previous_id'] else None
        stalled = (not progressed and previous is not None
                   and previous['internal'].get('resume_result', {}).get('progressed') is False)
        reason = ('你已停止自动续跑' if chain['stopped_at'] else
                  f"已自动续跑 {policy['max_attempts']} 次，达到上限" if chain['segment'] > policy['max_attempts'] else
                  '启动授权已过期' if datetime.now(timezone.utc) >= expires_at(chain['approved_at'], policy) else
                  '连续两段没有写入新的检查点' if stalled else None)
        if reason:
            return self.finish(task, 'stopped', reason, progressed)
        from .control import ControlError
        try:
            created = self.control.derive(task['id'], task['digest'], 'retry', {})['created_task_id']
            self.control.approve_resume(created, task['id'])
        except (ControlError, OSError) as error:
            return self.finish(task, 'stopped', '无法准备下一段：'+str(error), progressed)
        self.finish(task, 'resumed', f'已自动续跑，下一段为 {created}', progressed)

    def finish(self, task, state, reason, progressed=None):
        task['internal']['resume_result'] = {'state': state, 'reason': reason, 'progressed': progressed, 'at': now()}
        task['public']['events'].append(reason if state == 'resumed' else '自动续跑已停止：'+reason)
        self.store.save(task)
