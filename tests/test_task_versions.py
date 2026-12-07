from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
import http.client
import io
import json
from pathlib import Path
import shutil
import socket
import tempfile
from threading import Barrier, Event, Thread, current_thread
import unittest
from unittest.mock import Mock, patch

from gpuqueue import cli
from gpuqueue.control import Control, ControlError
from gpuqueue.core import Store
from gpuqueue.service import Service
from gpuqueue.web import Handler, Server


class TaskVersionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.project = self.home / 'project'
        self.project.mkdir()
        self.code = self.project / 'sample.py'
        self.code.write_text('print("original")\n')
        self.store = Store(self.home / 'state')
        self.control = Control(self.store)
        self.manifest = {
            'title': 'Synthetic version fixture',
            'project': str(self.project),
            'code_files': ['sample.py'],
            'steps': [{'argv': ['/usr/bin/python3', '{code}/sample.py']}],
        }
        home = patch('gpuqueue.core.HOME', self.home)
        home.start()
        self.addCleanup(home.stop)

    def submit(self, **kwargs):
        return self.store.submit(self.manifest, **kwargs)[0]

    def folder(self, task):
        return self.store.root / 'tasks' / task['id']

    def tasks(self):
        return {task['id']: task for task in Control(self.store).state()['tasks']}

    def action(self, name, task):
        return getattr(self.control, name)(task['id'], task['digest'])

    def derive(self, task, relation='revision', **overrides):
        return self.control.derive(task['id'], task['digest'], relation, overrides)

    def test_online_revision_preserves_fixed_snapshot_and_approval_boundary(self):
        old = self.submit()
        self.code.unlink()
        self.project.rmdir()
        options = {'title': '  Revised fixture  ', 'description': 'Changed metadata',
                   'resources': {'gpus': 8, 'memory_gb': 12.5, 'estimated_hours': 2/60,
                                 'type': '4090联网'}, 'runtime_limit_seconds': 64799}
        result = self.derive(old, **options)
        new = self.store.get(result['created_task_id'])
        self.assertEqual(self.derive(old, **options), result)
        self.assertEqual(result['revision'], 1)
        self.assertNotEqual(old['doc']['submission_key'], new['doc']['submission_key'])
        for field in ('project', 'steps', 'files', 'inputs', 'runner_sha256', 'runtimes'):
            self.assertEqual(new['doc'][field], old['doc'][field])
        self.assertEqual(new['doc']['title'], 'Revised fixture')
        self.assertEqual(new['doc']['resources'], options['resources'])
        self.assertEqual(new['doc']['runtime_limit_seconds'], 64799)
        self.assertEqual((self.folder(new) / 'code/sample.py').read_bytes(),
                         (self.folder(old) / 'code/sample.py').read_bytes())
        views = self.tasks()
        self.assertEqual(views[old['id']]['state'], 'superseded')
        self.assertEqual(views[new['id']]['version_action'], 'revise')
        self.assertEqual(views[new['id']]['state'], 'ready')
        self.assertIsNone(views[new['id']]['approved_at'])
        self.assertIsNone(views[new['id']]['claimed_at'])
        self.assertEqual(list((self.folder(new) / 'run').iterdir()), [])
        with self.assertRaises(ControlError):
            self.action('start', old)
        with self.assertRaises(ControlError):
            self.control.start(new['id'], old['digest'])
        self.action('start', new)
        self.assertEqual(self.derive(old, **options)['created_task_id'], new['id'])

    def test_online_override_validation_rejects_execution_fields_and_invalid_values(self):
        old = self.submit()
        invalid = [
            {'steps': []}, {'argv': []}, {'project': '/fixture'}, {'files': {}},
            {'inputs': []}, {'code_files': []}, {'submission_key': 'fixture'},
            {'resources': {'argv': []}}, {'resources': []}, {'resources': {'gpus': 9}},
            {'resources': {'gpus': 0}}, {'resources': {'gpus': True}}, {'resources': {'gpus': 2.5}},
            {'resources': {'memory_gb': float('nan')}}, {'resources': {'memory_gb': True}},
            {'resources': {'memory_gb': float('inf')}}, {'resources': {'memory_gb': 0}},
            {'resources': {'estimated_hours': 0.01}}, {'resources': {'estimated_hours': 18}},
            {'resources': {'type': 'unknown'}}, {'title': ' '}, {'title': 'x' * 161},
            {'description': '\0'}, {'runtime_limit_seconds': 64800},
            {'runtime_limit_seconds': False}, {'runtime_limit_seconds': -1},
        ]
        for overrides in invalid:
            with self.subTest(overrides=overrides), self.assertRaises(ControlError) as error:
                self.derive(old, **overrides)
            self.assertEqual(error.exception.status, 400)
        with self.assertRaises(ControlError) as error:
            self.control.derive(old['id'], '0'*64, 'revision', {})
        self.assertEqual(error.exception.status, 409)
        self.assertEqual(self.tasks()[old['id']]['state'], 'ready')
        self.assertEqual(len(self.store.tasks()), 1)

    def test_online_hard_limit_respects_cpu_cleanup_and_fixed_inputs(self):
        self.manifest['steps'][0]['outputs'] = ['{outputs}/fixture.txt']
        self.manifest['steps'].append({'executor': 'cpu', 'argv': ['/usr/bin/python3', '{code}/sample.py']})
        cpu = self.submit()
        self.assertFalse(self.tasks()[cpu['id']]['runtime_limit_editable'])
        with self.assertRaisesRegex(ControlError, 'CPU'):
            self.derive(cpu, runtime_limit_seconds=10)
        self.manifest['steps'].pop()
        fixed = self.project / 'data.txt'
        fixed.write_text('fixture')
        self.manifest.update(schema_version=3, runtime_limit_seconds=10, inputs=[str(fixed)])
        self.manifest['steps'][0]['argv'].append('{input:1}')
        parent = self.submit()
        with self.assertRaisesRegex(ControlError, '保留运行硬时限'):
            self.derive(parent, runtime_limit_seconds=None)
        fixed.write_text('changed')
        with self.assertRaisesRegex(ControlError, '固定输入'):
            self.derive(parent, title='Still a draft')

    def test_online_copy_rejects_corrupt_code_runner_and_manifest(self):
        old = self.submit()
        for name in ('code/sample.py', 'runner.py', 'manifest.json'):
            path = self.folder(old) / name
            original = path.read_bytes()
            path.chmod(0o600)
            with self.subTest(name=name):
                try:
                    path.write_bytes(b'corrupted fixture')
                    with self.assertRaises(ControlError):
                        self.derive(old)
                finally:
                    path.write_bytes(original)
            self.assertEqual(list(self.folder(old).parent.iterdir()), [self.folder(old)])
        self.assertEqual(self.tasks()[old['id']]['state'], 'ready')

    def test_online_retry_requires_terminal_evidence_and_creates_an_unapproved_draft(self):
        for state in ('completed', 'failed', 'interrupted', 'stopped', 'cancelled', 'blocked'):
            with self.subTest(state=state):
                self.manifest['title'] = 'Synthetic ' + state
                old = self.submit()
                old['public']['state'] = state
                if state == 'failed':
                    old['internal'].update(dispatch='unknown', job_uuid='fixture-job')
                self.store.save(old)
                if state in {'completed', 'failed', 'blocked'}:
                    with self.assertRaises(ControlError):
                        self.derive(old, 'retry')
                    if state == 'completed':
                        continue
                    if state == 'failed':
                        old['internal'].update(dispatch='submitted', terminal_reconciled=True)
                        self.store.save(old)
                    else:
                        self.control.confirm_action(old['id'], old['digest'], 'close',
                                                    self.confirmation(old), 'Synthetic evidence')
                result = self.derive(old, 'retry')
                new = self.tasks()[result['created_task_id']]
                self.assertEqual(self.derive(old, 'retry')['created_task_id'], new['id'])
                self.assertEqual(new['previous_task_id'], old['id'])
                self.assertEqual(new['version_relation'], 'retry')
                self.assertEqual(new['state'], 'ready')
                self.assertIsNone(new['approved_at'])
                self.assertIsNone(new['claimed_at'])
                with self.assertRaises(ControlError):
                    self.derive(old, 'retry', title='Another retry')

    def test_concurrent_online_versions_converge_or_conflict(self):
        for titles in [('One draft', 'One draft'), ('First edit', 'Second edit')]:
            with self.subTest(titles=titles):
                self.manifest['title'] = titles[0]
                old = self.submit()
                gate = Barrier(2)
                copy = shutil.copy2

                def pause_copy(source, target):
                    if source == self.folder(old) / 'code/sample.py':
                        gate.wait(timeout=10)
                    return copy(source, target)

                def revise(title):
                    try:
                        return self.derive(old, title=title)['created_task_id']
                    except ControlError as error:
                        self.assertEqual(error.status, 409)
                        return None

                with patch('gpuqueue.core.shutil.copy2', side_effect=pause_copy), ThreadPoolExecutor(max_workers=2) as pool:
                    first, second = pool.map(revise, titles)
                self.assertEqual(first == second, titles[0] == titles[1])
                self.assertEqual(self.tasks()[old['id']]['successor_task_id'], first or second)
                self.assertFalse(list(self.folder(old).parent.glob('.prepare-*')))

    def confirmation(self, task):
        return self.tasks()[task['id']]['control_action']['token']

    def withdraw(self, task, token):
        return self.control.confirm_action(task['id'], task['digest'], 'withdraw', token)

    def test_preparation_event_uses_projected_state_and_keeps_the_saved_history(self):
        task = self.submit()
        task_id = task['id']
        passed = 'CPU 准备检查已通过'
        waiting = '准备检查已通过，等待点击开始'
        self.assertIn(passed, task['public']['events'])
        self.assertIn(waiting, self.tasks()[task_id]['events'])

        legacy = 'CPU 准备检查通过，等待你在网页点击开始'
        history = ['代码和配置已固定版本', legacy]
        task['public']['events'] = history
        for state in ('ready', 'running', 'completed', 'failed'):
            with self.subTest(state=state):
                task['public']['state'] = state
                self.store.save(task)
                view = self.tasks()[task_id]
                self.assertEqual(view['events'], [history[0], waiting if state == 'ready' else passed])
                self.assertEqual(view['checks'], task['public']['checks'])
                self.assertEqual(self.store.get(task_id)['public']['events'], history)
        task['public']['state'] = 'ready'
        self.store.save(task)
        stamp = '2026-12-04T04:16:25.499541+00:00'
        with patch('gpuqueue.control.now', return_value=stamp):
            self.withdraw(task, self.confirmation(task))
        view = self.tasks()[task_id]
        self.assertEqual(view['state'], 'withdrawn')
        self.assertEqual(view['events'], [history[0], passed])
        self.assertEqual(view['control_receipts'][0]['at'], stamp)
        self.assertEqual(self.store.get(task_id)['public']['events'], history)

    def test_legacy_ready_replaced_with_durable_history_and_distinct_approval(self):
        old = self.submit()
        old_folder = self.folder(old)
        original_plan = (old_folder / 'manifest.json').read_bytes()
        # Start from a pre-upgrade task database.
        with self.store.connect() as db:
            db.execute('DROP TABLE task_versions')
        self.store = Store(self.store.root)
        self.control = Control(self.store)
        old_confirmation = self.confirmation(old)
        self.code.write_text('print("corrected")\n')
        new = self.submit(replaces=old['id'])
        again, created = self.store.submit(self.manifest, replaces=old['id'])
        self.assertEqual(again, new)
        self.assertFalse(created)

        tasks = self.tasks()
        self.assertEqual(tasks[old['id']]['state'], 'superseded')
        self.assertNotIn('control_action', tasks[old['id']])
        with self.assertRaises(ControlError):
            self.withdraw(old, old_confirmation)
        self.assertEqual(tasks[old['id']]['successor_task_id'], new['id'])
        self.assertEqual(tasks[old['id']]['latest_ready_id'], new['id'])
        self.assertEqual(tasks[new['id']]['previous_task_id'], old['id'])
        self.assertEqual(tasks[new['id']]['version_relation'], 'revision')
        self.assertEqual((old_folder / 'manifest.json').read_bytes(), original_plan)
        self.assertIn('original', (old_folder / 'code/sample.py').read_text())
        self.assertIn('corrected', (self.folder(new) / 'code/sample.py').read_text())
        with self.assertRaisesRegex(ControlError, new['id']):
            self.action('start', old)
        with self.assertRaises(ControlError):
            self.control.start(new['id'], old['digest'])
        platform = Mock()
        platform.resources = {}
        Service({}, self.store, platform).tick()
        platform.request.assert_not_called()
        platform.select.assert_not_called()
        platform.submit_job.assert_not_called()
        self.action('start', new)
        tasks = self.tasks()
        self.assertIsNone(tasks[old['id']]['approved_at'])
        self.assertIsNone(tasks[old['id']]['latest_ready_id'])
        self.assertIsNotNone(tasks[new['id']]['approved_at'])

    def test_dispatching_task_preserves_original_authorization_and_receipt(self):
        old = self.submit()
        confirmation = self.confirmation(old)
        approved = self.action('start', old)
        receipt = self.control.claim(old['id'], old['digest'], approved['revision'])
        marker = self.folder(old) / 'run/dispatch.json'
        marker.write_text('synthetic dispatch record')
        for action in ('replaces', 'retry_of'):
            with self.subTest(action=action), self.assertRaises(ControlError):
                self.submit(**{action: old['id']})
        with self.assertRaises(ControlError):
            self.withdraw(old, confirmation)
        self.assertEqual(self.control.claim(old['id'], old['digest'], approved['revision']), receipt)
        self.assertEqual(self.tasks()[old['id']]['state'], 'dispatching')
        self.assertEqual(marker.read_text(), 'synthetic dispatch record')
        self.assertEqual(len(self.store.tasks()), 1)

    def test_failed_task_retry_preserves_history_and_waits_for_its_own_digest(self):
        old = self.submit()
        state = self.action('start', old)
        self.control.claim(old['id'], old['digest'], state['revision'])
        old['public'].update(state='failed', step_records=[{'state': 'failed', 'log': 'synthetic log'}])
        old['internal'].update(dispatch='submitted', job_uuid='fixture-job')
        self.store.save(old)
        log = self.folder(old) / 'run/step-0.log'
        log.write_text('synthetic log')
        with self.assertRaisesRegex(ControlError, '已确认'):
            self.submit(retry_of=old['id'])
        old['internal']['terminal_reconciled'] = True
        self.store.save(old)

        new = self.submit(retry_of=old['id'])
        self.assertNotEqual(old['digest'], new['digest'])
        tasks = self.tasks()
        self.assertEqual(tasks[old['id']]['state'], 'failed')
        self.assertEqual(tasks[old['id']]['step_records'][0]['log'], 'synthetic log')
        self.assertEqual(tasks[old['id']]['latest_ready_id'], new['id'])
        self.assertEqual(tasks[new['id']]['version_relation'], 'retry')
        self.assertIsNone(tasks[new['id']]['approved_at'])
        self.assertIsNone(tasks[new['id']]['claimed_at'])
        self.assertEqual(log.read_text(), 'synthetic log')
        self.assertEqual(list((self.folder(new) / 'run').iterdir()), [])
        with self.assertRaises(ControlError):
            self.control.start(new['id'], old['digest'])
        self.action('start', new)
        self.assertIsNotNone(self.tasks()[new['id']]['approved_at'])
        self.assertEqual(self.store.get(old['id']), old)

    def test_chain_latest_survives_withdrawal_and_a_later_revision(self):
        first = self.submit()
        second = self.submit(replaces=first['id'])
        confirmation = self.confirmation(second)
        state = self.withdraw(second, confirmation)
        self.assertEqual(self.withdraw(second, confirmation), state)
        self.assertEqual(state['receipt']['outcome'], 'withdrawn')
        self.assertEqual(self.tasks()[second['id']]['control_receipts'], [state['receipt']])
        self.assertFalse((self.folder(second) / 'run/stop.json').exists())
        self.assertIsNone(self.tasks()[first['id']]['latest_ready_id'])
        with self.assertRaises(ControlError):
            self.action('start', second)
        third = self.submit(replaces=second['id'])
        tasks = self.tasks()
        self.assertEqual(tasks[second['id']]['state'], 'withdrawn')
        for task in tasks.values():
            self.assertEqual(task['latest_task_id'], third['id'])
            self.assertEqual(task['latest_ready_id'], third['id'])
        with self.assertRaisesRegex(ControlError, third['id']):
            self.action('start', first)

    def test_withdraw_and_start_use_the_same_transaction_lock(self):
        old = self.submit()
        confirmation = self.confirmation(old)
        gate = Barrier(2)

        def attempt(action):
            gate.wait(timeout=10)
            try:
                if action == 'withdraw':
                    self.withdraw(old, confirmation)
                else:
                    self.action('start', old)
            except ControlError:
                return False
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            start = pool.submit(attempt, 'start')
            withdraw = pool.submit(attempt, 'withdraw')
            started = start.result(timeout=10)
            withdrew = withdraw.result(timeout=10)
        self.assertNotEqual(started, withdrew)
        state = self.control.state()
        self.assertEqual(state['revision'], 1)
        self.assertEqual(state['tasks'][0]['state'], 'queued' if started else 'withdrawn')
        self.assertEqual(bool(state['tasks'][0]['approved_at']), started)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM queue_audit').fetchone()[0], 1)

    def test_start_during_snapshot_copy_beats_revision_without_leaving_a_child(self):
        old = self.submit()
        entered, resume = Event(), Event()
        copy = shutil.copy2
        submitter = current_thread()

        def pause_copy(*args, **kwargs):
            if current_thread() is not submitter and not entered.is_set():
                entered.set()
                if not resume.wait(10):
                    raise TimeoutError('start did not complete')
            return copy(*args, **kwargs)

        with patch('gpuqueue.core.shutil.copy2', side_effect=pause_copy), ThreadPoolExecutor(max_workers=1) as pool:
            revision = pool.submit(self.submit, replaces=old['id'])
            try:
                self.assertTrue(entered.wait(10))
                self.action('start', old)
            finally:
                resume.set()
            with self.assertRaises(ControlError):
                revision.result(timeout=10)
        self.assertEqual(self.tasks()[old['id']]['state'], 'queued')
        self.assertEqual(list(self.folder(old).parent.iterdir()), [self.folder(old)])

    def test_failed_copy_leaves_original_draft_actionable(self):
        old = self.submit()
        with patch('gpuqueue.core.shutil.copy2', side_effect=OSError('fixture copy failed')):
            with self.assertRaisesRegex(OSError, 'fixture copy'):
                self.submit(replaces=old['id'])
        self.assertEqual(self.tasks()[old['id']]['state'], 'ready')
        self.assertEqual(list(self.folder(old).parent.iterdir()), [self.folder(old)])

    def test_competing_revisions_publish_only_one_successor(self):
        old = self.submit()
        gate = Barrier(2)
        copy = shutil.copy2

        def pause_copy(source, target):
            if source == self.code:
                gate.wait(timeout=10)
            return copy(source, target)

        def revise(title):
            try:
                return self.store.submit({**self.manifest, 'title': title}, replaces=old['id'])[0]
            except ControlError:
                return None

        with patch('gpuqueue.core.shutil.copy2', side_effect=pause_copy), ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(revise, ['Synthetic revision one', 'Synthetic revision two']))
        winners = [task for task in results if task is not None]
        self.assertEqual(len(winners), 1)
        winner = winners[0]
        self.assertEqual(self.tasks()[old['id']]['latest_ready_id'], winner['id'])
        self.assertCountEqual(self.folder(old).parent.iterdir(), [self.folder(old), self.folder(winner)])

    def test_snapshot_import_cannot_authorize_a_retired_or_replacement_draft(self):
        old = self.submit()
        new = self.submit(replaces=old['id'])
        before = self.control.state()
        for task in (new, old):
            snapshot = {'revision': 100, 'tasks': [
                {'id': task['id'], 'digest': task['digest'], 'approved_at': 'test approval', 'position': 0},
            ]}
            with self.subTest(task=task['id']), self.assertRaisesRegex(ControlError, '版本链'):
                self.control.import_snapshot(snapshot)
        self.assertEqual(self.control.state(), before)

    def test_cli_submits_withdraws_and_reports_latest_version(self):
        old = self.submit()
        manifest = self.home / 'manifest.json'
        manifest.write_text(json.dumps(self.manifest))

        def invoke(*args):
            output = io.StringIO()
            with patch('gpuqueue.cli.DEFAULT_ROOT', self.store.root), redirect_stdout(output):
                if args[0] == 'status':
                    cli.main(args)
                else:
                    with patch('gpuqueue.cli.Store', return_value=self.store):
                        cli.main(args)
            return json.loads(output.getvalue())

        new = invoke('submit', '--manifest', str(manifest), '--replaces', old['id'])
        old_view = invoke('status', old['id'])[0]
        self.assertEqual(old_view['latest_ready_id'], new['task_id'])
        self.assertEqual(old_view['state'], 'superseded')
        self.assertEqual(old_view['phase'], '已被替代')
        self.assertEqual(old_view['phase_updated_at'], self.store.get(new['task_id'])['public']['created_at'])
        self.assertNotIn('control_action', old_view)
        self.assertEqual(old_view['gpu']['allocations'], [])
        token = invoke('status', new['task_id'])[0]['control_action']['token']
        result = invoke('withdraw', new['task_id'], '--digest', new['digest'], '--confirmation', token)
        self.assertEqual(result['state'], 'withdrawn')
        self.assertEqual(result['receipt']['token'], token)
        self.assertIsNone(invoke('status', old['id'])[0]['latest_ready_id'])
        new_view = invoke('status', new['task_id'])[0]
        self.assertEqual(new_view['state'], 'withdrawn')
        self.assertEqual(new_view['phase'], '已撤回')
        self.assertEqual(new_view['phase_updated_at'], new_view['withdrawn_at'])
        self.assertEqual(new_view['control_receipts'], [result['receipt']])
        self.assertEqual(new_view['gpu']['allocations'], [])

    def test_status_does_not_create_or_upgrade_a_queue(self):
        task = self.submit()
        with self.store.connect() as db:
            for table in ('controls', 'task_deletions', 'task_versions', 'task_action_receipts'):
                db.execute(f'DROP TABLE {table}')
        database = self.store.root / 'queue.sqlite3'
        original = database.read_bytes()
        missing = self.home / 'missing'
        with patch.object(Control, '__init__', side_effect=AssertionError('status initialized queue controls')):
            with patch('gpuqueue.cli.DEFAULT_ROOT', missing), redirect_stdout(io.StringIO()) as output:
                cli.main(['status'])
            self.assertEqual(json.loads(output.getvalue()), [])
            with patch('gpuqueue.cli.DEFAULT_ROOT', self.store.root), redirect_stdout(io.StringIO()) as output:
                cli.main(['status', task['id']])
        view, = json.loads(output.getvalue())
        self.assertEqual(view['state'], 'ready')
        self.assertEqual(view['control_action']['digest'], task['digest'])
        self.assertEqual(database.read_bytes(), original)
        self.assertFalse(missing.exists())

    def test_http_binds_withdrawal_to_origin_digest_and_confirmation(self):
        old = self.submit()
        new = self.submit(replaces=old['id'])
        socket_dir = tempfile.TemporaryDirectory(dir='/tmp')
        self.addCleanup(socket_dir.cleanup)
        path = str(Path(socket_dir.name) / 'web.sock')
        host = '127.0.0.1:8790'
        headers = {'Content-Type': 'application/json', 'X-GPUQ-Action': '1', 'Origin': 'http://' + host}

        class Connection(http.client.HTTPConnection):
            def connect(connection):
                connection.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                connection.sock.settimeout(5)
                connection.sock.connect(path)

        def post(task, action, digest, *, confirmation=None, request_headers=headers):
            connection = Connection(host)
            try:
                body = json.dumps({'digest': digest, 'confirmation': confirmation}) if digest is not None else None
                connection.request('POST', f"/api/tasks/{task['id']}/{action}",
                                   body, request_headers)
                response = connection.getresponse()
                return response.status, json.loads(response.read())
            finally:
                connection.close()

        with Server(path, Handler) as server:
            server.control = self.control
            worker = Thread(target=server.serve_forever)
            worker.start()
            try:
                status, error = post(old, 'start', old['digest'])
                self.assertEqual(status, 409)
                self.assertIn(new['id'], error['error'])
                # Origin is rejected before the server reads a request body.
                self.assertEqual(post(new, 'withdraw', None, request_headers={**headers, 'Origin': 'http://other.test'})[0], 403)
                token = self.confirmation(new)
                self.assertEqual(post(new, 'withdraw', new['digest'])[0], 400)
                self.assertEqual(post(new, 'withdraw', old['digest'], confirmation=token)[0], 409)
                self.assertEqual(post(new, 'withdraw', new['digest'], confirmation='0'*64)[0], 409)
                status, result = post(new, 'withdraw', new['digest'], confirmation=token)
                self.assertEqual(status, 200)
                self.assertEqual(result['receipt']['outcome'], 'withdrawn')
                self.assertEqual(result['receipt']['token'], token)
                self.assertEqual(post(new, 'start', new['digest'])[0], 409)
            finally:
                server.shutdown()
                worker.join(timeout=10)
