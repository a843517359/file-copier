"""
File Copy Tool — 按大小过滤选择拷贝文件，支持重复文件识别
Python + PyQt6 — 重复文件识别与多目录比对模块
"""
import sys
import os
import ctypes
from ctypes import wintypes
import shutil
import xxhash
import send2trash
import subprocess
from pathlib import Path
from typing import Optional
import time
import threading
from concurrent.futures import wait, FIRST_COMPLETED

from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QPushButton, QLineEdit, QLabel, QTableWidget, QTableWidgetItem,
    QHeaderView, QProgressBar, QFileDialog, QComboBox, QMessageBox,
    QGroupBox, QGridLayout, QAbstractItemView, QStatusBar,
    QDialog, QScrollArea, QCheckBox, QFrame, QDialogButtonBox,
    QMenu, QListWidget, QListWidgetItem, QDoubleSpinBox, QSizePolicy,
)
from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtGui import QFont, QBrush, QColor

from utils import SIZE_UNITS, UNIT_TO_BYTES, parse_size, format_size, format_count
from recent_dirs import select_directory, select_directories, remember_directory
from app_runtime import cancel_and_wait_for_threads, get_app_data_dir
from disk_utils import GLOBAL_HASH_WORKERS, LARGE_FILE_HASH_THRESHOLD, StorageAwareHashExecutor
from theme import make_header, icon, attach_empty_state, card
from directory_widgets import PathLineEdit
from photo_preview import add_group_thumbnail
from operation_results import (OperationResultsDialog, describe_file_error,
                               summarize_results)
from operation_history import record_operation
from file_identity import (FileChangedError, snapshot_file, snapshot_from_stat,
                           same_snapshot, require_snapshot, lookup_snapshot)
from task_guard import reserve_paths, TaskConflictError, normalize_path
from cleanup_safety import (retained_read_paths, validate_retained_candidates,
                            build_retained_candidates, CleanupSafetyError,
                            is_size_only_group, SuspectedDuplicateMismatch,
                            verify_retained_content)


def _retained_record(mapping, path):
    if not isinstance(mapping, dict):
        return None
    return mapping.get(normalize_path(path), [])


def _suspected_cleanup_notice(retained):
    count = sum(any(candidate.get('size_only') for candidate in candidates)
                for candidates in (retained or {}).values())
    if not count:
        return ''
    return (f'\n\n其中 {count} 个文件仅大小相同。将逐个与保留文件核对完整内容，'
            '内容不同或无法核对时会保留原文件。检查大文件可能需要一些时间。')


def _group_panel(suspected=False):
    """Space-efficient group header and rows, including the copy selection dialog."""
    box = QGroupBox()
    border = '#E7CC95' if suspected else '#DCE5EE'
    box.setStyleSheet(
        'QGroupBox { background: #FFFFFF; border: 1px solid ' + border +
        '; border-radius: 12px; margin: 0; padding: 0; }')
    layout = QVBoxLayout(box)
    layout.setContentsMargins(14, 10, 14, 12)
    layout.setSpacing(7)
    return box, layout


def _scope_heading(layout, title, glyph, tone):
    mark = QLabel()
    mark.setPixmap(icon(glyph, tone, 18).pixmap(18, 18))
    layout.addWidget(mark)
    label = QLabel(title)
    label.setObjectName('sectionTitle')
    layout.addWidget(label)


def _file_decision(label, selected, action):
    label.setText(action if selected else '保留')
    colors = ('#FFF0EB', '#A8442F') if selected else ('#E4F5EF', '#146A59')
    label.setStyleSheet(
        f'background: {colors[0]}; color: {colors[1]}; border-radius: 5px;'
        'font-size: 12px; font-weight: 600; padding: 3px 8px;')


class _FilePathCheckBox(QCheckBox):
    """Keep long paths readable without forcing the result cards wider."""

    def __init__(self, path, parent=None):
        super().__init__(path, parent)
        self._display_path = path
        self.setToolTip(path)
        self.setMinimumWidth(80)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        label = self.fontMetrics().elidedText(
            self._display_path, Qt.TextElideMode.ElideMiddle, max(40, self.width() - 28))
        self.setText(label.replace('&', '&&'))


# Crash markers are plain text. Digest files from older releases are ignored.
def _legacy_app_directory() -> str:
    entry = sys.executable if getattr(sys, "frozen", False) else __file__
    return os.path.dirname(os.path.abspath(entry))


_MEDIUM_SAMPLE_THRESHOLD = 128 * 1024 * 1024
_MEDIUM_SAMPLE_POINTS = 5
_MEDIUM_SAMPLE_BYTES = 512 * 1024
_LARGE_SAMPLE_POINTS = 9
_LARGE_SAMPLE_BYTES = 1024 * 1024

# ── 崩溃追踪：每个哈希 worker 持有一个正在处理文件标记 ──
_CRASH_LOG = os.path.join(_legacy_app_directory(), "_hash_crash.txt")
_HASH_MARKER_DIR = os.path.join(get_app_data_dir(), "hash-inflight")
_SKIP_PATHS: set[str] = set()  # 已知会导致崩溃的文件路径


def _skip_path_key(path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


def _process_is_running(pid: int) -> bool:
    """Keep a marker whenever liveness cannot be determined reliably."""
    if not 0 < pid <= 0xFFFFFFFF:
        return False
    if pid == os.getpid():
        return True
    if os.name == 'nt':
        # SYNCHRONIZE is sufficient to test whether the handle is signalled.
        # os.kill(pid, 0) is not a read-only probe on Windows.
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x00100000, False, pid)
        if not handle:
            # ERROR_INVALID_PARAMETER indicates that no process has this PID.
            return ctypes.get_last_error() != 87
        try:
            return kernel.WaitForSingleObject(handle, 0) != 0
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _load_skip_list() -> None:
    """加载死亡进程遗留的哈希标记，并兼容旧版崩溃日志。"""
    global _SKIP_PATHS

    # 兼容旧版本的单文件记录。
    try:
        with open(_CRASH_LOG, "r", encoding="utf-8") as f:
            for line in f:
                path = line.strip()
                if path:
                    _SKIP_PATHS.add(_skip_path_key(path))
        os.remove(_CRASH_LOG)
    except (FileNotFoundError, OSError):
        pass

    try:
        os.makedirs(_HASH_MARKER_DIR, exist_ok=True)
        for entry in os.scandir(_HASH_MARKER_DIR):
            if not entry.is_file() or not entry.name.endswith(".txt"):
                continue
            try:
                pid = int(entry.name.split("-", 1)[0])
            except (ValueError, IndexError):
                continue
            # 当前 PID 的文件只可能来自 PID 复用后的旧进程；本函数仅在
            # 模块初始化时调用，此时当前进程还没有启动任何哈希任务。
            if pid != os.getpid() and _process_is_running(pid):
                continue
            try:
                with open(entry.path, "r", encoding="utf-8") as marker:
                    path = marker.read().strip()
                if path:
                    _SKIP_PATHS.add(_skip_path_key(path))
                os.remove(entry.path)
            except OSError:
                continue
    except OSError:
        pass


def _mark_hash_started(path: str) -> str:
    """Persist the file currently owned by this hashing worker."""
    temp_path = ""
    try:
        os.makedirs(_HASH_MARKER_DIR, exist_ok=True)
        marker_name = f"{os.getpid()}-{threading.get_ident()}.txt"
        marker_path = os.path.join(_HASH_MARKER_DIR, marker_name)
        temp_path = f"{marker_path}.{time.time_ns()}.tmp"
        with open(temp_path, "w", encoding="utf-8") as marker:
            marker.write(os.path.abspath(path))
        os.replace(temp_path, marker_path)
        return marker_path
    except OSError:
        if temp_path:
            try:
                os.remove(temp_path)
            except OSError:
                pass
        return ""


def _clear_hash_marker(marker_path: str) -> None:
    if not marker_path:
        return
    try:
        os.remove(marker_path)
    except OSError:
        pass


def compute_file_hash(filepath: str, cancel_event: threading.Event = None) -> str:
    """Stream a fresh xxHash128 digest, checking the file identity throughout."""
    abspath = os.path.abspath(filepath)

    # 已知会导致崩溃的文件 → 跳过
    if _skip_path_key(abspath) in _SKIP_PATHS:
        return ""

    if cancel_event and cancel_event.is_set():
        return ""
    try:
        initial = snapshot_file(abspath)
    except (OSError, FileChangedError):
        return ""

    marker_path = _mark_hash_started(abspath)
    try:
        h = xxhash.xxh128()
        with open(filepath, "rb") as f:
            if not same_snapshot(initial, snapshot_from_stat(os.fstat(f.fileno()))):
                return ""
            while True:
                if cancel_event and cancel_event.is_set():
                    return ""
                chunk = f.read(8 * 1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
            if not same_snapshot(initial, snapshot_from_stat(os.fstat(f.fileno()))):
                return ""
        if not same_snapshot(initial, snapshot_file(abspath)):
            return ""
        return h.hexdigest()
    except (OSError, FileChangedError):
        return ""
    finally:
        _clear_hash_marker(marker_path)


def _build_partial_sample_plan(file_size: int, head_bytes: int = 4096,
                               tail_bytes: int = 4096):
    """Return (profile, offset/length pairs) for adaptive sampling."""
    if file_size <= head_bytes + tail_bytes:
        return "full-small-v2", [(0, file_size)]

    if file_size < _MEDIUM_SAMPLE_THRESHOLD:
        return (
            f"edges-v2:{head_bytes}:{tail_bytes}",
            [(0, head_bytes), (file_size - tail_bytes, tail_bytes)],
        )

    if file_size < LARGE_FILE_HASH_THRESHOLD:
        point_count = _MEDIUM_SAMPLE_POINTS
        sample_bytes = _MEDIUM_SAMPLE_BYTES
    else:
        point_count = _LARGE_SAMPLE_POINTS
        sample_bytes = _LARGE_SAMPLE_BYTES

    last_offset = max(0, file_size - sample_bytes)
    offsets = [
        round(index * last_offset / (point_count - 1))
        for index in range(point_count)
    ]
    profile = f"multipoint-v2:{point_count}:{sample_bytes}"
    return profile, [(offset, sample_bytes) for offset in offsets]


def compute_partial_hash(filepath: str, head_bytes: int = 4096,
                         tail_bytes: int = 4096,
                         cancel_event: threading.Event = None) -> str:
    """计算自适应取样哈希（xxh128），用于快速排除非重复文件。
    小文件读取首尾；中大型文件读取均匀分布的多个数据块。
    """
    abspath = os.path.abspath(filepath)
    if cancel_event and cancel_event.is_set():
        return ""
    try:
        initial = snapshot_file(abspath)
        file_size = initial['size']
        _, sample_plan = _build_partial_sample_plan(
            file_size, head_bytes, tail_bytes)
        # Re-read samples too: an old sample can hide a newly matching file
        # before it ever reaches the fresh, complete comparison.

        h = xxhash.xxh128()
        with open(abspath, "rb") as f:
            if not same_snapshot(initial, snapshot_from_stat(os.fstat(f.fileno()))):
                return ""
            for offset, length in sample_plan:
                if cancel_event and cancel_event.is_set():
                    return ""
                f.seek(offset, os.SEEK_SET)
                h.update(offset.to_bytes(8, "little", signed=False))
                h.update(f.read(length))
            if not same_snapshot(initial, snapshot_from_stat(os.fstat(f.fileno()))):
                return ""
        if not same_snapshot(initial, snapshot_file(abspath)):
            return ""
        return h.hexdigest()
    except (OSError, FileChangedError):
        return ""


_load_skip_list()


# ═══════════════════════════════════════════════════════
#  重复文件管理对话框
# ═══════════════════════════════════════════════════════

class DuplicateDialog(QDialog):
    """展示重复文件分组，支持每组的首/末快速选择和全选/全不选"""

    def __init__(self, groups: list[dict], source_dir: str,
                 all_count: int, prev_checked: set[int], parent=None):
        """
        groups: [{"hash": str, "files": [(idx, rel_path, size), ...]}, ...]
        prev_checked: 之前已勾选的行号集合，用于初始化复选框状态
        """
        super().__init__(parent)
        self.groups = groups
        self.source_dir = source_dir
        self.prev_checked = prev_checked

        self.setWindowTitle("重复文件管理")
        self.setMinimumSize(880, 600)
        self.resize(1000, 720)

        self._checkboxes: list[tuple[int, QCheckBox]] = []  # (row_index, checkbox)
        self._all_group_cbs: list[list[tuple[int, QCheckBox]]] = []  # per-group checkbox lists
        self._size_by_row = {row: size for group in groups
                             for row, _, size in group['files']}
        self._build_ui()

    # ── 构建 UI ───────────────────────────────────

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        layout.setContentsMargins(22, 18, 22, 16)
        layout.addWidget(make_header(
            "复制文件", "选择要复制的重复文件",
            "只复制勾选的文件。更改选择不会删除原文件。"))

        # ─── 顶栏 ───
        top = QHBoxLayout()
        top.setSpacing(8)
        dup_count = sum(len(g["files"]) for g in self.groups)
        group_count = len(self.groups)
        count_label = QLabel(f"{group_count} 组重复 · {dup_count} 个文件")
        count_label.setObjectName('sectionTitle')
        top.addWidget(count_label)

        top.addStretch()

        self.keep_first_all_btn = QPushButton("每组只复制第一个")
        top.addWidget(self.keep_first_all_btn)

        self.keep_last_all_btn = QPushButton("每组只复制最后一个")
        top.addWidget(self.keep_last_all_btn)
        top.addSpacing(10)

        self.select_all_btn = QPushButton("全选")
        self.select_all_btn.setProperty('role', 'ghost')
        top.addWidget(self.select_all_btn)

        self.deselect_all_btn = QPushButton("取消全选")
        self.deselect_all_btn.setProperty('role', 'ghost')
        top.addWidget(self.deselect_all_btn)
        layout.addLayout(top)

        # ─── 可滚动分组区 ───
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)

        scroll_content = QWidget()
        scroll_content.setStyleSheet("background: transparent;")
        self._groups_layout = QVBoxLayout(scroll_content)
        self._groups_layout.setContentsMargins(0, 0, 4, 0)
        self._groups_layout.setSpacing(12)

        for idx, group in enumerate(self.groups):
            self._groups_layout.addWidget(self._build_group_widget(idx, group))
        self._groups_layout.addStretch()

        scroll.setWidget(scroll_content)
        layout.addWidget(scroll, stretch=1)

        # ─── 底部按钮 ───
        btn_layout = QHBoxLayout()
        self.selection_label = QLabel()
        self.selection_label.setStyleSheet("color: #087567; font-size: 13px; font-weight: 600;")
        btn_layout.addWidget(self.selection_label)
        btn_layout.addStretch()
        cancel_btn = QPushButton("取消")
        cancel_btn.setMinimumWidth(88)
        apply_btn = QPushButton("应用选择")
        apply_btn.setIcon(icon("check", "#FFFFFF"))
        apply_btn.setMinimumWidth(126)
        apply_btn.setProperty("role", "primary")
        btn_layout.addWidget(cancel_btn)
        btn_layout.addWidget(apply_btn)
        layout.addLayout(btn_layout)

        # 信号
        self.keep_first_all_btn.clicked.connect(self._on_keep_first_all)
        self.keep_last_all_btn.clicked.connect(self._on_keep_last_all)
        self.select_all_btn.clicked.connect(self._on_select_all)
        self.deselect_all_btn.clicked.connect(self._on_deselect_all)
        cancel_btn.clicked.connect(self.reject)
        apply_btn.clicked.connect(self.accept)
        for _, cb in self._checkboxes:
            cb.toggled.connect(self._update_selection_summary)
        self._update_selection_summary()

    def _update_selection_summary(self):
        kept = [row for row, cb in self._checkboxes if cb.isChecked()]
        size = sum(self._size_by_row.get(row, 0) for row in kept)
        self.selection_label.setText(
            f'将复制 {len(kept)} 个 · {format_size(size)}'
            f' · 不复制 {len(self._checkboxes) - len(kept)} 个（原文件仍保留）')

    def _build_group_widget(self, group_idx: int, group: dict) -> QGroupBox:
        file_count = len(group["files"])
        total_size = sum(s for _, _, s in group["files"])
        gb, layout = _group_panel()

        # 操作按钮行
        op_row = QHBoxLayout()
        title = QLabel(f"重复组 {group_idx + 1:02d}")
        title.setObjectName('sectionTitle')
        op_row.addWidget(title)
        hash_label = QLabel("内容相同")
        hash_label.setObjectName('badge')
        op_row.addWidget(hash_label, alignment=Qt.AlignmentFlag.AlignVCenter)
        details = QLabel(f"{file_count} 个文件 · {format_size(total_size)}")
        details.setObjectName('muted')
        op_row.addWidget(details)
        op_row.addStretch()
        first_btn = QPushButton("只复制第一个")
        first_btn.setMinimumHeight(30)
        last_btn = QPushButton("只复制最后一个")
        last_btn.setMinimumHeight(30)
        op_row.addWidget(first_btn)
        op_row.addWidget(last_btn)
        layout.addLayout(op_row)

        # 文件列表（QCheckBox 纵向排列）
        files_layout = QVBoxLayout()
        files_layout.setSpacing(3)

        group_cbs: list[tuple[int, QCheckBox]] = []
        scanned = getattr(self.parent(), 'scan_results', ())
        album = {idx: scanned[idx][0] if 0 <= idx < len(scanned) else os.path.join(self.source_dir, rel)
                 for idx, rel, _ in group['files']}
        for file_idx, (row_idx, rel_path, size) in enumerate(group["files"]):
            row = QFrame()
            row.setObjectName('copyCandidate')
            row.setStyleSheet("QFrame#copyCandidate { background: #F5F8FC; border: 0; border-radius: 7px; }")
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(10, 4, 12, 4)
            row_layout.setSpacing(10)
            cb = _FilePathCheckBox('复制此文件 · ' + rel_path)
            cb.setToolTip(album[row_idx])
            cb.setChecked(row_idx in self.prev_checked)
            add_group_thumbnail(row_layout, album[row_idx], album)
            row_layout.addWidget(cb, 1)
            size_label = QLabel(format_size(size))
            size_label.setObjectName('muted')
            row_layout.addWidget(size_label)
            files_layout.addWidget(row)
            group_cbs.append((row_idx, cb))

        self._checkboxes.extend(group_cbs)
        self._all_group_cbs.append(group_cbs)
        layout.addLayout(files_layout)

        # 组内快速选择信号
        first_btn.clicked.connect(lambda: self._set_group_check(group_cbs, keep_first=True))
        last_btn.clicked.connect(lambda: self._set_group_check(group_cbs, keep_first=False))

        return gb

    @staticmethod
    def _set_group_check(cbs: list[tuple[int, QCheckBox]], keep_first: bool):
        """组内快速选择：keep_first=True 勾选第一个，否则勾选最后一个"""
        for i, (_, cb) in enumerate(cbs):
            if keep_first:
                cb.setChecked(i == 0)
            else:
                cb.setChecked(i == len(cbs) - 1)

    def _on_select_all(self):
        for _, cb in self._checkboxes:
            cb.setChecked(True)

    def _on_deselect_all(self):
        for _, cb in self._checkboxes:
            cb.setChecked(False)

    def _on_keep_first_all(self):
        """所有组统一保留第一个文件"""
        for group_cbs in self._all_group_cbs:
            self._set_group_check(group_cbs, keep_first=True)

    def _on_keep_last_all(self):
        """所有组统一保留最后一个文件"""
        for group_cbs in self._all_group_cbs:
            self._set_group_check(group_cbs, keep_first=False)

    def get_selections(self) -> dict[int, bool]:
        return {row_idx: cb.isChecked() for row_idx, cb in self._checkboxes}


