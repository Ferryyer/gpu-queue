"""GPU execution evidence and resource history."""
import datetime as dt
import math
import time

from .core import read_json


TERMINAL_RETENTION = 7 * 24 * 60 * 60


def original_dispatch(root, task):
    """Read the allocation and command bound to this exact task version."""
    internal = task['internal']
    request, argv = internal.get('request_uuid'), internal.get('argv')
    missing = object()
    marker = read_json(root/'tasks'/task['id']/'run/dispatch.json', missing)
    if marker is missing:
        return request, argv
    if not isinstance(marker, dict):
        raise ValueError('Invalid dispatch marker')
    # A request can be saved before selection. Until dispatch identity is
    # persisted, the marker names the selected allocation, which may be reused.
    dispatched = (argv or internal.get('job_uuid') or internal.get('dispatched_at')
                  or internal.get('dispatch') in {'submitting', 'submitted'})
    selected = marker.get('request')
    command = marker.get('argv')
    if (marker.get('task') != task['id'] or marker.get('digest') != task['digest']
            or not isinstance(selected, str) or not selected or '/' in selected or '\0' in selected
            or selected in {'.', '..'} or not isinstance(command, list) or not command
            or not all(isinstance(arg, str) for arg in command)
            or dispatched and request and selected != request
            or marker.get('job') and internal.get('job_uuid') and marker['job'] != internal['job_uuid']
            or argv and command != argv):
        raise ValueError('Dispatch marker does not match the original attempt')
    return selected, command


def recover_closed_dispatch(root, task):
    internal = task['internal']
    try:
        request, argv = original_dispatch(root, task)
    except (OSError, ValueError):
        # An unreadable or conflicting marker is evidence of uncertainty.
        internal['owner_closed']['dispatch_unverified'] = True
        return
    if request:
        internal['request_uuid'] = task['public']['request_uuid'] = request
    if argv:
        internal['argv'] = argv
        internal['owner_closed'].pop('dispatch_unverified', None)


def gpu_work_pending(task):
    internal, public = task['internal'], task['public']
    if closed := internal.get('owner_closed'):
        return not internal.get('gpu_return') and bool(
            closed.get('dispatch_unverified') or public.get('request_uuid')
            or any(internal.get(field) for field in ('request_uuid', 'job_uuid', 'argv', 'dispatched_at', 'gpu_uuids'))
            or internal.get('dispatch') in {'submitting', 'submitted'})
    if public.get('gpu_handoff') == 'artifacts_pending':
        return True
    if internal.get('gpu_return'):
        return False
    if internal.get('job_uuid'):
        return True
    return not internal.get('stop_confirmed') and (
        public['state'] in {'starting', 'running', 'dispatching', 'execution_unknown', 'stopping', 'blocked'}
        or internal.get('dispatch') in {'submitting', 'unknown'})


def allocation_closure(resource, request):
    if (not request or resource.get('status') != 'closed'
            or resource.get('id', request) != request or resource.get('ownership_conflict')):
        return None
    evidence = resource.get('closure', {'source': 'recorded_closure', 'request': request})
    if isinstance(evidence, dict) and evidence.get('request') == request:
        return evidence
    return None


def terminal_time(value, current):
    """Accept epoch seconds or timezone-aware ISO times, never future evidence."""
    try:
        if isinstance(value, str):
            stamp = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
            if stamp.tzinfo is None:
                return None
            value = stamp.timestamp()
        if type(value) in (int, float) and math.isfinite(value) and 0 < value <= current:
            return value
    except (ValueError, OverflowError, OSError):
        pass
    return None


def record_terminal(resource, *evidence):
    if resource.get('status') not in ['closed', 'failed']:
        return
    current = time.time()
    if terminal_time(resource.get('terminal_at'), current) is not None:
        return
    # Submission, telemetry and directory times cannot date a closure. Old
    # metadata without terminal evidence gets a full retention period from now.
    stamp = next((stamp for value in evidence
                  if (stamp := terminal_time(value, current)) is not None), current)
    resource['terminal_at'] = stamp


def published_resources(resources):
    """Filter only the published view; retain all internal records and files."""
    current = time.time()
    result = {}
    for key, resource in resources.items():
        stamp = terminal_time(resource.get('terminal_at'), current)
        if (resource.get('status') in ['closed', 'failed'] and stamp is not None
                and current - stamp >= TERMINAL_RETENTION):
            continue
        result[key] = resource
    return result
