"""
File Copy Tool — 按大小过滤选择拷贝文件，支持重复文件识别
Python + PyQt6 — 重复文件识别与多目录比对模块
"""
import sys
import os
import pickle
import shutil
import xxhash
import atexit
import send2trash
import subprocess
from pathlib import Path
from typing import Optional
import time
import threading
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed, wait, FIRST_COMPLETED, Future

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
from disk_utils import LARGE_FILE_HASH_THRESHOLD, StorageAwareHashExecutor
from theme import make_header, icon, attach_empty_state
from operation_results import (OperationResultsDialog, describe_file_error,
                               summarize_results)
from operation_history import record_operation
from file_identity import (FileChangedError, snapshot_file, snapshot_from_stat,
                           same_snapshot, require_snapshot, lookup_snapshot)
from task_guard import reserve_paths, TaskConflictError, normalize_path
from cleanup_safety import (retained_read_paths, validate_retained_candidates,
                            build_retained_candidates, CleanupSafetyError,
                            verify_retained_content)


def _retained_record(mapping, path):
    if not isinstance(mapping, dict):
        return None
    return mapping.get(normalize_path(path), [])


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
        self.setText(self.fontMetrics().elidedText(
            self._display_path, Qt.TextElideMode.ElideMiddle, max(40, self.width() - 28)))


# ── 全局哈希缓存（完整哈希与取样哈希分开持久化） ──
def _get_legacy_cache_dir() -> str:
    """旧版缓存目录，用于自动迁移已有的完整哈希缓存。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))

_CACHE_DIR = os.path.join(get_app_data_dir(), "cache")
_CACHE_FILE = os.path.join(_CACHE_DIR, "full_hash_cache.pkl")
_PARTIAL_CACHE_FILE = os.path.join(_CACHE_DIR, "partial_hash_cache.pkl")
_LEGACY_CACHE_FILE = os.path.join(
    _get_legacy_cache_dir(), "_hash_cache.pkl")
_MAX_CACHE_ENTRIES = 1000000
_CACHE_VERSION = 3
_PARTIAL_CACHE_VERSION = 2
_CACHE_CHECKPOINT_SECONDS = 60.0
_MEDIUM_SAMPLE_THRESHOLD = 128 * 1024 * 1024
_MEDIUM_SAMPLE_POINTS = 5
_MEDIUM_SAMPLE_BYTES = 512 * 1024
_LARGE_SAMPLE_POINTS = 9
_LARGE_SAMPLE_BYTES = 1024 * 1024
_hash_cache: dict[str, tuple[str, float, int]] = {}
_partial_hash_cache: dict[str, tuple[str, float, int, str]] = {}
_cache_lock = threading.Lock()          # 多窗口并发哈希时保护缓存读写
_checkpoint_lock = threading.Lock()
_save_executor = ThreadPoolExecutor(max_workers=1)
_cache_generation = 0
_cache_dirty = False
_last_checkpoint_monotonic = time.monotonic()

# ── 崩溃追踪：每个哈希 worker 持有一个正在处理文件标记 ──
_CRASH_LOG = os.path.join(_get_legacy_cache_dir(), "_hash_crash.txt")
_HASH_MARKER_DIR = os.path.join(get_app_data_dir(), "hash-inflight")
_SKIP_PATHS: set[str] = set()  # 已知会导致崩溃的文件路径


def _skip_path_key(path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


def _process_is_running(pid: int) -> bool:
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (OSError, SystemError):
        return False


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
                pid = -1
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


def _read_cache_file(path: str, expected_version: int):
    try:
        with open(path, "rb") as cache_file:
            raw = pickle.load(cache_file)
        if (not isinstance(raw, dict)
                or raw.get("_v") != expected_version
                or not isinstance(raw.get("entries"), dict)):
            return None
        return raw["entries"]
    except (FileNotFoundError, pickle.UnpicklingError, KeyError,
            ValueError, EOFError, OSError, TypeError):
        return None


def _atomic_write_cache(path: str, data: dict) -> None:
    """Write one cache through a same-directory temporary file."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp_path = ""
    try:
        with tempfile.NamedTemporaryFile(
                mode="wb", delete=False, dir=os.path.dirname(path),
                prefix=".cache-", suffix=".tmp") as cache_file:
            temp_path = cache_file.name
            pickle.dump(data, cache_file, protocol=pickle.HIGHEST_PROTOCOL)
            cache_file.flush()
            os.fsync(cache_file.fileno())
        os.replace(temp_path, path)
        temp_path = ""
    finally:
        if temp_path:
            try:
                os.remove(temp_path)
            except OSError:
                pass


def _trim_cache_items(items: list) -> list:
    if len(items) > _MAX_CACHE_ENTRIES:
        items.sort(key=lambda item: item[1][1])
        return items[-_MAX_CACHE_ENTRIES:]
    return items


def _cache_payload(version: int, items: list) -> dict:
    return {
        "_v": version,
        "entries": dict(_trim_cache_items(items)),
    }


def _load_hash_cache() -> None:
    """Load both caches and migrate the legacy full-hash cache once."""
    global _hash_cache, _partial_hash_cache
    global _cache_dirty, _cache_generation

    full_entries = _read_cache_file(_CACHE_FILE, _CACHE_VERSION)
    migrated = False
    if full_entries is None:
        full_entries = _read_cache_file(_LEGACY_CACHE_FILE, _CACHE_VERSION)
        migrated = full_entries is not None
    partial_entries = _read_cache_file(
        _PARTIAL_CACHE_FILE, _PARTIAL_CACHE_VERSION)

    _hash_cache = full_entries or {}
    _partial_hash_cache = partial_entries or {}
    if migrated:
        _cache_generation += 1
        _cache_dirty = True
        try:
            _atomic_write_cache(
                _CACHE_FILE,
                _cache_payload(_CACHE_VERSION,
                               list(_hash_cache.items())),
            )
            _cache_dirty = False
        except OSError:
            pass


def _snapshot_caches():
    with _cache_lock:
        return (
            list(_hash_cache.items()),
            list(_partial_hash_cache.items()),
            _cache_generation,
        )


def _save_cache_worker() -> None:
    """Snapshot and atomically persist full and partial caches."""
    global _cache_dirty
    try:
        full_items, partial_items, generation = _snapshot_caches()
        _atomic_write_cache(
            _CACHE_FILE,
            _cache_payload(_CACHE_VERSION, full_items),
        )
        _atomic_write_cache(
            _PARTIAL_CACHE_FILE,
            _cache_payload(_PARTIAL_CACHE_VERSION, partial_items),
        )
        with _cache_lock:
            if generation == _cache_generation:
                _cache_dirty = False
    except Exception:
        # 缓存失败不能中断扫描；保留 dirty 状态供下一检查点重试。
        with _cache_lock:
            _cache_dirty = True


