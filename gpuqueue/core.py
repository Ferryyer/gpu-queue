import contextlib
import datetime as dt
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile

from .task_status import PREPARATION_PASSED

HOME = Path.home().resolve()
DEFAULT_ROOT = HOME / '.local/state/gpuq'
TERMINAL = {'completed', 'failed', 'interrupted', 'blocked', 'cancelled', 'stopped'}

def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()

def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))

def document_digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()

def sha(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()

def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.write-')
    try:
        with os.fdopen(fd, 'w') as out:
            out.write(canonical(value))
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)

def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return default

def private_path(value, *, directory=False):
    path = Path(value).expanduser().resolve()
    if not path.is_relative_to(HOME) or not path.exists():
        raise ValueError(f'路径必须存在并位于本人 HOME：{value}')
    if directory and not path.is_dir():
        raise ValueError(f'不是目录：{value}')
    return path

def fingerprint(path):
    path = Path(path)
    stat = path.stat()
    result = {'path': str(path), 'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns, 'directory': path.is_dir()}
    if path.is_file() and stat.st_size <= 8 * 1024 * 1024:
        result['sha256'] = sha(path)
    return result

def validate_step_paths(argv, cwd, project, files, source_paths, index):
    # Use the runner's expansion order and cwd resolution without changing the
    # submitted strings (or tying their digest to this temporary location).
    from .runner import expand
    with tempfile.TemporaryDirectory(prefix='gpuq-paths-') as temporary:
        folder = Path(temporary).resolve()
        code = folder / 'code'
        effective_cwd = Path(expand(cwd, folder, {'project': str(project)})).resolve()
        for argument in argv[1:]:
            value = argument.split('=', 1)[1] if argument.startswith('-') and '=' in argument else argument
            path = Path(expand(value, folder, {'project': str(project)}))
            if not path.is_absolute():
                path = effective_cwd / path
            lexical = Path(os.path.normpath(path))
            resolved = path.resolve()
            if '{code}' in value:
                if not resolved.is_relative_to(code):
                    raise ValueError(f'步骤 {index + 1} 的代码路径超出快照：{value}')
                relative = str(resolved.relative_to(code))
                if (relative != '.' and relative not in files and
                        not any(name.startswith(relative + '/') for name in files)):
                    raise ValueError(f'步骤 {index + 1} 引用了未加入快照的代码或配置：{relative}')
            # Check both snapshot names and real targets: source symlinks can
            # have different names, while the copied snapshot preserves its index.
            if (resolved in source_paths or
                    lexical.is_relative_to(project) and str(lexical.relative_to(project)) in files):
                raise ValueError('运行代码请引用 {code}/文件，避免执行 Agent 后续修改的源文件')

def manifest_string(value, field):
    if not isinstance(value, str) or '\x00' in value:
        raise ValueError(f'{field} 必须是不含 NUL 的字符串')
    return value

def manifest_title(value):
    title = manifest_string(value, 'title').strip()
    if not title or len(title) > 160:
        raise ValueError('title 必填，最长 160 字符')
    return title

def validate_resources(resources, max_gpus):
    if type(resources['gpus']) is not int or not 1 <= resources['gpus'] <= max_gpus:
        raise ValueError(f'单个任务可指定 1–{max_gpus} 张 GPU')
    if resources['type'] not in ['H卡离线', '4090联网']:
        raise ValueError('未知资源类型')
    if type(resources['estimated_hours']) not in (int, float) or not 2/60 <= resources['estimated_hours'] < 18:
        raise ValueError('预计时长是规划值，须至少 2 分钟且短于 18 小时')
    memory = resources['memory_gb']
    if memory is not None and (type(memory) not in (int, float) or not 0 < memory <= sys.float_info.max / 1_000_000_000):
        raise ValueError('memory_gb 为每卡显存需求的有限正数，未知时留空并保持串行')

def validate_runtime_limit(value):
    if type(value) is not int or not 1 <= value < 18*3600:
        raise ValueError('runtime_limit_seconds 必须是正整数且短于 18 小时')

def normalize(manifest, source='Codex'):
    from .runner import input_index

    if not isinstance(manifest, dict) or manifest.get('schema_version', 1) not in (1, 2, 3, 4):
        raise ValueError('需要 schema_version=1、2、3 或 4 的 JSON 任务文件')
    version = int(manifest.get('schema_version', 1))
    has_smoke = 'smoke' in manifest
    if has_smoke and version < 2:
        # Older clients ignore unrecognized fields in version 1 manifests.
        raise ValueError('包含 smoke 的任务文件必须使用 schema_version=2')

    string = manifest_string
    title = manifest_title(manifest.get('title', ''))
    description = string(manifest.get('description', ''), 'description')
    submission_key = string(manifest.get('submission_key', ''), 'submission_key')
    runtime_limit = manifest.get('runtime_limit_seconds')
    if version == 3:
        validate_runtime_limit(runtime_limit)
    if version != 3 and 'runtime_limit_seconds' in manifest:
        raise ValueError('运行硬时限需要 schema_version=3')
    if (version == 4) != ('resume' in manifest):
        # Older clients ignore unknown fields, so they must reject this version.
        raise ValueError('自动续跑需要 schema_version=4 和 resume 配置')
    if not isinstance(manifest.get('project'), str) or not Path(manifest['project']).is_absolute():
        raise ValueError('project 必须是本人 HOME 内的项目绝对路径')
    project = private_path(manifest['project'], directory=True)
    resources = dict(manifest.get('resources') or {})
    resources.setdefault('gpus', 1)
    resources.setdefault('type', 'H卡离线')
    resources.setdefault('estimated_hours', 17)
    resources.setdefault('memory_gb', None)
    validate_resources(resources, max_gpus=4)
    code_files = manifest.get('code_files')
    if not isinstance(code_files, list) or not code_files:
        raise ValueError('code_files 必须列出要固定版本的代码和配置文件或子目录')
    files = {}
    total = 0
    for item in code_files:
        item = Path(item)
        if item.is_absolute() or '..' in item.parts or str(item) in ['', '.']:
            raise ValueError('code_files 使用项目内的具体相对路径，不接受整个项目根目录')
        path = (project / item).resolve()
        if not path.is_relative_to(project) or not path.exists():
            raise ValueError(f'代码路径无效：{item}')
        candidates = [path] if path.is_file() else sorted(path.rglob('*'))
        for candidate in candidates:
            if candidate.is_dir():
                continue
            relative = candidate.relative_to(project)
            if any(p.startswith('.') or p in ['__pycache__', 'node_modules'] for p in relative.parts):
                continue
            if candidate.suffix in ['.pyc', '.pem', '.key'] or 'credentials' in candidate.name.lower():
                continue
            if not candidate.resolve().is_relative_to(project) or not candidate.is_file():
                raise ValueError('代码快照不允许跨项目软链接或特殊文件')
            total += candidate.stat().st_size
            if total > 200 * 1024 * 1024 or len(files) >= 10000:
                raise ValueError('代码快照上限 200 MiB / 10000 文件；数据与权重请放 inputs')
            files[str(relative)] = sha(candidate)
    if not files:
        raise ValueError('没有可固定的代码文件')
    inputs = [fingerprint(private_path(p)) for p in manifest.get('inputs', [])]
    input_files = {item['path'] for item in inputs if not item['directory'] and Path(item['path']).is_file()}
    steps = manifest.get('steps')
    if not isinstance(steps, list) or not 1 <= len(steps) <= 50:
        raise ValueError('steps 需要 1–50 个有序步骤')
    if has_smoke:
        steps = [manifest['smoke'], *steps]
    normalized_steps = []
    cpu_only = False
    runtimes = {}
    source_paths = {(project / name).resolve() for name in files}
    for index, raw in enumerate(steps):
        is_smoke = has_smoke and index == 0
        if not isinstance(raw, dict):
            raise ValueError(f'步骤 {index + 1} 必须是对象')
        step_number = index if has_smoke else index + 1
        default_name = 'GPU 冒烟' if is_smoke else f'步骤 {step_number}'
        name = string(raw.get('name', default_name), f'步骤 {index + 1} 的 name')
        cwd = string(raw.get('cwd', '{code}'), f'步骤 {index + 1} 的 cwd')
        if not Path(cwd).is_absolute() and not any(
            cwd == '{' + key + '}' or cwd.startswith('{' + key + '}/')
            for key in ('code', 'outputs', 'home', 'project')
        ):
            raise ValueError(f'步骤 {index + 1} 的 cwd 必须是绝对路径或以目录占位符开头')
        argv = raw.get('argv')
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and '\x00' not in a for a in argv):
            raise ValueError(f'步骤 {index + 1} 的 argv 必须是参数数组')
        executable = Path(argv[0])
        if not executable.is_absolute() or not executable.is_file() or not os.access(executable, os.X_OK):
            raise ValueError(f'步骤 {index + 1} 需要当前已存在的绝对可执行路径')
        runtimes[str(executable)] = fingerprint(executable)
        outputs = raw.get('outputs', [])
        if not isinstance(outputs, list) or not all(isinstance(p, str) and p.startswith('{outputs}/') and '..' not in Path(p).parts for p in outputs):
            raise ValueError('outputs 须使用 {outputs}/ 下的具体文件路径')
        env = raw.get('env', {})
        if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
            raise ValueError('步骤 env 必须是字符串映射')
        if any(any(word in k.upper() for word in ['TOKEN', 'PASSWORD', 'SECRET', 'API_KEY']) for k in env):
            raise ValueError('任务文件不保存凭据；使用本人私有环境配置')
        if any(k in env for k in ['CUDA_VISIBLE_DEVICES', 'GPUQ_OUTPUT_DIR', 'GPUQ_TASK_ID']):
            raise ValueError('GPU 设备与任务目录由执行器指定')
        executor = raw.get('executor', 'gpu')
        if is_smoke and executor != 'gpu':
            raise ValueError('smoke.executor 必须为 gpu')
        if executor not in ('gpu', 'cpu') or (executor == 'gpu' and cpu_only) or (executor == 'cpu' and not index):
            raise ValueError('executor 只能为 gpu 或 cpu，且 CPU 步骤只能放在 GPU 步骤之后')
        validate_step_paths(argv, cwd, project, files, source_paths, index)
        step = {'name': name or default_name, 'argv': argv, 'cwd': cwd, 'outputs': outputs, 'env': env}
        if executor == 'cpu':
            cpu_only = True
            step['executor'] = 'cpu'
        if is_smoke:
            timeout = raw.get('timeout_seconds', 60)
            if type(timeout) is not int or not 1 <= timeout <= 120:
                raise ValueError('smoke.timeout_seconds 必须是 1–120 秒的整数')
            if env.keys() & {'RANK', 'LOCAL_RANK', 'WORLD_SIZE', 'LOCAL_WORLD_SIZE', 'GPUQ_SMOKE_DIR'}:
                raise ValueError('冒烟步骤的 rank 与 rendezvous 目录由执行器指定')
            step['smoke_timeout_seconds'] = timeout
        for argument in argv[1:]:
            position = input_index(argument)
            if position is not None and (version != 3 or position >= len(inputs)
                                         or inputs[position]['path'] not in input_files):
                raise ValueError('{input:N} 需要 schema_version=3 和已固定的普通输入文件')
        if 'weight_input' in raw:
            if version != 3:
                raise ValueError('weight_input 需要 schema_version=3')
            weight = str(private_path(string(raw['weight_input'], 'weight_input')))
            if weight not in input_files or argv[1:].count('{weight}') != 1:
                raise ValueError('weight_input 需要固定在 inputs 中的文件，以及一个独立的 {weight} 参数')
            step['weight_input'] = weight
        normalized_steps.append(step)
    if cpu_only and runtime_limit is not None:
        raise ValueError('短任务硬时限适用于 GPU 阶段，清单不能包含 CPU 收尾步骤')
    if cpu_only and not any(step['outputs'] for step in normalized_steps if step.get('executor') != 'cpu'):
        raise ValueError('CPU 收尾需要声明 GPU 阶段交接的 outputs')
    document = {'schema_version': version, 'title': title, 'description': description, 'project': str(project), 'resources': resources, 'steps': normalized_steps, 'files': files, 'inputs': inputs, 'runtimes': list(runtimes.values()), 'submission_key': submission_key, 'runner_sha256': sha(Path(__file__).with_name('runner.py'))}
    if runtime_limit is not None:
        document['runtime_limit_seconds'] = runtime_limit
    if version == 4:
        from .resume import validate_resume
        document['resume'] = validate_resume(manifest['resume'], project)
    digest = document_digest(document)
    return document, digest

