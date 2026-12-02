"""Foreground GPU pipeline. Reads immutable input; never applies for resources."""
import csv
import hashlib
import json
import math
import os
from pathlib import Path
from queue import Empty, Queue
import re
import selectors
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
from threading import Thread
import time

TELEMETRY_INTERVAL = 15
GPU_FIELDS = 'index,uuid,name,memory.total,memory.used,utilization.gpu,temperature.gpu'
UNAVAILABLE_METRICS = {'N/A', '[N/A]', 'Not Supported', '[Not Supported]'}


def validate_telemetry(payload, current):
    """Check and allowlist the fields shared by runner and probe samples."""
    stamp = payload['at']
    if type(stamp) not in (int, float) or not math.isfinite(stamp) or not 0 < stamp <= current+5:
        raise ValueError('Invalid GPU sample time')
    host = payload.get('host', '')
    if not isinstance(host, str):
        raise ValueError('Invalid GPU host')
    if not isinstance(payload['gpus'], list) or not isinstance(payload['apps'], list):
        raise ValueError('Invalid GPU telemetry')

    gpus, indexes, devices = [], set(), set()
    for gpu in payload['gpus']:
        index, device, name = (gpu[key] for key in ('index', 'uuid', 'name'))
        total, used, utilization = (gpu[key] for key in ('total_mb', 'used_mb', 'utilization'))
        temperature = gpu.get('temperature_c')
        metrics = (total, used, utilization) if temperature is None else (total, used, utilization, temperature)
        if (type(index) is not int or index < 0 or index in indexes
                or not isinstance(device, str) or not device.strip() or device in devices
                or not isinstance(name, str) or not name.strip()
                or any(type(n) not in (int, float) or not math.isfinite(n) or n < 0 for n in metrics)
                or total <= 0 or used > total or utilization > 100):
            raise ValueError('Invalid GPU metrics')
        indexes.add(index)
        devices.add(device)
        gpus.append(dict(index=index, uuid=device, name=name, total_mb=total,
                         used_mb=used, utilization=utilization, temperature_c=temperature))
    if not gpus:
        raise ValueError('Missing GPU metrics')

    apps = payload['apps']
    for row in apps:
        if (not isinstance(row, list) or len(row) != 2
                or not isinstance(row[0], str) or not row[0].strip()
                or not isinstance(row[1], str) or not row[1].isdecimal()):
            raise ValueError('Invalid GPU compute process')
    return dict(gpus=gpus, apps=apps, at=stamp, host=host)


def parse_smi_telemetry(payload, current):
    gpus = []
    for row in csv.reader(payload['gpus'].splitlines(), skipinitialspace=True):
        if len(row) not in (6, 7):
            raise ValueError('Invalid GPU metrics')
        temperature = row[6].strip() if len(row) == 7 else 'N/A'
        gpus.append(dict(index=int(row[0]), uuid=row[1].strip(), name=row[2].strip(),
                         total_mb=float(row[3]), used_mb=float(row[4]), utilization=float(row[5]),
                         temperature_c=None if temperature in UNAVAILABLE_METRICS else float(temperature)))
    apps = [[field.strip() for field in row]
            for row in csv.reader(payload['apps'].splitlines(), skipinitialspace=True)]
    return validate_telemetry(dict(gpus=gpus, apps=apps, at=payload['at'],
                                   host=payload.get('host', '')), current)


def query_smi(fields):
    result = subprocess.run(['nvidia-smi', fields, '--format=csv,noheader,nounits'],
                            capture_output=True, text=True, timeout=5)
    result.check_returncode()
    return result.stdout.strip()


