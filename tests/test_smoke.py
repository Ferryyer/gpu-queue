"""Exercise approval, rank supervision and formal execution with CPU fixtures."""
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import Mock, patch

from gpuqueue import runner
from gpuqueue.core import Store, atomic_json, normalize, read_json
from gpuqueue.service import Service


DEVICES = ['GPU-fixture-b', 'GPU-fixture-a']
RANK_WORKER = textwrap.dedent('''
    import os
    from pathlib import Path
    import subprocess
    import sys
    import time

    rank = int(os.environ['LOCAL_RANK'])
    assert os.environ['RANK'] == str(rank)
    assert os.environ['WORLD_SIZE'] == os.environ['LOCAL_WORLD_SIZE'] == '2'
    assert os.environ['CUDA_VISIBLE_DEVICES'] == 'GPU-fixture-b,GPU-fixture-a'
    print(f'phase=cuda-index cuda:{rank}')
    scratch = Path(os.environ['GPUQ_SMOKE_DIR'])
    outputs = Path(os.environ['GPUQ_OUTPUT_DIR'])
    mode = sys.argv[1]
    print('phase=generate-cache')
    (scratch / f'cache-{rank}').write_text(str(rank + 1))
    if mode != 'pass' and rank == 1:
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
        (outputs / 'peer-pids').write_text(f'{os.getpid()} {child.pid}')
    print('phase=all-reduce')
    if mode == 'early-exit' and rank == 0:
        while not (outputs / 'peer-pids').exists() or not (outputs / 'peer-pids').read_text():
            time.sleep(.01)
        raise RuntimeError('synthetic first exception')
    if mode != 'pass':
        time.sleep(30)
    while not all((scratch / f'cache-{peer}').exists() and (scratch / f'cache-{peer}').stat().st_size
                  for peer in range(2)):
        time.sleep(.01)
    total = sum(int((scratch / f'cache-{peer}').read_text()) for peer in range(2))
    assert total == 3
    (outputs / f'passed-{rank}').write_text(str(total))
''')


class SmokeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        mocks = ExitStack()
        self.addCleanup(mocks.close)
        mocks.enter_context(patch('gpuqueue.core.HOME', self.root))
        mocks.enter_context(patch.object(Path, 'home', return_value=self.root))
        (self.root / 'rank.py').write_text(RANK_WORKER)
        (self.root / 'formal.py').write_text(textwrap.dedent('''
            from pathlib import Path
            import sys
            root = Path(sys.argv[1])
            assert [(root / f'passed-{rank}').read_text() for rank in range(2)] == ['3', '3']
            (root / 'formal').write_text('ok')
        '''))
        self.manifest = {
            'schema_version': 2, 'title': 'Synthetic CUDA pipeline', 'project': str(self.root),
            'code_files': ['rank.py', 'formal.py'], 'resources': {'gpus': 2},
            'smoke': {'argv': [sys.executable, '{code}/rank.py', 'pass'], 'timeout_seconds': 4},
            'steps': [{'argv': [sys.executable, '{code}/formal.py', '{outputs}']}],
        }
        self.store = Store(self.root / 'queue')

    def test_smoke_is_frozen_and_uses_existing_cpu_validation(self):
        task, created = self.store.submit(self.manifest)
        self.assertTrue(created)
        self.assertEqual(task['public']['steps'], ['GPU 冒烟', '步骤 1'])
        self.assertIsNone(task['internal']['approved_at'])
        self.assertEqual(task['doc']['schema_version'], 2)
        self.assertEqual(task['doc']['steps'][0]['smoke_timeout_seconds'], 4)
        self.assertFalse((self.store.root / 'tasks' / task['id'] / 'run/approval.json').exists())
        changed = deepcopy(self.manifest)
        changed['smoke']['timeout_seconds'] = 5
        self.assertNotEqual(normalize(changed)[1], task['digest'])
        changed['schema_version'] = 1
        with self.assertRaisesRegex(ValueError, 'schema_version=2'):
            normalize(changed)
        for field, value in [('timeout_seconds', True), ('timeout_seconds', 0), ('timeout_seconds', 121),
                             ('env', {'LOCAL_RANK': '3'}), ('argv', [sys.executable, '{code}/missing.py'])]:
            with self.subTest(field=field, value=value):
                changed = deepcopy(self.manifest)
                changed['smoke'][field] = value
                with self.assertRaises(ValueError):
                    normalize(changed)

    def add_cpu_tail(self):
        self.manifest['steps'].append({
            'name': 'CPU package', 'executor': 'cpu',
            'argv': [sys.executable, '-c', textwrap.dedent('''
                import os
                from pathlib import Path
                assert os.environ['CUDA_VISIBLE_DEVICES'] == ''
                root = Path(os.environ['GPUQ_OUTPUT_DIR'])
                assert (root / 'formal').read_text() == 'ok'
                (root / 'package').write_text((root / 'passed-0').read_text())
            ''')],
            'outputs': ['{outputs}/package'],
        })

    def test_smoke_and_cpu_tail_follow_executor_and_output_rules(self):
        self.add_cpu_tail()
        self.manifest['smoke']['executor'] = 'cpu'
        with self.assertRaisesRegex(ValueError, 'smoke.executor'):
            normalize(self.manifest)
        self.manifest['smoke']['executor'] = 'gpu'
        with self.assertRaisesRegex(ValueError, 'GPU 阶段交接的 outputs'):
            normalize(self.manifest)
        self.manifest['smoke']['outputs'] = ['{outputs}/passed-0']
        document, _ = normalize(self.manifest)
        self.assertEqual([step.get('executor', 'gpu') for step in document['steps']], ['gpu', 'gpu', 'cpu'])
        self.manifest['steps'].reverse()
        with self.assertRaisesRegex(ValueError, 'CPU 步骤只能放在 GPU 步骤之后'):
            normalize(self.manifest)

    def run_pipeline(self, mode, expected_code, timeout=4):
        if not sys.platform.startswith('linux'):
            self.skipTest('Requires Linux GPU worker process supervision')
        self.manifest['smoke']['argv'][-1] = mode
        self.manifest['smoke']['timeout_seconds'] = timeout
        task, _ = self.store.submit(self.manifest)
        folder = self.store.root / 'tasks' / task['id']
        resource = {'id': 'fixture-allocation', 'status': 'online'}
        platform = Mock(resources={resource['id']: resource})
        platform.select.return_value = ((resource, DEVICES), '')
        platform.submit_job.return_value = 'fixture-job'
        platform.job_folder.return_value = self.root / 'jobs'
        service = Service({}, self.store, platform)
        service.tick()
        platform.submit_job.assert_not_called()
        service.control.start(task['id'], task['digest'])
        service.tick()
        platform.submit_job.assert_called_once()
        approval = read_json(folder / 'run/approval.json')
        self.assertEqual(approval['digest'], task['digest'])
        self.assertEqual(approval['gpu_uuids'], DEVICES)
        gpu_output = '\n'.join(DEVICES) + '\n'
        with patch.object(runner.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, gpu_output)), \
             patch.object(runner.TelemetrySampler, 'tick'):
            start = time.monotonic()
            self.assertEqual(runner.execute(folder), expected_code)
            elapsed = time.monotonic() - start
            with self.assertRaises(FileExistsError):
                runner.execute(folder)
        service.tick()
        platform.submit_job.assert_called_once()
        platform.request.assert_not_called()
        saved = self.store.get(task['id'])
        self.assertEqual(saved['internal']['request_uuid'], resource['id'])
        self.assertEqual(saved['doc']['resources']['gpus'], 2)
        return folder, saved['public'], elapsed

    def assert_peer_stopped(self, folder):
        for pid in (folder / 'outputs/peer-pids').read_text().split():
            try:
                state = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[0]
            except FileNotFoundError:
                continue
            self.assertIn(state, ['Z', 'X'], f'PID {pid} survived smoke failure')

    def test_all_ranks_pass_before_formal_step(self):
        folder, public, _ = self.run_pipeline('pass', 0)
        self.assertEqual(public['state'], 'completed')
        self.assertEqual([step['state'] for step in public['step_records']], ['completed', 'completed'])
        self.assertEqual((folder / 'outputs/formal').read_text(), 'ok')

    def test_cpu_tail_resumes_after_gpu_smoke_and_verified_handoff(self):
        self.add_cpu_tail()
        self.manifest['smoke']['outputs'] = ['{outputs}/passed-0']
        folder, _, _ = self.run_pipeline('pass', 0)
        run = folder / 'run'
        gpu_status = read_json(run / 'status.json')
        self.assertEqual(gpu_status['state'], 'gpu_finished')
        self.assertEqual(gpu_status['stage'], 2)
        self.assertEqual([item['name'] for item in gpu_status['handoff_outputs']], ['passed-0'])
        self.assertFalse((folder / 'outputs/package').exists())
        self.assertFalse((run / 'cpu-handoff.json').exists())

        approval = read_json(run / 'approval.json')
        atomic_json(run / 'cpu-handoff.json', {'digest': approval['digest'], 'approved_at': approval['approved_at'],
                                              'job': 'fixture-job'})
        with patch.object(runner, 'run_smoke', side_effect=AssertionError('CPU launched smoke')) as smoke, \
             patch.object(runner.subprocess, 'run', side_effect=AssertionError('CPU probed GPU')) as probe:
            self.assertEqual(runner.execute(folder, cpu=True), 0)
        smoke.assert_not_called()
        probe.assert_not_called()
        cpu_status = read_json(run / 'cpu-status.json')
        self.assertEqual(cpu_status['state'], 'completed')
        self.assertEqual(cpu_status['steps'][:2], gpu_status['steps'])
        self.assertEqual(cpu_status['steps'][2]['name'], 'CPU package')
        self.assertEqual((folder / 'outputs/package').read_text(), '3')
        self.assertEqual(read_json(run / 'status.json'), gpu_status)

    def test_missing_smoke_output_blocks_formal_step_and_cpu_handoff(self):
        self.add_cpu_tail()
        self.manifest['smoke']['outputs'] = ['{outputs}/missing']
        folder, public, _ = self.run_pipeline('pass', 1)
        self.assertEqual(public['state'], 'failed')
        self.assertIn('Expected output missing: {outputs}/missing', public['failureReason'])
        self.assertEqual(len(public['step_records']), 1)
        self.assertFalse((folder / 'outputs/formal').exists())
        self.assertFalse((folder / 'run/cpu-handoff.json').exists())

    def test_early_rank_exit_preserves_exception_and_stops_peers(self):
        self.add_cpu_tail()
        self.manifest['smoke']['outputs'] = ['{outputs}/passed-0']
        folder, public, elapsed = self.run_pipeline('early-exit', 1)
        self.assertLess(elapsed, 4)
        self.assertEqual(public['state'], 'failed')
        self.assertIn('rank 0 failed (exit code 1)', public['failureReason'])
        self.assertEqual(len(public['step_records']), 1)
        self.assertIn('RuntimeError: synthetic first exception', public['step_records'][0]['log'])
        self.assertFalse((folder / 'outputs/formal').exists())
        self.assertFalse((folder / 'run/cpu-handoff.json').exists())
        self.assert_peer_stopped(folder)

    def test_collective_timeout_stops_all_ranks_and_prevents_formal_step(self):
        folder, public, elapsed = self.run_pipeline('timeout', 1, timeout=2)
        self.assertLess(elapsed, 5)
        self.assertEqual(public['state'], 'failed')
        self.assertIn('timed out after 2s (pending ranks: 0, 1)', public['failureReason'])
        self.assertEqual(len(public['step_records']), 1)
        self.assertIn('phase=all-reduce', public['step_records'][0]['log'])
        self.assertFalse((folder / 'outputs/formal').exists())
        self.assert_peer_stopped(folder)
