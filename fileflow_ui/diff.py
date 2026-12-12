"""
File Copy Tool - File Diff Compare
Compare files between two directories by relative path, skip identical files
"""
import os
import stat
import threading
import time
from typing import Optional
from concurrent.futures import wait, FIRST_COMPLETED

from PyQt6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QPushButton, QLineEdit, QLabel, QTableWidget, QTableWidgetItem,
    QHeaderView, QProgressBar, QFileDialog, QComboBox, QCheckBox,
    QMessageBox, QGroupBox, QAbstractItemView, QStatusBar, QMenu,
    QFrame, QSizePolicy, QDialog, QStyle, QStyleOptionViewItem, QStyledItemDelegate,
)
from PyQt6.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QBrush, QColor, QFont, QPainter

from utils import SIZE_UNITS, parse_size, format_size, format_count
from photo_preview import PHOTO_EXTENSIONS, attach_photo_previews
from task_center import track, remember_result
from operation_results import completion_text, open_destination
from dedup import compute_file_hash, DeleteThread, MoveThread
from recent_dirs import select_directory, remember_directory
from app_runtime import cancel_and_wait_for_threads
from disk_utils import LARGE_FILE_HASH_THRESHOLD, StorageAwareHashExecutor
from theme import make_header, icon, style_table, attach_empty_state, card
from operation_results import (
    describe_file_error, summarize_results, OperationResultsDialog,
)
from directory_widgets import DirectoryLineEdit
from fill import (
    FillSafetyError, FillCopyThread, FillPlanDialog, build_fill_plan, summarize_fill_plan, style_fill_button,
    validate_roots, validated_relative, _joined, _snapshot, _same_snapshot, target_classification, MISSING,
)
from diff_fill import build_diff_fill_records
from task_guard import reserve_paths

STATUS_ONLY_IN_A = "仅A"
STATUS_ONLY_IN_B = "仅B"
STATUS_CONTENT_DIFF = "不同"
STATUS_UNVERIFIED = "未能验证"
_STATUS_TEXT = {STATUS_ONLY_IN_A: '只在 A 中', STATUS_ONLY_IN_B: '只在 B 中',
                STATUS_CONTENT_DIFF: '两边不同', STATUS_UNVERIFIED: '无法确认'}
_STATUS_HINT = {
    STATUS_ONLY_IN_A: '在本次比较范围内，只在 A 中找到。补齐前会再次检查 B，已有文件会保留。',
    STATUS_ONLY_IN_B: '在本次比较范围内，只在 B 中找到。补齐前会再次检查 A，已有文件会保留。',
    STATUS_CONTENT_DIFF: '两边同一位置的文件大小或内容不同。补齐不会覆盖这些文件。',
    STATUS_UNVERIFIED: '这个文件未能完成检查。请查看原因，处理后重新比较。',
}

_FILTER_KEYS = ["全部", STATUS_ONLY_IN_A, STATUS_ONLY_IN_B, STATUS_CONTENT_DIFF,
                STATUS_UNVERIFIED]

_STATUS_COLORS = {
    STATUS_ONLY_IN_A: ("#087667", "#DFF4ED"),
    STATUS_ONLY_IN_B: ("#315FB8", "#E8F0FE"),
    STATUS_CONTENT_DIFF: ("#B04038", "#FDEBE9"),
    STATUS_UNVERIFIED: ("#925306", "#FFF2D9"),
}
_SIDE_COLORS = {'A': _STATUS_COLORS[STATUS_ONLY_IN_A], 'B': _STATUS_COLORS[STATUS_ONLY_IN_B]}

COL_CHECK = 0
COL_NAME = 1
COL_PATH = 2
COL_SIZE = 3
COL_STATUS = 4
COL_DIR_A = 5
COL_DIR_B = 6


class _ComparisonBadge(QStyledItemDelegate):
    """Paint only the visible badges, leaving row selection and tooltips to Qt."""
    def paint(self, painter, option, index):
        colors = _STATUS_COLORS.get(index.data(Qt.ItemDataRole.UserRole))
        if not colors or option.rect.width() < 78 or option.widget is None:
            super().paint(painter, option, index)
            return
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        text = opt.text
        opt.text = ''
        opt.widget.style().drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget)
        painter.save()
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            font = QFont(option.font)
            font.setPixelSize(12)
            font.setWeight(QFont.Weight.Medium)
            painter.setFont(font)
            badge = option.rect.adjusted(0, 0, 0, 0)
            badge.setWidth(min(option.rect.width() - 8, painter.fontMetrics().horizontalAdvance(text) + 18))
            badge.setHeight(min(24, option.rect.height() - 4))
            badge.moveCenter(option.rect.center())
            painter.setBrush(QColor(colors[1]))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(badge, 6, 6)
            painter.setPen(QColor(colors[0]))
            painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, text)
        finally:
            painter.restore()


def _parse_extensions(text: str) -> set[str]:
    exts = set()
    for part in text.replace(",", " ").replace(";", " ").split():
        ext = part.strip().lstrip(".").lower()
        if ext:
            exts.add(ext)
    return exts


def _match_ext(filepath: str, include: set[str], exclude: set[str]) -> bool:
    if not include and not exclude:
        return True
    ext = os.path.splitext(filepath)[1].lstrip(".").lower()
    if exclude and ext in exclude:
        return False
    if include and ext not in include:
        return False
    return True


class _RelativePathLookup:
    """Observe real name lookup, including per-directory case sensitivity.

    A folded string is only a candidate. Directory listings distinguish real
    different names (even hardlinks); native lookup must also resolve each
    alternate spelling to the original entry. No platform-wide lowercasing is
    allowed to merge files on a case-sensitive directory or volume.
    """
    def __init__(self):
        self._names = {}

    def equivalent(self, root, original, alternate):
        left, right = original.split(os.sep), alternate.split(os.sep)
        if len(left) != len(right):
            return False
        parent = root
        try:
            for actual, alias in zip(left, right):
                if actual != alias:
                    if parent not in self._names:
                        with os.scandir(parent) as entries:
                            self._names[parent] = {entry.name for entry in entries}
                    if alias in self._names[parent]:
                        return False  # A real, separately named directory entry.
                    info = os.lstat(os.path.join(parent, actual))
                    other = os.lstat(os.path.join(parent, alias))
                    if (not info.st_ino or (info.st_dev, info.st_ino) !=
                            (other.st_dev, other.st_ino) or
                            stat.S_ISLNK(other.st_mode) or
                            getattr(other, 'st_file_attributes', 0) & 0x400):
                        return False
                parent = os.path.join(parent, actual)
            return True
        except OSError:
            return False


def _relative_inventory_pairs(files_a, files_b, root_a, root_b, cancelled):
    map_a = {os.path.relpath(path, root_a): (path, size) for path, size in files_a}
    map_b = {os.path.relpath(path, root_b): (path, size) for path, size in files_b}
    unmatched_a, unmatched_b = {}, {}
    for relative in map_a.keys() - map_b.keys():
        unmatched_a.setdefault(relative.upper(), []).append(relative)
    for relative in map_b.keys() - map_a.keys():
        unmatched_b.setdefault(relative.upper(), []).append(relative)
    aliases, consumed = {}, set()
    lookup = _RelativePathLookup()
    for folded, candidates_a in unmatched_a.items():
        if cancelled():
            break
        candidates_b = unmatched_b.get(folded, ())
        # Ambiguous groups must never collapse two case-distinct files.
        if len(candidates_a) != 1 or len(candidates_b) != 1:
            continue
        left, right = candidates_a[0], candidates_b[0]
        if (lookup.equivalent(root_a, left, right) and
                lookup.equivalent(root_b, right, left)):
            aliases[left] = right
            consumed.add(right)
    pairs = [(rel, value, map_b.get(aliases.get(rel, rel), ('', 0)))
             for rel, value in map_a.items()]
    pairs.extend((rel, ('', 0), value) for rel, value in map_b.items()
                 if rel not in map_a and rel not in consumed)
    return pairs


def _inspect_fill_result(roots, result):
    """Recheck successful/skipped copies without touching any GUI state."""
    if result.get('status') not in ('成功', '跳过'):
        return None
    try:
        relative = validated_relative(result.get('relative_path', ''))
        source, target = _joined(roots[0], relative), _joined(roots[1], relative)
    except (OSError, FillSafetyError):
        return None
    info, source_current = None, False
    try:
        info = os.lstat(target)
    except OSError:
        pass
    regular = bool(info and stat.S_ISREG(info.st_mode) and
                   not (getattr(info, 'st_file_attributes', 0) & 0x400))
    try:
        source_current = bool(_same_snapshot(result.get('source_snapshot'), os.lstat(source)))
    except OSError:
        pass
    return dict(relative=relative, target=target, info=info, regular=regular,
                source_current=source_current,
                target_current=bool(regular and _same_snapshot(result.get('target_snapshot'), info)))


class _FillPrepareThread(QThread):
    def __init__(self, roots, rows, side, indexes=None):
        super().__init__()
        self.roots, self.rows, self.side = roots, rows, side
        self.indexes = indexes
        self.cancelled = threading.Event()
        self.plan = None
        self.message = ''

    def cancel(self):
        self.cancelled.set()

    def run(self):
        try:
            with reserve_paths(read_paths=self.roots, owner='文件夹比较与补齐', operation='准备补齐清单'):
                if self.indexes is None:
                    self.plan = build_fill_plan(*self.roots, self.rows, cancelled=self.cancelled.is_set)
                else:
                    records = build_diff_fill_records(self.rows, *self.roots, self.side,
                        indexes=self.indexes, cancelled=self.cancelled.is_set)
                    if not self.cancelled.is_set():
                        self.plan = summarize_fill_plan(self.roots[1], records)
        except Exception as error:
            self.message = str(error)


class _FillResultCheckThread(QThread):
    completed = pyqtSignal(list)

    def __init__(self, roots, records, parent=None, copy_worker=None):
        super().__init__(parent)
        self.roots, self.records = roots, records
        self.copy_worker = copy_worker
        self.cancelled = False
        self.failure_message = ''

    def cancel(self):
        self.cancelled = True

    def run(self):
        checks = []
        try:
            # Copy completion is emitted just before its write reservation is
            # released. Wait here, never in the GUI, before taking a read lease.
            if self.copy_worker is not None:
                self.copy_worker.wait()
            with reserve_paths(read_paths=self.roots, owner='文件夹比较与补齐', operation='检查补齐结果'):
                for result in self.records:
                    if self.cancelled:
                        break
                    checks.append(_inspect_fill_result(self.roots, result))
        except Exception as error:
            self.failure_message = describe_file_error(error)
        finally:
            self.completed.emit(checks)


class DiffScanThread(QThread):
    finished = pyqtSignal(list, list)
    progress = pyqtSignal(str)
    count_progress = pyqtSignal(int, int)
    error = pyqtSignal(str)
    MAX_FILES = 200000

    def __init__(self, dir_a, dir_b, min_bytes, max_bytes,
                 ext_include=None, ext_exclude=None, planned_missing_sides=None):
        super().__init__()
        self.dir_a = dir_a
        self.dir_b = dir_b
        self.min_bytes = min_bytes
        self.max_bytes = max_bytes
        self.ext_include = ext_include or set()
        self.ext_exclude = ext_exclude or set()
        self._cancelled = False
        self.failures = []
        self.limited_sides = set()
        self.incomplete_sides = set()
        self.failure_message = ""
        self.file_snapshots = {}
        self.planned_missing_sides = set(planned_missing_sides or ())

    @property
    def cancelled(self):
        return self._cancelled

    def cancel(self):
        self._cancelled = True

    def _scan_failure(self, path, label, error):
        self.incomplete_sides.add(label)
        self.failures.append(dict(path=path, side=label,
                                  reason=describe_file_error(error)))

    def _scan_dir(self, directory, label):
        results = []
        total_seen = 0
        def on_error(error):
            self._scan_failure(getattr(error, "filename", None) or directory,
                               label, error)
        try:
            if not os.path.isdir(directory):
                if label in self.planned_missing_sides and not os.path.lexists(directory):
                    return []
                raise FileNotFoundError(directory)
            for root, dirs, files in os.walk(directory, onerror=on_error):
                if self._cancelled:
                    self.incomplete_sides.add(label)
                    break
                accepted_dirs = []
                for dirname in dirs:
                    if dirname.casefold() in ('system volume information', '$recycle.bin'):
                        continue
                    try:
                        info = os.lstat(os.path.join(root, dirname))
                        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                            continue
                    except OSError as error:
                        self._scan_failure(os.path.join(root, dirname), label, error)
                        continue
                    accepted_dirs.append(dirname)
                dirs[:] = accepted_dirs
                for filename in files:
                    if self._cancelled:
                        self.incomplete_sides.add(label)
                        break
                    total_seen += 1
                    path = os.path.join(root, filename)
                    if not _match_ext(path, self.ext_include, self.ext_exclude):
                        continue
                    try:
                        size = os.path.getsize(path)
                        info = os.lstat(path)
                        if (not stat.S_ISREG(info.st_mode) or
                                getattr(info, 'st_file_attributes', 0) & 0x400):
                            continue
                        size = info.st_size
                    except OSError as error:
                        self._scan_failure(path, label, error)
                        continue
                    if self.min_bytes <= size <= self.max_bytes:
                        if len(results) >= self.MAX_FILES:
                            self.limited_sides.add(label)
                            self.incomplete_sides.add(label)
                            return results
                        results.append((path, size))
                        self.file_snapshots[path] = _snapshot(info)
                    if total_seen % 1000 == 0:
                        self.count_progress.emit(len(results), self.MAX_FILES)
        except OSError as error:
            self._scan_failure(directory, label, error)
        results.sort(key=lambda item: item[1], reverse=True)
        return results

    def run(self):
        files_a, files_b = [], []
        reservation = None
        try:
            reservation = reserve_paths(read_paths=[self.dir_a, self.dir_b], owner='文件夹比较与补齐', operation='扫描文件夹')
            self.progress.emit("正在扫描文件夹 A…")
            files_a = self._scan_dir(self.dir_a, "A")
            if not self._cancelled:
                self.progress.emit("正在扫描文件夹 B…")
                files_b = self._scan_dir(self.dir_b, "B")
            else:
                self.incomplete_sides.add("B")
        except Exception as error:
            self.failure_message = describe_file_error(error)
            self.incomplete_sides.update(("A", "B"))
            self.error.emit(self.failure_message)
        finally:
            if reservation:
                reservation.release()
            # Always release the busy UI, including cancellation and read errors.
            self.finished.emit(files_a, files_b)