# ═══════════════════════════════════════════════════════
#  后台线程 — 哈希计算
# ═══════════════════════════════════════════════════════

class _HashWorker(QThread):
    """Shared, bounded scheduling for the sample and full-content stages."""
    progress = pyqtSignal(str, int, int, int)
    current_file = pyqtSignal(str)

    def __init__(self, files):
        super().__init__()
        self.files = files
        self._cancelled = False
        self._paused = False
        self._pause_cond = threading.Condition()
        self._cancel_event = threading.Event()

    def cancel(self):
        with self._pause_cond:
            self._cancelled = True
            self._cancel_event.set()
            self._paused = False
            self._pause_cond.notify_all()

    def pause(self):
        with self._pause_cond:
            if self._cancelled:
                return
            self._paused = True
            # Interrupt at the next chunk. No paused worker occupies a disk
            # slot; only unfinished files need to be read again upon resume.
            self._cancel_event.set()

    def resume(self):
        with self._pause_cond:
            if self._paused and not self._cancelled:
                self._cancel_event = threading.Event()
            self._paused = False
            self._pause_cond.notify_all()

    def is_paused(self) -> bool:
        with self._pause_cond:
            return self._paused

    def _pause_checkpoint(self):
        """Only the coordinator waits. Never hold a shared disk lane while paused."""
        if self._paused:
            with self._pause_cond:
                self._pause_cond.wait_for(lambda: not self._paused or self._cancelled)
        return not self._cancelled

    def _hash_checked(self, idx, function, args, cancel_event):
        return function(self.files[idx][0], *args, cancel_event)

    def _hash_stage(self, indices, partial):
        paths = [self.files[idx][0] for idx in indices]
        large_paths = [] if partial else [
            self.files[idx][0] for idx in indices
            if self.files[idx][1] >= LARGE_FILE_HASH_THRESHOLD
        ]
        function = compute_partial_hash if partial else compute_file_hash
        args = (4096, 4096) if partial else ()
        total = len(indices)
        completed = next_item = 0
        interrupted = []
        pending = {}
        with StorageAwareHashExecutor(paths, large_paths) as executor:
            stage = ('初步检查' if partial else '比较文件内容') + ' · ' + executor.description
            base, weight = (0, 60) if partial else (60, 40)
            self.progress.emit(stage, 0, total, base)
            limit = 2 * min(GLOBAL_HASH_WORKERS, executor.total_workers)
            try:
                while next_item < total or interrupted or pending:
                    with self._pause_cond:
                        self._pause_cond.wait_for(lambda: not self._paused or self._cancelled)
                        if self._cancelled:
                            return
                        token = self._cancel_event
                    while len(pending) < limit and (interrupted or next_item < total):
                        if token.is_set():
                            break
                        if interrupted:
                            idx = interrupted.pop()
                        else:
                            idx = indices[next_item]
                            next_item += 1
                        future = executor.submit(self.files[idx][0], self._hash_checked,
                                                 idx, function, args, token)
                        pending[future] = (idx, token)
                    if not pending:
                        continue
                    done, _ = wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
                    for future in done:
                        idx, job_token = pending.pop(future)
                        try:
                            digest = future.result()
                        except Exception:
                            digest = ''
                        if not digest and job_token.is_set():
                            interrupted.append(idx)
                            continue
                        completed += 1
                        self.current_file.emit(os.path.abspath(self.files[idx][0]))
                        self.progress.emit(stage, completed, total,
                                           base + int(completed / total * weight))
                        if digest:
                            yield idx, digest
            finally:
                for future in pending:
                    future.cancel()

    def _content_groups(self, size_groups, cross_directory=False):
        indices = [idx for members in size_groups.values() for idx in members]
        sampled = {}
        for idx, digest in self._hash_stage(indices, partial=True):
            sampled.setdefault((self.files[idx][1], digest), []).append(idx)
        if self._cancelled:
            return {}
        candidates = []
        for members in sampled.values():
            if len(members) < 2:
                continue
            if cross_directory:
                roots = {os.path.normcase(os.path.normpath(self.files[idx][2]))
                         for idx in members}
                if len(roots) < 2:
                    continue
            candidates.extend(members)
        if not candidates:
            self.progress.emit('初步检查完成', len(indices), len(indices), 100)
            return {}
        groups = {}
        for idx, digest in self._hash_stage(candidates, partial=False):
            groups.setdefault(digest, []).append(idx)
        return groups


class HashThread(_HashWorker):
    """后台哈希计算线程，识别重复文件并构建分组"""
    finished = pyqtSignal(set, list)
    error = pyqtSignal(str)

    def __init__(self, files: list, source_dir: str, source_roots=None):
        super().__init__(files)
        self.source_dir = source_dir
        self.source_roots = source_roots
        if source_roots is not None and len(source_roots) != len(files):
            raise ValueError('文件清单与来源目录数量不匹配。')
        self._multiple_roots = len({os.path.normcase(os.path.normpath(root))
                                    for root in (source_roots or [])}) > 1

    def _display_path(self, idx, path):
        root = self.source_roots[idx] if self.source_roots else self.source_dir
        if root and not self._multiple_roots:
            try:
                return os.path.relpath(path, root)
            except ValueError:
                pass
        return os.path.abspath(path)

    def run(self):
        try:
            roots = ([self.source_dir] if self.source_dir else []) + [path for path, _ in self.files]
            with reserve_paths(read_paths=roots, owner=getattr(self, 'task_owner', '重复文件检查'), operation='比较文件内容'):
                self._run_reserved()
        except Exception as error:
            self.error.emit(str(error))

    def _run_reserved(self):
        try:
            # ═══════════════════════════════════════════════
            #  第 1 级：精确大小分组（成本 ≈ 0）
            # ═══════════════════════════════════════════════
            size_map: dict[int, list[int]] = {}
            for idx, (_, size) in enumerate(self.files):
                size_map.setdefault(size, []).append(idx)

            same_size_groups = {
                sz: indices for sz, indices in size_map.items()
                if len(indices) >= 2
            }
            if not same_size_groups:
                self.progress.emit("无需检查内容", 0, 0, 100)
                self.finished.emit(set(), [])
                return

            hash_map = self._content_groups(same_size_groups)
            if self._cancelled:
                self.finished.emit(set(), [])
                return

            # ── 构建结果分组 ──
            groups, dup_indices = self._build_groups_from_full(
                hash_map)
            self.finished.emit(dup_indices, groups)

        except Exception as e:
            self.error.emit(str(e))

    def _build_groups_from_full(self, hash_map):
        """从完整哈希构建重复分组"""
        groups = []
        dup_indices: set[int] = set()
        for h, indices in hash_map.items():
            if len(indices) < 2:
                continue
            group_files = []
            for idx in indices:
                path, size = self.files[idx]
                rel_path = self._display_path(idx, path)
                group_files.append((idx, rel_path, size))
            for idx in indices[1:]:
                dup_indices.add(idx)
            groups.append({
                "hash": h,
                "files": sorted(group_files, key=lambda x: x[1]),
            })
        groups.sort(key=lambda g: sum(s for _, _, s in g["files"]), reverse=True)
        return groups, dup_indices


# ═══════════════════════════════════════════════════════
#  多目录重复比对 — 后台线程
# ═══════════════════════════════════════════════════════

class MultiDirScanThread(QThread):
    """后台扫描线程 — 遍历多个目录，找出符合大小条件的文件"""
    finished = pyqtSignal(list)
    error = pyqtSignal(str)

    def __init__(self, source_dirs: list[str], min_bytes: int, max_bytes: int,
                 exclude_dirs: list[str] = None):
        super().__init__()
        self.source_dirs = source_dirs
        self.min_bytes = min_bytes
        self.max_bytes = max_bytes
        self.exclude_dirs = exclude_dirs or []
        self._cancelled = False
        self.file_snapshots = {}
        self.failures = []
        self.failure_message = ''

    @property
    def cancelled(self):
        return self._cancelled

    def cancel(self):
        self._cancelled = True

    def _scan_failure(self, path, error):
        self.failures.append(dict(path=path, status='未能验证',
            reason=describe_file_error(error) if isinstance(error, OSError) else str(error)))

    @staticmethod
    def _check_directory(directory):
        import stat
        current = os.path.abspath(directory)
        chain = []
        while True:
            chain.append(current)
            parent = os.path.dirname(current)
            if parent == current:
                break
            current = parent
        for current in reversed(chain):
            info = os.lstat(current)
            if (stat.S_ISLNK(info.st_mode)
                    or getattr(info, 'st_file_attributes', 0) & 0x400):
                raise FileChangedError('这类链接文件夹不会参与检查：' + current)
            if not stat.S_ISDIR(info.st_mode):
                raise NotADirectoryError(current)

    @staticmethod
    def _is_excluded(filepath: str, exclude_dirs: list[str]) -> bool:
        """检查文件是否在任一排除目录下"""
        if not exclude_dirs:
            return False
        # 标准化路径以确保比较准确
        norm_path = os.path.normcase(os.path.abspath(filepath))
        for ex_dir in exclude_dirs:
            norm_ex = os.path.normcase(os.path.abspath(ex_dir))
            # 确保完整目录名匹配（加分隔符防止部分匹配，如 /a/bb 不应匹配 /a/b）
            if norm_path == norm_ex or norm_path.startswith(norm_ex.rstrip(os.sep) + os.sep):
                return True
        return False

    def run(self):
        results = []
        seen_paths = set()
        seen_identities = set()
        reservation = None
        try:
            if self._cancelled:
                return
            reservation = reserve_paths(read_paths=self.source_dirs,
                owner=getattr(self, 'task_owner', '重复文件识别'), operation='查找文件')
            for src_dir in self.source_dirs:
                if self._cancelled:
                    return
                src_dir = os.path.abspath(src_dir)
                try:
                    self._check_directory(src_dir)
                except (OSError, FileChangedError) as error:
                    self._scan_failure(src_dir, error)
                    continue
                def on_error(error):
                    self._scan_failure(getattr(error, 'filename', None) or src_dir, error)
                for root, dirs, files in os.walk(src_dir, onerror=on_error, followlinks=False):
                    if self._cancelled:
                        return
                    try:
                        self._check_directory(root)
                    except (OSError, FileChangedError) as error:
                        self._scan_failure(root, error)
                        dirs[:] = []
                        continue
                    retained = []
                    for directory in dirs:
                        candidate = os.path.join(root, directory)
                        if self._is_excluded(candidate, self.exclude_dirs):
                            continue
                        try:
                            self._check_directory(candidate)
                            retained.append(directory)
                        except (OSError, FileChangedError) as error:
                            self._scan_failure(candidate, error)
                    dirs[:] = retained
                    for f in files:
                        if self._cancelled:
                            return
                        full_path = os.path.join(root, f)
                        # Overlapping roots must never turn one physical path
                        # into two selectable "duplicate" files.
                        try:
                            path_key = os.path.normcase(os.path.realpath(full_path))
                        except OSError:
                            path_key = os.path.normcase(os.path.abspath(full_path))
                        if path_key in seen_paths:
                            continue
                        # 跳过排除目录下的文件
                        if self._is_excluded(full_path, self.exclude_dirs):
                            continue
                        try:
                            self._check_directory(root)
                            observed = snapshot_file(full_path)
                            size = observed['size']
                        except (OSError, FileChangedError) as error:
                            self._scan_failure(full_path, error)
                            continue
                        if self.min_bytes <= size <= self.max_bytes:
                            identity = (observed['dev'], observed['ino'])
                            if observed['ino'] and identity in seen_identities:
                                continue
                            seen_paths.add(path_key)
                            if observed['ino']:
                                seen_identities.add(identity)
                            self.file_snapshots[full_path] = observed
                            results.append((full_path, size, src_dir))
        except Exception as e:
            self.failure_message = str(e)
            self.error.emit('扫描出错：' + str(e))
        finally:
            if reservation:
                reservation.release()
            results.sort(key=lambda x: x[1], reverse=True)
            self.finished.emit(results)


