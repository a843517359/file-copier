"""Crash recovery for *confirmed* copy and fill jobs.

An atomically published manifest precedes all destination writes. Each terminal
file result is appended immediately, without opening SQLite for every photo.
An OS-backed Qt lock protects each manifest across windows and EXE instances.
Only opening the history can import an orphan. Importing never copies a file.
"""
import json
import logging
import os
import threading
import uuid
from pathlib import Path

from PyQt6.QtCore import QLockFile

from app_runtime import APP_NAME, get_app_data_dir


LOG = logging.getLogger(APP_NAME)
TRANSFER_KINDS = ('文件拷贝', '目录补齐')
PENDING_MESSAGE = '上次任务中断，尚未记录完成。继续时将重新检查原文件和目标位置。'


def _lock(path):
    lock = QLockFile(str(path) + '.lock')
    # A transfer may last hours. Only reclaim locks whose owner is gone.
    lock.setStaleLockTime(0)
    return lock if lock.tryLock(0) else None


def _line(value):
    return (json.dumps(value, ensure_ascii=False, allow_nan=False,
                       separators=(',', ':')) + '\n').encode('utf-8')


def under_saved_root(path, roots):
    """History paths are data. A saved target must stay within the reviewed root."""
    if not isinstance(path, str) or not os.path.isabs(path):
        return False
    path = os.path.normcase(os.path.abspath(path))
    for root in roots:
        if not isinstance(root, str) or not os.path.isabs(root):
            continue
        root = os.path.normcase(os.path.abspath(root))
        try:
            if path != root and os.path.commonpath((path, root)) == root:
                return True
        except ValueError:  # A different drive or UNC volume.
            continue
    return False


class TransferJournal:
    """Best effort. A history failure must never alter file operation outcomes."""

    def __init__(self, kind, *, source_dirs, target_dir, started_at=None,
                 parent_id=None, options=None):
        if kind not in TRANSFER_KINDS:
            raise ValueError('只有复制和补齐可以继续。')
        self.id = uuid.uuid4().hex
        self.metadata = dict(kind=kind, source_dirs=source_dirs, target_dir=target_dir,
                             started_at=started_at, parent_id=parent_id, options=options or {})
        self._mutex = threading.Lock()
        self._owner = self._file = self._path = None

    def begin(self, pending, previous=()):
        """Worker thread only. A conflict review may revise the remaining targets."""
        try:
            if self._owner is None:
                folder = Path(get_app_data_dir()) / 'operation_history.sqlite3.transfers'
                folder.mkdir(parents=True, exist_ok=True)
                self._path = folder / (self.id + '.jsonl')
                self._owner = _lock(self._path)
                if self._owner is None:
                    raise OSError('无法独占保存本次任务进度。')
            if self._file:
                self._file.close()
                self._file = None
            draft = self._path.with_suffix('.tmp')
            with draft.open('wb') as output:
                output.write(_line(self.metadata))
                for row in previous:
                    output.write(_line(row))
                for row in pending:
                    output.write(_line(dict(row, status='未处理', reason=PENDING_MESSAGE)))
                output.flush()
                os.fsync(output.fileno())
            os.replace(draft, self._path)
            self._file = self._path.open('ab', buffering=0)
        except Exception:
            LOG.exception('未能保存中断恢复清单。任务结束时仍会尝试保存操作历史。')

    def record(self, row):
        if row['status'] in ('未处理', '待确认'):
            return  # Already present as pending in the manifest.
        with self._mutex:
            if self._file is None:
                return
            try:
                data = _line(row)
                if self._file.write(data) != len(data):
                    raise OSError('任务进度写入不完整。')
            except Exception:
                LOG.exception('未能继续保存任务进度。恢复时将重新检查未确认的文件。')
                self._file = None

    def close(self, saved):
        try:
            if self._file:
                self._file.close()
                self._file = None
            if self._owner and saved:
                self._path.unlink(missing_ok=True)
                self._path.with_suffix('.tmp').unlink(missing_ok=True)
        except OSError:
            LOG.exception('未能清理任务进度文件。')
        finally:
            if self._owner:
                self._owner.unlock()
                self._owner = None


def _read_manifest(path):
    rows = {}
    with path.open('rb') as source:
        metadata = json.loads(source.readline())
        if metadata['kind'] not in TRANSFER_KINDS:
            raise ValueError('不支持恢复该操作。')
        for line in source:
            if not line.endswith(b'\n'):
                break  # The process was interrupted while appending a result.
            row = json.loads(line)
            rows[row['path'], row['target']] = row
    return metadata, list(rows.values())


def recover_interrupted(store):
    """Import each abandoned manifest once, retaining the original parent link."""
    folder = Path(store.path + '.transfers')
    if not folder.is_dir():
        return
    for path in folder.glob('*.jsonl'):
        if len(path.stem) != 32 or any(ch not in '0123456789abcdef' for ch in path.stem):
            continue
        owner = _lock(path)
        if owner is None:
            continue
        try:
            if not path.is_file() or path.is_symlink():
                continue
            # A crash can also happen after the SQLite commit and before unlink.
            if store.get_task(path.stem, include_records=False) is None:
                meta, rows = _read_manifest(path)
                store.add_task(meta['kind'], rows, source_dirs=meta['source_dirs'],
                               target_dir=meta['target_dir'], parent_id=meta['parent_id'],
                               started_at=meta['started_at'], options=meta['options'],
                               cancelled=any(row['status'] == '未处理' for row in rows),
                               transfer_id=path.stem)
            path.unlink(missing_ok=True)
        except Exception:
            LOG.exception('恢复未完成任务失败，已保留其进度文件。')
        finally:
            owner.unlock()
