"""Malformed shared-runner files must not stop unrelated reconciliation."""
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from gpuqueue.control import Control
from gpuqueue.core import Store, atomic_json, canonical, read_json
from gpuqueue.platform import Markflow, TRUSTED_SENDER
from gpuqueue.service import Service


class SchedulerResilienceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.store = Store(self.home/'queue')
        self.control = Control(self.store)
        self.platform = Markflow(self.store, dict(home=str(self.home), username='fixture'))
        self.platform.check_auth = Mock()
        self.platform.lark = Mock(return_value=dict(messages=[]))
        self.platform.submit_job = Mock(return_value='synthetic-job')
        self.platform.request = Mock(return_value=None)
        self.service = Service({}, self.store, self.platform)

    def task(self, index, *, active=True):
        task_id = 'GQ-'+str(index).zfill(16)
        public = dict(id=task_id, name='synthetic task', state='ready', events=[])
        doc = dict(project=str(self.home), resources=dict(type='H卡离线', gpus=1, memory_gb=2))
        with self.store.connect() as db:
            db.execute('INSERT INTO tasks VALUES (?,?,?,?,?)',
                       (task_id, str(index)*64, canonical(doc), canonical(public), '{}'))
        folder = self.store.root/'tasks'/task_id
        (folder/'run').mkdir(parents=True)
        task = self.store.get(task_id)
        state = self.control.start(task_id, task['digest'])
        if active:
            self.control.claim(task_id, task['digest'], state['revision'])
            task['internal'].update(approved_at='browser', dispatch='submitted',
                                    request_uuid='synthetic-resource', job_uuid='compute-'+str(index))
            task['public']['state'] = 'running'
            self.store.save(task)
        return task, folder/'run/status.json'

    def completed(self, path):
        atomic_json(path, dict(state='completed', started_at=time.time()-10,
                               steps=[dict(state='completed', outputs=['kept-output'])]))

    def stop(self, task, *, proof=True):
        self.control.stop(task['id'], task['digest'])
        self.service.sync()
        task = self.store.get(task['id'])
        if proof:
            atomic_json(self.store.root/'tasks'/task['id']/'run/stop-result.json', dict(
                state='stopped', mode='legacy', task=task['id'], digest=task['digest'],
                stop_at=task['internal']['stop_requested_at'], uid=os.getuid(),
                request=task['internal']['request_uuid'], job=task['internal']['job_uuid']))

    def test_bad_active_status_does_not_block_other_completion_or_stop(self):
        corrupt, path = self.task(1)
        finished, good_path = self.task(2)
        stopping, _ = self.task(3)
        self.completed(good_path)
        self.stop(stopping)
        path.write_text('{"state":"running",')
        original = path.read_bytes()
        for _ in range(2):
            self.service = Service({}, self.store, self.platform)
            self.service.tick()
            saved = self.store.get(corrupt['id'])
            self.assertEqual(saved['public']['state'], 'execution_unknown')
            self.assertIn('状态文件不可读', saved['public']['failureReason'])
            self.assertEqual(saved['internal']['job_uuid'], corrupt['internal']['job_uuid'])
            self.assertEqual(saved['internal']['dispatch'], 'submitted')
            self.assertFalse(saved['internal'].get('terminal_reconciled'))
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(self.store.get(finished['id'])['public']['state'], 'completed')
            self.assertEqual(self.store.get(stopping['id'])['public']['state'], 'stopped')
        self.assertEqual(len(saved['public']['events']), 1)
        self.platform.submit_job.assert_not_called()
        self.platform.request.assert_not_called()
        self.completed(path)
        self.service.tick()
        saved = self.store.get(corrupt['id'])
        self.assertEqual(saved['public']['state'], 'completed')
        self.assertNotIn('result_refresh_error', saved['public'])
        self.assertNotIn('failureReason', saved['public'])

    def test_corrupt_status_during_stop_does_not_hide_matching_stop_proof(self):
        task, path = self.task(1)
        self.stop(task)
        path.write_text('{truncated')
        self.service.tick()
        saved = self.store.get(task['id'])
        self.assertEqual(saved['public']['state'], 'stopped')
        self.assertTrue(saved['internal']['stop_confirmed'])
        self.assertEqual(path.read_text(), '{truncated')
        self.platform.submit_job.assert_not_called()

    def test_unreadable_or_nonobject_status_stays_pending_until_valid_heartbeat(self):
        task, path = self.task(1)
        for content in ['null', '[]', '{}', '{truncated']:
            with self.subTest(content=content):
                path.write_text(content)
                self.service.tick()
                self.assertEqual(self.store.get(task['id'])['public']['state'], 'execution_unknown')
                self.assertEqual(path.read_text(), content)
        original_read = read_json
        def denied(file, *args):
            if Path(file) == path:
                raise PermissionError('synthetic read failure')
            return original_read(file, *args)
        with patch('gpuqueue.service.read_json', side_effect=denied):
            self.service.tick()
        atomic_json(path, dict(state='running', started_at=time.time()-10,
                               updated_at=time.time(), steps=[]))
        self.service.tick()
        saved = self.store.get(task['id'])
        self.assertEqual(saved['public']['state'], 'running')
        self.assertNotIn('failureReason', saved['public'])
        self.platform.submit_job.assert_not_called()

    def test_corruption_on_second_read_cannot_be_guessed_as_completion(self):
        task, path = self.task(1)
        self.completed(path)
        atomic_json(self.platform.job_folder('synthetic-resource')/'compute-1/status.json',
                    dict(state='finished', exit_code=0))
        original_read = read_json
        reads = []
        def truncated_on_reread(file, *args):
            if Path(file) == path:
                reads.append(file)
                if len(reads) == 2:
                    path.write_text('{truncated')
            return original_read(file, *args)
        with patch('gpuqueue.service.read_json', side_effect=truncated_on_reread):
            self.service.tick()
        saved = self.store.get(task['id'])
        self.assertEqual(saved['public']['state'], 'execution_unknown')
        self.assertFalse(saved['internal'].get('finished_recorded'))
        self.platform.submit_job.assert_not_called()

    def expiry_fixture(self):
        task, status_path = self.task(1)
        pending, _ = self.task(2, active=False)
        request = '11111111-1111-4111-8111-111111111111'
        replacement = '22222222-2222-4222-8222-222222222222'
        for resource in (request, replacement):
            request_folder = self.home/'.local/state/markflow-gpu-requests'/resource
            atomic_json(request_folder/'request.json', {'fields': {
                '服务器用户名': 'fixture', '资源类型': 'H卡离线', '卡数': 1,
            }})
        job = task['internal']['job_uuid']
        argv = ['/usr/bin/python3', str(status_path.parent/'runner.py')]
        task['internal'].update(request_uuid=request, argv=argv)
        self.store.save(task)
        job_spec = self.platform.job_folder(request)/(job+'.json')
        atomic_json(job_spec, dict(argv=argv))
        atomic_json(job_spec.with_suffix('')/'status.json', dict(state='running', uid=os.getuid()))
        marker = status_path.with_name('dispatch.json')
        atomic_json(marker, dict(task=task['id'], digest=task['digest'], request=request, job=job, argv=argv))
        old = dict(id=request, status='unknown', probe_timeout={'at': time.time()})
        available = dict(id=replacement, status='online', type='H卡离线',
                         telemetry=dict(at=time.time(), apps=[],
                                        gpus=[dict(index=0, uuid='GPU-synthetic', name='synthetic GPU',
                                                   total_mb=81920, used_mb=0, utilization=0)]))
        self.platform.resources = {request: old, replacement: available}
        self.platform.refresh_probe = Mock()
        self.platform.begin_task_sampling = Mock()
        self.platform.persist()
        return task, pending, status_path, marker, job_spec, old, available

    def closure_notice(self, resource, title='GPU实例已回收'):
        return dict(sender=dict(id=TRUSTED_SENDER), content=title+'\n申请：'+resource)

    def test_confirmed_expiry_releases_next_task_once_and_accepts_late_result(self):
        task, pending, path, marker, spec, old, available = self.expiry_fixture()
        started = time.time()-18*3600
        log = path.with_name('step-0.log')
        log.write_text('checkpoint written\n')
        checkpoint = path.parent.parent/'outputs'/'resume.bin'
        checkpoint.parent.mkdir()
        checkpoint.write_bytes(b'synthetic checkpoint')
        atomic_json(path, dict(state='running', started_at=started, updated_at=time.time()-77*60,
                               steps=[dict(state='running')]))

        self.platform.lark.return_value = dict(messages=[
            self.closure_notice(old['id'], 'GPU 状态待核查，无法确认是否已回收'),
            self.closure_notice('33333333-3333-4333-8333-333333333333'),
            self.closure_notice(old['id'], 'GPU 将于 18 小时到期'),
        ])
        self.service.tick()
        saved = self.store.get(task['id'])
        self.assertEqual(saved['public']['state'], 'execution_unknown')
        self.assertIn('缺少原作业终态或平台回收回执', saved['public']['failureReason'])
        self.assertIn('mf-gpu status '+old['id'], saved['public']['failureReason'])
        self.platform.submit_job.assert_not_called()
        self.platform.request.assert_not_called()

        atomic_json(path, dict(state='running', started_at=started, updated_at=time.time(),
                               steps=[dict(state='running')]))
        self.service.tick()
        saved = self.store.get(task['id'])
        self.assertEqual(saved['public']['state'], 'running')
        self.assertNotIn('failureReason', saved['public'])
        self.platform.submit_job.assert_not_called()

        # The platform confirms the destruction without a terminal job or runner file.
        path.write_text('{truncated')
        confirmation = {**self.closure_notice(old['id']), 'message_id': 'synthetic-closure'}
        self.platform.lark.return_value = dict(messages=[confirmation, confirmation])
        old['notice_checked'] = 0
        self.service.tick()
        self.service.tick()
        saved = self.store.get(task['id'])
        self.assertEqual(saved['public']['state'], 'interrupted')
        self.assertIn(str(checkpoint.parent), saved['public']['failureReason'])
        self.assertEqual(saved['public']['step_records'][0]['log'], 'checkpoint written\n')
        proof = saved['internal']['execution_closure']
        self.assertEqual(proof['identity']['job'], task['internal']['job_uuid'])
        self.assertEqual(proof['evidence']['message'], 'synthetic-closure')
        self.assertEqual(self.store.get(pending['id'])['public']['state'], 'dispatching')
        self.assertEqual(self.platform.submit_job.call_args.args[0], available['id'])

        # A stale running receipt after restart cannot re-occupy the queue.
        self.service = Service({}, Store(self.store.root), self.platform)
        atomic_json(path, dict(state='running', started_at=started, updated_at=time.time(), steps=[]))
        self.service.tick()
        self.assertEqual(self.store.get(task['id']), saved)
        job_status = spec.with_suffix('')/'status.json'
        atomic_json(job_status, dict(state='finished', uid=os.getuid()))
        self.service.tick()
        self.assertEqual(self.store.get(task['id']), saved)
        original_marker = read_json(marker)
        atomic_json(marker, {**original_marker, 'job': 'different-job'})
        self.completed(path)
        self.service.tick()
        self.assertEqual(self.store.get(task['id']), saved)
        atomic_json(marker, original_marker)
        self.service.tick()
        self.service.tick()
        settled = self.store.get(task['id'])
        self.assertEqual(settled['public']['state'], 'completed')
        self.assertEqual(settled['public']['events'].count('已按原计算投放记录确认实例回收，保留原任务日志和检查点'), 1)
        self.assertEqual(settled['public']['events'].count('全部步骤成功完成'), 1)
        self.assertEqual(log.read_text(), 'checkpoint written\n')
        self.assertEqual(checkpoint.read_bytes(), b'synthetic checkpoint')
        self.assertEqual(read_json(job_status)['state'], 'finished')
        self.platform.submit_job.assert_called_once()
        self.platform.request.assert_not_called()

    def test_terminal_evidence_with_mismatched_dispatch_keeps_queue_blocked(self):
        task, _, path, marker, spec, old, _ = self.expiry_fixture()
        atomic_json(path, dict(state='running', started_at=time.time()-190, updated_at=time.time()-190,
                               steps=[]))
        old['status'] = 'closed'
        good_marker, good_spec = read_json(marker), read_json(spec)
        for source, changes in [
            (marker, {'request': 'other-request'}),
            (marker, {'digest': 'other-version'}),
            (marker, {'job': 'other-job'}),
            (spec, {'argv': ['/usr/bin/false']}),
        ]:
            with self.subTest(changes=changes):
                atomic_json(marker, good_marker)
                atomic_json(spec, good_spec)
                atomic_json(source, {**read_json(source), **changes})
                self.service.tick()
                saved = self.store.get(task['id'])
                self.assertEqual(saved['public']['state'], 'execution_unknown')
                self.assertIn('缺少匹配原任务版本的投放回执', saved['public']['failureReason'])
                self.assertNotIn('execution_closure', saved['internal'])
        self.platform.submit_job.assert_not_called()
        self.platform.request.assert_not_called()


if __name__ == '__main__':
    unittest.main()
