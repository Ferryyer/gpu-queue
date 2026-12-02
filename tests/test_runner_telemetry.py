"""Validate GPU monitoring with synthetic processes, task files and clocks."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from gpuqueue import runner
from gpuqueue.core import Store, atomic_json, read_json
from gpuqueue.platform import Markflow, PROBE_SCRIPT

REQUEST = '11111111-1111-4111-8111-111111111111'
JOB = '22222222-2222-4222-8222-222222222222'
NOW = 1_800_000_000
GPU_CSV = '0, GPU-test, Test GPU, 81920, 1024, 10, 42'
APPS_CSV = 'GPU-test, 1234'
REQUIREMENTS = dict(type='H卡离线', gpus=1, memory_gb=1)


def sample(at):
    return runner.parse_smi_telemetry(dict(gpus=GPU_CSV, apps=APPS_CSV,
                                          at=at, host='synthetic-gpu'), at)


class RunnerTelemetryTests(unittest.TestCase):
    def run_pipeline(self, query_failure=None):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve()
            (home/'step.py').write_text('pass')
            store = Store(home/'queue')
            with patch('gpuqueue.core.HOME', home):
                task, _ = store.submit(dict(project=str(home), title='synthetic task',
                    code_files=['step.py'], steps=[dict(argv=['/usr/bin/python3', '{code}/step.py'])]))
            folder = store.root/'tasks'/task['id']
            state = folder/'run/status.json'
            atomic_json(folder/'run/approval.json', dict(digest=task['digest'], approved_at='browser',
                                                         gpu_uuids=['GPU-test']))
            clock, writes, queries = [0], [], []
            process = Mock(pid=1234)
            key = Mock(fileobj=process.stdout)
            selector = Mock()
            selector.get_map.side_effect = lambda: clock[0] < 18

            def select(timeout):
                clock[0] = min(18, clock[0] + timeout)
                return [(key, runner.selectors.EVENT_READ)] if clock[0] == 18 else []

            def wait(timeout):
                clock[0] = min(41, clock[0] + timeout)
                if clock[0] < 41:
                    raise subprocess.TimeoutExpired('synthetic training', timeout)
                return 0

            selector.select.side_effect = select
            process.wait.side_effect = wait

            def nvidia_smi(argv, **options):
                if argv[1] == '--query-gpu=uuid':
                    return subprocess.CompletedProcess(argv, 0, 'GPU-test\n')
                self.assertEqual(options['timeout'], 5)
                queries.append((clock[0], argv[1]))
                if clock[0] == 15 and query_failure == 'timeout':
                    raise subprocess.TimeoutExpired(argv, options['timeout'])
                if clock[0] == 15 and query_failure == 'nonzero':
                    return subprocess.CompletedProcess(argv, 1, '')
                output = GPU_CSV if argv[1].startswith('--query-gpu=') else APPS_CSV
                if clock[0] == 30 and query_failure == 'parse':
                    output = 'invalid telemetry'
                return subprocess.CompletedProcess(argv, 0, output)

            write = runner.write

            def capture(path, value):
                write(path, value)
                writes.append((clock[0], read_json(path)))

            # Finish samples synchronously only in this fake-clock timeline.
            with patch.object(Path, 'home', return_value=home), \
                 patch.object(runner.subprocess, 'run', side_effect=nvidia_smi), \
                 patch.object(runner.subprocess, 'Popen', return_value=process), \
                 patch.object(runner.selectors, 'DefaultSelector', return_value=selector), \
                 patch.object(runner.os, 'read', return_value=b''), \
                 patch.object(runner.time, 'monotonic', side_effect=lambda: clock[0]), \
                 patch.object(runner.time, 'time', side_effect=lambda: NOW + clock[0]), \
                 patch.object(runner.socket, 'gethostname', return_value='synthetic-gpu'), \
                 patch.object(runner, 'Thread', side_effect=lambda *, target, daemon: Mock(start=target)), \
                 patch.object(runner, 'write', side_effect=capture):
                self.assertEqual(runner.execute(folder), 0)
            self.assertEqual(read_json(state)['state'], 'completed')
            self.assertEqual(read_json(state)['steps'][0]['exit_code'], 0)
            return dict(writes), queries

    def test_samples_on_schedule_during_log_reads_and_after_eof(self):
        writes, queries = self.run_pipeline()
        self.assertEqual(queries, [(at, field) for at in (0, 15, 30) for field in
                                  ('--query-gpu='+runner.GPU_FIELDS, '--query-compute-apps=gpu_uuid,pid')])
        self.assertEqual(writes[10]['telemetry'], sample(NOW))
        self.assertEqual(writes[20]['telemetry'], sample(NOW+15))
        self.assertEqual(writes[30]['updated_at'], NOW+30)
        self.assertEqual(writes[40]['telemetry'], sample(NOW+30))

    def test_failed_samples_preserve_last_snapshot_and_training_exit(self):
        for failure in ('timeout', 'nonzero', 'parse'):
            with self.subTest(failure=failure):
                writes, _ = self.run_pipeline(failure)
                failed_at = 40 if failure == 'parse' else 20
                last_sample_at = NOW+15 if failure == 'parse' else NOW
                self.assertEqual(writes[failed_at]['telemetry'], sample(last_sample_at))
                self.assertEqual(writes[failed_at]['updated_at'], NOW+failed_at)
                self.assertEqual(writes[41]['state'], 'completed')

    def test_pending_smi_does_not_block_caller_or_start_another_query(self):
        started, release = threading.Event(), threading.Event()
        status = {}
        clock = Mock(return_value=0)
        threads = []

        def query(_):
            started.set()
            release.wait(timeout=5)
            raise subprocess.TimeoutExpired('nvidia-smi', 5)

        def thread(**options):
            threads.append(threading.Thread(**options))
            return threads[-1]

        with patch.object(runner.time, 'monotonic', clock), \
             patch.object(runner, 'Thread', side_effect=thread), \
             patch.object(runner, 'query_smi', side_effect=query):
            sampler = runner.TelemetrySampler()
            try:
                sampler.tick(status)
                self.assertTrue(started.wait(timeout=2))
                self.assertTrue(threads[0].is_alive())
                clock.return_value = 15
                sampler.tick(status)
                self.assertEqual(len(threads), 1)
                self.assertEqual(status, {})
            finally:
                release.set()
                for worker in threads:
                    worker.join(timeout=2)


class RunnerTelemetryPlatformTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.task = dict(id='GQ-test', public=dict(state='running'), doc=dict(resources=REQUIREMENTS),
                         internal=dict(request_uuid=REQUEST, approved_at='browser', dispatch='submitted',
                                       job_uuid='compute', dispatched_at=NOW-700, gpu_uuids=['GPU-other']))
        self.store = Mock(root=self.home/'queue')
        self.store.metadata.side_effect = lambda key, *args: (
            {'replace_timed_out_gpu': True} if key == 'resource_policy' else None)
        self.store.tasks.return_value = [self.task]
        self.adapter = Markflow(self.store, dict(home=str(self.home), username='fixture'))
        self.adapter.check_auth = Mock()
        self.adapter.lark = Mock(return_value=dict(messages=[]))
        self.adapter.submit_job = Mock(return_value=JOB)
        self.resource = dict(id=REQUEST, status='online', type=REQUIREMENTS['type'],
                             telemetry=sample(NOW-10), probe_checked=NOW-10)
        self.adapter.resources[REQUEST] = self.resource
        atomic_json(self.home/'.local/state/markflow-gpu-requests'/REQUEST/'request.json',
                    {'fields': {'服务器用户名': 'fixture', '资源类型': REQUIREMENTS['type']}})
        self.state = self.store.root/'tasks'/self.task['id']/'run/status.json'
        clock = patch('time.time', return_value=NOW)
        self.clock = clock.start()
        self.addCleanup(clock.stop)

    def write_runner(self, **changes):
        atomic_json(self.state, dict(dict(state='starting', gpu_verified=True, updated_at=NOW,
                                          telemetry=sample(NOW)), **changes))

    def finish_probe(self, at, gpus=GPU_CSV, apps=APPS_CSV):
        folder = self.adapter.job_folder(REQUEST)/JOB
        atomic_json(folder/'status.json', dict(state='finished', exit_code=0))
        (folder/'output.log').write_text('GPUQ_TELEMETRY='+json.dumps(dict(
            gpus=gpus, apps=apps, at=at, host='synthetic-gpu')))

    def test_fresh_runner_recovers_resource_once_then_falls_back_when_stale(self):
        self.resource.update(status='unknown', probe_timeout=dict(job='old-probe'), error='old')
        self.write_runner()
        for elapsed in (0, 20, 44):
            self.clock.return_value = NOW+elapsed
            self.adapter.refresh(active=True)
            self.assertEqual(self.resource['telemetry'], sample(NOW))
        self.adapter.submit_job.assert_not_called()
        self.assertEqual(self.resource['status'], 'online')
        self.assertEqual(self.resource['samples'], [dict(at=NOW, utilization=10)])
        self.assertNotIn('error', self.resource)
        self.assertNotIn('probe_timeout', self.resource)
        self.assertEqual(self.resource['last_probe_timeout'], dict(job='old-probe'))
        self.clock.return_value = NOW+45
        self.adapter.refresh(active=True)
        self.adapter.submit_job.assert_called_once_with(
            REQUEST, ['/usr/bin/python3', '-c', PROBE_SCRIPT], self.home)

    def test_finished_runner_restores_probe_path_even_with_a_recent_sample(self):
        self.write_runner(state='running')
        self.adapter.refresh(active=True)
        self.adapter.submit_job.assert_not_called()
        self.write_runner(state='completed')
        self.clock.return_value = NOW+3
        self.adapter.refresh(active=True)
        self.adapter.submit_job.assert_called_once()

    def test_inflight_probe_is_reconciled_without_regressing_runner_sample(self):
        self.resource['probe'] = dict(job=JOB, at=NOW-181)
        self.write_runner()
        self.adapter.refresh(active=True)
        self.assertEqual(self.resource['probe']['job'], JOB)
        self.assertEqual(self.resource['status'], 'online')
        self.assertNotIn('probe_timeout', self.resource)
        record = read_json(self.home/'.local/state/serverbox-gpu/registry.json')['resources'][0]
        self.assertEqual(record['monitor'], dict(state='sampling'))
        self.assertEqual(record['fresh_ttl_s'], 180)
        self.finish_probe(NOW-5)
        self.adapter.refresh(active=True)
        self.assertIsNone(self.resource['probe'])
        self.assertEqual(self.resource['telemetry'], sample(NOW))
        self.assertEqual(self.resource['samples'], [dict(at=NOW, utilization=10)])
        self.adapter.submit_job.assert_not_called()

    def test_135_second_platform_poll_and_real_timeout(self):
        self.resource.update(telemetry=dict(sample(NOW), apps=[]), probe=dict(job=JOB, at=NOW))
        pending = dict(internal=dict(approved_at='browser'), doc=dict(resources=REQUIREMENTS))
        for elapsed in (90, 100, 135):
            self.clock.return_value = NOW+elapsed
            self.adapter.refresh(active=True)
            self.assertEqual(self.resource['status'], 'online')
            self.assertIsNotNone(self.adapter.select(pending, [])[0])
            self.assertEqual(self.adapter.replacement_candidates(pending), [])
            self.assertIsNone(self.adapter.request(pending))
        self.finish_probe(NOW+135)
        self.adapter.refresh(active=True)
        self.assertEqual(self.resource['telemetry']['at'], NOW+135)
        self.assertIsNone(self.resource['probe'])
        self.clock.return_value = NOW+137
        self.adapter.refresh(active=True)
        self.adapter.submit_job.assert_called_once()
        (self.adapter.job_folder(REQUEST)/JOB/'status.json').unlink()
        for elapsed, status in ((180, 'online'), (181, 'unknown')):
            self.clock.return_value = NOW+137+elapsed
            self.adapter.refresh(active=True)
            self.assertEqual(self.resource['status'], status)
        self.assertEqual(self.resource['probe_timeout']['job'], JOB)
        self.assertEqual(self.adapter.replacement_candidates(pending), [self.resource])
        self.assertEqual(self.resource['telemetry']['at'], NOW+135)
        self.adapter.submit_job.assert_called_once()

    def test_rejects_unverified_unowned_unapproved_and_invalid_runner_samples(self):
        changes = (
            dict(gpu_verified=False),
            dict(telemetry=dict(sample(NOW), at=NOW+6)),
            dict(telemetry=dict(sample(NOW), at=float('inf'))),
            dict(telemetry=dict(sample(NOW), gpus=[])),
            dict(telemetry=dict(sample(NOW), apps=[['invalid']])),
            dict(telemetry=dict(sample(NOW), gpus=[dict(sample(NOW)['gpus'][0], utilization=float('nan'))])),
        )
        for change in changes:
            with self.subTest(change=change):
                self.write_runner(**change)
                self.adapter.refresh_probe(self.resource)
                self.assertEqual(self.resource['telemetry'], sample(NOW-10))

        self.write_runner()
        with patch('gpuqueue.platform.os.getuid', return_value=os.getuid()+1):
            self.adapter.refresh_probe(self.resource)
        self.assertEqual(self.resource['telemetry'], sample(NOW-10))

        internal = self.task['internal']
        for change in (dict(request_uuid=JOB), dict(approved_at=None),
                       dict(stop_confirmed=True), dict(stop_requested_at='browser')):
            with self.subTest(change=change):
                self.task['internal'] = dict(internal, **change)
                self.adapter.refresh_probe(self.resource)
                self.assertEqual(self.resource['telemetry'], sample(NOW-10))

    def test_parallel_admission_has_room_for_five_platform_samples(self):
        self.write_runner(steps=[dict(state='running', pid=1234)])
        self.resource['telemetry']['apps'] = [['GPU-other', '1234']]
        self.resource['samples'] = [dict(at=NOW-offset, utilization=10)
                                    for offset in (540, 405, 270, 135, 0)]
        pending = dict(internal={}, doc=dict(resources=REQUIREMENTS))
        self.assertIsNotNone(self.adapter.select(pending, [self.task])[0])
        self.resource['samples'][2]['utilization'] = 50
        self.assertIsNone(self.adapter.select(pending, [self.task])[0])
        self.resource['samples'][2]['utilization'] = 10
        self.resource['samples'][0]['at'] = NOW-596
        self.assertIsNone(self.adapter.select(pending, [self.task])[0])
