"""Verify a member-authored Feishu confirmation and record queue approvals."""
import json
import math
import re
import secrets
import time
from datetime import datetime, timezone

from .control import Control, ControlError
from .core import canonical, document_digest, now, read_json, sha
from .feishu import verify_user

BATCH_LIFETIME_MS = 5 * 60 * 1000
MAX_BATCH_TASKS = 20
BATCH_ID = re.compile(r'GQB-[a-f0-9]{32}')
RECEIPT_ID = re.compile(r'GQR-[a-f0-9]{32}-[1-9][0-9]?')
TASK_ID = re.compile(r'GQ-[a-f0-9]{16}')
MESSAGE_ID = re.compile(r'om_[a-zA-Z0-9]{1,128}')
CHAT_ID = re.compile(r'oc_[a-zA-Z0-9]{1,128}')


def milliseconds():
    return time.time_ns() // 1_000_000


def confirmation_text(batch_id):
    return '确认启动 '+batch_id


def confirmation_evidence(message, batch, checked_ms):
    if not isinstance(message, dict):
        return None
    message_id = message.get('message_id')
    sender = message.get('sender')
    if (not isinstance(message_id, str) or not MESSAGE_ID.fullmatch(message_id)
            or message.get('chat_id') != batch['chat_id'] or message.get('msg_type') != 'text'
            or message.get('deleted') is not False or message.get('updated') is not False
            or message.get('upper_message_id') or message.get('mentions')
            or not isinstance(sender, dict) or sender.get('id_type') != 'open_id'
            or sender.get('sender_type') != 'user' or sender.get('id') != batch['owner']):
        return None
    created = message.get('create_time')
    if not isinstance(created, str) or not re.fullmatch(r'[0-9]{1,16}', created):
        return None
    sent_ms = int(created)
    if not batch['created_ms'] <= sent_ms <= checked_ms or sent_ms >= batch['expires_ms']:
        return None
    try:
        text = json.loads(message['body']['content'])
    except (KeyError, TypeError, ValueError):
        return None
    if text == {'text': confirmation_text(batch['id'])}:
        return message_id, sent_ms
    return None


