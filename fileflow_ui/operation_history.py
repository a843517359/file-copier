"""Append-only local operation history. Never execute data read from history."""

import json
import logging
import math
import os
import sqlite3
import time
import uuid
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone

from app_runtime import APP_NAME, get_app_data_dir
from operation_results import summarize_results


LOGGER = logging.getLogger(APP_NAME)
STATUSES = ('成功', '失败', '跳过', '未处理', '未能验证')


def _timestamp(value=None):
    if value is None:
        value = time.time()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(value):
            raise ValueError('无效的历史时间')
        stamp = datetime.fromtimestamp(value, timezone.utc)
    elif isinstance(value, str):
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
    else:
        raise TypeError('历史时间必须是 epoch 或 ISO 字符串')
    return stamp.astimezone(timezone.utc).isoformat(timespec='milliseconds')


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def _record(value):
    if not isinstance(value, dict):
        raise TypeError('逐文件结果必须是字典')
    # A round trip also rejects non-data objects; no pickle or object hooks.
    row = json.loads(_json(value))
    for key in ('path', 'target', 'reason'):
        item = row.get(key, '')
        if item is None:
            item = ''
        if not isinstance(item, str):
            raise TypeError('文件路径和说明必须是字符串')
        row[key] = item
    status = row.get('status', '未处理')
    row['status'] = status if status in STATUSES else '未处理'
    size = row.get('size', 0)
    row['size'] = max(0, int(size)) if isinstance(size, (int, float)) else 0
    return row


