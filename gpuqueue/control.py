"""Local queue authority. Start approvals are separate from scheduler snapshots."""
import hashlib
import json
import os
import pwd
import time

from .core import Store, canonical, now, atomic_json, read_json, TERMINAL
from .resources import recover_closed_dispatch, terminal_time
from .resume import expires_at
from .task_status import STATE_PHASES, archived_progress, display_time, preparation_event

LIVE = {'ready', 'queued', 'waiting_gpu', 'checking_resources'}
DELETABLE = {'completed', 'cancelled', 'stopped', 'failed', 'interrupted'}
RETIRED_DRAFTS = {'superseded', 'withdrawn'}
STOPPABLE = LIVE | {'dispatching', 'starting', 'running', 'execution_unknown', 'blocked'}
MAY_EXECUTE = (STOPPABLE - LIVE) | {'stopping'}
EXCEPTION_STATES = {'failed', 'interrupted'}
OWNER_SETTLED_STATES = {'execution_unknown', 'stopping', 'blocked'}
EXECUTION_HEARTBEAT_TIMEOUT = 180
STOP_CONFIRM_SECONDS = 60
RECEIPT_GRACE_SECONDS = 600
OUTCOMES = {'withdraw': 'withdrawn', 'stop': 'stop_requested', 'close': 'review_closed'}

def execution_phase(task, internal):
    state = task['state']
    updated_at = task.get('phase_updated_at')
    if state in {'dispatching', 'starting', 'running', 'execution_unknown'}:
        task['request_uuid'] = internal.get('request_uuid') or task.get('request_uuid')
        task['job_uuid'] = internal.get('job_uuid') or task.get('job_uuid')
    if state == 'dispatching':
        if task.get('job_uuid'):
            task.update(queue_stage='waiting_claim', phase='等待 GPU 执行入口领取任务')
        else:
            reason = '正在提交计算，等待投放回执' if internal.get('dispatch') == 'submitting' else STATE_PHASES[state]
            task.update(queue_stage='compute_receipt', phase=reason)
        return updated_at or display_time(internal.get('dispatched_at')) or task['claimed_at']
    if state == 'stopping':
        return updated_at or task['stop_requested_at']
    if state in RETIRED_DRAFTS:
        task['phase'] = STATE_PHASES[state]
        return task.get('withdrawn_at')
    if state in DELETABLE | {'starting', 'running', 'blocked', 'execution_unknown', 'ready'}:
        reason = task.get('failureReason') if state in {'failed', 'interrupted', 'blocked', 'execution_unknown'} else None
        if state == 'running' and task.get('gpu_handoff'):
            reason = task.get('phase')
        task['phase'] = reason or STATE_PHASES[state]
    for record in reversed(task.get('step_records', [])):
        stamp = display_time(record.get('finished_at') or record.get('started_at'))
        if stamp:
            break
    else:
        stamp = None
    if state == 'cancelled':
        return task['stop_requested_at'] or updated_at
    if state == 'stopped':
        return task['stopped_at'] or updated_at or stamp
    if state == 'ready':
        return task.get('created_at')
    return updated_at or stamp or task['approved_at']


def pending_phase(head, resources, auth, replacement):
    resource = resources.get(head.get('request_uuid'), {})
    recorded = resource.get('recorded_phase')
    replacing = replacement and replacement.get('request') == head.get('request_uuid')
    head['queue_stage'] = 'checking_resources'
    if auth.get('state') == 'blocked':
        head.update(queue_stage='feishu_auth', phase='等待飞书本人授权，尚未投放计算。'+auth['message'],
                    phase_updated_at=auth.get('checked_at') or head['phase_updated_at'])
    elif replacing and (recorded == 'submitting' or
                        not resource and head['phase_updated_at'] == replacement.get('at')):
        head.update(queue_stage='replacement_submitting', phase_updated_at=replacement.get('at'))
    elif recorded in ('submitting', 'submission_unknown'):
        head['queue_stage'] = 'request_unknown'
        if replacing:
            head['phase'] = '旧 GPU 探测超时，补申请回执待核查。'+head['phase']
    elif resource.get('status') == 'ready' or (
            resource.get('status') == 'online' and
            -5 <= time.time()-(resource.get('telemetry') or {}).get('at', 0) < 90):
        head['queue_stage'] = 'resource_ready'
    elif recorded == 'submitted' and resource.get('status') == 'pending':
        if replacing:
            head.update(queue_stage='replacement_submitted', phase='旧 GPU 探测超时，已补申请一次。'+head['phase'])
        else:
            head['queue_stage'] = 'request_submitted'
    elif not replacement:
        kind = (head.get('resources') or {}).get('type')
        probes = [resource] if resource else resources.values()
        probes = [r for r in probes if r.get('status') not in {'closed', 'failed'}
                  and (not kind or r.get('type') == kind)]
        timeout = max((r['probe_timeout_at'] for r in probes if r.get('probe_timeout_at')), default=None)
        probing = max((r['probe_started_at'] for r in probes if r.get('probe_started_at')), default=None)
        if timeout and (not probing or timeout >= probing):
            head.update(queue_stage='probe_timeout', phase_updated_at=timeout)
            if '超时' not in head['phase']:
                head['phase'] = '旧 GPU 只读探测超时。'+head['phase']
        elif probing:
            head.update(queue_stage='probing', phase_updated_at=probing)
            head['phase'] = '正在探测已有 GPU。'+head['phase']

class ControlError(RuntimeError):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status

class QueueChanged(ControlError):
    pass

