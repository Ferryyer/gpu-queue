"""Exercise the public short-task CLI and bounded execution with synthetic GPUs."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from gpuqueue.control import Control
from gpuqueue.core import HOME, Store, atomic_json, normalize, read_json
from gpuqueue.platform import Markflow
from gpuqueue.service import Service
from gpuqueue import cli, stop_control


REPO = Path(__file__).resolve().parents[1]
DEVICES = [f'GPU-fixture-{index}' for index in range(4)]


class ShortTaskTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=REPO if REPO.is_relative_to(HOME) else HOME)
        self.addCleanup(temporary.cleanup)
        self.project = Path(temporary.name)
        shutil.copyfile(REPO/'examples/short_task.py', self.project/'short_task.py')
        (self.project/'input.txt').write_text('synthetic input')
        for name in ('a', 'b', 'c'):
            (self.project/f'{name}.bin').write_text(f'weight {name}')
        self.store = Store(self.project/'isolated-queue')
        self.control = Control(self.store)

    def cli(self, *argv):
        result = subprocess.run([sys.executable, '-m', 'gpuqueue.cli', *argv],
                                cwd=REPO, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def manifest(self, profile):
        weights = ['--weight', 'a.bin', '--weight', 'b.bin', '--weight', 'c.bin']
        return self.cli('short-task', profile, '--project', str(self.project),
                        '--entrypoint', 'short_task.py', '--input', 'input.txt', '--gpus', '4',
                        *(weights if profile == 'evaluate' else []))

    def command_manifest(self, *command):
        return self.cli('short-task', 'run', '--project', str(self.project),
                        '--code-file', 'short_task.py', '--input', 'input.txt', '--gpus', '1',
                        '--estimated-minutes', '12', '--limit-minutes', '17',
                        '--output', 'result.json', '--', sys.executable, *command)

    def queue_cli(self, *argv):
        stdout = io.StringIO()
        with patch.object(cli, 'DEFAULT_ROOT', self.store.root), \
             patch.object(cli, 'Store', Mock(return_value=self.store, status_snapshot=Store.status_snapshot)), \
             redirect_stdout(stdout):
            cli.main(argv)
        return json.loads(stdout.getvalue())

    def test_generic_manifest_validates_submits_and_reports_approval(self):
        manifest = self.command_manifest('{code}/short_task.py', '--input', '{input:1}',
                                         '--output', '{outputs}/result.json')
        self.assertEqual(manifest['schema_version'], 3)
        path = self.project/'short.json'
        atomic_json(path, manifest)
        validated = self.queue_cli('validate', '--manifest', str(path))
        self.assertEqual(validated['runtime_limit_seconds'], 17 * 60)
        self.assertEqual(validated['resources']['estimated_hours'], 12/60)
        self.assertEqual(validated['inputs'][0]['path'], str(self.project/'input.txt'))
        submitted = self.queue_cli('submit', '--manifest', str(path))
        task_id = submitted['task_id']
        self.assertEqual(validated['digest'], submitted['digest'])
        self.assertEqual(validated['output_dir'], str(self.store.root/'tasks'/task_id/'outputs'))
        duplicate = self.queue_cli('submit', '--manifest', str(path))
        self.assertFalse(duplicate['created'])
        self.assertEqual(duplicate['task_id'], task_id)
        status, = self.queue_cli('status', task_id)
        self.assertEqual(status['state'], 'ready')
        self.assertIsNone(status['approved_at'])
        (detail,) = self.control.state()['tasks']
        self.assertEqual(detail['runtime_limit_seconds'], 17 * 60)
        self.assertNotIn('doc', detail)
        platform = Mock(resources={})
        Service({}, self.store, platform).tick()
        platform.select.assert_not_called()
        platform.request.assert_not_called()
        platform.submit_job.assert_not_called()
        self.control.start(task_id, submitted['digest'])
        confirmed, = self.queue_cli('status', task_id)
        self.assertEqual(confirmed['state'], 'queued')
        self.assertTrue(confirmed['approved_at'])

    def test_short_manifest_rejects_unsupported_input_and_old_schema(self):
        manifest = self.command_manifest('{code}/short_task.py', '--input', '{input:1}',
                                         '--output', '{outputs}/result.json')
        manifest['steps'][0]['argv'][-3] = '{input:2}'
        with self.assertRaisesRegex(ValueError, '已固定的普通输入文件'):
            normalize(manifest)
        manifest['schema_version'] = 2
        with self.assertRaisesRegex(ValueError, '硬时限需要 schema_version=3'):
            normalize(manifest)

    def test_examples_generate_independent_valid_manifests(self):
        digests, output_dirs = set(), set()
        for profile, minutes, limit, names in [
            ('verify', 10, 900, ['validation.json']),
            ('evaluate', 45, 3000, ['weight-01.json', 'weight-02.json', 'weight-03.json']),
        ]:
            with self.subTest(profile=profile):
                manifest = self.manifest(profile)
                path = self.project/f'{profile}.json'
                atomic_json(path, manifest)
                result = self.cli('validate', '--manifest', str(path))
                self.assertTrue(result['ok'])
                self.assertEqual(result['resources']['gpus'], 4)
                self.assertEqual(result['resources']['estimated_hours'], minutes/60)
                self.assertEqual(result['runtime_limit_seconds'], limit)
                self.assertTrue(all('sha256' in item for item in result['inputs']))
                self.assertEqual(len(result['inputs']), 1 if profile == 'verify' else 4)
                self.assertEqual(result['outputs'], [f'{{outputs}}/{name}' for name in names])
                digests.add(result['digest'])
                output_dirs.add(result['output_dir'])
        self.assertEqual(len(digests), 2)
        self.assertEqual(len(output_dirs), 2)
        self.assertEqual(self.store.tasks(), [])

    def test_weight_must_be_fixed_and_limit_is_part_of_digest(self):
        manifest = self.manifest('evaluate')
        _, original_digest = normalize(manifest)
        manifest['runtime_limit_seconds'] -= 1
        self.assertNotEqual(normalize(manifest)[1], original_digest)
        manifest['inputs'].pop()
        with self.assertRaisesRegex(ValueError, 'weight_input'):
            normalize(manifest)

    def test_four_card_job_waits_when_only_three_fit(self):
        task, _ = self.store.submit(self.manifest('evaluate'))
        platform = Markflow(self.store, {'home': str(self.project)})
        gpus = [{'uuid': device, 'total_mb': 80000, 'used_mb': 0, 'utilization': 0}
                for device in DEVICES]
        resource = {'id': 'fixture', 'status': 'online', 'type': 'H卡离线',
                    'telemetry': {'at': time.time(), 'gpus': gpus[:3], 'apps': []}}
        platform.resources['fixture'] = resource
        platform.refresh = Mock()
        platform.request = Mock(return_value='synthetic-request')
        platform.submit_job = Mock()
        service = Service({}, self.store, platform)
        service.tick()
        platform.request.assert_not_called()
        self.control.start(task['id'], task['digest'])
        service.tick()
        waiting = self.store.get(task['id'])
        self.assertEqual(waiting['public']['state'], 'waiting_gpu')
        self.assertIn('需要 4 卡，当前最多 3 卡', waiting['public']['phase'])
        self.assertIn('等待平台就绪', waiting['public']['phase'])
        status, = self.queue_cli('status', task['id'])
        self.assertIn('需要 4 卡，当前最多 3 卡', status['gpu']['reason'])
        platform.submit_job.assert_not_called()
        resource['telemetry']['gpus'] = gpus
        self.assertEqual(platform.select(waiting, [])[0][1], DEVICES)

    def submitted(self, manifest):
        task, _ = self.store.submit(manifest)
        folder = self.store.root/'tasks'/task['id']
        atomic_json(folder/'run/approval.json', {'digest': task['digest'],
                    'approved_at': 'synthetic browser approval',
                    'gpu_uuids': DEVICES[:manifest['resources']['gpus']]})
        return folder

    def run_supervisor(self, folder):
        self.addCleanup(lambda: stop_control.terminate(folder, {}))
        smi = self.project/'nvidia-smi'
        smi.write_text("#!/bin/sh\nif [ \"$1\" = '--query-gpu=uuid' ]; then\n"
                       + "printf '%s\\n' " + ' '.join(DEVICES) + '\nfi\n')
        smi.chmod(0o700)
        argv = [sys.executable, '-I', str(Path(stop_control.__file__)), 'supervise', str(folder)]
        result = subprocess.run(argv, capture_output=True, text=True, timeout=15,
                                env=dict(os.environ, PATH=str(self.project)+os.pathsep+os.environ['PATH']))
        logs = '\n'.join(path.read_text() for path in sorted((folder/'run').glob('step-*.log')))
        self.assertEqual(result.returncode, 124, result.stderr + logs)
        self.assertEqual(read_json(folder/'run/gpu-return.json')['exit_code'], 124)
        return read_json(folder/'run/status.json')

    @unittest.skipUnless(hasattr(os, 'pidfd_open') and hasattr(signal, 'pidfd_send_signal'),
                         'pidfds unavailable')
    def test_command_timeout_preserves_partial_output_and_source_input(self):
        code = '\n'.join([
            'from pathlib import Path',
            'import sys, time',
            'source, result = map(Path, sys.argv[1:])',
            'assert source.stat().st_mode & 0o777 == 0o400',
            'result.write_text(source.read_text())',
            'source.chmod(0o600)',
            'source.write_text("changed copy")',
            'time.sleep(30)',
        ])
        manifest = self.command_manifest('-c', code, '{input:1}', '{outputs}/result.json')
        manifest['runtime_limit_seconds'] = 3
        folder = self.submitted(manifest)
        original = self.project/'input.txt'
        before = original.stat()
        status = self.run_supervisor(folder)
        self.assertTrue(status['timed_out'])
        self.assertEqual(status['steps'][0]['outputs'][0]['name'], 'result.json')
        self.assertEqual((folder/'outputs/result.json').read_text(), 'synthetic input')
        self.assertEqual(original.read_text(), 'synthetic input')
        self.assertEqual(original.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertFalse((folder/'run/step-inputs').exists())

    def test_limited_snapshot_rejects_runner_without_deadline_supervisor(self):
        folder = self.submitted(self.manifest('verify'))
        env = dict(os.environ)
        env.pop('GPUQ_RUNTIME_DEADLINE', None)
        result = subprocess.run([sys.executable, '-I', str(folder/'runner.py'), str(folder)],
                                env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 1)
        self.assertIn('需要支持该清单的 GPU 监督程序', result.stderr)
        self.assertEqual(read_json(folder/'run/status.json')['steps'], [])

    @unittest.skipUnless(hasattr(os, 'pidfd_open') and hasattr(signal, 'pidfd_send_signal'),
                         'pidfds unavailable')
    def test_timeout_preserves_result_and_kills_descendant_without_writing_source_weights(self):
        (self.project/'short_task.py').write_text("""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import time