def save_hash_cache() -> None:
    """Queue a non-blocking atomic save of both caches."""
    _save_executor.submit(_save_cache_worker)


def _maybe_checkpoint_cache() -> None:
    """Persist dirty cache data at most once per 60 seconds while hashing."""
    global _last_checkpoint_monotonic
    now = time.monotonic()
    with _cache_lock:
        dirty = _cache_dirty
    with _checkpoint_lock:
        if (not dirty
                or now - _last_checkpoint_monotonic
                < _CACHE_CHECKPOINT_SECONDS):
            return
        _last_checkpoint_monotonic = now
    save_hash_cache()


def _save_hash_cache_sync() -> None:
    """Synchronously and atomically persist both caches at normal exit."""
    try:
        full_items, partial_items, _ = _snapshot_caches()
        _atomic_write_cache(
            _CACHE_FILE,
            _cache_payload(_CACHE_VERSION, full_items),
        )
        _atomic_write_cache(
            _PARTIAL_CACHE_FILE,
            _cache_payload(_PARTIAL_CACHE_VERSION, partial_items),
        )
    except Exception:
        pass


def compute_file_hash(filepath: str, cancel_event: threading.Event = None) -> str:
    """计算文件 xxHash (xxh128)。
    Always read current content; metadata alone cannot prove cache freshness.
    Persist results for format compatibility, but never authorize comparisons
    from them. On Windows st_ctime is creation time, and an in-place writer can
    preserve both size and modification time.
    """
    global _cache_generation, _cache_dirty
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
        result = h.hexdigest()
        try:
            with _cache_lock:
                _hash_cache[abspath] = (result, initial['mtime_ns'] / 10**9, initial['size'], initial)
                _cache_generation += 1
                _cache_dirty = True
            _maybe_checkpoint_cache()
        except OSError:
            pass
        return result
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
    global _cache_generation, _cache_dirty
    abspath = os.path.abspath(filepath)
    if cancel_event and cancel_event.is_set():
        return ""
    try:
        initial = snapshot_file(abspath)
        file_size = initial['size']
        profile, sample_plan = _build_partial_sample_plan(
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
        result = h.hexdigest()
        try:
            with _cache_lock:
                _partial_hash_cache[abspath] = (
                    result, initial['mtime_ns'] / 10**9, file_size,
                    profile, initial,
                )
                _cache_generation += 1
                _cache_dirty = True
            _maybe_checkpoint_cache()
        except OSError:
            pass
        return result
    except (OSError, FileChangedError):
        return ""


# 启动时加载缓存 + 崩溃跳过列表，退出时保存
_load_hash_cache()
_load_skip_list()
atexit.register(_save_hash_cache_sync)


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
        layout.setSpacing(16)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.addWidget(make_header(
            "选择要复制的文件", "为每一组，选出需要复制的文件",
            "勾选的文件会加入复制列表，未勾选的不复制。这里只调整复制列表，不会删除原文件。"))

        # ─── 顶栏 ───
        top = QHBoxLayout()
        top.setSpacing(8)
        dup_count = sum(len(g["files"]) for g in self.groups)
        group_count = len(self.groups)
        count_label = QLabel(f"{group_count} 组重复 · {dup_count} 个文件")
        count_label.setStyleSheet("font-weight: 600; color: #172B3A;")
        top.addWidget(count_label)

        top.addStretch()

        self.keep_first_all_btn = QPushButton("每组只复制第一个")
        top.addWidget(self.keep_first_all_btn)

        self.keep_last_all_btn = QPushButton("每组只复制最后一个")
        top.addWidget(self.keep_last_all_btn)
        top.addSpacing(10)

        self.select_all_btn = QPushButton("全选")
        top.addWidget(self.select_all_btn)

        self.deselect_all_btn = QPushButton("取消全选")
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
        self.selection_label.setStyleSheet("color: #147D70; font-size: 12px;")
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
        short_hash = group["hash"][:12]
        file_count = len(group["files"])
        total_size = sum(s for _, _, s in group["files"])
        gb = QGroupBox()
        gb.setStyleSheet(
            "QGroupBox { background: #FFFFFF; border: 1px solid #E3E9ED;"
            "border-radius: 12px; margin: 0; }")

        layout = QVBoxLayout(gb)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)

        # 操作按钮行
        op_row = QHBoxLayout()
        title = QLabel(f"重复组 {group_idx + 1:02d}")
        title.setStyleSheet("font-weight: 600; font-size: 14px; color: #172B3A;")
        op_row.addWidget(title)
        details = QLabel(f"{file_count} 个文件 · {format_size(total_size)}")
        details.setStyleSheet("color: #748593; font-size: 12px;")
        op_row.addWidget(details)
        op_row.addStretch()
        first_btn = QPushButton("只复制第一个")
        first_btn.setMinimumHeight(30)
        last_btn = QPushButton("只复制最后一个")
        last_btn.setMinimumHeight(30)
        op_row.addWidget(first_btn)
        op_row.addWidget(last_btn)
        layout.addLayout(op_row)
        hash_label = QLabel("已检查内容，这组文件内容相同")
        hash_label.setStyleSheet("font-size: 11px; color: #147D70;")
        layout.addWidget(hash_label)

        # 文件列表（QCheckBox 纵向排列）
        files_layout = QVBoxLayout()
        files_layout.setSpacing(3)

        group_cbs: list[tuple[int, QCheckBox]] = []
        for file_idx, (row_idx, rel_path, size) in enumerate(group["files"]):
            row = QFrame()
            row.setStyleSheet("QFrame { background: #F7F9FA; border: 0; border-radius: 6px; }")
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(12, 9, 12, 9)
            cb = _FilePathCheckBox('复制此文件 · ' + rel_path)
            cb.setToolTip(rel_path)
            cb.setChecked(row_idx in self.prev_checked)
            row_layout.addWidget(cb, 1)
            size_label = QLabel(format_size(size))
            size_label.setStyleSheet("font-size: 12px; color: #748593;")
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