def ensure_stop_marker(store, task_id, digest, at):
    path = store.root/'tasks'/task_id/'run/stop.json'
    expected = {'task': task_id, 'digest': digest, 'at': at}
    try:
        marker = read_json(path)
    except ValueError:
        marker = None
    if isinstance(marker, dict) and all(marker.get(key) == value for key, value in expected.items()):
        return
    atomic_json(path, expected)

def may_execute(task, internal):
    return bool(task['claimed_at'] or internal.get('dispatch') or internal.get('job_uuid') or
                task['state'] in MAY_EXECUTE)

def unresolved_exception(state, internal):
    return (state in EXCEPTION_STATES and internal.get('job_uuid') and
            not internal.get('terminal_reconciled'))

def execution_attempt(task, internal):
    return {'claimed_at': task['claimed_at'], 'dispatched_at': internal.get('dispatched_at'),
            'request': internal.get('request_uuid'), 'job': internal.get('job_uuid'),
            'dispatch': internal.get('dispatch')}

def receipt_missing(task):
    """A finished task whose GPU return receipt never arrived.

    The owner may close it after a grace period. The allocation stays
    unverified (not reused) until the platform reports it closed; only the
    queue stops waiting on this task.
    """
    if task['state'] not in DELETABLE or task.get('gpu_handoff') != 'awaiting_receipt':
        return False
    current = time.time()
    stamp = terminal_time(task.get('phase_updated_at'), current)
    return stamp is not None and current - stamp >= RECEIPT_GRACE_SECONDS


def can_settle_exception(task, internal, resource):
    current = time.time()
    if receipt_missing(task):
        return True
    probe_timeout = resource.get('probe_timeout') or resource.get('probe_timeout_at')
    if task['state'] == 'stopping':
        stop_at = terminal_time(task['stop_requested_at'], current)
        return bool(stop_at and not task['stopped_at'] and (
            current - stop_at >= STOP_CONFIRM_SECONDS or internal.get('stop_dispatch') == 'unknown'
            or internal.get('stop_retry_consumed_at') is not None or probe_timeout))
    if task['state'] != 'execution_unknown':
        return task['state'] == 'blocked'
    if resource.get('status') in {'closed', 'failed'} or probe_timeout:
        return True
    # A new probe or fresh measurement is evidence that the resource is
    # still being checked. Keep the stop action while either is current.
    sample_at = (resource.get('telemetry') or {}).get('at')
    probe_at = (resource.get('probe') or {}).get('at') or resource.get('probe_started_at')
    if resource.get('status') == 'online' and not sample_at:
        return False
    if any(current - stamp < EXECUTION_HEARTBEAT_TIMEOUT
           for value in (sample_at, probe_at) if (stamp := terminal_time(value, current + 5)) is not None):
        return False
    heartbeat = (internal.get('runner_heartbeat_at') or internal.get('dispatched_at')
                 or task['claimed_at'] or task.get('phase_updated_at'))
    stamp = terminal_time(heartbeat, current)
    return stamp is not None and current - stamp >= EXECUTION_HEARTBEAT_TIMEOUT


def action_snapshot(task, internal, actor, resource):
    state = task['state']
    reconciled = (internal.get('terminal_reconciled') and internal.get('job_uuid') and
                  internal.get('dispatch') not in {'submitting', 'unknown'})
    if task['review_closed']:
        return None
    if (state == 'stopped' and task['stopped_at'] or state in EXCEPTION_STATES and reconciled
            or can_settle_exception(task, internal, resource)):
        action = 'close'
    elif not task['stop_requested_at'] and (state in STOPPABLE or unresolved_exception(state, internal)):
        action = 'stop' if may_execute(task, internal) else 'withdraw'
    else:
        return None
    snapshot = {'task': task['id'], 'digest': task['digest'], 'state': state, 'action': action,
                'approved_at': task['approved_at'], 'stop_requested_at': task['stop_requested_at'],
                'stopped_at': task['stopped_at'], 'attempt': execution_attempt(task, internal),
                'actor': actor}
    if action == 'close' and receipt_missing(task):
        snapshot['receipt_missing'] = True
    return snapshot

