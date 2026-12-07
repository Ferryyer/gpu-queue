from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from gpuqueue import cli
from gpuqueue.core import HOME, Store, atomic_json, read_json
from gpuqueue.platform import Markflow, TRUSTED_SENDER
from gpuqueue.service import Service


REQUEST = '11111111-1111-4111-8111-111111111111'
DEVICES = [f'GPU-fixture-{index}' for index in range(4)]


class HandoffTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory(dir=HOME/'scratch')
        self.addCleanup(root.cleanup)
        self.home = Path(root.name)
        self.store = Store(self.home/'queue')
        self.adapter = Markflow(self.store, {'home': str(self.home), 'username': 'fixture'})
        self.adapter.refresh = Mock()
        self.adapter.begin_task_sampling = Mock()
        self.adapter.submit_job = Mock(side_effect=['job-a', 'job-b'])
        self.adapter.request = Mock(wraps=self.adapter.request)
        self.adapter.lark = Mock(side_effect=AssertionError('Unexpected platform call'))
        self.resource = self.adapter.resources[REQUEST] = {
            'id': REQUEST, 'status': 'online', 'type': 'H卡离线', 'gpus': 4,
            'ownership': 'queue', 'owned_by_gpuq': True, 'release_when_done': True,
        }
        self.sample()
        self.service = Service({}, self.store, self.adapter)
        self.store.metadata('resource_policy', {'release_when_queue_idle': True})
        self.project = self.home/'project'
        self.project.mkdir()
        (self.project/'fixture.py').write_text(
            'from pathlib import Path\nimport os, sys, time\n'
            'out = Path(sys.argv[2])\n'
            'if sys.argv[1] == "validate":\n'
            '    assert len(os.environ["CUDA_VISIBLE_DEVICES"].split(",")) == 4\n'
            '    out.write_text("checkpoint")\n'
            'else:\n'
            '    assert os.environ["CUDA_VISIBLE_DEVICES"] == ""\n'
            '    assert (out.parent / "checkpoint.txt").read_text() == "checkpoint"\n'
            '    for _ in range(150):\n'
            '        if (out.parent / "proceed").exists(): break\n'
            '        time.sleep(.02)\n'
            '    out.write_text("package")\n')

    def sample(self, *, at=None, apps=None):
        self.resource['telemetry'] = {
            'at': time.time() if at is None else at,
            'gpus': [{'uuid': uid, 'total_mb': 81920, 'used_mb': 1} for uid in DEVICES],
            'apps': apps or [],
        }

    def task(self, title, *, cpu=False, approve=True):
        steps = [
            {'name': 'Validate', 'argv': ['/usr/bin/python3', '{code}/fixture.py', 'validate', '{outputs}/checkpoint.txt'],
             'outputs': ['{outputs}/checkpoint.txt']},
            {'name': 'Package', 'argv': ['/usr/bin/python3', '{code}/fixture.py', 'package', '{outputs}/package.txt'],
             'outputs': ['{outputs}/package.txt'], **({'executor': 'cpu'} if cpu else {})},
        ]
        task, _ = self.store.submit({'project': str(self.project), 'title': title, 'code_files': ['fixture.py'],
                                    'resources': {'gpus': 4, 'memory_gb': 74 if title == 'First' else 64}, 'steps': steps})
        if approve:
            self.service.control.start(task['id'], task['digest'])
        return task

    def folder(self, task):
        return self.store.root/'tasks'/task['id']

    def saved(self, task):
        return self.store.get(task['id'])

    def status(self, task=None):
        self.adapter.persist()
        output = io.StringIO()
        with patch('gpuqueue.cli.DEFAULT_ROOT', self.store.root), redirect_stdout(output):
            cli.main(['status', *([task['id']] if task else [])])
        return json.loads(output.getvalue())

    def executor_return(self, task, *, exit_code=0, job_state='finished'):
        internal = self.saved(task)['internal']
        stamp = time.time()
        atomic_json(self.folder(task)/'run/gpu-return.json', {
            'task': task['id'], 'digest': task['digest'], 'request': REQUEST, 'at': stamp,
            'approved_at': internal['approved_at'], 'gpu_uuids': DEVICES, 'exit_code': exit_code,
        })
        self.platform_exit(state=job_state, exit_code=exit_code)

    def platform_exit(self, *, state='finished', exit_code=0):
        atomic_json(self.adapter.job_folder(REQUEST)/'job-a/status.json', {
            'state': state, 'at': time.time(), 'uid': os.getuid(), 'exit_code': exit_code,
        })

    def gpu_phase(self, task):
        executable = self.home/'nvidia-smi'
        executable.write_text('#!/bin/sh\nif [ "$1" = "--query-gpu=uuid" ]; then printf "%s\\n" '
                              + ' '.join(DEVICES) + '; fi\n')
        executable.chmod(0o700)
        folder = self.folder(task)
        command = self.adapter.submit_job.call_args.args[1]
        subprocess.run(command, check=True, timeout=10, env={**os.environ, 'PATH': f'{self.home}:/usr/bin:/bin'})
        self.platform_exit()
        return folder

    def test_gpu_pack_and_missing_return_receipt_hold_all_four_devices(self):
        first, second = self.task('First'), self.task('Second')
        self.service.tick()
        folder = self.folder(first)
        stamp = time.time()
        atomic_json(folder/'run/status.json', {'state': 'running', 'stage': 1, 'steps': [],
                                              'started_at': stamp-400, 'updated_at': stamp})
        self.resource['samples'] = [{'at': stamp-offset, 'utilization': 0} for offset in (300, 240, 180, 120, 60, 0)]
        self.service.tick()
        self.assertIsNone(self.saved(second)['internal']['job_uuid'])
        blocked = self.status(second)[0]
        self.assertEqual(blocked['state'], 'waiting_gpu')
        self.assertIn('仍被占用', blocked['gpu']['reason'])
        allocation = blocked['gpu']['allocations'][0]
        self.assertEqual(allocation['ownership'], 'queue')
        self.assertEqual(allocation['holds'][0]['device_uuids'], DEVICES)
        self.assertIsNone(blocked['gpu']['admission'])
        atomic_json(folder/'run/status.json', {'state': 'completed', 'stage': 2, 'steps': [],
                                               'started_at': stamp-400, 'updated_at': stamp, 'finished_at': stamp})
        self.platform_exit()
        self.service.tick()
        self.assertIn('归还回执', self.saved(second)['public']['phase'])
        self.assertEqual(self.resource['release']['state'], 'armed')
        gpu = self.status(second)[0]['gpu']
        self.assertIn('归还回执', gpu['reason'])
        self.assertIsNone(gpu['allocations'][0]['executor_receipt'])
        self.assertIsNone(gpu['allocations'][0]['platform_receipt'])
        self.executor_return(first)
        (self.adapter.job_folder(REQUEST)/'job-a/status.json').unlink()
        self.service.tick()
        self.assertIn('归还回执', self.saved(second)['public']['phase'])
        self.platform_exit()
        self.service.tick()
        self.assertIn('新 GPU 采样', self.saved(second)['public']['phase'])
        self.sample(apps=[[DEVICES[0], '123']])
        self.service.tick()
        self.assertIsNone(self.saved(second)['internal']['job_uuid'])
        self.sample()
        self.service.tick()
        self.assertEqual(self.saved(second)['internal']['gpu_uuids'], DEVICES)
        self.assertLess(self.saved(first)['internal']['gpu_return']['at'], self.saved(second)['internal']['dispatched_at'])
        _, admitted = self.status()
        self.assertEqual(admitted['gpu']['admission']['device_uuids'], DEVICES)
        receipt = admitted['gpu']['allocations'][0]['executor_receipt']
        self.assertEqual(receipt['task_id'], first['id'])
        self.assertLess(receipt['at'], admitted['gpu']['admission']['sample_at'])
        self.assertEqual(self.status({'id': 'GQ-missing'}), [])
        self.adapter.lark.assert_not_called()

    def test_failed_job_receipt_allows_reuse_after_fresh_sample(self):
        first, second = self.task('First', cpu=True), self.task('Second')
        self.service.tick()
        stamp = time.time()
        atomic_json(self.folder(first)/'run/status.json', {
            'state': 'gpu_finished', 'stage': 1, 'steps': [],
            'started_at': stamp, 'updated_at': stamp, 'finished_at': stamp,
        })
        self.executor_return(first)
        self.platform_exit(state='failed', exit_code=1)
        self.service.tick()
        self.assertIsNone(self.saved(first)['internal'].get('gpu_return'))
        self.assertIn('归还回执', self.saved(second)['public']['phase'])
        self.adapter.submit_job.assert_called_once()

        self.executor_return(first, exit_code=1, job_state='failed')
        self.service.tick()
        self.assertEqual(self.saved(first)['internal']['gpu_return']['exit_code'], 1)
        self.assertIn('新 GPU 采样', self.saved(second)['public']['phase'])
        self.adapter.submit_job.assert_called_once()
        self.sample()
        self.service.tick()
        self.assertEqual(self.saved(first)['public']['state'], 'interrupted')
        self.assertEqual(self.saved(second)['internal']['gpu_uuids'], DEVICES)
        self.assertFalse((self.folder(first)/'run/cpu-handoff.json').exists())
        self.assertEqual(self.service.cpu_processes, {})

    def check_legacy_stop_allows_reuse(self, *, already_confirmed):
        first, second = self.task('First'), self.task('Second')
        self.service.tick()
        self.service.control.stop(first['id'], first['digest'])
        if already_confirmed:
            self.service.control.confirm_stop(first['id'], first['digest'])
            self.service = Service({}, self.store, self.adapter)
        self.service.sync()
        internal = self.saved(first)['internal']
        self.assertTrue(internal['return_protocol'])
        self.assertEqual(bool(internal.get('stop_confirmed')), already_confirmed)
        path = self.folder(first)/'run/stop-result.json'
        proof = {'state': 'stopped', 'mode': 'legacy', 'task': first['id'], 'digest': first['digest'],
                 'stop_at': internal['stop_requested_at'], 'uid': os.getuid(), 'request': REQUEST,
                 'job': internal['job_uuid'], 'at': time.time()}
        atomic_json(path, {**proof, 'job': 'wrong-job'})
        self.service.tick()
        self.assertIsNone(self.saved(first)['internal'].get('gpu_return'))
        self.adapter.submit_job.assert_called_once()

        atomic_json(path, proof)
        self.service.tick()
        stopped = self.saved(first)
        self.assertEqual(stopped['public']['state'], 'stopped')
        self.assertEqual(stopped['public']['gpu_handoff'], 'returned')
        self.assertTrue(stopped['internal']['stop_confirmed'])
        self.assertEqual(stopped['internal']['gpu_return'], {'source': 'stop', 'at': proof['at']})
        self.assertIn('新 GPU 采样', self.saved(second)['public']['phase'])
        self.adapter.submit_job.assert_called_once()
        self.assertFalse((self.folder(first)/'run/gpu-return.json').exists())
        self.sample()
        self.service = Service({}, self.store, self.adapter)
        self.service.tick()
        self.assertEqual(self.saved(second)['internal']['gpu_uuids'], DEVICES)
        self.assertEqual(self.adapter.submit_job.call_count, 2)

    def test_legacy_stop_fallback_records_return_without_supervisor_receipt(self):
        self.check_legacy_stop_allows_reuse(already_confirmed=False)

    def test_previously_confirmed_legacy_stop_recovers_missing_return(self):
        self.check_legacy_stop_allows_reuse(already_confirmed=True)

    @unittest.skipUnless(Path('/proc/self/status').is_file(), 'Linux procfs unavailable')
    def test_cpu_pack_allows_next_approved_gpu_job_during_local_pack(self):
        first, second = self.task('First', cpu=True), self.task('Second', approve=False)
        self.service.tick()
        folder = self.gpu_phase(first)
        self.service.tick()
        process = self.service.cpu_processes[first['id']]
        self.addCleanup(process.wait, 10)
        self.assertEqual(self.resource['release']['state'], 'pending_interface')
        self.assertFalse(self.resource['release']['released'])
        self.adapter.submit_job.assert_called_once()
        self.service.control.start(second['id'], second['digest'])
        self.sample()
        self.service.tick()
        self.assertIsNone(process.poll())
        self.assertEqual(self.saved(second)['internal']['gpu_uuids'], DEVICES)
        self.assertFalse((folder/'outputs/package.txt').exists())
        for _ in range(100):
            if (folder/'run/cpu-supervisor.claim').exists():
                break
            time.sleep(.01)
        self.assertTrue((folder/'run/cpu-supervisor.claim').exists())
        self.service = Service({}, self.store, self.adapter)
        self.service.tick()
        self.assertEqual(self.service.cpu_processes, {})
        (folder/'outputs/proceed').touch()
        self.assertEqual(process.wait(10), 0)
        self.service.tick()
        self.assertEqual(self.saved(first)['public']['state'], 'completed')
        self.assertEqual((folder/'outputs/package.txt').read_text(), 'package')
        self.assertEqual(read_json(folder/'run/cpu-status.json')['steps'][-1]['state'], 'completed')

    @unittest.skipUnless(Path('/proc/self/status').is_file(), 'Linux procfs unavailable')
    def test_changed_shared_output_blocks_handoff(self):
        first, second = self.task('First', cpu=True), self.task('Second')
        self.service.tick()
        folder = self.gpu_phase(first)
        (folder/'outputs/checkpoint.txt').unlink()
        self.sample()
        self.service.tick()
        self.assertEqual(self.saved(first)['public']['gpu_handoff'], 'artifacts_pending')
        self.assertIn('共享产物', self.saved(second)['public']['phase'])
        self.adapter.submit_job.assert_called_once()
        self.assertEqual(self.service.cpu_processes, {})
        self.service.control.stop(first['id'], first['digest'])
        self.service.tick()
        self.assertEqual(self.saved(first)['public']['state'], 'stopped')
        self.assertEqual(self.saved(second)['internal']['gpu_uuids'], DEVICES)
        self.assertEqual(self.service.cpu_processes, {})

    def test_unknown_ownership_and_unconfirmed_release(self):
        candidate = self.task('Second')
        folder = self.home/'.local/state/markflow-gpu-requests'/REQUEST
        atomic_json(folder/'request.json', {'fields': {'服务器用户名': 'different-member'}})
        self.adapter.discover()
        self.service.tick()
        self.assertIn('归属待核查', self.saved(candidate)['public']['phase'])
        self.assertNotIn('release', self.resource)
        gpu = self.status(candidate)[0]['gpu']
        self.assertIn('归属待核查', gpu['reason'])
        self.assertEqual(gpu['allocations'][0]['ownership'], 'unknown')
        self.assertIsNone(gpu['allocations'][0]['release'])
        self.adapter.submit_job.assert_not_called()
        bound = self.saved(candidate)
        bound['internal']['request_uuid'] = REQUEST
        self.store.save(bound)
        self.service.control.stop(candidate['id'], candidate['digest'])
        atomic_json(folder/'request.json', {'fields': {'服务器用户名': 'fixture', '资源类型': 'H卡离线', '卡数': 4}})
        self.adapter.discover()
        self.service.tick()
        self.assertEqual(self.resource['release']['state'], 'pending_interface')
        waiting = self.task('Waiting')
        self.resource['status'] = 'unknown'
        self.service.sync()
        missing = self.status(waiting)[0]['gpu']['allocations'][0]
        self.assertEqual(missing['release']['state'], 'pending_interface')
        self.assertFalse(missing['release']['released'])
        self.assertIsNone(missing['platform_receipt'])
        self.service.control.stop(waiting['id'], waiting['digest'])
        self.adapter.lark = Mock(return_value={'messages': [{
            'sender': {'id': TRUSTED_SENDER}, 'content': f'GPU实例已回收\n申请：{REQUEST}',
        }]})
        self.adapter.refresh_notice(self.resource)
        self.service.tick()
        self.assertEqual(self.resource['release']['state'], 'confirmed')
        self.assertTrue(self.resource['release']['released'])
        confirmed = self.status(candidate)[0]['gpu']['allocations'][0]
        self.assertEqual(confirmed['platform_receipt']['source'], 'feishu_notice')
        self.assertTrue(confirmed['release']['released'])