class HistoryStore:
    """SQLite store with short-lived connections, safe across worker threads.

    Public writers only append. ``list_tasks`` is metadata-only; ``get_task``
    includes every record by default. UI callers use ``list_records`` for pages.
    Read/storage errors propagate here and are surfaced by HistoryWindow;
    ``record_operation`` is the non-throwing file-operation integration boundary.
    """

    def __init__(self, path=None):
        self.path = os.fspath(path) if path is not None else os.path.join(
            get_app_data_dir(), 'operation_history.sqlite3')
        parent = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(parent, exist_ok=True)
        with self._connect() as connection:
            connection.executescript('''
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL,
                    source_dirs TEXT NOT NULL, target_dir TEXT NOT NULL,
                    cancelled INTEGER NOT NULL, parent_id TEXT REFERENCES tasks(id),
                    options TEXT NOT NULL, started_at TEXT NOT NULL,
                    completed_at TEXT NOT NULL, state TEXT NOT NULL,
                    summary TEXT NOT NULL, counts TEXT NOT NULL,
                    total_records INTEGER NOT NULL, invalid_records INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS operation_records (
                    task_id TEXT NOT NULL REFERENCES tasks(id), ordinal INTEGER NOT NULL,
                    status TEXT NOT NULL, path TEXT NOT NULL, target TEXT NOT NULL,
                    reason TEXT NOT NULL, data_json TEXT NOT NULL,
                    PRIMARY KEY(task_id, ordinal)
                );
                CREATE INDEX IF NOT EXISTS tasks_time ON tasks(completed_at DESC);
                CREATE INDEX IF NOT EXISTS records_status ON operation_records(task_id,status);
            ''')

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=3)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute('PRAGMA foreign_keys=ON')
            with connection:
                yield connection
        finally:
            connection.close()

    def add_task(self, kind, records, *, source_dirs=None, target_dir='',
                 cancelled=False, parent_id=None, options=None, started_at=None,
                 transfer_id=None):
        # Use the manifest's UUID for the final record. Recovery can therefore
        # distinguish an orphan from a previously committed task.
        task_id = uuid.UUID(hex=transfer_id).hex if transfer_id else uuid.uuid4().hex
        clean, invalid = [], 0
        for value in records:
            try:
                clean.append(_record(value))
            except (TypeError, ValueError, OverflowError):
                invalid += 1
                LOGGER.warning('操作历史忽略了无法序列化的逐文件结果')
        counts = dict(Counter(row['status'] for row in clean))
        if kind == '文件拷贝' and counts.get('未处理'):
            # Keep the candidate *on its pending rows*, so another interrupted
            # continuation can still verify it without reloading all ancestors.
            copies = {row['copy_group']: row['target'] for row in clean
                      if type(row.get('copy_group')) is int and row['status'] == '成功'}
            for row in clean:
                group = row.get('copy_group')
                if row['status'] == '未处理' and type(group) is int and group in copies:
                    row['previous_copy'] = copies[group]
        summary = summarize_results(clean, cancelled)
        if invalid:
            summary += ' · 无法记录 %d 项' % invalid
        state = summary.split(' · ', 1)[0]
        if invalid and state == '已完成':
            state = '部分完成' if clean else '未完成'
            summary = state + summary[len('已完成'):]
        sources = [str(path) for path in (source_dirs or [])]
        data = (task_id, str(kind), _json(sources), str(target_dir or ''),
                int(bool(cancelled)), parent_id, _json(options or {}),
                _timestamp(started_at), _timestamp(), state, summary,
                _json(counts), len(clean), invalid)
        with self._connect() as connection:
            connection.execute('INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)', data)
            connection.executemany(
                'INSERT INTO operation_records VALUES (?,?,?,?,?,?,?)',
                [(task_id, index, row['status'], row['path'], row['target'],
                  row['reason'], _json(row)) for index, row in enumerate(clean)])
        return task_id

    @staticmethod
    def _task(row):
        if row is None:
            return None
        task = dict(row)
        for key in ('source_dirs', 'options', 'counts'):
            task[key] = json.loads(task[key])
        task['cancelled'] = bool(task['cancelled'])
        task['records'] = []
        task['records_loaded'] = False
        return task

    @staticmethod
    def _task_where(query='', kind='', status=''):
        clauses, values = [], []
        if query:
            clauses.append('(kind LIKE ? ESCAPE \'\\\' OR target_dir LIKE ? ESCAPE \'\\\' '
                           'OR source_dirs LIKE ? ESCAPE \'\\\' OR id LIKE ? ESCAPE \'\\\')')
            def escaped(value):
                return '%' + value.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
            needle = escaped(query)
            # Source directories are JSON strings, so their backslashes/quotes
            # must be searched in their stored JSON representation.
            source_needle = escaped(_json(query)[1:-1])
            values.extend([needle, needle, source_needle, needle])
        if kind:
            clauses.append('kind=?')
            values.append(kind)
        if status:
            clauses.append('state=?')
            values.append(status)
        return (' WHERE ' + ' AND '.join(clauses) if clauses else ''), values

    def list_tasks(self, query='', kind='', status='', limit=100, offset=0):
        where, values = self._task_where(query, kind, status)
        with self._connect() as connection:
            rows = connection.execute('SELECT * FROM tasks' + where +
                                      ' ORDER BY completed_at DESC,id DESC LIMIT ? OFFSET ?',
                                      values + [max(1, min(int(limit), 500)), max(0, int(offset))])
            return [self._task(row) for row in rows]

    def count_tasks(self, query='', kind='', status=''):
        where, values = self._task_where(query, kind, status)
        with self._connect() as connection:
            return connection.execute('SELECT COUNT(*) FROM tasks' + where, values).fetchone()[0]

    def get_task(self, task_id, include_records=True):
        with self._connect() as connection:
            task = self._task(connection.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone())
            if task is not None and include_records:
                task['records'] = [json.loads(row[0]) for row in connection.execute(
                    'SELECT data_json FROM operation_records WHERE task_id=? ORDER BY ordinal', (task_id,))]
                task['records_loaded'] = True
            return task

    @staticmethod
    def _record_where(task_id, status='', query=''):
        clauses, values = ['task_id=?'], [task_id]
        if status:
            clauses.append('status=?')
            values.append(status)
        if query:
            clauses.append('(instr(lower(path),lower(?))>0 OR instr(lower(target),lower(?))>0 '
                           'OR instr(lower(reason),lower(?))>0)')
            values.extend([query] * 3)
        return ' WHERE ' + ' AND '.join(clauses), values

    def list_records(self, task_id, *, status='', query='', limit=200, offset=0):
        where, values = self._record_where(task_id, status, query)
        with self._connect() as connection:
            rows = connection.execute('SELECT data_json FROM operation_records' + where +
                                      ' ORDER BY ordinal LIMIT ? OFFSET ?',
                                      values + [max(1, min(int(limit), 1000)), max(0, int(offset))])
            return [json.loads(row[0]) for row in rows]

    def count_records(self, task_id, *, status='', query=''):
        where, values = self._record_where(task_id, status, query)
        with self._connect() as connection:
            return connection.execute('SELECT COUNT(*) FROM operation_records' + where, values).fetchone()[0]

    def all_records(self, task_id, *, status=''):
        where, values = self._record_where(task_id, status)
        with self._connect() as connection:
            return [json.loads(row[0]) for row in connection.execute(
                'SELECT data_json FROM operation_records' + where + ' ORDER BY ordinal', values)]


def record_operation(kind, records, *, source_dirs=None, target_dir='',
                     cancelled=False, parent_id=None, options=None, started_at=None,
                     transfer_id=None):
    """Save one terminal snapshot; history failures must never fail a file job."""
    try:
        return HistoryStore().add_task(kind, records, source_dirs=source_dirs,
                                      target_dir=target_dir, cancelled=cancelled,
                                      parent_id=parent_id, options=options,
                                      started_at=started_at, transfer_id=transfer_id)
    except Exception:
        LOGGER.exception('保存操作历史失败；文件操作结果不受影响')
        return None