class MultiDirHashThread(_HashWorker):
    """后台哈希计算线程 — 多目录模式，支持全目录/仅跨目录两种对比模式"""
    finished = pyqtSignal(list)  # groups
    error = pyqtSignal(str)

    def __init__(self, files: list, mode: int = 0,
                 size_only_threshold_bytes: int = 0, file_snapshots=None):
        """
        files: list of (path, size, source_dir) 3-tuples
        mode: 0 = 全目录对比, 1 = 仅跨目录对比
        size_only_threshold_bytes: > 0 时，严格大于阈值的同大小文件
            列为疑似重复，移动或删除前核对完整内容。
        """
        super().__init__(files)
        self.mode = mode
        self.size_only_threshold_bytes = max(
            0, int(size_only_threshold_bytes))
        self.file_snapshots = file_snapshots
        self.failures = []
        self.failure_message = ''
        self._failed_paths = set()
        self._failure_lock = threading.Lock()
        self._groups_result = []

    @property
    def cancelled(self):
        return self._cancelled

    @staticmethod
    def _spans_multiple_source_dirs(source_dirs) -> bool:
        """Whether candidates come from at least two selected roots."""
        normalized = {
            os.path.normcase(os.path.normpath(source_dir))
            for source_dir in source_dirs
        }
        return len(normalized) >= 2

    def _hash_failure(self, path, error):
        with self._failure_lock:
            if path in self._failed_paths:
                return
            self._failed_paths.add(path)
            self.failures.append(dict(path=path, status='未能验证',
                reason=describe_file_error(error) if isinstance(error, OSError) else str(error)))

    def _validate_candidate(self, idx):
        if self._cancelled:
            return False
        if self.file_snapshots is None:
            return True
        path, scanned_size, _ = self.files[idx]
        with self._failure_lock:
            if path in self._failed_paths:
                return False
        try:
            MultiDirScanThread._check_directory(os.path.dirname(path))
            expected = lookup_snapshot(self.file_snapshots, path)
            actual = require_snapshot(path, expected)
            if actual['size'] != scanned_size:
                raise FileChangedError('文件大小自上次扫描后已变化，请重新扫描。')
            return True
        except Exception as error:
            self._hash_failure(path, error)
            return False

    def _hash_checked(self, idx, function, args, cancel_event):
        path = self.files[idx][0]
        if cancel_event.is_set() or not self._validate_candidate(idx):
            return ''
        try:
            value = function(path, *args, cancel_event)
            if cancel_event.is_set():
                return ''
            if not self._validate_candidate(idx):
                return ''
            if not value:
                self._hash_failure(path, '无法检查文件内容：文件无法读取或已被跳过。')
            return value
        except Exception as error:
            if not self._cancelled:
                self._hash_failure(path, error)
            return ''

    def _finish_groups(self, groups):
        if not self._pause_checkpoint():
            self._groups_result = []
            return
        verified = []
        for group in groups:
            members = [item for item in group['files']
                       if self._pause_checkpoint() and self._validate_candidate(item[0])]
            if len(members) < 2:
                continue
            source_dirs = {os.path.normcase(os.path.normpath(item[3])) for item in members}
            if self.mode == 1 and len(source_dirs) < 2:
                continue
            verified.append(dict(group, files=members, cross_dir=len(source_dirs) >= 2,
                                 dir_count=len(source_dirs)))
        self._groups_result = verified if self._pause_checkpoint() else []

    def run(self):
        reservation = None
        try:
            if self._cancelled:
                return
            roots = tuple(dict.fromkeys(source_dir for _, _, source_dir in self.files))
            reservation = reserve_paths(read_paths=roots, owner=getattr(self, 'task_owner', '重复文件识别'), operation='比较文件内容')
            self._run_hash()
        except Exception as error:
            self.failure_message = str(error)
            self.error.emit(str(error))
        finally:
            if reservation:
                reservation.release()
            self.finished.emit([] if self._cancelled else self._groups_result)

    def _run_hash(self):
        try:
            # ═══════════════════════════════════════════════
            #  第 1 级：精确大小分组
            # ═══════════════════════════════════════════════
            size_map: dict[int, list[int]] = {}
            for idx, (_, size, _) in enumerate(self.files):
                if not self._pause_checkpoint():
                    return
                size_map.setdefault(size, []).append(idx)

            same_size_groups = {
                sz: indices for sz, indices in size_map.items()
                if (len(indices) >= 2
                    and (self.mode != 1
                         or self._spans_multiple_source_dirs(
                             self.files[idx][2] for idx in indices)))
            }
            # Strict mode reuses the original scan identity. Invalid members
            # cannot remain in size-only groups or reach either hashing stage.
            same_size_groups = {size: [idx for idx in indices
                                       if self._pause_checkpoint() and self._validate_candidate(idx)]
                                for size, indices in same_size_groups.items()}
            same_size_groups = {size: indices for size, indices in same_size_groups.items()
                                if len(indices) >= 2 and (self.mode != 1 or
                                    self._spans_multiple_source_dirs(self.files[idx][2] for idx in indices))}

            size_only_groups = {
                size: indices
                for size, indices in same_size_groups.items()
                if (self.size_only_threshold_bytes > 0
                    and size > self.size_only_threshold_bytes)
            }
            same_size_groups = {
                size: indices
                for size, indices in same_size_groups.items()
                if size not in size_only_groups
            }
            direct_groups = self._build_multi_groups_from_size(
                size_only_groups)

            if not same_size_groups:
                stage = "仅比较大小，未检查内容" if direct_groups else "无需检查内容"
                self.progress.emit(stage, 0, 0, 100)
                self._finish_groups(direct_groups)
                return

            hash_map = self._content_groups(same_size_groups, cross_directory=self.mode == 1)
            if self._cancelled:
                self._finish_groups([])
                return

            hashed_groups = self._build_multi_groups_from_full(hash_map)
            groups = direct_groups + hashed_groups
            groups.sort(
                key=lambda group: sum(
                    size for _, _, size, _ in group["files"]),
                reverse=True,
            )
            self._finish_groups(groups)

        except Exception as e:
            self.failure_message = str(e)
            self.error.emit(str(e))

    def _build_multi_groups_from_size(self, size_groups):
        """Build explicitly opted-in groups matched only by exact size."""
        groups = []
        for size, indices in size_groups.items():
            group_files = []
            source_dirs_in_group: set[str] = set()
            for idx in indices:
                path, _, src_dir = self.files[idx]
                rel_path = os.path.relpath(path, src_dir)
                group_files.append((idx, rel_path, size, src_dir))
                source_dirs_in_group.add(src_dir)
            if self.mode == 1 and len(source_dirs_in_group) < 2:
                continue
            groups.append({
                "hash": f"size-only:{size}",
                "files": sorted(group_files, key=lambda item: item[1]),
                "cross_dir": len(source_dirs_in_group) >= 2,
                "dir_count": len(source_dirs_in_group),
                "size_only": True,
            })
        groups.sort(
            key=lambda group: sum(
                item[2] for item in group["files"]),
            reverse=True,
        )
        return groups

    def _build_multi_groups_from_full(self, hash_map):
        """从完整哈希构建重复分组（含跨目录检测）"""
        groups = []
        for h, indices in hash_map.items():
            if len(indices) < 2:
                continue
            group_files = []
            source_dirs_in_group: set[str] = set()
            for idx in indices:
                path, size, src_dir = self.files[idx]
                rel_path = os.path.relpath(path, src_dir)
                group_files.append((idx, rel_path, size, src_dir))
                source_dirs_in_group.add(src_dir)
            if self.mode == 1 and len(source_dirs_in_group) < 2:
                continue
            groups.append({
                "hash": h,
                "files": sorted(group_files, key=lambda x: x[1]),
                "cross_dir": len(source_dirs_in_group) >= 2,
                "dir_count": len(source_dirs_in_group),
            })
        groups.sort(key=lambda g: sum(s for _, _, s, _ in g["files"]), reverse=True)
        return groups


class DeleteThread(QThread):
    """后台删除线程 — 将文件移到回收站"""
    progress = pyqtSignal(int, int)
    current_file = pyqtSignal(str)
    finished = pyqtSignal(int, int, list, list)  # success, fail, errors, permanent_candidates
    error = pyqtSignal(str)
    file_result = pyqtSignal(str, str, str, str)

    def __init__(self, files: list[tuple[str, int, str]], force_permanent: bool = False):
        """
        files: list of (path, size, source_dir) 3-tuples
        force_permanent: 用户确认后强制永久删除
        """
        super().__init__()
        self.files = files
        self.force_permanent = force_permanent
        self._cancelled = False
        self.cancelled = False
        self.results = []
        self.history_id = None
        self.history_error = ''
        self.history_parent_id = None
        self.history_started_at = time.time()
        self.source_snapshots = None
        self.retained_candidates = None
        self._cancel_event = threading.Event()

    def cancel(self):
        self._cancelled = True
        self.cancelled = True
        self._cancel_event.set()

    def _record(self, path, size, source_dir, status, reason):
        self.results.append(dict(path=path, target='', status=status,
                                 reason=reason, size=size, source_dir=source_dir,
                                 source_snapshot=lookup_snapshot(self.source_snapshots, path),
                                 duplicate_cleanup=self.retained_candidates is not None,
                                 retained_candidates=_retained_record(self.retained_candidates, path),
                                 force_permanent=self.force_permanent))
        self.file_result.emit(path, '', status, reason)

    def run(self):
        try:
            roots = list(dict.fromkeys(source or os.path.dirname(os.path.abspath(path))
                                      for path, _, source in self.files))
            roots.extend(path for path, _, _ in self.files)
            retained = retained_read_paths(self.retained_candidates) if self.retained_candidates is not None else []
            with reserve_paths(read_paths=retained, write_paths=roots, owner=getattr(self, 'task_owner', '重复文件清理'), operation='删除重复文件'):
                self._run_reserved()
        except Exception as error:
            completed = {row['path'] for row in self.results}
            for path, size, source in self.files:
                if path not in completed:
                    self._record(path, size, source, '未处理' if self._cancelled else '失败', str(error))
            self._save_history()
            self.error.emit(str(error))

    def _run_reserved(self):
        try:
            total = len(self.files)
            success = 0
            fail = 0
            errors: list[str] = []
            permanent_candidates: list[str] = []  # send2trash 失败的文件路径
            for i, (path, size, source_dir) in enumerate(self.files):
                if self._cancelled:
                    self.cancelled = True
                    self._record(path, size, source_dir, '未处理', '用户取消，尚未执行')
                    continue
                attempted_recycle = False
                try:
                    # 标准化路径分隔符，避免混合斜杠导致 E_INVALIDARG
                    clean_path = os.path.normpath(path)
                    if self.source_snapshots is not None:
                        require_snapshot(clean_path, lookup_snapshot(self.source_snapshots, path))
                    if self.retained_candidates is not None:
                        verify_retained_content(self.retained_candidates, path,
                                                compute_file_hash, self._cancel_event)
                    if self._cancelled:
                        self._record(path, size, source_dir, '未处理', '用户取消，尚未执行')
                        self.progress.emit(i + 1, total)
                        continue
                    attempted_recycle = True
                    send2trash.send2trash(clean_path)
                    attempted_recycle = False
                    success += 1
                    self._record(path, size, source_dir, '成功', '已移到回收站')
                    self.current_file.emit(os.path.basename(path))
                except Exception as e1:
                    if self._cancelled:
                        self.cancelled = True
                        self._record(path, size, source_dir, '未处理',
                                     '用户取消，回收站操作未成功确认，未执行永久删除')
                        self.progress.emit(i + 1, total)
                        continue
                    if isinstance(e1, SuspectedDuplicateMismatch):
                        self._record(path, size, source_dir, '跳过', str(e1))
                        self.progress.emit(i + 1, total)
                        continue
                    if not attempted_recycle or isinstance(e1, FileChangedError):
                        fail += 1
                        self._record(path, size, source_dir, '失败', str(e1))
                        self.progress.emit(i + 1, total)
                        continue
                    if self.force_permanent:
                        # 用户已确认 → 永久删除
                        try:
                            if self.source_snapshots is not None:
                                require_snapshot(path, lookup_snapshot(self.source_snapshots, path))
                            if self.retained_candidates is not None:
                                verify_retained_content(self.retained_candidates, path,
                                                        compute_file_hash, self._cancel_event)
                            if self._cancelled:
                                self._record(path, size, source_dir, '未处理',
                                             '用户取消，尚未执行永久删除')
                                self.progress.emit(i + 1, total)
                                continue
                            os.remove(path)
                            success += 1
                            self._record(path, size, source_dir, '成功', '已永久删除')
                            self.current_file.emit(os.path.basename(path) + " (永久)")
                        except SuspectedDuplicateMismatch as mismatch:
                            self._record(path, size, source_dir, '跳过', str(mismatch))
                        except Exception as e2:
                            fail += 0 if self._cancelled else 1
                            self._record(path, size, source_dir,
                                         '未处理' if self._cancelled else '失败',
                                         '用户取消，尚未执行永久删除' if self._cancelled
                                         else '永久删除失败：' + describe_file_error(e2))
                            errors.append(
                                f"{path}\n"
                                f"  回收站: {repr(e1)}\n"
                                f"  永久删除: {e2}"
                            )
                    else:
                        fail += 1
                        self._record(path, size, source_dir, '失败',
                                     '未能移到回收站：' + describe_file_error(e1))
                        permanent_candidates.append(path)
                        errors.append(
                            f"{path}\n"
                            f"  {type(e1).__name__}: {e1}"
                        )
                self.progress.emit(i + 1, total)
            self._save_history()
            self.finished.emit(success, fail, errors, permanent_candidates)
        except Exception as e:
            completed = {row['path'] for row in self.results}
            for path, size, source in self.files:
                if path not in completed:
                    self._record(path, size, source, '未处理' if self._cancelled else '失败',
                                 '用户取消，尚未执行' if self._cancelled else describe_file_error(e))
            self._save_history()
            self.error.emit(str(e))

    def _save_history(self):
        self.cancelled = self.cancelled or self._cancelled
        try:
            self.history_id = record_operation(
                '删除', self.results, source_dirs=list(dict.fromkeys(row[2] for row in self.files)),
                cancelled=self.cancelled, parent_id=self.history_parent_id,
                options={'force_permanent': self.force_permanent}, started_at=self.history_started_at)
            if not self.history_id:
                self.history_error = '本次结果已生成，但操作记录未能保存。请检查记录保存位置是否可写。'
        except Exception as error:
            self.history_error = '操作记录未能保存：' + str(error)