class DiffCompareThread(QThread):
    progress = pyqtSignal(int, int)
    status = pyqtSignal(str)
    finished = pyqtSignal()
    error = pyqtSignal(str)
    MAX_CLASSIFY = 100000

    def __init__(self, files_a, files_b, dir_a, dir_b, skip_hash=False,
                 incomplete_sides=None, scan_failures=None, file_snapshots=None, size_filtered=False):
        super().__init__()
        self.files_a = files_a
        self.files_b = files_b
        self.dir_a = dir_a
        self.dir_b = dir_b
        self.skip_hash = skip_hash
        self.incomplete_sides = set(incomplete_sides or ())
        self.scan_failures = list(scan_failures or ())
        self._cancelled = False
        self._result = []
        self.limited = False
        self.classified_count = 0
        self.total_paths = 0
        self.equal_count = 0
        self.failure_message = ""
        self._cancel_event = threading.Event()
        self.file_snapshots = dict(file_snapshots or {})
        self.size_filtered = size_filtered

    @property
    def cancelled(self):
        return self._cancelled

    def cancel(self):
        self._cancelled = True
        self._cancel_event.set()

    @staticmethod
    def _entry(rel, path_a="", size_a=0, path_b="", size_b=0,
               status=STATUS_UNVERIFIED, reason=""):
        return dict(rel_path=rel, filename=os.path.basename(rel), status=status,
                    path_a=path_a, size_a=size_a, path_b=path_b, size_b=size_b,
                    reason=reason)

    def _hash_checked(self, path, scanned_size):
        try:
            before = os.stat(path)
            if before.st_size != scanned_size:
                return "", "文件大小已更改，请重新比较。"
            value = compute_file_hash(path, self._cancel_event)
            after = os.stat(path)
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                return "", "文件在检查时发生更改，请重新比较。"
            if not value:
                return "", ("检查已取消" if self._cancelled else
                            "未能完成内容检查，文件可能无法读取或已被跳过。请处理后重新比较。")
            return value, ""
        except Exception as error:
            return "", describe_file_error(error)

    def run(self):
        entries, pending = [], []
        reservation = None
        try:
            reservation = reserve_paths(read_paths=[self.dir_a, self.dir_b], owner='文件夹比较与补齐', operation='比较文件内容')
            pairs = _relative_inventory_pairs(self.files_a, self.files_b,
                self.dir_a, self.dir_b, lambda: self._cancelled)
            # Match the complete inventories before applying a relative-path limit.
            # A truncated A loop must never turn a known B match into "only B".
            self.total_paths = len(pairs)
            self.limited = self.total_paths > self.MAX_CLASSIFY
            for rel, (pa, sa), (pb, sb) in pairs[:self.MAX_CLASSIFY]:
                if self._cancelled:
                    break
                self.classified_count += 1
                if pa and pb:
                    if sa != sb:
                        entries.append(self._entry(rel, pa, sa, pb, sb,
                                                   STATUS_CONTENT_DIFF,
                                                   "两边同一位置的文件大小不同。补齐不会覆盖。"))
                    elif self.skip_hash:
                        self.equal_count += 1
                    else:
                        pending.append((rel, pa, sa, pb, sb))
                else:
                    absent_side = "B" if pa else "A"
                    if absent_side in self.incomplete_sides:
                        state, reason = STATUS_UNVERIFIED, (
                            f"文件夹 {absent_side} 尚未扫描完整，无法确认是否缺少这个文件。请重新比较。")
                    else:
                        state = STATUS_ONLY_IN_A if pa else STATUS_ONLY_IN_B
                        reason = ""
                        if self.size_filtered:
                            other_root = self.dir_b if pa else self.dir_a
                            availability, detail = target_classification(other_root, rel)
                            if availability != MISSING:
                                state = STATUS_UNVERIFIED
                                reason = (f"{absent_side} 侧同一位置未能确认缺失，可能超出大小范围或在扫描后发生变化。"
                                          + detail)
                    entries.append(self._entry(rel, pa, sa, pb, sb, state, reason))
                if self.classified_count % 1000 == 0:
                    self.progress.emit(int(self.classified_count / max(1, self.total_paths) * 40), 100)

            hash_results = {}
            if pending and not self._cancelled:
                hash_paths = [p for _, pa, _, pb, _ in pending for p in (pa, pb)]
                large_paths = [p for _, pa, sa, pb, sb in pending
                               for p, size in ((pa, sa), (pb, sb))
                               if size >= LARGE_FILE_HASH_THRESHOLD]
                with StorageAwareHashExecutor(hash_paths, large_paths) as executor:
                    description = executor.description
                    futures = {}
                    for rel, pa, sa, pb, sb in pending:
                        if self._cancelled:
                            break
                        for side, path, size in (("A", pa, sa), ("B", pb, sb)):
                            futures[executor.submit(path, self._hash_checked, path, size)] = (side, rel)
                    waiting = set(futures)
                    done_count = 0
                    while waiting:
                        if self._cancelled:
                            self._cancel_event.set()
                            for future in waiting:
                                future.cancel()
                            break
                        done, waiting = wait(waiting, timeout=0.2, return_when=FIRST_COMPLETED)
                        for future in done:
                            side, rel = futures[future]
                            try:
                                value, reason = future.result()
                            except Exception as error:
                                value, reason = "", describe_file_error(error)
                            hash_results[(rel, side)] = (value, reason)
                            done_count += 1
                        if done:
                            self.progress.emit(40 + int(done_count / len(futures) * 60), 100)
                            self.status.emit(f"正在比较文件内容：{done_count}/{len(futures)}")
            for rel, pa, sa, pb, sb in pending:
                ha, ea = hash_results.get((rel, "A"), ("", "内容检查未完成"))
                hb, eb = hash_results.get((rel, "B"), ("", "内容检查未完成"))
                if not ha or not hb:
                    reasons = []
                    if not ha: reasons.append("A：" + ea)
                    if not hb: reasons.append("B：" + eb)
                    entries.append(self._entry(rel, pa, sa, pb, sb,
                                               STATUS_UNVERIFIED, "；".join(reasons)))
                elif ha != hb:
                    entries.append(self._entry(rel, pa, sa, pb, sb,
                                               STATUS_CONTENT_DIFF, "两边同一位置的文件内容不同。补齐不会覆盖。"))
                else:
                    self.equal_count += 1
            # A scan read failure is visible and never silently counted as equal.
            for failure in self.scan_failures:
                side, path = failure["side"], failure["path"]
                rel = os.path.relpath(path, self.dir_a if side == "A" else self.dir_b)
                existing = next((entry for entry in entries if entry["rel_path"] == rel), None)
                if existing:
                    existing["status"] = STATUS_UNVERIFIED
                    existing["reason"] = failure["reason"]
                    existing["scan_failure"] = True
                else:
                    entry = self._entry(rel,
                        path_a=path if side == "A" else "",
                        path_b=path if side == "B" else "",
                        reason=failure["reason"])
                    entry["scan_failure"] = True
                    entries.append(entry)
            if not self._cancelled:
                self.progress.emit(100, 100)
        except Exception as error:
            self.failure_message = describe_file_error(error)
            known = {entry["rel_path"] for entry in entries}
            for rel, pa, sa, pb, sb in pending:
                if rel not in known:
                    entries.append(self._entry(rel, pa, sa, pb, sb,
                                               STATUS_UNVERIFIED,
                                               "内容检查未完成：" + self.failure_message))
            self.error.emit(self.failure_message)
        finally:
            if reservation:
                reservation.release()
            for entry in entries:
                for side in ('a', 'b'):
                    snapshot = self.file_snapshots.get(entry['path_' + side])
                    if snapshot:
                        entry['source_snapshot_' + side] = dict(snapshot)
            self._result = entries
            self.finished.emit()


