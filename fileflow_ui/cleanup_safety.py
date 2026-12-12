"""Require an unchanged, unselected retained file before duplicate cleanup.

The evidence comes from the completed comparison, never from a fresh identity
snapshot taken at cleanup time. Workers must atomically reserve writes for the
selected paths and reads for ``retained_read_paths(mapping)``, then validate
again immediately before each destructive action.
"""
import ntpath
import os
import stat

from file_identity import FileChangedError, lookup_snapshot, require_snapshot, snapshot_file
from task_guard import normalize_path
from disk_utils import StorageAwareHashExecutor, LARGE_FILE_HASH_THRESHOLD
from concurrent.futures import wait, FIRST_COMPLETED


class CleanupSafetyError(FileChangedError):
    pass


class SuspectedDuplicateMismatch(CleanupSafetyError):
    """A size-only candidate proved different during the mandatory content check."""


def is_size_only_group(group):
    return bool(group.get('size_only')) or str(group.get('hash', '')).startswith('size-only:')


def _plain_file(path, expected):
    current = os.path.abspath(path)
    chain = []
    while True:
        chain.append(current)
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    for current in reversed(chain):
        observed = os.lstat(current)
        if stat.S_ISLNK(observed.st_mode) or getattr(observed, 'st_file_attributes', 0) & 0x400:
            raise CleanupSafetyError('计划保留的位置指向了其他文件或文件夹，不能用来确认还有一份原文件。请重新扫描：' + current)
    return require_snapshot(path, expected)


def _copy_snapshot(value):
    keys = ('size', 'mtime_ns', 'ino', 'dev')
    if not isinstance(value, dict) or any(
            key not in value or not isinstance(value[key], int) or isinstance(value[key], bool)
            for key in keys):
        raise CleanupSafetyError('无法确认文件是否与上次比较时相同，请重新扫描后再清理。')
    if any(value[key] < 0 for key in ('size', 'ino', 'dev')):
        raise CleanupSafetyError('无法确认文件是否与上次比较时相同，请重新扫描后再清理。')
    result = {key: value[key] for key in keys}
    if 'ctime_ns' in value:
        if not isinstance(value['ctime_ns'], int) or isinstance(value['ctime_ns'], bool):
            raise CleanupSafetyError('无法确认文件是否与上次比较时相同，请重新扫描后再清理。')
        result['ctime_ns'] = value['ctime_ns']
    return result


def _scan_item(scan_results, member):
    if (not isinstance(member, (tuple, list)) or len(member) < 3
            or not isinstance(member[0], int) or isinstance(member[0], bool)
            or member[0] < 0 or member[0] >= len(scan_results)):
        raise CleanupSafetyError('这组文件的比较结果已失效，请重新扫描。')
    record = scan_results[member[0]]
    if isinstance(record, dict):
        path, size = record.get('path'), record.get('size')
    elif isinstance(record, (tuple, list)) and len(record) >= 2:
        path, size = record[0], record[1]
    else:
        raise CleanupSafetyError('找不到上次扫描的文件位置，请重新扫描。')
    if not isinstance(path, str) or not os.path.isabs(path):
        raise CleanupSafetyError('上次扫描的文件位置已失效，请重新扫描。')
    relative = member[1]
    if (not isinstance(relative, str) or not relative or os.path.isabs(relative)
            or ntpath.isabs(relative) or ntpath.splitdrive(relative)[0]
            or any(part in ('', '.', '..') for part in relative.replace('\\', '/').split('/'))):
        raise CleanupSafetyError('这组文件的位置不正确，请重新扫描。')
    if size != member[2]:
        raise CleanupSafetyError('这组文件的大小与上次扫描时不一致，请重新扫描。')
    if len(member) >= 4:
        expected_path = os.path.abspath(os.path.join(member[3], relative))
        if os.path.normcase(expected_path) != os.path.normcase(os.path.abspath(path)):
            raise CleanupSafetyError('这组文件的位置与上次扫描时不一致，请重新扫描。')
    elif not os.path.normcase(os.path.abspath(path)).endswith(
            os.sep + os.path.normcase(os.path.normpath(relative))):
        raise CleanupSafetyError('这组文件的位置与上次扫描时不一致，请重新扫描。')
    return path, size


