"""Exercise the conversation-to-queue flow with synthetic Feishu and GPU data."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import pwd
import sqlite3
from subprocess import CompletedProcess, TimeoutExpired
import tempfile
from threading import Barrier
import unittest
from unittest.mock import Mock, patch

from gpuqueue import cli
from gpuqueue.chat import BATCH_LIFETIME_MS, ChatStart
from gpuqueue.control import Control, ControlError, QueueChanged
from gpuqueue.core import Store, atomic_json, canonical, document_digest, read_json
from gpuqueue.feishu import CHAT_SCOPES, SCOPES, FeishuAuthError
from gpuqueue.platform import Markflow, PlatformError
from gpuqueue.service import Service


class ChatStartTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.clock = 1_800_000_000_000
        for change in (patch('gpuqueue.core.HOME', self.root),
                       patch('gpuqueue.chat.milliseconds', side_effect=lambda: self.clock)):
            change.start()
            self.addCleanup(change.stop)
        (self.root/'step.py').write_text('pass\n')
        self.store = Store(self.root/'queue')
        self.config = dict(home=str(self.root), username=pwd.getpwuid(os.getuid()).pw_name,
                           feishu_open_id='ou_syntheticOwner', approval_chat_id='oc_syntheticGroup')
        self.scopes = CHAT_SCOPES
        self.identity = self.config['feishu_open_id']
        self.messages = []
        self.platform = Markflow(self.store, self.config)
        self.platform.run = Mock(side_effect=self.feishu_response)
        self.chat = ChatStart(self.store, self.config, self.platform)
        self.tasks = [self.submit(index) for index in (1, 2, 3)]

    def submit(self, index, **version):
        return self.store.submit({
            'schema_version': 1,
            'title': f'Synthetic task {index}',
            'project': str(self.root),
            'code_files': ['step.py'],
            'resources': {'type': 'H卡离线', 'gpus': index, 'estimated_hours': index / 2, 'memory_gb': 4},
            'steps': [{'argv': ['/usr/bin/python3', '{code}/step.py']}],
        }, **version)[0]

    def feishu_response(self, argv, *, timeout):
        expected_prefix = ['lark-cli', '--profile', '众解深算']
        self.assertEqual(argv[:3], expected_prefix)
        if argv[3:] == ['auth', 'status', '--json', '--verify']:
            data = {'identities': {'user': {'openId': self.identity, 'available': True,
                                           'verified': True, 'scope': ' '.join(sorted(self.scopes))}}}
        else:
            self.assertEqual(argv[3:7], ['api', 'GET', '/open-apis/im/v1/messages', '--params'])
            params = json.loads(argv[7])
            self.assertEqual(params['container_id'], self.config['approval_chat_id'])
            self.assertEqual(params['container_id_type'], 'chat')
            self.assertEqual(argv[8:], ['--as', 'user'])
            data = {'ok': True, 'identity': 'user', 'data': {'items': self.messages, 'has_more': False}}
        return CompletedProcess(argv, 0, canonical(data), '')

    def prepare(self):
        return self.chat.prepare([task['id'] for task in self.tasks[:2]])

    def message(self, batch, **changes):
        message = dict(
            message_id='om_syntheticConfirmation', chat_id=self.config['approval_chat_id'],
            msg_type='text', deleted=False, updated=False, create_time=str(self.clock),
            sender=dict(id=self.identity, sender_type='user', id_type='open_id'),
            body=dict(content=canonical({'text': batch['confirmation_text']})))
        return {**message, **changes}

    def assert_no_chat_start(self):
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM chat_start_receipts').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM chat_start_batches WHERE message_id IS NOT NULL').fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM queue_audit WHERE action LIKE 'chat_start:%'").fetchone()[0], 0)

    def test_two_receipts_replay_restart_and_simulated_dispatch(self):
        def select(task, active):
            devices = [f'GPU-fake-{index}' for index in range(task['doc']['resources']['gpus'])]
            return ({'id': 'synthetic-allocation'}, devices), ''

        platform = Mock(resources={}, select=Mock(side_effect=select),
                        job_folder=Mock(return_value=self.root/'simulated-jobs'))
        platform.submit_job.side_effect = ['synthetic-job-1', 'synthetic-job-2']
        service = Service(self.config, self.store, platform)
        batch = self.prepare()
        self.assertEqual([item['digest'] for item in batch['tasks']], [t['digest'] for t in self.tasks[:2]])
        self.assertEqual([item['resources'] for item in batch['tasks']], [t['doc']['resources'] for t in self.tasks[:2]])
        service.tick()
        platform.select.assert_not_called()
        self.messages = [self.message(batch)]
        result = self.chat.confirm(batch['batch_id'])
        receipts = result['receipts']
        self.assertEqual(len(receipts), 2)
        self.assertNotEqual(receipts[0]['receipt_id'], receipts[1]['receipt_id'])
        self.clock += BATCH_LIFETIME_MS
        self.messages.clear()
        restarted = ChatStart(Store(self.store.root), self.config, self.platform)
        self.assertEqual(restarted.confirm(batch['batch_id']), result)
        for receipt in receipts:
            self.assertEqual(restarted.receipt(receipt['receipt_id']), receipt)
            self.assertEqual(receipt['confirmation_message_id'], 'om_syntheticConfirmation')
        for _ in range(3):
            service.tick()
        self.assertEqual(platform.submit_job.call_count, 2)
        platform.request.assert_not_called()
        self.assertEqual([call.args[1][-1] for call in platform.submit_job.call_args_list],
                         [str(self.store.root/'tasks'/task['id']) for task in self.tasks[:2]])
        for receipt in receipts:
            task = self.store.get(receipt['task_id'])
            self.assertEqual(task['internal']['approval_receipt_id'], receipt['receipt_id'])
            self.assertTrue(any('飞书对话' in event for event in task['public']['events']))
        self.assertIsNone(self.store.get(self.tasks[2]['id'])['internal']['approved_at'])
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM queue_audit WHERE action LIKE 'chat_start:%'").fetchone()[0], 2)

    def test_withdrawal_rechecks_chat_approval_and_preserves_both_receipts(self):
        control = Control(self.store)
        task_id, digest = self.tasks[0]['id'], self.tasks[0]['digest']
        before = next(task for task in control.state()['tasks'] if task['id'] == task_id)
        batch = self.prepare()
        self.messages = [self.message(batch)]
        result = self.chat.confirm(batch['batch_id'])
        approval = result['receipts'][0]

        with self.assertRaises(QueueChanged):
            control.confirm_action(task_id, digest, 'withdraw', before['control_action']['token'])

        queued = next(task for task in control.state()['tasks'] if task['id'] == task_id)
        self.assertEqual(queued['state'], 'queued')
        self.assertEqual(queued['approval_receipt_id'], approval['receipt_id'])
        withdrawn = control.confirm_action(task_id, digest, 'withdraw', queued['control_action']['token'])
        cancelled = next(task for task in withdrawn['tasks'] if task['id'] == task_id)
        self.assertEqual(cancelled['state'], 'cancelled')
        self.assertEqual(cancelled['control_receipts'][0], withdrawn['receipt'])
        self.assertEqual(self.chat.receipt(approval['receipt_id']), approval)
        with self.assertRaises(QueueChanged):
            control.claim(task_id, digest, withdrawn['revision'])

    def test_wrong_sender_or_chat_ambiguous_edited_recalled_and_forwarded_messages(self):
        batch = self.prepare()
        wrong_sender = dict(id='ou_other', sender_type='user', id_type='open_id')
        for changes in (
                {'sender': wrong_sender}, {'sender': {**wrong_sender, 'id': self.identity, 'sender_type': 'app'}},
                {'chat_id': 'oc_other'}, {'msg_type': 'post'}, {'updated': True},
                {'deleted': True}, {'upper_message_id': 'om_forwarded'}, {'body': {'content': '{'}},
                {'body': {'content': canonical({'text': '好，开始吧'})}},
                {'body': {'content': canonical({'text': batch['confirmation_text']+' 吧'})}},
                {'create_time': str(self.clock - 1)}, {'create_time': str(self.clock + 1)}):
            with self.subTest(changes=changes):
                self.messages = [self.message(batch, **changes)]
                with self.assertRaisesRegex(ControlError, '有效确认消息'):
                    self.chat.confirm(batch['batch_id'])
                self.assert_no_chat_start()

    def test_chat_auth_requires_same_verified_member_and_limited_scope(self):
        self.scopes = SCOPES
        with self.assertRaisesRegex(FeishuAuthError, '授权范围'):
            ChatStart(self.store, self.config, self.platform)
        self.scopes = CHAT_SCOPES | {'im:message.send_as_user'}
        with self.assertRaisesRegex(FeishuAuthError, '授权范围'):
            ChatStart(self.store, self.config, self.platform)
        self.scopes = CHAT_SCOPES
        self.identity = 'ou_other'
        with self.assertRaisesRegex(FeishuAuthError, '不一致'):
            ChatStart(self.store, self.config, self.platform)
        self.identity = self.config['feishu_open_id']
        with self.assertRaisesRegex(ControlError, '先配置'):
            ChatStart(self.store, self.config | {'approval_chat_id': None}, self.platform)
        self.assert_no_chat_start()

    def test_confirmation_shared_database_remains_bound_to_original_group(self):
        batch = self.prepare()
        self.messages = [self.message(batch)]
        result = self.chat.confirm(batch['batch_id'])
        other = ChatStart(self.store, self.config | {'approval_chat_id': 'oc_other'}, self.platform)
        with self.assertRaisesRegex(ControlError, '批次不存在'):
            other.confirm(batch['batch_id'])
        with self.assertRaisesRegex(ControlError, '批次不存在'):
            other.receipt(result['receipts'][0]['receipt_id'])

    def test_expiry_during_message_read_and_before_retry(self):
        batch = self.prepare()
        self.messages = [self.message(batch)]

        def delayed(argv, *, timeout):
            response = self.feishu_response(argv, timeout=timeout)
            self.clock += BATCH_LIFETIME_MS
            return response

        self.platform.run.side_effect = delayed
        with self.assertRaisesRegex(ControlError, '已过期'):
            self.chat.confirm(batch['batch_id'])
        self.platform.run.reset_mock()
        with self.assertRaisesRegex(ControlError, '已过期'):
            self.chat.confirm(batch['batch_id'])
        self.platform.run.assert_not_called()
        self.assert_no_chat_start()

    def test_changed_row_budget_or_digest_aborts_entire_batch(self):
        batch = self.prepare()
        self.messages = [self.message(batch)]
        task = self.tasks[1]
        changed = task['doc'] | {'resources': task['doc']['resources'] | {'gpus': 4}}
        for digest in (task['digest'], document_digest(changed)):
            with self.subTest(digest=digest), self.store.connect() as db:
                db.execute('UPDATE tasks SET doc=?,digest=? WHERE id=?', (canonical(changed), digest, task['id']))
            with self.assertRaisesRegex(ControlError, '快照已变化'):
                self.chat.confirm(batch['batch_id'])
            self.assert_no_chat_start()
        self.assertTrue(all(task['approved_at'] is None for task in Control(self.store).state()['tasks']))

    def test_changed_frozen_manifest_or_code_aborts_entire_batch(self):
        batch = self.prepare()
        self.messages = [self.message(batch)]
        folder = self.store.root/'tasks'/self.tasks[1]['id']
        manifest, frozen = folder/'manifest.json', folder/'code/step.py'
        original = read_json(manifest)
        atomic_json(manifest, original | {'digest': self.tasks[0]['digest']})
        with self.assertRaisesRegex(ControlError, '固定任务快照已变化'):
            self.chat.confirm(batch['batch_id'])
        atomic_json(manifest, original)
        frozen.chmod(0o600)
        frozen.write_text('changed\n')
        with self.assertRaisesRegex(ControlError, '固定任务快照已变化'):
            self.chat.confirm(batch['batch_id'])
        self.assert_no_chat_start()

    def test_browser_start_still_works_and_wins_conflict(self):
        batch = self.prepare()
        self.messages = [self.message(batch)]
        browser = Control(self.store)
        task = self.tasks[1]
        state = browser.start(task['id'], task['digest'])
        self.assertEqual(state, browser.start(task['id'], task['digest']))
        with self.assertRaisesRegex(ControlError, '当前不可启动'):
            self.chat.confirm(batch['batch_id'])
        self.assert_no_chat_start()
        self.assertEqual(browser.state(), state)

    def test_replaced_or_withdrawn_draft_invalidates_an_entire_prepared_batch(self):
        original, withdrawn, unrelated = self.tasks
        batch = self.chat.prepare([unrelated['id'], original['id']])
        revised = self.submit(4, replaces=original['id'])
        self.messages = [self.message(batch)]
        with self.assertRaisesRegex(ControlError, '当前不可启动：'+original['id']):
            self.chat.confirm(batch['batch_id'])

        batch = self.chat.prepare([unrelated['id'], withdrawn['id']])
        task = next(task for task in self.chat.control.state()['tasks'] if task['id'] == withdrawn['id'])
        self.chat.control.confirm_action(withdrawn['id'], withdrawn['digest'], 'withdraw',
                                         task['control_action']['token'])
        self.messages = [self.message(batch)]
        with self.assertRaisesRegex(ControlError, '当前不可启动：'+withdrawn['id']):
            self.chat.confirm(batch['batch_id'])

        self.assert_no_chat_start()
        self.assertTrue(all(task['approved_at'] is None for task in self.chat.control.state()['tasks']))
        fresh_batch = self.chat.prepare([revised['id']])
        self.messages = [self.message(fresh_batch)]
        receipt, = self.chat.confirm(fresh_batch['batch_id'])['receipts']
        self.assertEqual(receipt['task_id'], revised['id'])
        self.assertEqual(receipt['digest'], revised['digest'])

    def test_parallel_confirmation_does_not_duplicate_approvals(self):
        batch = self.prepare()
        self.messages = [self.message(batch)]
        barrier = Barrier(2)

        def read_together(argv, *, timeout):
            barrier.wait(timeout=5)
            return self.feishu_response(argv, timeout=timeout)

        self.platform.run.side_effect = read_together
        with ThreadPoolExecutor(max_workers=2) as pool:
            confirmations = list(pool.map(self.chat.confirm, [batch['batch_id']]*2, timeout=10))
        self.assertEqual(confirmations[0], confirmations[1])
        self.assertEqual(Control(self.store).state()['revision'], 2)

    def test_used_message_id_cannot_approve_another_batch(self):
        batch = self.chat.prepare([self.tasks[0]['id']])
        self.messages = [self.message(batch)]
        self.chat.confirm(batch['batch_id'])
        other_batch = self.chat.prepare([self.tasks[1]['id']])
        self.messages = [self.message(other_batch)]
        with self.assertRaisesRegex(ControlError, '已用于其他批次'):
            self.chat.confirm(other_batch['batch_id'])
        self.assertEqual(Control(self.store).state()['revision'], 1)

    def test_receipt_write_failure_rolls_back_both_approvals(self):
        batch = self.prepare()
        self.messages = [self.message(batch)]
        with self.store.connect() as db:
            db.execute('''
                CREATE TRIGGER fail_second_receipt BEFORE INSERT ON chat_start_receipts
                WHEN NEW.item=2 BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END
            ''')
        with self.assertRaises(sqlite3.IntegrityError):
            self.chat.confirm(batch['batch_id'])
        self.assert_no_chat_start()
        self.assertEqual(Control(self.store).state()['revision'], 0)
        self.assertTrue(all(task['approved_at'] is None for task in Control(self.store).state()['tasks']))
        with self.store.connect() as db:
            db.execute('DROP TRIGGER fail_second_receipt')
        self.assertEqual(len(self.chat.confirm(batch['batch_id'])['receipts']), 2)

    def test_fetch_failure_leaves_batch_unapproved_and_retryable(self):
        batch = self.prepare()
        self.platform.run.side_effect = TimeoutExpired('synthetic lark-cli', 10)
        with self.assertRaises(PlatformError):
            self.chat.confirm(batch['batch_id'])
        self.assert_no_chat_start()
        self.platform.run.side_effect = self.feishu_response
        self.messages = [self.message(batch)]
        self.assertEqual(len(self.chat.confirm(batch['batch_id'])['receipts']), 2)

    def test_changed_digest_after_approval_is_not_selected_or_claimed(self):
        batch = self.prepare()
        self.messages = [self.message(batch)]
        self.chat.confirm(batch['batch_id'])
        task = self.tasks[0]
        changed = task['doc'] | {'resources': task['doc']['resources'] | {'gpus': 4}}
        digest = document_digest(changed)
        with self.store.connect() as db:
            db.execute('UPDATE tasks SET doc=?,digest=? WHERE id=?', (canonical(changed), digest, task['id']))
        platform = Mock(resources={})
        with self.assertRaisesRegex(PlatformError, '资源预算已变化'):
            Service(self.config, self.store, platform).tick()
        platform.select.assert_not_called()
        platform.request.assert_not_called()
        platform.submit_job.assert_not_called()
        control = Control(self.store)
        with self.assertRaises(QueueChanged):
            control.claim(task['id'], digest, control.state()['revision'])

    def test_cli_uses_private_config_and_returns_machine_readable_receipt(self):
        path = self.root/'connection.json'
        atomic_json(path, self.config)

        def run_platform(_adapter, argv, *, timeout):
            return self.feishu_response(argv, timeout=timeout)

        def invoke(*args):
            with redirect_stdout(io.StringIO()) as output:
                cli.main(['chat', *args])
            return json.loads(output.getvalue())

        with patch.multiple(cli, CONFIG_PATH=path, HOME=self.root), patch('gpuqueue.cli.Store', return_value=self.store), \
                patch.object(Markflow, 'run', autospec=True, side_effect=run_platform):
            path.chmod(0o644)
            with self.assertRaisesRegex(ValueError, '0600'):
                invoke('prepare', self.tasks[0]['id'])
            path.chmod(0o600)
            batch = invoke('prepare', *(task['id'] for task in self.tasks[:2]))
            self.messages = [self.message(batch)]
            results = invoke('confirm', batch['batch_id'])
            queried = invoke('receipt', results['receipts'][1]['receipt_id'])
            self.assertEqual(queried, {'ok': True, **results['receipts'][1]})

    def test_status_exposes_the_chat_receipt_and_queue_phase_together(self):
        batch = self.prepare()
        self.messages = [self.message(batch)]
        receipt = self.chat.confirm(batch['batch_id'])['receipts'][0]
        browser = Control(self.store).state()
        visible = next(task for task in browser['tasks'] if task['id'] == receipt['task_id'])
        with patch('gpuqueue.cli.DEFAULT_ROOT', self.store.root), redirect_stdout(io.StringIO()) as output:
            cli.main(['status', receipt['task_id']])
        [status] = json.loads(output.getvalue())
        self.assertEqual(status.pop('gpu')['allocations'], [])
        self.assertEqual(status, visible)
        self.assertTrue(browser['capabilities']['task_control_receipts'])
        self.assertEqual(visible['control_action']['action'], 'withdraw')
        self.assertEqual(visible['approval_receipt_id'], receipt['receipt_id'])
        self.assertEqual(visible['approval_digest'], self.tasks[0]['digest'])
        self.assertEqual(visible['state'], 'queued')
        self.assertEqual(visible['queue_stage'], 'checking_resources')
        self.assertEqual(visible['phase_updated_at'], visible['approved_at'])