class TelemetrySampler:
    """Run at most one sample off the heartbeat and log-draining thread."""
    def __init__(self):
        self.next_at = time.monotonic()
        self.results = Queue(maxsize=1)
        self.pending = False

    def sample(self):
        try:
            gpus = query_smi('--query-gpu='+GPU_FIELDS)
            stamp = time.time()
            apps = query_smi('--query-compute-apps=gpu_uuid,pid')
            sample = parse_smi_telemetry(dict(gpus=gpus, apps=apps, at=stamp,
                                              host=socket.gethostname()), time.time())
        except Exception:
            sample = None
        self.results.put_nowait(sample)

    def collect(self, status):
        if self.pending:
            try:
                sample = self.results.get_nowait()
            except Empty:
                return
            self.pending = False
            if sample is not None and sample['at'] > status.get('telemetry', {}).get('at', 0):
                status['telemetry'] = sample

    def tick(self, status):
        self.collect(status)
        current = time.monotonic()
        if current >= self.next_at:
            self.next_at = current + TELEMETRY_INTERVAL
            if not self.pending:
                try:
                    Thread(target=self.sample, daemon=True).start()
                    self.pending = True
                except Exception:
                    pass


def write(path, value):
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.state-')
    with os.fdopen(fd, 'w') as stream:
        json.dump(value, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)

def sha(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1048576), b''):
            h.update(chunk)
    return h.hexdigest()

def expand(value, folder, doc):
    for key, replacement in {'code': folder/'code', 'outputs': folder/'outputs', 'home': Path.home(), 'project': doc['project']}.items():
        value = value.replace('{'+key+'}', str(replacement))
    return value


def input_index(argument):
    if not argument.startswith('{input:'):
        return None
    match = re.fullmatch(r'\{input:([1-9][0-9]*)\}', argument)
    if not match:
        raise ValueError('只读输入使用独立的 {input:N} 参数，N 从 1 开始')
    return int(match[1]) - 1


def verify_input(item):
    path = Path(item['path'])
    stat = path.stat()
    if stat.st_size != item['size'] or stat.st_mtime_ns != item['mtime_ns'] or ('sha256' in item and sha(path) != item['sha256']):
        raise ValueError('Input or runtime changed: '+item['path'])


def stage_input(item, directory):
    source = Path(item['path'])
    directory.mkdir(parents=True, mode=0o700)
    target = directory / source.name
    shutil.copyfile(source, target)
    verify_input(item)
    if target.stat().st_size != item['size'] or ('sha256' in item and sha(target) != item['sha256']):
        raise ValueError('Input changed while preparing its read-only copy: '+item['path'])
    target.chmod(0o400)
    return str(target)


def append_log(log, chunk):
    if log.exists() and log.stat().st_size + len(chunk) > 10 * 1024 * 1024:
        os.replace(log, log.with_suffix('.previous.log'))
    with log.open('ab') as stream:
        stream.write(chunk)


def drain_rank_logs(selector, log, tails, timeout):
    for key, _ in selector.select(timeout):
        chunk = os.read(key.fd, 65536)
        if not chunk:
            selector.unregister(key.fileobj)
            continue
        rank = key.data
        tails[rank] = (tails.get(rank, b'') + chunk)[-4096:]
        append_log(log, f'\n[rank {rank}]\n'.encode() + chunk)