def build_retained_candidates(groups, scan_results, snapshots, selected_paths):
    """Bind each selected duplicate to unchanged, unselected group members.

    The returned keys use ``task_guard.normalize_path``. Candidate dictionaries
    carry ``path``, a detached ``source_snapshot`` and ``size_only``. The same
    single-witness candidate list is shared within one group to keep both the
    in-memory plan and per-file history linear in the selected file count.
    Missing evidence, all-selected groups, and groups with no remaining valid
    original retained file raise ``CleanupSafetyError`` before work starts.
    """
    if not isinstance(snapshots, dict):
        raise CleanupSafetyError('无法确认文件是否与上次比较时相同，请重新扫描后再清理。')
    try:
        selected = {normalize_path(path) for path in selected_paths}
    except (TypeError, ValueError, OSError) as error:
        raise CleanupSafetyError('找不到要清理的文件位置，请重新选择。') from error
    if not selected:
        return {}
    mapping = {}
    for group in groups:
        if not isinstance(group, dict) or not group.get('hash'):
            raise CleanupSafetyError('无法确认这组文件的比较结果，请重新扫描。')
        if str(group['hash']).startswith('partial:'):
            raise CleanupSafetyError('文件内容还没检查完整。请完成比较后再清理。')
        members = []
        seen = set()
        for member in group.get('files', ()):
            path, size = _scan_item(scan_results, member)
            key = normalize_path(path)
            if key in seen:
                raise CleanupSafetyError('这组文件中重复列出了同一个位置，请重新扫描。')
            seen.add(key)
            members.append((key, path, size))
        chosen = [item for item in members if item[0] in selected]
        if not chosen:
            continue
        if len(members) < 2:
            raise CleanupSafetyError('这组文件的比较结果不完整，请重新扫描后再清理。')
        retained = [item for item in members if item[0] not in selected]
        size_only = is_size_only_group(group)
        if not retained:
            note = '本组只比较了文件大小，未检查内容。' if size_only else ''
            raise CleanupSafetyError(note + '每组至少保留一个文件。请取消勾选要保留的文件，再继续清理。')
        original = {}
        for key, path, size in members:
            snapshot = _copy_snapshot(lookup_snapshot(snapshots, path))
            if snapshot['size'] != size:
                raise CleanupSafetyError('文件大小与上次比较时不一致，请重新扫描。')
            original[key] = snapshot
        candidates = None
        for key, path, _ in retained:
            try:
                _plain_file(path, original[key])
            except (ValueError, TypeError, OSError):
                continue
            candidates = [dict(path=path, source_snapshot=original[key], size_only=size_only)]
            break
        if not candidates:
            note = '本组只比较了文件大小，未检查内容。' if size_only else ''
            raise CleanupSafetyError(note + '计划保留的文件已找不到、已更改或无法读取。'
                                     '本组未执行，请重新扫描并选择要保留的文件。')
        for key, _, _ in chosen:
            if key in mapping:
                raise CleanupSafetyError('同一个文件被分到了多组，无法安全清理。请重新扫描。')
            mapping[key] = candidates
    if selected.difference(mapping):
        raise CleanupSafetyError('部分待清理文件已不在原比较结果中，请重新扫描后再清理。')
    return mapping


def validate_retained_candidates(mapping, selected_path):
    """Return one currently verified retained path, or fail closed.

    Call inside the worker's atomic read/write reservation immediately before
    deletion/moving and again before any permanent-delete fallback. A retained
    file must still match its original snapshot; replacements never become a
    new baseline. ``None`` intentionally has no compatibility meaning here.
    """
    if not isinstance(mapping, dict):
        raise CleanupSafetyError('无法确认这组中要保留的文件。本项未执行，请重新比较后再清理。')
    try:
        key = normalize_path(selected_path)
    except (ValueError, TypeError, OSError) as error:
        raise CleanupSafetyError('找不到要清理的文件位置。本项未执行，请重新选择。') from error
    candidates = mapping.get(key)
    if not isinstance(candidates, (tuple, list)) or not candidates:
        raise CleanupSafetyError('这组还没有选择要保留的文件。本项未执行，请至少保留一个文件。')
    reasons = []
    size_only = any(isinstance(row, dict) and row.get('size_only') for row in candidates)
    for candidate in candidates:
        try:
            if (not isinstance(candidate, dict) or not isinstance(candidate.get('path'), str)
                    or not os.path.isabs(candidate['path'])):
                raise CleanupSafetyError('无法确认要保留的文件，请重新扫描。')
            path = candidate['path']
            if normalize_path(path) == key:
                raise CleanupSafetyError('同一个文件不能既清理又保留，请重新选择。')
            expected = _copy_snapshot(candidate.get('source_snapshot'))
            _plain_file(path, expected)
            return path
        except (ValueError, TypeError, OSError) as error:
            reasons.append(str(error))
    note = '本组只比较了文件大小，未检查内容。' if size_only else ''
    detail = ('\n' + '\n'.join(reasons[:2])) if reasons else ''
    raise CleanupSafetyError(note + '计划保留的文件已找不到、已更改或无法读取。'
        '为避免清理掉最后一份原文件，本项未执行。请重新扫描并选择保留文件。' + detail)