class MoveThread(QThread):
    """后台移动线程 — 将文件移动到指定目录（保持相对路径结构）"""
    progress = pyqtSignal(int, int)
    current_file = pyqtSignal(str)
    finished = pyqtSignal(int, int)
    error = pyqtSignal(str)
    file_result = pyqtSignal(str, str, str, str)

    def __init__(self, files: list[tuple[str, int, str]], dest_dir: str):
        """
        files: list of (path, size, source_dir) 3-tuples
        dest_dir: target directory
        """
        super().__init__()
        self.files = files
        self.dest_dir = dest_dir
        self._cancelled = False
        self.cancelled = False
        self.results = []
        self.history_id = None
        self.history_error = ''
        self.history_parent_id = None
        self.history_started_at = time.time()
        self.source_snapshots = None
        self.retained_candidates = None
        self._cancel_event = threading.Event()

    def cancel(self):
        self._cancelled = True
        self.cancelled = True
        self._cancel_event.set()

    def _record(self, path, target, size, source_dir, status, reason):
        self.results.append(dict(path=path, target=target, status=status,
                                 reason=reason, size=size, source_dir=source_dir,
                                 source_snapshot=lookup_snapshot(self.source_snapshots, path),
                                 duplicate_cleanup=self.retained_candidates is not None,
                                 retained_candidates=_retained_record(self.retained_candidates, path),
                                 dest_dir=self.dest_dir))
        self.file_result.emit(path, target, status, reason)

    def run(self):
        try:
            roots = list(dict.fromkeys(source or os.path.dirname(os.path.abspath(path))
                                      for path, _, source in self.files))
            roots.extend(path for path, _, _ in self.files)
            retained = retained_read_paths(self.retained_candidates) if self.retained_candidates is not None else []
            with reserve_paths(read_paths=retained, write_paths=roots + [self.dest_dir], owner=getattr(self, 'task_owner', '重复文件清理'), operation='移动重复文件'):
                self._run_reserved()
        except Exception as error:
            completed = {row['path'] for row in self.results}
            for path, size, source in self.files:
                if path not in completed:
                    target = os.path.join(self.dest_dir, os.path.basename(source), os.path.relpath(path, source))
                    self._record(path, target, size, source, '未处理' if self._cancelled else '失败', str(error))
            self._save_history()
            self.error.emit(str(error))

    def _run_reserved(self):
        try:
            total = len(self.files)
            success = 0
            fail = 0
            for i, (src_path, size, src_dir) in enumerate(self.files):
                rel_path = os.path.relpath(src_path, src_dir)
                dir_prefix = os.path.basename(src_dir) or src_dir.replace(":", "_")
                dest_path = os.path.join(self.dest_dir, dir_prefix, rel_path)
                if self._cancelled:
                    self.cancelled = True
                    self._record(src_path, dest_path, size, src_dir,
                                 '未处理', '用户取消，尚未执行')
                    continue
                try:
                    # 保持相对路径结构，前面加源目录名避免冲突
                    if self.source_snapshots is not None:
                        require_snapshot(src_path, lookup_snapshot(self.source_snapshots, src_path))
                    if self.retained_candidates is not None:
                        verify_retained_content(self.retained_candidates, src_path,
                                                compute_file_hash, self._cancel_event)
                    if self._cancelled:
                        self._record(src_path, dest_path, size, src_dir, '未处理', '用户取消，尚未执行')
                        self.progress.emit(i + 1, total)
                        continue
                    rel_path = os.path.relpath(src_path, src_dir)
                    dir_prefix = os.path.basename(src_dir) or src_dir.replace(":", "_")
                    dest_path = os.path.join(self.dest_dir, dir_prefix, rel_path)

                    dest_subdir = os.path.dirname(dest_path)
                    if dest_subdir:
                        os.makedirs(dest_subdir, exist_ok=True)

                    # 处理重名
                    if os.path.exists(dest_path):
                        base, ext = os.path.splitext(os.path.basename(dest_path))
                        counter = 1
                        while os.path.exists(dest_path):
                            renamed = f"{base}_{counter}{ext}"
                            dest_path = os.path.join(os.path.dirname(dest_path), renamed)
                            counter += 1

                    shutil.move(src_path, dest_path)
                    success += 1
                    self._record(src_path, dest_path, size, src_dir, '成功', '已移动')
                    self.current_file.emit(os.path.basename(src_path))
                except SuspectedDuplicateMismatch as mismatch:
                    self._record(src_path, dest_path, size, src_dir, '跳过', str(mismatch))
                except Exception as exc:
                    fail += 0 if self._cancelled else 1
                    self._record(src_path, dest_path, size, src_dir,
                                 '未处理' if self._cancelled else '失败',
                                 '用户取消，尚未执行' if self._cancelled else describe_file_error(exc))
                self.progress.emit(i + 1, total)
            self._save_history()
            self.finished.emit(success, fail)
        except Exception as e:
            completed = {row['path'] for row in self.results}
            for path, size, source in self.files:
                if path not in completed:
                    self._record(path, '', size, source,
                                 '未处理' if self._cancelled else '失败',
                                 '用户取消，尚未执行' if self._cancelled else describe_file_error(e))
            self._save_history()
            self.error.emit(str(e))

    def _save_history(self):
        self.cancelled = self.cancelled or self._cancelled
        try:
            self.history_id = record_operation(
                '移动', self.results, source_dirs=list(dict.fromkeys(row[2] for row in self.files)),
                target_dir=self.dest_dir, cancelled=self.cancelled, parent_id=self.history_parent_id,
                started_at=self.history_started_at)
            if not self.history_id:
                self.history_error = '本次结果已生成，但操作记录未能保存。请检查记录保存位置是否可写。'
        except Exception as error:
            self.history_error = '操作记录未能保存：' + str(error)


# ═══════════════════════════════════════════════════════
#  多目录重复比对 — 二级窗口
# ═══════════════════════════════════════════════════════

