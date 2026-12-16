"""Server-side Auto mode, automatic resume and failure events."""
from contextlib import redirect_stdout
import http.client
import io
import json
from pathlib import Path
import sys
import socket
import tempfile
from threading import Thread
import time
import unittest
import uuid
from unittest.mock import Mock, patch

from gpuqueue import cli
from gpuqueue.control import Control, ControlError
from gpuqueue.core import Store, atomic_json, normalize, read_json
from gpuqueue.platform import Markflow
from gpuqueue.resume import INSTANCE_LIMIT
from gpuqueue.service import Service
from gpuqueue.stop_control import requested
from gpuqueue.web import Handler, Server


class AutomationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        for module in ('core', 'resume'):
            home = patch(f'gpuqueue.{module}.HOME', self.home)
            home.start()
            self.addCleanup(home.stop)
        self.project = self.home/'project'
        (self.project/'ckpt').mkdir(parents=True)
        (self.project/'train.py').write_text('print(1)\n')
        self.checkpoint = self.project/'ckpt/last.pt'
        self.store = Store(self.home/'queue')
        self.control = Control(self.store)
        self.platform = Markflow(self.store, dict(home=str(self.home), username='fixture'))
        self.platform.submit_job = Mock(side_effect=lambda *_: 'job-'+str(self.platform.submit_job.call_count))
        self.platform.request = Mock(return_value=None)
        self.platform.refresh = Mock()
        self.service = Service({}, self.store, self.platform)

    def submit(self, key='one', resume=True, **options):
        manifest = dict(title='Synthetic '+key, project=str(self.project), code_files=['train.py'],
                        submission_key=key, steps=[dict(argv=['/usr/bin/python3', '{code}/train.py'])])
        if resume:
            manifest.update(schema_version=4, resume=dict(checkpoints=['{project}/ckpt/*.pt'], **options))
        return self.store.submit(manifest)[0]

    def view(self, task_id):
        return next(t for t in self.control.state()['tasks'] if t['id'] == task_id)

    @staticmethod
    def request(name):
        return str(uuid.uuid5(uuid.NAMESPACE_OID, name))

    def run_on(self, task_id, request, *, age, silent=3600):
        """Dispatch through the real path, then age the attempt on a lost instance."""
        request = self.request(request)
        self.service.sync()
        self.platform.resources[request] = dict(id=request, status='online', type='H卡离线', gpus=1, samples=[])
        self.service.dispatch(self.store.get(task_id), (self.platform.resources[request], ['GPU-1']))
        task = self.store.get(task_id)
        self.assertEqual(task['internal']['dispatch'], 'submitted')
        current = time.time()
        task['internal']['dispatched_at'] = current-age
        task['public']['state'] = 'execution_unknown'
        self.store.save(task)
        atomic_json(self.store.root/'tasks'/task_id/'run/status.json', dict(
            state='running', stage=0, started_at=current-age, updated_at=current-silent,
            steps=[dict(name='train', state='running', started_at=current-age)]))
        self.platform.resources[request].update(
            status='unknown', ready_at=current-age, probe_timeout=dict(at=current-60, job='probe'))
        self.platform.persist()

    def expire(self, task_id, request, *, progress=True):
        self.run_on(task_id, request, age=INSTANCE_LIMIT+1200)
        if progress:
            self.checkpoint.write_text(request)
        self.service.automate()
        self.assertIsNone(self.service.automation_error)
        return self.store.get(task_id)

    def successor(self, task_id):
        return self.view(task_id).get('successor_task_id')

    def test_auto_mode_is_a_server_state_that_approves_without_a_client(self):
        waiting = self.submit('waiting')
        self.service.automate()
        self.assertIsNone(self.view(waiting['id'])['approved_at'])
        self.assertFalse(self.control.state()['auto_mode']['enabled'])
        self.assertTrue(self.control.set_auto(True)['auto_mode']['enabled'])
        revision = self.control.state()['revision']
        self.assertEqual(self.control.set_auto(True)['revision'], revision)
        # A new scheduler and client read the same state back.
        self.service = Service({}, self.store, self.platform)
        self.assertTrue(Control(self.store).state()['auto_mode']['enabled'])
        later = self.submit('later')
        self.service.automate()
        first, second = self.view(waiting['id']), self.view(later['id'])
        self.assertEqual([first['approval_source'], second['approval_source']], ['auto', 'auto'])
        self.assertLess(first['position'], second['position'])
        self.service.sync()
        self.assertIn('Auto 模式自动同意，授权执行这一版完整流程', self.store.get(waiting['id'])['public']['events'])
        self.control.set_auto(False)
        third = self.submit('third')
        self.service.automate()
        self.assertEqual(self.view(third['id'])['state'], 'ready')
        self.assertIsNotNone(self.view(waiting['id'])['approved_at'])

    def test_auto_mode_skips_replaced_and_withdrawn_drafts(self):
        old, withdrawn = self.submit('old'), self.submit('withdrawn')
        new = self.control.derive(old['id'], old['digest'], 'revision', {'title': 'New'})['created_task_id']
        action = self.view(withdrawn['id'])['control_action']
        self.control.confirm_action(withdrawn['id'], withdrawn['digest'], 'withdraw', action['token'])
        self.control.set_auto(True)
        self.assertEqual(self.control.approve_ready(), [new])
        with self.assertRaises(ControlError):
            self.control.set_auto('true')

    def test_expired_instance_is_fenced_settled_and_continued_once(self):
        task = self.submit()
        self.control.start(task['id'], task['digest'])
        saved = self.expire(task['id'], 'gpu-a')
        self.assertEqual(saved['public']['state'], 'interrupted')
        self.assertTrue(saved['internal']['owner_closed']['automatic'])
        self.assertEqual(saved['internal']['resume_result']['state'], 'resumed')
        folder = self.store.root/'tasks'/task['id']
        self.assertTrue(requested(folder, read_json(folder/'manifest.json')))
        following = self.successor(task['id'])
        view = self.view(following)
        self.assertEqual((view['approval_source'], view['resume']['segment'], view['resume']['root_id']),
                         ('resume', 2, task['id']))
        new = self.store.get(following)
        for field in ('files', 'steps', 'resources', 'resume', 'project'):
            self.assertEqual(new['doc'][field], task['doc'][field])
        count = len(self.store.tasks())
        for _ in range(3):
            Service({}, self.store, self.platform).automate()
        self.assertEqual(len(self.store.tasks()), count)
        receipt = self.view(task['id'])['control_receipts'][0]
        self.assertTrue(receipt['automatic'])

    def test_next_segment_may_get_the_same_card_from_a_new_request_only(self):
        task = self.submit()
        self.control.start(task['id'], task['digest'])
        self.expire(task['id'], 'gpu-a')
        following = self.successor(task['id'])
        self.service.sync()
        current = time.time()
        card = dict(uuid='GPU-1', total_mb=81559, used_mb=0, utilization=0)
        fresh = dict(id=self.request('gpu-b'), status='online', type='H卡离线', gpus=1, samples=[], ownership='queue',
                     request_created_at=current-3600, telemetry=dict(at=current, gpus=[card], apps=[]))
        self.platform.resources[fresh['id']] = fresh
        # Requested before the old attempt was settled: may still be its card.
        self.assertIsNone(self.platform.select(self.store.get(following), [])[0])
        fresh['request_created_at'] = time.time()
        selected, _ = self.platform.select(self.store.get(following), [])
        self.assertEqual((selected[0]['id'], selected[1]), (fresh['id'], ['GPU-1']))

    def test_finished_task_without_a_return_receipt_can_be_closed(self):
        task = self.submit(resume=False)
        self.control.start(task['id'], task['digest'])
        self.run_on(task['id'], 'gpu-a', age=3600)
        saved = self.store.get(task['id'])
        saved['public'].update(state='completed', gpu_handoff='awaiting_receipt', phase_updated_at=time.strftime(
            '%Y-%m-%dT%H:%M:%S+00:00', time.gmtime(time.time()-60)))
        self.store.save(saved)
        self.assertNotIn('control_action', self.view(task['id']))
        saved['public']['phase_updated_at'] = time.strftime('%Y-%m-%dT%H:%M:%S+00:00', time.gmtime(time.time()-900))
        self.store.save(saved)
        action = self.view(task['id'])['control_action']
        self.assertTrue(action['receipt_missing'])
        with patch('gpuqueue.cli.Store', return_value=self.store), redirect_stdout(io.StringIO()) as output:
            cli.main(['close', task['id'], '--digest', task['digest'],
                      '--confirmation', action['token'], '--evidence', 'checked'])
        self.assertTrue(json.loads(output.getvalue())['review_closed'])
        closed = self.store.get(task['id'])
        self.assertEqual((closed['public']['state'], closed['public']['gpu_handoff']), ('completed', 'owner_closed'))

    def test_crash_between_preparing_and_approving_resumes_the_same_segment(self):
        task = self.submit()
        self.control.start(task['id'], task['digest'])
        with patch.object(Control, 'approve_resume', side_effect=RuntimeError('crash')):
            self.run_on(task['id'], 'gpu-a', age=INSTANCE_LIMIT+1200)
            self.service.automate()
        self.assertIn('crash', self.service.automation_error)
        following = self.successor(task['id'])
        self.assertEqual(self.view(following)['state'], 'ready')
        self.service.automate()
        self.assertEqual(self.successor(task['id']), following)
        self.assertEqual(self.view(following)['resume']['segment'], 2)

    def test_any_missing_evidence_leaves_the_attempt_alone(self):
        cases = dict(
            young=dict(age=INSTANCE_LIMIT-60), beating=dict(age=INSTANCE_LIMIT+1200, silent=600))
        for name, options in cases.items():
            with self.subTest(name):
                task = self.submit(name)
                self.control.start(task['id'], task['digest'])
                self.run_on(task['id'], 'gpu-'+name, **options)
                self.service.automate()
                self.assertEqual(self.store.get(task['id'])['public']['state'], 'execution_unknown')
                self.assertFalse((self.store.root/'tasks'/task['id']/'run/stop.json').exists())
                self.assertIsNone(self.successor(task['id']))
                self.settle(task['id'])
        task = self.submit('answering')
        self.control.start(task['id'], task['digest'])
        self.run_on(task['id'], 'gpu-x', age=INSTANCE_LIMIT+1200)
        self.platform.resources[self.request('gpu-x')].update(status='online', probe_timeout=None)
        self.service.automate()
        self.assertIsNone(self.successor(task['id']))

    def settle(self, task_id):
        """Clear the claim so the next synthetic task can be dispatched."""
        task = self.store.get(task_id)
        task['public']['state'] = 'completed'
        self.store.save(task)

    def test_task_without_the_option_is_never_continued(self):
        task = self.submit(resume=False)
        self.control.start(task['id'], task['digest'])
        self.expire(task['id'], 'gpu-a')
        self.assertEqual(self.store.get(task['id'])['public']['state'], 'execution_unknown')
        self.assertIsNone(self.successor(task['id']))

    def test_attempt_limit_ends_the_chain(self):
        task_id = self.submit(max_attempts=1)['id']
        self.control.start(task_id, self.store.get(task_id)['digest'])
        self.expire(task_id, 'gpu-a')
        second = self.successor(task_id)
        saved = self.expire(second, 'gpu-b')
        self.assertIn('达到上限', saved['internal']['resume_result']['reason'])
        self.assertIsNone(self.successor(second))

    def test_two_segments_without_a_new_checkpoint_end_the_chain(self):
        task = self.submit()
        self.control.start(task['id'], task['digest'])
        self.expire(task['id'], 'gpu-a', progress=False)
        second = self.successor(task['id'])
        saved = self.expire(second, 'gpu-b', progress=False)
        self.assertIn('没有写入新的检查点', saved['internal']['resume_result']['reason'])
        self.assertIsNone(self.successor(second))

    def test_expiry_and_owner_stop_end_the_chain(self):
        task = self.submit('expired', expires_days=1)
        self.control.start(task['id'], task['digest'])
        with self.store.connect() as db:
            db.execute("UPDATE controls SET approved_at='2026-01-01T00:00:00+00:00' WHERE id=?", (task['id'],))
        self.assertIn('过期', self.expire(task['id'], 'gpu-a')['internal']['resume_result']['reason'])
        task = self.submit('declined')
        self.control.start(task['id'], task['digest'])
        state = self.control.stop_resume(task['id'], task['digest'])
        self.assertTrue(next(t for t in state['tasks'] if t['id'] == task['id'])['resume']['stopped_at'])
        self.assertIn('你已停止', self.expire(task['id'], 'gpu-b')['internal']['resume_result']['reason'])
        self.assertIsNone(self.successor(task['id']))

    def test_owner_stop_request_is_never_resumed(self):
        task = self.submit()
        self.control.start(task['id'], task['digest'])
        self.run_on(task['id'], 'gpu-a', age=INSTANCE_LIMIT+1200)
        self.control.stop(task['id'], task['digest'])
        self.service.automate()
        self.assertIsNone(self.successor(task['id']))

    def test_changed_input_stops_instead_of_running_something_else(self):
        source = self.home/'data.txt'
        source.write_text('a')
        manifest = dict(schema_version=4, title='Input', project=str(self.project), code_files=['train.py'],
                        inputs=[str(source)], resume=dict(checkpoints=['{project}/ckpt/last.pt']),
                        steps=[dict(argv=['/usr/bin/python3', '{code}/train.py'])])
        task = self.store.submit(manifest)[0]
        self.control.start(task['id'], task['digest'])
        source.write_text('changed')
        saved = self.expire(task['id'], 'gpu-a')
        self.assertIn('固定输入', saved['internal']['resume_result']['reason'])

    def test_app_interface_changes_auto_mode_and_stops_resume(self):
        path = str(self.home/'s')
        server = Server(path, Handler)
        server.control = self.control
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def post(route, body, **headers):
            connection = http.client.HTTPConnection('127.0.0.1', 8790)
            connection.sock = socket.socket(socket.AF_UNIX)
            connection.sock.connect(path)
            connection.request('POST', route, json.dumps(body), {
                'Origin': 'http://127.0.0.1:8790', 'X-GPUQ-Action': '1', 'Content-Type': 'application/json', **headers})
            response = connection.getresponse()
            result = response.status, json.loads(response.read())
            connection.close()
            return result

        self.assertEqual(post('/api/queue/auto', {'enabled': True}, Origin='http://elsewhere')[0], 403)
        self.assertFalse(self.control.state()['auto_mode']['enabled'])
        self.assertEqual(post('/api/queue/auto', {'enabled': 1})[0], 400)
        status, state = post('/api/queue/auto', {'enabled': True})
        self.assertEqual((status, state['auto_mode']['enabled'], state['capabilities']['auto_mode']), (200, True, True))
        task = self.submit()
        route = f"/api/tasks/{task['id']}/resume-stop"
        self.assertEqual(post(route, {'digest': 'stale'})[0], 409)
        self.assertEqual(post(route, {'digest': task['digest']})[0], 200)
        self.assertTrue(self.view(task['id'])['resume']['stopped_at'])

    def test_manifest_validation(self):
        base = dict(title='x', project=str(self.project), code_files=['train.py'],
                    steps=[dict(argv=['/usr/bin/python3', '{code}/train.py'])])
        good = dict(checkpoints=['{project}/ckpt/last.pt'])
        self.assertEqual(normalize(dict(base, schema_version=4, resume=good))[0]['resume'], dict(
            checkpoints=[str(self.checkpoint)], max_attempts=5, expires_days=7))
        for resume in ({}, dict(checkpoints=[]), dict(checkpoints=['{outputs}/last.pt']), dict(checkpoints=['/etc/x']),
                       dict(checkpoints=['{project}/**/x']), dict(checkpoints=['{project}/../../x']),
                       dict(good, max_attempts=6), dict(good, max_attempts=True), dict(good, expires_days=8),
                       dict(good, extra=1), None):
            with self.subTest(resume), self.assertRaises(ValueError):
                normalize(dict(base, schema_version=4, resume=resume))
        for manifest in (dict(base, resume=good), dict(base, schema_version=4),
                         dict(base, schema_version=4, resume=good, runtime_limit_seconds=60)):
            with self.assertRaises(ValueError):
                normalize(manifest)

    def fail(self, task_id):
        task = self.store.get(task_id)
        task['public'].update(state='failed', failureReason='out of memory', phase_updated_at=time.strftime(
            '%Y-%m-%dT%H:%M:%S+00:00', time.gmtime()))
        task['internal']['terminal_reconciled'] = True
        self.store.save(task)

    def test_failures_are_reported_once_and_repairs_are_bounded(self):
        log = self.home/'events.log'
        self.service.config = dict(event_command=[
            sys.executable, '-c', 'import sys,json;open(sys.argv[1],"a").write(json.dumps(sys.argv[2:])+"\\n")',
            str(log), '{type}', '{task}', '{summary}', '{id}'])
        old = self.submit('old', resume=False)
        self.fail(old['id'])
        self.store.metadata('task_events_since', time.time()+2)
        self.service.automate()
        self.assertFalse(log.exists())
        self.store.metadata('task_events_since', time.time()-60)
        with self.store.connect() as db:
            db.execute('DELETE FROM tasks WHERE id=?', (old['id'],))
        current, kinds = self.submit('run', resume=False), []
        for _ in range(3):
            self.fail(current['id'])
            for _ in range(2):
                self.service.automate()
            self.assertIsNone(self.service.automation_error)
            current = self.store.get(self.control.derive(
                current['id'], current['digest'], 'retry', {})['created_task_id'])
        events = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual([e[0] for e in events], ['gpu.failed', 'gpu.failed', 'gpu.attention'])
        self.assertIn('out of memory', events[0][2])
        # A report never starts anything.
        self.assertTrue(all(not t['approved_at'] for t in self.control.state()['tasks']))

    def test_unreachable_receiver_does_not_hold_up_the_queue(self):
        self.service.config = dict(event_command=['/nonexistent/receiver', '{type}'])
        self.store.metadata('task_events_since', time.time()-60)
        self.fail(self.submit(resume=False)['id'])
        self.control.set_auto(True)
        task = self.submit('next', resume=False)
        self.service.automate()
        self.assertIsNone(self.service.automation_error)
        self.assertIsNotNone(self.view(task['id'])['approved_at'])


if __name__ == '__main__':
    unittest.main()