class ChatStart:
    def __init__(self, store, config, platform):
        chat_id = config.get('approval_chat_id')
        if not isinstance(chat_id, str) or not CHAT_ID.fullmatch(chat_id):
            raise ControlError('请先配置本人的飞书确认群', 403)
        verify_user(config, platform.run, chat_approval=True)
        self.owner = config['feishu_open_id']
        self.chat_id = chat_id
        self.platform = platform
        self.store = store
        self.control = Control(store)
        with self.store.connect() as db:
            db.execute('''
                CREATE TABLE IF NOT EXISTS chat_start_batches (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, chat_id TEXT NOT NULL,
                    created_ms INTEGER NOT NULL, expires_ms INTEGER NOT NULL,
                    items TEXT NOT NULL, message_id TEXT UNIQUE, message_ms INTEGER
                )
            ''')
            db.execute('''
                CREATE TABLE IF NOT EXISTS chat_start_receipts (
                    id TEXT PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES chat_start_batches(id),
                    item INTEGER NOT NULL, approved_at TEXT NOT NULL, UNIQUE(batch_id,item)
                )
            ''')

    def _items(self, db, ids):
        state = self.control._state(db)
        visible = {task['id']: task for task in state['tasks']}
        items = []
        for task_id in ids:
            task = visible.get(task_id)
            if (not task or task['state'] != 'ready' or task['approved_at']
                    or task['claimed_at'] or task['stop_requested_at']):
                raise ControlError('任务当前不可启动：'+task_id)
            doc = json.loads(db.execute('SELECT doc FROM tasks WHERE id=?', (task_id,)).fetchone()[0])
            digest = task['digest']
            if 'GQ-'+digest[:16] != task_id or document_digest(doc) != digest:
                raise ControlError('任务快照已变化：'+task_id)
            budget = {key: doc['resources'][key] for key in ('type', 'gpus', 'estimated_hours', 'memory_gb')}
            memory = budget['memory_gb']
            if memory is not None and (type(memory) not in (int, float) or not math.isfinite(memory) or memory <= 0):
                raise ControlError('任务的每卡显存预算无效：'+task_id)
            items.append({'task_id': task_id, 'name': doc['title'], 'version': digest[:12],
                          'digest': digest, 'resources': budget})
        return items, max((task['position'] for task in state['tasks']), default=0)

    def prepare(self, ids):
        if (not 1 <= len(ids) <= MAX_BATCH_TASKS or any(not TASK_ID.fullmatch(task_id) for task_id in ids)
                or len(set(ids)) != len(ids)):
            raise ControlError('请提供 1–20 个不同的明确任务编号', 400)
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            items, _ = self._items(db, ids)
            batch_id = 'GQB-'+secrets.token_hex(16)
            created = milliseconds()
            expiry = created + BATCH_LIFETIME_MS
            db.execute('''
                INSERT INTO chat_start_batches(id,owner,chat_id,created_ms,expires_ms,items)
                VALUES (?,?,?,?,?,?)
            ''', (batch_id, self.owner, self.chat_id, created, expiry, canonical(items)))
        return {'batch_id': batch_id, 'expires_at': datetime.fromtimestamp(expiry/1000, timezone.utc).isoformat(),
                'confirmation_text': confirmation_text(batch_id), 'tasks': items}

    def _batch(self, db, batch_id):
        batch = db.execute('SELECT * FROM chat_start_batches WHERE id=? AND owner=? AND chat_id=?',
                           (batch_id, self.owner, self.chat_id)).fetchone()
        if not batch:
            raise ControlError('确认批次不存在', 404)
        return batch

    @staticmethod
    def _receipt(batch, items, row):
        return {**items[row['item']-1], 'receipt_id': row['id'], 'batch_id': batch['id'],
                'approved_at': row['approved_at'], 'confirmation_message_id': batch['message_id'],
                'status': 'approved'}

    def _receipts(self, db, batch):
        items = json.loads(batch['items'])
        rows = db.execute('SELECT * FROM chat_start_receipts WHERE batch_id=? ORDER BY item', (batch['id'],))
        return {'batch_id': batch['id'], 'receipts': [self._receipt(batch, items, row) for row in rows]}

    def receipt(self, receipt_id):
        if not RECEIPT_ID.fullmatch(receipt_id):
            raise ControlError('回执编号格式无效', 400)
        with self.store.connect() as db:
            row = db.execute('SELECT * FROM chat_start_receipts WHERE id=?', (receipt_id,)).fetchone()
            if not row:
                raise ControlError('启动授权回执不存在', 404)
            batch = self._batch(db, row['batch_id'])
            return self._receipt(batch, json.loads(batch['items']), row)

    def _message(self, batch):
        params = {'container_id_type': 'chat', 'container_id': self.chat_id, 'page_size': '50',
                  'sort_type': 'ByCreateTimeDesc', 'start_time': str(batch['created_ms']//1000)}
        for _ in range(3):
            data = self.platform.lark(['api', 'GET', '/open-apis/im/v1/messages', '--params', canonical(params)],
                                      timeout=10)
            if not isinstance(data, dict) or not isinstance(data.get('items'), list):
                raise ControlError('暂时无法核验飞书确认消息', 502)
            checked_ms = milliseconds()
            for message in data['items']:
                evidence = confirmation_evidence(message, batch, checked_ms)
                if evidence:
                    return evidence
            if data.get('has_more') is not True:
                break
            cursor = data.get('page_token')
            if not isinstance(cursor, str) or not cursor or cursor == params.get('page_token'):
                raise ControlError('暂时无法核验飞书确认消息', 502)
            params['page_token'] = cursor
        raise ControlError('未在指定飞书群找到本人发送的有效确认消息')

    def _check_snapshot(self, item):
        task_id, digest = item['task_id'], item['digest']
        folder = self.store.root/'tasks'/task_id
        try:
            plan = read_json(folder/'manifest.json')
            if (not isinstance(plan, dict) or plan.get('digest') != digest
                    or document_digest(plan.get('doc')) != digest):
                raise ValueError('manifest digest mismatch')
            doc = plan['doc']
            if (sha(folder/'runner.py') != doc['runner_sha256']
                    or any(sha(folder/'code'/path) != expected for path, expected in doc['files'].items())):
                raise ValueError('snapshot contents mismatch')
        except (OSError, ValueError):
            raise ControlError('固定任务快照已变化或不可读：'+task_id) from None

    def confirm(self, batch_id):
        if not BATCH_ID.fullmatch(batch_id):
            raise ControlError('确认批次编号格式无效', 400)
        with self.store.connect() as db:
            batch = self._batch(db, batch_id)
            if batch['message_id']:
                return self._receipts(db, batch)
            if milliseconds() >= batch['expires_ms']:
                raise ControlError('确认批次已过期，请重新列出任务')
        message_id, message_ms = self._message(batch)
        expected = json.loads(batch['items'])
        for item in expected:
            self._check_snapshot(item)

        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            batch = self._batch(db, batch_id)
            if batch['message_id']:
                return self._receipts(db, batch)
            current, position = self._items(db, [item['task_id'] for item in expected])
            if canonical(current) != batch['items']:
                raise ControlError('任务版本或资源预算已变化，请重新列出任务')
            if not batch['created_ms'] <= message_ms <= milliseconds() < batch['expires_ms']:
                raise ControlError('确认批次已过期，请重新列出任务')
            if db.execute('SELECT 1 FROM chat_start_batches WHERE message_id=?', (message_id,)).fetchone():
                raise ControlError('该飞书确认消息已用于其他批次')
            at = now()
            for index, item in enumerate(current, start=1):
                receipt_id = 'GQR-'+batch_id[4:]+'-'+str(index)
                self.control._approve(db, item['task_id'], item['digest'], position+index, at, receipt_id)
                db.execute('INSERT INTO chat_start_receipts VALUES (?,?,?,?)', (receipt_id, batch_id, index, at))
            db.execute('UPDATE chat_start_batches SET message_id=?,message_ms=? WHERE id=?',
                       (message_id, message_ms, batch_id))
            return self._receipts(db, self._batch(db, batch_id))