class MultiDirDedupWindow(QMainWindow):
    """多目录重复文件比对 & 删除窗口"""
    _window_serial = 0

    def __init__(self, parent=None):
        super().__init__(parent)
        MultiDirDedupWindow._window_serial += 1
        self._window_number = MultiDirDedupWindow._window_serial
        self.setWindowTitle(f'重复文件比对 · 窗口 {self._window_number}')
        from task_center import track
        track(self, '查找重复文件')
        self.setMinimumSize(1060, 780)
        self.resize(1180, 900)

        self.source_dirs: list[str] = []
        self.exclude_dirs: list[str] = []
        self.scan_results: list[tuple[str, int, str]] = []
        self.dup_groups: list[dict] = []
        self.scan_thread: Optional[MultiDirScanThread] = None
        self.hash_thread: Optional[MultiDirHashThread] = None
        self.delete_thread: Optional[DeleteThread] = None
        self.move_thread: Optional[MoveThread] = None

        self._checkboxes: list[tuple[int, QCheckBox]] = []
        self._row_size_map: dict[int, int] = {}  # row_idx → size, 避免 _update_selection_label 嵌套遍历
        self._suspected_rows = set()
        self._batch_updating = False  # 批量操作期间跳过 _update_selection_label
        self._row_file_map = {}
        self._row_widgets = {}
        self._group_widgets = {}
        self._active_rows_by_path = None
        self.last_operation_results = []
        self._last_operation = ''
        self._last_operation_history_error = ''
        self._operation_busy = False
        self._closing = False
        self._cancel_requested = False
        self._cancel_serial = 0
        self._task_generation = 0
        self._active_task = None
        self._lifecycle_workers = {}
        self._lifecycle_pending = {}
        self._scan_snapshots = {}
        self._scan_evidence_records = None
        self._scan_failures = []
        self._hash_failures = []
        self._next_cleanup_is_retry = False
        self._next_retained_candidates = None
        self._build_ui()
        self._connect_signals()

    def _task_is_busy(self):
        return self._active_task is not None or self._operation_busy or any(
            getattr(self, name) is not None for name in
            ('scan_thread', 'hash_thread', 'delete_thread', 'move_thread'))

    def _begin_task(self, operation):
        self._task_generation += 1
        self._cancel_requested = False
        self._active_task = operation
        self.cancel_btn.setEnabled(True)
        return self._task_generation

    def _review_revision(self):
        return self._task_generation, self._cancel_serial

    def _review_is_current(self, revision):
        return (not self._closing and not self._task_is_busy()
                and revision == self._review_revision())

    def _worker_is_current(self, worker, role, generation):
        return (generation == self._task_generation
                and getattr(self, role) is worker)

    def _connect_worker(self, role, worker, generation, completed, failed, updates=()):
        """Keep workers alive until their native QThread completion is confirmed."""
        worker.task_owner = self.windowTitle()
        setattr(self, role, worker)
        self._lifecycle_workers[worker] = (role, generation)
        worker.finished.connect(lambda *args: self._queue_worker_terminal(
            worker, role, generation, completed, args))
        worker.error.connect(lambda *args: self._queue_worker_terminal(
            worker, role, generation, failed, args, is_error=True))
        # These workers use a custom signal also named ``finished``. Bind the
        # base signal explicitly: emitting a result does not mean run() exited.
        QThread.finished.__get__(worker, QThread).connect(
            lambda: self._worker_stopped(worker, failed))
        for signal, callback, after_cancel in updates:
            signal.connect(lambda *args, callback=callback, after_cancel=after_cancel:
                self._deliver_worker_update(worker, role, generation,
                                            callback, args, after_cancel))

    def _deliver_worker_update(self, worker, role, generation, callback, args, after_cancel=False):
        if (self._closing or not self._worker_is_current(worker, role, generation)
                or (self._cancel_requested and not after_cancel)):
            return
        callback(*args)

    def _queue_worker_terminal(self, worker, role, generation, callback, args, is_error=False):
        if worker not in self._lifecycle_workers:
            return
        # Error/result signals are emitted inside run(). Do not clear the last
        # reference or start the next stage while that native thread is alive.
        pending = self._lifecycle_pending.get(worker)
        # Scan/hash workers always emit their final result from finally, even
        # after an error. Preserve that error instead of declaring success.
        if pending is None or is_error or not pending[2]:
            self._lifecycle_pending[worker] = (callback, args, is_error)

    def _worker_stopped(self, worker, failed=None):
        metadata = self._lifecycle_workers.get(worker)
        if metadata is None or worker.isRunning():
            return
        role, generation = metadata
        pending = self._lifecycle_pending.pop(worker, None)
        try:
            if self._worker_is_current(worker, role, generation):
                if pending:
                    pending[0](*pending[1])
                elif failed is not None:
                    failed('任务未能完成，请重新检查文件后再试。')
        finally:
            self._lifecycle_workers.pop(worker, None)

    def _finish_task(self):
        self._active_task = None
        self.cancel_btn.setEnabled(True)

    def _verification_note(self):
        failures = self._scan_failures + self._hash_failures
        count = len(failures)
        details = [f'有 {count} 项未完成检查'] if count else []
        for failure in failures[:20]:
            if isinstance(failure, dict):
                details.append(f"{failure.get('path', '未能找到文件位置')}\n原因：{failure.get('reason', '未完成检查')}")
            else:
                details.append(str(failure))
        if count > 20:
            details.append(f'这里显示前 20 项，另有 {count - 20} 项。请解决上述问题后重新扫描。')
        self.summary_label.setToolTip('\n\n'.join(details))
        return f' · {count} 项未完成检查，悬停查看原因' if count else ''

    # ── UI 构建 ──────────────────────────────────

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setSpacing(10)
        main_layout.setContentsMargins(22, 16, 22, 14)

        heading = QHBoxLayout()
        heading.addWidget(make_header(
            "文件整理", "查找重复文件",
            "添加文件夹并扫描，在结果中勾选要移动或删除的文件。每组至少保留一份。"), 1)
        window_id = QLabel(f"窗口 {self._window_number}")
        window_id.setObjectName('badge')
        heading.addWidget(window_id, alignment=Qt.AlignmentFlag.AlignVCenter)
        main_layout.addLayout(heading)

        def section():
            frame, inner = card('')
            inner.setContentsMargins(15, 10, 15, 11)
            inner.setSpacing(7)
            return frame, inner

        # 目录配置并排展示，将主要空间留给扫描结果。
        directories = QHBoxLayout()
        directories.setSpacing(12)
        dir_group, dir_layout = section()
        source_top = QHBoxLayout()
        source_top.setSpacing(6)
        _scope_heading(source_top, "检查范围", "folder", "#087F72")
        source_top.addStretch()
        self.add_dir_btn = QPushButton("添加文件夹")
        self.add_dir_btn.setIcon(icon("plus", "#087F72", 16))
        self.remove_dir_btn = QPushButton("移除")
        self.clear_dirs_btn = QPushButton("清空")
        self.remove_dir_btn.setToolTip('从本次检查范围中移除选中的文件夹，不会删除文件。')
        self.clear_dirs_btn.setToolTip('清空文件夹列表，不会删除文件。')
        for button in (self.remove_dir_btn, self.clear_dirs_btn):
            button.setProperty('role', 'ghost')
            source_top.addWidget(button)
        source_top.addWidget(self.add_dir_btn)
        dir_layout.addLayout(source_top)
        self.src_list = QListWidget()
        self.src_list.setToolTip("要检查的文件夹，可拖动调整顺序")
        self.src_list.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        dir_layout.addWidget(self.src_list)
        attach_empty_state(self.src_list, "可添加多个文件夹，拖动可调整顺序", "", "folder")
        directories.addWidget(dir_group, 1)

        exclude_group, exclude_layout = section()
        exclude_top = QHBoxLayout()
        exclude_top.setSpacing(6)
        _scope_heading(exclude_top, "排除文件夹", "shield", "#3468C5")
        optional = QLabel("可选")
        optional.setObjectName('muted')
        exclude_top.addWidget(optional)
        exclude_top.addStretch()
        self.exclude_add_btn = QPushButton("添加文件夹")
        self.exclude_add_btn.setIcon(icon("plus", "#3468C5", 16))
        self.exclude_remove_btn = QPushButton("移除")
        self.exclude_clear_btn = QPushButton("清空")
        self.exclude_remove_btn.setToolTip('从排除列表移除选中的文件夹，不会删除任何文件。')
        self.exclude_clear_btn.setToolTip('清空排除列表，下次扫描时不再排除这些文件夹。')
        for button in (self.exclude_remove_btn, self.exclude_clear_btn):
            button.setProperty('role', 'ghost')
            exclude_top.addWidget(button)
        exclude_top.addWidget(self.exclude_add_btn)
        exclude_layout.addLayout(exclude_top)
        self.exclude_list = QListWidget()
        self.exclude_list.setToolTip("这些文件夹及其子文件夹中的文件不会参与检查")
        exclude_layout.addWidget(self.exclude_list)
        attach_empty_state(self.exclude_list, "跳过这些文件夹及其子文件夹", "", "shield")
        for view in (self.src_list, self.exclude_list):
            view.setFixedHeight(64)
            view.setTextElideMode(Qt.TextElideMode.ElideMiddle)
            view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            view.setStyleSheet(
                'QListWidget { background: #F7F9FC; border: 1px solid #DFE7F0; border-radius: 8px; }'
                'QListWidget::item { padding: 5px 10px; }'
                'QWidget#emptyState { background: #F7F9FC; }'
                'QLabel#emptyTitle { color: #586D82; font-size: 12px; font-weight: 400; }')
        directories.addWidget(exclude_group, 1)
        main_layout.addLayout(directories)

        # 过滤条件与扫描入口。
        filter_group, filter_group_layout = section()
        filter_layout = QHBoxLayout()
        filter_layout.setSpacing(8)
        filter_title = QLabel("文件大小")
        filter_title.setObjectName('sectionTitle')
        filter_layout.addWidget(filter_title)
        filter_layout.addSpacing(6)
        filter_layout.addWidget(QLabel("最小"))
        self.min_spin = QLineEdit()
        self.min_spin.setPlaceholderText("0")
        self.min_spin.setFixedWidth(80)
        filter_layout.addWidget(self.min_spin)
        self.min_unit = QComboBox()
        self.min_unit.addItems(SIZE_UNITS)
        self.min_unit.setCurrentText("MB")
        self.min_unit.setFixedWidth(86)
        filter_layout.addWidget(self.min_unit)
        separator = QLabel("—")
        separator.setStyleSheet("color: #9AA7B0;")
        filter_layout.addWidget(separator)
        filter_layout.addWidget(QLabel("最大"))
        self.max_spin = QLineEdit()
        self.max_spin.setPlaceholderText("不限")
        self.max_spin.setFixedWidth(80)
        filter_layout.addWidget(self.max_spin)
        self.max_unit = QComboBox()
        self.max_unit.addItems(SIZE_UNITS)
        self.max_unit.setCurrentText("GB")
        self.max_unit.setFixedWidth(86)
        filter_layout.addWidget(self.max_unit)
        filter_layout.addSpacing(12)
        mode_title = QLabel('比较范围')
        mode_title.setObjectName('sectionTitle')
        filter_layout.addWidget(mode_title)
        self.compare_mode = QComboBox()
        self.compare_mode.addItems(["比较所有文件", "仅比较不同文件夹"])
        self.compare_mode.setMinimumWidth(166)
        self.compare_mode.setToolTip(
            "比较所有文件：同时查找同一文件夹内和不同文件夹间的重复文件。\n"
            "仅比较不同文件夹：只查找来自不同已选文件夹的重复文件，不检查同一已选文件夹内的重复。")
        filter_layout.addWidget(self.compare_mode)
        filter_layout.addStretch()
        self.scan_btn = QPushButton("开始扫描重复文件")
        self.scan_btn.setIcon(icon("search", "#FFFFFF", 17))
        self.scan_btn.setMinimumWidth(164)
        self.scan_btn.setProperty("role", "primary")
        filter_layout.addWidget(self.scan_btn)
        filter_group_layout.addLayout(filter_layout)

        size_only_row = QHBoxLayout()
        size_only_row.setSpacing(8)
        self.size_only_large_cb = QCheckBox("大文件仅比较大小")
        self.size_only_large_cb.setToolTip(
            "超过设定大小的文件在扫描时只按大小分组。大小相同的文件列为疑似重复，"
            "请手动勾选要处理的文件。移动或删除前会自动核对完整内容。")
        size_only_row.addWidget(self.size_only_large_cb)
        size_only_row.addWidget(QLabel("大于"))
        self.size_only_threshold_spin = QDoubleSpinBox()
        self.size_only_threshold_spin.setRange(0.1, 100000.0)
        self.size_only_threshold_spin.setDecimals(1)
        self.size_only_threshold_spin.setSingleStep(0.5)
        self.size_only_threshold_spin.setValue(1.0)
        self.size_only_threshold_spin.setSuffix(" GB")
        self.size_only_threshold_spin.setFixedWidth(104)
        self.size_only_threshold_spin.setEnabled(False)
        size_only_row.addWidget(self.size_only_threshold_spin)
        warning = QLabel("仅按大小匹配的文件列为疑似重复，批量勾选会跳过。手动处理前会核对完整内容。")
        warning.setObjectName('muted')
        warning.setWordWrap(True)
        self.size_only_large_cb.toggled.connect(lambda enabled: warning.setStyleSheet(
            "color: #8D570B; background: #FFF5DF; border-radius: 6px; padding: 5px 8px;"
            if enabled else ''))
        warning.setToolTip(self.size_only_large_cb.toolTip())
        size_only_row.addSpacing(8)
        size_only_row.addWidget(warning, 1)
        filter_group_layout.addLayout(size_only_row)
        main_layout.addWidget(filter_group)

        self._activity_widget = QWidget()
        activity_layout = QVBoxLayout(self._activity_widget)
        activity_layout.setContentsMargins(0, 0, 0, 0)
        activity_layout.setSpacing(6)
        progress_row = QHBoxLayout()
        progress_row.setSpacing(8)
        self.progress_bar = QProgressBar()
        self.progress_bar.setVisible(False)
        progress_row.addWidget(self.progress_bar, 1)
        self.pause_btn = QPushButton("暂停")
        self.pause_btn.setToolTip("暂停文件内容检查。继续时会重新读取尚未检查完整的文件。")
        self.pause_btn.hide()
        progress_row.addWidget(self.pause_btn)
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.setVisible(False)
        progress_row.addWidget(self.cancel_btn)
        activity_layout.addLayout(progress_row)
        self.status_label = QLabel("")
        self.status_label.setStyleSheet("font-size: 12px; color: #087567;")
        self.status_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setMaximumHeight(36)
        self.status_label.setWordWrap(True)
        self.status_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        activity_layout.addWidget(self.status_label)
        self._activity_widget.setVisible(False)
        main_layout.addWidget(self._activity_widget)

        # 批量选择工具与结果区域。
        summary_row = QHBoxLayout()
        summary_row.setSpacing(7)
        result_info = QVBoxLayout()
        result_info.setSpacing(3)
        result_title = QLabel("检查结果")
        result_title.setObjectName('sectionTitle')
        result_info.addWidget(result_title)
        self.summary_label = QLabel("尚未扫描")
        self.summary_label.setObjectName('muted')
        self.summary_label.setWordWrap(True)
        result_info.addWidget(self.summary_label)
        summary_row.addLayout(result_info, 1)
        self.keep_first_all_btn = QPushButton("每组保留首个")
        self.keep_last_all_btn = QPushButton("每组保留末个")
        self.keep_first_all_btn.setToolTip('仅处理已确认重复的组。每组保留第一个文件，勾选其余文件。')
        self.keep_last_all_btn.setToolTip('仅处理已确认重复的组。每组保留最后一个文件，勾选其余文件。')
        self.select_all_btn = QPushButton("全选")
        self.deselect_all_btn = QPushButton("取消全选")
        self.invert_select_btn = QPushButton("反选")
        self.select_all_btn.setToolTip('勾选所有已确认重复的文件。移动或删除前，每组必须至少保留一个文件。')
        self.deselect_all_btn.setToolTip('取消所有勾选，保留全部文件。')
        self.invert_select_btn.setToolTip('仅对已确认重复的文件反选。疑似重复的文件会取消勾选。')
        for button in (self.select_all_btn, self.deselect_all_btn, self.invert_select_btn):
            button.setProperty('role', 'ghost')
        for button in (self.keep_first_all_btn, self.keep_last_all_btn,
                       self.select_all_btn, self.deselect_all_btn, self.invert_select_btn):
            button.setEnabled(False)
            button.setStyleSheet('padding: 5px 9px;')
            summary_row.addWidget(button)
        main_layout.addLayout(summary_row)

        self.dir_actions_widget = QWidget()
        self.dir_actions_layout = QHBoxLayout(self.dir_actions_widget)
        self.dir_actions_layout.setContentsMargins(0, 0, 0, 0)
        self.dir_actions_layout.setSpacing(8)
        self.dir_actions_widget.setVisible(False)
        self._dir_actions_scroll = QScrollArea()
        self._dir_actions_scroll.setWidgetResizable(True)
        self._dir_actions_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._dir_actions_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._dir_actions_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._dir_actions_scroll.setFixedHeight(46)
        self._dir_actions_scroll.setWidget(self.dir_actions_widget)
        self._dir_actions_scroll.setVisible(False)
        main_layout.addWidget(self._dir_actions_scroll)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_content = QWidget()
        self.scroll_content.setStyleSheet("background: transparent;")
        self.groups_layout = QVBoxLayout(self.scroll_content)
        self.groups_layout.setContentsMargins(0, 0, 2, 0)
        self.groups_layout.setSpacing(9)
        self._empty_panel = empty = QFrame()
        empty.setObjectName('dedupEmpty')
        empty.setStyleSheet(
            "QFrame#dedupEmpty { background: #FFFFFF; border: 1px solid #DCE5EE; border-radius: 12px; }")
        empty_layout = QVBoxLayout(empty)
        empty_layout.setContentsMargins(24, 22, 24, 22)
        empty_layout.setSpacing(6)
        empty_layout.addStretch()
        self._empty_icon = empty_icon = QLabel()
        empty_icon.setPixmap(icon("layers", "#087F72", 26).pixmap(26, 26))
        empty_icon.setStyleSheet("padding: 12px; background: #E5F5F2; border-radius: 15px;")
        empty_layout.addWidget(empty_icon, 0, Qt.AlignmentFlag.AlignCenter)
        self._empty_title = empty_title = QLabel("扫描后，在这里查看重复文件")
        empty_title.setObjectName('emptyTitle')
        empty_layout.addWidget(empty_title, 0, Qt.AlignmentFlag.AlignCenter)
        self._empty_desc = empty_desc = QLabel("内容相同的文件会放在一组，默认全部保留。")
        empty_desc.setObjectName('muted')
        empty_layout.addWidget(empty_desc, 0, Qt.AlignmentFlag.AlignCenter)
        empty_layout.addStretch()
        self.groups_layout.addWidget(empty, 1)
        scroll.setWidget(self.scroll_content)
        main_layout.addWidget(scroll, 1)

        # 所有文件操作集中在同一卡片中。
        operation_group, operation_layout = section()
        bottom = QHBoxLayout()
        bottom.setSpacing(8)
        selection = QVBoxLayout()
        selection.setSpacing(3)
        self.selection_label = QLabel("已选 0 个文件 · 0 B")
        self.selection_label.setObjectName('sectionTitle')
        self.selection_label.setWordWrap(True)
        selection.addWidget(self.selection_label)
        note = QLabel("仅处理已勾选文件")
        note.setObjectName('muted')
        selection.addWidget(note)
        bottom.addLayout(selection, 5)
        self.results_btn = QPushButton('查看上次结果')
        self.results_btn.setProperty('role', 'ghost')
        self.results_btn.setEnabled(False)
        self.results_btn.clicked.connect(self._show_operation_results)
        bottom.addWidget(self.results_btn)
        self.delete_btn = QPushButton("移至回收站")
        self.delete_btn.setIcon(icon("trash", "#B34B3F", 16))
        self.delete_btn.setProperty("role", "danger")
        self.delete_btn.setEnabled(False)
        self.move_dest_edit = PathLineEdit()
        self.move_dest_edit.setPlaceholderText("选择移动到的文件夹…")
        self.move_dest_edit.setReadOnly(True)
        self.move_dest_edit.setMinimumWidth(176)
        bottom.addWidget(self.move_dest_edit, 4)
        self.move_dest_btn = QPushButton("选择")
        self.move_dest_btn.setIcon(icon("folder", "#586D82", 16))
        self.move_dest_btn.setToolTip('选择移动后的保存位置')
        bottom.addWidget(self.move_dest_btn)
        self.move_btn = QPushButton("移动勾选文件")
        self.move_btn.setIcon(icon("arrow_right", "#FFFFFF"))
        self.move_btn.setProperty("role", "primary")
        self.move_btn.setEnabled(False)
        bottom.addWidget(self.move_btn)
        bottom.addSpacing(10)
        bottom.addWidget(self.delete_btn)
        operation_layout.addLayout(bottom)
        main_layout.addWidget(operation_group)

        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage("请添加要检查的文件夹，然后开始扫描")
        self.add_dir_btn.setFocus()

    # ── 信号连接 ─────────────────────────────────

    def _connect_signals(self):
        self.add_dir_btn.clicked.connect(self._add_source_dir)
        self.remove_dir_btn.clicked.connect(self._remove_source_dir)
        self.clear_dirs_btn.clicked.connect(self._clear_all_dirs)
        self.scan_btn.clicked.connect(self._start_scan)
        self.pause_btn.clicked.connect(self._toggle_pause)
        self.cancel_btn.clicked.connect(self._cancel_operation)
        self.select_all_btn.clicked.connect(lambda: self._set_all_check(True))
        self.deselect_all_btn.clicked.connect(lambda: self._set_all_check(False))
        self.keep_first_all_btn.clicked.connect(self._keep_first_all)
        self.keep_last_all_btn.clicked.connect(self._keep_last_all)
        self.invert_select_btn.clicked.connect(self._invert_selection)
        self.delete_btn.clicked.connect(self._start_delete)
        self.move_dest_btn.clicked.connect(self._browse_move_dest)
        self.move_btn.clicked.connect(self._start_move)
        # 排除目录
        self.exclude_add_btn.clicked.connect(self._add_exclude_dir)
        self.exclude_remove_btn.clicked.connect(self._remove_exclude_dir)
        self.exclude_clear_btn.clicked.connect(self._clear_exclude_dirs)
        self.size_only_large_cb.toggled.connect(
            self.size_only_threshold_spin.setEnabled)

    # ── 目录管理 ─────────────────────────────────

    def _add_source_dir(self):
        paths = select_directories(self, "选择要检查的文件夹（可多选）")
        for path in paths:
            self._add_source_path(path)

    def _add_source_path(self, path: str):
        if not os.path.isdir(path):
            return
        path = os.path.normpath(os.path.abspath(path))
        existing = {
            os.path.normcase(self._get_dir_full_path(i))
            for i in range(self.src_list.count())
        }
        remember_directory(path)
        if os.path.normcase(path) in existing:
            return
        item = QListWidgetItem(icon('folder', '#087F72', 16), path)
        item.setToolTip(path)
        self.src_list.addItem(item)

    def _remove_source_dir(self):
        for item in self.src_list.selectedItems():
            self.src_list.takeItem(self.src_list.row(item))

    def _clear_all_dirs(self):
        self.src_list.clear()

    def _get_dir_full_path(self, index: int) -> str:
        item = self.src_list.item(index)
        return item.toolTip() if item else ""

    def _get_source_dirs(self) -> list[str]:
        return [self._get_dir_full_path(i)
                for i in range(self.src_list.count())]

    # ── 排除目录管理 ─────────────────────────────

    def _add_exclude_dir(self):
        paths = select_directories(self, "选择要跳过的文件夹（可多选）")
        for path in paths:
            self._add_exclude_path(path)

    def _add_exclude_path(self, path: str):
        if not os.path.isdir(path):
            return
        path = os.path.normpath(os.path.abspath(path))
        existing = {
            os.path.normcase(self._get_exclude_full_path(i))
            for i in range(self.exclude_list.count())
        }
        remember_directory(path)
        if os.path.normcase(path) in existing:
            return
        item = QListWidgetItem(icon('folder', '#3468C5', 16), path)
        item.setToolTip(path)
        self.exclude_list.addItem(item)

    def _remove_exclude_dir(self):
        for item in self.exclude_list.selectedItems():
            self.exclude_list.takeItem(self.exclude_list.row(item))

    def _clear_exclude_dirs(self):
        self.exclude_list.clear()

    def _get_exclude_full_path(self, index: int) -> str:
        item = self.exclude_list.item(index)
        return item.toolTip() if item else ""

    def _get_exclude_dirs(self) -> list[str]:
        return [self._get_exclude_full_path(i)
                for i in range(self.exclude_list.count())]

    # ── 大小过滤解析 ─────────────────────────────

    def _parse_filter(self) -> Optional[tuple[int, int]]:
        min_text = self.min_spin.text().strip()
        max_text = self.max_spin.text().strip()

        if min_text:
            try:
                min_val = float(min_text)
            except ValueError:
                QMessageBox.warning(self, "输入错误", f"「最小」值无效:\n{min_text}")
                return None
        else:
            min_val = 0
        min_bytes = parse_size(min_val, self.min_unit.currentText())

        if max_text:
            try:
                max_val = float(max_text)
            except ValueError:
                QMessageBox.warning(self, "输入错误", f"「最大」值无效:\n{max_text}")
                return None
            max_bytes = parse_size(max_val, self.max_unit.currentText())
        else:
            max_bytes = 2 ** 63

        if min_bytes > max_bytes:
            QMessageBox.warning(self, "输入错误", "最小值不能大于最大值")
            return None

        return min_bytes, max_bytes

    # ── 扫描 ─────────────────────────────────────

    def _show_results_message(self, title, detail, glyph='search'):
        self._empty_icon.setPixmap(icon(glyph, '#087F72', 26).pixmap(26, 26))
        self._empty_title.setText(title)
        self._empty_desc.setText(detail)
        self._empty_panel.show()

    def _start_scan(self):
        if self._closing or self._task_is_busy():
            return
        source_dirs = self._get_source_dirs()
        if not source_dirs:
            QMessageBox.warning(self, "请添加文件夹", "请先添加至少一个要检查的文件夹。")
            return

        for d in source_dirs:
            if not os.path.isdir(d):
                QMessageBox.warning(self, "找不到文件夹", f"这个文件夹不存在或已移走：\n{d}")
                return

        parsed = self._parse_filter()
        if parsed is None:
            return
        min_bytes, max_bytes = parsed

        generation = self._begin_task('重复比对')
        self.scan_results = []
        self._scan_snapshots = {}
        self._scan_evidence_records = None
        self._scan_failures = []
        self._hash_failures = []
        self._next_source_snapshots = None
        self._next_cleanup_is_retry = False
        self._next_retained_candidates = None
        self._verification_note()
        self.dup_groups = []
        self._checkboxes = []
        self._row_size_map = {}
        self._suspected_rows.clear()
        self._dir_actions_scroll.hide()
        self._update_selection_label()

        # 清空结果区
        self._row_file_map = {}
        self._row_widgets = {}
        self._group_widgets = {}
        # 保留首项的状态提示卡，移除上次扫描的各组文件和末尾空白。
        while self.groups_layout.count() > 1:
            child = self.groups_layout.takeAt(1)
            if child.widget():
                child.widget().deleteLater()
            elif child.layout():
                self._clear_layout(child.layout())

        self.summary_label.setText("正在扫描文件夹…")
        self._show_results_message("正在查找符合条件的文件", "扫描结束后会自动检查重复内容。")
        self.scroll_content.updateGeometry()

        self._set_ui_state(True)
        self.scan_btn.setText("扫描中…")
        self.status_bar.showMessage("正在扫描文件…")
        self.status_label.setText("")

        exclude_dirs = self._get_exclude_dirs()
        worker = MultiDirScanThread(source_dirs, min_bytes, max_bytes, exclude_dirs)
        self._connect_worker('scan_thread', worker, generation,
                             self._on_scan_finished, self._on_scan_error)
        worker.start()

    def _on_scan_finished(self, results: list):
        thread = self.scan_thread
        cancelled = self._cancel_requested or bool(thread and getattr(thread, '_cancelled', False))
        self._scan_snapshots = dict(getattr(thread, 'file_snapshots', {}) or {})
        self._scan_failures = list(getattr(thread, 'failures', []) or [])
        self._verification_note()
        self.scan_thread = None
        self.scan_results = results
        self._scan_evidence_records = list(results)
        if self._closing or cancelled:
            self._finish_task()
            if self._closing:
                return
            self._set_ui_state(False)
            self.scan_btn.setText('开始扫描重复文件')
            self.summary_label.setText(f'已取消 · 已找到 {len(results)} 个文件，尚未检查内容是否重复')
            self._show_results_message("扫描已取消", "点击「开始扫描重复文件」重新检查。")
            self.status_bar.showMessage(self.summary_label.text())
            return
        self.status_bar.showMessage(
            f"已找到 {format_count(len(results), '个符合条件的文件', '个符合条件的文件')}，准备检查内容"
        )

        if not results:
            self._finish_task()
            self._set_ui_state(False)
            self.scan_btn.setText("开始扫描重复文件")
            self.summary_label.setText("未找到符合条件的文件" + self._verification_note())
            self._show_results_message("没有符合条件的文件", "请检查文件夹和文件大小范围后再试。")
            QMessageBox.information(self, "提示", "没有找到符合大小条件的文件" + self._verification_note())
            return

        # 自动进入哈希计算阶段
        mode = self.compare_mode.currentIndex()
        size_only_threshold = 0
        if self.size_only_large_cb.isChecked():
            size_only_threshold = parse_size(
                self.size_only_threshold_spin.value(), "GB")
        self.status_bar.showMessage("正在检查文件内容是否重复…")
        self.summary_label.setText(f"已找到 {len(results)} 个文件")
        self._show_results_message("正在查找重复文件", "检查完成后会按组显示结果。")
        self.status_label.setText("正在检查文件内容是否重复…")
        worker = MultiDirHashThread(
            self.scan_results, mode, size_only_threshold,
            file_snapshots=self._scan_snapshots)
        self.pause_btn.setText('暂停')
        self.pause_btn.setEnabled(True)
        self.pause_btn.show()
        self._connect_worker('hash_thread', worker, self._task_generation,
            self._on_hash_finished, self._on_hash_error,
            [(worker.progress, self._on_hash_progress, False),
             (worker.current_file, self._on_hash_current_file, False)])
        worker.start()

    def _on_scan_error(self, msg: str):
        thread = self.scan_thread
        self._scan_failures = list(getattr(thread, 'failures', []) or [])
        self._verification_note()
        self.scan_thread = None
        self._finish_task()
        if self._closing:
            return
        self._set_ui_state(False)
        self.scan_btn.setText("开始扫描重复文件")
        message = "已取消扫描" if self._cancel_requested else "未能完成扫描"
        self.status_bar.showMessage(message)
        self.summary_label.setText(message + self._verification_note())
        self._show_results_message(message, "请检查文件夹和扫描条件后再试。")
        if not self._cancel_requested:
            QMessageBox.critical(self, "扫描错误", msg)

    # ── 哈希计算 ─────────────────────────────────

    def _toggle_pause(self):
        worker = self.hash_thread
        if self._closing or self._cancel_requested or not worker or not worker.isRunning():
            return
        if worker.is_paused():
            worker.resume()
            self.pause_btn.setText('暂停')
            message = '正在继续检查文件内容…'
        else:
            worker.pause()
            self.pause_btn.setText('继续')
            message = '已暂停内容检查。点击「继续」后会重新检查未读完的文件。'
        self.status_label.setText(message)
        self.status_bar.showMessage(message)

    def _on_hash_current_file(self, path: str):
        if self.hash_thread and self.hash_thread.is_paused():
            return
        full_path = os.path.abspath(path)
        self.status_label.setText(f"正在检查内容：{full_path}")
        self.status_label.setToolTip(full_path)

    def _on_hash_progress(self, stage: str, done: int,
                          total: int, overall: int):
        self.progress_bar.setValue(overall)
        self.progress_bar.setFormat(f"{stage}  %p%")
        if self.hash_thread and self.hash_thread.is_paused():
            return
        detail = f"{done}/{total}" if total else "已完成"
        self.status_bar.showMessage(f"{stage}: {detail}")

    def _on_hash_finished(self, groups: list[dict]):
        thread = self.hash_thread
        cancelled = self._cancel_requested or bool(thread and getattr(thread, '_cancelled', False))
        self._hash_failures = list(getattr(thread, 'failures', []) or [])
        self._verification_note()
        self.hash_thread = None
        self._finish_task()
        if self._scan_evidence_records is None:
            self._scan_evidence_records = list(self.scan_results)
        self.dup_groups = [] if cancelled or self._closing else sorted(groups, key=is_size_only_group)
        self._row_file_map = dict(enumerate(self.scan_results))
        if self._closing:
            return
        self._set_ui_state(False)
        self.scan_btn.setText("开始扫描重复文件")
        if cancelled:
            self.summary_label.setText('已取消内容检查 · 尚不能确定文件是否重复')
            self._show_results_message("内容检查已取消", "点击「开始扫描重复文件」重新检查。")
            self.status_bar.showMessage(self.summary_label.text())
            return

        total_dup_files = sum(len(g["files"]) for g in groups)
        cross_count = sum(1 for g in groups if g.get("cross_dir", False))
        size_only_count = sum(is_size_only_group(g) for g in groups)
        group_count = len(groups)

        if group_count == 0:
            summary = "已检查的文件中未发现重复内容" + self._verification_note()
            self.summary_label.setText(summary)
            self._show_results_message("已检查的文件中未发现重复内容", "可以更换文件夹或调整扫描条件。", "check")
            self.status_bar.showMessage(summary)
            QMessageBox.information(self, "结果", summary)
            return

        summary = (f"已确认重复 {group_count - size_only_count} 组"
                   f" · 疑似重复 {size_only_count} 组 · 共 {total_dup_files} 个文件")
        if cross_count:
            summary += f" · 跨文件夹 {cross_count} 组"
        if size_only_count:
            summary += " · 批量勾选会跳过疑似重复组"
        self.summary_label.setText(summary + self._verification_note())

        self._build_results_ui()
        self._build_dir_actions()
        self._update_selection_label()

        self.status_bar.showMessage(
            f"检查完成 — 找到 {group_count} 组，共 {total_dup_files} 个文件" + self._verification_note())

    def _on_hash_error(self, msg: str):
        thread = self.hash_thread
        self._hash_failures = list(getattr(thread, 'failures', []) or [])
        self._verification_note()
        self.hash_thread = None
        self._finish_task()
        if self._closing:
            return
        self._set_ui_state(False)
        self.scan_btn.setText("开始扫描重复文件")
        message = "已取消内容检查" if self._cancel_requested else "未能完成内容检查"
        self.status_bar.showMessage(message)
        self.summary_label.setText(message + self._verification_note())
        self._show_results_message(message, "请检查文件是否仍可访问后再试。")
        if not self._cancel_requested:
            QMessageBox.critical(self, "未能检查文件内容", msg)

    # ── 结果 UI 构建 ─────────────────────────────

    def _build_results_ui(self):
        """为每个重复组构建 QGroupBox"""
        self._empty_panel.hide()
        self._checkboxes = []
        self._row_size_map = {}
        self._row_widgets = {}
        self._group_widgets = {}
        self._suspected_rows = {row[0] for group in self.dup_groups if is_size_only_group(group)
                                for row in group['files']}

        for group_idx, group in enumerate(self.dup_groups):
            gb = self._build_group_widget(group_idx, group)
            self._group_widgets[id(group)] = gb
            self.groups_layout.addWidget(gb)
        self.groups_layout.addStretch()

        self.keep_first_all_btn.setEnabled(True)
        self.keep_last_all_btn.setEnabled(True)
        self.select_all_btn.setEnabled(True)
        self.deselect_all_btn.setEnabled(True)
        self.invert_select_btn.setEnabled(True)
        self.delete_btn.setEnabled(True)

    def _build_group_widget(self, group_idx: int, group: dict) -> QGroupBox:
        file_count = len(group["files"])
        total_size = sum(s for _, _, s, _ in group["files"])
        cross = group.get("cross_dir", False)
        dir_count = group.get("dir_count", 1)
        size_only = is_size_only_group(group)
        gb, layout = _group_panel(size_only)

        op_row = QHBoxLayout()
        op_row.setSpacing(8)
        title = QLabel(f"{'疑似重复' if size_only else '重复组'} {group_idx + 1:02d}")
        title.setObjectName('sectionTitle')
        op_row.addWidget(title)
        if size_only:
            state = QLabel("仅按大小分组")
            state.setStyleSheet(
                "background: #FFF4DF; color: #8D570B; border-radius: 5px;"
                "padding: 3px 8px; font-size: 12px;")
        else:
            state = QLabel("内容相同")
            state.setStyleSheet(
                "background: #E4F5EF; color: #146A59; border-radius: 5px;"
                "padding: 3px 8px; font-size: 12px;")
        op_row.addWidget(state, alignment=Qt.AlignmentFlag.AlignVCenter)
        location = f"{dir_count} 个来源文件夹" if cross else "同一来源文件夹"
        details = QLabel(f"{file_count} 个文件 · {format_size(total_size)} · {location}")
        gb._title_label = title
        gb._details_label = details
        gb._state_label = state
        details.setObjectName('muted')
        op_row.addWidget(details)
        op_row.addStretch()
        if not size_only:
            first_btn = QPushButton("保留第一个")
            first_btn.setMinimumHeight(30)
            last_btn = QPushButton("保留最后一个")
            last_btn.setMinimumHeight(30)
            op_row.addWidget(first_btn)
            op_row.addWidget(last_btn)
            gb._keep_actions = (first_btn, last_btn)
        else:
            match_info = QLabel("请手动勾选。处理前会核对内容，至少保留一份。")
            match_info.setStyleSheet("font-size: 12px; color: #8D570B;")
            op_row.addWidget(match_info)
            gb._keep_actions = (match_info,)
        layout.addLayout(op_row)

        files_layout = QVBoxLayout()
        files_layout.setSpacing(3)
        group_cbs: list[tuple[int, QCheckBox]] = []
        album = {idx: os.path.join(root, rel) for idx, rel, _, root in group['files']}
        for file_idx, (row_idx, rel_path, size, src_dir) in enumerate(group["files"]):
            self._row_size_map[row_idx] = size
            src_label = os.path.basename(src_dir) or src_dir.replace(":", "")
            cb = _FilePathCheckBox(rel_path)
            cb.setToolTip(os.path.join(src_dir, rel_path))
            cb.setChecked(False)  # 默认不勾选 = 不删除
            cb.toggled.connect(self._update_selection_label)

            # 保留原有行容器、行号与右键操作入口。
            row_widget = QFrame()
            row_widget.setObjectName("duplicateFileRow")
            row_widget.setStyleSheet(
                "QFrame#duplicateFileRow { background: #F5F8FC; border: 0; border-radius: 7px; }"
                "QFrame#duplicateFileRow:hover { background: #EDF3FB; }")
            row_widget.setContextMenuPolicy(
                Qt.ContextMenuPolicy.CustomContextMenu)
            row_widget.customContextMenuRequested.connect(
                self._on_file_context_menu)
            row_widget._row_idx = row_idx
            row_layout_inner = QHBoxLayout(row_widget)
            row_layout_inner.setContentsMargins(10, 4, 12, 4)
            row_layout_inner.setSpacing(10)
            add_group_thumbnail(row_layout_inner, album[row_idx], album, self._row_file_map)
            row_layout_inner.addWidget(cb, 1)
            meaning = QLabel()
            row_widget._meaning_label = meaning
            action = '核对后处理' if size_only else '移动或删除'
            _file_decision(meaning, False, action)
            cb.toggled.connect(lambda checked, label=meaning, text=action: _file_decision(label, checked, text))
            row_layout_inner.addWidget(meaning, alignment=Qt.AlignmentFlag.AlignVCenter)
            source = QLabel()
            source.setTextFormat(Qt.TextFormat.PlainText)
            source.setObjectName('muted')
            source.ensurePolished()
            source.setFixedWidth(154)
            source.setText(source.fontMetrics().elidedText(src_label, Qt.TextElideMode.ElideMiddle, 150))
            source.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            source.setToolTip(src_dir)
            row_layout_inner.addWidget(source)
            file_size = QLabel(format_size(size))
            file_size.setMinimumWidth(74)
            file_size.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            file_size.setObjectName('muted')
            row_layout_inner.addWidget(file_size)
            files_layout.addWidget(row_widget)
            self._row_widgets[row_idx] = row_widget
            group_cbs.append((row_idx, cb))

        self._checkboxes.extend(group_cbs)
        layout.addLayout(files_layout)
        if not size_only:
            first_btn.clicked.connect(
                lambda checked=False: self._batched_set_group_check(group_cbs, keep_first=True)
            )
            last_btn.clicked.connect(
                lambda checked=False: self._batched_set_group_check(group_cbs, keep_first=False)
            )
        return gb

    @staticmethod
    def _set_group_check(cbs: list[tuple[int, QCheckBox]], keep_first: bool):
        """勾选 = 删除：保留第一个=勾选其余, 保留最后一个=勾选除此之外"""
        for i, (_, cb) in enumerate(cbs):
            if keep_first:
                cb.setChecked(i != 0)  # 删除除第一个外的所有
            else:
                cb.setChecked(i != len(cbs) - 1)  # 删除除最后一个外的所有

    def _batched_set_group_check(self, cbs: list[tuple[int, QCheckBox]],
                                  keep_first: bool):
        """批量版 _set_group_check，避免组内 toggled 信号风暴"""
        self._batch_updating = True
        try:
            self._set_group_check([(row, cb) for row, cb in cbs
                                   if row in self._row_file_map], keep_first)
        finally:
            self._batch_updating = False
        self._update_selection_label()

    def _on_file_context_menu(self, pos):
        """右键菜单 — 打开文件 / 打开所在文件夹"""
        widget = self.sender()
        row_idx = getattr(widget, "_row_idx", -1)
        if row_idx not in self._row_file_map:
            return
        path = self._row_file_map[row_idx][0]
        if not os.path.exists(path):
            return

        menu = QMenu(self)
        open_action = menu.addAction("📄 打开文件")
        open_action.setToolTip("使用默认程序打开此文件")
        folder_action = menu.addAction("📁 打开所在文件夹")
        folder_action.setToolTip("在资源管理器中打开此文件所在的文件夹")

        action = menu.exec(widget.mapToGlobal(pos))
        if action == open_action:
            try:
                os.startfile(path)
            except Exception as e:
                QMessageBox.warning(self, "打开失败",
                                    f"无法打开文件:\n{path}\n\n{str(e)}")
        elif action == folder_action:
            try:
                subprocess.Popen(
                    ['explorer', '/select,', os.path.normpath(path)])
            except Exception as e:
                QMessageBox.warning(
                    self, "打开失败",
                    f"无法打开文件夹:\n{os.path.dirname(path)}\n\n{str(e)}")

    # ── 目录快捷操作 ─────────────────────────────

    def _build_dir_actions(self):
        """为每个源目录生成「保留来自」「取消来自」按钮"""
        # 清空旧按钮
        while self.dir_actions_layout.count():
            child = self.dir_actions_layout.takeAt(0)
            if child.widget():
                child.widget().deleteLater()

        source_dirs = self._get_source_dirs()
        if len(source_dirs) <= 1:
            self.dir_actions_widget.setVisible(False)
            self._dir_actions_scroll.setVisible(False)
            return

        self.dir_actions_widget.setVisible(True)
        self._dir_actions_scroll.setVisible(True)

        def folder_button(path):
            button = QPushButton()
            button.ensurePolished()
            label = os.path.basename(path) or path
            label = button.fontMetrics().elidedText(label, Qt.TextElideMode.ElideMiddle, 160)
            button.setText(label.replace('&', '&&'))
            return button

        # "保留来自" 行
        self.dir_actions_layout.addWidget(QLabel("优先保留："))
        for d in source_dirs:
            btn = folder_button(d)
            btn.setProperty('role', 'tint')
            btn.setToolTip(f'保留此文件夹中的文件，勾选同组的其他重复文件。'
                           f'没有此文件夹的组和疑似重复组会取消勾选。\n{d}')
            btn.clicked.connect(
                lambda checked, sd=d: self._keep_only_from(sd)
            )
            self.dir_actions_layout.addWidget(btn)

        self.dir_actions_layout.addSpacing(12)

        # "取消来自" 行
        self.dir_actions_layout.addWidget(QLabel("取消勾选："))
        for d in source_dirs:
            btn = folder_button(d)
            btn.setToolTip(f'取消勾选这个文件夹中的文件，将它们保留下来。其他勾选不变。\n{d}')
            btn.clicked.connect(
                lambda checked, sd=d: self._deselect_from(sd)
            )
            self.dir_actions_layout.addWidget(btn)

        self.dir_actions_layout.addStretch()
        action_width = 12
        for i in range(self.dir_actions_layout.count()):
            action = self.dir_actions_layout.itemAt(i).widget()
            if action:
                action.ensurePolished()
                action_width += action.sizeHint().width() + self.dir_actions_layout.spacing()
        self.dir_actions_widget.setMinimumWidth(action_width)

    def _rows_from_dir(self, src_dir: str) -> set[int]:
        """获取属于指定源目录的所有文件行号"""
        rows = set()
        for g in self.dup_groups:
            for idx, _, _, sd in g["files"]:
                if sd == src_dir:
                    rows.add(idx)
        return rows

    def _keep_only_from(self, src_dir: str):
        """Only mark files with a verified duplicate in the preferred directory."""
        self._select_confirmed(
            lambda files: (row[0] for row in files if row[3] != src_dir),
            preferred_dir=src_dir)

    def _deselect_from(self, src_dir: str):
        """取消勾选来自指定目录的文件（不删除）"""
        deselect_rows = self._rows_from_dir(src_dir)
        self._batch_updating = True
        try:
            for row_idx, cb in self._checkboxes:
                if row_idx in deselect_rows:
                    cb.setChecked(False)
        finally:
            self._batch_updating = False
        self._update_selection_label()

    # ── 批量选择 ─────────────────────────────────

    def _replace_selection(self, rows):
        self._batch_updating = True
        try:
            for row, cb in self._checkboxes:
                cb.setChecked(row in rows)
        finally:
            self._batch_updating = False
        self._update_selection_label()

    def _select_confirmed(self, select_rows, preferred_dir=None):
        """Replace, never add to, the selection so skipped groups stay protected."""
        rows = set()
        suspected = missing = 0
        for group in self.dup_groups:
            files = group['files']
            if len(files) < 2:
                continue
            if is_size_only_group(group):
                suspected += 1
                continue
            if preferred_dir is not None and not any(row[3] == preferred_dir for row in files):
                missing += 1
                continue
            rows.update(select_rows(files))
        self._replace_selection(rows)
        notes = []
        if preferred_dir is not None:
            name = os.path.basename(preferred_dir) or preferred_dir
            notes.append(f'已优先保留「{name}」中的文件')
        notes.append(f'已勾选 {len(rows)} 个文件')
        if missing:
            notes.append(f'{missing} 组没有来自所选文件夹的文件，已跳过')
        if suspected:
            notes.append(f'已跳过 {suspected} 组疑似重复，请单独勾选')
        self.status_bar.showMessage(' · '.join(notes))

    def _set_all_check(self, checked: bool):
        if checked:
            self._select_confirmed(lambda files: (row[0] for row in files))
        else:
            self._replace_selection(set())
            self.status_bar.showMessage('已取消全部勾选')

    def _keep_first_all(self):
        self._select_confirmed(lambda files: (row[0] for row in files[1:]))

    def _keep_last_all(self):
        self._select_confirmed(lambda files: (row[0] for row in files[:-1]))

    def _invert_selection(self):
        checked = {row for row, cb in self._checkboxes if cb.isChecked()}
        self._select_confirmed(lambda files: (row[0] for row in files if row[0] not in checked))

    def _update_selection_label(self, checked=None):
        if self._batch_updating:
            return
        total_size = 0
        count = 0
        seen = set()
        size_map = self._row_size_map  # 预建映射，O(1) 查大小
        for row_idx, cb in self._checkboxes:
            if cb.isChecked() and row_idx not in seen:
                count += 1
                seen.add(row_idx)
                total_size += size_map.get(row_idx, 0)
        suspected = len(seen & self._suspected_rows)
        notice = f' · {suspected} 个待核对' if suspected else ''
        self.selection_label.setText(
            f"已选 {format_count(count, '个文件', '个文件')} · {format_size(total_size)}{notice}")
        if checked is not None:
            self.status_bar.showMessage('移动或删除前会核对每个勾选文件与保留文件的完整内容。')
        self.delete_btn.setEnabled(count > 0 and not self._operation_busy)
        self.move_btn.setEnabled(count > 0 and not self._operation_busy)

    def _get_selected_files(self) -> list[tuple[str, int, str]]:
        """获取所有勾选的文件（3-tuple），用于删除"""
        selected_rows = set()
        for row_idx, cb in self._checkboxes:
            if cb.isChecked():
                selected_rows.add(row_idx)

        files = []
        for row_idx in sorted(selected_rows):
            if row_idx in self._row_file_map:
                files.append(self._row_file_map[row_idx])
        return files

    def _on_operation_file_result(self, path, target, status, reason):
        if self._operation_busy:
            # Hide completed rows immediately. Reconcile selection, group totals
            # and the inventory once from the final report, even on cancellation.
            if status == '成功':
                if self._active_rows_by_path is None:
                    self._active_rows_by_path = {
                        os.path.normcase(entry[0]): row for row, entry in self._row_file_map.items()}
                widget = self._row_widgets.get(self._active_rows_by_path.get(os.path.normcase(path)))
                if widget:
                    widget.hide()
            return
        self._apply_cleanup_results([dict(path=path, status=status)])

    def _apply_cleanup_results(self, records):
        self._active_rows_by_path = None
        completed = {os.path.normcase(row['path']) for row in records if row.get('status') == '成功'}
        skipped = {os.path.normcase(row['path']) for row in records if row.get('status') == '跳过'}
        if not completed and not skipped:
            return
        if skipped:
            # Size matches with different contents remain visible and unmarked.
            self._batch_updating = True
            try:
                for row, cb in self._checkboxes:
                    entry = self._row_file_map.get(row)
                    if entry and os.path.normcase(entry[0]) in skipped:
                        cb.setChecked(False)
                        widget = self._row_widgets.get(row)
                        if widget and row in self._suspected_rows:
                            widget._meaning_label.setText('内容不同 · 已保留')
            finally:
                self._batch_updating = False
        if not completed:
            self._update_selection_label()
            return
        removed = {row for row, entry in self._row_file_map.items()
                   if os.path.normcase(entry[0]) in completed}
        self.scan_results = [entry for entry in self.scan_results
                             if os.path.normcase(entry[0]) not in completed]
        self._suspected_rows.difference_update(removed)
        for row in removed:
            self._row_file_map.pop(row, None)
            self._row_size_map.pop(row, None)
            widget = self._row_widgets.pop(row, None)
            if widget:
                widget.hide()
        self._checkboxes = [(row, cb) for row, cb in self._checkboxes if row not in removed]
        for group in self.dup_groups:
            if not any(entry[0] in removed for entry in group['files']):
                continue
            group['files'] = [entry for entry in group['files'] if entry[0] not in removed]
            widget = self._group_widgets.get(id(group))
            if not widget:
                continue
            remaining = len(group['files'])
            if remaining == 0:
                widget.hide()
            else:
                size = sum(entry[2] for entry in group['files'])
                widget._details_label.setText(f'剩余 {remaining} 个文件 · {format_size(size)}')
                if remaining == 1:
                    widget._title_label.setText('已清理 · 剩余文件')
                    widget._state_label.hide()
                    for action in widget._keep_actions:
                        action.hide()
        self.dup_groups = [group for group in self.dup_groups if group['files']]
        active_groups = [group for group in self.dup_groups if len(group['files']) > 1]
        suspected = sum(is_size_only_group(group) for group in active_groups)
        remaining_files = sum(len(group['files']) for group in self.dup_groups)
        remaining_size = sum(entry[2] for group in self.dup_groups for entry in group['files'])
        self.summary_label.setText(
            f'列表剩余 {remaining_files} 个文件 · {format_size(remaining_size)}'
            f' · 当前仍有 {len(active_groups) - suspected} 组重复 · 疑似重复 {suspected} 组')
        self._update_selection_label()

    def _show_operation_results(self):
        if self._closing or self._task_is_busy() or not self.last_operation_results:
            return
        callback = (self._retry_delete_results if self._last_operation == '删除'
                    else self._retry_move_results)
        OperationResultsDialog(self._last_operation + '结果', self.last_operation_results,
                               self, retry_callback=callback, cancelled=getattr(self, '_last_operation_cancelled', False)).exec()

    def _retry_delete_results(self, records):
        if self._closing or self._task_is_busy() or not self._prepare_retry_snapshots(records):
            return
        if not getattr(self, '_next_history_parent_id', None):
            self._next_history_parent_id = getattr(self, '_last_operation_history_id', None)
        files = [(row['path'], row.get('size', 0), row.get('source_dir', ''))
                 for row in records]
        self._start_delete(files_to_delete=files,
                           force_permanent=any(row.get('force_permanent') for row in records))

    def _retry_move_results(self, records):
        if self._closing or self._task_is_busy() or not self._prepare_retry_snapshots(records):
            return
        if not getattr(self, '_next_history_parent_id', None):
            self._next_history_parent_id = getattr(self, '_last_operation_history_id', None)
        if records:
            self.move_dest_edit.setText(records[0].get('dest_dir', self.move_dest_edit.text()))
        files = [(row['path'], row.get('size', 0), row.get('source_dir', ''))
                 for row in records]
        self._start_move(files_to_move=files)

    def _prepare_retry_snapshots(self, records):
        self._next_source_snapshots = None
        self._next_cleanup_is_retry = False
        self._next_retained_candidates = None
        snapshots = {}
        if records and all(row.get('duplicate_cleanup') is False for row in records):
            retained = None
        elif records and all(row.get('duplicate_cleanup') is True for row in records):
            retained = {}
        else:
            QMessageBox.warning(self, '请重新扫描',
                '无法确认上次选择保留的文件是否仍在。请重新扫描后再操作。')
            return False
        for row in records:
            snapshot = row.get('source_snapshot')
            if not isinstance(snapshot, dict) or not snapshot:
                QMessageBox.warning(self, '请重新扫描',
                    '无法确认文件自上次操作后是否有变化。请重新扫描后再操作。')
                return False
            try:
                key = normalize_path(row.get('path'))
            except (OSError, TypeError, ValueError):
                QMessageBox.warning(self, '请重新扫描', '找不到上次操作的文件位置，请重新扫描后再操作。')
                return False
            snapshots[row['path']] = dict(snapshot)
            if retained is not None:
                candidates = row.get('retained_candidates')
                if (not isinstance(candidates, list) or not candidates or any(
                        not isinstance(candidate, dict) or not candidate.get('path')
                        or not isinstance(candidate.get('source_snapshot'), dict)
                        or not candidate['source_snapshot'] for candidate in candidates)):
                    QMessageBox.warning(self, '请重新扫描',
                        '无法确认上次选择保留的文件是否仍在或是否有变化。请重新扫描后再操作。')
                    return False
                retained[key] = [
                    dict(candidate, source_snapshot=dict(candidate['source_snapshot']))
                    for candidate in candidates]
        self._next_source_snapshots = snapshots
        self._next_cleanup_is_retry = True
        self._next_retained_candidates = retained
        return True

    def _cleanup_plan(self, files, is_retry, retained):
        if is_retry:
            if retained is not None:
                for path, _, _ in files:
                    validate_retained_candidates(retained, path)
            return retained
        inventory = (self._scan_evidence_records if self._scan_evidence_records is not None
                     else self.scan_results)
        return build_retained_candidates(self.dup_groups, inventory,
            self._scan_snapshots, [path for path, _, _ in files])

    def _operation_snapshots(self, files, snapshots=None):
        if snapshots is None:
            snapshots = self._scan_snapshots
        return {path: dict(snapshots[path]) for path, _, _ in files if path in snapshots}

    def _adopt_operation_report(self, operation, thread):
        self._last_operation_history_id = getattr(thread, 'history_id', None)
        self._last_operation_history_error = str(getattr(thread, 'history_error', '') or '')
        records = list(getattr(thread, 'results', []) or [])
        self.last_operation_results = records
        self._last_operation = operation
        self._last_operation_cancelled = (self._cancel_requested
            or bool(getattr(thread, 'cancelled', False)))
        from task_center import remember_result
        from operation_results import completion_text
        remember_result(operation, self._last_operation_history_id,
                        completion_text(records, self._last_operation_cancelled),
                        getattr(thread, 'dest_dir', '') if operation == '移动' else '')
        if not self._closing:
            self._apply_cleanup_results(records)
        self._finish_task()
        return records

    def _history_summary(self):
        summary = summarize_results(self.last_operation_results, self._last_operation_cancelled)
        error = self._last_operation_history_error
        suffix = ' · 记录未保存'
        current = self.summary_label.text()
        if current.endswith(suffix):
            current = current[:-len(suffix)]
        self.summary_label.setText(current + (suffix if error else ''))
        self._verification_note()
        detail = '记录未保存：' + error if error else ''
        if detail:
            previous = self.summary_label.toolTip()
            self.summary_label.setToolTip((previous + '\n\n' if previous else '') + detail)
            summary += '；记录未保存，可查看本次结果'
        self.status_label.setToolTip(detail)
        self.status_bar.setToolTip(detail)
        self.results_btn.setToolTip(detail)
        return summary

    def _confirm_file_operation(self, title, message, files):
        dialog = QMessageBox(self)
        dialog.setWindowTitle(title)
        dialog.setIcon(QMessageBox.Icon.Question)
        dialog.setText(message)
        dialog.setDetailedText('\n'.join(path for path, _, _ in files))
        dialog.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        dialog.setDefaultButton(QMessageBox.StandardButton.No)
        return dialog.exec() == QMessageBox.StandardButton.Yes

    # ── 删除 ─────────────────────────────────────

    def _start_delete(self, force_permanent: bool = False,
                      files_to_delete: list = None):
        if self._closing or self._task_is_busy():
            return
        revision = self._review_revision()
        source_snapshots = getattr(self, '_next_source_snapshots', None)
        self._next_source_snapshots = None
        is_retry = self._next_cleanup_is_retry
        retained = self._next_retained_candidates
        self._next_cleanup_is_retry = False
        self._next_retained_candidates = None
        history_parent = getattr(self, '_next_history_parent_id', None)
        self._next_history_parent_id = None
        if files_to_delete is None:
            # 勾选 = 标记删除
            files_to_delete = self._get_selected_files()

        if not files_to_delete:
            QMessageBox.warning(self, "提示", "没有文件需要删除")
            return

        try:
            retained = self._cleanup_plan(files_to_delete, is_retry, retained)
        except CleanupSafetyError as error:
            QMessageBox.warning(self, '每组至少保留一个文件', str(error) + '\n请重新扫描，并为每组至少保留一个未勾选的文件。')
            return

        total_size = sum(s for _, s, _ in files_to_delete)

        if force_permanent:
            msg = (f"如果仍无法移到回收站，将永久删除以下 {len(files_to_delete)} 个文件。\n"
                   f"永久删除后，无法从回收站恢复。\n\n"
                   f"总大小: {format_size(total_size)}\n\n"
                   f"确定要永久删除吗？")
        else:
            msg = (f"将勾选的文件移到回收站？\n\n"
                   f"共 {len(files_to_delete)} 个文件\n"
                   f"总大小: {format_size(total_size)}\n\n"
                   f"需要时可从回收站恢复。未勾选的文件会保留。")

        msg += _suspected_cleanup_notice(retained)
        if not self._confirm_file_operation(
                '确认永久删除' if force_permanent else '确认删除', msg, files_to_delete):
            return
        if not self._review_is_current(revision):
            return

        generation = self._begin_task('删除')
        self._set_delete_ui_state(True)
        self.status_bar.showMessage("正在删除文件…" if not force_permanent
                                    else "正在永久删除文件…")
        worker = DeleteThread(files_to_delete, force_permanent=force_permanent)
        worker.history_parent_id = history_parent
        worker.source_snapshots = self._operation_snapshots(files_to_delete, source_snapshots)
        worker.retained_candidates = retained
        self._connect_worker('delete_thread', worker, generation,
            self._on_delete_finished, self._on_delete_error,
            [(worker.progress, self._on_delete_progress, False),
             (worker.current_file, self._on_delete_current_file, False),
             (worker.file_result, self._on_operation_file_result, True)])
        worker.start()

    def _on_delete_progress(self, done: int, total: int):
        if total > 0:
            self.progress_bar.setValue(int(done / total * 100))
        self.status_bar.showMessage(f"删除中: {done}/{total}")

    def _on_delete_current_file(self, filename: str):
        self.status_label.setText(f"已删除: {filename}")

    def _on_delete_finished(self, success: int, fail: int,
                            errors: list = None,
                            permanent_candidates: list = None):
        thread = self.delete_thread
        records = self._adopt_operation_report('删除', thread)
        cancelled = self._last_operation_cancelled
        self.delete_thread = None
        self._operation_busy = False
        if self._closing:
            return
        self._set_delete_ui_state(False)
        self.results_btn.setEnabled(bool(records))
        self._update_selection_label()
        summary = self._history_summary()
        self.status_bar.showMessage(summary)
        self.status_label.setText(summary)

        # 有 send2trash 失败的文件 → 询问是否永久删除
        if permanent_candidates and not cancelled:
            revision = self._review_revision()
            # 显示失败文件 + 错误原因
            detail_parts = []
            for err in (errors or [])[:5]:
                detail_parts.append(err)
            if len(errors or []) > 5:
                detail_parts.append(f"…及其他 {len(errors) - 5} 个文件")
            detail = "\n---\n".join(detail_parts)
            reply = QMessageBox.question(
                self, "回收站失败",
                f"成功移到回收站: {success} 个文件\n"
                f"无法移到回收站: {len(permanent_candidates)} 个文件\n\n"
                f"{detail}\n\n"
                f"是否永久删除这些文件？（不可恢复！）",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply == QMessageBox.StandardButton.Yes and self._review_is_current(revision):
                # 重新打包这些文件并永久删除
                files_to_delete = [
                    (row['path'], row.get('size', 0), row.get('source_dir', ''))
                    for row in records if row['path'] in permanent_candidates
                ]
                if not self._prepare_retry_snapshots([
                        row for row in records if row['path'] in permanent_candidates]):
                    return
                self._next_history_parent_id = self._last_operation_history_id
                self._start_delete(force_permanent=True,
                                   files_to_delete=files_to_delete)
                return
            else:
                return

        if not getattr(self, '_closing', False):
            QMessageBox.information(self, '删除结果', summary + '\n\n列表已更新，详情可点击「查看上次结果」。')

    def _on_delete_error(self, msg: str):
        self._adopt_operation_report('删除', self.delete_thread)
        self.delete_thread = None
        self._operation_busy = False
        if self._closing:
            return
        self._set_delete_ui_state(False)
        self.results_btn.setEnabled(bool(self.last_operation_results))
        summary = self._history_summary()
        self.status_bar.showMessage(summary)
        self.status_label.setText(summary)
        if not self._cancel_requested:
            QMessageBox.critical(self, "删除错误", msg + '\n\n' + summary)

    # ── 移动文件 ─────────────────────────────────

    def _browse_move_dest(self):
        path = select_directory(
            self, "选择移动到的文件夹", self.move_dest_edit.text().strip())
        if path:
            self._set_move_dest(path)

    def _set_move_dest(self, path: str):
        if not os.path.isdir(path):
            return
        path = os.path.normpath(os.path.abspath(path))
        remember_directory(path)
        self.move_dest_edit.setText(path)

    def _start_move(self, files_to_move=None):
        if self._closing or self._task_is_busy():
            return
        revision = self._review_revision()
        source_snapshots = getattr(self, '_next_source_snapshots', None)
        self._next_source_snapshots = None
        is_retry = self._next_cleanup_is_retry
        retained = self._next_retained_candidates
        self._next_cleanup_is_retry = False
        self._next_retained_candidates = None
        history_parent = getattr(self, '_next_history_parent_id', None)
        self._next_history_parent_id = None
        dest = self.move_dest_edit.text().strip()
        if not dest:
            QMessageBox.warning(self, "请选择文件夹", "请先选择勾选文件要移动到哪里。")
            return
        if not os.path.exists(dest):
            reply = QMessageBox.question(
                self, "需要创建文件夹",
                f"这个文件夹还不存在：\n{dest}\n\n开始移动时创建它？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if not self._review_is_current(revision):
                return
            if reply != QMessageBox.StandardButton.Yes:
                return

        # 移动勾选的重复文件（与删除按钮一致：勾选 = 标记操作）
        if files_to_move is None or isinstance(files_to_move, bool):
            files_to_move = self._get_selected_files()

        if not files_to_move:
            QMessageBox.warning(self, "提示", "没有文件需要移动")
            return

        try:
            retained = self._cleanup_plan(files_to_move, is_retry, retained)
        except CleanupSafetyError as error:
            QMessageBox.warning(self, '每组至少保留一个文件', str(error) + '\n请重新扫描，并为每组至少保留一个未勾选的文件。')
            return

        total_size = sum(s for _, s, _ in files_to_move)
        if not self._confirm_file_operation(
            '确认移动', f"将勾选的文件移动到下面的文件夹？\n\n"
            f"共 {len(files_to_move)} 个文件\n"
            f"总大小: {format_size(total_size)}\n\n"
            f"移动到：{dest}\n\n移动后，文件会从原位置移走。未勾选的文件会保留。"
            + _suspected_cleanup_notice(retained), files_to_move):
            return
        if not self._review_is_current(revision):
            return

        generation = self._begin_task('移动')
        self._set_move_ui_state(True)
        self.status_bar.showMessage("正在移动文件…")
        worker = MoveThread(files_to_move, dest)
        worker.history_parent_id = history_parent
        worker.source_snapshots = self._operation_snapshots(files_to_move, source_snapshots)
        worker.retained_candidates = retained
        self._connect_worker('move_thread', worker, generation,
            self._on_move_finished, self._on_move_error,
            [(worker.progress, self._on_move_progress, False),
             (worker.current_file, self._on_move_current_file, False),
             (worker.file_result, self._on_operation_file_result, True)])
        worker.start()

    def _on_move_progress(self, done: int, total: int):
        if total > 0:
            self.progress_bar.setValue(int(done / total * 100))
        self.status_bar.showMessage(f"移动中: {done}/{total}")

    def _on_move_current_file(self, filename: str):
        self.status_label.setText(f"已移动: {filename}")

    def _on_move_finished(self, success: int, fail: int):
        thread = self.move_thread
        self._adopt_operation_report('移动', thread)
        cancelled = self._last_operation_cancelled
        self.move_thread = None
        self._operation_busy = False
        if self._closing:
            return
        self._set_move_ui_state(False)
        self.results_btn.setEnabled(bool(self.last_operation_results))
        self._update_selection_label()
        summary = self._history_summary()
        self.status_bar.showMessage(summary)
        self.status_label.setText(summary)
        if not getattr(self, '_closing', False):
            QMessageBox.information(self, '移动结果', summary + '\n\n列表已更新，详情可点击「查看上次结果」。')

    def _on_move_error(self, msg: str):
        self._adopt_operation_report('移动', self.move_thread)
        self.move_thread = None
        self._operation_busy = False
        if self._closing:
            return
        self._set_move_ui_state(False)
        self.results_btn.setEnabled(bool(self.last_operation_results))
        summary = self._history_summary()
        self.status_bar.showMessage(summary)
        self.status_label.setText(summary)
        if not self._cancel_requested:
            QMessageBox.critical(self, "移动错误", msg + '\n\n' + summary)

    # ── UI 状态管理 ──────────────────────────────

    def _set_ui_state(self, busy: bool):
        self.pause_btn.hide()
        self._activity_widget.setVisible(busy)
        self.src_list.setEnabled(not busy)
        self.add_dir_btn.setEnabled(not busy)
        self.remove_dir_btn.setEnabled(not busy)
        self.clear_dirs_btn.setEnabled(not busy)
        self.exclude_list.setEnabled(not busy)
        self.exclude_add_btn.setEnabled(not busy)
        self.exclude_remove_btn.setEnabled(not busy)
        self.exclude_clear_btn.setEnabled(not busy)
        self.min_spin.setEnabled(not busy)
        self.max_spin.setEnabled(not busy)
        self.min_unit.setEnabled(not busy)
        self.max_unit.setEnabled(not busy)
        self.compare_mode.setEnabled(not busy)
        self.size_only_large_cb.setEnabled(not busy)
        self.size_only_threshold_spin.setEnabled(
            not busy and self.size_only_large_cb.isChecked())
        self.scan_btn.setEnabled(not busy)
        self.select_all_btn.setEnabled(not busy)
        self.deselect_all_btn.setEnabled(not busy)
        self.invert_select_btn.setEnabled(not busy)
        self.keep_first_all_btn.setEnabled(not busy)
        self.keep_last_all_btn.setEnabled(not busy)
        self.delete_btn.setEnabled(not busy and len(self.dup_groups) > 0)
        self.move_btn.setEnabled(not busy and len(self.dup_groups) > 0)
        self.move_dest_btn.setEnabled(not busy)
        self.progress_bar.setVisible(busy)
        self.cancel_btn.setVisible(busy)
        if busy:
            self.progress_bar.setFormat('%p%')
            self.progress_bar.setValue(0)

    def _set_delete_ui_state(self, deleting: bool):
        self._operation_busy = deleting
        self.scan_btn.setEnabled(not deleting)
        self.results_btn.setEnabled(not deleting and bool(self.last_operation_results))
        self._activity_widget.setVisible(deleting)
        self.delete_btn.setEnabled(not deleting)
        self.move_btn.setEnabled(not deleting)
        self.move_dest_btn.setEnabled(not deleting)
        self.select_all_btn.setEnabled(not deleting)
        self.deselect_all_btn.setEnabled(not deleting)
        self.invert_select_btn.setEnabled(not deleting)
        self.keep_first_all_btn.setEnabled(not deleting)
        self.keep_last_all_btn.setEnabled(not deleting)
        self.dir_actions_widget.setEnabled(not deleting)
        self._set_group_boxes_enabled(not deleting)
        self.progress_bar.setVisible(deleting)
        self.cancel_btn.setVisible(deleting)
        if deleting:
            self.progress_bar.setFormat('%p%')
            self.progress_bar.setValue(0)

    def _set_move_ui_state(self, moving: bool):
        self._operation_busy = moving
        self.scan_btn.setEnabled(not moving)
        self.results_btn.setEnabled(not moving and bool(self.last_operation_results))
        self._activity_widget.setVisible(moving)
        self.move_btn.setEnabled(not moving)
        self.delete_btn.setEnabled(not moving)
        self.move_dest_btn.setEnabled(not moving)
        self.select_all_btn.setEnabled(not moving)
        self.deselect_all_btn.setEnabled(not moving)
        self.invert_select_btn.setEnabled(not moving)
        self.keep_first_all_btn.setEnabled(not moving)
        self.keep_last_all_btn.setEnabled(not moving)
        self.dir_actions_widget.setEnabled(not moving)
        self._set_group_boxes_enabled(not moving)
        self.progress_bar.setVisible(moving)
        self.cancel_btn.setVisible(moving)
        if moving:
            self.progress_bar.setFormat('%p%')
            self.progress_bar.setValue(0)

    def _set_group_boxes_enabled(self, enabled: bool):
        for i in range(self.groups_layout.count()):
            w = self.groups_layout.itemAt(i).widget()
            if isinstance(w, QGroupBox):
                w.setEnabled(enabled)

    # ── 取消 & 关闭 ──────────────────────────────

    def _cancel_operation(self):
        # Keep the request even if a worker has stopped and its result signal
        # is still queued. That request also blocks the scan -> hash handoff.
        self._cancel_requested = True
        self._cancel_serial += 1
        workers = set(self._lifecycle_workers)
        workers.update(thread for thread in
            (self.scan_thread, self.hash_thread, self.delete_thread, self.move_thread)
            if thread is not None)
        for worker in workers:
            worker.cancel()
        if workers or self._active_task is not None:
            self.cancel_btn.setEnabled(False)
            self.pause_btn.setEnabled(False)
            self.status_bar.showMessage('正在取消，等待当前文件处理完成…')

    def closeEvent(self, event):
        self._closing = True
        self._cancel_operation()
        cancel_and_wait_for_threads(
            [self.scan_thread, self.hash_thread, self.delete_thread,
             self.move_thread, *self._lifecycle_workers],
            self.status_bar.showMessage,
        )
        event.accept()

    @staticmethod
    def _clear_layout(layout):
        while layout.count():
            child = layout.takeAt(0)
            if child.widget():
                child.widget().deleteLater()
            elif child.layout():
                MultiDirDedupWindow._clear_layout(child.layout())


# ═══════════════════════════════════════════════════════
