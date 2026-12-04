"""Display evidence from existing queue records and runner logs."""

import datetime as dt
import json
import re


PREPARATION_PASSED = 'CPU 准备检查已通过'
PREPARATION_EVENTS = {
    PREPARATION_PASSED,
    'CPU 准备检查通过，等待你在网页点击开始',
    'CPU 准备检查通过，等待本人启动授权',
    '准备检查已通过，等待点击开始',
}


def preparation_event(event, state):
    if not isinstance(event, str) or event not in PREPARATION_EVENTS:
        return event
    return '准备检查已通过，等待点击开始' if state == 'ready' else PREPARATION_PASSED


STATE_PHASES = {
    'ready': '等待点击开始',
    'queued': '等待执行',
    'waiting_gpu': '等待 GPU',
    'checking_resources': '正在核查 GPU 资源',
    'dispatching': '正在核对计算投放回执',
    'starting': '执行入口已领取任务，正在核验环境',
    'running': '正在执行任务步骤',
    'completed': '全部步骤成功完成',
    'failed': '执行失败',
    'interrupted': '任务中断',
    'stopping': '正在确认任务进程退出',
    'stopped': '任务已停止，已有产物保留',
    'cancelled': '已移出队列',
    'superseded': '已被替代',
    'withdrawn': '已撤回',
    'blocked': '执行状态待核查',
    'execution_unknown': '执行状态待核查',
}

COUNTER = re.compile(r'(?<![\w-])(epoch|step)s?\s*[:=]?\s*(\d{1,12}(?:\.\d{1,8})?)(?:\s*/\s*(\d{1,12}))?\b', re.I)
TQDM = re.compile(r'(?:^|\|\s*)(\d{1,12})/(\d{1,12})(?=\s*(?:\[|$))')
TERMINAL_ESCAPE = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')


def display_time(value):
    try:
        if isinstance(value, str):
            stamp = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
            if stamp.tzinfo is None:
                return None
            return stamp.astimezone(dt.timezone.utc).isoformat()
        if type(value) in (int, float) and value > 0:
            return dt.datetime.fromtimestamp(value, dt.timezone.utc).isoformat()
    except (OSError, OverflowError, ValueError):
        pass
    return None


def log_counters(log):
    """Read the last explicit epoch/step report or tqdm counter in a bounded tail."""
    for line in reversed(TERMINAL_ESCAPE.sub('', log).splitlines()):
        line = line.strip()
        if line.startswith('{'):
            try:
                data = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(data, dict):
                counters = {key: data[key] for key in ('epoch', 'step', 'total_epochs', 'total_steps')
                            if type(data.get(key)) is int and 0 <= data[key] < 10**12}
                if type(data.get('epoch')) is float and 0 <= data['epoch'] < 10**12:
                    counters['epoch'] = data['epoch']
                for key in ('steps', 'epochs'):
                    total = counters.get('total_'+key, 0)
                    if not total or counters.get(key[:-1], total+1) > total:
                        counters.pop('total_'+key, None)
                if 'epoch' in counters or 'step' in counters:
                    return counters
            continue
        counters = {}
        for match in COUNTER.finditer(line):
            key, value, total = match.groups()
            key = key.lower()
            if '.' in value and key != 'epoch':
                continue
            counters[key] = float(value) if '.' in value else int(value)
            if total and int(total) >= counters[key] and int(total) > 0:
                counters['total_'+key+'s'] = int(total)
        if counters:
            return counters
        match = TQDM.search(line)
        if match:
            step, total = (int(part) for part in match.groups())
            if 0 <= step <= total and total > 0:
                return {'step': step, 'total_steps': total}
    return {}


def execution_progress(previous, logs, runner_time):
    """Retain the last counter if subsequent output has no progress report."""
    previous = previous if isinstance(previous, dict) else {}
    latest_log = None
    for index, log, updated_at in reversed(logs):
        if not log or not updated_at:
            continue
        if latest_log is None or updated_at > latest_log['updated_at']:
            latest_log = {'source': 'step_log', 'updated_at': updated_at, 'step_index': index}
        counters = log_counters(log)
        if not counters:
            continue
        sample = {'source': 'training_log', 'updated_at': updated_at, 'step_index': index, **counters}
        if previous.get('source') == 'training_log':
            if (index < previous['step_index'] or updated_at < previous['updated_at'] or
                    sample == {**previous, 'updated_at': updated_at}):
                return previous
        return sample
    if previous.get('source') == 'training_log':
        return previous
    return latest_log or {'source': 'runner_status', 'updated_at': runner_time}


def archived_progress(records, queue_time):
    for index in range(len(records)-1, -1, -1):
        record = records[index]
        counters = log_counters(record.get('log') or '')
        if counters:
            step_time = display_time(record.get('finished_at') or record.get('started_at'))
            return {'source': 'archived_training_log', 'step_index': index, 'updated_at': step_time, **counters}
    return {'source': 'queue_state', 'updated_at': queue_time}