class Control:
    def __init__(self, store=None):
        self.store = store or Store()
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS controls (id TEXT PRIMARY KEY REFERENCES tasks(id), approved_at TEXT, claimed_at TEXT, position INTEGER NOT NULL DEFAULT 0)')
            columns = {r[1] for r in db.execute('PRAGMA table_info(controls)')}
            for column in ['stop_at', 'stopped_at', 'approval_receipt_id', 'approval_digest', 'approval_source']:
                if column not in columns:
                    db.execute('ALTER TABLE controls ADD COLUMN '+column+' TEXT')
            db.execute('CREATE TABLE IF NOT EXISTS queue_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
            db.execute("INSERT OR IGNORE INTO queue_meta VALUES ('revision','0')")
            db.execute('CREATE TABLE IF NOT EXISTS queue_audit (id INTEGER PRIMARY KEY,task_id TEXT,action TEXT NOT NULL,at TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS task_deletions (id TEXT PRIMARY KEY REFERENCES tasks(id),digest TEXT NOT NULL,deleted_at TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS task_action_receipts (token TEXT PRIMARY KEY,task_id TEXT NOT NULL REFERENCES tasks(id),receipt TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS resume_chain (id TEXT PRIMARY KEY REFERENCES tasks(id),root_id TEXT NOT NULL,previous_id TEXT NOT NULL,segment INTEGER NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS resume_stops (root_id TEXT PRIMARY KEY REFERENCES tasks(id),at TEXT NOT NULL)')
            db.execute('CREATE INDEX IF NOT EXISTS task_action_receipts_task ON task_action_receipts(task_id)')

    @staticmethod
    def owner():
        uid = os.geteuid()
        return {'uid': uid, 'account': pwd.getpwuid(uid).pw_name}

    @staticmethod
    def revision(db):
        return int(db.execute("SELECT value FROM queue_meta WHERE key='revision'").fetchone()[0])

    @staticmethod
    def read_heartbeat(db):
        row = db.execute("SELECT value FROM queue_meta WHERE key='heartbeat'").fetchone()
        return json.loads(row['value']) if row else None

    @classmethod
    def task_views(cls, db, snapshots, *, heartbeat=None, browser=False, existing_tables=None):
        """Project committed queue state without writing or initializing the database."""
        def rows(table, *, ordered=False):
            if existing_tables is not None and table not in existing_tables:
                return ()
            return db.execute(f'SELECT * FROM {table}' + (' ORDER BY rowid' if ordered else ''))

        hidden = {row['id'] for row in rows('task_deletions')}
        versions = {row['id']: row for row in rows('task_versions')}
        successors = {row['previous_id']: row['id'] for row in versions.values() if row['previous_id']}
        controls = {row['id']: dict(row) for row in rows('controls')}
        chains = {row['id']: row for row in rows('resume_chain')}
        resume_stops = {row['root_id']: row['at'] for row in rows('resume_stops')}
        tasks = []
        receipts = {}
        replacements = {}
        for row in rows('task_action_receipts', ordered=True):
            receipts.setdefault(row['task_id'], []).append(json.loads(row['receipt']))
        if browser:
            actor = cls.owner()
            allocation_records = {r['id']: r for r in (heartbeat or {}).get('resources', [])}
            row = db.execute("SELECT value FROM meta WHERE key='resources'").fetchone()
            if row:
                allocation_records.update(json.loads(row[0]) or {})
        for record in snapshots:
            task_id = record['id']
            task = dict(record['public'])
            internal = record['internal']
            if record.get('runtime_limit_seconds') is not None:
                task['runtime_limit_seconds'] = record['runtime_limit_seconds']
            replacement = internal.get('timeout_replacement')
            if replacement:
                replacements[task_id] = replacement
            snapshot_state = task['state']
            task.pop('queue_stage', None)
            control = controls.get(task_id, {})
            task.update(id=task_id, digest=record['digest'], approved_at=control.get('approved_at'),
                        claimed_at=control.get('claimed_at'), position=control.get('position') or 0,
                        stop_requested_at=control.get('stop_at'), stopped_at=control.get('stopped_at'))
            matches = [receipt for receipt in receipts.get(task_id, []) if receipt['digest'] == task['digest']]
            closed_at = next((r['at'] for r in reversed(matches) if r['outcome'] == 'review_closed'), None)
            task.update(review_closed=closed_at is not None, review_closed_at=closed_at)
            if task['approved_at'] and task['state'] == 'ready':
                task['state'] = 'queued'
            if task['claimed_at'] and task['state'] in LIVE:
                task['state'] = 'dispatching'
            if task['stop_requested_at'] and task['state'] != 'completed' and not internal.get('owner_closed'):
                was_stopping = task['state'] == 'stopping'
                # Persisted cancellations stay cancelled across scheduler syncs.
                task['state'] = ('stopped' if task['stopped_at'] else 'stopping'
                                 if may_execute(task, internal) else 'cancelled')
                if task['state'] == 'stopping' and (not was_stopping or not task.get('phase')):
                    task['phase'] = '停止状态待核查：'+task.get('failureReason', '原计算执行状态尚未确认')
            if control.get('approval_receipt_id'):
                task['approval_receipt_id'] = control['approval_receipt_id']
                task['approval_digest'] = control.get('approval_digest')
            if control.get('approval_source'):
                task['approval_source'] = control['approval_source']
            if policy := record.get('resume'):
                chain = chains.get(task_id)
                root = chain['root_id'] if chain else task_id
                approved = controls.get(root, {}).get('approved_at')
                task['resume'] = {
                    'root_id': root, 'segment': chain['segment'] if chain else 1,
                    'max_attempts': policy['max_attempts'], 'expires_days': policy['expires_days'],
                    'expires_at': expires_at(approved, policy).isoformat() if approved else None,
                    'stopped_at': resume_stops.get(root), 'result': internal.get('resume_result')}
            version = versions.get(task_id)
            if version and version['withdrawn_at']:
                task.update(state='withdrawn', withdrawn_at=version['withdrawn_at'])
            elif task_id in successors and task['state'] == 'ready':
                task['state'] = 'superseded'
            if task['state'] != snapshot_state:
                task.pop('phase_updated_at', None)
            task['phase_updated_at'] = execution_phase(task, internal)
            task['phase'] = task.get('phase') or STATE_PHASES.get(task['state'], task['state'])
            if closed_at:
                task.update(phase='已异常结案', phase_updated_at=closed_at)
            if not task.get('progress') and task['state'] in DELETABLE | {'starting', 'running', 'execution_unknown'}:
                task['progress'] = archived_progress(task.get('step_records', []), task['phase_updated_at'])
            if browser and task_id in hidden:
                # A cleaned-up record can still hold the queue while its GPU
                # receipt is missing. Expose only that close action for it.
                request = internal.get('request_uuid') or task.get('request_uuid')
                snapshot = action_snapshot(task, internal, actor, allocation_records.get(request, {}))
                if snapshot and snapshot.get('receipt_missing'):
                    token = hashlib.sha256(canonical(snapshot).encode()).hexdigest()
                    task['control_action'] = {**snapshot, 'token': token}
            if browser and task_id not in hidden:
                if isinstance(task.get('events'), list):
                    task['events'] = [preparation_event(event, task['state']) for event in task['events']]
                task['control_receipts'] = matches
                request = internal.get('request_uuid') or task.get('request_uuid')
                snapshot = action_snapshot(task, internal, actor, allocation_records.get(request, {}))
                if snapshot:
                    token = hashlib.sha256(canonical(snapshot).encode()).hexdigest()
                    task['control_action'] = {**snapshot, 'token': token}
                if task_id not in successors:
                    if cls._editable_draft(task, internal):
                        task['version_action'] = 'revise'
                    elif cls._retryable(task, internal):
                        task['version_action'] = 'retry'
                    if 'version_action' in task:
                        task['runtime_limit_editable'] = not record.get('has_cpu_cleanup')
            tasks.append(task)
        if versions:
            created_at = {task['id']: task.get('created_at') for task in tasks}
            ready = {task['id'] for task in tasks
                     if task['state'] == 'ready' and task['id'] not in hidden}
            latest = {}
            for task in tasks:
                task_id = task['id']
                version = versions.get(task_id)
                if not version and task_id not in successors:
                    continue
                trail = []
                leaf = task_id
                while leaf in successors and leaf not in latest:
                    trail.append(leaf)
                    leaf = successors[leaf]
                leaf = latest.get(leaf, leaf)
                latest.update(dict.fromkeys(trail, leaf))
                task.update(previous_task_id=version['previous_id'] if version else None,
                            version_relation=version['relation'] if version else None,
                            successor_task_id=successors.get(task_id), latest_task_id=leaf,
                            latest_ready_id=leaf if leaf in ready else None)
                if task['state'] == 'superseded':
                    task['phase_updated_at'] = created_at.get(successors.get(task_id))
        pending = sorted((task for task in tasks if task['id'] not in hidden
                          and task['approved_at'] and not task['claimed_at'] and task['state'] in LIVE),
                         key=lambda task: task['position'])
        if pending:
            resources = {r['id']: r for r in (heartbeat or {}).get('resources', [])}
            auth = (heartbeat or {}).get('feishu_auth') or {}
            heads = {}
            for task in pending:
                kind = (task.get('resources') or {}).get('type')
                head = heads.get(kind)
                if head is None:
                    heads[kind] = task
                    pending_phase(task, resources, auth, replacements.get(task['id']))
                else:
                    task.update(queue_stage='predecessor', phase=f"等待前序任务 {head['id']}。{head['phase']}",
                                phase_updated_at=head['phase_updated_at'] or task['phase_updated_at'])
        return tasks

    def _state(self, db, *, include_deleted=False, browser=False):
        snapshots = Store.view_snapshots(db, include_deleted=include_deleted)
        heartbeat = self.read_heartbeat(db)
        tasks = self.task_views(db, snapshots, heartbeat=heartbeat, browser=browser)
        tasks.sort(key=lambda task: task['position'])
        capabilities = {'task_delete': True, 'auto_mode': True, 'resume': True}
        if browser:
            capabilities['task_control_receipts'] = True
        return {'revision': self.revision(db), 'tasks': tasks, 'heartbeat': heartbeat, 'capabilities': capabilities,
                'auto_mode': self._auto_mode(db)}

    @staticmethod
    def audit_version(db, task_id, action):
        db.execute("UPDATE queue_meta SET value=CAST(value AS INTEGER)+1 WHERE key='revision'")
        db.execute('INSERT INTO queue_audit(task_id,action,at) VALUES (?,?,?)', (task_id, action, now()))

    @staticmethod
    def _has_execution(internal, task):
        keys = ('claimed_at', 'request_uuid', 'job_uuid', 'dispatch', 'stop_requested_at')
        return any(internal.get(key) or task.get(key) for key in keys)

    @staticmethod
    def check_version_digest(db, task_id, digest):
        row = db.execute('SELECT digest FROM tasks WHERE id=? AND NOT EXISTS '
                         '(SELECT 1 FROM task_deletions WHERE id=tasks.id)', (task_id,)).fetchone()
        if not row:
            raise ControlError('原任务不存在或已删除', 404)
        if row['digest'] != digest:
            raise QueueChanged('任务版本已变化，请刷新后查看')

    def check_version_parent(self, db, task_id, relation, *, online=False):
        task = next((t for t in self._state(db)['tasks'] if t['id'] == task_id), None)
        if task is None:
            raise ControlError('原任务不存在或已删除', 404)
        if task.get('successor_task_id'):
            raise ControlError(f"这一版已有后续版本。最新版本：{task['latest_task_id']}")
        internal = json.loads(db.execute('SELECT internal FROM tasks WHERE id=?', (task_id,)).fetchone()[0])
        if relation == 'revision':
            self._check_draft(task, internal, allow_withdrawn=not online)
        elif online:
            if not self._retryable(task, internal):
                raise ControlError('只有执行状态已确认的非完成任务可以提交重试')
        elif (task['state'] != 'failed' or internal.get('dispatch') in {'submitting', 'unknown'} or
              internal.get('stop_dispatch') in {'submitting', 'unknown'} or
              self._has_execution(internal, task) and not internal.get('terminal_reconciled')):
            raise ControlError('只有执行状态已确认的失败任务可以提交重试')

    @classmethod
    def _editable_draft(cls, task, internal, *, allow_withdrawn=False):
        return ((task['state'] == 'ready' or (allow_withdrawn and task['state'] == 'withdrawn'))
                and not (task['approved_at'] or internal.get('approved_at') or cls._has_execution(internal, task)))

    @classmethod
    def _retryable(cls, task, internal):
        state = task['state']
        if state not in {'failed', 'interrupted', 'stopped', 'cancelled'}:
            return False
        if task['review_closed']:
            return True
        uncertain = {'submitting', 'unknown'}
        if internal.get('dispatch') in uncertain or internal.get('stop_dispatch') in uncertain:
            return False
        if state == 'cancelled':
            return not may_execute(task, internal)
        return bool(internal.get('terminal_reconciled') or
                    state == 'stopped' and task['stopped_at'] or
                    not cls._has_execution(internal, task))

    def _check_draft(self, task, internal, *, allow_withdrawn=False):
        if not self._editable_draft(task, internal, allow_withdrawn=allow_withdrawn):
            raise ControlError('只有未获启动授权且尚未派发的草稿可以撤回或替换')

    def derive(self, task_id, digest, relation, overrides):
        with self.store.connect() as db:
            db.execute('BEGIN')
            self.check_version_digest(db, task_id, digest)
            parent = Store.decode(db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone())
        try:
            created, _ = self.store.derive(self, parent, relation, overrides)
        except ValueError as error:
            raise ControlError(str(error), 400) from None
        return {**self.state(), 'created_task_id': created['id']}

    def _check_delete(self, db, task):
        row = db.execute('SELECT internal FROM tasks WHERE id=?', (task['id'],)).fetchone()
        internal = json.loads(row['internal'])
        if (not task['review_closed']
                and (internal.get('dispatch') in {'submitting', 'unknown'} or unresolved_exception(task['state'], internal))
                and not (task['stop_requested_at'] and task['stopped_at'])):
            raise ControlError('执行状态尚未确认，不能删除此任务')
        if task['state'] not in DELETABLE and not (
                task['state'] == 'ready' and not task['approved_at'] and not task['claimed_at']):
            raise ControlError('请先停止任务，等待服务器确认结束后再删除')

    def _delete_records(self, db, tasks):
        at = now()
        for task in tasks:
            db.execute('INSERT INTO task_deletions VALUES (?,?,?)', (task['id'], task['digest'], at))
            db.execute('INSERT INTO queue_audit(task_id,action,at) VALUES (?,?,?)',
                       (task['id'], 'delete_record:'+task['digest'], at))
        if tasks:
            db.execute("UPDATE queue_meta SET value=CAST(value AS INTEGER)+1 WHERE key='revision'")
        return self._state(db, browser=True)

    def delete(self, task_id, digest):
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT digest FROM tasks WHERE id=?', (task_id,)).fetchone()
            if not row:
                raise ControlError('任务不存在', 404)
            if row['digest'] != digest:
                raise ControlError('任务版本已变化，请刷新后重试')
            if db.execute('SELECT 1 FROM task_deletions WHERE id=?', (task_id,)).fetchone():
                return self._state(db, browser=True)
            task = next(t for t in self._state(db)['tasks'] if t['id'] == task_id)
            self._check_delete(db, task)
            return self._delete_records(db, [task])

    def cleanup(self, ids, revision):
        # Explicit IDs bind deletion to the confirmation the user saw. Newly
        # completed tasks must not be swept into an already confirmed batch.
        if (not isinstance(ids, list) or not 1 <= len(ids) <= 250 or
                any(not isinstance(i, str) for i in ids) or len(set(ids)) != len(ids) or
                type(revision) is not int):
            raise ControlError('清理请求无效，请刷新后重试', 400)
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            state = self._state(db)
            if state['revision'] != revision:
                raise QueueChanged('任务列表已更新，请刷新后重新确认')
            current = {t['id']: t for t in state['tasks']}
            tasks = []
            for task_id in ids:
                task = current.get(task_id)
                if not task or (task['state'] not in {'completed', 'cancelled'} and not task['review_closed']):
                    raise QueueChanged('待清理任务的状态已变化，请刷新后重新确认')
                self._check_delete(db, task)
                tasks.append(task)
            return self._delete_records(db, tasks)

    def state(self, *, include_deleted=False):
        with self.store.connect() as db:
            db.execute('BEGIN')
            return self._state(db, include_deleted=include_deleted, browser=True)

    def start(self, task_id, digest):
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            state = self._state(db, browser=True)
            task = next((t for t in state['tasks'] if t['id'] == task_id), None)
            if not task:
                raise ControlError('任务不存在', 404)
            if task['digest'] != digest:
                raise ControlError('任务版本已变化，请刷新后查看')
            if task.get('successor_task_id'):
                raise ControlError(f"这一版已有后续版本。最新版本：{task['latest_task_id']}")
            if task['state'] in RETIRED_DRAFTS:
                raise ControlError('这一版草稿已撤回')
            if task['stop_requested_at']:
                raise ControlError('这一版任务已请求停止；再次运行请提交新版本')
            if task['approved_at']:
                return state
            if task['state'] != 'ready':
                raise ControlError('只有准备完成的任务可以启动')
            position = max((t['position'] for t in state['tasks']), default=0) + 1
            self._approve(db, task_id, digest, position, now())
            return self._state(db, browser=True)

    @staticmethod
    def _approve(db, task_id, digest, position, at, receipt_id=None, source=None):
        """Write an already validated approval inside the caller's transaction."""
        db.execute('''
            INSERT INTO controls(id,approved_at,position,approval_receipt_id,approval_digest,approval_source)
            VALUES (?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET approved_at=excluded.approved_at,
                position=excluded.position, approval_receipt_id=excluded.approval_receipt_id,
                approval_digest=excluded.approval_digest, approval_source=excluded.approval_source
        ''', (task_id, at, position, receipt_id, digest if receipt_id else None, source))
        action = 'chat_start:'+digest+':'+receipt_id if receipt_id else (source or 'browser')+'_start:'+digest
        db.execute("UPDATE queue_meta SET value=CAST(value AS INTEGER)+1 WHERE key='revision'")
        db.execute('INSERT INTO queue_audit(task_id,action,at) VALUES (?,?,?)', (task_id, action, at))

    @staticmethod
    def _auto_mode(db):
        row = db.execute("SELECT value FROM queue_meta WHERE key='auto_mode'").fetchone()
        return json.loads(row['value']) if row else {'enabled': False, 'changed_at': None}

    def set_auto(self, enabled):
        """The owner's standing consent, kept here so it holds with every client closed."""
        if type(enabled) is not bool:
            raise ControlError('请求格式无效', 400)
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if self._auto_mode(db)['enabled'] != enabled:
                at = now()
                db.execute("INSERT INTO queue_meta VALUES ('auto_mode',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                           (canonical({'enabled': enabled, 'changed_at': at}),))
                db.execute("UPDATE queue_meta SET value=CAST(value AS INTEGER)+1 WHERE key='revision'")
                db.execute('INSERT INTO queue_audit(action,at) VALUES (?,?)',
                           ('owner_auto_mode:'+('on' if enabled else 'off'), at))
            return self._state(db, browser=True)

    def approve_ready(self):
        """Auto mode: approve what waits for nothing but a start, oldest first."""
        with self.store.connect() as db:
            # Turning Auto mode off takes the same lock, so nothing starts after it.
            db.execute('BEGIN IMMEDIATE')
            if not self._auto_mode(db)['enabled']:
                return []
            tasks = self._state(db)['tasks']
            ready = sorted((t for t in tasks if t['state'] == 'ready' and not t['approved_at']
                            and not t['stop_requested_at'] and not t.get('successor_task_id')),
                           key=lambda t: t.get('created_at') or '')
            position = max((t['position'] for t in tasks), default=0)
            for offset, task in enumerate(ready, 1):
                self._approve(db, task['id'], task['digest'], position+offset, now(), source='auto')
            return [t['id'] for t in ready]

    @staticmethod
    def _chain(db, task_id):
        row = db.execute('SELECT * FROM resume_chain WHERE id=?', (task_id,)).fetchone()
        root = row['root_id'] if row else task_id
        approved = db.execute('SELECT approved_at FROM controls WHERE id=?', (root,)).fetchone()
        stopped = db.execute('SELECT at FROM resume_stops WHERE root_id=?', (root,)).fetchone()
        return {'root_id': root, 'segment': row['segment'] if row else 1,
                'previous_id': row['previous_id'] if row else None,
                'approved_at': approved['approved_at'] if approved else None,
                'stopped_at': stopped['at'] if stopped else None}

    def resume_chain(self, task_id):
        with self.store.connect() as db:
            return self._chain(db, task_id)

    def stop_resume(self, task_id, digest):
        """Withdraw the remaining automatic attempts; the running one continues."""
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            task = next((t for t in self._state(db)['tasks'] if t['id'] == task_id), None)
            if not task or not task.get('resume'):
                raise ControlError('任务不存在或未开启自动续跑', 404)
            if task['digest'] != digest:
                raise QueueChanged('任务版本已变化，请刷新后重试')
            at = now()
            if db.execute('INSERT OR IGNORE INTO resume_stops VALUES (?,?)', (task['resume']['root_id'], at)).rowcount:
                self.audit_version(db, task_id, 'owner_resume_stop:'+digest)
            return self._state(db, browser=True)

    def approve_resume(self, task_id, previous_id):
        """Extend the owner's start to the next segment of the identical task."""
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            state = self._state(db)
            tasks = {t['id']: t for t in state['tasks']}
            task, previous = tasks.get(task_id), tasks.get(previous_id)
            chain = self._chain(db, previous_id)
            if not task or not previous or task.get('previous_task_id') != previous_id:
                raise QueueChanged('续跑版本已变化')
            if task['approved_at']:
                return
            if task['state'] != 'ready' or task.get('successor_task_id'):
                raise ControlError('续跑版本已被撤回或修改')
            if chain['stopped_at'] or previous['stop_requested_at'] or not chain['approved_at']:
                raise ControlError('你已停止自动续跑')
            db.execute('INSERT INTO resume_chain VALUES (?,?,?,?)',
                       (task_id, chain['root_id'], previous_id, chain['segment']+1))
            position = max((t['position'] for t in state['tasks']), default=0) + 1
            self._approve(db, task_id, task['digest'], position, now(), source='resume')

    def settle_lost(self, task_id, digest, evidence):
        """Close an attempt the scheduler has shown to be gone, under the resume consent."""
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            task = next((t for t in self._state(db, include_deleted=True, browser=True)['tasks']
                         if t['id'] == task_id), None)
            snapshot = task.get('control_action') if task else None
            if (not snapshot or task['digest'] != digest or snapshot['action'] != 'close'
                    or snapshot['state'] != 'execution_unknown' or snapshot['stop_requested_at']):
                return False
            receipt = {**snapshot, 'at': now(), 'outcome': 'review_closed', 'evidence': evidence, 'automatic': True}
            self._settle_owner_close(db, receipt)
            db.execute('INSERT INTO task_action_receipts VALUES (?,?,?)', (snapshot['token'], task_id, canonical(receipt)))
            self.audit_version(db, task_id, 'auto_close:'+snapshot['token'])
            return True

    def reorder(self, ids, revision):
        if not isinstance(ids, list) or any(not isinstance(i,str) for i in ids) or len(set(ids)) != len(ids):
            raise ControlError('队列格式无效', 400)
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            current = self._state(db)
            eligible = {t['id'] for t in current['tasks'] if t['approved_at'] and not t['claimed_at'] and t['state'] in LIVE}
            if current['revision'] != revision or set(ids) != eligible:
                raise QueueChanged('队列已更新，请刷新后重试')
            for position, task_id in enumerate(ids):
                db.execute('UPDATE controls SET position=? WHERE id=?', (position, task_id))
            db.execute("UPDATE queue_meta SET value=CAST(value AS INTEGER)+1 WHERE key='revision'")
            db.execute('INSERT INTO queue_audit(action,at) VALUES (?,?)', ('browser_reorder:'+canonical(ids), now()))
            return self._state(db, browser=True)

    def claim(self, task_id, digest, revision):
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            state = self._state(db)
            task = next((t for t in state['tasks'] if t['id'] == task_id), None)
            if (not task or task['digest'] != digest or not task['approved_at'] or task['stop_requested_at'] or
                    task.get('successor_task_id') or task['state'] in RETIRED_DRAFTS):
                raise QueueChanged('尚未获得这一版任务的启动授权')
            if task.get('approval_receipt_id') and task.get('approval_digest') != digest:
                raise QueueChanged('任务版本与对话授权不匹配')
            if task['claimed_at']:
                return {'claimed': True, 'at': task['claimed_at']}
            if state['revision'] != revision:
                raise QueueChanged('队列刚刚变化，下一轮同步后继续')
            # Each resource type has its own head; see Service.tick.
            kind = (task.get('resources') or {}).get('type')
            eligible = [t for t in state['tasks'] if t['approved_at'] and not t['claimed_at'] and t['state'] in LIVE
                        and (t.get('resources') or {}).get('type') == kind]
            if not eligible or eligible[0]['id'] != task_id:
                raise QueueChanged('队列顺序已变化')
            at = now()
            db.execute('UPDATE controls SET claimed_at=? WHERE id=?', (at, task_id))
            db.execute("UPDATE queue_meta SET value=CAST(value AS INTEGER)+1 WHERE key='revision'")
            return {'claimed': True, 'at': at}

    def sync(self, heartbeat):
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("INSERT INTO queue_meta VALUES ('heartbeat',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (canonical({**heartbeat, 'at': now()}),))
            # Keep stop authorizations visible to the scheduler even when a
            # cancelled row was deleted before its next synchronization.
            return self._state(db, include_deleted=True)

    def stop(self, task_id, digest):
        """Trusted local entry point. Browser requests use confirm_action."""
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            state = self._state(db, browser=True)
            task = next((t for t in state['tasks'] if t['id'] == task_id), None)
            if not task:
                raise ControlError('任务不存在', 404)
            if task['digest'] != digest:
                raise ControlError('任务版本已变化，请刷新后重试')
            if task['state'] in TERMINAL - {'blocked'} or task['state'] in RETIRED_DRAFTS:
                return state
            at = task['stop_requested_at'] or now()
            if not task['stop_requested_at']:
                self._request_stop(db, task_id, digest, at)
        # Live control marker, separate from the immutable approved code.
        ensure_stop_marker(self.store, task_id, digest, at)
        return self.state()

    @staticmethod
    def _request_stop(db, task_id, digest, at):
        db.execute('INSERT INTO controls(id,stop_at) VALUES (?,?) ON CONFLICT(id) DO UPDATE SET stop_at=excluded.stop_at',
                   (task_id, at))
        db.execute("UPDATE queue_meta SET value=CAST(value AS INTEGER)+1 WHERE key='revision'")
        db.execute('INSERT INTO queue_audit(task_id,action,at) VALUES (?,?,?)',
                   (task_id, 'browser_stop:'+digest, at))

    def confirm_action(self, task_id, digest, action, token, evidence=None):
        if action not in OUTCOMES or not isinstance(token, str) or len(token) != 64:
            raise ControlError('需要本人确认当前任务状态，请刷新详情', 400)
        if action == 'close':
            if not isinstance(evidence, str) or not 1 <= len(evidence.strip()) <= 500 or '\0' in evidence:
                raise ControlError('请填写核查依据（1–500 字符）', 400)
            evidence = evidence.strip()
        elif evidence is not None:
            raise ControlError('当前操作无需核查说明', 400)
        with self.store.connect() as db:
            # Claim uses the same write lock. A withdrawal cannot change into
            # a stop request if the scheduler claims the task first.
            db.execute('BEGIN IMMEDIATE')
            saved = db.execute('SELECT receipt FROM task_action_receipts WHERE token=? AND task_id=?',
                               (token, task_id)).fetchone()
            if saved:
                receipt = json.loads(saved['receipt'])
                if (receipt['digest'] != digest or receipt['action'] != action or
                        receipt['actor'] != self.owner() or receipt.get('evidence') != evidence):
                    raise QueueChanged('已确认的操作与本次请求不一致，请刷新详情')
            else:
                state = self._state(db, browser=True, include_deleted=action == 'close')
                task = next((task for task in state['tasks'] if task['id'] == task_id), None)
                if not task:
                    raise ControlError('任务不存在', 404)
                snapshot = task.get('control_action')
                if not snapshot or (digest, action, token) != (task['digest'], snapshot['action'], snapshot['token']):
                    raise QueueChanged('任务状态或执行尝试已变化，请刷新后重新确认')
                at = now()
                receipt = {**snapshot, 'at': at, 'outcome': OUTCOMES[action]}
                if action == 'close':
                    receipt['evidence'] = evidence
                    if snapshot['state'] in OWNER_SETTLED_STATES or snapshot.get('receipt_missing'):
                        self._settle_owner_close(db, receipt)
                    db.execute("UPDATE queue_meta SET value=CAST(value AS INTEGER)+1 WHERE key='revision'")
                elif action == 'withdraw' and snapshot['state'] == 'ready':
                    internal = json.loads(db.execute('SELECT internal FROM tasks WHERE id=?', (task_id,)).fetchone()[0])
                    self._check_draft(task, internal)
                    db.execute('INSERT INTO task_versions(id,withdrawn_at) VALUES (?,?) '
                               'ON CONFLICT(id) DO UPDATE SET withdrawn_at=excluded.withdrawn_at', (task_id, at))
                    receipt['withdrawn_at'] = at
                    db.execute("UPDATE queue_meta SET value=CAST(value AS INTEGER)+1 WHERE key='revision'")
                else:
                    self._request_stop(db, task_id, digest, at)
                db.execute('INSERT INTO task_action_receipts VALUES (?,?,?)', (token, task_id, canonical(receipt)))
                db.execute('INSERT INTO queue_audit(task_id,action,at) VALUES (?,?,?)',
                           (task_id, 'owner_'+action+':'+token, at))
        if action != 'close' and not receipt.get('withdrawn_at'):
            ensure_stop_marker(self.store, task_id, digest, receipt['at'])
        return {**self.state(), 'receipt': receipt}

    def _settle_owner_close(self, db, receipt):
        task_id, at = receipt['task'], receipt['at']
        row = db.execute('SELECT public,internal FROM tasks WHERE id=?', (task_id,)).fetchone()
        public, internal = json.loads(row['public']), json.loads(row['internal'])
        prior = receipt['state']
        state = 'stopped' if prior == 'stopping' else prior if prior in DELETABLE else 'interrupted'
        if prior == 'stopping':
            db.execute('UPDATE controls SET stopped_at=? WHERE id=?', (at, task_id))
        public.update(state=state, phase='已异常结案', phase_updated_at=at)
        if receipt.get('receipt_missing'):
            public['gpu_handoff'] = 'owner_closed'
        for step in public.get('step_records', []):
            if step.get('state') == 'running':
                step['state'] = state
        internal.update(terminal_reconciled=True, owner_closed={
            'at': at, 'token': receipt['token'], 'actor': receipt['actor'], 'from_state': receipt['state'],
            **({'automatic': True} if receipt.get('automatic') else {}),
            **({'receipt_missing': True} if receipt.get('receipt_missing') else {}),
        })
        recover_closed_dispatch(self.store.root, {
            'id': task_id, 'digest': receipt['digest'], 'public': public, 'internal': internal})
        db.execute('UPDATE tasks SET public=?,internal=? WHERE id=?', (canonical(public), canonical(internal), task_id))

    def confirm_stop(self, task_id, digest, *, stop_at=None, evidence=None):
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT tasks.digest,controls.stop_at,controls.stopped_at FROM tasks JOIN controls ON tasks.id=controls.id WHERE tasks.id=?', (task_id,)).fetchone()
            if not row or row['digest'] != digest or not row['stop_at'] or (stop_at is not None and row['stop_at'] != stop_at):
                raise ControlError('没有对应的网页停止请求')
            if not row['stopped_at']:
                at = now()
                db.execute('UPDATE controls SET stopped_at=? WHERE id=?', (at, task_id))
                proof = {'stop_at': row['stop_at'], **(evidence or {})}
                db.execute('INSERT INTO queue_audit(task_id,action,at) VALUES (?,?,?)',
                           (task_id, 'worker_stop_confirmed:'+canonical(proof), at))

    def import_snapshot(self, snapshot):
        """One-shot migration; never replace subsequent local browser decisions."""
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT 1 FROM queue_meta WHERE key='migration'").fetchone():
                raise ControlError('迁移记录已导入，拒绝覆盖本地启动授权')
            if db.execute('SELECT COUNT(*) FROM controls').fetchone()[0]:
                raise ControlError('本地已有启动记录，不能覆盖')
            versioned = {task['id'] for task in self._state(db, include_deleted=True)['tasks']
                         if task.get('latest_task_id')}
            for remote in snapshot['tasks']:
                local = db.execute('SELECT digest FROM tasks WHERE id=?', (remote['id'],)).fetchone()
                if not local or local['digest'] != remote['digest']:
                    raise ControlError('迁移任务版本不匹配：'+remote['id'])
                if remote['id'] in versioned and (remote.get('approved_at') or remote.get('claimed_at')):
                    raise ControlError('不能为版本链中的任务导入启动授权：'+remote['id'])
                db.execute('INSERT INTO controls(id,approved_at,claimed_at,position) VALUES (?,?,?,?)', (remote['id'], remote.get('approved_at'), remote.get('claimed_at'), remote['position']))
            db.execute("UPDATE queue_meta SET value=? WHERE key='revision'", (str(snapshot['revision']),))
            db.execute("INSERT INTO queue_meta VALUES ('migration',?)", (canonical({'at':now(),'source':'retired-sites'}),))
            db.execute('INSERT INTO queue_audit(action,at) VALUES (?,?)', ('import_approved_snapshot', now()))
            return self._state(db)
