"""Cooperative, process-local read/write reservations for file tasks.

Acquire all paths in one call, before starting filesystem work. A reservation
allows overlapping readers and rejects every overlapping read/write or
write/write pair. Use ``with reserve_paths(...)`` or release in ``finally``.
Path resolution happens before the registry mutex is acquired; the mutex only
protects in-memory conflict checks and registry changes.
"""
import os
import threading
import time
import uuid


_MUTEX = threading.RLock()
_ACTIVE = {}


def normalize_path(path):
    """Canonicalize existing paths and not-yet-created destinations alike."""
    try:
        value = os.fspath(path)
    except TypeError as error:
        raise ValueError('无法找到要处理的位置，请重新选择文件或文件夹。') from error
    if not isinstance(value, str) or not value.strip() or '\x00' in value:
        raise ValueError('文件位置为空或格式不正确，请重新选择。')
    if os.name == 'nt' and value.replace('/', '\\').startswith('\\\\.\\'):
        raise ValueError('无法直接处理设备地址，请从文件选择窗口选择文件或文件夹。')
    result = os.path.normcase(os.path.realpath(os.path.abspath(value)))
    if os.name == 'nt':
        # GetFinalPathNameByHandle / realpath may preserve an extended prefix.
        # Ordinary and extended spellings must belong to the same reservation.
        if result.startswith('\\\\?\\unc\\'):
            result = '\\\\' + result[8:]
        elif result.startswith('\\\\?\\'):
            result = result[4:]
    return os.path.normpath(result)


def _paths(values):
    if isinstance(values, (str, bytes, os.PathLike)):
        values = (values,)
    try:
        # Build a prefix tree in linear component count, then retain the
        # caller's order for roots not covered by an already reserved parent.
        paths = tuple(dict.fromkeys(normalize_path(value) for value in values))
        retained = set(_PathIndex(paths).paths())
        return tuple(path for path in paths if path in retained)
    except TypeError as error:
        raise ValueError('无法读取本次要处理的位置，请重新选择文件或文件夹。') from error


def _overlaps(left, right):
    try:
        common = os.path.commonpath((left, right))
    except ValueError:
        # Different drives / incompatible UNC shares cannot overlap.
        return False
    return common == left or common == right


class _PathIndex:
    """Component trie: query ancestor/descendant overlap in path depth."""

    def __init__(self, paths=()):
        self.root = self._node()
        for path in paths:
            self.add(path)

    @staticmethod
    def _node():
        return {'children': {}, 'path': None, 'sample': None}

    @staticmethod
    def _parts(path):
        drive, tail = os.path.splitdrive(path)
        return (drive,) + tuple(part for part in tail.split(os.sep) if part)

    def add(self, path):
        node = self.root
        visited = [node]
        for part in self._parts(path):
            if node['path'] is not None:
                return
            node = node['children'].setdefault(part, self._node())
            visited.append(node)
        node['path'] = path
        node['children'].clear()
        for ancestor in visited:
            ancestor['sample'] = path

    def overlap(self, path):
        node = self.root
        for part in self._parts(path):
            if node['path'] is not None:
                return node['path']
            node = node['children'].get(part)
            if node is None:
                return None
        return node['path'] or node['sample']

    def paths(self):
        pending = [self.root]
        while pending:
            node = pending.pop()
            if node['path'] is not None:
                yield node['path']
            else:
                pending.extend(node['children'].values())


class TaskConflictError(RuntimeError):
    """A requested reservation conflicts with an already active file task."""

    def __init__(self, requested_path, requested_access, active_path, active_access,
                 active_task):
        self.requested_path = requested_path
        self.requested_access = requested_access
        self.active_path = active_path
        self.active_access = active_access
        self.task_id = active_task['id']
        self.owner = active_task['owner']
        self.operation = active_task['operation']
        requested = '写入' if requested_access == 'write' else '读取'
        active = '写入' if active_access == 'write' else '读取'
        super().__init__(
            f'“{self.owner}”正在执行“{self.operation}”，需要{active}以下位置：\n{active_path}\n\n'
            f'本次操作也需要{requested}其中的文件或文件夹：\n{requested_path}\n'
            '请等待前一个任务结束后重试。')


class Reservation:
    """An acquired set of paths. ``release`` is thread-safe and idempotent."""

    def __init__(self, token, read_paths, write_paths, owner, operation):
        self.id = token
        self.read_paths = read_paths
        self.write_paths = write_paths
        self.owner = owner
        self.operation = operation
        self._released = False
        self._entered = False

    @property
    def released(self):
        with _MUTEX:
            return self._released

    def release(self):
        with _MUTEX:
            if not self._released:
                _ACTIVE.pop(self.id, None)
                self._released = True

    def __enter__(self):
        with _MUTEX:
            if self._released:
                raise RuntimeError('这个任务已经结束，请重新开始操作。')
            if self._entered:
                raise RuntimeError('这个任务正在运行，请等待结束后再操作。')
            self._entered = True
        return self

    def __exit__(self, exception_type, exception, traceback):
        self.release()
        return False


def reserve_paths(read_paths=(), write_paths=(), owner='', operation=''):
    """Atomically acquire resources, or raise ``TaskConflictError`` immediately.

    No resource is acquired if any requested path conflicts. There is no wait
    queue or partial acquisition, so reversed multi-path requests cannot cause a
    deadlock. A path covers itself and all descendants; names such as ``foo``
    and ``foobar`` remain independent. The same task may read and write its own
    overlapping resources.
    """
    reads, writes = _paths(read_paths), _paths(write_paths)
    owner, operation = str(owner or '未命名窗口'), str(operation or '文件任务')
    token = uuid.uuid4().hex
    started_at = time.time()
    thread = threading.current_thread()
    reservation = Reservation(token, reads, writes, owner, operation)
    task = dict(id=token, owner=owner, operation=operation,
                read_paths=reads, write_paths=writes, started_at=started_at,
                thread_id=thread.ident, thread_name=thread.name,
                _read_index=_PathIndex(reads), _write_index=_PathIndex(writes))
    with _MUTEX:
        for active in _ACTIVE.values():
            # Read/read pairs are compatible. Every other pair is exclusive.
            for requested, access, index, held_access in (
                (reads, 'read', active['_write_index'], 'write'),
                (writes, 'write', active['_read_index'], 'read'),
                (writes, 'write', active['_write_index'], 'write'),
            ):
                for requested_path in requested:
                    held_path = index.overlap(requested_path)
                    if held_path is not None:
                        raise TaskConflictError(requested_path, access,
                                                held_path, held_access, active)
        _ACTIVE[token] = task
    return reservation


def active_tasks():
    """Return detached task summaries, including canonical read/write paths."""
    with _MUTEX:
        return [dict({key: value for key, value in task.items() if not key.startswith('_')},
                     read_paths=list(task['read_paths']), write_paths=list(task['write_paths']))
                for task in _ACTIVE.values()]
