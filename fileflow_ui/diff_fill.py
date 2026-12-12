"""Validate a comparison selection before passing it to missing-only copying.

Comparison classifications are evidence from a past scan, never permission to
overwrite a current target. This adapter binds that evidence to the selected
roots and to the source identity recorded by the comparison scan.
"""
import os

from fill import (
    FillSafetyError, validate_roots, validated_relative, _joined, _source_info,
    target_classification,
)
from operation_results import describe_file_error


_SNAPSHOT_KEYS = ('size', 'mtime_ns', 'ino', 'dev')


def _source_snapshot(entry, side):
    snapshot = entry.get('source_snapshot_' + side.lower())
    if not isinstance(snapshot, dict) or any(
        key not in snapshot or not isinstance(snapshot[key], int)
        or isinstance(snapshot[key], bool) for key in _SNAPSHOT_KEYS
    ):
        raise FillSafetyError('无法确认要复制的文件是否与上次扫描时相同，请重新比较。')
    if any(snapshot[key] < 0 for key in ('size', 'ino', 'dev')):
        raise FillSafetyError('无法确认要复制的文件是否与上次扫描时相同，请重新比较。')
    size_key = 'size_' + side.lower()
    if size_key in entry and (not isinstance(entry[size_key], int)
                             or isinstance(entry[size_key], bool)
                             or entry[size_key] != snapshot['size']):
        raise FillSafetyError('要复制的文件大小与比较结果不一致，请重新比较。')
    return {key: snapshot[key] for key in _SNAPSHOT_KEYS}


def _selected_indexes(entries, indexes):
    if indexes is None:
        return range(len(entries))
    selected = []
    seen = set()
    try:
        for index in indexes:
            if (not isinstance(index, int) or isinstance(index, bool)
                    or index < 0 or index >= len(entries)):
                raise FillSafetyError('选中的文件与当前比较结果不一致，请重新选择。')
            if index not in seen:
                selected.append(index)
                seen.add(index)
    except TypeError as error:
        raise FillSafetyError('无法读取选中的文件，请重新选择。') from error
    return selected


def build_diff_fill_records(entries, source_root, target_root, source_side,
                            indexes=None, *, cancelled=lambda: False):
    """Return safe ``FillCopyThread`` records for exactly one fill direction.

    ``source_side='A'`` accepts only ``status='仅A'`` and reads ``path_a`` /
    ``source_snapshot_a``. B uses the matching B fields. ``indexes`` contains
    original comparison-result indexes; None means all matching entries and an
    empty iterable means no files. Other classifications are always ignored.

    Invalid candidate data, changed sources and unsafe directory paths raise
    :class:`fill.FillSafetyError`. No record is returned on such an error and no
    directory or file is created. Each returned target is recomputed from the
    roots and relative path; any current existing target is still preserved by
    ``FillCopyThread`` rather than trusted as absent because of the old scan.
    """
    side = str(source_side).upper()
    if side not in ('A', 'B'):
        raise FillSafetyError('请先选择补齐方向：从 A 补到 B，或从 B 补到 A。')
    try:
        source, target = validate_roots(source_root, target_root)
    except (OSError, TypeError, ValueError) as error:
        if isinstance(error, FillSafetyError):
            raise
        raise FillSafetyError(describe_file_error(error) if isinstance(error, OSError)
                              else '无法使用选中的文件夹，请重新选择：' + str(error)) from error
    entries = list(entries)
    indexes = _selected_indexes(entries, indexes)
    records = []
    seen_paths = set()
    source_key = 'path_' + side.lower()
    opposite_key = 'path_' + ('b' if side == 'A' else 'a')
    for index in indexes:
        if cancelled():
            raise InterruptedError('已取消补齐检查。')
        entry = entries[index]
        if not isinstance(entry, dict):
            raise FillSafetyError('无法读取比较结果，请重新比较。')
        if entry.get('status') != '仅' + side:
            continue
        relative = str(entry.get('rel_path', ''))
        try:
            relative = validated_relative(relative)
            path, destination = _joined(source, relative), _joined(target, relative)
            supplied = entry.get(source_key)
            if (not isinstance(supplied, str) or not supplied or not os.path.isabs(supplied)
                    or os.path.normcase(os.path.abspath(supplied)) != os.path.normcase(path)):
                raise FillSafetyError('要复制的文件位置与比较结果不一致，请重新比较。')
            if entry.get(opposite_key):
                raise FillSafetyError('两边都已找到这个文件，不会补齐或覆盖。请重新比较。')
            snapshot = _source_snapshot(entry, side)
            _source_info(source, path, snapshot)
            # Existing leaf entries are retained. Parent links or non-directory
            # components are rejected before a plan can enter the copy worker.
            classification, reason = target_classification(target, relative, strict_parent=True)
            # Keep separately named files on Windows case-sensitive folders.
            # Both paths come from the same validated root and relative name;
            # a platform-wide normcase would silently discard one of them.
            key = path
            if key in seen_paths:
                continue
            seen_paths.add(key)
            records.append(dict(
                path=path, target=destination, relative_path=relative,
                size=snapshot['size'], source_snapshot=snapshot,
                classification=classification, reason=reason, selected=True,
                diff_index=index, source_side=side,
                source_root=source, target_root=target,
            ))
        except (OSError, TypeError, ValueError) as error:
            reason = describe_file_error(error) if isinstance(error, OSError) else str(error)
            raise FillSafetyError('无法补齐“' + relative + '”：' + reason) from error
    return records