def version_document(parent, relation, overrides):
    from .runner import input_index

    if overrides.keys() - {'title', 'description', 'resources', 'runtime_limit_seconds'}:
        raise ValueError('只能修改标题、说明、资源和运行硬时限')
    resources = overrides.get('resources', {})
    if not isinstance(resources, dict) or resources.keys() - {'gpus', 'memory_gb', 'estimated_hours', 'type'}:
        raise ValueError('只能修改卡数、每卡显存、预计时长和资源类型')

    doc = dict(parent['doc'])
    doc['title'] = manifest_title(overrides.get('title', doc['title']))
    doc['description'] = manifest_string(overrides.get('description', doc['description']), 'description')
    doc['resources'] = {**doc['resources'], **resources}
    validate_resources(doc['resources'], max_gpus=8)
    if 'runtime_limit_seconds' in overrides:
        limit = overrides['runtime_limit_seconds']
        if limit is not None:
            validate_runtime_limit(limit)
            if 'resume' in doc:
                raise ValueError('自动续跑的任务不能设置运行硬时限')
            if any(step.get('executor') == 'cpu' for step in doc['steps']):
                raise ValueError('包含 CPU 收尾步骤的任务不能设置运行硬时限')
            doc.update(schema_version=3, runtime_limit_seconds=limit)
        elif 'runtime_limit_seconds' in doc:
            if any('weight_input' in step or any(input_index(arg) is not None for arg in step['argv'][1:])
                   for step in doc['steps']):
                raise ValueError('使用独立只读输入参数的任务需要保留运行硬时限')
            doc.pop('runtime_limit_seconds')
            doc['schema_version'] = 2
    doc['version_parent'] = {'id': parent['id'], 'relation': relation}
    # Identical requests against the same parent converge, including an
    # unmodified retry. Different edits still compete for its single successor.
    doc['submission_key'] = 'online-' + document_digest({
        'parent_digest': parent['digest'], 'doc': doc,
    })
    return doc

