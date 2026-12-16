"""Tell an external automation about tasks that need judgement, once each."""
import subprocess
import time

from .core import now
from .resources import terminal_time

MAX_REPAIRS = 2
RETRY_SECONDS = 300
GIVE_UP_SECONDS = 86400


class TaskEvents:
    """`event_command` in the private service config receives the event as argv.

    `gpu.failed` asks for a diagnosis. `gpu.attention` needs the owner. Neither
    carries any authority to start a task.
    """
    def __init__(self, service):
        self.service, self.store = service, service.store
        self.command = service.config.get('event_command')

    def process(self):
        if not self.command:
            return
        since = self.store.metadata('task_events_since')
        if since is None:
            # Only what ends from here on; history is not replayed at an upgrade.
            since = self.store.metadata('task_events_since', time.time())
        sent = self.store.metadata('task_events') or {}
        tasks = {task['id']: task for task in self.store.tasks()}
        with self.store.connect() as db:
            previous = {r['id']: r['previous_id'] for r in db.execute('SELECT id,previous_id FROM task_versions')}
            successors = {value for value in previous.values() if value}
        current = time.time()
        for task in tasks.values():
            event = self.event(task, tasks, previous)
            ended = terminal_time(task['public'].get('phase_updated_at'), current+5)
            if not event or ended is None or ended < since:
                continue
            record = sent.get(task['id']) or {'first': current, 'tried': 0}
            if (record.get('done') or current-record['tried'] < RETRY_SECONDS
                    or current-record['first'] > GIVE_UP_SECONDS):
                continue
            if task['id'] in successors:
                # Already being handled as a newer version.
                record['done'] = now()
            else:
                record['tried'] = current
                if self.send(task, *event):
                    record['done'] = now()
            sent[task['id']] = record
            self.store.metadata('task_events', sent)

    @staticmethod
    def event(task, tasks, previous):
        internal, public = task['internal'], task['public']
        result = internal.get('resume_result') or {}
        if result.get('state') == 'stopped':
            return 'gpu.attention', '自动续跑已停止：'+result['reason']
        if public['state'] != 'failed' or not internal.get('terminal_reconciled') or internal.get('stop_requested_at'):
            return None
        reason = public.get('failureReason') or '执行失败'
        repairs, parent = 0, previous.get(task['id'])
        while parent in tasks and tasks[parent]['public']['state'] == 'failed':
            repairs, parent = repairs+1, previous.get(parent)
        if repairs >= MAX_REPAIRS:
            return 'gpu.attention', f'已修复 {repairs} 次仍失败：'+reason
        return 'gpu.failed', reason

    def send(self, task, kind, reason):
        values = {'type': kind, 'id': kind+'-'+task['digest'], 'task': task['id'],
                  'summary': f"任务 {task['public']['name']}：{reason}"[:400].replace('\0', ' ')}
        argv = [values[part[1:-1]] if part[1:-1] in values and part == '{'+part[1:-1]+'}' else part
                for part in self.command]
        try:
            return subprocess.run(argv, cwd=self.store.root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, timeout=20).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