def retained_read_paths(mapping):
    """List every retained path for the worker's atomic read reservation."""
    if not isinstance(mapping, dict):
        raise CleanupSafetyError('无法确认要保留的文件，请重新扫描。')
    paths = {}
    seen_lists = set()
    seen_spellings = set()
    for candidates in mapping.values():
        if not isinstance(candidates, (tuple, list)) or not candidates:
            raise CleanupSafetyError('无法确认要保留的文件，请重新扫描。')
        if id(candidates) in seen_lists:
            continue
        seen_lists.add(id(candidates))
        for candidate in candidates:
            if (not isinstance(candidate, dict) or not isinstance(candidate.get('path'), str)
                    or not os.path.isabs(candidate['path'])):
                raise CleanupSafetyError('无法确认要保留的文件，请重新扫描。')
            path = candidate['path']
            if path in seen_spellings:
                continue
            seen_spellings.add(path)
            try:
                paths.setdefault(normalize_path(path), path)
            except (OSError, ValueError, TypeError) as error:
                raise CleanupSafetyError('找不到要保留的文件位置，请重新扫描。') from error
    return list(paths.values())


def verify_retained_content(mapping, selected_path, hash_function, cancel_event=None):
    """Re-read both current files inside the worker's read/write reservation.

    Size-only is a scan shortcut, never authorization to remove a file.
    All groups, including retries from older releases, must contain two equal
    files immediately before cleanup, independent of scan-time hashes and caches.
    The supplied hash function must always read fresh bytes and accept the
    optional cancellation event as its second positional argument.
    """
    def check_cancelled():
        if cancel_event is not None and cancel_event.is_set():
            raise CleanupSafetyError('用户取消，尚未执行清理。')

    check_cancelled()
    retained_path = validate_retained_candidates(mapping, selected_path)
    candidates = mapping[normalize_path(selected_path)]
    candidate = next(row for row in candidates if row['path'] == retained_path)
    selected_before = snapshot_file(selected_path)
    paths = [selected_path, retained_path]
    large_paths = [path for path, size in (
        (selected_path, selected_before['size']),
        (retained_path, candidate['source_snapshot']['size']))
        if size >= LARGE_FILE_HASH_THRESHOLD]
    try:
        with StorageAwareHashExecutor(paths, large_paths) as executor:
            futures = [executor.submit(path, hash_function, path, cancel_event) for path in paths]
            # Cancellation also reaches jobs waiting for another window's budget.
            pending = set(futures)
            while pending:
                if cancel_event is not None and cancel_event.is_set():
                    executor.shutdown(wait=False, cancel_futures=True)
                    check_cancelled()
                _, pending = wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
            values = [future.result() for future in futures]
    except Exception as error:
        check_cancelled()
        raise CleanupSafetyError('未能重新检查文件内容。本项未执行，请重新扫描：' + str(error)) from error
    check_cancelled()
    require_snapshot(selected_path, selected_before)
    if validate_retained_candidates(mapping, selected_path) != retained_path:
        raise CleanupSafetyError('复核时保留文件已变化。本项未执行，请重新扫描。')
    if not all(values):
        raise CleanupSafetyError('无法重新检查待清理文件与保留文件的内容。本项未执行，请重新扫描。')
    if values[0] != values[1]:
        if candidate.get('size_only'):
            raise SuspectedDuplicateMismatch('大小相同，但与保留文件的内容不同。已跳过，原文件保留。')
        raise CleanupSafetyError('待清理文件与保留文件的内容已经不同。本项未执行，请重新扫描后再选择。')
    return retained_path
