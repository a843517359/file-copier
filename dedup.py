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
    QMenu, QListWidget, QListWidgetItem, QDoubleSpinBox,
)
from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtGui import QFont, QBrush, QColor

from utils import SIZE_UNITS, UNIT_TO_BYTES, parse_size, format_size, format_count
from recent_dirs import select_directory, select_directories, remember_directory
from app_runtime import cancel_and_wait_for_threads, get_app_data_dir
from disk_utils import LARGE_FILE_HASH_THRESHOLD, StorageAwareHashExecutor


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
    自动缓存。崩溃自愈：记录正在处理的文件，闪退后自动跳过。
    """
    global _cache_generation, _cache_dirty
    abspath = os.path.abspath(filepath)

    # 已知会导致崩溃的文件 → 跳过
    if _skip_path_key(abspath) in _SKIP_PATHS:
        return ""

    # 检查缓存
    try:
        stat = os.stat(abspath)
        with _cache_lock:
            cached = _hash_cache.get(abspath)
        if cached and cached[1] == stat.st_mtime and cached[2] == stat.st_size:
            return cached[0]
    except OSError:
        pass

    marker_path = _mark_hash_started(abspath)
    try:
        h = xxhash.xxh128()
        with open(filepath, "rb") as f:
            while True:
                if cancel_event and cancel_event.is_set():
                    return ""
                chunk = f.read(8 * 1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
        result = h.hexdigest()
        try:
            stat = os.stat(abspath)
            with _cache_lock:
                _hash_cache[abspath] = (result, stat.st_mtime, stat.st_size)
                _cache_generation += 1
                _cache_dirty = True
            _maybe_checkpoint_cache()
        except OSError:
            pass
        return result
    except OSError:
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
    try:
        stat = os.stat(abspath)
        file_size = stat.st_size
        profile, sample_plan = _build_partial_sample_plan(
            file_size, head_bytes, tail_bytes)
        with _cache_lock:
            cached = _partial_hash_cache.get(abspath)
        if (cached and cached[1] == stat.st_mtime
                and cached[2] == file_size
                and cached[3] == profile):
            return cached[0]

        h = xxhash.xxh128()
        with open(abspath, "rb") as f:
            for offset, length in sample_plan:
                if cancel_event and cancel_event.is_set():
                    return ""
                f.seek(offset, os.SEEK_SET)
                h.update(offset.to_bytes(8, "little", signed=False))
                h.update(f.read(length))
        result = h.hexdigest()
        try:
            stat = os.stat(abspath)
            with _cache_lock:
                _partial_hash_cache[abspath] = (
                    result, stat.st_mtime, stat.st_size,
                    profile,
                )
                _cache_generation += 1
                _cache_dirty = True
            _maybe_checkpoint_cache()
        except OSError:
            pass
        return result
    except OSError:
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
        self.setMinimumSize(680, 480)
        self.resize(760, 560)

        self._checkboxes: list[tuple[int, QCheckBox]] = []  # (row_index, checkbox)
        self._all_group_cbs: list[list[tuple[int, QCheckBox]]] = []  # per-group checkbox lists
        self._build_ui()

    # ── 构建 UI ───────────────────────────────────

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        layout.setContentsMargins(14, 12, 14, 12)

        # ─── 顶栏 ───
        top = QHBoxLayout()
        dup_count = sum(len(g["files"]) for g in self.groups)
        group_count = len(self.groups)
        top.addWidget(QLabel(f"共 {group_count} 组, {dup_count} 个重复文件"))

        top.addStretch()

        self.keep_first_all_btn = QPushButton("所有组保留第一个")
        self.keep_first_all_btn.setFixedWidth(130)
        top.addWidget(self.keep_first_all_btn)

        self.keep_last_all_btn = QPushButton("所有组保留最后一个")
        self.keep_last_all_btn.setFixedWidth(130)
        top.addWidget(self.keep_last_all_btn)

        top.addStretch()

        self.select_all_btn = QPushButton("全选")
        self.select_all_btn.setFixedWidth(70)
        top.addWidget(self.select_all_btn)

        self.deselect_all_btn = QPushButton("取消全选")
        self.deselect_all_btn.setFixedWidth(85)
        top.addWidget(self.deselect_all_btn)
        layout.addLayout(top)

        # ─── 可滚动分组区 ───
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)

        scroll_content = QWidget()
        self._groups_layout = QVBoxLayout(scroll_content)
        self._groups_layout.setSpacing(10)

        for idx, group in enumerate(self.groups):
            self._groups_layout.addWidget(self._build_group_widget(idx, group))
        self._groups_layout.addStretch()

        scroll.setWidget(scroll_content)
        layout.addWidget(scroll, stretch=1)

        # ─── 底部按钮 ───
        btn_layout = QHBoxLayout()
        btn_layout.addStretch()
        cancel_btn = QPushButton("取消")
        cancel_btn.setFixedWidth(80)
        apply_btn = QPushButton("应用选择")
        apply_btn.setFixedWidth(100)
        apply_btn.setStyleSheet("font-weight: bold;")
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

    def _build_group_widget(self, group_idx: int, group: dict) -> QGroupBox:
        short_hash = group["hash"][:12]
        file_count = len(group["files"])
        total_size = sum(s for _, _, s in group["files"])
        title = f"组 {group_idx + 1}  |  Hash: {short_hash}…  |  {file_count} 个文件, 总大小 {format_size(total_size)}"
        gb = QGroupBox(title)

        layout = QVBoxLayout(gb)
        layout.setSpacing(6)

        # 操作按钮行
        op_row = QHBoxLayout()
        first_btn = QPushButton("保留第一个")
        first_btn.setFixedHeight(26)
        last_btn = QPushButton("保留最后一个")
        last_btn.setFixedHeight(26)
        op_row.addWidget(first_btn)
        op_row.addWidget(last_btn)
        op_row.addStretch()
        layout.addLayout(op_row)

        # 文件列表（QCheckBox 纵向排列）
        files_layout = QVBoxLayout()
        files_layout.setSpacing(4)

        group_cbs: list[tuple[int, QCheckBox]] = []
        for file_idx, (row_idx, rel_path, size) in enumerate(group["files"]):
            cb = QCheckBox(f"{rel_path}  ({format_size(size)})")
            cb.setChecked(row_idx in self.prev_checked)
            files_layout.addWidget(cb)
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
                self.progress.emit("无需哈希", 0, 0, 100)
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
                partial_stage = f"候选筛选 · {executor.description}"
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
                full_stage = f"完整校验 · {executor.description}"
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

    def cancel(self):
        self._cancelled = True

    @staticmethod
    def _is_excluded(filepath: str, exclude_dirs: list[str]) -> bool:
        """检查文件是否在任一排除目录下"""
        if not exclude_dirs:
            return False
        # 标准化路径以确保比较准确
        norm_path = os.path.normpath(filepath).lower()
        for ex_dir in exclude_dirs:
            norm_ex = os.path.normpath(ex_dir).lower()
            # 确保完整目录名匹配（加分隔符防止部分匹配，如 /a/bb 不应匹配 /a/b）
            if norm_path == norm_ex or norm_path.startswith(norm_ex + os.sep):
                return True
        return False

    def run(self):
        results = []
        try:
            for src_dir in self.source_dirs:
                if self._cancelled:
                    return
                for root, dirs, files in os.walk(src_dir):
                    if self._cancelled:
                        return
                    for f in files:
                        if self._cancelled:
                            return
                        full_path = os.path.join(root, f)
                        # 跳过排除目录下的文件
                        if self._is_excluded(full_path, self.exclude_dirs):
                            continue
                        try:
                            size = os.path.getsize(full_path)
                        except OSError:
                            continue
                        if self.min_bytes <= size <= self.max_bytes:
                            results.append((full_path, size, src_dir))
        except PermissionError as e:
            self.error.emit(f"没有权限访问目录:\n{str(e)}")
            return
        except Exception as e:
            self.error.emit(f"扫描出错:\n{str(e)}")
            return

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
                 size_only_threshold_bytes: int = 0):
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

    def cancel(self):
        self._cancelled = True

    @staticmethod
    def _spans_multiple_source_dirs(source_dirs) -> bool:
        """Whether candidates come from at least two selected roots."""
        normalized = {
            os.path.normcase(os.path.normpath(source_dir))
            for source_dir in source_dirs
        }
        return len(normalized) >= 2

    def run(self):
        try:
            lock = threading.Lock()
            self._cancel_event = threading.Event()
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
                stage = "仅按大小匹配" if direct_groups else "无需哈希"
                self.progress.emit(stage, 0, 0, 100)
                self.finished.emit(direct_groups)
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
                partial_stage = f"候选筛选 · {executor.description}"
                self.progress.emit(partial_stage, 0, partial_total, 0)
                for indices in same_size_groups.values():
                    for idx in indices:
                        path, size, src_dir = self.files[idx]
                        f = executor.submit(
                            path,
                            compute_partial_hash, path,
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
                self.finished.emit([])
                return

            if not full_candidates:
                self.progress.emit(
                    partial_stage, partial_total, partial_total, 100)
                self.finished.emit(direct_groups)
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
                full_stage = f"完整校验 · {executor.description}"
                self.progress.emit(full_stage, 0, full_total, 60)
                full_tasks: dict[Future, int] = {}
                for idx, path, _, _ in full_candidates:
                    f = executor.submit(
                        path,
                        compute_file_hash, path, self._cancel_event,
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
                self.finished.emit([])
                return

            hashed_groups = self._build_multi_groups_from_full(hash_map)
            groups = direct_groups + hashed_groups
            groups.sort(
                key=lambda group: sum(
                    size for _, _, size, _ in group["files"]),
                reverse=True,
            )
            self.finished.emit(groups)

        except Exception as e:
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

    def __init__(self, files: list[tuple[str, int, str]], force_permanent: bool = False):
        """
        files: list of (path, size, source_dir) 3-tuples
        force_permanent: 用户确认后强制永久删除
        """
        super().__init__()
        self.files = files
        self.force_permanent = force_permanent
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

    def run(self):
        try:
            total = len(self.files)
            success = 0
            fail = 0
            errors: list[str] = []
            permanent_candidates: list[str] = []  # send2trash 失败的文件路径
            for i, (path, _, _) in enumerate(self.files):
                if self._cancelled:
                    break
                try:
                    # 标准化路径分隔符，避免混合斜杠导致 E_INVALIDARG
                    clean_path = os.path.normpath(path)
                    send2trash.send2trash(clean_path)
                    success += 1
                    self.current_file.emit(os.path.basename(path))
                except Exception as e1:
                    if self.force_permanent:
                        # 用户已确认 → 永久删除
                        try:
                            os.remove(path)
                            success += 1
                            self.current_file.emit(os.path.basename(path) + " (永久)")
                        except Exception as e2:
                            fail += 1
                            errors.append(
                                f"{path}\n"
                                f"  回收站: {repr(e1)}\n"
                                f"  永久删除: {e2}"
                            )
                    else:
                        fail += 1
                        permanent_candidates.append(path)
                        errors.append(
                            f"{path}\n"
                            f"  {type(e1).__name__}: {e1}"
                        )
                self.progress.emit(i + 1, total)
            self.finished.emit(success, fail, errors, permanent_candidates)
        except Exception as e:
            self.error.emit(str(e))


class MoveThread(QThread):
    """后台移动线程 — 将文件移动到指定目录（保持相对路径结构）"""
    progress = pyqtSignal(int, int)
    current_file = pyqtSignal(str)
    finished = pyqtSignal(int, int)
    error = pyqtSignal(str)

    def __init__(self, files: list[tuple[str, int, str]], dest_dir: str):
        """
        files: list of (path, size, source_dir) 3-tuples
        dest_dir: target directory
        """
        super().__init__()
        self.files = files
        self.dest_dir = dest_dir
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

    def run(self):
        try:
            total = len(self.files)
            success = 0
            fail = 0
            for i, (src_path, _, src_dir) in enumerate(self.files):
                if self._cancelled:
                    break
                try:
                    # 保持相对路径结构，前面加源目录名避免冲突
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
                    self.current_file.emit(os.path.basename(src_path))
                except Exception:
                    fail += 1
                self.progress.emit(i + 1, total)
            self.finished.emit(success, fail)
        except Exception as e:
            self.error.emit(str(e))


# ═══════════════════════════════════════════════════════
#  多目录重复比对 — 二级窗口
# ═══════════════════════════════════════════════════════

class MultiDirDedupWindow(QMainWindow):
    """多目录重复文件比对 & 删除窗口"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("多目录重复文件比对")
        self.setMinimumSize(800, 650)
        self.resize(900, 720)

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
        self._build_ui()
        self._connect_signals()

    # ── UI 构建 ──────────────────────────────────

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setSpacing(10)
        main_layout.setContentsMargins(16, 14, 16, 14)

        # ─── 目录管理区 ───
        dir_group = QGroupBox("目录管理")
        dir_layout = QVBoxLayout(dir_group)
        dir_layout.setSpacing(6)

        list_row = QHBoxLayout()
        self.src_list = QListWidget()
        self.src_list.setFixedHeight(80)
        self.src_list.setToolTip("已添加的源目录（拖动可调整顺序）")
        self.src_list.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        list_row.addWidget(self.src_list, stretch=1)

        btn_col = QVBoxLayout()
        btn_col.setSpacing(4)
        self.add_dir_btn = QPushButton("+ 添加目录")
        self.add_dir_btn.setFixedWidth(100)
        btn_col.addWidget(self.add_dir_btn)
        self.remove_dir_btn = QPushButton("× 移除选中")
        self.remove_dir_btn.setFixedWidth(100)
        btn_col.addWidget(self.remove_dir_btn)
        self.clear_dirs_btn = QPushButton("清空全部")
        self.clear_dirs_btn.setFixedWidth(100)
        btn_col.addWidget(self.clear_dirs_btn)
        btn_col.addStretch()
        list_row.addLayout(btn_col)
        dir_layout.addLayout(list_row)

        main_layout.addWidget(dir_group)

        # ─── 排除目录区 ───
        exclude_group = QGroupBox("排除目录（这些目录内的文件不参与比对）")
        exclude_layout = QVBoxLayout(exclude_group)
        exclude_layout.setSpacing(6)

        exclude_list_row = QHBoxLayout()
        self.exclude_list = QListWidget()
        self.exclude_list.setFixedHeight(60)
        self.exclude_list.setToolTip("已添加的排除目录")
        exclude_list_row.addWidget(self.exclude_list, stretch=1)

        exclude_btn_col = QVBoxLayout()
        exclude_btn_col.setSpacing(4)
        self.exclude_add_btn = QPushButton("+ 添加")
        self.exclude_add_btn.setFixedWidth(80)
        exclude_btn_col.addWidget(self.exclude_add_btn)
        self.exclude_remove_btn = QPushButton("× 移除")
        self.exclude_remove_btn.setFixedWidth(80)
        exclude_btn_col.addWidget(self.exclude_remove_btn)
        self.exclude_clear_btn = QPushButton("清空")
        self.exclude_clear_btn.setFixedWidth(80)
        exclude_btn_col.addWidget(self.exclude_clear_btn)
        exclude_btn_col.addStretch()
        exclude_list_row.addLayout(exclude_btn_col)
        exclude_layout.addLayout(exclude_list_row)

        main_layout.addWidget(exclude_group)

        # ─── 大小过滤区 ───
        filter_group = QGroupBox("大小过滤（可选）")
        filter_group_layout = QVBoxLayout(filter_group)
        filter_group_layout.setSpacing(8)
        filter_layout = QHBoxLayout()
        filter_layout.setSpacing(8)

        filter_layout.addWidget(QLabel("最小:"))
        self.min_spin = QLineEdit()
        self.min_spin.setPlaceholderText("0")
        self.min_spin.setFixedWidth(90)
        filter_layout.addWidget(self.min_spin)
        self.min_unit = QComboBox()
        self.min_unit.addItems(SIZE_UNITS)
        self.min_unit.setCurrentText("MB")
        filter_layout.addWidget(self.min_unit)

        filter_layout.addSpacing(20)

        filter_layout.addWidget(QLabel("最大:"))
        self.max_spin = QLineEdit()
        self.max_spin.setPlaceholderText("不限")
        self.max_spin.setFixedWidth(90)
        filter_layout.addWidget(self.max_spin)
        self.max_unit = QComboBox()
        self.max_unit.addItems(SIZE_UNITS)
        self.max_unit.setCurrentText("GB")
        filter_layout.addWidget(self.max_unit)

        filter_layout.addSpacing(20)

        filter_layout.addWidget(QLabel("对比模式:"))
        self.compare_mode = QComboBox()
        self.compare_mode.addItems(["全目录对比", "仅跨目录对比"])
        self.compare_mode.setFixedWidth(140)
        self.compare_mode.setToolTip(
            "全目录对比: 所有目录内同一内容的文件都视为重复\n"
            "仅跨目录对比: 仅在不同目录之间的相同内容视为重复（忽略同目录内重复）"
        )
        filter_layout.addWidget(self.compare_mode)

        filter_layout.addSpacing(20)

        self.scan_btn = QPushButton("🔍  开始扫描重复文件")
        self.scan_btn.setFixedHeight(32)
        self.scan_btn.setStyleSheet("font-weight: bold;")
        self.scan_btn.setProperty("role", "primary")
        filter_layout.addWidget(self.scan_btn)
        filter_layout.addStretch()
        filter_group_layout.addLayout(filter_layout)

        size_only_row = QHBoxLayout()
        size_only_row.setSpacing(8)
        self.size_only_large_cb = QCheckBox("超大文件跳过哈希")
        self.size_only_large_cb.setToolTip(
            "启用后，严格大于指定阈值且大小相同的文件会直接列为重复，"
            "不会读取文件内容。")
        size_only_row.addWidget(self.size_only_large_cb)
        size_only_row.addWidget(QLabel("大于"))
        self.size_only_threshold_spin = QDoubleSpinBox()
        self.size_only_threshold_spin.setRange(0.1, 100000.0)
        self.size_only_threshold_spin.setDecimals(1)
        self.size_only_threshold_spin.setSingleStep(0.5)
        self.size_only_threshold_spin.setValue(1.0)
        self.size_only_threshold_spin.setSuffix(" GB")
        self.size_only_threshold_spin.setFixedWidth(110)
        self.size_only_threshold_spin.setEnabled(False)
        size_only_row.addWidget(self.size_only_threshold_spin)
        warning = QLabel("⚠ 仅按大小匹配，可能包含内容不同的文件")
        warning.setStyleSheet("color: #B45309;")
        warning.setToolTip(
            "该选项适合用户确认同大小即可视为重复的场景；"
            "删除前请人工核对。")
        size_only_row.addWidget(warning)
        size_only_row.addStretch()
        filter_group_layout.addLayout(size_only_row)

        main_layout.addWidget(filter_group)

        # ─── 进度区 ───
        progress_row = QHBoxLayout()
        self.progress_bar = QProgressBar()
        self.progress_bar.setVisible(False)
        progress_row.addWidget(self.progress_bar, stretch=1)
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.setVisible(False)
        self.cancel_btn.setFixedWidth(60)
        progress_row.addWidget(self.cancel_btn)
        main_layout.addLayout(progress_row)

        self.status_label = QLabel("")
        self.status_label.setStyleSheet("color: #1976D2;")
        self.status_label.setWordWrap(True)
        self.status_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        main_layout.addWidget(self.status_label)

        # ─── 结果摘要区 ───
        summary_row = QHBoxLayout()
        self.summary_label = QLabel("尚未扫描")
        summary_row.addWidget(self.summary_label)
        summary_row.addStretch()
        self.keep_first_all_btn = QPushButton("保留首个全部")
        self.keep_first_all_btn.setFixedWidth(110)
        self.keep_first_all_btn.setEnabled(False)
        summary_row.addWidget(self.keep_first_all_btn)
        self.keep_last_all_btn = QPushButton("保留末个全部")
        self.keep_last_all_btn.setFixedWidth(110)
        self.keep_last_all_btn.setEnabled(False)
        summary_row.addWidget(self.keep_last_all_btn)
        self.select_all_btn = QPushButton("全选")
        self.select_all_btn.setFixedWidth(60)
        self.select_all_btn.setEnabled(False)
        summary_row.addWidget(self.select_all_btn)
        self.deselect_all_btn = QPushButton("取消全选")
        self.deselect_all_btn.setFixedWidth(80)
        self.deselect_all_btn.setEnabled(False)
        summary_row.addWidget(self.deselect_all_btn)
        self.invert_select_btn = QPushButton("反选")
        self.invert_select_btn.setFixedWidth(60)
        self.invert_select_btn.setEnabled(False)
        summary_row.addWidget(self.invert_select_btn)
        main_layout.addLayout(summary_row)

        # ─── 目录快捷操作区 ───
        self.dir_actions_widget = QWidget()
        self.dir_actions_layout = QHBoxLayout(self.dir_actions_widget)
        self.dir_actions_layout.setContentsMargins(0, 0, 0, 0)
        self.dir_actions_layout.setSpacing(8)
        self.dir_actions_widget.setVisible(False)
        main_layout.addWidget(self.dir_actions_widget)

        # ─── 可滚动结果区 ───
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)

        self.scroll_content = QWidget()
        self.groups_layout = QVBoxLayout(self.scroll_content)
        self.groups_layout.setSpacing(10)

        scroll.setWidget(self.scroll_content)
        main_layout.addWidget(scroll, stretch=1)

        # ─── 底部操作区 ───
        bottom = QHBoxLayout()
        bottom.setSpacing(10)
        self.selection_label = QLabel("已选: 0 个文件, 总计 0 B")
        bottom.addWidget(self.selection_label)
        bottom.addStretch()

        self.delete_btn = QPushButton("🗑  删除选中（移到回收站）")
        self.delete_btn.setFixedHeight(36)
        self.delete_btn.setStyleSheet(
            "font-size: 13px; font-weight: bold; color: #C62828;"
        )
        self.delete_btn.setProperty("role", "danger")
        self.delete_btn.setEnabled(False)
        bottom.addWidget(self.delete_btn)

        close_btn = QPushButton("关闭")
        close_btn.setFixedHeight(36)
        close_btn.setFixedWidth(80)
        bottom.addWidget(close_btn)
        close_btn.clicked.connect(self.close)

        self.fullscreen_btn = QPushButton("🔲 全屏")
        self.fullscreen_btn.setFixedHeight(28)
        self.fullscreen_btn.setFixedWidth(80)
        self.fullscreen_btn.setToolTip("切换全屏以查看完整结果")
        bottom.addWidget(self.fullscreen_btn)

        main_layout.addLayout(bottom)

        # ─── 移动文件区 ───
        move_group = QGroupBox("移动文件")
        move_layout = QHBoxLayout(move_group)
        move_layout.setSpacing(8)

        move_layout.addWidget(QLabel("目标目录:"))
        self.move_dest_edit = QLineEdit()
        self.move_dest_edit.setPlaceholderText("选择移动到的目标文件夹…")
        self.move_dest_edit.setReadOnly(True)
        move_layout.addWidget(self.move_dest_edit, stretch=1)

        self.move_dest_btn = QPushButton("浏览…")
        self.move_dest_btn.setFixedWidth(80)
        move_layout.addWidget(self.move_dest_btn)

        self.move_btn = QPushButton("📁  移动选中到目标目录")
        self.move_btn.setFixedHeight(36)
        self.move_btn.setStyleSheet("font-size: 13px; font-weight: bold;")
        self.move_btn.setProperty("role", "primary")
        self.move_btn.setEnabled(False)
        move_layout.addWidget(self.move_btn)

        main_layout.addWidget(move_group)

        # 状态栏
        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage("就绪 — 请添加目录后开始扫描")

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
        self.fullscreen_btn.clicked.connect(self._toggle_fullscreen)
        # 排除目录
        self.exclude_add_btn.clicked.connect(self._add_exclude_dir)
        self.exclude_remove_btn.clicked.connect(self._remove_exclude_dir)
        self.exclude_clear_btn.clicked.connect(self._clear_exclude_dirs)
        self.size_only_large_cb.toggled.connect(
            self.size_only_threshold_spin.setEnabled)
        # "关闭" 按钮在底部已定义信号

    # ── 目录管理 ─────────────────────────────────

    def _add_source_dir(self):
        paths = select_directories(self, "选择源目录（可多选）")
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
        paths = select_directories(self, "选择排除目录（可多选）")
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
        source_dirs = self._get_source_dirs()
        if not source_dirs:
            QMessageBox.warning(self, "提示", "请先添加至少一个源目录")
            return

        for d in source_dirs:
            if not os.path.isdir(d):
                QMessageBox.warning(self, "提示", f"源目录不存在:\n{d}")
                return

        parsed = self._parse_filter()
        if parsed is None:
            return
        min_bytes, max_bytes = parsed

        self.scan_results = []
        self.dup_groups = []
        self._checkboxes = []
        self._row_size_map = {}

        # 清空结果区
        while self.groups_layout.count():
            child = self.groups_layout.takeAt(0)
            if child.widget():
                child.widget().deleteLater()
            elif child.layout():
                self._clear_layout(child.layout())

        self.scroll_content.updateGeometry()

        self._set_ui_state(True)
        self.scan_btn.setText("⏳  扫描中…")
        self.status_bar.showMessage("正在扫描文件…")
        self.status_label.setText("")

        exclude_dirs = self._get_exclude_dirs()
        self.scan_thread = MultiDirScanThread(source_dirs, min_bytes, max_bytes,
                                               exclude_dirs)
        self.scan_thread.finished.connect(self._on_scan_finished)
        self.scan_thread.error.connect(self._on_scan_error)
        self.scan_thread.start()

    def _on_scan_finished(self, results: list):
        self.scan_thread = None
        self.scan_results = results
        self.status_bar.showMessage(
            f"扫描完成 — {format_count(len(results), '个匹配文件', '个匹配文件')}"
        )

        if not results:
            self._set_ui_state(False)
            self.scan_btn.setText("🔍  开始扫描重复文件")
            self.summary_label.setText("未找到匹配文件")
            QMessageBox.information(self, "提示", "没有找到符合大小条件的文件")
            return

        # 自动进入哈希计算阶段
        mode = self.compare_mode.currentIndex()
        size_only_threshold = 0
        if self.size_only_large_cb.isChecked():
            size_only_threshold = parse_size(
                self.size_only_threshold_spin.value(), "GB")
        self.status_bar.showMessage("正在分析重复文件…")
        self.status_label.setText("正在分析重复文件…")
        self.hash_thread = MultiDirHashThread(
            self.scan_results, mode, size_only_threshold)
        self.hash_thread.progress.connect(self._on_hash_progress)
        self.hash_thread.current_file.connect(self._on_hash_current_file)
        self.hash_thread.finished.connect(self._on_hash_finished)
        self.hash_thread.error.connect(self._on_hash_error)
        self.hash_thread.start()

    def _on_scan_error(self, msg: str):
        self.scan_thread = None
        self._set_ui_state(False)
        self.scan_btn.setText("🔍  开始扫描重复文件")
        self.status_bar.showMessage("扫描出错")
        QMessageBox.critical(self, "扫描错误", msg)

    # ── 哈希计算 ─────────────────────────────────

    def _on_hash_current_file(self, path: str):
        full_path = os.path.abspath(path)
        self.status_label.setText(f"正在计算: {full_path}")
        self.status_label.setToolTip(full_path)

    def _on_hash_progress(self, stage: str, done: int,
                          total: int, overall: int):
        self.progress_bar.setValue(overall)
        self.progress_bar.setFormat(f"{stage}  %p%")
        detail = f"{done}/{total}" if total else "已完成"
        self.status_bar.showMessage(f"{stage}: {detail}")

    def _on_hash_finished(self, groups: list[dict]):
        self.hash_thread = None
        self.dup_groups = groups
        self._set_ui_state(False)
        self.scan_btn.setText("🔍  开始扫描重复文件")

        total_dup_files = sum(len(g["files"]) for g in groups)
        cross_count = sum(1 for g in groups if g.get("cross_dir", False))
        size_only_count = sum(1 for g in groups if g.get("size_only", False))
        group_count = len(groups)

        if group_count == 0:
            self.summary_label.setText("（无重复文件）")
            self.status_bar.showMessage("未发现重复文件")
            QMessageBox.information(self, "结果", "未发现重复文件")
            return

        mode_label = "全目录对比" if self.compare_mode.currentIndex() == 0 else "仅跨目录对比"
        self.summary_label.setText(
            f"{mode_label} — {group_count} 组重复, "
            f"共 {total_dup_files} 个文件, "
            f"其中 {cross_count} 组跨目录, "
            f"{size_only_count} 组仅按大小匹配"
        )

        self._build_results_ui()
        self._build_dir_actions()
        self._update_selection_label()

        self.status_bar.showMessage(
            f"对比完成 — {group_count} 组 {total_dup_files} 个重复文件")

        # 延迟保存缓存（UI 已渲染，内存已释放哈希数据）
        save_hash_cache()

    def _on_hash_error(self, msg: str):
        self.hash_thread = None
        self._set_ui_state(False)
        self.scan_btn.setText("🔍  开始扫描重复文件")
        self.status_bar.showMessage("哈希计算出错")
        QMessageBox.critical(self, "错误", f"哈希计算失败:\n{msg}")

    # ── 结果 UI 构建 ─────────────────────────────

    def _build_results_ui(self):
        """为每个重复组构建 QGroupBox"""
        self._checkboxes = []
        self._row_size_map = {}

        for group_idx, group in enumerate(self.dup_groups):
            gb = self._build_group_widget(group_idx, group)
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

        if cross:
            extra = f" | 跨 {dir_count} 个目录"
        else:
            extra = " | 同目录内"

        if size_only:
            color = "#FFF7ED"
        elif cross:
            color = "#E8F5E9"
        else:
            color = "#FFF3E0"

        if size_only:
            match_label = "仅大小匹配（未哈希）"
        else:
            match_label = f"Hash: {group['hash'][:12]}…"
        title = (f"组 {group_idx + 1}  |  {match_label}  |  "
                 f"{file_count} 个文件, {format_size(total_size)}{extra}")
        gb = QGroupBox(title)
        gb.setStyleSheet(f"QGroupBox {{ background-color: {color}; font-weight: bold; }}")

        layout = QVBoxLayout(gb)
        layout.setSpacing(6)

        # 组内操作按钮
        op_row = QHBoxLayout()
        first_btn = QPushButton("保留第一个")
        first_btn.setFixedHeight(26)
        last_btn = QPushButton("保留最后一个")
        last_btn.setFixedHeight(26)
        op_row.addWidget(first_btn)
        op_row.addWidget(last_btn)
        op_row.addStretch()
        layout.addLayout(op_row)

        # 文件列表
        files_layout = QVBoxLayout()
        files_layout.setSpacing(2)

        group_cbs: list[tuple[int, QCheckBox]] = []
        for file_idx, (row_idx, rel_path, size, src_dir) in enumerate(group["files"]):
            self._row_size_map[row_idx] = size
            src_label = os.path.basename(src_dir) or src_dir.replace(":", "")
            cb = QCheckBox(f"[{src_label}] {rel_path}  ({format_size(size)})")
            cb.setChecked(False)  # 默认不勾选 = 不删除
            cb.toggled.connect(self._update_selection_label)

            # 用容器包裹，绑定右键菜单
            row_widget = QWidget()
            row_widget.setContextMenuPolicy(
                Qt.ContextMenuPolicy.CustomContextMenu)
            row_widget.customContextMenuRequested.connect(
                self._on_file_context_menu)
            row_widget._row_idx = row_idx  # 存储行号供右键菜单使用
            row_layout_inner = QHBoxLayout(row_widget)
            row_layout_inner.setContentsMargins(0, 0, 0, 0)
            row_layout_inner.addWidget(cb)
            row_layout_inner.addStretch()

            files_layout.addWidget(row_widget)
            group_cbs.append((row_idx, cb))

        self._checkboxes.extend(group_cbs)
        layout.addLayout(files_layout)

        # 组内信号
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
            self._set_group_check(cbs, keep_first)
        finally:
            self._batch_updating = False
        self._update_selection_label()

    def _on_file_context_menu(self, pos):
        """右键菜单 — 打开文件 / 打开所在文件夹"""
        widget = self.sender()
        row_idx = getattr(widget, "_row_idx", -1)
        if row_idx < 0 or row_idx >= len(self.scan_results):
            return
        path = self.scan_results[row_idx][0]
        if not os.path.exists(path):
            return

        menu = QMenu(self)
        open_action = menu.addAction("📄 打开文件")
        open_action.setToolTip("使用默认程序打开此文件")
        folder_action = menu.addAction("📁 打开所在文件夹")
        folder_action.setToolTip("在资源管理器中打开此文件所在目录")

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
            return

        self.dir_actions_widget.setVisible(True)

        # "保留来自" 行
        self.dir_actions_layout.addWidget(QLabel("保留来自:"))
        for d in source_dirs:
            label = os.path.basename(d) or d.replace(":", "")
            btn = QPushButton(label)
            btn.setFixedHeight(24)
            btn.setStyleSheet("background-color: #E8F5E9;")
            btn.clicked.connect(
                lambda checked, sd=d: self._keep_only_from(sd)
            )
            self.dir_actions_layout.addWidget(btn)

        self.dir_actions_layout.addSpacing(12)

        # "取消来自" 行
        self.dir_actions_layout.addWidget(QLabel("取消来自:"))
        for d in source_dirs:
            label = os.path.basename(d) or d.replace(":", "")
            btn = QPushButton(label)
            btn.setFixedHeight(24)
            btn.setStyleSheet("background-color: #FFEBEE;")
            btn.clicked.connect(
                lambda checked, sd=d: self._deselect_from(sd)
            )
            self.dir_actions_layout.addWidget(btn)

        self.dir_actions_layout.addStretch()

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
            f"待删除: {format_count(count, '文件', '文件')}, 总计 {format_size(total_size)}"
        )
        self.delete_btn.setEnabled(count > 0)
        self.move_btn.setEnabled(count > 0)

    def _get_selected_files(self) -> list[tuple[str, int, str]]:
        """获取所有勾选的文件（3-tuple），用于删除"""
        selected_rows = set()
        for row_idx, cb in self._checkboxes:
            if cb.isChecked():
                selected_rows.add(row_idx)

        files = []
        for row_idx, (path, size, src_dir) in enumerate(self.scan_results):
            if row_idx in selected_rows:
                files.append((path, size, src_dir))
        return files

    # ── 删除 ─────────────────────────────────────

    def _start_delete(self, force_permanent: bool = False,
                      files_to_delete: list = None):
        if files_to_delete is None:
            # 勾选 = 标记删除
            files_to_delete = self._get_selected_files()

        if not files_to_delete:
            QMessageBox.warning(self, "提示", "没有文件需要删除")
            return

        total_size = sum(s for _, s, _ in files_to_delete)

        if force_permanent:
            msg = (f"以下 {len(files_to_delete)} 个文件无法移到回收站，\n"
                   f"将直接永久删除（不可恢复）！\n\n"
                   f"总大小: {format_size(total_size)}\n\n"
                   f"确定要永久删除吗？")
        else:
            msg = (f"确定要将以下文件移到回收站吗？\n\n"
                   f"共 {len(files_to_delete)} 个文件\n"
                   f"总大小: {format_size(total_size)}\n\n"
                   f"注意：文件将移到回收站，可从中恢复")

        reply = QMessageBox.question(
            self, "确认删除" if not force_permanent else "确认永久删除",
            msg,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        self._set_delete_ui_state(True)
        self.status_bar.showMessage("正在删除文件…" if not force_permanent
                                    else "正在永久删除文件…")
        self.delete_thread = DeleteThread(files_to_delete,
                                          force_permanent=force_permanent)
        self.delete_thread.progress.connect(self._on_delete_progress)
        self.delete_thread.current_file.connect(self._on_delete_current_file)
        self.delete_thread.finished.connect(self._on_delete_finished)
        self.delete_thread.error.connect(self._on_delete_error)
        self.delete_thread.start()

    def _on_delete_progress(self, done: int, total: int):
        if total > 0:
            self.progress_bar.setValue(int(done / total * 100))
        self.status_bar.showMessage(f"删除中: {done}/{total}")

    def _on_delete_current_file(self, filename: str):
        self.status_label.setText(f"已删除: {filename}")

    def _on_delete_finished(self, success: int, fail: int,
                            errors: list = None,
                            permanent_candidates: list = None):
        self.delete_thread = None
        self._set_delete_ui_state(False)
        self.progress_bar.setValue(100 if fail == 0 else 0)

        # 有 send2trash 失败的文件 → 询问是否永久删除
        if permanent_candidates and len(permanent_candidates) > 0:
            # 显示失败文件 + 错误原因
            detail_parts = []
            for err in errors[:5]:
                detail_parts.append(err)
            if len(errors) > 5:
                detail_parts.append(f"…及其他 {len(errors) - 5} 个文件")
            detail = "\n---\n".join(detail_parts)
            reply = QMessageBox.question(
                self, "回收站失败",
                f"成功移到回收站: {success} 个文件\n"
                f"无法移到回收站: {len(permanent_candidates)} 个文件\n\n"
                f"{detail}\n\n"
                f"是否永久删除这些文件？（不可恢复！）",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply == QMessageBox.StandardButton.Yes:
                # 重新打包这些文件并永久删除
                files_to_delete = [
                    (p, 0, "") for p in permanent_candidates
                ]
                self._start_delete(force_permanent=True,
                                   files_to_delete=files_to_delete)
                return
            else:
                self.status_bar.showMessage(
                    f"删除完成 — 成功 {success}, "
                    f"回收站失败 {len(permanent_candidates)}（已跳过）"
                )
                return

        if fail > 0:
            msg = f"成功: {success} 个文件\n失败: {fail} 个文件"
            if errors:
                detail = "\n---\n".join(errors[:10])
                if len(errors) > 10:
                    detail += f"\n---\n…及其他 {len(errors) - 10} 个文件"
                msg += f"\n\n失败详情:\n{detail}"
            QMessageBox.warning(self, "删除完成", msg)
        else:
            reply = QMessageBox.question(
                self, "删除完成",
                f"成功将 {success} 个文件移到回收站\n\n"
                f"是否重新扫描目录以更新列表？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply == QMessageBox.StandardButton.Yes:
                self._start_scan()

        self.status_bar.showMessage(f"删除完成 — 成功 {success}, 失败 {fail}")

    def _on_delete_error(self, msg: str):
        self.delete_thread = None
        self._set_delete_ui_state(False)
        QMessageBox.critical(self, "删除错误", msg)

    # ── 移动文件 ─────────────────────────────────

    def _browse_move_dest(self):
        path = select_directory(
            self, "选择目标目录", self.move_dest_edit.text().strip())
        if path:
            self._set_move_dest(path)

    def _set_move_dest(self, path: str):
        if not os.path.isdir(path):
            return
        path = os.path.normpath(os.path.abspath(path))
        remember_directory(path)
        self.move_dest_edit.setText(path)

    def _start_move(self):
        dest = self.move_dest_edit.text().strip()
        if not dest:
            QMessageBox.warning(self, "提示", "请先选择目标目录")
            return
        if not os.path.exists(dest):
            reply = QMessageBox.question(
                self, "目录不存在",
                f"目标目录不存在:\n{dest}\n\n是否创建？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply == QMessageBox.StandardButton.Yes:
                try:
                    os.makedirs(dest, exist_ok=True)
                except Exception as e:
                    QMessageBox.critical(self, "错误", f"无法创建目标目录:\n{str(e)}")
                    return
            else:
                return

        # 移动勾选的重复文件（与删除按钮一致：勾选 = 标记操作）
        files_to_move = self._get_selected_files()

        if not files_to_move:
            QMessageBox.warning(self, "提示", "没有文件需要移动")
            return

        total_size = sum(s for _, s, _ in files_to_move)
        reply = QMessageBox.question(
            self, "确认移动",
            f"确定要将以下文件移动到目标目录吗？\n\n"
            f"共 {len(files_to_move)} 个文件\n"
            f"总大小: {format_size(total_size)}\n\n"
            f"目标: {dest}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        self._set_move_ui_state(True)
        self.status_bar.showMessage("正在移动文件…")
        self.move_thread = MoveThread(files_to_move, dest)
        self.move_thread.progress.connect(self._on_move_progress)
        self.move_thread.current_file.connect(self._on_move_current_file)
        self.move_thread.finished.connect(self._on_move_finished)
        self.move_thread.error.connect(self._on_move_error)
        self.move_thread.start()

    def _on_move_progress(self, done: int, total: int):
        if total > 0:
            self.progress_bar.setValue(int(done / total * 100))
        self.status_bar.showMessage(f"移动中: {done}/{total}")

    def _on_move_current_file(self, filename: str):
        self.status_label.setText(f"已移动: {filename}")

    def _on_move_finished(self, success: int, fail: int):
        self.move_thread = None
        self._set_move_ui_state(False)
        self.progress_bar.setValue(100 if fail == 0 else 0)

        if fail > 0:
            QMessageBox.warning(
                self, "移动完成",
                f"成功移动: {success} 个文件\n失败: {fail} 个文件"
            )
        else:
            reply = QMessageBox.question(
                self, "移动完成",
                f"成功将 {success} 个文件移动到目标目录\n\n"
                f"是否重新扫描目录以更新列表？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply == QMessageBox.StandardButton.Yes:
                self._start_scan()

        self.status_bar.showMessage(f"移动完成 — 成功 {success}, 失败 {fail}")

    def _on_move_error(self, msg: str):
        self.move_thread = None
        self._set_move_ui_state(False)
        QMessageBox.critical(self, "移动错误", msg)

    # ── UI 状态管理 ──────────────────────────────

    def _set_ui_state(self, busy: bool):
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
        if self.scan_thread and self.scan_thread.isRunning():
            self.scan_thread.cancel()
            self.status_bar.showMessage("正在取消扫描…")
        if self.hash_thread and self.hash_thread.isRunning():
            self.hash_thread.cancel()
            self.status_bar.showMessage("正在取消哈希计算…")
        if self.delete_thread and self.delete_thread.isRunning():
            self.delete_thread.cancel()
            self.status_bar.showMessage("正在取消删除…")
        if self.move_thread and self.move_thread.isRunning():
            self.move_thread.cancel()
            self.status_bar.showMessage("正在取消移动…")

    def closeEvent(self, event):
        cancel_and_wait_for_threads(
            [self.scan_thread, self.hash_thread,
             self.delete_thread, self.move_thread],
            self.status_bar.showMessage,
        )
        event.accept()

    def _toggle_fullscreen(self):
        """切换全屏/正常窗口"""
        if self.isMaximized():
            self.showNormal()
            self.fullscreen_btn.setText("🔲 全屏")
        else:
            self.showMaximized()
            self.fullscreen_btn.setText("🔳 还原")

    def keyPressEvent(self, event):
        """ESC 退出全屏"""
        if event.key() == Qt.Key.Key_Escape and self.isMaximized():
            self.showNormal()
            self.fullscreen_btn.setText("🔲 全屏")
        super().keyPressEvent(event)

    @staticmethod
    def _clear_layout(layout):
        while layout.count():
            child = layout.takeAt(0)
            if child.widget():
                child.widget().deleteLater()
            elif child.layout():
                MultiDirDedupWindow._clear_layout(child.layout())


# ═══════════════════════════════════════════════════════
