import argparse
import fcntl
import json
import os
import pwd
from pathlib import Path
import sys
import subprocess
from .core import DEFAULT_ROOT, Store, HOME, normalize, read_json
from .control import Control
from .short_tasks import setup_short_tasks, short_task_manifest

CONFIG_PATH = HOME/'.config/gpuq/connection.json'


def member_config(config_path):
    info = config_path.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('服务配置必须是本人私有文件，权限 0600')
    config = json.loads(config_path.read_text())
    if config['home'] != str(HOME) or config['username'] != pwd.getpwuid(os.getuid()).pw_name:
        raise ValueError('服务配置的本人身份不匹配')
    return config


def run_chat(args, config):
    from .chat import ChatStart
    from .platform import Markflow
    store = Store()
    chat = ChatStart(store, config, Markflow(store, config))
    if args.chat_action == 'prepare':
        result = chat.prepare(args.task_ids)
    elif args.chat_action == 'confirm':
        result = chat.confirm(args.batch_id)
    else:
        result = chat.receipt(args.receipt_id)
    print(json.dumps({'ok': True, **result}, ensure_ascii=False, indent=2))


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(prog='gpuq', description='准备任务并提交到个人 GPU 任务台。执行需要本人明确授权。')
    subs = parser.add_subparsers(dest='action', required=True)
    setup_short_tasks(subs)
    for name in ['validate', 'submit']:
        sub = subs.add_parser(name)
        sub.add_argument('--manifest', required=True, help='JSON 任务文件')
        sub.add_argument('--source', default='Codex', choices=['Codex', 'Claude', 'codex', 'claude'])
        if name == 'submit':
            version = sub.add_mutually_exclusive_group()
            version.add_argument('--replaces', metavar='TASK_ID', help='替换未启动的草稿')
            version.add_argument('--retry-of', metavar='TASK_ID', help='为已确认失败的任务提交新的执行版本')
    status = subs.add_parser('status')
    status.add_argument('task_id', nargs='?')
    withdraw = subs.add_parser('withdraw', help='确认本人未被领取任务的撤单')
    withdraw.add_argument('task_id')
    withdraw.add_argument('--digest', required=True, help='gpuq status 返回的完整快照摘要')
    withdraw.add_argument('--confirmation', required=True, help='gpuq status 的 control_action.token')
    close = subs.add_parser('close', help='本人授权后，对缺少回执的任务异常结案')
    close.add_argument('task_id')
    close.add_argument('--digest', required=True, help='gpuq status 返回的完整快照摘要')
    close.add_argument('--confirmation', required=True, help='gpuq status 的 control_action.token（action 须为 close）')
    close.add_argument('--evidence', required=True, help='核查依据与本人授权来源，1–500 字符')
    subs.add_parser('doctor')
    subs.add_parser('auth', help='恢复本人飞书登录并核对任务台成员身份')
    chat = subs.add_parser('chat', help='准备、核验及查询飞书对话启动授权')
    chat_actions = chat.add_subparsers(dest='chat_action', required=True)
    chat_actions.add_parser('prepare', help='列出明确任务及资源预算').add_argument('task_ids', nargs='+')
    chat_actions.add_parser('confirm', help='核验本人发出的确认消息').add_argument('batch_id')
    chat_actions.add_parser('receipt', help='按编号查询启动授权回执').add_argument('receipt_id')
    subs.add_parser('web')
    serve = subs.add_parser('serve')
    serve.add_argument('--config', default=str(CONFIG_PATH))
    args = parser.parse_args(argv)
    if args.action == 'short-task':
        document = short_task_manifest(args)
        normalize(document)
        print(json.dumps(document, ensure_ascii=False, indent=2))
    elif args.action in ['validate', 'submit']:
        document = json.loads(Path(args.manifest).expanduser().read_text())
        if args.action == 'validate':
            normalized, digest = normalize(document, args.source)
            result = {'ok': True, 'digest': digest, 'steps': [s['name'] for s in normalized['steps']], 'resources': normalized['resources'], 'note': '仅 CPU 检查通过，GPU 兼容性在运行时验证；尚未申请或使用 GPU'}
            if 'runtime_limit_seconds' in normalized:
                result.update(runtime_limit_seconds=normalized['runtime_limit_seconds'],
                              inputs=normalized['inputs'],
                              output_dir=str(DEFAULT_ROOT / 'tasks' / ('GQ-'+digest[:16]) / 'outputs'),
                              outputs=[path for step in normalized['steps'] for path in step['outputs']])
            print(json.dumps(result, ensure_ascii=False))
        else:
            store = Store()
            task, created = store.submit(document, args.source.capitalize() if args.source.lower() == 'claude' else 'Codex',
                                         replaces=args.replaces, retry_of=args.retry_of)
            public = task['public']
            if args.replaces or args.retry_of:
                public = next(t for t in Control(store).state(include_deleted=True)['tasks'] if t['id'] == task['id'])
            summary = {key: public[key] for key in ('previous_task_id', 'version_relation', 'successor_task_id',
                                                   'latest_task_id', 'latest_ready_id') if key in public}
            print(json.dumps({'ok': True, 'task_id': task['id'], 'digest': task['digest'], 'created': created,
                              'state': public['state'], **summary,
                              'note': '任务已提交，等待本人在 Inspire Queue app 点击开始。' if public['state'] == 'ready' else '请查看任务状态。'},
                             ensure_ascii=False))
    elif args.action == 'status':
        from .status import task_status
        tasks, resources = Store.status_snapshot(DEFAULT_ROOT)
        print(json.dumps(task_status(tasks, resources, args.task_id), ensure_ascii=False, indent=2))
    elif args.action == 'withdraw':
        state = Control(Store()).confirm_action(args.task_id, args.digest, 'withdraw', args.confirmation)
        task = next((t for t in state['tasks'] if t['id'] == args.task_id), {})
        print(json.dumps({'ok': True, 'task_id': args.task_id, 'state': task.get('state'),
                          'latest_task_id': task.get('latest_task_id'), 'latest_ready_id': task.get('latest_ready_id'),
                          'receipt': state['receipt']},
                         ensure_ascii=False))
    elif args.action == 'close':
        control = Control(Store())
        receipt = control.confirm_action(args.task_id, args.digest, 'close', args.confirmation, args.evidence)['receipt']
        state = {**control.state(include_deleted=True), 'receipt': receipt}
        task = next((t for t in state['tasks'] if t['id'] == args.task_id), {})
        print(json.dumps({'ok': True, 'task_id': args.task_id, 'state': task.get('state'),
                          'review_closed': task.get('review_closed'), 'receipt': state['receipt'],
                          'note': '已异常结案；GPU 是否归还仍以执行器或平台回执为准，相关实例不会被复用。'},
                         ensure_ascii=False))
    elif args.action == 'web':
        from .web import serve as serve_web
        serve_web()
    elif args.action == 'doctor':
        store = Store()
        print(json.dumps({'client': 'Inspire Queue app', 'backend': 'local', 'access': 'SSH', 'connection_configured': (HOME/'.config/gpuq/connection.json').is_file(), 'service': read_json(store.root/'service-status.json'), 'task_count': len(store.tasks()), 'gpu_requests_performed': False}, ensure_ascii=False))
    else:
        config_path = Path(getattr(args, 'config', CONFIG_PATH))
        config = member_config(config_path)
        if args.action == 'chat':
            run_chat(args, config)
        elif args.action == 'auth':
            from .feishu import CHAT_SCOPES, SCOPES, FeishuAuthError, command, verify_user
            if not config.get('feishu_open_id'):
                raise FeishuAuthError('owner_unbound')
            with (config_path.parent/'feishu-login.lock').open('a') as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise ValueError('已有本人授权流程进行中，请回到原终端完成') from None
                scopes = CHAT_SCOPES if config.get('approval_chat_id') else SCOPES
                result = subprocess.run(command(config, ['auth', 'login', '--scope', ' '.join(sorted(scopes))]),
                                        cwd=HOME, pass_fds=(lock.fileno(),))
                if result.returncode:
                    sys.exit(result.returncode)
                verify_user(config, lambda argv, **options: subprocess.run(
                    argv, cwd=HOME, capture_output=True, text=True, **options))
            print('飞书本人身份和权限已核验。队列服务会自动复查并继续已授权任务。')
        else:
            from .service import Service
            Service(config).serve()

if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print(json.dumps({'ok': False, 'error': str(error)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
