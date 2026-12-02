from contextlib import redirect_stdout
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from gpuqueue.cli import main as cli
from gpuqueue.control import Control
from gpuqueue.core import HOME, Store, read_json, atomic_json, now
from gpuqueue.feishu import SCOPES, FeishuAuthError, verify_user
from gpuqueue.platform import Markflow, PlatformError, TRUSTED_SENDER
from gpuqueue.service import Service


REQUEST = '11111111-1111-4111-8111-111111111111'
AVAILABLE = '22222222-2222-4222-8222-222222222222'


class RequestDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=HOME/'scratch')
        self.home = Path(self.temp.name)
        self.store = Store(self.home/'queue')
        self.adapter = Markflow(self.store, {'home': str(self.home), 'username': 'linlishuo'})
        self.adapter.check_auth = Mock()
        self.service = Service({}, self.store, self.adapter)
        self.control = Control(self.store)

    def tearDown(self):
        self.temp.cleanup()

    def task(self, title='single GPU'):
        project = self.home/'project'
        project.mkdir(exist_ok=True)
        (project/'step.py').write_text('pass\n')
        task, _ = self.store.submit({
            'schema_version': 1, 'title': title, 'project': str(project),
            'code_files': ['step.py'], 'resources': {'gpus': 1, 'memory_gb': 2, 'estimated_hours': 1},
            'steps': [{'name': 'step', 'argv': ['/usr/bin/python3', '{code}/step.py'], 'outputs': []}],
        })
        self.control.start(task['id'], task['digest'])
        return task

    def test_member_identity_checks_ignore_bot_and_distinguish_auth_failures(self):
        config = {'feishu_open_id': 'ou_member'}
        good = dict(openId='ou_member', available=True, verified=True, status='ready',
                    tokenStatus='valid', scope=' '.join(SCOPES))
        run = Mock()
        for change, code in [
            ({'available': False, 'status': 'missing', 'tokenStatus': 'missing'}, 'token_missing'),
            ({'available': False, 'status': 'missing', 'tokenStatus': 'expired'}, 'token_expired'),
            ({'openId': 'ou_other'}, 'wrong_identity'),
            ({'scope': 'offline_access'}, 'missing_scope'),
            ({'verified': False}, 'verification_failed'),
        ]:
            with self.subTest(code=code):
                run.return_value = subprocess.CompletedProcess([], 0, json.dumps({
                    'identity': 'bot', 'verified': True,
                    'identities': {'bot': {'available': True, 'verified': True},
                                   'user': dict(good, **change)},
                }), '')
                with self.assertRaises(FeishuAuthError) as caught:
                    verify_user(config, run)
                self.assertEqual(caught.exception.code, code)
        run.return_value = subprocess.CompletedProcess([], 1, '', json.dumps({
            'error': {'subtype': 'access_denied', 'message': 'untrusted CLI detail'},
        }))
        with self.assertRaises(FeishuAuthError) as caught:
            verify_user(config, run)
        self.assertEqual(caught.exception.code, 'access_denied')
        self.assertNotIn('untrusted CLI detail', str(caught.exception))

    def test_auth_recovery_after_restart_resumes_original_queue_once(self):
        first, second = self.task('first'), self.task('second')
        del self.adapter.check_auth
        self.adapter.config['feishu_open_id'] = 'ou_member'
        secret = 'must-not-leak-test-token'
        missing = dict(openId='ou_member', available=False, tokenStatus='missing')
        self.adapter.run = Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps({
            'identities': {'bot': {'verified': True}, 'user': missing},
            'access_token': secret,
        }), ''))
        self.adapter.submit_job = Mock()
        self.service.cycle()
        self.service.cycle()
        self.adapter.run.assert_called_once()
        self.adapter.submit_job.assert_not_called()
        state = self.control.state()
        head, follower = state['tasks']
        self.assertEqual(head['queue_stage'], 'feishu_auth')
        self.assertEqual(follower['queue_stage'], 'predecessor')
        self.assertIn('等待飞书本人授权，尚未投放计算', follower['phase'])
        self.assertNotIn(secret, json.dumps(state))
        self.assertNotIn(secret, (self.store.root/'service-status.json').read_text())
        approved_at = head['approved_at']
        restarted = Markflow(self.store, self.adapter.config)
        good = dict(openId='ou_member', available=True, verified=True, tokenStatus='valid', scope=' '.join(SCOPES))
        def cli(argv, **kwargs):
            if 'status' in argv:
                return subprocess.CompletedProcess([], 0, json.dumps({'identities': {'user': good}}), '')
            self.assertEqual(argv[-2:], ['--as', 'user'])
            data = {'questions': []} if '+form-detail' in argv else {'can_submit_again': False, 'access_token': secret}
            return subprocess.CompletedProcess([], 0, json.dumps({'identity': 'user', 'ok': True, 'data': data}), '')
        restarted.run = Mock(side_effect=cli)
        restarted.submit_job = Mock()
        service = Service({}, self.store, restarted)
        service.cycle()
        service.cycle()
        self.control.start(first['id'], first['digest'])
        service.cycle()
        state = self.control.state()
        head, follower = state['tasks']
        self.assertEqual(head['approved_at'], approved_at)
        self.assertEqual(head['queue_stage'], 'request_submitted')
        self.assertEqual(follower['id'], second['id'])
        self.assertIsNone(follower.get('request_uuid'))
        self.assertEqual(sum('+form-submit' in call.args[0] for call in restarted.run.call_args_list), 1)
        restarted.submit_job.assert_not_called()
        request = self.home/'.local/state/markflow-gpu-requests'/head['request_uuid']
        self.assertEqual(read_json(request/'receipt.json'), {'can_submit_again': False})

    def test_ambiguous_request_blocks_reuse_until_durable_receipt_is_reconciled(self):
        task = self.task()
        folder = self.home/'.local/state/markflow-gpu-requests'/REQUEST
        atomic_json(folder/'request.json', {'fields': {'服务器用户名': 'linlishuo'}})
        atomic_json(folder.parent/AVAILABLE/'request.json', {'fields': {'服务器用户名': 'linlishuo', '资源类型': 'H卡离线'}})
        self.adapter.resources[AVAILABLE] = dict(id=AVAILABLE, status='online', type='H卡离线',
            telemetry=dict(at=time.time(), gpus=[dict(uuid='GPU-1', total_mb=81920, used_mb=1)], apps=[]))
        for phase in ['submitting', 'submission_unknown']:
            with self.subTest(phase=phase):
                atomic_json(folder/'state.json', {'request': REQUEST, 'state': phase})
                self.adapter.discover()
                selection, reason = self.adapter.select(task, [])
                self.assertIsNone(selection)
                self.assertIn('提交回执待核查', reason)
        atomic_json(folder/'receipt.json', {'can_submit_again': False})
        self.adapter.discover()
        self.assertEqual(read_json(folder/'state.json')['state'], 'submitted')
        task['internal']['request_uuid'] = REQUEST
        selection, reason = self.adapter.select(task, [])
        self.assertEqual(selection[0]['id'], AVAILABLE)
        self.assertEqual(selection[1], ['GPU-1'])
        self.assertEqual(reason, '')
        self.assertEqual(self.adapter.resources[REQUEST]['status'], 'pending')

    def test_pending_request_keeps_resource_and_execution_admission_checks(self):
        task = self.task()
        task['internal']['request_uuid'] = REQUEST
        resource = dict(id='available', status='online', type='H卡离线',
            telemetry=dict(at=time.time(), gpus=[dict(uuid='GPU-1', total_mb=81920, used_mb=1)], apps=[]))
        self.adapter.resources = {
            REQUEST: dict(id=REQUEST, status='pending', recorded_phase='submitted'),
            'available': resource,
        }
        for change in [dict(at=time.time()-181),
                       dict(gpus=[dict(uuid='GPU-1', total_mb=81920, used_mb=81920)]),
                       dict(apps=[['GPU-1', '999']])]:
            with self.subTest(change=change):
                original = resource['telemetry']
                resource['telemetry'] = dict(original, **change)
                self.assertIsNone(self.adapter.select(task, [])[0])
                resource['telemetry'] = original
        resource['type'] = '4090联网'
        self.assertIsNone(self.adapter.select(task, [])[0])
        resource['type'] = 'H卡离线'
        for state in ['execution_unknown', 'stopping', 'blocked']:
            with self.subTest(state=state):
                active = dict(public=dict(state=state), internal={})
                selection, reason = self.adapter.select(task, [active])
                self.assertIsNone(selection)
                self.assertIn('执行状态待核查', reason)
        for dispatch in ['submitting', 'unknown']:
            with self.subTest(dispatch=dispatch):
                active = dict(public=dict(state='dispatching'), internal=dict(dispatch=dispatch))
                self.assertIsNone(self.adapter.select(task, [active])[0])
        self.assertEqual(self.adapter.select(task, [])[0][0]['id'], 'available')

    def test_late_probe_reuses_old_gpu_once_and_preserves_pending_replacement(self):
        task = self.task()
        old = self.enable_replacement()
        old['probe'] = dict(job='late-probe', at=time.time()-181)
        self.adapter.lark = Mock(side_effect=[{'questions': []}, {'record_id': 'new-receipt'}])
        self.service.cycle()
        task = self.store.get(task['id'])
        replacement = task['internal']['request_uuid']
        self.assertNotEqual(replacement, REQUEST)
        self.assertIsNone(task['internal'].get('dispatch'))
        folder = self.home/'.local/state/markflow-gpu-requests'/replacement
        submitted = read_json(folder/'state.json')
        receipt = read_json(folder/'receipt.json')
        self.assertEqual(submitted['state'], 'submitted')
        self.assertEqual(receipt, {'record_id': 'new-receipt'})
        probe = self.adapter.job_folder(REQUEST)/'late-probe'
        atomic_json(probe/'status.json', dict(state='finished', exit_code=0))
        (probe/'output.log').write_text('GPUQ_TELEMETRY='+json.dumps(dict(
            at=time.time(), gpus='0, GPU-recovered, H100, 81559, 1, 0', apps='', host='test-gpu'))+'\n')

        restarted = Markflow(self.store, self.adapter.config)
        restarted.check_auth = Mock()
        restarted.lark = Mock(return_value={'messages': []})
        restarted.submit_job = Mock(return_value='compute-job')
        restarted.begin_task_sampling = Mock()
        service = Service({}, self.store, restarted)
        service.cycle()
        task = self.store.get(task['id'])
        self.assertEqual(task['internal']['request_uuid'], REQUEST)
        self.assertEqual(task['internal']['job_uuid'], 'compute-job')
        self.assertEqual(task['internal']['gpu_uuids'], ['GPU-recovered'])
        self.assertEqual(task['internal']['timeout_replacement']['request'], replacement)
        restarted.submit_job.assert_called_once()
        self.assertEqual(restarted.submit_job.call_args.args[0], REQUEST)
        self.assertEqual(restarted.resources[replacement]['status'], 'pending')
        self.assertEqual(restarted.resources[replacement]['recorded_phase'], 'submitted')
        self.assertEqual(read_json(folder/'state.json'), submitted)
        self.assertEqual(read_json(folder/'receipt.json'), receipt)

        # Repeated polls and another service restart must not redispatch compute
        # or forget the still-pending replacement application.
        service.cycle()
        again = Markflow(self.store, self.adapter.config)
        again.check_auth = Mock()
        again.lark = restarted.lark
        again.submit_job = restarted.submit_job
        Service({}, self.store, again).cycle()
        restarted.submit_job.assert_called_once()
        self.assertTrue(all('+form-submit' not in call.args[0] for call in restarted.lark.call_args_list))
        self.assertEqual(again.resources[replacement]['status'], 'pending')
        self.assertEqual(read_json(folder/'state.json'), submitted)
        self.assertEqual(read_json(folder/'receipt.json'), receipt)

    def test_claimed_but_unrecorded_dispatch_and_failed_attempt_are_not_restarted(self):
        claimed = self.task('claimed')
        self.control.claim(claimed['id'], claimed['digest'], self.control.state()['revision'])
        failed = self.task('failed')
        failed['public']['state'] = 'failed'
        self.store.save(failed)
        self.adapter.submit_job = Mock()
        self.adapter.lark = Mock()
        self.service.cycle()
        self.assertEqual(self.store.get(claimed['id'])['internal']['dispatch'], 'unknown')
        self.assertEqual(self.store.get(failed['id'])['public']['state'], 'failed')
        self.adapter.submit_job.assert_not_called()
        self.adapter.lark.assert_not_called()

    def notice(self, title, message='ready-original'):
        return dict(sender=dict(id=TRUSTED_SENDER), message_id=message,
                    content=title+'\n申请：'+REQUEST)

    def test_historical_ready_notice_does_not_restart_timed_out_probes(self):
        resource = dict(id=REQUEST, status='unknown', ready_message='ready-original',
                        error='GPU 检查超时', samples=[])
        self.adapter.resources = {REQUEST: resource}
        self.adapter.lark = Mock(return_value=dict(messages=[
            self.notice('GPU已启动并通过成员权限与共享盘检查'),
            self.notice('GPU已启动并通过成员权限与共享盘检查', 'another-historical-ready'),
        ]))
        self.adapter.submit_job = Mock()
        self.adapter.refresh()
        self.assertEqual(resource['status'], 'unknown')
        self.adapter.submit_job.assert_not_called()
        # Also survives an adapter restart using persisted metadata.
        restarted = Markflow(self.store, self.adapter.config)
        restarted.check_auth = Mock()
        restarted.lark = self.adapter.lark
        restarted.submit_job = Mock()
        restarted.resources[REQUEST]['notice_checked'] = 0
        restarted.refresh()
        restarted.submit_job.assert_not_called()

    def test_first_ready_notice_still_allows_one_probe_and_closure_wins(self):
        resource = dict(id=REQUEST, status='pending')
        self.adapter.resources = {REQUEST: resource}
        self.adapter.lark = Mock(return_value=dict(messages=[self.notice('GPU已启动并通过成员权限与共享盘检查')]))
        self.adapter.submit_job = Mock(return_value='probe-job')
        self.adapter.refresh()
        self.adapter.submit_job.assert_called_once()
        resource['notice_checked'] = 0
        self.adapter.lark.return_value = dict(messages=[self.notice('GPU已回收', 'closure')])
        self.adapter.refresh()
        self.assertEqual(resource['status'], 'closed')
        self.adapter.submit_job.assert_called_once()

    def test_unknown_old_resource_blocks_new_application_with_visible_reason(self):
        task = self.task()
        self.adapter.resources = {REQUEST: dict(id=REQUEST, status='unknown', error='GPU 检查超时')}
        self.adapter.refresh = Mock()
        self.adapter.lark = Mock()
        self.service.cycle()
        public = self.control.state()['tasks'][0]
        self.assertEqual(public['state'], 'waiting_gpu')
        self.assertIn(REQUEST, public['phase'])
        self.assertIn('暂停新增申请', public['phase'])
        self.assertIsNone(self.store.get(task['id'])['internal']['request_uuid'])
        self.adapter.lark.assert_not_called()

    def test_ambiguous_submission_is_not_reported_as_submitted(self):
        task = self.task()
        self.adapter.resources = {REQUEST: dict(id=REQUEST, status='pending', recorded_phase='submission_unknown')}
        selection, reason = self.adapter.select(task, [])
        self.assertIsNone(selection)
        self.assertIn('提交回执待核查', reason)
        self.assertNotIn('已提交', reason)

    def test_failure_and_recovery_are_published_in_same_cycle(self):
        task = self.task()
        self.adapter.refresh = Mock(side_effect=PlatformError('network unavailable'))
        self.adapter.request = Mock(return_value=None)
        self.service.cycle()
        state = self.control.state()
        self.assertEqual(state['heartbeat']['error'], 'network unavailable')
        self.assertIn('network unavailable', state['tasks'][0]['phase'])
        self.adapter.request.assert_not_called()
        self.adapter.refresh.side_effect = None
        self.adapter.resources = {REQUEST: dict(id=REQUEST, status='unknown')}
        self.service.cycle()
        state = self.control.state()
        self.assertIsNone(state['heartbeat']['error'])
        self.assertIn('可用状态待核查', state['tasks'][0]['phase'])
        self.assertIsNone(read_json(self.store.root/'service-status.json')['error'])

    def test_browser_approved_task_submits_once_and_persists_receipt(self):
        task = self.task()
        self.adapter.refresh = Mock()
        self.adapter.lark = Mock(side_effect=[{'questions': []}, {'record_id': 'receipt'}])
        self.service.cycle()
        task = self.store.get(task['id'])
        request = task['internal']['request_uuid']
        folder = self.home/'.local/state/markflow-gpu-requests'/request
        self.assertEqual(read_json(folder/'state.json')['state'], 'submitted')
        self.assertEqual(read_json(folder/'receipt.json'), {'record_id': 'receipt'})
        self.assertEqual(task['public']['request_uuid'], request)
        self.assertEqual(len(self.adapter.lark.call_args_list), 2)
        self.assertIn('+form-submit', self.adapter.lark.call_args_list[1].args[0])
        self.service.cycle()
        self.assertEqual(len(self.adapter.lark.call_args_list), 2)

    def test_form_timeout_retains_uuid_and_never_retries_submission(self):
        task = self.task()
        self.adapter.refresh = Mock()
        self.adapter.lark = Mock(side_effect=[{'questions': []}, subprocess.TimeoutExpired('form-submit', 90)])
        self.service.cycle()
        request = self.store.get(task['id'])['internal']['request_uuid']
        folder = self.home/'.local/state/markflow-gpu-requests'/request
        self.assertEqual(read_json(folder/'state.json')['state'], 'submission_unknown')
        self.service.cycle()
        self.assertEqual(len(self.adapter.lark.call_args_list), 2)
        self.assertIn('提交回执待核查', self.control.state()['tasks'][0]['phase'])

    def enable_replacement(self):
        self.store.metadata('resource_policy', {'replace_timed_out_gpu': True})
        folder = self.home/'.local/state/markflow-gpu-requests'/REQUEST
        atomic_json(folder/'request.json', {'fields': {'服务器用户名': 'linlishuo', '资源类型': 'H卡离线', '卡数': 1}})
        atomic_json(folder/'state.json', {'request': REQUEST, 'state': 'submitted'})
        resource = dict(id=REQUEST, status='unknown', recorded_phase='submitted',
                        ready_message='old-ready', type='H卡离线', gpus=1,
                        error='GPU 检查超时；不会据此重复申请')
        self.adapter.resources = {REQUEST: resource}
        self.adapter.refresh = Mock()
        return resource

    def test_timeout_policy_submits_one_replacement_and_keeps_old_state_unknown(self):
        task = self.task()
        old = self.enable_replacement()
        self.adapter.lark = Mock(side_effect=[{'questions': []}, {'record_id': 'new-receipt'}])
        self.service.cycle()
        task = self.store.get(task['id'])
        request = task['internal']['request_uuid']
        self.assertNotEqual(request, REQUEST)
        self.assertEqual(task['internal']['timeout_replacement']['prior_requests'], [REQUEST])
        state = read_json(self.home/'.local/state/markflow-gpu-requests'/request/'state.json')
        self.assertEqual(state['state'], 'submitted')
        self.assertEqual(state['timeout_replacement']['request'], request)
        self.assertEqual(old['status'], 'unknown')
        self.service.cycle()
        self.assertEqual(len(self.adapter.lark.call_args_list), 2)
        self.assertIn(request, self.control.state()['tasks'][0]['phase'])

    def test_cli_and_web_state_replay_probe_replacement_claim_and_training(self):
        task = self.task('synthetic training')
        task_id = task['id']
        run = self.store.root/'tasks'/task_id/'run'
        old = self.enable_replacement()
        old.update(status='ready', probe={'job': 'read-only', 'at': time.time()})
        self.adapter.begin_task_sampling = Mock()

        def snapshot(state, stage=None):
            view = self.control.state()['tasks'][0]
            output = io.StringIO()
            with patch('gpuqueue.cli.DEFAULT_ROOT', self.store.root), redirect_stdout(output):
                cli(['status', task_id])
            [status] = json.loads(output.getvalue())
            self.assertIn('allocations', status.pop('gpu'))
            self.assertEqual(status, view)
            self.assertEqual(view['state'], state)
            self.assertEqual(view.get('queue_stage'), stage)
            self.assertTrue(view['phase_updated_at'])
            return view

        self.service.cycle()
        self.assertIn('探测已有 GPU', snapshot('waiting_gpu', 'probing')['phase'])
        old.update(status='unknown', probe_timeout={'at': now(), 'job': 'read-only'})
        self.store.metadata('resource_policy', {'replace_timed_out_gpu': False})
        self.service.cycle()
        self.assertIn('超时', snapshot('waiting_gpu', 'probe_timeout')['phase'])
        self.store.metadata('resource_policy', {'replace_timed_out_gpu': True})

        def form(argv, **_):
            if '+form-detail' in argv:
                self.assertIn('超时', self.store.get(task_id)['public']['phase'])
                return {'questions': []}
            self.assertIn('等待平台回执', snapshot('waiting_gpu', 'replacement_submitting')['phase'])
            return {'record_id': 'synthetic-receipt'}

        self.adapter.lark = Mock(side_effect=form)
        self.service.cycle()
        replacement = snapshot('waiting_gpu', 'replacement_submitted')
        self.assertIn('已补申请一次', replacement['phase'])
        self.assertEqual(old['status'], 'unknown')
        self.adapter.resources[replacement['request_uuid']].update(status='online', telemetry={
            'at': time.time(), 'gpus': [{'uuid': 'GPU-synthetic', 'total_mb': 81920, 'used_mb': 0}], 'apps': [],
        })

        def submit_compute(*_):
            self.assertIn('投放回执', snapshot('dispatching', 'compute_receipt')['phase'])
            return 'compute'

        self.adapter.submit_job = Mock(side_effect=submit_compute)
        self.service.cycle()
        self.assertEqual(snapshot('dispatching', 'waiting_claim')['job_uuid'], 'compute')
        self.service.cycle()
        self.assertIn('领取', snapshot('dispatching', 'waiting_claim')['phase'])

        begin = time.time()
        runner = {'state': 'running', 'started_at': begin, 'updated_at': begin, 'stage': 0,
                  'steps': [{'state': 'running', 'started_at': begin}]}
        atomic_json(run/'status.json', runner)
        self.service.cycle()
        self.assertEqual(snapshot('running')['progress']['source'], 'runner_status')
        log = run/'step-0.log'
        log.write_text('checkpoint directory prepared\n')
        self.service.cycle()
        fallback = snapshot('running')['progress']
        self.assertEqual(fallback['source'], 'step_log')
        self.assertTrue(fallback['updated_at'])
        log.write_text(' 94%|██████ | 803/850 [00:00<00:01, 4it/s]\r')
        os.utime(log, (begin+1, begin+1))
        self.service.cycle()
        progress = snapshot('running')['progress']
        self.assertEqual((progress['source'], progress['step'], progress['total_steps']), ('training_log', 803, 850))
        self.assertNotEqual(progress['updated_at'], fallback['updated_at'])
        log.write_text('step diagnostics\n' * 500)
        atomic_json(run/'status.json', dict(runner, state='failed', error='synthetic training error',
                                             finished_at=begin+2, updated_at=begin+2))
        self.service.cycle()
        failed = snapshot('failed')
        self.assertEqual(failed['phase'], 'synthetic training error')
        self.assertEqual(failed['progress'], progress)
        atomic_json(run/'status.json', runner)
        self.service.cycle()
        self.assertEqual(snapshot('failed'), failed)
        self.adapter.submit_job.assert_called_once()
        self.assertEqual(self.adapter.lark.call_count, 2)

    def test_legacy_failed_task_keeps_its_phase_when_a_live_snapshot_arrives(self):
        task = self.task('synthetic history')
        task['internal'].update(dispatch='submitted', job_uuid='compute', request_uuid=REQUEST)
        task['public'].update(state='failed', phase='等待 GPU 执行入口领取任务', failureReason='synthetic failure',
                              step_records=[{'state': 'failed', 'finished_at': 1000,
                                             'log': '{"epoch": 0.95, "step": 803, "total_steps": 850}'}])
        self.store.save(task)
        run = self.store.root/'tasks'/task['id']/'run'
        atomic_json(run/'status.json', {'state': 'running', 'started_at': time.time(), 'updated_at': time.time()})
        self.adapter.refresh = Mock()
        self.service.cycle()
        view = self.control.state()['tasks'][0]
        self.assertEqual(view['state'], 'failed')
        self.assertEqual(view['phase'], 'synthetic failure')
        self.assertEqual(view['progress'], {
            'source': 'archived_training_log', 'updated_at': '1970-01-01T00:16:40+00:00', 'step_index': 0,
            'epoch': 0.95, 'step': 803, 'total_steps': 850,
        })

    def test_replacement_budget_survives_restart_and_second_gpu_timeout(self):
        task = self.task()
        self.enable_replacement()
        self.adapter.lark = Mock(side_effect=[{'questions': []}, {'record_id': 'receipt'}])
        self.service.cycle()
        task = self.store.get(task['id'])
        request = task['internal']['request_uuid']
        self.adapter.resources[request].update(status='unknown', ready_message='new-ready',
                    error='GPU 检查超时', recorded_phase='submitted')
        self.adapter.persist()
        restarted = Markflow(self.store, self.adapter.config)
        restarted.check_auth = Mock()
        restarted.refresh = Mock()
        restarted.lark = Mock()
        Service({}, self.store, restarted).cycle()
        restarted.lark.assert_not_called()
        self.assertIn('已补申请一次', self.control.state()['tasks'][0]['phase'])
        self.assertEqual(self.store.get(task['id'])['internal']['request_uuid'], request)

    def test_pending_or_ambiguous_submission_or_generic_unknown_cannot_replace(self):
        task = self.task()
        self.enable_replacement()
        self.service.sync()
        task = self.store.get(task['id'])
        for changes in [dict(status='pending'), dict(recorded_phase='submission_unknown'),
                        dict(error='notification network timeout'), dict(ready_message=None)]:
            with self.subTest(changes=changes):
                resource = self.enable_replacement()
                resource.update(changes)
                self.adapter.lark = Mock()
                self.assertIsNone(self.adapter.request(task))
                self.adapter.lark.assert_not_called()

    def test_timeout_replacement_does_not_authorize_unstarted_or_dispatched_tasks(self):
        task = self.task()
        self.enable_replacement()
        self.adapter.lark = Mock()
        with self.assertRaises(PlatformError):
            self.adapter.request(task)
        task['internal'].update(approved_at='browser', job_uuid='existing-job', dispatch='submitted')
        self.assertIsNone(self.adapter.request(task))
        self.adapter.lark.assert_not_called()

    def test_timeout_after_ready_before_dispatch_can_use_a_new_request_uuid(self):
        task = self.task()
        self.enable_replacement()
        self.service.sync()
        task = self.store.get(task['id'])
        task['internal']['request_uuid'] = REQUEST
        self.store.save(task)
        self.adapter.lark = Mock(side_effect=[{'questions': []}, {'record_id': 'receipt'}])
        self.service.cycle()
        self.assertNotEqual(self.store.get(task['id'])['internal']['request_uuid'], REQUEST)

    def test_form_timeout_on_replacement_preserves_new_uuid_without_retry(self):
        task = self.task()
        self.enable_replacement()
        self.adapter.lark = Mock(side_effect=[{'questions': []}, subprocess.TimeoutExpired('form-submit', 90)])
        self.service.cycle()
        task = self.store.get(task['id'])
        request = task['internal']['request_uuid']
        self.assertEqual(task['public']['request_uuid'], request)
        self.assertNotEqual(request, REQUEST)
        self.service.cycle()
        self.assertEqual(len(self.adapter.lark.call_args_list), 2)
        self.assertIn('提交回执待核查', self.control.state()['tasks'][0]['phase'])

    def test_existing_healthy_gpu_is_reused_before_requesting_replacement(self):
        self.task()
        self.enable_replacement()
        self.adapter.resources['healthy'] = dict(id='healthy', status='online', type='H卡离线',
            telemetry=dict(at=time.time(), gpus=[dict(uuid='GPU-ready', total_mb=81559, used_mb=1)], apps=[]))
        self.adapter.lark = Mock()
        self.service.dispatch = Mock()
        self.service.cycle()
        self.service.dispatch.assert_called_once()
        self.assertEqual(self.service.dispatch.call_args.args[1][0]['id'], 'healthy')
        self.adapter.lark.assert_not_called()

    def test_actual_probe_timeout_records_evidence_without_claiming_release(self):
        resource = dict(id=REQUEST, status='ready', probe=dict(job='unclaimed', at=time.time()-181))
        self.adapter.refresh_probe(resource)
        self.assertTrue(self.adapter.probe_timed_out(resource))
        self.assertEqual(resource['status'], 'unknown')
        self.assertEqual(resource['probe_timeout']['job'], 'unclaimed')

    def test_gpu_side_nvidia_query_timeout_is_eligible_for_replacement(self):
        resource = self.enable_replacement()
        resource.update(status='ready', probe=dict(job='gpu-side-timeout', at=time.time()))
        folder = self.adapter.job_folder(REQUEST)/'gpu-side-timeout'
        atomic_json(folder/'status.json', dict(state='finished', exit_code=124))
        (folder/'output.log').write_text('GPUQ_PROBE_TIMEOUT=1\n')
        self.adapter.refresh_probe(resource)
        self.assertTrue(self.adapter.probe_timed_out(resource))
        task = self.task()
        self.service.sync()
        self.assertEqual([r['id'] for r in self.adapter.replacement_candidates(self.store.get(task['id']))], [REQUEST])

    def test_generic_probe_failure_is_not_treated_as_timeout(self):
        resource = self.enable_replacement()
        resource.pop('error')
        resource.update(status='ready', probe=dict(job='failed-probe', at=time.time()))
        folder = self.adapter.job_folder(REQUEST)/'failed-probe'
        atomic_json(folder/'status.json', dict(state='finished', exit_code=124))
        (folder/'output.log').write_text('unrelated exit code\n')
        self.adapter.refresh_probe(resource)
        self.assertFalse(self.adapter.probe_timed_out(resource))

    def test_old_notice_failure_does_not_veto_authorized_timeout_replacement(self):
        task = self.task()
        old = self.enable_replacement()
        del self.adapter.refresh
        self.adapter.lark = Mock(side_effect=[PlatformError('old notice unavailable'),
                                             {'questions': []}, {'record_id': 'new-receipt'}])
        self.service.cycle()
        task = self.store.get(task['id'])
        self.assertIsNotNone(task['internal']['request_uuid'])
        self.assertEqual(old['notice_error'], 'old notice unavailable')
        self.assertIsNone(self.control.state()['heartbeat']['error'])

    def test_old_notice_failure_does_not_block_an_existing_replacement(self):
        task = self.task()
        old = self.enable_replacement()
        self.adapter.lark = Mock(side_effect=[{'questions': []}, {'record_id': 'receipt'}])
        self.service.cycle()
        new_request = self.store.get(task['id'])['internal']['request_uuid']
        old['notice_checked'] = 0
        del self.adapter.refresh
        def notices(args, **kwargs):
            if REQUEST in args:
                raise PlatformError('old notice unavailable')
            self.assertIn(new_request, args)
            return {'messages': []}
        self.adapter.lark = Mock(side_effect=notices)
        self.service.cycle()
        self.assertIsNone(self.control.state()['heartbeat']['error'])
        self.assertIn(new_request, self.control.state()['tasks'][0]['phase'])


if __name__ == '__main__':
    unittest.main()
