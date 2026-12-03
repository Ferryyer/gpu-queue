"""Read the queue's persisted GPU evidence for the status command."""
from collections import defaultdict
import time

from .core import TERMINAL
from .resources import allocation_closure, gpu_work_pending, terminal_time


def task_status(tasks, resources, task_id=None):
    current = time.time()
    holds = defaultdict(list)
    receipts = {}
    for task in tasks:
        internal, public = task['internal'], task['public']
        request = internal.get('request_uuid') or public.get('request_uuid')
        if not request:
            continue
        if gpu_work_pending(task):
            state = 'awaiting_receipt' if public['state'] in TERMINAL else public['state']
            if not internal.get('owner_closed'):
                state = public.get('gpu_handoff') or state
            holds[request].append({
                'task_id': task['id'], 'state': state,
                'device_uuids': internal.get('gpu_uuids') or [],
            })
        proof = internal.get('gpu_return') or {}
        stamp = terminal_time(proof.get('at'), current+5)
        previous = receipts.get(request)
        if proof.get('source') in {'executor', 'stop'} and stamp and (not previous or stamp > previous['at']):
            receipts[request] = {'source': proof['source'], 'at': stamp, 'task_id': task['id'],
                                 'job_uuid': internal.get('job_uuid'), 'exit_code': proof.get('exit_code')}

    results = []
    for task in tasks:
        if task_id is not None and task_id != task['id']:
            continue
        internal, public = task['internal'], task.get('queue_view', task['public'])
        request = internal.get('request_uuid') or public.get('request_uuid')
        allocations = [request] if request else []
        if public['state'] in {'queued', 'checking_resources', 'waiting_gpu'}:
            allocations.extend(key for key in dict.fromkeys([*resources, *holds])
                               if key != request and (holds[key] or resources[key].get('status') not in {'closed', 'failed'}))
        handoff = public.get('gpu_handoff')
        reason = public.get('failureReason') or public.get('phase')
        if handoff == 'awaiting_receipt':
            reason = '等待执行器确认归还 GPU 设备'
        if public.get('review_closed'):
            reason = '已异常结案'
        sample = internal.get('gpu_admission_sample_at')
        admission = None
        if request and sample is not None:
            admission = {'request_uuid': request, 'sample_at': sample, 'at': internal.get('dispatched_at'),
                         'device_uuids': internal.get('gpu_uuids') or []}
        results.append({**public, 'gpu': {
            'reason': reason, 'handoff': handoff, 'admission': admission,
            'allocations': [allocation_status(key, resources.get(key, {}), holds[key], receipts.get(key))
                            for key in allocations],
        }})
    return results


def allocation_status(request, resource, holds, executor_receipt):
    ownership = resource.get('ownership') or 'unknown'
    closure = allocation_closure(resource, request)
    platform_receipt = {'source': closure.get('source'),
                        'observed_at': resource.get('terminal_at')} if closure else None
    release = resource.get('release') if ownership == 'queue' else None
    if release:
        release = {key: release.get(key) for key in ('state', 'at', 'reason', 'released')}
        if release['state'] == 'confirmed' and not closure:
            release.update(state='pending_confirmation', released=False, reason='等待平台回收回执')
    return {'request_uuid': request, 'status': resource.get('status') or 'unknown',
            'request_phase': resource.get('recorded_phase'),
            'ownership': ownership, 'holds': holds, 'executor_receipt': executor_receipt,
            'release': release, 'platform_receipt': platform_receipt}
