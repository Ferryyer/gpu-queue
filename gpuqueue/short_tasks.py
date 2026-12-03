"""Generate reusable gpuq manifests for short, bounded GPU commands."""
import argparse
import math
from pathlib import Path
import sys

from .core import private_path
from .runner import input_index


PROFILES = {
    'run': ('短时只读任务', 10, 15),
    'verify': ('单轮验证', 10, 15),
    'evaluate': ('权重列表评测', 45, 50),
}


def setup_short_tasks(commands):
    command = commands.add_parser('short-task', help='生成可复用清单，后续校验、提交和确认沿用 gpuq')
    profiles = command.add_subparsers(dest='profile', required=True)
    for name, (label, estimate, limit) in PROFILES.items():
        parser = profiles.add_parser(name, help=label)
        parser.add_argument('--project', type=Path, required=True, help='本人 HOME 内项目的绝对路径')
        parser.add_argument('--code-file', action='append', default=[], required=name == 'run',
                            help='固定的代码或配置，可重复')
        parser.add_argument('--input', action='append', default=[], help='固定的只读输入，可重复，支持项目内相对路径')
        parser.add_argument('--gpus', type=int, choices=range(1, 5), required=True, help='实际同时需要的卡数')
        parser.add_argument('--resource-type', choices=['H卡离线', '4090联网'], default='H卡离线')
        parser.add_argument('--memory-gb', type=float, help='每卡显存 GB，未知时留空')
        parser.add_argument('--estimated-minutes', type=int, default=estimate, help=f'预计时长，默认 {estimate} 分钟')
        parser.add_argument('--limit-minutes', type=int, default=limit, help=f'运行硬时限，默认 {limit} 分钟')
        parser.add_argument('--title', default=label)
        parser.add_argument('--submission-key', default='', help='主动提交新版本时使用新键')
        if name == 'run':
            parser.add_argument('--output', action='append', required=True,
                                help='任务输出目录内的相对文件路径，可重复')
            parser.add_argument('argv', nargs=argparse.REMAINDER,
                                help='在 -- 后填写命令和参数，输入文件使用 {input:N}')
            continue
        parser.add_argument('--python', default=sys.executable, help='Python 可执行文件的绝对路径')
        parser.add_argument('--entrypoint', required=True, help='项目内 Python 入口的相对路径')
        if name == 'evaluate':
            parser.add_argument('--weight', action='append', required=True, help='源权重文件，按评测顺序重复填写')


def short_task_manifest(args):
    if not args.project.expanduser().is_absolute():
        raise ValueError('project 必须是绝对路径')
    project = private_path(args.project, directory=True)
    if args.estimated_minutes > args.limit_minutes:
        raise ValueError('预计时长不能超过硬时限')
    if args.memory_gb is not None and not math.isfinite(args.memory_gb):
        raise ValueError('memory_gb 必须为有限数值')

    inputs = [str(private_path(project / Path(path).expanduser())) for path in args.input]
    if args.profile == 'run':
        argv = args.argv[1:] if args.argv[:1] == ['--'] else args.argv
        positions = {index for argument in argv[1:] if (index := input_index(argument)) is not None}
        if positions != set(range(len(inputs))):
            raise ValueError('命令须通过独立的 {input:N} 参数引用每个 --input，按输入顺序从 1 编号')
        for output in args.output:
            path = Path(output)
            if path.is_absolute() or path == Path('.') or '..' in path.parts:
                raise ValueError('--output 需要任务输出目录内的具体相对文件路径')
        outputs = [f'{{outputs}}/{path}' for path in args.output]
        steps = [{'name': args.title, 'argv': argv, 'outputs': outputs}]
        return build_manifest(args, project, args.code_file, inputs, steps)

    entry = Path(args.entrypoint)
    if entry.is_absolute() or not (project / entry).is_file():
        raise ValueError('entrypoint 需要项目内 Python 文件的相对路径')
    weights = [private_path(project / Path(path).expanduser()) for path in getattr(args, 'weight', [])]
    if len(set(weights)) != len(weights) or any(str(path) in inputs for path in weights):
        raise ValueError('每个权重只能填写一次，请仅通过 --weight 指定源权重')
    argv = [args.python, '{code}/'+entry.as_posix()]
    for index in range(1, len(inputs) + 1):
        argv.extend(['--input', f'{{input:{index}}}'])

    if weights:
        steps = []
        for index, weight in enumerate(weights, 1):
            output = f'{{outputs}}/weight-{index:02d}.json'
            steps.append({'name': f'权重 {index:02d}', 'argv': [*argv, '--weight', '{weight}', '--output', output],
                          'weight_input': str(weight), 'outputs': [output]})
    else:
        output = '{outputs}/validation.json'
        steps = [{'name': '单轮验证', 'argv': [*argv, '--output', output], 'outputs': [output]}]
    return build_manifest(args, project, [entry.as_posix(), *args.code_file],
                          [*inputs, *(str(path) for path in weights)], steps)


def build_manifest(args, project, code_files, inputs, steps):
    return {
        'schema_version': 3,
        'title': args.title,
        'description': (f'{args.gpus} 卡 · 预计 {args.estimated_minutes} 分钟 · 运行硬时限 {args.limit_minutes} 分钟。'
                        '产物写入独立任务输出目录。'),
        'project': str(project),
        'code_files': code_files,
        'inputs': inputs,
        'resources': {'gpus': args.gpus, 'type': args.resource_type, 'memory_gb': args.memory_gb,
                      'estimated_hours': args.estimated_minutes / 60},
        'runtime_limit_seconds': args.limit_minutes * 60,
        'submission_key': args.submission_key,
        'steps': steps,
    }