def run_smoke(argv, cwd, env, gpu_count, timeout_seconds, log, heartbeat):
    deadline = time.monotonic() + timeout_seconds
    workers, tails, exited = {}, {}, set()
    failed_rank = None
    with tempfile.TemporaryDirectory(prefix='gpuq-smoke-') as scratch, selectors.DefaultSelector() as selector:
        scratch = str(Path(scratch).resolve())
        try:
            for rank in range(gpu_count):
                if time.monotonic() >= deadline:
                    break
                rank_env = dict(env, RANK=str(rank), LOCAL_RANK=str(rank), WORLD_SIZE=str(gpu_count),
                                LOCAL_WORLD_SIZE=str(gpu_count), GPUQ_SMOKE_DIR=scratch,
                                PYTHONUNBUFFERED='1')
                try:
                    process = subprocess.Popen(argv, cwd=cwd, env=rank_env, stdin=subprocess.DEVNULL,
                                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
                except OSError as error:
                    raise RuntimeError(f'Unable to start smoke rank {rank}: {error}') from error
                workers[rank] = process
                selector.register(process.stdout, selectors.EVENT_READ, rank)

            while len(exited) < gpu_count:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    pending = ', '.join(str(rank) for rank in range(gpu_count) if rank not in exited)
                    raise RuntimeError(f'GPU smoke timed out after {timeout_seconds}s (pending ranks: {pending})')
                drain_rank_logs(selector, log, tails, min(remaining, .1))
                for rank, process in workers.items():
                    if rank in exited:
                        continue
                    # Keep the leader unreaped until its process group is cleaned up.
                    # Its PID cannot be reused as an unrelated group ID in the meantime.
                    result = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                    if result is None:
                        continue
                    if result.si_code != os.CLD_EXITED or result.si_status != 0:
                        failed_rank = rank
                        cause = 'exit code' if result.si_code == os.CLD_EXITED else 'signal'
                        raise RuntimeError(f'GPU smoke rank {rank} failed ({cause} {result.si_status})')
                    exited.add(rank)
                heartbeat()
        finally:
            for process in workers.values():
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            cleanup_deadline = time.monotonic() + 2
            try:
                while selector.get_map() and time.monotonic() < cleanup_deadline:
                    drain_rank_logs(selector, log, tails, max(0, cleanup_deadline - time.monotonic()))
                if failed_rank in tails:
                    append_log(log, f'\n[first failed rank {failed_rank}]\n'.encode() + tails[failed_rank])
            finally:
                for rank, process in workers.items():
                    process.stdout.close()
                    try:
                        process.wait(timeout=max(0, cleanup_deadline - time.monotonic()))
                    except subprocess.TimeoutExpired:
                        append_log(log, f'\n[rank {rank} did not exit after SIGKILL]\n'.encode())


def execute(folder, *, cpu=False):
    folder = Path(folder).resolve()
    run = folder / 'run'
    state_file = run / ('cpu-status.json' if cpu else 'status.json')
    claim = run / ('cpu-attempt.claim' if cpu else 'attempt.claim')
    # Atomic across GPU hosts and invocations. An interrupted attempt is never retried.
    fd = os.open(claim, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    plan = json.loads((folder/'manifest.json').read_text())
    approval = json.loads((run/'approval.json').read_text())
    doc = plan['doc']
    staged = run/'step-inputs'
    status = {'state': 'starting', 'stage': 0, 'steps': [], 'started_at': time.time(), 'updated_at': time.time()}
    write(state_file, status)
    try:
        if approval.get('digest') != plan['digest'] or not approval.get('approved_at'):
            raise ValueError('Missing matching browser approval')
        canonical = json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        if hashlib.sha256(canonical.encode()).hexdigest() != plan['digest']:
            raise ValueError('Task manifest changed after submission')
        if sha(Path(__file__)) != doc['runner_sha256']:
            raise ValueError('Pipeline runner changed after submission')
        deadline = None
        if 'runtime_limit_seconds' in doc:
            deadline = float(os.environ.get('GPUQ_RUNTIME_DEADLINE', 'nan'))
            if not math.isfinite(deadline):
                raise RuntimeError('运行硬时限需要支持该清单的 GPU 监督程序')
        for relative, digest in doc['files'].items():
            if sha(folder/'code'/relative) != digest:
                raise ValueError('Code snapshot changed after approval')
        steps = doc['steps']
        boundary = next((i for i, step in enumerate(steps) if step.get('executor') == 'cpu'), len(steps))
        start, end = (boundary, len(steps)) if cpu else (0, boundary)
        runtimes = {str(Path(step['argv'][0])) for step in steps[start:end]}
        for item in doc['inputs'] + [item for item in doc['runtimes'] if item['path'] in runtimes]:
            verify_input(item)
        inputs_by_path = {item['path']: item for item in doc['inputs']}
        device_ids = approval.get('gpu_uuids', [])
        sampler = TelemetrySampler()
        if cpu:
            handoff = json.loads((run/'cpu-handoff.json').read_text())
            prior = json.loads((run/'status.json').read_text())
            if (not handoff.get('job') or handoff.get('digest') != plan['digest']
                    or handoff.get('approved_at') != approval['approved_at']
                    or prior.get('state') != 'gpu_finished' or prior.get('stage') != boundary
                    or len(prior['steps']) != boundary or boundary == len(steps)):
                raise RuntimeError('CPU handoff does not match the completed GPU phase')
            status.update(steps=prior['steps'], stage=boundary, started_at=prior['started_at'], gpu_verified=True)
            verify_handoff_outputs(folder, doc, prior)
            sampler.next_at = float('inf')
        else:
            gpu = subprocess.run(['nvidia-smi', '--query-gpu=uuid', '--format=csv,noheader'], capture_output=True, text=True, timeout=30)
            if gpu.returncode or not gpu.stdout.strip():
                raise RuntimeError('GPU verification failed; refusing CPU fallback')
            if (len(device_ids) != doc['resources']['gpus'] or len(set(device_ids)) != len(device_ids)
                    or not set(device_ids).issubset(set(gpu.stdout.split()))):
                raise RuntimeError('Assigned GPU identity is unavailable')
            status['gpu_verified'] = True
            sampler.tick(status)
        for index in range(start, end):
            step = steps[index]
            # Verify the frozen code again at step boundaries.
            for relative, digest in doc['files'].items():
                if sha(folder/'code'/relative) != digest:
                    raise RuntimeError('Code snapshot changed during pipeline')
            record = {'name': step['name'], 'state': 'running', 'started_at': time.time(), 'outputs': []}
            status.update(state='running', stage=index, updated_at=time.time())
            status['steps'].append(record)
            write(state_file, status)
            env = dict(os.environ)
            env.pop('GPUQ_RUNTIME_DEADLINE', None)
            for key, value in step['env'].items():
                env[key] = expand(value, folder, doc)
            env.update(CUDA_VISIBLE_DEVICES='' if cpu else ','.join(device_ids), GPUQ_OUTPUT_DIR=str(folder/'outputs'), GPUQ_TASK_ID=folder.name, PYTHONDONTWRITEBYTECODE='1')
            if cpu:
                env['NVIDIA_VISIBLE_DEVICES'] = 'void'
            argv = [expand(a, folder, doc) for a in step['argv']]
            copies = {}
            if 'runtime_limit_seconds' in doc:
                for position, argument in enumerate(step['argv'][1:], 1):
                    source_index = input_index(argument)
                    if source_index is not None:
                        if source_index not in copies:
                            copies[source_index] = stage_input(doc['inputs'][source_index], staged/str(source_index + 1))
                        argv[position] = copies[source_index]
            weight = step.get('weight_input')
            if weight:
                argv[step['argv'].index('{weight}')] = stage_input(inputs_by_path[weight], staged/'weight-input')
            cwd = Path(expand(step['cwd'], folder, doc)).resolve()
            if not cwd.is_relative_to(Path.home().resolve()) or not cwd.is_dir():
                raise ValueError('Working directory escaped HOME')
            log = run / f'step-{index}.log'
            if deadline is not None and time.monotonic() >= deadline:
                # The supervisor writes the outcome after verifying process cleanup.
                return 124
            smoke_timeout = step.get('smoke_timeout_seconds')
            if smoke_timeout is not None:
                if cpu:
                    raise RuntimeError('GPU smoke requires the GPU executor')
                heartbeat_at = time.monotonic()

                def smoke_heartbeat():
                    nonlocal heartbeat_at
                    sampler.tick(status)
                    current = time.monotonic()
                    if current - heartbeat_at >= 10:
                        status['updated_at'] = time.time()
                        write(state_file, status)
                        heartbeat_at = current

                run_smoke(argv, cwd, env, len(device_ids), smoke_timeout, log, smoke_heartbeat)
                code = 0
            else:
                code = run_step(argv, cwd, env, log, sampler, status, record, state_file)
            sampler.collect(status)
            if copies or weight:
                shutil.rmtree(staged)
            record.update(exit_code=code, finished_at=time.time())
            if code != 0:
                record['state'] = 'failed'
                raise RuntimeError(f'{step["name"]} exited with code {code}')
            record['outputs'].extend(verify_outputs(folder, doc, step))
            record['state'] = 'completed'
            status['updated_at'] = time.time()
            write(state_file, status)
        state = 'completed' if end == len(steps) else 'gpu_finished'
        if state == 'gpu_finished':
            status['handoff_outputs'] = handoff_outputs(folder, doc)
        status.update(state=state, stage=end, finished_at=time.time(), updated_at=time.time())
        write(state_file, status)
        return 0
    except BaseException as error:
        if status['steps'] and status['steps'][-1]['state'] == 'running':
            status['steps'][-1].update(state='failed', finished_at=time.time())
        status.update(state='failed', error=str(error), finished_at=time.time(), updated_at=time.time())
        write(state_file, status)
        print(type(error).__name__+': '+str(error), file=sys.stderr)
        return 1


def verify_outputs(folder, doc, step, *, handoff=False):
    for output in step['outputs']:
        path = Path(expand(output, folder, doc)).resolve()
        if not path.is_relative_to((folder/'outputs').resolve()) or not path.is_file():
            raise RuntimeError('Expected output missing: '+output)
        stat = path.stat()
        record = {'path': str(path), 'name': path.name, 'size': stat.st_size}
        if handoff:
            record['mtime_ns'] = stat.st_mtime_ns
        yield record


def verify_handoff_outputs(folder, doc, status):
    if (status.get('state') != 'gpu_finished' or not status.get('handoff_outputs')
            or status['handoff_outputs'] != handoff_outputs(folder, doc)):
        raise RuntimeError('GPU outputs changed before CPU handoff')


def handoff_outputs(folder, doc):
    return [output for step in doc['steps'] if step.get('executor') != 'cpu'
            for output in verify_outputs(folder, doc, step, handoff=True)]


def run_step(argv, cwd, env, log, sampler, status, record, state_file):
    process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    record['pid'] = process.pid
    write(state_file, status)
    heartbeat_at = time.monotonic()
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)
    while selector.get_map():
        # Output must not trigger a status fsync or delay the next heartbeat.
        timeout = max(0, min(heartbeat_at+10, sampler.next_at) - time.monotonic())
        for key, _ in selector.select(timeout=timeout):
            chunk = os.read(key.fileobj.fileno(), 65536)
            if not chunk:
                selector.unregister(key.fileobj)
                continue
            append_log(log, chunk)
        sampler.tick(status)
        heartbeat_now = time.monotonic()
        if heartbeat_now - heartbeat_at >= 10:
            status['updated_at'] = time.time()
            write(state_file, status)
            heartbeat_at = heartbeat_now
    selector.close()
    process.stdout.close()
    # EOF only closes the log stream; the child may still be computing.
    while True:
        timeout = max(0, min(heartbeat_at+10, sampler.next_at) - time.monotonic())
        try:
            return process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            sampler.tick(status)
            heartbeat_now = time.monotonic()
            if heartbeat_now - heartbeat_at >= 10:
                status['updated_at'] = time.time()
                write(state_file, status)
                heartbeat_at = heartbeat_now


if __name__ == '__main__':
    os.umask(0o077)
    sys.exit(execute(sys.argv[1], cpu=sys.argv[2:] == ['cpu']))