class DiffWindow(QMainWindow):
    history_requested = pyqtSignal(str)
    MAX_DISPLAY = 20000
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("FileFlow · 文件夹比较与补齐")
        track(self, '比较与补齐')
        self.setMinimumSize(900, 700)
        self.resize(1180, 860)

        self.dir_a = ""
        self.dir_b = ""
        self.scan_results_a = []
        self.scan_results_b = []
        self.diff_entries = []
        self.scan_thread = None
        self.compare_thread = None
        self.delete_thread = None
        self.move_thread = None
        self.fill_thread = None
        self.fill_prepare_thread = None
        self.fill_check_thread = None
        self._scan_busy = False
        self._results_valid = False
        self._comparison_signature = None
        self._active_scan_signature = None
        self._scan_snapshots = {}
        self._suspend_invalidation = False
        self._last_fill_results = []
        self._fill_history_id = ''
        self._fill_history_error = ''
        self._last_fill_roots = None
        self._last_fill_side = 'A'
        self._fill_parent_id = None
        self._fill_applied = set()
        self.current_filter = "全部"
        self._scan_scope = {}
        self._compare_scope = {}
        self._last_results = []
        self._live_record_map = {}
        self._last_operation = ""
        self._last_cancelled = False
        self._operation_files = []
        self._operation_dest = ""
        self._operation_busy = False
        self._retired_threads = []
        self._removed_paths = set()
        self._success_refresh_pending = False
        # diff_entries 索引 → 已选文件侧（"A" / "B"）。
        # 行复选框仅表示该行是否有选中项，实际操作精确到侧。
        self._selected_sides: dict[int, set[str]] = {}

        self._build_ui()
        self._connect_signals()

    def _build_ui(self):
        cw = QWidget()
        self.setCentralWidget(cw)
        ml = QVBoxLayout(cw)
        ml.setSpacing(10)
        ml.setContentsMargins(22, 18, 22, 14)

        def panel():
            frame, layout = card('')
            layout.setContentsMargins(16, 12, 16, 12)
            layout.setSpacing(8)
            return frame, layout

        def label(text, muted=False):
            item = QLabel(text)
            item.setObjectName('muted' if muted else 'sectionTitle')
            return item

        ml.addWidget(make_header('文件整理', '比较与补齐',
            '比较两个文件夹，按原有目录结构补齐缺少的文件。已有内容会保留。'))

        setup, setup_layout = panel()
        directories = QHBoxLayout()
        directories.setSpacing(16)
        for side in ('a', 'b'):
            accent, background = _SIDE_COLORS[side.upper()]
            if side == 'b':
                divider = QFrame()
                divider.setFixedWidth(1)
                divider.setStyleSheet('background:#E1E9F0;')
                directories.addWidget(divider)
            layout = QVBoxLayout()
            layout.setSpacing(7)
            title = QHBoxLayout()
            title.setSpacing(8)
            mark = QLabel(side.upper())
            mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
            mark.setFixedSize(24, 24)
            mark.setStyleSheet(f'background:{background}; color:{accent}; font-size:14px; '
                               'font-weight:700; border-radius:7px;')
            title.addWidget(mark)
            title.addWidget(label('文件夹'))
            title.addStretch()
            count = label('', True)
            setattr(self, 'dir_' + side + '_label', count)
            title.addWidget(count)
            layout.addLayout(title)
            row = QHBoxLayout()
            edit = DirectoryLineEdit()
            edit.setPlaceholderText('拖入文件夹或输入文件夹位置…')
            edit.setAccessibleName('文件夹 ' + side.upper())
            edit.setStyleSheet('QLineEdit:focus { border-color:' + accent + '; }')
            edit.setProperty('directoryDropLabel', '文件夹 ' + side.upper())
            edit.directory_dropped.connect(lambda path, s=side.upper(): self._drop_directory(s, path))
            edit.drop_rejected.connect(lambda text: self.status_bar.showMessage(text))
            setattr(self, 'dir_' + side + '_edit', edit)
            row.addWidget(edit, 1)
            button = QPushButton('选择')
            button.setIcon(icon('folder', accent, 16))
            button.setAccessibleName('选择文件夹 ' + side.upper())
            button.setMinimumWidth(78)
            setattr(self, 'browse_' + side + '_btn', button)
            row.addWidget(button)
            layout.addLayout(row)
            directories.addLayout(layout, 1)
        setup_layout.addLayout(directories)

        scan_row = QHBoxLayout()
        scan_row.setSpacing(10)
        self.advanced_btn = QPushButton('比较条件')
        self.advanced_btn.setCheckable(True)
        self.advanced_btn.setIcon(icon('sliders', '#586D82', 16))
        scan_row.addWidget(self.advanced_btn)
        self.scope_label = label('默认比较全部普通文件，系统文件夹和链接除外。', True)
        self.scope_label.setToolTip('比较所有普通文件，包括名称以点开头的文件夹。系统卷、回收站、特殊文件，以及指向其他位置的文件链接或文件夹联接不会参与扫描。普通 .lnk 快捷方式文件仍会参与。')
        self.scope_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.scope_label.setWordWrap(True)
        scan_row.addWidget(self.scope_label, 1)
        self.scan_btn = QPushButton('开始比较')
        self.scan_btn.setIcon(icon('diff', '#FFFFFF'))
        self.scan_btn.setProperty('role', 'primary')
        self.scan_btn.setMinimumWidth(132)
        scan_row.addWidget(self.scan_btn)
        setup_layout.addLayout(scan_row)
        self.advanced_panel = QWidget()
        advanced = QVBoxLayout(self.advanced_panel)
        advanced.setContentsMargins(0, 0, 0, 0)
        advanced.setSpacing(6)
        self.advanced_panel.hide()
        sizes = QHBoxLayout()
        sizes.setSpacing(6)
        for key, title, placeholder, unit in (('min', '最小大小', '0', 'MB'), ('max', '最大大小', '不限', 'GB')):
            caption = label(title, True)
            caption.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
            sizes.addWidget(caption)
            value = QLineEdit()
            value.setPlaceholderText(placeholder)
            value.setAccessibleName(title)
            setattr(self, key + '_spin', value)
            sizes.addWidget(value, 1)
            units = QComboBox()
            units.addItems(SIZE_UNITS)
            units.setCurrentText(unit)
            units.setAccessibleName(title + '单位')
            units.setFixedWidth(82)
            setattr(self, key + '_unit', units)
            sizes.addWidget(units)
            sizes.addSpacing(8)
        self.skip_hash_cb = QCheckBox('快速比较，不检查内容')
        self.skip_hash_cb.setToolTip('只比较文件在文件夹中的位置和大小。即使这两项相同，也不能确认文件内容相同。')
        sizes.addWidget(self.skip_hash_cb)
        advanced.addLayout(sizes)
        extensions = QHBoxLayout()
        extensions.addWidget(label('包含类型', True))
        self.ext_include_edit = QLineEdit()
        self.ext_include_edit.setPlaceholderText('留空包含全部，如 jpg,png')
        extensions.addWidget(self.ext_include_edit, 1)
        extensions.addWidget(label('排除类型', True))
        self.ext_exclude_edit = QLineEdit()
        self.ext_exclude_edit.setPlaceholderText('默认不排除，如 tmp,db')
        extensions.addWidget(self.ext_exclude_edit, 1)
        advanced.addLayout(extensions)
        setup_layout.addWidget(self.advanced_panel)
        ml.addWidget(setup)
        self.status_label = QLabel('')
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setStyleSheet('color:#087667;font-size:12px;')
        self.status_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.status_label.hide()
        scan_row.addWidget(self.status_label, 1)
        self.progress_bar = QProgressBar()
        self.progress_bar.setMaximumWidth(260)
        self.progress_bar.hide()
        scan_row.addWidget(self.progress_bar, 1)
        self.cancel_btn = QPushButton('取消任务')
        self.cancel_btn.setProperty('role', 'danger')
        self.cancel_btn.hide()
        scan_row.addWidget(self.cancel_btn)

        results, layout = panel()
        layout.setSpacing(7)
        summary = QHBoxLayout()
        summary.setSpacing(9)
        summary.addWidget(label('差异清单'))
        self.summary_label = label('尚未比较', True)
        self.summary_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.summary_label.setWordWrap(True)
        summary.addWidget(self.summary_label, 1)
        tabs = QFrame()
        tabs.setObjectName('comparisonFilters')
        tabs.setStyleSheet('QFrame#comparisonFilters {background:#F0F4F8; border-radius:8px;}')
        segments = QHBoxLayout(tabs)
        segments.setContentsMargins(3, 3, 3, 3)
        segments.setSpacing(2)
        for key in _FILTER_KEYS:
            text = _STATUS_TEXT.get(key, '全部')
            button = QPushButton(text)
            button.setCheckable(True)
            button.setChecked(key == '全部')
            button.setEnabled(False)
            color = _STATUS_COLORS.get(key, ('#087667',))[0]
            button.setStyleSheet(
                'QPushButton { background:transparent; color:#53697E; border:1px solid transparent; '
                'padding:3px 9px; min-height:18px; font-size:12px; border-radius:6px; }'
                'QPushButton:hover { background:#F9FBFD; }'
                'QPushButton:disabled { color:#8293A4; }'
                'QPushButton:checked { background:white; border-color:#D9E4EC; font-weight:600; '
                f'color:{color}; }}'
                'QPushButton:focus { border-color:#60A79F; }')
            button.setToolTip(_STATUS_HINT.get(key, '查看本次比较范围内的全部结果。'))
            setattr(self, f'filter_{key.lower()}_btn', button)
            segments.addWidget(button)
        summary.addWidget(tabs)
        layout.addLayout(summary)
        filters = QHBoxLayout()
        filters.setSpacing(9)
        self.folder_combo = QComboBox()
        self.folder_combo.setMinimumWidth(140)
        self.folder_combo.setMaximumWidth(220)
        self.folder_combo.setPlaceholderText('全部文件夹')
        self.folder_combo.setEnabled(False)
        self.folder_combo.currentIndexChanged.connect(self._apply_filters)
        filters.addWidget(self.folder_combo)
        self.name_filter_edit = QLineEdit()
        self.name_filter_edit.setPlaceholderText('搜索文件名或所在文件夹…')
        self.name_filter_edit.addAction(icon('search', '#668096', 16), QLineEdit.ActionPosition.LeadingPosition)
        self.name_filter_edit.setClearButtonEnabled(True)
        self.name_filter_edit.textChanged.connect(self._apply_filters)
        filters.addWidget(self.name_filter_edit, 1)
        self.type_filter_combo = QComboBox()
        self.type_filter_combo.addItems(['全部类型', '图片', '视频', '音频', '文档'])
        self.type_filter_combo.currentTextChanged.connect(self._apply_filters)
        filters.addWidget(self.type_filter_combo)
        self.selected_only_cb = QCheckBox('仅看已勾选')
        self.selected_only_cb.toggled.connect(self._apply_filters)
        filters.addWidget(self.selected_only_cb)
        layout.addLayout(filters)
        selection = QHBoxLayout()
        selection.setSpacing(3)
        for key, text in [('select_only', '仅选当前列表'), ('select_all', '追加勾选'),
                          ('deselect_all', '取消全部勾选'), ('select_a', '只选列表 A 侧'), ('select_b', '只选列表 B 侧')]:
            if key == 'select_a':
                rule = QFrame()
                rule.setFixedSize(1, 15)
                rule.setStyleSheet('background:#D5E0E9;')
                selection.addWidget(rule)
            button = QPushButton(text)
            color = {'select_a': _SIDE_COLORS['A'][0], 'select_b': _SIDE_COLORS['B'][0]}.get(key, '#415C73')
            button.setStyleSheet(
                'QPushButton { padding:3px 7px; min-height:18px; border:1px solid transparent; '
                f'background:transparent; font-size:12px; color:{color}; }}'
                'QPushButton:hover {background:#EEF4F8;} QPushButton:disabled {color:#8C9BAC;}'
                'QPushButton:focus {border-color:#60A79F;}')
            button.setEnabled(False)
            setattr(self, key + '_btn', button)
            selection.addWidget(button)
        self.select_only_btn.setToolTip('取消之前的勾选，仅勾选当前显示的可处理文件。无法确认的文件不会自动勾选。')
        self.select_all_btn.setToolTip('追加勾选当前显示的文件，保留筛选隐藏文件的勾选。无法确认的文件不会自动勾选。')
        self.deselect_all_btn.setToolTip('取消全部文件的勾选，包含被当前筛选隐藏的文件。')
        self.select_a_btn.setToolTip('对当前列表中显示的文件，只勾选 A 一边；不改变筛选隐藏文件的勾选状态。')
        self.select_b_btn.setToolTip('对当前列表中显示的文件，只勾选 B 一边；不改变筛选隐藏文件的勾选状态。')
        self.selection_label = label('勾选后仅补齐已选文件', True)
        self.selection_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.selection_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        selection.addWidget(self.selection_label, 1)
        layout.addLayout(selection)
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(['勾选', '文件名', '相对路径', '大小', '比较结果', 'A 中的位置', 'B 中的位置'])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        style_table(self.table)
        self.table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.table.setItemDelegateForColumn(COL_STATUS, _ComparisonBadge(self.table))
        attach_photo_previews(self.table, COL_NAME, lambda row: self.diff_entries[
            self.table.item(row, COL_NAME).data(Qt.ItemDataRole.UserRole)],
            side_columns=(COL_DIR_A, COL_DIR_B))
        # Only the relative path absorbs extra width. Stretching the last column
        # as well can create a horizontal scrollbar when the last pixel rounds up.
        self.table.horizontalHeader().setStretchLastSection(False)
        for column, width in [(COL_CHECK, 52), (COL_NAME, 148), (COL_SIZE, 94), (COL_STATUS, 92),
                              (COL_DIR_A, 142), (COL_DIR_B, 142)]:
            self.table.setColumnWidth(column, width)
        self.table.horizontalHeader().setSectionResizeMode(COL_CHECK, QHeaderView.ResizeMode.Fixed)
        self.table.horizontalHeader().setSectionResizeMode(COL_PATH, QHeaderView.ResizeMode.Stretch)
        self.table.setMinimumHeight(100)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._on_context_menu)
        self.table.doubleClicked.connect(self._on_double_click)
        self.table.itemChanged.connect(self._on_item_changed)
        layout.addWidget(self.table, 1)
        self.table_empty_state = attach_empty_state(self.table, '等待比较', '选择文件夹 A 和 B，点击「开始比较」查看差异。', 'diff')
        ml.addWidget(results, 1)

        actions, action_layout = panel()
        action_layout.setSpacing(6)
        fill_row = QHBoxLayout()
        fill_row.setSpacing(10)
        fill_row.addWidget(label('补齐范围'))
        self.fill_scope_combo = QComboBox()
        self.fill_scope_combo.addItems(['全部筛选结果（只在一边的文件）', '仅补齐已勾选文件'])
        self.fill_scope_combo.setToolTip('勾选后自动改为仅补齐已勾选文件。需要补齐所有匹配项时，可手动切回全部筛选结果。')
        self.fill_scope_combo.currentIndexChanged.connect(self._update_fill_actions)
        fill_row.addWidget(self.fill_scope_combo, 1)
        self.fill_a_to_b_btn = QPushButton('从 A 补到 B')
        self.fill_b_to_a_btn = QPushButton('从 B 补到 A')
        for button, side in [(self.fill_a_to_b_btn, 'A'), (self.fill_b_to_a_btn, 'B')]:
            style_fill_button(button, side)
            button.setEnabled(False)
            button.setMinimumWidth(158)
            button.clicked.connect(lambda checked=False, s=side: self._start_fill(s))
            fill_row.addWidget(button)
        action_layout.addLayout(fill_row)
        tools = QHBoxLayout()
        tools.setSpacing(3)
        self.fill_summary = label('只复制缺少的文件，原文件不变，已有内容不覆盖', True)
        self.fill_summary.setWordWrap(True)
        self.fill_summary.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        tools.addWidget(self.fill_summary, 1)
        self.fill_open_btn = QPushButton('打开保存位置')
        self.fill_open_btn.clicked.connect(lambda: open_destination(self, self._last_fill_roots[1]))
        self.fill_open_btn.hide()
        self.fill_results_btn = QPushButton('补齐结果')
        self.fill_results_btn.clicked.connect(self._show_fill_results)
        self.fill_retry_btn = QPushButton('重试失败')
        self.fill_retry_btn.clicked.connect(self._retry_fill_failed)
        self.fill_history_btn = QPushButton('查看历史')
        self.fill_history_btn.clicked.connect(lambda: self.history_requested.emit(self._fill_history_id))
        for button in [self.fill_open_btn, self.fill_results_btn, self.fill_retry_btn, self.fill_history_btn]:
            button.setProperty('role', 'ghost')
            button.setStyleSheet('padding: 3px 8px; min-height:18px; font-size:12px;')
            if button != self.fill_open_btn:
                button.setEnabled(False)
            tools.addWidget(button)
        self.cleanup_btn = QPushButton('移动 / 删除…')
        self.cleanup_btn.setStyleSheet('padding: 3px 9px; min-height:18px; font-size:12px;')
        self.cleanup_btn.setCheckable(True)
        tools.addWidget(self.cleanup_btn)
        action_layout.addLayout(tools)
        self.cleanup_panel = QWidget()
        cleanup = QVBoxLayout(self.cleanup_panel)
        cleanup.setContentsMargins(0, 0, 0, 0)
        cleanup.setSpacing(6)
        cleanup_tools = QHBoxLayout()
        cleanup_tools.addWidget(label('仅处理勾选的文件，操作前确认完整清单', True), 1)
        self.results_btn = QPushButton('上次清理结果')
        self.results_btn.setEnabled(False)
        self.results_btn.clicked.connect(self._show_last_results)
        cleanup_tools.addWidget(self.results_btn)
        cleanup.addLayout(cleanup_tools)
        move = QHBoxLayout()
        self.move_dest_edit = DirectoryLineEdit()
        self.move_dest_edit.setReadOnly(True)
        self.move_dest_edit.setPlaceholderText('选择文件要移到哪个文件夹…')
        self.move_dest_edit.directory_dropped.connect(self._drop_move_dest)
        self.move_dest_edit.drop_rejected.connect(lambda text: self.status_bar.showMessage(text))
        move.addWidget(self.move_dest_edit, 1)
        self.move_dest_btn = QPushButton('选择文件夹')
        self.move_dest_btn.setEnabled(False)
        move.addWidget(self.move_dest_btn)
        self.move_btn = QPushButton('移动已勾选文件')
        self.move_btn.setEnabled(False)
        move.addWidget(self.move_btn)
        self.delete_btn = QPushButton('删除已勾选文件')
        self.delete_btn.setProperty('role', 'danger')
        self.delete_btn.setEnabled(False)
        move.addWidget(self.delete_btn)
        cleanup.addLayout(move)
        self.cleanup_panel.hide()
        # Keep the result table usable at the embedded workspace's height.
        self.advanced_btn.toggled.connect(lambda opened: self.cleanup_btn.setChecked(False) if opened else None)
        self.cleanup_btn.toggled.connect(lambda opened: self.advanced_btn.setChecked(False) if opened else None)
        self.advanced_btn.toggled.connect(self.advanced_panel.setVisible)
        self.cleanup_btn.toggled.connect(self.cleanup_panel.setVisible)
        action_layout.addWidget(self.cleanup_panel)
        ml.addWidget(actions)
        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage('选择文件夹 A 和 B，比较后可选择从 A 补到 B，或从 B 补到 A。')

    def _is_busy(self):
        return bool(self._operation_busy or self._scan_busy or self.fill_prepare_thread is not None or any(
            thread is not None and thread.isRunning() for thread in
            (self.scan_thread, self.compare_thread, self.delete_thread,
             self.move_thread, self.fill_thread, self.fill_check_thread)))

    def _scan_signature(self):
        return (os.path.abspath(self.dir_a_edit.text().strip() or '.'),
                os.path.abspath(self.dir_b_edit.text().strip() or '.'),
                self.min_spin.text(), self.min_unit.currentText(), self.max_spin.text(),
                self.max_unit.currentText(), self.ext_include_edit.text(),
                self.ext_exclude_edit.text(), self.skip_hash_cb.isChecked())

    def _invalidate_comparison(self, *_):
        if self._suspend_invalidation:
            return
        had_results = self._results_valid or bool(self.diff_entries)
        self._results_valid = False
        self._comparison_signature = None
        self.diff_entries = []
        self.scan_results_a, self.scan_results_b = [], []
        self._scan_snapshots = {}
        self._selected_sides = {}
        self._matching_indexes = []
        self._scan_scope, self._compare_scope = {}, {}
        self.table.setRowCount(0)
        self.dir_a_label.clear()
        self.dir_b_label.clear()
        self.folder_combo.blockSignals(True)
        self.folder_combo.clear()
        self.folder_combo.blockSignals(False)
        self.folder_combo.setEnabled(False)
        self._set_action_enabled(False)
        for key in _FILTER_KEYS:
            getattr(self, f'filter_{key.lower()}_btn').setEnabled(False)
        self._set_filter_counts()
        self.summary_label.setText('条件已更改，请重新比较' if had_results else '尚未比较')
        self.summary_label.setStyleSheet('')
        self.summary_label.setToolTip('')
        mode = '快速比较，未检查内容' if self.skip_hash_cb.isChecked() else '比较文件位置、大小和内容'
        if had_results:
            mode += ' · 旧结果和勾选已清空'
        self.scope_label.setText(mode)
        self.scope_label.setToolTip('系统卷、回收站、特殊文件、文件链接和文件夹联接不参与扫描。')
        self._empty_result('等待比较', '选择文件夹 A 和 B，点击「开始比较」查看差异。')
        self._update_selection_label()

    def _drop_directory(self, side, path):
        if self._is_busy():
            return
        edit = self.dir_a_edit if side == 'A' else self.dir_b_edit
        current = edit.text().strip()
        if current and os.path.normcase(os.path.abspath(current)) != os.path.normcase(os.path.abspath(path)):
            if QMessageBox.question(self, '更换文件夹 ' + side,
                    f'将文件夹 {side} 改为：\n{path}\n\n之前的比较结果和勾选会清空，需要重新比较。',
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
        self._set_directory(side, path)

    def _drop_move_dest(self, path):
        if self._is_busy():
            return
        current = self.move_dest_edit.text().strip()
        if current and os.path.normcase(os.path.abspath(current)) != os.path.normcase(os.path.abspath(path)):
            if QMessageBox.question(self, '替换移动目标', '将移动目标改为：\n' + path,
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
        self._set_move_dest(path)

    def _fill_candidate_indexes(self, source_side):
        expected = STATUS_ONLY_IN_A if source_side == 'A' else STATUS_ONLY_IN_B
        indexes = (self._get_checked_indices() if self.fill_scope_combo.currentIndex() == 1
                   else getattr(self, '_matching_indexes', []))
        return [index for index in indexes if 0 <= index < len(self.diff_entries)
                and self.diff_entries[index]['status'] == expected
                and not self.diff_entries[index].get('scan_failure')
                and (self.fill_scope_combo.currentIndex() != 1 or
                     source_side in self._selected_sides.get(index, set()))]

    def _update_fill_actions(self, *_):
        if not hasattr(self, 'fill_a_to_b_btn'):
            return
        ready = self._results_valid and not self._is_busy()
        for side, button in [('A', self.fill_a_to_b_btn), ('B', self.fill_b_to_a_btn)]:
            count = len(self._fill_candidate_indexes(side))
            button.setEnabled(ready and count > 0)
            target = 'B' if side == 'A' else 'A'
            button.setText(f'从 {side} 补到 {target} ({count:,})')
            button.setToolTip(f'从 {side} 复制到 {target}：当前范围有 {count:,} 个可补齐文件。'
                              '执行前会再次检查保存位置；已有内容不覆盖，两边不同或无法确认的文件不参与补齐。')
        self.fill_scope_combo.setEnabled(not self._is_busy())
        self.fill_results_btn.setEnabled(bool(self._last_fill_results) and not self._is_busy())
        self.fill_retry_btn.setEnabled(any(row.get('status') == '失败' for row in self._last_fill_results)
                                       and not self._is_busy())
        self.fill_history_btn.setEnabled(bool(self._fill_history_id) and not self._is_busy())

    def _start_fill(self, source_side):
        if self._is_busy() or getattr(self, '_closing', False):
            return
        if not self._results_valid or self._comparison_signature != self._scan_signature():
            QMessageBox.warning(self, '请先比较', '文件夹或比较条件已更改，请重新比较后再补齐。')
            return
        indexes = self._fill_candidate_indexes(source_side)
        if not indexes:
            QMessageBox.information(self, '没有需要补齐的文件', '当前范围没有只在这一边的文件。两边不同或无法确认的文件不会自动覆盖。')
            return
        roots = ((self.dir_a, self.dir_b) if source_side == 'A' else (self.dir_b, self.dir_a))
        visible = {self.table.item(row, COL_NAME).data(Qt.ItemDataRole.UserRole)
                   for row in self._iter_visible_rows() if self.table.item(row, COL_NAME)}
        hidden = sum(index not in visible for index in indexes)
        if self.fill_scope_combo.currentIndex() == 1:
            scope = f'仅补齐已勾选文件，共 {len(indexes):,} 个。'
            if hidden:
                scope += f'其中 {hidden:,} 个未显示在当前列表中，仍会一并处理。'
        else:
            scope = f'全部符合当前筛选条件的文件，共 {len(indexes):,} 个，无需勾选。'
            if hidden:
                scope += f'其中 {hidden:,} 个超过列表显示上限，仍会一并处理。'
        scope += '只复制已完成比较且只在来源一边的文件。两边不同、无法确认或保存位置已有内容的文件均会跳过。'
        if self._scan_scope.get('incomplete_sides') or self._compare_scope.get('limited') or self._compare_scope.get('cancelled'):
            scope += '本次比较尚未全部完成，只会处理已确认的这些文件，不代表整个文件夹都已补齐。'
        self._begin_fill(self.diff_entries, roots, source_side=source_side, scope_description=scope,
                         hidden_selected=hidden, indexes=indexes)

    def _begin_fill(self, records, roots, source_side='A', parent_id=None,
                    scope_description='只重试上次失败的文件。请再次核对从哪里复制、保存到哪里，已有内容不会覆盖。', hidden_selected=0, indexes=None):
        if not records or self._is_busy() or getattr(self, '_closing', False):
            return
        worker = _FillPrepareThread(tuple(roots), records, source_side, indexes)
        self.fill_prepare_thread = worker
        self._fill_review_context = (self._scan_signature(), parent_id, scope_description, hidden_selected)
        self._set_del_ui(True)
        self.progress_bar.setRange(0, 0)
        self.status_label.setText('正在检查来源、保存位置和可用空间…')
        worker.finished.connect(self._on_fill_prepared)
        worker.start()

    def _on_fill_prepared(self):
        worker = self.fill_prepare_thread
        if worker is None or worker is not self.sender():
            return
        self.fill_prepare_thread = None
        signature, parent_id, scope_description, hidden_selected = self._fill_review_context
        if getattr(self, '_closing', False):
            return
        self.progress_bar.setRange(0, 100)
        self._set_del_ui(False)
        if worker.cancelled.is_set():
            self.status_bar.showMessage('已取消补齐前检查。')
            return
        if worker.message or worker.plan is None:
            QMessageBox.warning(self, '无法补齐', worker.message or '未能完成检查，请重试。')
            return
        if signature != self._scan_signature():
            QMessageBox.warning(self, '补齐条件已更改', '请重新比较后再补齐。')
            return
        plan, roots, source_side = worker.plan, worker.roots, worker.side
        records = plan['files']
        plan.update(source_label=source_side, target_label='B' if source_side == 'A' else 'A',
                    hidden_selected=hidden_selected, scope_description=scope_description)
        dialog = FillPlanDialog(plan, self)
        reviewed_signature = self._scan_signature()
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        # A modal review can process queued UI events. Recheck the busy state.
        if self._is_busy() or getattr(self, '_closing', False):
            return
        if reviewed_signature != self._scan_signature():
            QMessageBox.warning(self, '补齐条件已更改', '确认期间文件夹或比较条件发生更改，请重新比较后再确认。')
            return
        self._last_fill_roots = tuple(roots)
        self.fill_summary.setText('正在补齐文件…')
        self.fill_open_btn.hide()
        self._last_fill_side = source_side
        self._fill_parent_id = parent_id
        self._fill_applied = set()
        self._last_fill_results = []
        self._last_fill_cancelled = False
        self._fill_history_id = ''
        self._set_del_ui(True)
        self.progress_bar.setRange(0, 100)
        self.status_label.setText(f'正在从 {source_side} 补到 {plan["target_label"]}，已有内容会保留…')
        worker = FillCopyThread(*roots, records, self,
            history_context={'parent_id': parent_id, 'started_at': time.time(),
                             'source_side': source_side})
        self.fill_thread = worker
        worker.progress.connect(self._on_compare_progress)
        worker.file_result.connect(self._on_fill_file_result)
        worker.completed.connect(self._on_fill_complete)
        worker.finished.connect(self._update_fill_actions)
        worker.start()

    def _on_fill_file_result(self, result):
        self._last_fill_results.append(dict(result))

    def _apply_fill_results(self, records, checks=None):
        if not self._last_fill_roots:
            return
        side = self._last_fill_side
        target_key = 'b' if side == 'A' else 'a'
        remove_indexes = set()
        # Build each index once. Do not scan/rebuild the growing inventories for
        # every copied file (which made 6,000 results block the GUI for 87 s).
        indexes = {entry['rel_path']: index for index, entry in enumerate(self.diff_entries)}
        inventory = self.scan_results_b if side == 'A' else self.scan_results_a
        inventory_by_path = {os.path.normpath(path): (path, size) for path, size in inventory}
        for position, result in enumerate(records):
            if result.get('status') not in ('成功', '跳过'):
                continue
            relative = result.get('relative_path', '')
            identity = (relative, result.get('status'))
            if identity in self._fill_applied:
                continue
            self._fill_applied.add(identity)
            checked = (_inspect_fill_result(self._last_fill_roots, result) if checks is None
                       else checks[position] if position < len(checks) else None)
            index = indexes.get(relative)
            if checked is None:
                # The user can cancel the result check, or close this window.
                # Preserve the copy history but do not claim unchecked equality.
                if index is not None:
                    self.diff_entries[index].update(status=STATUS_UNVERIFIED,
                        reason='文件已处理，但未完成结果检查。请重新比较后再操作。')
                    self._selected_sides.pop(index, None)
                continue
            relative, target = checked['relative'], checked['target']
            info, regular = checked['info'], checked['regular']
            inventory_by_path.pop(os.path.normpath(target), None)
            if regular:
                inventory_by_path[os.path.normpath(target)] = (target, info.st_size)
                self._scan_snapshots[target] = _snapshot(info)
            if index is None:
                continue
            entry = self.diff_entries[index]
            entry['path_' + target_key] = target
            entry['size_' + target_key] = info.st_size if regular else 0
            if regular:
                entry['source_snapshot_' + target_key] = _snapshot(info)
            source_current = checked['source_current']
            target_current = checked['target_current']
            if (result['status'] == '成功' and target_current and source_current
                    and info.st_size == result.get('size')
                    and info.st_mtime_ns == result.get('source_snapshot', {}).get('mtime_ns')):
                remove_indexes.add(index)
                self._compare_scope['equal_count'] = self._compare_scope.get('equal_count', 0) + 1
            else:
                entry['status'] = STATUS_UNVERIFIED
                entry['reason'] = ('保存位置已有文件，已保留。尚未确认两边内容是否相同，请重新比较。'
                                   if result['status'] == '跳过' else
                                   '复制后文件发生更改，尚未确认两边是否相同，请重新比较。')
                self._selected_sides.pop(index, None)
        inventory[:] = inventory_by_path.values()
        if remove_indexes:
            old_entries, old_selection = self.diff_entries, self._selected_sides
            self.diff_entries, self._selected_sides = [], {}
            for index, entry in enumerate(old_entries):
                if index in remove_indexes:
                    continue
                next_index = len(self.diff_entries)
                self.diff_entries.append(entry)
                if old_selection.get(index):
                    self._selected_sides[next_index] = old_selection[index]
        self.dir_a_label.setText(f'当前 {len(self.scan_results_a):,} 个文件')
        self.dir_b_label.setText(f'当前 {len(self.scan_results_b):,} 个文件')

    def _on_fill_complete(self, records, cancelled):
        worker = self.fill_thread
        self._last_fill_results = [dict(row) for row in records]
        self._last_fill_cancelled = cancelled
        self._fill_history_id = getattr(worker, 'operation_id', '')
        self._last_fill_task_id = self._fill_history_id or self._fill_parent_id
        history_error = getattr(worker, 'history_error', '')
        self._fill_history_error = history_error
        if worker is not None:
            self._retired_threads.append(worker)
        self.fill_thread = None
        if getattr(self, '_closing', False):
            return  # Copy history has already been persisted by the copy worker.
        if len(records) >= 128 and self._last_fill_roots:
            self.status_label.setText('文件已处理，正在检查并更新比较结果…')
            self.progress_bar.setRange(0, 0)
            checker = _FillResultCheckThread(self._last_fill_roots, self._last_fill_results,
                                            self, copy_worker=worker)
            self.fill_check_thread = checker
            checker.completed.connect(self._on_fill_results_checked)
            checker.start()
            return
        self._apply_fill_results(records)
        self._finish_fill_complete(history_error)

    def _on_fill_results_checked(self, checks):
        checker = self.fill_check_thread
        if checker is None:
            return
        self._retired_threads.append(checker)
        self.fill_check_thread = None
        if getattr(self, '_closing', False):
            return
        self._apply_fill_results(self._last_fill_results, checks)
        self._finish_fill_complete(self._fill_history_error, checker.cancelled, checker.failure_message)

    def _finish_fill_complete(self, history_error='', check_cancelled=False, check_error=''):
        records, cancelled = self._last_fill_results, self._last_fill_cancelled
        self.progress_bar.setRange(0, 100)
        self._set_del_ui(False)
        self._rebuild_folder_filter()
        self._apply_filters()
        self._update_summary()
        text = '补齐 · ' + completion_text(records, cancelled)
        if check_cancelled:
            text += '；结果检查已取消，请重新比较。'
        elif check_error:
            text += '；未能检查全部结果，请重新比较。'
        if history_error:
            text += '；历史未保存，请查看提示。'
        self.fill_summary.setText(text)
        self.fill_summary.setToolTip('\n'.join(message for message in (text, check_error, history_error) if message))
        color = '#986021' if (cancelled or history_error or check_error or check_cancelled
                               or any(r.get('status') in ('失败', '未处理', '未能验证') for r in records)) else '#147D70'
        self.fill_summary.setStyleSheet(f'color: {color}; font-weight: 600; font-size: 12px;')
        self.fill_history_btn.setText('查看未处理' if any(r.get('status') == '未处理' for r in records) else '查看历史')
        folder = self._last_fill_roots[1] if self._last_fill_roots else ''
        self.fill_open_btn.setVisible(bool(folder) and any(r.get('status') == '成功' for r in records))
        self.fill_open_btn.setToolTip(folder)
        remember_result('目录补齐', self._fill_history_id, text, folder)
        self.status_label.setText(text)
        self.status_label.setToolTip('\n'.join(message for message in (check_error, history_error) if message))
        self.status_bar.showMessage(text)
        self._update_fill_actions()

    def _show_fill_results(self):
        if self._last_fill_results and not self._is_busy() and not getattr(self, '_closing', False):
            OperationResultsDialog('补齐结果', self._last_fill_results, self,
                retry_callback=lambda failed: self._retry_fill_failed(),
                cancelled=getattr(self, '_last_fill_cancelled', False),
                destination=self._last_fill_roots[1] if self._last_fill_roots else None).exec()

    def _retry_fill_failed(self):
        if not self._last_fill_roots or self._is_busy():
            return
        failed = [dict(row) for row in self._last_fill_results if row.get('status') == '失败']
        if failed:
            source, target = self._last_fill_roots
            self.retry_history(dict(id=getattr(self, '_last_fill_task_id', None),
                options={'source_dir': source, 'target_dir': target, 'source_side': self._last_fill_side}), failed)

    def retry_history(self, task, records):
        if self._is_busy():
            QMessageBox.information(self, '任务正在运行', '请等待当前比较或文件操作结束后再重试。')
            return
        options, sources = task.get('options') or {}, task.get('source_dirs') or []
        source = options.get('source_dir') or (sources[0] if sources else '')
        target = options.get('target_dir') or task.get('target_dir') or ''
        resume = bool(task.get('resume_pending'))
        wanted = '未处理' if resume else '失败'
        selected = [dict(row) for row in records if row.get('status') == wanted]
        if not selected:
            QMessageBox.information(self, '没有待处理项', f'此任务没有标为「{wanted}」的文件。')
            return
        try:
            roots = validate_roots(source, target)
            for row in selected:
                relative = validated_relative(row.get('relative_path', ''))
                if not isinstance(row.get('source_snapshot'), dict) or not row['source_snapshot']:
                    raise FillSafetyError('无法确认历史中的文件是否仍与原来相同，请重新比较后再补齐。')
                row.update(path=_joined(roots[0], relative), target=_joined(roots[1], relative))
        except (OSError, FillSafetyError) as error:
            QMessageBox.warning(self, '无法重试此历史任务', str(error))
            return
        side = options.get('source_side') or selected[0].get('source_side', 'A')
        side = side if side in ('A', 'B') else 'A'
        a, b = roots if side == 'A' else (roots[1], roots[0])
        self._suspend_invalidation = True
        try:
            self.dir_a_edit.setText(a)
            self.dir_b_edit.setText(b)
        finally:
            self._suspend_invalidation = False
        self._invalidate_comparison()
        self.dir_a, self.dir_b = a, b
        scope = (f'只继续上次未处理的 {len(selected):,} 个文件，已有内容会保留。' if resume
                 else '只重试上次失败的文件。请再次核对来源和保存位置，已有内容会保留。')
        self._begin_fill(selected, roots, source_side=side, scope_description=scope,
                         parent_id=task.get('id') or task.get('task_id'))


    def _connect_signals(self):
        self.browse_a_btn.clicked.connect(lambda: self._browse_dir("A"))
        self.browse_b_btn.clicked.connect(lambda: self._browse_dir("B"))
        self.scan_btn.clicked.connect(self._start_compare)
        self.cancel_btn.clicked.connect(self._cancel_operation)
        self.select_all_btn.clicked.connect(lambda: self._set_all_check(True))
        self.select_only_btn.clicked.connect(lambda: self._set_all_check(True, replace=True))
        self.deselect_all_btn.clicked.connect(lambda: self._set_all_check(False))
        self.select_a_btn.clicked.connect(lambda: self._select_by_dir("A"))
        self.select_b_btn.clicked.connect(lambda: self._select_by_dir("B"))
        self.move_dest_btn.clicked.connect(self._browse_move_dest)
        self.move_btn.clicked.connect(self._start_move)
        self.delete_btn.clicked.connect(self._start_delete)
        for key in _FILTER_KEYS:
            btn = getattr(self, f"filter_{key.lower()}_btn")
            btn.clicked.connect(lambda checked, k=key: self._set_filter(k))
        for edit in (self.dir_a_edit, self.dir_b_edit, self.min_spin, self.max_spin,
                     self.ext_include_edit, self.ext_exclude_edit):
            edit.textChanged.connect(self._invalidate_comparison)
        self.min_unit.currentTextChanged.connect(self._invalidate_comparison)
        self.max_unit.currentTextChanged.connect(self._invalidate_comparison)
        self.skip_hash_cb.toggled.connect(self._invalidate_comparison)

    def _browse_dir(self, side):
        current = (self.dir_a_edit.text().strip() if side == "A"
                   else self.dir_b_edit.text().strip())
        path = select_directory(self, f"选择文件夹 {side}", current)
        if path:
            self._set_directory(side, path)

    def _set_directory(self, side, path):
        if self._is_busy():
            return
        if not os.path.isdir(path):
            return
        path = os.path.normpath(os.path.abspath(path))
        remember_directory(path)
        if side == "A":
            self.dir_a_edit.setText(path)
        else:
            self.dir_b_edit.setText(path)

    def _parse_filter(self):
        min_t = self.min_spin.text().strip()
        max_t = self.max_spin.text().strip()
        try: min_b = parse_size(float(min_t), self.min_unit.currentText()) if min_t else 0
        except ValueError: QMessageBox.warning(self, "文件大小不正确", f"最小文件大小需要填写数字，例如 10。当前输入：{min_t}"); return None
        try: max_b = parse_size(float(max_t), self.max_unit.currentText()) if max_t else 2**63
        except ValueError: QMessageBox.warning(self, "文件大小不正确", f"最大文件大小需要填写数字，例如 100。当前输入：{max_t}"); return None
        if min_b > max_b: QMessageBox.warning(self, "错误", "最小值不能大于最大值"); return None
        return min_b, max_b

    def _start_compare(self):
        if self._is_busy() or getattr(self, '_closing', False):
            return
        da = self.dir_a_edit.text().strip()
        db = self.dir_b_edit.text().strip()
        if not da or not db: QMessageBox.warning(self, "请选择文件夹", "请先选择文件夹 A 和 B。"); return
        da, db = os.path.abspath(da), os.path.abspath(db)
        planned_missing = {side for side, path in (('A', da), ('B', db)) if not os.path.lexists(path)}
        try:
            if len(planned_missing) > 1:
                raise FillSafetyError('A、B 中至少要有一个已经存在的文件夹，才能从中复制文件。')
            validate_roots(db, da) if 'A' in planned_missing else validate_roots(da, db)
        except (OSError, FillSafetyError) as error:
            QMessageBox.warning(self, '无法比较这两个文件夹', str(error))
            return
        parsed = self._parse_filter()
        if parsed is None: return
        min_b, max_b = parsed

        self.dir_a, self.dir_b = da, db
        self._results_valid = False
        self._active_scan_signature = self._scan_signature()
        self.fill_scope_combo.setCurrentIndex(0)
        self._comparison_signature = self._active_scan_signature
        self._scan_snapshots = {}
        self.scan_results_a = self.scan_results_b = []
        self.diff_entries = []
        self._selected_sides = {}
        self._scan_scope = {}
        self._compare_scope = {}
        self.name_filter_edit.clear()
        self.type_filter_combo.setCurrentIndex(0)
        self.selected_only_cb.setChecked(False)
        self.table.setRowCount(0)
        self.summary_label.setText("扫描中…")
        self.summary_label.setStyleSheet('')
        self.summary_label.setToolTip('')
        self._set_filter_counts()
        self._empty_result('正在比较文件夹', '正在读取两边的文件信息，不会修改文件。')
        self.dir_a_label.setText(""); self.dir_b_label.setText("")
        self.folder_combo.clear(); self.folder_combo.setEnabled(False)
        for k in _FILTER_KEYS:
            button = getattr(self, f"filter_{k.lower()}_btn")
            button.setChecked(k == '全部')
            button.setEnabled(False)
        self.current_filter = "全部"
        self._set_action_enabled(False)
        self._set_ui_state(True)
        self.status_label.setText("正在扫描文件…")

        ext_inc = _parse_extensions(self.ext_include_edit.text())
        ext_exc = _parse_extensions(self.ext_exclude_edit.text())
        self.scan_thread = DiffScanThread(da, db, min_b, max_b, ext_inc, ext_exc,
                                         planned_missing_sides=planned_missing)
        self.scan_thread.progress.connect(lambda m: self.status_label.setText(m))
        self.scan_thread.count_progress.connect(lambda c, m: self.status_bar.showMessage(f"扫描进度  {c} / {m}"))
        self.scan_thread.finished.connect(self._on_scan_finished)
        self.scan_thread.error.connect(lambda m: self.status_bar.showMessage("扫描未完成：" + m))
        self.scan_thread.start()

    def _on_scan_finished(self, fa, fb):
        thread = self.scan_thread
        if thread is not None:
            self._retired_threads = [old for old in self._retired_threads if old.isRunning()]
            self._retired_threads.append(thread)
        if getattr(self, '_closing', False):
            self.scan_results_a, self.scan_results_b = fa, fb
            self.scan_thread = None
            self._scan_busy = False
            return
        self._scan_snapshots = dict(getattr(thread, 'file_snapshots', {}))
        self._scan_scope = dict(
            incomplete_sides=set(getattr(thread, "incomplete_sides", ())),
            limited_sides=set(getattr(thread, "limited_sides", ())),
            failures=list(getattr(thread, "failures", ())),
            cancelled=bool(getattr(thread, "cancelled", False)),
            failure_message=getattr(thread, "failure_message", ""),
        )
        self.scan_thread = None
        if self._active_scan_signature is not None and self._active_scan_signature != self._scan_signature():
            self._set_ui_state(False)
            self._invalidate_comparison()
            return
        self.scan_results_a, self.scan_results_b = fa, fb
        self.dir_a_label.setText(f"已扫描 {len(fa):,} 个文件")
        self.dir_b_label.setText(f"已扫描 {len(fb):,} 个文件")
        if self._scan_scope["cancelled"]:
            self._set_ui_state(False)
            self.scan_btn.setText("开始比较")
            self.summary_label.setText("已取消扫描，尚未完成比较")
            self.summary_label.setStyleSheet('color:#925306;')
            self._empty_result('已取消扫描', '本次比较尚未完成，请重新开始。')
            self.status_label.setText(f"已取消 · 已扫描 A {len(fa):,} / B {len(fb):,}；请重新开始比较")
            self._update_scope_label()
            return
        if self._scan_scope['failure_message']:
            self._set_ui_state(False)
            self.scan_btn.setText('开始比较')
            self.summary_label.setText('扫描未完成，请处理提示后重试')
            self.summary_label.setToolTip(self._scan_scope['failure_message'])
            self.summary_label.setStyleSheet('color:#B04038;')
            self._empty_result('扫描未完成', '请检查两个文件夹是否都可以访问。将鼠标移到「扫描未完成」提示上查看原因。')
            self.table.viewport().setToolTip(self._scan_scope['failure_message'])
            self.status_label.setText(self._scan_scope['failure_message'])
            self.status_label.setToolTip(self._scan_scope['failure_message'])
            self._update_scope_label()
            return
        self.status_label.setText("正在比较文件…")
        self.summary_label.setText('比较中…')
        self.compare_thread = DiffCompareThread(
            fa, fb, self.dir_a, self.dir_b,
            skip_hash=self.skip_hash_cb.isChecked(),
            incomplete_sides=self._scan_scope["incomplete_sides"],
            scan_failures=self._scan_scope["failures"],
            file_snapshots=self._scan_snapshots,
            size_filtered=bool(thread and (thread.min_bytes > 0 or thread.max_bytes < 2**63)))
        self.compare_thread.progress.connect(self._on_compare_progress)
        self.compare_thread.status.connect(lambda m: self.status_label.setText(m))
        self.compare_thread.finished.connect(self._on_compare_finished)
        self.compare_thread.error.connect(lambda m: self.status_bar.showMessage("比较未完成：" + m))
        self.compare_thread.start()

    def _on_compare_progress(self, done, total):
        if total > 0:
            self.progress_bar.setValue(int(done / total * 100))

    def _on_compare_finished(self):
        thread = self.compare_thread
        if thread is not None:
            self._retired_threads = [old for old in self._retired_threads if old.isRunning()]
            self._retired_threads.append(thread)
        if getattr(self, '_closing', False):
            self.diff_entries = getattr(thread, '_result', [])
            self.compare_thread = None
            self._scan_busy = False
            return
        self.diff_entries = getattr(thread, "_result", [])
        self._compare_scope = dict(
            cancelled=bool(getattr(thread, "cancelled", False)),
            limited=bool(getattr(thread, "limited", False)),
            classified_count=getattr(thread, "classified_count", 0),
            total_paths=getattr(thread, "total_paths", 0),
            equal_count=getattr(thread, "equal_count", 0),
            quick=bool(getattr(thread, "skip_hash", False)),
            failure_message=getattr(thread, "failure_message", ""),
        )
        self.compare_thread = None
        if self._active_scan_signature is not None and self._active_scan_signature != self._scan_signature():
            self._set_ui_state(False)
            self._invalidate_comparison()
            return
        self._comparison_signature = self._scan_signature()
        self._results_valid = True
        self._set_ui_state(False)
        self.scan_btn.setText("开始比较")
        self._rebuild_folder_filter()
        self._apply_filters()
        for key in _FILTER_KEYS:
            getattr(self, f"filter_{key.lower()}_btn").setEnabled(True)
        self._set_action_enabled(bool(self.diff_entries))
        self._update_selection_label()
        self._update_summary()
        self._update_scope_label()

    def _rebuild_folder_filter(self):
        current = self.folder_combo.currentData()
        folder_stats = {}
        for entry in self.diff_entries:
            if not entry["path_a"] and not entry["path_b"]:
                continue
            parent = os.path.dirname(entry["rel_path"]) or "(根目录)"
            stats = folder_stats.setdefault(parent, {})
            stats[entry["status"]] = stats.get(entry["status"], 0) + 1
        self.folder_combo.blockSignals(True)
        self.folder_combo.clear()
        self.folder_combo.addItem("全部文件夹", None)
        for folder in sorted(folder_stats):
            text = " / ".join(f"{_STATUS_TEXT[key]} {value}" for key, value in folder_stats[folder].items())
            display_folder = '最外层文件' if folder == '(根目录)' else folder
            self.folder_combo.addItem(f"{display_folder}（{text}）", folder)
        restore = self.folder_combo.findData(current)
        self.folder_combo.setCurrentIndex(max(0, restore))
        self.folder_combo.blockSignals(False)
        self.folder_combo.setEnabled(bool(folder_stats) and not self._operation_busy)

    def _update_scope_label(self):
        mode = ("快速比较：只比较文件位置和大小，未检查内容" if
                self._compare_scope.get("quick", self.skip_hash_cb.isChecked()) else
                "完整比较：位置和大小相同的文件会继续比较内容")
        parts = [mode, "只比较符合当前大小和类型条件的普通文件；系统卷、回收站、特殊文件和指向其他位置的链接除外。普通 .lnk 快捷方式文件仍会参与"]
        if self.min_spin.text().strip() or self.max_spin.text().strip() or self.ext_include_edit.text().strip() or self.ext_exclude_edit.text().strip():
            parts.append('已设置比较条件，补齐也只处理符合这些条件的文件')
        if self._scan_scope.get("limited_sides"):
            sides = "、".join(sorted(self._scan_scope["limited_sides"]))
            parts.append(f"文件夹 {sides} 达到每边 {DiffScanThread.MAX_FILES:,} 个文件的扫描上限，结果不完整")
        if self._scan_scope.get("failures"):
            parts.append(f"扫描中有 {len(self._scan_scope['failures']):,} 处无法读取，请切换到“无法确认”查看")
        unverified = sum(entry["status"] == STATUS_UNVERIFIED for entry in self.diff_entries
                         if entry["path_a"] or entry["path_b"])
        if unverified:
            parts.append(f"有 {unverified:,} 个文件无法确认，请切换到“无法确认”，把鼠标移到比较结果上查看原因")
        if self._compare_scope.get("limited"):
            parts.append(f"达到 {DiffCompareThread.MAX_CLASSIFY:,} 个文件位置的比较上限，只完成了部分比较")
        if self._compare_scope:
            parts.append(f"已比较 {self._compare_scope.get('classified_count', 0):,} / {self._compare_scope.get('total_paths', 0):,} 个文件位置")
        if self._compare_scope.get("cancelled") or self._scan_scope.get("cancelled"):
            parts.append("任务已取消，结果不完整")
        failure = self._compare_scope.get("failure_message") or self._scan_scope.get("failure_message")
        if failure:
            parts.append("任务异常：" + failure)
        parts.append(f"当前筛选匹配 {getattr(self, '_matching_count', 0):,} 个，显示 {self.table.rowCount():,} 个。列表最多显示 {self.MAX_DISPLAY:,} 个。仅在选择「全部筛选结果」时，补齐才会使用所有匹配项。")
        short = ['快速比较，未检查内容' if self._compare_scope.get('quick', self.skip_hash_cb.isChecked()) else '比较文件位置、大小和内容']
        if self._scan_scope.get('limited_sides') or self._compare_scope.get('limited'):
            short.append('数量达到上限，结果不完整')
        elif self._compare_scope.get('cancelled') or self._scan_scope.get('cancelled'):
            short.append('任务已取消，结果不完整')
        elif failure or self._scan_scope.get('failures') or unverified:
            short.append('有文件无法确认')
        short.append(f"当前筛选 {getattr(self, '_matching_count', 0):,} 个，显示 {self.table.rowCount():,} 个")
        self.scope_label.setText(' · '.join(short))
        self.scope_label.setToolTip('\n'.join(parts))

    def _set_filter_counts(self, counts=None):
        for key in _FILTER_KEYS:
            button = getattr(self, f'filter_{key.lower()}_btn')
            title = _STATUS_TEXT.get(key, '全部')
            if counts is not None:
                total = counts[key] if key in counts else sum(counts.values())
                title += f'  {total:,}'
            button.setText(title)

    def _empty_result(self, title, hint):
        self.table.setProperty('emptyStateTitle', title)
        self.table.setProperty('emptyStateHint', hint)
        self.table.viewport().setToolTip('')
        self.table_empty_state.refresh()

    def _update_summary(self):
        entries = [entry for entry in self.diff_entries if entry["path_a"] or entry["path_b"]]
        counts = {key: sum(entry["status"] == key for entry in entries) for key in _FILTER_KEYS[1:]}
        partial = (self._compare_scope.get("cancelled") or self._compare_scope.get("limited") or
                   self._compare_scope.get("failure_message") or self._scan_scope.get("incomplete_sides") or
                   self._scan_scope.get("failure_message") or counts[STATUS_UNVERIFIED])
        if self._compare_scope.get("cancelled"):
            state = "已取消 · 仅部分结果"
        elif partial:
            state = "只完成了部分比较"
        else:
            state = "比较完成"
        if not entries:
            if partial:
                text = state + " · 不能确认全部一致"
            elif not self.scan_results_a and not self.scan_results_b:
                text = "没有符合当前条件的文件"
            elif self._compare_scope.get("quick"):
                text = "文件位置和大小未发现差异；尚未检查内容"
            else:
                text = "本次比较的文件位置、大小和内容均未发现差异"
        else:
            text = state + " · " + " / ".join(f"{_STATUS_TEXT[key]} {counts[key]:,}" for key in _FILTER_KEYS[1:])
        self._set_filter_counts(counts)
        self.summary_label.setText(state if entries else text)
        self.summary_label.setStyleSheet('color:#925306;' if partial else '')
        self.summary_label.setToolTip(text)
        if not entries:
            if partial:
                self._empty_result('本次比较未完成', '已检查的文件中未发现差异。请重新比较以确认全部文件。')
            elif not self.scan_results_a and not self.scan_results_b:
                self._empty_result('没有可比较的文件', '检查两个文件夹是否为空，或调整比较条件后重试。')
            elif self._compare_scope.get('quick'):
                self._empty_result('文件位置和大小相同', '如需确认内容是否一致，请取消勾选「快速比较」后重新比较。')
            else:
                self._empty_result('未发现差异', '当前比较范围内没有需要补齐的文件。')
        self.status_label.setText(text)

    def _populate_table(self, entries):
        self.table.blockSignals(True)
        index_map = {id(entry): index for index, entry in enumerate(self.diff_entries)}
        self.table.setRowCount(len(entries))
        for row, entry in enumerate(entries):
            idx = index_map.get(id(entry), row)
            sides = self._selected_sides.get(idx, set())
            ci = QTableWidgetItem()
            flags = Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled
            if entry.get("scan_failure"):
                flags = Qt.ItemFlag.NoItemFlags
            ci.setFlags(flags)
            ci.setCheckState(Qt.CheckState.Checked if sides else Qt.CheckState.Unchecked)
            ci.setToolTip("勾选后，补齐范围会切换至已勾选的文件。也可以移动或删除勾选的文件，执行前会再次确认。" +
                          (" 无法确认的文件不会批量勾选，请先查看原因。" if entry["status"] == STATUS_UNVERIFIED else ""))
            self.table.setItem(row, COL_CHECK, ci)
            name = QTableWidgetItem(entry["filename"])
            name.setData(Qt.ItemDataRole.UserRole, idx)
            name.setToolTip(entry['filename'])
            self.table.setItem(row, COL_NAME, name)
            relative = QTableWidgetItem(entry['rel_path'])
            relative.setToolTip(entry['rel_path'])
            self.table.setItem(row, COL_PATH, relative)
            size_text = ("未知" if entry.get("scan_failure") and not entry["size_a"] and not entry["size_b"]
                         else format_size(entry["size_a"] or entry["size_b"]))
            size = QTableWidgetItem(size_text)
            size.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(row, COL_SIZE, size)
            status = QTableWidgetItem(_STATUS_TEXT.get(entry["status"], entry["status"]))
            status.setData(Qt.ItemDataRole.UserRole, entry['status'])
            status.setToolTip(entry.get("reason") or _STATUS_HINT.get(entry['status'], ''))
            status.setForeground(QColor(_STATUS_COLORS.get(entry["status"], ("#172B3A", ""))[0]))
            self.table.setItem(row, COL_STATUS, status)
            for column, side, path_key in ((COL_DIR_A, "A", "path_a"), (COL_DIR_B, "B", "path_b")):
                path = entry[path_key]
                item = QTableWidgetItem(("待处理 · " if side in sides else "") + (path or "—"))
                item.setToolTip(path + ("\n" + entry["reason"] if entry.get("reason") else ""))
                if not path:
                    item.setForeground(QColor("#A2ADB5"))
                elif side in sides:
                    item.setForeground(QColor(_SIDE_COLORS[side][0]))
                self.table.setItem(row, column, item)
        self.table.blockSignals(False)

    def _set_filter(self, filter_name):
        self.current_filter = filter_name
        for key in _FILTER_KEYS:
            button = getattr(self, f"filter_{key.lower()}_btn")
            button.blockSignals(True)
            button.setChecked(key == filter_name)
            button.blockSignals(False)
        self._apply_filters()

    def _apply_filters(self, *_):
        if not hasattr(self, "table"):
            return
        folder = self.folder_combo.currentData()
        search = self.name_filter_edit.text().strip().casefold()
        kind = self.type_filter_combo.currentText()
        extensions = {
            "图片": {ext[1:] for ext in PHOTO_EXTENSIONS},
            "视频": {"mp4", "mkv", "avi", "mov", "wmv", "flv", "m4v", "ts"},
            "音频": {"mp3", "flac", "wav", "aac", "m4a", "ogg", "wma"},
            "文档": {"txt", "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "csv", "md"},
        }.get(kind)
        matching = []
        self._matching_indexes = []
        for idx, entry in enumerate(self.diff_entries):
            if not entry["path_a"] and not entry["path_b"]:
                continue
            if self.current_filter != "全部" and entry["status"] != self.current_filter:
                continue
            if folder and (os.path.dirname(entry["rel_path"]) or "(根目录)") != folder:
                continue
            if search and search not in entry["rel_path"].casefold():
                continue
            if extensions and os.path.splitext(entry["filename"])[1].lstrip('.').lower() not in extensions:
                continue
            if self.selected_only_cb.isChecked() and not self._selected_sides.get(idx):
                continue
            matching.append(entry)
            self._matching_indexes.append(idx)
        self._matching_count = len(matching)
        self._displayed_indexes = set(self._matching_indexes[:self.MAX_DISPLAY])
        self._populate_table(matching[:self.MAX_DISPLAY])
        if not matching and any(e['path_a'] or e['path_b'] for e in self.diff_entries):
            self._empty_result('没有符合条件的文件', '调整搜索内容、文件类型或比较结果筛选后重试。')
        self._update_selection_label()
        self._update_scope_label()

    def _iter_visible_rows(self):
        for r in range(self.table.rowCount()):
            if not self.table.isRowHidden(r):
                yield r

    def _on_item_changed(self, item):
        if item.column() == COL_CHECK:
            row = item.row()
            name_item = self.table.item(row, COL_NAME)
            if name_item is not None:
                idx = name_item.data(Qt.ItemDataRole.UserRole)
                if idx is not None and idx < len(self.diff_entries):
                    if item.checkState() == Qt.CheckState.Checked:
                        entry = self.diff_entries[idx]
                        sides = set()
                        if entry["path_a"]:
                            sides.add("A")
                        if entry["path_b"]:
                            sides.add("B")
                        self._selected_sides[idx] = sides
                    else:
                        self._selected_sides.pop(idx, None)
            self._selection_edited(row)

    def _selection_edited(self, row=None):
        # Never expand to all matches when the last individual check is removed.
        self.fill_scope_combo.setCurrentIndex(1)
        if self.selected_only_cb.isChecked():
            self._apply_filters()
            return
        # A check does not change the filtered rows. Keep the thumbnails and scroll position.
        self.table.blockSignals(True)
        try:
            for r in ([row] if row is not None else self._iter_visible_rows()):
                item = self.table.item(r, COL_NAME)
                if item is None:
                    continue
                index = item.data(Qt.ItemDataRole.UserRole)
                if index is None or index >= len(self.diff_entries):
                    continue
                sides = self._selected_sides.get(index, set())
                for col, side, key in ((COL_DIR_A, 'A', 'path_a'), (COL_DIR_B, 'B', 'path_b')):
                    cell = self.table.item(r, col)
                    path = self.diff_entries[index][key]
                    if cell and path:
                        cell.setText(('待处理 · ' if side in sides else '') + path)
                        cell.setForeground(QColor(_SIDE_COLORS[side][0] if side in sides else '#2C4057'))
        finally:
            self.table.blockSignals(False)
        self._update_selection_label()

    def _get_checked_indices(self):
        return [idx for idx, sides in sorted(self._selected_sides.items())
                if sides and idx < len(self.diff_entries)]

    def _get_selected_files(self):
        files = []
        seen = set()
        for idx in self._get_checked_indices():
            e = self.diff_entries[idx]
            if e.get("scan_failure"):
                continue
            sides = self._selected_sides.get(idx, set())
            if "A" in sides and e["path_a"]:
                key = os.path.abspath(e["path_a"])
                if key not in seen:
                    seen.add(key)
                    files.append((e["path_a"], e["size_a"], self.dir_a))
            if "B" in sides and e["path_b"]:
                key = os.path.abspath(e["path_b"])
                if key not in seen:
                    seen.add(key)
                    files.append((e["path_b"], e["size_b"], self.dir_b))
        return files

    def _update_selection_label(self):
        checked = self._get_checked_indices()
        cnt, sz, count_a, count_b = 0, 0, 0, 0
        for idx in checked:
            e = self.diff_entries[idx]
            sides = self._selected_sides.get(idx, set())
            if "A" in sides and e["path_a"]:
                cnt += 1
                count_a += 1
                sz += e["size_a"]
            if "B" in sides and e["path_b"]:
                cnt += 1
                count_b += 1
                sz += e["size_b"]
        hidden = len(set(checked) - getattr(self, '_displayed_indexes', set()))
        note = f' · 含隐藏 {hidden:,} 行' if hidden else ''
        self.selection_label.setText(f"已选 A {count_a:,} 个 / B {count_b:,} 个 · {format_size(sz)}{note}")
        self.selection_label.setStyleSheet('color:#925306; font-weight:600;' if hidden else '')
        self.selection_label.setToolTip("勾选后只补齐已勾选的单侧文件，包括当前未显示的勾选项。要扩大范围，请手动选择全部筛选结果。")
        has = cnt > 0 and not self._is_busy()
        self.delete_btn.setEnabled(has)
        self.move_btn.setEnabled(has)
        self._update_fill_actions()

    def _set_all_check(self, checked, replace=False):
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        if not checked or replace:
            self._selected_sides.clear()
        self.table.blockSignals(True)
        for r in self._iter_visible_rows():
            ci = self.table.item(r, COL_CHECK)
            ni = self.table.item(r, COL_NAME)
            if ci is None or ni is None:
                continue
            idx = ni.data(Qt.ItemDataRole.UserRole)
            if idx is None or idx >= len(self.diff_entries):
                continue
            entry = self.diff_entries[idx]
            if checked and entry["status"] == STATUS_UNVERIFIED:
                if replace:
                    ci.setCheckState(Qt.CheckState.Unchecked)
                continue
            ci.setCheckState(state)
            if checked:
                sides = set()
                if entry["path_a"]:
                    sides.add("A")
                if entry["path_b"]:
                    sides.add("B")
                self._selected_sides[idx] = sides
            else:
                self._selected_sides.pop(idx, None)
        self.table.blockSignals(False)
        self._selection_edited()

    def _select_by_dir(self, side):
        key = "path_a" if side == "A" else "path_b"
        self.table.blockSignals(True)
        for r in self._iter_visible_rows():
            ni = self.table.item(r, COL_NAME)
            if ni is None: continue
            idx = ni.data(Qt.ItemDataRole.UserRole)
            if idx is not None and idx < len(self.diff_entries):
                if self.diff_entries[idx]["status"] == STATUS_UNVERIFIED:
                    continue
                ci = self.table.item(r, COL_CHECK)
                has_side = bool(self.diff_entries[idx][key])
                if ci:
                    ci.setCheckState(
                        Qt.CheckState.Checked if has_side
                        else Qt.CheckState.Unchecked)
                if has_side:
                    self._selected_sides[idx] = {side}
                else:
                    self._selected_sides.pop(idx, None)
        self.table.blockSignals(False)
        self._selection_edited()

    def _set_action_enabled(self, enabled):
        self.select_only_btn.setEnabled(enabled)
        self.select_all_btn.setEnabled(enabled)
        self.deselect_all_btn.setEnabled(enabled)
        self.select_a_btn.setEnabled(enabled)
        self.select_b_btn.setEnabled(enabled)
        self.move_dest_btn.setEnabled(enabled)
        if not enabled:
            self.delete_btn.setEnabled(False)
            self.move_btn.setEnabled(False)

    def _on_context_menu(self, pos):
        r = self.table.rowAt(pos.y())
        if r < 0: return
        ni = self.table.item(r, COL_NAME)
        if ni is None: return
        idx = ni.data(Qt.ItemDataRole.UserRole)
        if idx is None or idx >= len(self.diff_entries): return
        e = self.diff_entries[idx]
        self.table.selectRow(r)
        menu = QMenu(self)
        if e["path_a"]:
            menu.addAction("打开 A 中的文件").triggered.connect(lambda: self._open_file(e["path_a"]))
            menu.addAction("打开 A 中的所在文件夹").triggered.connect(lambda: self._open_folder(e["path_a"]))
        if e["path_b"]:
            menu.addAction("打开 B 中的文件").triggered.connect(lambda: self._open_file(e["path_b"]))
            menu.addAction("打开 B 中的所在文件夹").triggered.connect(lambda: self._open_folder(e["path_b"]))
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _on_double_click(self, index):
        r = index.row()
        ni = self.table.item(r, COL_NAME)
        if ni is None: return
        idx = ni.data(Qt.ItemDataRole.UserRole)
        if idx is None or idx >= len(self.diff_entries): return
        e = self.diff_entries[idx]
        path = e["path_a"] or e["path_b"]
        if path: self._open_file(path)

    def _open_file(self, path):
        if os.path.exists(path):
            try: os.startfile(path)
            except Exception as e: QMessageBox.warning(self, "错误", str(e))

    def _open_folder(self, path):
        if os.path.exists(path):
            try:
                import subprocess
                subprocess.Popen(['explorer', '/select,', os.path.normpath(path)])
            except Exception as e: QMessageBox.warning(self, "错误", str(e))

    def _confirm_operation(self, operation, files, dest=""):
        counts = {"A": 0, "B": 0}
        lines = []
        for path, size, source in files:
            side = "A" if os.path.abspath(source) == os.path.abspath(self.dir_a) else "B"
            counts[side] += 1
            lines.append(f"[{side}] {path}（{format_size(size)}）")
        dialog = QMessageBox(self)
        dialog.setWindowTitle("确认" + operation)
        dialog.setIcon(QMessageBox.Icon.Question)
        total_size = format_size(sum(size for _, size, _ in files))
        text = f"即将{operation} {len(files)} 个文件（{total_size}）\n包括 A 中 {counts['A']} 个、B 中 {counts['B']} 个。"
        if operation == "删除":
            text += "\n文件将移至回收站；移入失败会保留原文件并报告原因。"
        else:
            text += f"\n移到这个文件夹：{dest}\n先创建原文件夹同名子文件夹，再保留内部结构；重名文件会在名称后加数字。"
        dialog.setText(text)
        preview = "\n".join(lines[:3])
        if len(lines) > 3:
            preview += f"\n…另有 {len(lines) - 3} 个文件，展开详细信息可查看完整清单。"
        dialog.setInformativeText("请核对待处理清单。另一边未勾选的文件会保留。\n\n" + preview)
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setDetailedText("\n".join(lines))
        dialog.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        dialog.setDefaultButton(QMessageBox.StandardButton.No)
        dialog.button(QMessageBox.StandardButton.Yes).setText("确认" + operation)
        dialog.button(QMessageBox.StandardButton.No).setText("返回检查")
        return dialog.exec() == QMessageBox.StandardButton.Yes

    def _start_delete(self):
        if self._is_busy():
            return
        files = self._get_selected_files()
        if not files:
            QMessageBox.warning(self, "请选择文件", "请先勾选待删除的文件。")
            return
        if self._confirm_operation("删除", files):
            self._begin_operation("删除", files)

    def _begin_operation(self, operation, files, dest=""):
        if self._is_busy() or getattr(self, '_closing', False):
            return
        previous = {record['path']: record.get('source_snapshot') for record in self._last_results
                    if record.get('source_snapshot')}
        self._last_operation = operation
        self._last_cancelled = False
        self._operation_files = list(files)
        self._operation_dest = dest
        self._last_results = []
        self._live_record_map = {}
        self._operation_file_meta = {path: (size, source) for path, size, source in files}
        self._applied_successes = set()
        self._removed_paths = set()
        self._operation_lookup = {}
        for idx, entry in enumerate(self.diff_entries):
            for side, key in (("A", "path_a"), ("B", "path_b")):
                if entry[key]:
                    path_key = os.path.abspath(entry[key])
                    self._operation_lookup.setdefault(path_key, []).append((idx, side))
        self._set_del_ui(True)
        self.results_btn.setEnabled(False)
        worker = DeleteThread(files) if operation == "删除" else MoveThread(files, dest)
        worker.source_snapshots = {path: self._scan_snapshots.get(path) or previous.get(path)
                                   for path, _, _ in files}
        worker.history_parent_id = getattr(self, '_next_history_parent_id', None)
        self._next_history_parent_id = None
        if operation == "删除":
            self.delete_thread = worker
            worker.finished.connect(self._on_delete_finished)
        else:
            self.move_thread = worker
            worker.finished.connect(self._on_move_finished)
        worker.file_result.connect(self._on_operation_file_result)
        worker.progress.connect(lambda done, total: self.progress_bar.setValue(int(done / total * 100)) if total else None)
        worker.error.connect(self._on_operation_error)
        self.status_label.setText(f"正在{operation} {len(files)} 个待处理文件…")
        worker.start()

    def _on_operation_file_result(self, path, target, status, reason):
        # Store the live result as well as reading the worker's complete report at finish.
        record = self._live_record_map.get(path)
        if record is None:
            source = self._operation_file_meta.get(path, (0, ""))
            record = dict(path=path, size=source[0], source_dir=source[1])
            self._last_results.append(record)
            self._live_record_map[path] = record
        record.update(target=target, status=status, reason=reason)
        if status == "成功":
            self._apply_successful_file(path, refresh=False)
        if not self._success_refresh_pending:
            self._success_refresh_pending = True
            QTimer.singleShot(60, self._flush_successful_updates)

    def _apply_successful_file(self, path, refresh=True):
        key = os.path.abspath(path)
        applied = getattr(self, '_applied_successes', set())
        if key in applied:
            return
        applied.add(key)
        self._applied_successes = applied
        lookup = getattr(self, '_operation_lookup', {})
        affected = lookup.get(key)
        if affected is None:
            affected = [(idx, side) for idx, entry in enumerate(self.diff_entries)
                        for side, field in (("A", "path_a"), ("B", "path_b"))
                        if entry[field] and os.path.abspath(entry[field]) == key]
        for idx, side in affected:
            entry = self.diff_entries[idx]
            path_field, size_field = ("path_a", "size_a") if side == "A" else ("path_b", "size_b")
            entry[path_field], entry[size_field] = "", 0
            self._selected_sides.get(idx, set()).discard(side)
            if not self._selected_sides.get(idx):
                self._selected_sides.pop(idx, None)
            if entry["path_a"] or entry["path_b"]:
                entry["status"] = STATUS_ONLY_IN_A if entry["path_a"] else STATUS_ONLY_IN_B
                entry["reason"] = "另一边的文件已移动或删除，这一边的文件仍保留。"
        self._removed_paths.add(key)
        if refresh:
            self._success_refresh_pending = True
            self._flush_successful_updates()

    def _flush_successful_updates(self):
        if not self._success_refresh_pending:
            return
        self._success_refresh_pending = False
        self.scan_results_a = [item for item in self.scan_results_a
                               if os.path.abspath(item[0]) not in self._removed_paths]
        self.scan_results_b = [item for item in self.scan_results_b
                               if os.path.abspath(item[0]) not in self._removed_paths]
        self.dir_a_label.setText(f"当前 {len(self.scan_results_a):,} 个文件")
        self.dir_b_label.setText(f"当前 {len(self.scan_results_b):,} 个文件")
        self._rebuild_folder_filter()
        self._apply_filters()
        operation_status = self._last_operation + " · " + summarize_results(self._last_results)
        self._update_summary()
        if self._operation_busy:
            self.status_label.setText(operation_status)

    def _finish_operation(self, thread):
        self._last_history_id = getattr(thread, 'history_id', None)
        if thread is not None:
            self._retired_threads = [old for old in self._retired_threads if old.isRunning()]
            self._retired_threads.append(thread)
        cancelled = bool(getattr(thread, 'cancelled', getattr(thread, '_cancelled', False)))
        self._last_cancelled = cancelled
        records = [dict(record) for record in getattr(thread, 'results', self._last_results)]
        for record in records:
            if record.get('status') == '成功':
                self._apply_successful_file(record['path'], refresh=False)
        self._success_refresh_pending = True
        self._flush_successful_updates()
        self._last_results = records
        remember_result(self._last_operation, self._last_history_id, completion_text(records, cancelled))
        self._set_del_ui(False)
        self.results_btn.setEnabled(bool(records))
        self.status_label.setText(self._last_operation + " · " + summarize_results(records, cancelled))
        self.status_bar.showMessage(self.status_label.text())
        self._update_selection_label()
        self._show_last_results()

    def _on_delete_finished(self, success, fail, errors=None, permanent_candidates=None):
        worker = self.delete_thread
        self.delete_thread = None
        self._finish_operation(worker)

    def _on_operation_error(self, message):
        worker = self.delete_thread or self.move_thread
        records = getattr(worker, 'results', [])
        done_paths = {row['path'] for row in records}
        for path, size, source in self._operation_files:
            if path not in done_paths:
                records.append(dict(path=path, size=size, source_dir=source,
                                    target='', status='失败', reason='任务异常中断：' + message))
        self.delete_thread = None
        self.move_thread = None
        self._finish_operation(worker)

    def _show_last_results(self):
        if self._last_results and not getattr(self, '_closing', False):
            OperationResultsDialog(self._last_operation + "结果", self._last_results, self,
                                   retry_callback=self._retry_failed, cancelled=self._last_cancelled).exec()

    def _retry_failed(self, records):
        if self._operation_busy:
            return
        self._next_history_parent_id = getattr(self, '_last_history_id', None)
        failed = [row for row in records if row.get('status') == '失败']
        files = [(row['path'], row.get('size', 0), row.get('source_dir', '')) for row in failed]
        if not files:
            return
        operation = self._last_operation
        dest = failed[0].get('dest_dir') or self._operation_dest
        if self._confirm_operation(operation, files, dest):
            self._begin_operation(operation, files, dest)
        else:
            self._next_history_parent_id = None

    def _browse_move_dest(self):
        p = select_directory(
            self, "选择文件要移到的文件夹", self.move_dest_edit.text().strip())
        if p:
            self._set_move_dest(p)

    def _set_move_dest(self, path):
        if not os.path.isdir(path):
            return
        path = os.path.normpath(os.path.abspath(path))
        remember_directory(path)
        self.move_dest_edit.setText(path)

    def _start_move(self):
        if self._is_busy():
            return
        dest = self.move_dest_edit.text().strip()
        if not dest or not os.path.isdir(dest):
            QMessageBox.warning(self, "请选择文件夹", "请先选择文件要移到的文件夹，并确认它可以访问。")
            return
        files = self._get_selected_files()
        if not files:
            QMessageBox.warning(self, "请选择文件", "请先勾选待移动的文件。")
            return
        if self._confirm_operation("移动", files, dest):
            self._begin_operation("移动", files, dest)

    def _on_move_finished(self, success, fail):
        worker = self.move_thread
        self.move_thread = None
        self._finish_operation(worker)

    def _set_del_ui(self, active):
        self._operation_busy = active
        self._set_ui_state(active)
        self._set_action_enabled(not active and bool(self.diff_entries))
        self.table.setEnabled(not active)
        self.name_filter_edit.setEnabled(not active)
        self.type_filter_combo.setEnabled(not active)
        self.selected_only_cb.setEnabled(not active)
        self.folder_combo.setEnabled(not active and bool(self.diff_entries))
        for key in _FILTER_KEYS:
            getattr(self, f"filter_{key.lower()}_btn").setEnabled(not active and bool(self.diff_entries))
        self._update_selection_label()

    def _set_move_ui(self, active):
        self._set_del_ui(active)

    def _set_ui_state(self, busy):
        self._scan_busy = busy
        self.dir_a_edit.setEnabled(not busy); self.dir_b_edit.setEnabled(not busy)
        self.browse_a_btn.setEnabled(not busy); self.browse_b_btn.setEnabled(not busy)
        self.min_spin.setEnabled(not busy); self.max_spin.setEnabled(not busy)
        self.min_unit.setEnabled(not busy); self.max_unit.setEnabled(not busy)
        self.ext_include_edit.setEnabled(not busy); self.ext_exclude_edit.setEnabled(not busy)
        self.scan_btn.setEnabled(not busy)
        self.skip_hash_cb.setEnabled(not busy)
        self.advanced_btn.setEnabled(not busy)
        self.cleanup_btn.setEnabled(not busy)
        self.move_dest_edit.setEnabled(not busy)
        self._update_fill_actions()
        for control in (self.scan_btn, self.advanced_btn, self.scope_label):
            control.setVisible(not busy)
        self.status_label.setVisible(busy)
        self.progress_bar.setVisible(busy); self.cancel_btn.setVisible(busy)
        if busy: self.progress_bar.setValue(0)

    def _cancel_operation(self):
        if self.fill_prepare_thread is not None:
            self.fill_prepare_thread.cancel()
        for t in [self.scan_thread, self.compare_thread, self.delete_thread, self.move_thread, self.fill_thread, self.fill_check_thread]:
            if t and t.isRunning(): t.cancel()

    def closeEvent(self, event):
        self._closing = True
        cancel_and_wait_for_threads(
            [self.scan_thread, self.compare_thread,
              self.delete_thread, self.move_thread, self.fill_thread, self.fill_prepare_thread, self.fill_check_thread, *self._retired_threads],
            self.status_bar.showMessage,
        )
        event.accept()



if __name__ == "__main__":
    from PyQt6.QtWidgets import QApplication
    import sys
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    w = DiffWindow()
    w.show()
    sys.exit(app.exec())