class HashThread(QThread):
    """后台哈希计算线程，识别重复文件并构建分组"""
    # stage, stage_done, stage_total, overall_percent
    progress = pyqtSignal(str, int, int, int)
    current_file = pyqtSignal(str)     # 当前正在处理的文件名
    finished = pyqtSignal(set, list)   # dup_indices, groups
    error = pyqtSignal(str)

    def __init__(self, files: list, source_dir: str):
        super().__init__()
        self.files = files
        self.source_dir = source_dir
        self._cancelled = False
        self._paused = False
        self._pause_cond = threading.Condition()

    def cancel(self):
        self._cancelled = True
        self.resume()

    def pause(self):
        self._paused = True

    def resume(self):
        with self._pause_cond:
            self._paused = False
            self._pause_cond.notify()

    def is_paused(self) -> bool:
        return self._paused

    def run(self):
        try:
            roots = ([self.source_dir] if self.source_dir else []) + [path for path, _ in self.files]
            with reserve_paths(read_paths=roots, owner=getattr(self, 'task_owner', '重复文件检查'), operation='比较文件内容'):
                self._run_reserved()
        except Exception as error:
            self.error.emit(str(error))

    def _run_reserved(self):
        try:
            lock = threading.Lock()
            self._cancel_event = threading.Event()
            cancelled = False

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

            # ═══════════════════════════════════════════════
            #  第 2 级：首尾部分哈希
            # ═══════════════════════════════════════════════
            partial_candidates: list[tuple[int, str, int, str]] = []
            partial_tasks: dict[Future, tuple[int, str, int]] = {}
            partial_done = 0
            partial_total = sum(len(indices)
                                for indices in same_size_groups.values())
            partial_paths = [
                self.files[idx][0]
                for indices in same_size_groups.values()
                for idx in indices
            ]

            with StorageAwareHashExecutor(partial_paths) as executor:
                partial_stage = f"初步检查 · {executor.description}"
                self.progress.emit(partial_stage, 0, partial_total, 0)
                for indices in same_size_groups.values():
                    for idx in indices:
                        path = self.files[idx][0]
                        f = executor.submit(
                            path,
                            compute_partial_hash, path,
                            4096, 4096, self._cancel_event,
                        )
                        partial_tasks[f] = (idx, path, self.files[idx][1])

                pending = set(partial_tasks.keys())
                while pending:
                    with self._pause_cond:
                        while self._paused and not self._cancelled:
                            self._pause_cond.wait()
                    if self._cancelled:
                        self._cancel_event.set()
                        executor.shutdown(wait=False, cancel_futures=True)
                        cancelled = True
                        break

                    done_fs, pending = wait(
                        pending, timeout=0.2,
                        return_when=FIRST_COMPLETED,
                    )
                    for f in done_fs:
                        idx, path, size = partial_tasks[f]
                        try:
                            ph = f.result()
                        except Exception:
                            ph = ""
                        if ph:
                            partial_candidates.append((idx, path, size, ph))
                        partial_done += 1
                        self.current_file.emit(os.path.abspath(path))
                        overall = int(partial_done / partial_total * 60)
                        self.progress.emit(
                            partial_stage, partial_done, partial_total, overall)

            # 按 (size, partial_hash) 分组
            partial_groups: dict[tuple[int, str], list[tuple[int, str, int]]] = {}
            for idx, path, size, ph in partial_candidates:
                partial_groups.setdefault((size, ph), []).append((idx, path, size))

            full_candidates: list[tuple[int, str, int]] = []
            for key, items in partial_groups.items():
                if len(items) >= 2:
                    full_candidates.extend(items)

            if cancelled:
                # 部分哈希只能排除候选，不能证明文件完全相同。
                # 取消时必须丢弃未完成的结果，避免误标重复文件。
                self.finished.emit(set(), [])
                return

            if not full_candidates:
                self.progress.emit(
                    partial_stage, partial_total, partial_total, 100)
                self.finished.emit(set(), [])
                return

            # ═══════════════════════════════════════════════
            #  第 3 级：完整哈希
            # ═══════════════════════════════════════════════
            hash_map: dict[str, list[int]] = {}
            full_done = 0
            full_total = len(full_candidates)
            full_paths = [path for _, path, _ in full_candidates]
            large_full_paths = [
                path for _, path, size in full_candidates
                if size >= LARGE_FILE_HASH_THRESHOLD
            ]

            with StorageAwareHashExecutor(
                    full_paths, large_full_paths) as executor:
                full_stage = f"比较文件内容 · {executor.description}"
                self.progress.emit(full_stage, 0, full_total, 60)
                full_tasks: dict[Future, int] = {}
                for idx, path, _ in full_candidates:
                    f = executor.submit(
                        path,
                        compute_file_hash, path, self._cancel_event,
                    )
                    full_tasks[f] = idx

                pending = set(full_tasks.keys())
                while pending:
                    with self._pause_cond:
                        while self._paused and not self._cancelled:
                            self._pause_cond.wait()
                    if self._cancelled:
                        self._cancel_event.set()
                        executor.shutdown(wait=False, cancel_futures=True)
                        cancelled = True
                        break

                    done_fs, pending = wait(
                        pending, timeout=0.2,
                        return_when=FIRST_COMPLETED,
                    )
                    for f in done_fs:
                        idx = full_tasks[f]
                        try:
                            h = f.result()
                        except Exception:
                            h = ""
                        if h:
                            with lock:
                                hash_map.setdefault(h, []).append(idx)
                        full_done += 1
                        self.current_file.emit(os.path.abspath(
                            self.files[idx][0]))
                        overall = 60 + int(full_done / full_total * 40)
                        self.progress.emit(
                            full_stage, full_done, full_total, overall)

            if cancelled:
                self.finished.emit(set(), [])
                return

            # ── 构建结果分组 ──
            groups, dup_indices = self._build_groups_from_full(
                hash_map)
            self.finished.emit(dup_indices, groups)

        except Exception as e:
            self.error.emit(str(e))

    def _build_groups_from_partial(self, partial_groups, partial_candidates):
        """从部分哈希构建临时的重复分组（取消时使用）"""
        groups = []
        dup_indices: set[int] = set()
        for (size, ph), items in partial_groups.items():
            if len(items) < 2:
                continue
            group_files = []
            for idx, path, sz in items:
                rel_path = os.path.relpath(path, self.source_dir)
                group_files.append((idx, rel_path, sz))
            for idx, _, _ in items[1:]:
                dup_indices.add(idx)
            groups.append({
                "hash": f"partial:{ph[:12]}",
                "files": sorted(group_files, key=lambda x: x[1]),
            })
        groups.sort(key=lambda g: sum(s for _, _, s in g["files"]), reverse=True)
        return groups, dup_indices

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
                rel_path = os.path.relpath(path, self.source_dir)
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