parser = argparse.ArgumentParser()
parser.add_argument('--input')
parser.add_argument('--weight', type=Path)
parser.add_argument('--output', type=Path)
args = parser.parse_args()
assert args.weight.parent.name == 'weight-input'
assert args.weight.stat().st_mode & 0o777 == 0o400
result = args.weight.read_text()
args.weight.chmod(0o600)
args.weight.write_text('overwrite attempted')
args.output.write_text(json.dumps(result))
print(result, flush=True)
if result == 'weight b':
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],
                             start_new_session=True)
    (args.output.parent/'child.pid').write_text(str(child.pid))
    time.sleep(30)
""")
        manifest = self.manifest('evaluate')
        manifest['runtime_limit_seconds'] = 3
        folder = self.submitted(manifest)
        status = self.run_supervisor(folder)
        self.assertTrue(status['timed_out'])
        self.assertEqual(status['state'], 'failed')
        self.assertEqual([step['state'] for step in status['steps']], ['completed', 'failed'])
        self.assertEqual([step['outputs'][0]['name'] for step in status['steps']],
                         ['weight-01.json', 'weight-02.json'])
        self.assertEqual(read_json(folder/'outputs/weight-01.json'), 'weight a')
        self.assertEqual(read_json(folder/'outputs/weight-02.json'), 'weight b')
        self.assertIn('weight a', (folder/'run/step-0.log').read_text())
        self.assertIn('weight b', (folder/'run/step-1.log').read_text())
        self.assertFalse((folder/'outputs/weight-03.json').exists())
        child = int((folder/'outputs/child.pid').read_text())
        self.assertIsNone(stop_control.identity(child))
        self.assertFalse((folder/'run/step-inputs').exists())
        for name in ('a', 'b', 'c'):
            self.assertEqual((self.project/f'{name}.bin').read_text(), f'weight {name}')