class Store:
    def __init__(self, root=DEFAULT_ROOT):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.root, 0o700)
        with self.connect() as connection:
            connection.execute('CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY,digest TEXT NOT NULL,doc TEXT NOT NULL,public TEXT NOT NULL,internal TEXT NOT NULL)')
            connection.execute('CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY,value TEXT NOT NULL)')
            connection.execute("""CREATE TABLE IF NOT EXISTS task_versions (
                id TEXT PRIMARY KEY REFERENCES tasks(id),
                previous_id TEXT UNIQUE REFERENCES tasks(id),
                relation TEXT CHECK (relation IN ('revision','retry')),
                withdrawn_at TEXT
            )""")

    @contextlib.contextmanager
    def connect(self):
        connection = sqlite3.connect(self.root / 'queue.sqlite3', timeout=30)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute('PRAGMA synchronous=FULL')
            with connection:
                yield connection
        finally:
            connection.close()

    def tasks(self):
        with self.connect() as connection:
            return [self.decode(row) for row in connection.execute('SELECT * FROM tasks ORDER BY rowid')]

    def get(self, task_id):
        with self.connect() as connection:
            row = connection.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
            return self.decode(row) if row else None

    @classmethod
    def status_snapshot(cls, root=DEFAULT_ROOT):
        from .control import Control

        path = (Path(root)/'queue.sqlite3').resolve()
        if not path.is_file():
            return [], {}
        with contextlib.closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True, timeout=30)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute('BEGIN')
            tasks = list(cls.view_snapshots(connection, include_deleted=True))
            tables = {row['name'] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            heartbeat = Control.read_heartbeat(connection) if 'queue_meta' in tables else None
            views = {task['id']: task for task in Control.task_views(
                connection, tasks, heartbeat=heartbeat, browser=True, existing_tables=tables)}
            for task in tasks:
                # GPU occupancy uses the raw scheduler records, including deleted history.
                task['queue_view'] = views[task['id']]
            row = connection.execute("SELECT value FROM meta WHERE key = 'resources'").fetchone()
            return tasks, (json.loads(row[0]) or {}) if row else {}

    @staticmethod
    def decode(row, *, include_doc=True):
        fields = ('doc', 'public', 'internal') if include_doc else ('public', 'internal')
        return {'id': row['id'], 'digest': row['digest'], **{key: json.loads(row[key]) for key in fields}}

    @classmethod
    def view_snapshots(cls, connection, *, include_deleted):
        visible = '' if include_deleted else (
            ' WHERE NOT EXISTS (SELECT 1 FROM task_deletions WHERE task_deletions.id=tasks.id)')
        rows = connection.execute("""SELECT id,digest,public,internal,
            json_extract(doc, '$.runtime_limit_seconds') AS runtime_limit_seconds,
            json_extract(doc, '$.resume') AS resume,
            EXISTS (SELECT 1 FROM json_each(doc, '$.steps')
                    WHERE json_extract(value, '$.executor') = 'cpu') AS has_cpu_cleanup
            FROM tasks"""+visible+' ORDER BY rowid')
        for row in rows:
            yield cls.decode(row, include_doc=False) | {
                'runtime_limit_seconds': row['runtime_limit_seconds'],
                'has_cpu_cleanup': row['has_cpu_cleanup'],
                'resume': json.loads(row['resume']) if row['resume'] else None,
            }

    def save(self, task):
        with self.connect() as connection:
            return self.write_snapshot(connection, task)

    @staticmethod
    def write_snapshot(connection, task):
        # An owner can close the task while the scheduler has a snapshot in
        # memory. Only a writer that has seen the closure may update it.
        internal = task['internal']
        return connection.execute(
            "UPDATE tasks SET public=?, internal=? WHERE id=? AND json_extract(internal, '$.owner_closed.token') IS ?",
            (canonical(task['public']), canonical(internal), task['id'],
             (internal.get('owner_closed') or {}).get('token')),
        ).rowcount == 1

    def metadata(self, key, value=None):
        with self.connect() as connection:
            if value is not None:
                connection.execute('INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, canonical(value)))
            row = connection.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
            return json.loads(row[0]) if row else None

    def _submitted_task(self, connection, task_id, digest, *, replay=False):
        # Called inside a write transaction so deletion cannot commit between
        # checking the tombstone and deciding whether submission succeeded.
        row = connection.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
        if not row:
            return None
        if row['digest'] != digest:
            raise ValueError('任务 ID 已被另一份快照占用')
        # The CLI can submit before Control has initialized its tables.
        if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_deletions'").fetchone():
            if connection.execute('SELECT 1 FROM task_deletions WHERE id=?', (task_id,)).fetchone():
                raise ValueError('这一版任务已删除，请修改 submission_key 或清单内容后重新提交')
        if replay:
            return self.decode(row)
        successor = connection.execute('SELECT id FROM task_versions WHERE previous_id=?', (task_id,)).fetchone()
        if successor:
            raise ValueError(f'这一版已有后续版本，请用 gpuq status {task_id} 查看版本记录')
        version = connection.execute('SELECT withdrawn_at FROM task_versions WHERE id=?', (task_id,)).fetchone()
        if version and version['withdrawn_at']:
            raise ValueError('这一版草稿已撤回，请用 --replaces 提交修订版')
        return self.decode(row)

    @staticmethod
    def _install_snapshot(staging, folder):
        try:
            staging.rename(folder)
            return False
        except OSError as error:
            if error.errno not in {errno.EEXIST, errno.ENOTEMPTY} or not folder.is_dir():
                raise
            return True

    @staticmethod
    def _check_orphan_snapshot(folder, digest):
        try:
            plan = read_json(folder / 'manifest.json')
            run = folder / 'run'
            valid = (isinstance(plan, dict) and plan.get('digest') == digest
                     and document_digest(plan.get('doc')) == digest
                     and not run.is_symlink() and run.is_dir() and not any(run.iterdir()))
        except (OSError, ValueError):
            valid = False
        if not valid:
            raise ValueError('已有任务目录的清单不匹配或 run 目录非空，拒绝复用残留产物')

    def submit(self, manifest, source='Codex', *, replaces=None, retry_of=None):
        if replaces is not None and retry_of is not None:
            raise ValueError('--replaces 与 --retry-of 只能指定一个')
        doc, _ = normalize(manifest, source)
        previous_id = replaces if replaces is not None else retry_of
        control = None
        if previous_id is not None:
            from .control import Control
            control = Control(self)
            relation = 'revision' if replaces is not None else 'retry'
            doc['version_parent'] = {'id': previous_id, 'relation': relation}
        return self._submit_document(doc, source, control)

    def derive(self, control, parent, relation, overrides):
        if document_digest(parent['doc']) != parent['digest']:
            raise ValueError('原任务清单与固定版本不匹配')
        doc = version_document(parent, relation, overrides)
        return self._submit_document(doc, parent['public']['agent'], control, parent=parent)

    def _submit_document(self, doc, source, control, *, parent=None):
        version = doc.get('version_parent', {})
        previous_id = version.get('id')
        relation = version.get('relation')
        digest = document_digest(doc)
        task_id = 'GQ-' + digest[:16]

        def existing_or_check(connection):
            if parent is not None:
                control.check_version_digest(connection, previous_id, parent['digest'])
            existing = self._submitted_task(connection, task_id, digest, replay=parent is not None)
            if not existing and previous_id is not None:
                control.check_version_parent(connection, previous_id, relation, online=parent is not None)
            return existing

        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            existing = existing_or_check(connection)
            if existing:
                return existing, False
        folder = self.root / 'tasks' / task_id
        folder.parent.mkdir(exist_ok=True, mode=0o700)
        staging = Path(tempfile.mkdtemp(dir=folder.parent, prefix='.prepare-'))
        try:
            runner = Path(__file__).with_name('runner.py')
            code = Path(doc['project'])
            if parent is not None:
                from .runner import verify_input
                snapshot = folder.parent.resolve() / previous_id
                self._check_source_snapshot(snapshot, parent['digest'])
                for item in doc['inputs'] + doc['runtimes']:
                    try:
                        verify_input(item)
                    except (OSError, ValueError):
                        raise ValueError('固定输入或运行时已变化，请通过 CLI 重新准备任务') from None
                runner, code = snapshot / 'runner.py', snapshot / 'code'
            for relative, expected in doc['files'].items():
                self._copy_snapshot_file(code / relative, staging / 'code' / relative, expected, fixed=parent is not None)
            self._copy_snapshot_file(runner, staging / 'runner.py', doc['runner_sha256'], fixed=parent is not None)
            atomic_json(staging / 'manifest.json', {'digest': digest, 'doc': doc})
            (staging / 'outputs').mkdir(mode=0o700)
            (staging / 'run').mkdir(mode=0o700)
            reuse_folder = previous_id is None and self._install_snapshot(staging, folder)
            public = {'id': task_id, 'name': doc['title'], 'description': doc['description'], 'project': Path(doc['project']).name, 'agent': source, 'state': 'ready', 'stage': 0, 'progress': None, 'elapsed': '尚未运行', 'version': digest[:12], 'memory': doc['resources']['memory_gb'], 'resources': doc['resources'], 'steps': [s['name'] for s in doc['steps']], 'step_records': [], 'events': ['代码和配置已固定版本', PREPARATION_PASSED], 'created_at': now(), 'checks': ['代码快照已校验', '输入路径已检查', '执行入口已检查', 'GPU 兼容性将在运行时验证']}
            internal = {'approved_at': None, 'position': 0, 'request_uuid': None, 'job_uuid': None, 'dispatch': None}
            with self.connect() as connection:
                connection.execute('BEGIN IMMEDIATE')
                existing = existing_or_check(connection)
                if existing:
                    return existing, False
                if previous_id is not None:
                    reuse_folder = self._install_snapshot(staging, folder)
                if reuse_folder:
                    self._check_orphan_snapshot(folder, digest)
                    if parent is not None:
                        self._check_staged_snapshot(folder, staging)
                connection.execute('INSERT INTO tasks VALUES (?,?,?,?,?)',
                                   (task_id, digest, canonical(doc), canonical(public), canonical(internal)))
                if previous_id is not None:
                    connection.execute('INSERT INTO task_versions(id,previous_id,relation) VALUES (?,?,?)',
                                       (task_id, previous_id, relation))
                    control.audit_version(connection, previous_id, relation+':'+task_id+':'+digest)
                return {'id': task_id, 'digest': digest, 'doc': doc, 'public': public, 'internal': internal}, True
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    @staticmethod
    def _check_source_snapshot(snapshot, digest):
        manifest = snapshot / 'manifest.json'
        try:
            if manifest.resolve() != manifest or not manifest.is_file():
                raise ValueError
            plan = read_json(manifest)
            if plan.get('digest') != digest or document_digest(plan.get('doc')) != digest:
                raise ValueError
        except (OSError, ValueError, AttributeError, RuntimeError):
            raise ValueError('原任务快照清单缺失或已变化') from None

    @staticmethod
    def _copy_snapshot_file(source, target, expected, *, fixed):
        if fixed and (source.resolve() != source or not source.is_file()):
            raise ValueError('原任务快照文件缺失或已变化')
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        if sha(target) != expected:
            raise ValueError('代码或运行器快照校验失败，请重新准备任务')
        target.chmod(0o400)

    @staticmethod
    def _check_staged_snapshot(folder, staging):
        # A prior process may have installed this deterministic ID before its
        # database transaction committed. Check all entries before adopting it.
        paths = {p.relative_to(staging) for p in staging.rglob('*')}
        message = '已有任务目录与固定快照不一致'
        if folder.is_symlink() or paths != {p.relative_to(folder) for p in folder.rglob('*')}:
            raise ValueError(message)
        for path in paths:
            target = folder / path
            if target.is_symlink():
                raise ValueError(message)
            if (staging / path).is_dir():
                if not target.is_dir():
                    raise ValueError(message)
            elif not target.is_file() or sha(target) != sha(staging / path):
                raise ValueError(message)