class MultiDirHashThread(QThread):
    """后台哈希计算线程 — 多目录模式，支持全目录/仅跨目录两种对比模式"""
    # stage, stage_done, stage_total, overall_percent
    progress = pyqtSignal(str, int, int, int)
    current_file = pyqtSignal(str)     # 当前正在处理的文件名
    finished = pyqtSignal(list)  # groups
    error = pyqtSignal(str)

    def __init__(self, files: list, mode: int = 0,
                 size_only_threshold_bytes: int = 0, file_snapshots=None):
        """
        files: list of (path, size, source_dir) 3-tuples
        mode: 0 = 全目录对比, 1 = 仅跨目录对比
        size_only_threshold_bytes: > 0 时，严格大于阈值的同大小文件
            直接视为重复，不读取内容。
        """
        super().__init__()
        self.files = files
        self.mode = mode
        self.size_only_threshold_bytes = max(
            0, int(size_only_threshold_bytes))
        self._cancelled = False
        self.file_snapshots = file_snapshots
        self.failures = []
        self.failure_message = ''
        self._failed_paths = set()
        self._failure_lock = threading.Lock()
        self._cancel_event = threading.Event()
        self._groups_result = []

    @property
    def cancelled(self):
        return self._cancelled

    def cancel(self):
        self._cancelled = True
        self._cancel_event.set()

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

    def _hash_checked(self, idx, function, *args):
        path = self.files[idx][0]
        if self._cancelled or not self._validate_candidate(idx):
            return ''
        try:
            value = function(path, *args)
            if self._cancelled:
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
        if self._cancelled:
            self._groups_result = []
            return
        verified = []
        for group in groups:
            members = [item for item in group['files'] if self._validate_candidate(item[0])]
            if len(members) < 2:
                continue
            source_dirs = {os.path.normcase(os.path.normpath(item[3])) for item in members}
            if self.mode == 1 and len(source_dirs) < 2:
                continue
            verified.append(dict(group, files=members, cross_dir=len(source_dirs) >= 2,
                                 dir_count=len(source_dirs)))
        self._groups_result = verified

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
            lock = threading.Lock()
            cancelled = False

            # ═══════════════════════════════════════════════
            #  第 1 级：精确大小分组
            # ═══════════════════════════════════════════════
            size_map: dict[int, list[int]] = {}
            for idx, (_, size, _) in enumerate(self.files):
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
            same_size_groups = {size: [idx for idx in indices if self._validate_candidate(idx)]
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

            # ═══════════════════════════════════════════════
            #  第 2 级：首尾部分哈希
            # ═══════════════════════════════════════════════
            partial_candidates: list[tuple[int, str, int, str, str]] = []
            partial_tasks: dict[Future, tuple[int, str, int, str]] = {}
            partial_done = 0
            partial_total = sum(len(indices)
                                for indices in same_size_groups.values())
            partial_paths = [
                self.files[idx][0]
                for indices in same_size_groups.values()
                for idx in indices
            ]

            with StorageAwareHashExecutor(partial_paths) as executor:
                partial_stage = f"初步检查 · {executor.description}"
                self.progress.emit(partial_stage, 0, partial_total, 0)
                for indices in same_size_groups.values():
                    for idx in indices:
                        path, size, src_dir = self.files[idx]
                        f = executor.submit(
                            path,
                            self._hash_checked, idx, compute_partial_hash,
                            4096, 4096, self._cancel_event,
                        )
                        partial_tasks[f] = (idx, path, size, src_dir)

                pending = set(partial_tasks.keys())
                while pending:
                    if self._cancelled:
                        self._cancel_event.set()
                        executor.shutdown(wait=False, cancel_futures=True)
                        cancelled = True
                        break

                    done_fs, pending = wait(
                        pending, timeout=0.2,
                        return_when=FIRST_COMPLETED,
                    )
                    for f in done_fs:
                        idx, path, size, src_dir = partial_tasks[f]
                        try:
                            ph = f.result()
                        except Exception:
                            ph = ""
                        if ph:
                            partial_candidates.append((idx, path, size, src_dir, ph))
                        partial_done += 1
                        self.current_file.emit(os.path.abspath(path))
                        overall = int(partial_done / partial_total * 60)
                        self.progress.emit(
                            partial_stage, partial_done, partial_total, overall)

            # 按 (size, partial_hash) 分组
            partial_groups: dict[tuple[int, str], list[tuple[int, str, int, str]]] = {}
            for idx, path, size, src_dir, ph in partial_candidates:
                partial_groups.setdefault((size, ph), []).append((idx, path, size, src_dir))

            full_candidates: list[tuple[int, str, int, str]] = []
            for key, items in partial_groups.items():
                if (len(items) >= 2
                        and (self.mode != 1
                             or self._spans_multiple_source_dirs(
                                 item[3] for item in items))):
                    full_candidates.extend(items)

            if cancelled:
                # 取消时不将首尾部分哈希当作重复证据。
                self._finish_groups([])
                return

            if not full_candidates:
                self.progress.emit(
                    partial_stage, partial_total, partial_total, 100)
                self._finish_groups(direct_groups)
                return

            # ═══════════════════════════════════════════════
            #  第 3 级：完整哈希
            # ═══════════════════════════════════════════════
            hash_map: dict[str, list[int]] = {}
            full_done = 0
            full_total = len(full_candidates)
            full_paths = [path for _, path, _, _ in full_candidates]
            large_full_paths = [
                path for _, path, size, _ in full_candidates
                if size >= LARGE_FILE_HASH_THRESHOLD
            ]

            with StorageAwareHashExecutor(
                    full_paths, large_full_paths) as executor:
                full_stage = f"比较文件内容 · {executor.description}"
                self.progress.emit(full_stage, 0, full_total, 60)
                full_tasks: dict[Future, int] = {}
                for idx, path, _, _ in full_candidates:
                    f = executor.submit(
                        path,
                        self._hash_checked, idx, compute_file_hash, self._cancel_event,
                    )
                    full_tasks[f] = idx

                pending = set(full_tasks.keys())
                while pending:
                    if self._cancelled:
                        self._cancel_event.set()
                        executor.shutdown(wait=False, cancel_futures=True)
                        cancelled = True
                        break

                    done_fs, pending = wait(
                        pending, timeout=0.2,
                        return_when=FIRST_COMPLETED,
                    )
                    for f in done_fs:
                        idx = full_tasks[f]
                        try:
                            h = f.result()
                        except Exception:
                            h = ""
                        if h:
                            with lock:
                                hash_map.setdefault(h, []).append(idx)
                        full_done += 1
                        self.current_file.emit(os.path.abspath(
                            self.files[idx][0]))
                        overall = 60 + int(full_done / full_total * 40)
                        self.progress.emit(
                            full_stage, full_done, full_total, overall)

            if cancelled:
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

    def _build_multi_groups_from_partial(self, partial_groups):
        """从部分哈希构建临时的重复分组（取消时使用）"""
        groups = []
        for (size, ph), items in partial_groups.items():
            if len(items) < 2:
                continue
            group_files = []
            source_dirs_in_group: set[str] = set()
            for idx, path, sz, src_dir in items:
                rel_path = os.path.relpath(path, src_dir)
                group_files.append((idx, rel_path, sz, src_dir))
                source_dirs_in_group.add(src_dir)
            if self.mode == 1 and len(source_dirs_in_group) < 2:
                continue
            groups.append({
                "hash": f"partial:{ph[:12]}",
                "files": sorted(group_files, key=lambda x: x[1]),
                "cross_dir": len(source_dirs_in_group) >= 2,
                "dir_count": len(source_dirs_in_group),
            })
        groups.sort(key=lambda g: sum(s for _, _, s, _ in g["files"]), reverse=True)
        return groups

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
                    send2trash.send2trash(clean_path)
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
                    if isinstance(e1, FileChangedError):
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
        self._batch_updating = False  # 批量操作期间跳过 _update_selection_label
        self._row_file_map = {}
        self._row_widgets = {}
        self._group_widgets = {}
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
        main_layout.setSpacing(12)
        main_layout.setContentsMargins(24, 20, 24, 16)

        heading = QHBoxLayout()
        heading.addWidget(make_header(
            "重复文件检查", "让重复文件，一目了然",
            "检查多个文件夹中的重复文件。勾选要移动或删除的文件，未勾选的文件会保留。"), 1)
        main_layout.addLayout(heading)

        def section():
            frame = QFrame()
            frame.setObjectName("dedupSection")
            frame.setStyleSheet(
                "QFrame#dedupSection { background: #FFFFFF; border: 1px solid #E3E9ED;"
                "border-radius: 12px; }")
            inner = QVBoxLayout(frame)
            inner.setContentsMargins(16, 12, 16, 12)
            inner.setSpacing(9)
            return frame, inner

        # 目录配置并排展示，将主要空间留给扫描结果。
        directories = QHBoxLayout()
        directories.setSpacing(12)
        dir_group, dir_layout = section()
        source_top = QHBoxLayout()
        source_top.setSpacing(6)
        source_title = QLabel("待检查文件夹")
        source_title.setStyleSheet("font-size: 14px; font-weight: 600; color: #172B3A;")
        source_top.addWidget(source_title)
        source_top.addStretch()
        self.add_dir_btn = QPushButton("添加文件夹")
        self.add_dir_btn.setIcon(icon("plus", "#147D70", 16))
        self.remove_dir_btn = QPushButton("移除选中")
        self.clear_dirs_btn = QPushButton("清空")
        self.remove_dir_btn.setToolTip('从本次检查范围中移除选中的文件夹，不会删除文件。')
        self.clear_dirs_btn.setToolTip('清空文件夹列表，不会删除文件。')
        for button in (self.add_dir_btn, self.remove_dir_btn, self.clear_dirs_btn):
            button.setMinimumHeight(30)
            source_top.addWidget(button)
        dir_layout.addLayout(source_top)
        self.src_list = QListWidget()
        self.src_list.setFixedHeight(70)
        self.src_list.setToolTip("要检查的文件夹，可拖动调整顺序")
        self.src_list.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        dir_layout.addWidget(self.src_list)
        attach_empty_state(self.src_list, "添加要检查的文件夹", "可添加多个文件夹，拖动可调整顺序", "folder")
        directories.addWidget(dir_group, 1)

        exclude_group, exclude_layout = section()
        exclude_top = QHBoxLayout()
        exclude_top.setSpacing(6)
        exclude_title = QLabel("跳过这些文件夹")
        exclude_title.setStyleSheet("font-size: 14px; font-weight: 600; color: #172B3A;")
        exclude_top.addWidget(exclude_title)
        exclude_top.addStretch()
        self.exclude_add_btn = QPushButton("添加")
        self.exclude_add_btn.setIcon(icon("plus", "#147D70", 16))
        self.exclude_remove_btn = QPushButton("移除")
        self.exclude_clear_btn = QPushButton("清空")
        for button in (self.exclude_add_btn, self.exclude_remove_btn, self.exclude_clear_btn):
            button.setMinimumHeight(30)
            exclude_top.addWidget(button)
        exclude_layout.addLayout(exclude_top)
        self.exclude_list = QListWidget()
        self.exclude_list.setFixedHeight(70)
        self.exclude_list.setToolTip("这些文件夹及其子文件夹中的文件不会参与检查")
        exclude_layout.addWidget(self.exclude_list)
        attach_empty_state(self.exclude_list, "添加不需要检查的文件夹", "其中的文件及子文件夹会被跳过", "shield")
        directories.addWidget(exclude_group, 1)
        main_layout.addLayout(directories)

        # 过滤条件与扫描入口。
        filter_group, filter_group_layout = section()
        filter_layout = QHBoxLayout()
        filter_layout.setSpacing(8)
        filter_title = QLabel("扫描设置")
        filter_title.setStyleSheet("font-size: 14px; font-weight: 600; color: #172B3A;")
        filter_layout.addWidget(filter_title)
        filter_layout.addSpacing(12)
        filter_layout.addWidget(QLabel("最小"))
        self.min_spin = QLineEdit()
        self.min_spin.setPlaceholderText("0")
        self.min_spin.setFixedWidth(80)
        filter_layout.addWidget(self.min_spin)
        self.min_unit = QComboBox()
        self.min_unit.addItems(SIZE_UNITS)
        self.min_unit.setCurrentText("MB")
        self.min_unit.setFixedWidth(74)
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
        self.max_unit.setFixedWidth(74)
        filter_layout.addWidget(self.max_unit)
        filter_layout.addSpacing(12)
        self.compare_mode = QComboBox()
        self.compare_mode.addItems(["比较所有文件", "仅比较不同文件夹"])
        self.compare_mode.setMinimumWidth(140)
        self.compare_mode.setToolTip(
            "比较所有文件：同时查找同一文件夹内和不同文件夹间的重复文件。\n"
            "仅比较不同文件夹：只查找来自不同已选文件夹的重复文件，不检查同一已选文件夹内的重复。")
        filter_layout.addWidget(self.compare_mode)
        filter_layout.addStretch()
        self.scan_btn = QPushButton("开始扫描重复文件")
        self.scan_btn.setIcon(icon("search", "#FFFFFF"))
        self.scan_btn.setMinimumWidth(178)
        self.scan_btn.setProperty("role", "primary")
        filter_layout.addWidget(self.scan_btn)
        filter_group_layout.addLayout(filter_layout)

        size_only_row = QHBoxLayout()
        size_only_row.setSpacing(8)
        self.size_only_large_cb = QCheckBox("大文件仅比较大小")
        self.size_only_large_cb.setToolTip(
            "超过下方大小的文件，只比较大小，不检查内容。"
            "大小相同不代表内容相同，删除或移动前请自行确认。")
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
        warning = QLabel("未检查内容，大小相同的文件也可能不同")
        warning.setStyleSheet("font-size: 11px; color: #A87524;")
        warning.setToolTip(
            "此项可以减少读取大文件的时间，但结果只能说明大小相同。"
            "删除或移动前请确认文件内容。")
        size_only_row.addWidget(warning)
        size_only_row.addStretch()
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
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.setVisible(False)
        progress_row.addWidget(self.cancel_btn)
        activity_layout.addLayout(progress_row)
        self.status_label = QLabel("")
        self.status_label.setStyleSheet("font-size: 11px; color: #147D70;")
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
        result_title = QLabel("检查结果")
        result_title.setStyleSheet("font-size: 15px; font-weight: 600; color: #172B3A;")
        summary_row.addWidget(result_title)
        summary_row.addStretch()
        self.keep_first_all_btn = QPushButton("每组保留首个")
        self.keep_last_all_btn = QPushButton("每组保留末个")
        self.keep_first_all_btn.setToolTip('每组保留列表中的第一个文件，勾选其余文件用于移动或删除。')
        self.keep_last_all_btn.setToolTip('每组保留列表中的最后一个文件，勾选其余文件用于移动或删除。')
        self.select_all_btn = QPushButton("全选")
        self.deselect_all_btn = QPushButton("取消全选")
        self.invert_select_btn = QPushButton("反选")
        self.select_all_btn.setToolTip('勾选所有文件。移动或删除前，每组必须至少取消勾选一个文件用于保留。')
        self.deselect_all_btn.setToolTip('取消所有勾选，保留全部文件。')
        self.invert_select_btn.setToolTip('勾选的文件改为保留，未勾选的文件改为待移动或删除。')
        for button in (self.keep_first_all_btn, self.keep_last_all_btn,
                       self.select_all_btn, self.deselect_all_btn, self.invert_select_btn):
            button.setEnabled(False)
            button.setMinimumHeight(30)
            summary_row.addWidget(button)
        main_layout.addLayout(summary_row)
        self.summary_label = QLabel("尚未扫描")
        self.summary_label.setStyleSheet("font-size: 12px; color: #748593;")
        self.summary_label.setWordWrap(True)
        main_layout.addWidget(self.summary_label)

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
        self._dir_actions_scroll.setFixedHeight(48)
        self._dir_actions_scroll.setWidget(self.dir_actions_widget)
        self._dir_actions_scroll.setVisible(False)
        main_layout.addWidget(self._dir_actions_scroll)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_content = QWidget()
        self.scroll_content.setStyleSheet("background: transparent;")
        self.groups_layout = QVBoxLayout(self.scroll_content)
        self.groups_layout.setContentsMargins(0, 0, 4, 0)
        self.groups_layout.setSpacing(12)
        empty = QFrame()
        empty.setStyleSheet(
            "QFrame { background: #FFFFFF; border: 1px dashed #D5DFE5; border-radius: 12px; }")
        empty_layout = QVBoxLayout(empty)
        empty_layout.setContentsMargins(24, 22, 24, 22)
        empty_layout.setSpacing(6)
        empty_layout.addStretch()
        empty_icon = QLabel()
        empty_icon.setPixmap(icon("layers", "#A8BBB8", 34).pixmap(34, 34))
        empty_icon.setStyleSheet("border: 0;")
        empty_layout.addWidget(empty_icon, 0, Qt.AlignmentFlag.AlignCenter)
        empty_title = QLabel("重复文件，将在这里按组呈现")
        empty_title.setStyleSheet("border: 0; color: #526579; font-size: 14px; font-weight: 600;")
        empty_layout.addWidget(empty_title, 0, Qt.AlignmentFlag.AlignCenter)
        empty_desc = QLabel("添加文件夹后开始扫描 · 默认保留全部文件，由你勾选要处理的文件")
        empty_desc.setStyleSheet("border: 0; color: #8A9AA6; font-size: 12px;")
        empty_layout.addWidget(empty_desc, 0, Qt.AlignmentFlag.AlignCenter)
        empty_layout.addStretch()
        self.groups_layout.addWidget(empty, 1)
        scroll.setWidget(self.scroll_content)
        main_layout.addWidget(scroll, 1)

        # 所有文件操作集中在同一卡片中。
        operation_group, operation_layout = section()
        bottom = QHBoxLayout()
        bottom.setSpacing(10)
        self.selection_label = QLabel("已勾选 0 个文件 · 0 B")
        self.selection_label.setStyleSheet("font-weight: 600; color: #172B3A;")
        bottom.addWidget(self.selection_label)
        note = QLabel("勾选：移动或删除　未勾选：保留")
        note.setStyleSheet("font-size: 11px; color: #8A9AA6;")
        bottom.addWidget(note)
        bottom.addStretch()
        self.results_btn = QPushButton('查看上次结果')
        self.results_btn.setEnabled(False)
        self.results_btn.clicked.connect(self._show_operation_results)
        bottom.addWidget(self.results_btn)
        self.delete_btn = QPushButton("将勾选文件移到回收站")
        self.delete_btn.setIcon(icon("trash", "#BF514F"))
        self.delete_btn.setProperty("role", "danger")
        self.delete_btn.setEnabled(False)
        bottom.addWidget(self.delete_btn)
        operation_layout.addLayout(bottom)

        move_layout = QHBoxLayout()
        move_layout.setSpacing(8)
        move_layout.addWidget(QLabel("移动至"))
        self.move_dest_edit = QLineEdit()
        self.move_dest_edit.setPlaceholderText("选择移动到的目标文件夹…")
        self.move_dest_edit.setReadOnly(True)
        move_layout.addWidget(self.move_dest_edit, 1)
        self.move_dest_btn = QPushButton("选择文件夹")
        self.move_dest_btn.setIcon(icon("folder"))
        move_layout.addWidget(self.move_dest_btn)
        self.move_btn = QPushButton("移动勾选文件")
        self.move_btn.setIcon(icon("arrow_right", "#FFFFFF"))
        self.move_btn.setProperty("role", "primary")
        self.move_btn.setEnabled(False)
        move_layout.addWidget(self.move_btn)
        operation_layout.addLayout(move_layout)
        main_layout.addWidget(operation_group)

        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage("请添加要检查的文件夹，然后开始扫描")

    # ── 信号连接 ─────────────────────────────────

    def _connect_signals(self):
        self.add_dir_btn.clicked.connect(self._add_source_dir)
        self.remove_dir_btn.clicked.connect(self._remove_source_dir)
        self.clear_dirs_btn.clicked.connect(self._clear_all_dirs)
        self.scan_btn.clicked.connect(self._start_scan)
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
        label = os.path.basename(path) or path.replace(":", "")
        item = QListWidgetItem(label)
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
        label = os.path.basename(path) or path.replace(":", "")
        item = QListWidgetItem(label)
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

        # 清空结果区
        self._row_file_map = {}
        self._row_widgets = {}
        self._group_widgets = {}
        while self.groups_layout.count():
            child = self.groups_layout.takeAt(0)
            if child.widget():
                child.widget().deleteLater()
            elif child.layout():
                self._clear_layout(child.layout())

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
            QMessageBox.information(self, "提示", "没有找到符合大小条件的文件" + self._verification_note())
            return

        # 自动进入哈希计算阶段
        mode = self.compare_mode.currentIndex()
        size_only_threshold = 0
        if self.size_only_large_cb.isChecked():
            size_only_threshold = parse_size(
                self.size_only_threshold_spin.value(), "GB")
        self.status_bar.showMessage("正在检查文件内容是否重复…")
        self.status_label.setText("正在检查文件内容是否重复…")
        worker = MultiDirHashThread(
            self.scan_results, mode, size_only_threshold,
            file_snapshots=self._scan_snapshots)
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
        self.status_bar.showMessage("已取消扫描" if self._cancel_requested else "未能完成扫描")
        if not self._cancel_requested:
            QMessageBox.critical(self, "扫描错误", msg)

    # ── 哈希计算 ─────────────────────────────────

    def _on_hash_current_file(self, path: str):
        full_path = os.path.abspath(path)
        self.status_label.setText(f"正在检查内容：{full_path}")
        self.status_label.setToolTip(full_path)

    def _on_hash_progress(self, stage: str, done: int,
                          total: int, overall: int):
        self.progress_bar.setValue(overall)
        self.progress_bar.setFormat(f"{stage}  %p%")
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
        self.dup_groups = [] if cancelled or self._closing else groups
        self._row_file_map = dict(enumerate(self.scan_results))
        if self._closing:
            return
        self._set_ui_state(False)
        self.scan_btn.setText("开始扫描重复文件")
        if cancelled:
            self.summary_label.setText('已取消内容检查 · 尚不能确定文件是否重复')
            self.status_bar.showMessage(self.summary_label.text())
            return

        total_dup_files = sum(len(g["files"]) for g in groups)
        cross_count = sum(1 for g in groups if g.get("cross_dir", False))
        size_only_count = sum(1 for g in groups if g.get("size_only", False))
        group_count = len(groups)

        if group_count == 0:
            summary = "已检查的文件中未发现重复内容" + self._verification_note()
            self.summary_label.setText(summary)
            self.status_bar.showMessage(summary)
            QMessageBox.information(self, "结果", summary)
            return

        mode_label = "比较所有文件" if self.compare_mode.currentIndex() == 0 else "仅比较不同文件夹"
        self.summary_label.setText(
            f"{mode_label} — {group_count} 组重复, "
            f"共 {total_dup_files} 个文件, "
            f"其中 {cross_count} 组来自不同文件夹, "
            f"{size_only_count} 组只比较了大小，未检查内容" + self._verification_note()
        )

        self._build_results_ui()
        self._build_dir_actions()
        self._update_selection_label()

        self.status_bar.showMessage(
            f"检查完成 — 找到 {group_count} 组，共 {total_dup_files} 个文件" + self._verification_note())

        # 延迟保存缓存（UI 已渲染，内存已释放哈希数据）
        save_hash_cache()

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
        self.status_bar.showMessage("已取消内容检查" if self._cancel_requested else "未能完成内容检查")
        if not self._cancel_requested:
            QMessageBox.critical(self, "未能检查文件内容", msg)

    # ── 结果 UI 构建 ─────────────────────────────

    def _build_results_ui(self):
        """为每个重复组构建 QGroupBox"""
        self._checkboxes = []
        self._row_size_map = {}
        self._row_widgets = {}
        self._group_widgets = {}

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
        size_only = group.get("size_only", False)
        gb = QGroupBox()
        gb.setStyleSheet(
            "QGroupBox { background: #FFFFFF; border: 1px solid #E3E9ED;"
            "border-radius: 12px; margin: 0; }")
        layout = QVBoxLayout(gb)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(10)

        op_row = QHBoxLayout()
        op_row.setSpacing(8)
        title = QLabel(f"重复组 {group_idx + 1:02d}")
        title.setStyleSheet("font-size: 14px; font-weight: 600; color: #172B3A;")
        op_row.addWidget(title)
        if size_only:
            state = QLabel("大小相同 · 未检查内容")
            state.setStyleSheet(
                "background: #FFF4DF; color: #A87525; border-radius: 5px;"
                "padding: 3px 8px; font-size: 11px;")
        else:
            state = QLabel(f"来自 {dir_count} 个文件夹" if cross else "来自同一文件夹")
            state.setStyleSheet(
                "background: #EAF5F2; color: #147D70; border-radius: 5px;"
                "padding: 3px 8px; font-size: 11px;")
        op_row.addWidget(state)
        details = QLabel(f"{file_count} 个文件 · {format_size(total_size)}")
        gb._title_label = title
        gb._details_label = details
        details.setStyleSheet("font-size: 12px; color: #748593;")
        op_row.addWidget(details)
        op_row.addStretch()
        first_btn = QPushButton("保留第一个")
        first_btn.setMinimumHeight(30)
        last_btn = QPushButton("保留最后一个")
        last_btn.setMinimumHeight(30)
        op_row.addWidget(first_btn)
        op_row.addWidget(last_btn)
        layout.addLayout(op_row)
        match_label = ("这组文件只比较了大小，未检查内容。移动或删除前请自行确认。"
                       if size_only else "已检查内容，这组文件内容相同。")
        match_info = QLabel(match_label)
        match_info.setStyleSheet(
            f"font-size: 11px; color: {'#A87525' if size_only else '#8A9AA6'};")
        layout.addWidget(match_info)

        files_layout = QVBoxLayout()
        files_layout.setSpacing(3)
        group_cbs: list[tuple[int, QCheckBox]] = []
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
                "QFrame#duplicateFileRow { background: #F7F9FA; border: 0; border-radius: 6px; }")
            row_widget.setContextMenuPolicy(
                Qt.ContextMenuPolicy.CustomContextMenu)
            row_widget.customContextMenuRequested.connect(
                self._on_file_context_menu)
            row_widget._row_idx = row_idx
            row_layout_inner = QHBoxLayout(row_widget)
            row_layout_inner.setContentsMargins(12, 8, 12, 8)
            row_layout_inner.setSpacing(12)
            row_layout_inner.addWidget(cb, 1)
            meaning = QLabel('保留')
            meaning.setStyleSheet('font-size: 11px; color: #748593;')
            cb.toggled.connect(lambda checked, label=meaning: label.setText(
                '移动或删除' if checked else '保留'))
            row_layout_inner.addWidget(meaning)
            source = QLabel(src_label)
            source.setToolTip(src_dir)
            source.setMaximumWidth(160)
            source.setStyleSheet("font-size: 11px; color: #147D70;")
            row_layout_inner.addWidget(source)
            file_size = QLabel(format_size(size))
            file_size.setMinimumWidth(74)
            file_size.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            file_size.setStyleSheet("font-size: 12px; color: #748593;")
            row_layout_inner.addWidget(file_size)
            files_layout.addWidget(row_widget)
            self._row_widgets[row_idx] = row_widget
            group_cbs.append((row_idx, cb))

        self._checkboxes.extend(group_cbs)
        layout.addLayout(files_layout)
        first_btn.clicked.connect(
            lambda cbs=group_cbs: self._batched_set_group_check(cbs, keep_first=True)
        )
        last_btn.clicked.connect(
            lambda cbs=group_cbs: self._batched_set_group_check(cbs, keep_first=False)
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

        # "保留来自" 行
        self.dir_actions_layout.addWidget(QLabel("优先保留："))
        for d in source_dirs:
            label = os.path.basename(d) or d.replace(":", "")
            btn = QPushButton(label)
            btn.setMinimumHeight(30)
            btn.setStyleSheet("background-color: #EAF5F2; color: #147D70; border-color: #D2EAE3;")
            btn.setToolTip(f'保留这个文件夹中的文件，并勾选其他文件夹中的重复文件用于移动或删除。\n{d}')
            btn.clicked.connect(
                lambda checked, sd=d: self._keep_only_from(sd)
            )
            self.dir_actions_layout.addWidget(btn)

        self.dir_actions_layout.addSpacing(12)

        # "取消来自" 行
        self.dir_actions_layout.addWidget(QLabel("取消勾选："))
        for d in source_dirs:
            label = os.path.basename(d) or d.replace(":", "")
            btn = QPushButton(label)
            btn.setMinimumHeight(30)
            btn.setStyleSheet("background-color: #F3F6F8; color: #526579; border-color: #E3E9ED;")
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
        """保留来自指定目录的文件（不勾选=不删除）"""
        keep_rows = self._rows_from_dir(src_dir)
        self._batch_updating = True
        try:
            for row_idx, cb in self._checkboxes:
                cb.setChecked(row_idx not in keep_rows)  # 非保留 = 勾选删除
        finally:
            self._batch_updating = False
        self._update_selection_label()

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

    def _set_all_check(self, checked: bool):
        self._batch_updating = True
        try:
            for _, cb in self._checkboxes:
                cb.setChecked(checked)
        finally:
            self._batch_updating = False
        self._update_selection_label()

    def _keep_first_all(self):
        """每个组保留第一个，勾选其余（标记删除）"""
        self._batch_updating = True
        try:
            for group in self.dup_groups:
                first_idx = group["files"][0][0]
                for row_idx, _, _, _ in group["files"]:
                    for cb_row, cb in self._checkboxes:
                        if cb_row == row_idx:
                            cb.setChecked(cb_row != first_idx)
                            break
        finally:
            self._batch_updating = False
        self._update_selection_label()

    def _keep_last_all(self):
        """每个组保留最后一个，勾选其余（标记删除）"""
        self._batch_updating = True
        try:
            for group in self.dup_groups:
                last_idx = group["files"][-1][0]
                for row_idx, _, _, _ in group["files"]:
                    for cb_row, cb in self._checkboxes:
                        if cb_row == row_idx:
                            cb.setChecked(cb_row != last_idx)
                            break
        finally:
            self._batch_updating = False
        self._update_selection_label()

    def _invert_selection(self):
        """反选：勾选的取消，未勾选的选中"""
        self._batch_updating = True
        try:
            for _, cb in self._checkboxes:
                cb.setChecked(not cb.isChecked())
        finally:
            self._batch_updating = False
        self._update_selection_label()

    def _update_selection_label(self):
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
        self.selection_label.setText(
            f"已勾选 {format_count(count, '个文件', '个文件')} · {format_size(total_size)}"
        )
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
        if status != '成功':
            return
        removed = {row for row, entry in self._row_file_map.items()
                   if os.path.normcase(entry[0]) == os.path.normcase(path)}
        self.scan_results = [entry for entry in self.scan_results
                             if os.path.normcase(entry[0]) != os.path.normcase(path)]
        for row in removed:
            self._row_file_map.pop(row, None)
            self._row_size_map.pop(row, None)
            widget = self._row_widgets.pop(row, None)
            if widget:
                widget.hide()
        self._checkboxes = [(row, cb) for row, cb in self._checkboxes if row not in removed]
        for group in self.dup_groups:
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
        self.dup_groups = [group for group in self.dup_groups if group['files']]
        active_groups = sum(len(group['files']) > 1 for group in self.dup_groups)
        remaining_files = sum(len(group['files']) for group in self.dup_groups)
        remaining_size = sum(entry[2] for group in self.dup_groups for entry in group['files'])
        self.summary_label.setText(
            f'列表剩余 {remaining_files} 个文件 · {format_size(remaining_size)}'
            f' · 当前仍有 {active_groups} 组重复')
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
        if not self._closing:
            for row in records:
                if row.get('status') == '成功':
                    self._on_operation_file_result(row['path'], row.get('target', ''),
                                                   row['status'], row.get('reason', ''))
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
            f"移动到：{dest}\n\n移动后，文件会从原位置移走。未勾选的文件会保留。", files_to_move):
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
