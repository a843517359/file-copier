"""
File Copy Tool — 按大小过滤选择拷贝文件，支持重复文件识别
Python + PyQt6, 单文件应用
"""
import sys
import os
import shutil
import xxhash
import json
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
    QMenu, QListWidget, QListWidgetItem,
)
from PyQt6.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QFont, QBrush, QColor

from utils import SIZE_UNITS, UNIT_TO_BYTES, parse_size, format_size, format_count
from recent_dirs import select_directory, select_directories, remember_directory
from app_runtime import cancel_and_wait_for_threads, install_crash_logging
from theme import apply_app_theme

# 尽早安装异常钩子，覆盖后续业务模块的导入和初始化阶段。
install_crash_logging()

from dedup import (DuplicateDialog, HashThread, MultiDirScanThread, MultiDirHashThread,
    DeleteThread, MoveThread, MultiDirDedupWindow, save_hash_cache,
    compute_file_hash, compute_partial_hash)
from rename import RenameWindow
from diff import DiffWindow

class ScanThread(QThread):
    """后台扫描线程，遍历多个目录找出符合大小条件的文件"""
    finished = pyqtSignal(list)   # list of (path, size, source_dir)
    error = pyqtSignal(str)

    def __init__(self, source_dirs: list[str], min_bytes: int, max_bytes: int):
        super().__init__()
        self.source_dirs = source_dirs
        self.min_bytes = min_bytes
        self.max_bytes = max_bytes
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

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
                        try:
                            size = os.path.getsize(full_path)
                        except OSError:
                            continue
                        if self.min_bytes <= size <= self.max_bytes:
                            results.append((full_path, size, src_dir))
            results.sort(key=lambda x: x[1], reverse=True)
            self.finished.emit(results)
        except PermissionError as e:
            self.error.emit(f"没有权限访问目录:\n{str(e)}")
        except Exception as e:
            self.error.emit(f"扫描出错:\n{str(e)}")


class CopyThread(QThread):
    """高性能后台拷贝线程。遇到目标已有文件时，不自动重命名，
    而是检查哈希判断是否同一文件，收集为冲突列表。"""
    BUFFER_SIZE = 16 * 1024 * 1024
    MAX_WORKERS = 4
    SPEED_INTERVAL = 0.5

    progress = pyqtSignal(int)
    current_file = pyqtSignal(str)
    speed_update = pyqtSignal(str, str, str)
    file_status = pyqtSignal(int, str)     # (row_index, status_text) — 表格状态列更新
    finished = pyqtSignal(int, int, list)  # success, fail, conflicts

    def __init__(self, files: list, dest_dir: str,
                 handle_conflicts: bool = True,
                 path_to_row: dict[str, int] = None):
        super().__init__()
        self.files = files
        self.dest_dir = dest_dir
        self.handle_conflicts = handle_conflicts
        self._path_to_row = path_to_row or {}
        self._cancelled = False
        self._paused = False
        self._pause_cond = threading.Condition()
        self._bytes_written = 0
        self._bytes_conflict = 0     # 冲突检测已处理的字节数（驱动进度条）
        self._total_bytes = sum(self._entry_size(e) for e in files)
        self._lock = threading.Lock()
        self._start_time = 0.0
        self._last_speed_emit = 0.0
        # 收集冲突：(src_path, dest_path, size, is_identical)
        self.conflicts: list[tuple[str, str, int, bool]] = []

    def cancel(self):
        self._cancelled = True
        self.resume()                # 防止暂停时取消导致死锁

    def pause(self):
        self._paused = True

    def resume(self):
        with self._pause_cond:
            self._paused = False
            self._pause_cond.notify()

    def is_paused(self) -> bool:
        return self._paused

    @staticmethod
    def _entry_size(file_entry) -> int:
        """兼容普通任务 (src, size, src_dir) 和冲突任务
        (src, dest, size)。
        """
        return file_entry[1] if isinstance(file_entry[1], int) else file_entry[2]

    @staticmethod
    def resolve_file_entry(file_entry, dest_dir: str):
        """将两种历史 tuple 格式统一解析为
        (src_path, dest_path, size, result_name)。
        """
        if isinstance(file_entry[1], int):
            src_path, size, src_dir = file_entry
            try:
                rel_path = os.path.relpath(src_path, src_dir)
            except ValueError:
                rel_path = os.path.basename(src_path)
            dir_prefix = os.path.basename(src_dir) or src_dir.replace(":", "_")
            dest_path = os.path.join(dest_dir, dir_prefix, rel_path)
            result_name = os.path.join(dir_prefix, rel_path)
        else:
            src_path, dest_path, size = file_entry
            result_name = os.path.basename(dest_path)
        return src_path, dest_path, size, result_name

    @staticmethod
    def _files_identical(src: str, dst: str) -> bool:
        """检查两个文件内容是否相同（先比大小，再比哈希）"""
        try:
            if os.path.getsize(src) != os.path.getsize(dst):
                return False
            # 复用 dedup 的哈希函数（会自动走缓存）
            from dedup import compute_file_hash
            src_hash = compute_file_hash(src)
            dst_hash = compute_file_hash(dst)
            return bool(src_hash and dst_hash and src_hash == dst_hash)
        except OSError:
            return False

    def _copy_file(self, file_entry) -> Optional[str]:
        if self._cancelled:
            return None
        src_path, dest_path, size, result_name = self.resolve_file_entry(
            file_entry, self.dest_dir)

        dest_subdir = os.path.dirname(dest_path)
        if dest_subdir:
            os.makedirs(dest_subdir, exist_ok=True)

        # ── 暂停检查（避免暂停后继续做昂贵的文件哈希）──
        with self._pause_cond:
            while self._paused and not self._cancelled:
                self._pause_cond.wait()
        if self._cancelled:
            return None

        # 遇到目标已有文件 → 检查是否同一文件，收集为冲突
        if self.handle_conflicts and os.path.exists(dest_path):
            # 先发文件名，让用户看到进度在走，而不是卡死
            self.current_file.emit(f"检查: {os.path.basename(src_path)}")
            is_same = self._files_identical(src_path, dest_path)
            with self._lock:
                self.conflicts.append(
                    (src_path, dest_path, size, is_same))
                self._bytes_conflict += size
            row = self._path_to_row.get(src_path)
            if row is not None:
                self.file_status.emit(row, "冲突")
            return 'conflict'

        temp_path = None
        try:
            # 始终写入目标同目录下的临时文件。只有完整写入、
            # flush/fsync 和元数据复制全部成功后，才原子替换最终目标。
            # 因此取消、磁盘满或设备断开都不会破坏旧目标文件。
            with open(src_path, "rb") as src, tempfile.NamedTemporaryFile(
                    mode="wb", delete=False, dir=dest_subdir or self.dest_dir,
                    prefix=".filecopy-", suffix=".part") as dst:
                temp_path = dst.name
                while True:
                    # ── 暂停检查（每次读 16MB 前检查，及时响应暂停）──
                    with self._pause_cond:
                        while self._paused and not self._cancelled:
                            self._pause_cond.wait()
                    if self._cancelled:
                        return None
                    buf = src.read(self.BUFFER_SIZE)
                    if not buf:
                        break
                    dst.write(buf)
                    self._add_bytes(len(buf))
                dst.flush()
                os.fsync(dst.fileno())
            shutil.copystat(src_path, temp_path)

            # 预检之后仍可能有外部程序创建了同名目标。
            # 普通拷贝不能在这个竞态窗口中静默覆盖它。
            if self.handle_conflicts and os.path.exists(dest_path):
                self.current_file.emit(f"检查: {os.path.basename(src_path)}")
                is_same = self._files_identical(src_path, dest_path)
                with self._lock:
                    self.conflicts.append(
                        (src_path, dest_path, size, is_same))
                row = self._path_to_row.get(src_path)
                if row is not None:
                    self.file_status.emit(row, "冲突")
                return 'conflict'

            os.replace(temp_path, dest_path)
            temp_path = None
            row = self._path_to_row.get(src_path)
            if row is not None:
                self.file_status.emit(row, "已拷贝")
            return result_name
        except Exception:
            if not self._cancelled:
                row = self._path_to_row.get(src_path)
                if row is not None:
                    self.file_status.emit(row, "失败")
            return None
        finally:
            if temp_path:
                try:
                    os.remove(temp_path)
                except OSError:
                    pass

    def _add_bytes(self, n: int):
        with self._lock:
            self._bytes_written += n
            now = time.time()
            if now - self._last_speed_emit >= self.SPEED_INTERVAL:
                self._last_speed_emit = now
                self._emit_speed(now)

    def _emit_speed(self, now: float):
        elapsed = now - self._start_time
        if elapsed < 0.01:
            return
        written = self._bytes_written
        speed = written / elapsed
        rate = format_size(int(speed)) + "/s"

        remaining = max(self._total_bytes - written, 0)
        if speed > 0:
            eta_s = remaining / speed
            if eta_s < 60:
                eta = f"{eta_s:.0f} 秒"
            elif eta_s < 3600:
                eta = f"{eta_s / 60:.0f} 分 {eta_s % 60:.0f} 秒"
            else:
                eta = f"{eta_s / 3600:.1f} 小时"
        else:
            eta = "—"

        if elapsed < 60:
            used = f"{elapsed:.0f} 秒"
        elif elapsed < 3600:
            used = f"{elapsed / 60:.0f} 分 {elapsed % 60:.0f} 秒"
        else:
            used = f"{elapsed / 3600:.1f} 小时"

        self.speed_update.emit(rate, eta, used)

    def run(self):
        self._start_time = time.time()
        self._bytes_written = 0
        self._bytes_conflict = 0
        self._last_speed_emit = 0.0
        success = 0
        fail = 0
        conflicts_skipped = 0

        os.makedirs(self.dest_dir, exist_ok=True)

        with ThreadPoolExecutor(max_workers=self.MAX_WORKERS) as executor:
            futures = {
                executor.submit(self._copy_file, entry): entry
                for entry in self.files
            }

            for future in as_completed(futures):
                # ── 暂停检查（暂停时停止从已完成任务中取结果）──
                with self._pause_cond:
                    while self._paused and not self._cancelled:
                        self._pause_cond.wait()
                if self._cancelled:
                    executor.shutdown(wait=False, cancel_futures=True)
                    break
                result = future.result()
                if result == 'conflict':
                    conflicts_skipped += 1
                elif result is not None:
                    success += 1
                    self.current_file.emit(result)
                elif not self._cancelled:
                    fail += 1

                with self._lock:
                    done = self._bytes_written + self._bytes_conflict
                pct = min(int(done / self._total_bytes * 100), 100) if self._total_bytes else 0
                self.progress.emit(pct)

        self._emit_speed(time.time())
        self.progress.emit(100)
        # 去重冲突列表（同一个 dest_path 可能被多次添加）
        seen = set()
        unique_conflicts = []
        for c in self.conflicts:
            key = c[1]  # dest_path
            if key not in seen:
                seen.add(key)
                unique_conflicts.append(c)
        self.finished.emit(success, fail, unique_conflicts)


# ═══════════════════════════════════════════════════════
#  拷贝冲突处理对话框
# ═══════════════════════════════════════════════════════

class ConflictDialog(QDialog):
    """拷贝冲突处理 — 按内容相同/不同分组，各组独立批量操作"""

    ACTION_SKIP = 0
    ACTION_REPLACE = 1
    ACTION_RENAME = 2

    def __init__(self, conflicts: list[tuple[str, str, int, bool]],
                 source_dir: str, dest_dir: str, parent=None):
        super().__init__(parent)
        self.conflicts = conflicts
        self.source_dir = source_dir
        self.dest_dir = dest_dir
        self._combos: list[QComboBox] = []

        self.setWindowTitle("拷贝冲突处理")
        self.setMinimumSize(720, 480)
        self.resize(800, 550)
        self._build_ui()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        layout.setContentsMargins(14, 12, 14, 12)

        # 分割冲突
        same_files = [(i, c) for i, c in enumerate(self.conflicts) if c[3]]
        diff_files = [(i, c) for i, c in enumerate(self.conflicts) if not c[3]]

        # 顶部摘要
        top = QHBoxLayout()
        top.addWidget(QLabel(
            f"目标目录已存在 {len(self.conflicts)} 个同名文件"))
        top.addStretch()
        layout.addLayout(top)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll_content = QWidget()
        groups_layout = QVBoxLayout(scroll_content)
        groups_layout.setSpacing(12)

        if same_files:
            groups_layout.addWidget(
                self._build_group("内容相同的文件", same_files,
                                  "#E8F5E9", self.ACTION_SKIP))
        if diff_files:
            groups_layout.addWidget(
                self._build_group("内容不同的文件", diff_files,
                                  "#FFEBEE", self.ACTION_RENAME))
        groups_layout.addStretch()
        scroll.setWidget(scroll_content)
        layout.addWidget(scroll, stretch=1)

        # 底部
        bottom = QHBoxLayout()
        bottom.addStretch()
        cancel_btn = QPushButton("全部跳过")
        cancel_btn.setFixedWidth(100)
        cancel_btn.setToolTip("取消拷贝所有冲突文件")
        bottom.addWidget(cancel_btn)
        apply_btn = QPushButton("✓ 按选择执行")
        apply_btn.setFixedWidth(120)
        apply_btn.setStyleSheet("font-weight: bold;")
        bottom.addWidget(apply_btn)
        layout.addLayout(bottom)

        cancel_btn.clicked.connect(self.reject)
        apply_btn.clicked.connect(self.accept)

    def _build_group(self, title: str,
                     items: list[tuple[int, tuple]],
                     color: str, default_action: int) -> QGroupBox:
        gb = QGroupBox(f"{title} ({len(items)} 个)")
        gb.setStyleSheet(
            f"QGroupBox {{ background-color: {color}; font-weight: bold; }}")
        gl = QVBoxLayout(gb)
        gl.setSpacing(4)

        # 组内批量按钮
        bulk = QHBoxLayout()
        bulk.setSpacing(4)
        bulk.addWidget(QLabel("组内批量:"))
        for label, action in [("全部跳过", self.ACTION_SKIP),
                               ("全部替换", self.ACTION_REPLACE),
                               ("全部加序号", self.ACTION_RENAME)]:
            btn = QPushButton(label)
            btn.setFixedHeight(24)
            btn.clicked.connect(
                lambda checked, a=action,
                idxs=[it[0] for it in items]: self._set_group(idxs, a))
            bulk.addWidget(btn)
        bulk.addStretch()
        gl.addLayout(bulk)

        # 表格
        tbl = QTableWidget()
        tbl.setColumnCount(4)
        tbl.setHorizontalHeaderLabels(
            ["文件名", "大小", "处理方式", "源路径"])
        tbl.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows)
        tbl.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers)
        tbl.horizontalHeader().setStretchLastSection(True)
        tbl.setColumnWidth(0, 200)
        tbl.setColumnWidth(1, 90)
        tbl.setColumnWidth(2, 110)
        tbl.setAlternatingRowColors(True)
        tbl.verticalHeader().setVisible(False)

        for row, (orig_idx, (src, dst, size, same)) in enumerate(items):
            tbl.insertRow(row)

            name_item = QTableWidgetItem(os.path.basename(src))
            name_item.setToolTip(f"源: {src}\n目标: {dst}")
            tbl.setItem(row, 0, name_item)

            size_item = QTableWidgetItem(format_size(size))
            size_item.setTextAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            tbl.setItem(row, 1, size_item)

            combo = QComboBox()
            combo.addItems(["跳过（不复制）", "复制并替换", "复制并加序号"])
            combo.setCurrentIndex(default_action)
            tbl.setCellWidget(row, 2, combo)
            # 确保 _combos 与 conflicts 原始索引对应
            while len(self._combos) <= orig_idx:
                self._combos.append(None)
            self._combos[orig_idx] = combo

            src_item = QTableWidgetItem(
                os.path.relpath(src, self.source_dir))
            src_item.setToolTip(src)
            tbl.setItem(row, 3, src_item)

        gl.addWidget(tbl)
        return gb

    def _set_group(self, indices: list[int], action: int):
        for idx in indices:
            if idx < len(self._combos) and self._combos[idx]:
                self._combos[idx].setCurrentIndex(action)

    def get_files_to_copy(self) -> list[tuple[str, str, int]]:
        result = []
        for i, (src, dst, size, same) in enumerate(self.conflicts):
            if i >= len(self._combos) or self._combos[i] is None:
                continue
            action = self._combos[i].currentIndex()
            if action == self.ACTION_SKIP:
                continue
            elif action == self.ACTION_REPLACE:
                result.append((src, dst, size))
            elif action == self.ACTION_RENAME:
                base, ext = os.path.splitext(dst)
                counter = 1
                new_dst = dst
                while os.path.exists(new_dst):
                    new_dst = f"{base}_{counter}{ext}"
                    counter += 1
                result.append((src, new_dst, size))
        return result


# ═══════════════════════════════════════════════════════
#  主窗口
# ═══════════════════════════════════════════════════════

class FileCopierWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("文件拷贝工具 — 按大小过滤")
        self.setMinimumSize(820, 600)
        self.resize(920, 680)

        # 状态变量
        self.scan_results: list[tuple[str, int]] = []
        self.scan_thread: Optional[ScanThread] = None
        self.copy_thread: Optional[CopyThread] = None
        self.hash_thread: Optional[HashThread] = None
        self.dup_indices: set[int] = set()
        self.dup_groups: list[dict] = []

        self._build_ui()
        self._connect_signals()

    # ── 构建 UI ───────────────────────────────────

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setSpacing(10)
        main_layout.setContentsMargins(16, 14, 16, 14)

        # ─── 目录选择区 ───
        dir_group = QGroupBox("目录设置")
        dir_layout = QVBoxLayout(dir_group)
        dir_layout.setSpacing(6)

        # 源目录 — 多选列表
        list_row = QHBoxLayout()
        list_row.addWidget(QLabel("源目录:"))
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

        # 目标目录行
        dest_row = QHBoxLayout()
        dest_row.addWidget(QLabel("目标目录:"))
        self.dest_edit = QLineEdit()
        self.dest_edit.setPlaceholderText("选择拷贝到的目标文件夹（可以是U盘等）…")
        self.dest_edit.setReadOnly(True)
        dest_row.addWidget(self.dest_edit, stretch=1)
        self.dest_btn = QPushButton("浏览…")
        self.dest_btn.setFixedWidth(80)
        dest_row.addWidget(self.dest_btn)
        dir_layout.addLayout(dest_row)

        main_layout.addWidget(dir_group)

        # ─── 大小过滤区 ───
        filter_group = QGroupBox("大小过滤")
        filter_layout = QHBoxLayout(filter_group)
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

        self.scan_btn = QPushButton("🔍  扫描匹配文件")
        self.scan_btn.setFixedHeight(32)
        self.scan_btn.setStyleSheet("font-weight: bold;")
        self.scan_btn.setProperty("role", "primary")
        filter_layout.addWidget(self.scan_btn)
        filter_layout.addStretch()

        main_layout.addWidget(filter_group)

        # ─── 重复文件处理区 ───
        dedup_group = QGroupBox("重复文件处理")
        dedup_layout = QHBoxLayout(dedup_group)
        dedup_layout.setSpacing(8)

        self.dedup_btn = QPushButton("扫描重复文件")
        self.dedup_btn.setFixedHeight(28)
        self.dedup_btn.setToolTip("基于文件内容识别重复文件（三级去重：大小→取样→完整哈希）")
        dedup_layout.addWidget(self.dedup_btn)

        self.manage_dup_btn = QPushButton("管理重复文件")
        self.manage_dup_btn.setFixedHeight(28)
        self.manage_dup_btn.setEnabled(False)
        dedup_layout.addWidget(self.manage_dup_btn)

        self.multi_dir_btn = QPushButton("🔍 多目录重复比对")
        self.multi_dir_btn.setFixedHeight(28)
        self.multi_dir_btn.setToolTip("打开独立窗口，对比多个目录的重复文件")
        self.multi_dir_btn.setStyleSheet("color: #1976D2;")
        dedup_layout.addWidget(self.multi_dir_btn)

        dedup_layout.addSpacing(16)
        dedup_layout.addWidget(QLabel("拷贝模式:"))
        self.dedup_mode = QComboBox()
        self.dedup_mode.addItems(["全部拷贝（保留重复）", "重复文件只拷贝一份"])
        self.dedup_mode.setFixedWidth(185)
        self.dedup_mode.setToolTip(
            "全部拷贝: 不处理重复，所有选中文件原样拷贝\n"
            "只拷贝一份: 跳过标记为「重复」的文件"
        )
        dedup_layout.addWidget(self.dedup_mode)
        dedup_layout.addSpacing(16)

        self.rename_btn = QPushButton("文件重命名")
        self.rename_btn.setFixedHeight(28)
        self.rename_btn.setToolTip("打开文件重命名独立窗口")
        self.rename_btn.setStyleSheet("color: #1976D2;")
        dedup_layout.addWidget(self.rename_btn)

        self.diff_btn = QPushButton("🔍 文件 Diff 比对")
        self.diff_btn.setFixedHeight(28)
        self.diff_btn.setToolTip("打开独立窗口，对比两个目录的文件差异（不展示相同文件）")
        self.diff_btn.setStyleSheet("color: #1976D2;")
        dedup_layout.addWidget(self.diff_btn)

        dedup_layout.addStretch()

        main_layout.addWidget(dedup_group)

        # ─── 文件列表区 ───
        list_header = QHBoxLayout()
        list_header.setSpacing(8)
        self.result_label = QLabel("匹配文件 (尚未扫描)")
        list_header.addWidget(self.result_label)
        self.dup_summary_label = QLabel("")
        self.dup_summary_label.setStyleSheet("color: #C62828; font-weight: bold;")
        list_header.addWidget(self.dup_summary_label)
        list_header.addStretch()
        self.select_all_btn = QPushButton("全选")
        self.select_all_btn.setFixedWidth(70)
        list_header.addWidget(self.select_all_btn)
        self.deselect_all_btn = QPushButton("取消全选")
        self.deselect_all_btn.setFixedWidth(80)
        list_header.addWidget(self.deselect_all_btn)
        main_layout.addLayout(list_header)

        # ─── 文件名过滤栏 ───
        filter_row = QHBoxLayout()
        filter_row.setSpacing(6)
        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText(
            "按文件名筛选（不区分大小写）…")
        self.filter_edit.setClearButtonEnabled(True)
        filter_row.addWidget(self.filter_edit, stretch=1)
        self.filter_select_btn = QPushButton("筛选选中")
        self.filter_select_btn.setFixedWidth(80)
        self.filter_select_btn.setToolTip(
            "勾选文件名包含筛选文字的文件")
        filter_row.addWidget(self.filter_select_btn)
        self.filter_exclude_btn = QPushButton("筛选排除")
        self.filter_exclude_btn.setFixedWidth(80)
        self.filter_exclude_btn.setToolTip(
            "取消勾选文件名包含筛选文字的文件")
        filter_row.addWidget(self.filter_exclude_btn)
        self.filter_clear_btn = QPushButton("清除")
        self.filter_clear_btn.setFixedWidth(50)
        self.filter_clear_btn.setToolTip("清除筛选，显示全部文件")
        filter_row.addWidget(self.filter_clear_btn)
        main_layout.addLayout(filter_row)

        self.table = QTableWidget()
        self.table.setColumnCount(6)
        self.table.setHorizontalHeaderLabels(["", "文件名", "大小", "相对路径", "状态", "源目录"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(0, 30)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        self.table.setColumnWidth(1, 180)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(2, 90)
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(4, 60)
        self.table.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(5, 90)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._on_table_context_menu)
        self.table.doubleClicked.connect(self._on_table_double_click)
        main_layout.addWidget(self.table, stretch=1)

        # ─── 统计与操作区 ───
        bottom_layout = QVBoxLayout()
        bottom_layout.setSpacing(6)

        self.selection_label = QLabel("已选: 0 个文件, 总计 0 B")
        bottom_layout.addWidget(self.selection_label)

        progress_layout = QHBoxLayout()
        self.progress_bar = QProgressBar()
        self.progress_bar.setVisible(False)
        progress_layout.addWidget(self.progress_bar, stretch=1)
        self.pause_btn = QPushButton("暂停")
        self.pause_btn.setVisible(False)
        self.pause_btn.setFixedWidth(60)
        progress_layout.addWidget(self.pause_btn)

        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.setVisible(False)
        self.cancel_btn.setFixedWidth(60)
        progress_layout.addWidget(self.cancel_btn)
        bottom_layout.addLayout(progress_layout)

        self.speed_label = QLabel("")
        self.speed_label.setVisible(False)
        self.speed_label.setStyleSheet("color: #1976D2; font-weight: bold;")
        bottom_layout.addWidget(self.speed_label)

        copy_btn_row = QHBoxLayout()
        self.fullscreen_btn = QPushButton("🔲 全屏")
        self.fullscreen_btn.setFixedHeight(28)
        self.fullscreen_btn.setFixedWidth(80)
        self.fullscreen_btn.setToolTip("切换全屏以查看完整文件列表")
        copy_btn_row.addWidget(self.fullscreen_btn)
        copy_btn_row.addStretch()
        self.copy_btn = QPushButton("📁  开始拷贝")
        self.copy_btn.setFixedHeight(36)
        self.copy_btn.setStyleSheet("font-size: 13px; font-weight: bold;")
        self.copy_btn.setProperty("role", "primary")
        self.copy_btn.setEnabled(False)
        copy_btn_row.addWidget(self.copy_btn)
        bottom_layout.addLayout(copy_btn_row)

        main_layout.addLayout(bottom_layout)

        # ─── 状态栏 ───
        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage("就绪")

    # ── 信号连接 ─────────────────────────────────

    def _connect_signals(self):
        self.add_dir_btn.clicked.connect(self._add_source_dir)
        self.remove_dir_btn.clicked.connect(self._remove_source_dir)
        self.clear_dirs_btn.clicked.connect(self._clear_all_dirs)
        self.dest_btn.clicked.connect(self._browse_dest)
        self.scan_btn.clicked.connect(self._start_scan)
        self.copy_btn.clicked.connect(self._start_copy)
        self.select_all_btn.clicked.connect(self._select_all)
        self.deselect_all_btn.clicked.connect(self._deselect_all)
        self.cancel_btn.clicked.connect(self._cancel_operation)
        self.pause_btn.clicked.connect(self._toggle_pause)
        self.dedup_btn.clicked.connect(self._start_dedup)
        self.manage_dup_btn.clicked.connect(self._open_dup_dialog)
        self.multi_dir_btn.clicked.connect(self._open_multi_dir_dedup)
        self.table.itemChanged.connect(self._on_check_changed)
        self.rename_btn.clicked.connect(self._open_rename_window)
        self.diff_btn.clicked.connect(self._open_diff_window)
        self.fullscreen_btn.clicked.connect(self._toggle_fullscreen)
        # 文件名过滤
        self.filter_edit.returnPressed.connect(self._apply_filter_select)
        self.filter_select_btn.clicked.connect(self._apply_filter_select)
        self.filter_exclude_btn.clicked.connect(self._apply_filter_exclude)
        self.filter_clear_btn.clicked.connect(self._clear_filter)

    # ── 目录选择 ─────────────────────────────────

    def _add_source_dir(self):
        """添加源目录（支持多选）"""
        paths = select_directories(self, "选择源目录（可多选）")
        for path in paths:
            self._add_source_path(path)

    def _add_source_path(self, path: str):
        """Add one source directory and promote it in the recent list."""
        if not os.path.isdir(path):
            return
        path = os.path.normpath(os.path.abspath(path))
        existing = {
            os.path.normcase(self._get_source_dir_full(i))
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
        """移除选中的源目录"""
        for item in self.src_list.selectedItems():
            self.src_list.takeItem(self.src_list.row(item))

    def _clear_all_dirs(self):
        """清空所有源目录"""
        self.src_list.clear()

    def _get_source_dir_full(self, index: int) -> str:
        """获取指定索引的源目录完整路径"""
        item = self.src_list.item(index)
        return item.toolTip() if item else ""

    def _get_source_dirs(self) -> list[str]:
        """获取所有已添加的源目录完整路径"""
        return [self._get_source_dir_full(i)
                for i in range(self.src_list.count())]

    def _browse_dest(self):
        path = select_directory(
            self, "选择目标目录", self.dest_edit.text().strip())
        if path:
            self._set_dest_dir(path)

    def _set_dest_dir(self, path: str):
        if not os.path.isdir(path):
            return
        path = os.path.normpath(os.path.abspath(path))
        remember_directory(path)
        self.dest_edit.setText(path)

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

        # 重置去重状态
        self.dup_indices = set()
        self.dup_groups = []
        self.manage_dup_btn.setEnabled(False)
        self.dup_summary_label.setText("")

        self.scan_btn.setEnabled(False)
        self.scan_btn.setText("⏳  扫描中…")
        self.copy_btn.setEnabled(False)
        self.table.setRowCount(0)
        self.scan_results = []
        self.status_bar.showMessage("正在扫描文件…")

        self.scan_thread = ScanThread(source_dirs, min_bytes, max_bytes)
        self.scan_thread.finished.connect(self._on_scan_finished)
        self.scan_thread.error.connect(self._on_scan_error)
        self.scan_thread.start()

    def _on_scan_finished(self, results: list):
        self.scan_thread = None
        self.scan_btn.setEnabled(True)
        self.scan_btn.setText("🔍  扫描匹配文件")

        self.scan_results = results
        self._populate_table(results)

        total_count = len(results)
        self.result_label.setText(f"匹配文件 ({format_count(total_count, '文件', '文件')})")
        self.status_bar.showMessage(
            f"扫描完成 — {format_count(total_count, '个匹配文件', '个匹配文件')}"
        )
        self._update_selection_label()

    def _on_scan_error(self, msg: str):
        self.scan_thread = None
        self.scan_btn.setEnabled(True)
        self.scan_btn.setText("🔍  扫描匹配文件")
        self.status_bar.showMessage("扫描出错")
        QMessageBox.critical(self, "扫描错误", msg)

    # ── 表格填充 ─────────────────────────────────

    def _populate_table(self, results: list):
        """results: list of (path, size, source_dir)"""
        self.table.setRowCount(len(results))
        self.table.itemChanged.disconnect(self._on_check_changed)

        for row, (path, size, src_dir) in enumerate(results):
            chk_item = QTableWidgetItem()
            chk_item.setFlags(
                Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled
            )
            chk_item.setCheckState(Qt.CheckState.Checked)
            self.table.setItem(row, 0, chk_item)

            name_item = QTableWidgetItem(os.path.basename(path))
            name_item.setToolTip(path)
            self.table.setItem(row, 1, name_item)

            size_item = QTableWidgetItem(format_size(size))
            size_item.setTextAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            )
            self.table.setItem(row, 2, size_item)

            # 列 3: 相对路径（源目录内的路径）
            try:
                rel = os.path.relpath(path, src_dir)
            except ValueError:
                rel = os.path.dirname(path)  # 跨盘符时回退
            path_item = QTableWidgetItem(os.path.dirname(rel) or ".")
            path_item.setToolTip(path)
            self.table.setItem(row, 3, path_item)

            # 列 4: 状态
            status_item = QTableWidgetItem("")
            status_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(row, 4, status_item)

            # 列 5: 源目录名
            src_item = QTableWidgetItem(os.path.basename(src_dir) or src_dir.replace(":", "_"))
            src_item.setToolTip(src_dir)
            self.table.setItem(row, 5, src_item)

        self.table.itemChanged.connect(self._on_check_changed)
        self.copy_btn.setEnabled(len(results) > 0)

    # ── 勾选状态 ─────────────────────────────────

    def _on_check_changed(self, item: QTableWidgetItem):
        if item.column() == 0:
            self._update_selection_label()

    def _update_selection_label(self):
        total_size = 0
        count = 0
        for row in range(self.table.rowCount()):
            chk_item = self.table.item(row, 0)
            if chk_item and chk_item.checkState() == Qt.CheckState.Checked:
                count += 1
                total_size += self.scan_results[row][1]
        self.selection_label.setText(
            f"已选: {format_count(count, '文件', '文件')}, 总计 {format_size(total_size)}"
        )
        self.copy_btn.setEnabled(count > 0)

    def _select_all(self):
        self._set_all_check(Qt.CheckState.Checked)

    def _deselect_all(self):
        self._set_all_check(Qt.CheckState.Unchecked)

    def _set_all_check(self, state: Qt.CheckState):
        self.table.itemChanged.disconnect(self._on_check_changed)
        for row in range(self.table.rowCount()):
            chk = self.table.item(row, 0)
            if chk:
                chk.setCheckState(state)
        self.table.itemChanged.connect(self._on_check_changed)
        self._update_selection_label()

    # ── 文件名过滤 ─────────────────────────────

    def _iter_filter_rows(self, keyword: str):
        """遍历文件名包含关键词的行号"""
        kw = keyword.strip().lower()
        for row in range(self.table.rowCount()):
            name_item = self.table.item(row, 1)
            if name_item and kw in name_item.text().lower():
                yield row

    def _apply_filter_select(self):
        """筛选选中：勾选文件名包含关键词的所有文件"""
        kw = self.filter_edit.text().strip()
        if not kw:
            return
        self.table.itemChanged.disconnect(self._on_check_changed)
        for row in self._iter_filter_rows(kw):
            chk = self.table.item(row, 0)
            if chk:
                chk.setCheckState(Qt.CheckState.Checked)
        self.table.itemChanged.connect(self._on_check_changed)
        self._update_selection_label()

    def _apply_filter_exclude(self):
        """筛选排除：取消勾选文件名包含关键词的所有文件"""
        kw = self.filter_edit.text().strip()
        if not kw:
            return
        self.table.itemChanged.disconnect(self._on_check_changed)
        for row in self._iter_filter_rows(kw):
            chk = self.table.item(row, 0)
            if chk:
                chk.setCheckState(Qt.CheckState.Unchecked)
        self.table.itemChanged.connect(self._on_check_changed)
        self._update_selection_label()

    def _clear_filter(self):
        """清除筛选文字，显示全部"""
        self.filter_edit.clear()

    def _apply_selections_to_table(self, selections: dict[int, bool]):
        """将 {行号: 是否勾选} 映射应用到表格"""
        self.table.itemChanged.disconnect(self._on_check_changed)
        for row, checked in selections.items():
            chk = self.table.item(row, 0)
            if chk:
                chk.setCheckState(
                    Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
                )
        self.table.itemChanged.connect(self._on_check_changed)
        self._update_selection_label()

    def _get_current_checked(self) -> set[int]:
        """获取当前表格中所有勾选的行号"""
        checked = set()
        for row in range(self.table.rowCount()):
            chk = self.table.item(row, 0)
            if chk and chk.checkState() == Qt.CheckState.Checked:
                checked.add(row)
        return checked

    # ── 右键菜单 & 打开文件 ───────────────────────

    def _on_table_context_menu(self, pos):
        """右键菜单 — 打开文件 / 打开所在文件夹"""
        row = self.table.rowAt(pos.y())
        if row < 0 or row >= len(self.scan_results):
            return
        # 选中当前行
        self.table.selectRow(row)

        menu = QMenu(self)
        open_action = menu.addAction("📄 打开文件")
        open_action.setToolTip("使用默认程序打开此文件")
        folder_action = menu.addAction("📁 打开所在文件夹")
        folder_action.setToolTip("在资源管理器中打开此文件所在目录")

        action = menu.exec(self.table.viewport().mapToGlobal(pos))
        if action == open_action:
            self._open_file(row)
        elif action == folder_action:
            self._open_folder(row)

    def _on_table_double_click(self, index):
        """双击表格行 → 打开文件"""
        row = index.row()
        if row < 0 or row >= len(self.scan_results):
            return
        self._open_file(row)

    def _open_file(self, row: int):
        """使用系统默认程序打开文件"""
        path = self.scan_results[row][0]
        if os.path.exists(path):
            try:
                os.startfile(path)
            except Exception as e:
                QMessageBox.warning(self, "打开失败", f"无法打开文件:\n{path}\n\n{str(e)}")
        else:
            QMessageBox.warning(self, "文件不存在", f"文件可能已被移动或删除:\n{path}")

    def _open_folder(self, row: int):
        """在资源管理器中打开文件所在目录（并选中文件）"""
        path = self.scan_results[row][0]
        if os.path.exists(path):
            try:
                subprocess.Popen(['explorer', '/select,', os.path.normpath(path)])
            except Exception as e:
                QMessageBox.warning(self, "打开失败", f"无法打开文件夹:\n{os.path.dirname(path)}\n\n{str(e)}")
        else:
            QMessageBox.warning(self, "文件不存在", f"文件可能已被移动或删除:\n{path}")

    # ── 重复文件识别 ─────────────────────────────

    def _start_dedup(self):
        if not self.scan_results:
            QMessageBox.warning(self, "提示", "请先扫描文件")
            return

        self.dedup_btn.setEnabled(False)
        self.dedup_btn.setText("⏳  哈希计算中…")
        self.manage_dup_btn.setEnabled(False)
        self.status_bar.showMessage("正在计算文件哈希…")

        self.pause_btn.setVisible(True)
        self.pause_btn.setText("暂停")
        self.cancel_btn.setVisible(True)
        self.progress_bar.setVisible(True)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("准备候选筛选…")

        # 清空之前的状态标记
        for row in range(self.table.rowCount()):
            blank = QTableWidgetItem("")
            blank.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(row, 4, blank)
            for col in range(4):
                cell = self.table.item(row, col)
                if cell:
                    cell.setBackground(QBrush())

        # 传给 HashThread 2-tuple 格式（兼容 dedup.py）
        files_2tuple = [(p, s) for p, s, _ in self.scan_results]
        self.hash_thread = HashThread(files_2tuple, "")
        self.hash_thread.progress.connect(self._on_hash_progress)
        self.hash_thread.current_file.connect(
            lambda name: self.status_bar.showMessage(
                f"哈希计算中 — {name}"))
        self.hash_thread.finished.connect(self._on_hash_finished)
        self.hash_thread.error.connect(self._on_hash_error)
        self.hash_thread.start()

    def _toggle_pause(self):
        """暂停/继续当前操作（哈希计算或拷贝）"""
        if self.hash_thread and self.hash_thread.isRunning():
            if self.hash_thread.is_paused():
                self.hash_thread.resume()
                self.pause_btn.setText("暂停")
                self.status_bar.showMessage("继续哈希计算…")
            else:
                self.hash_thread.pause()
                self.pause_btn.setText("继续")
                self.status_bar.showMessage("哈希计算已暂停")
        elif self.copy_thread and self.copy_thread.isRunning():
            if self.copy_thread.is_paused():
                self.copy_thread.resume()
                self.pause_btn.setText("暂停")
                self.status_bar.showMessage("继续拷贝…")
            else:
                self.copy_thread.pause()
                self.pause_btn.setText("继续")
                self.status_bar.showMessage("拷贝已暂停")

    def _on_hash_progress(self, stage: str, done: int,
                          total: int, overall: int):
        self.progress_bar.setValue(overall)
        self.progress_bar.setFormat(f"{stage}  %p%")
        detail = f"{done}/{total}" if total else "已完成"
        self.status_bar.showMessage(f"{stage}: {detail}")

    def _on_hash_finished(self, dup_indices: set[int], groups: list[dict]):
        self.hash_thread = None
        self.dup_indices = dup_indices
        self.dup_groups = groups

        self.pause_btn.setVisible(False)
        self.progress_bar.setVisible(False)
        self.dedup_btn.setEnabled(True)
        self.dedup_btn.setText("扫描重复文件")
        self.manage_dup_btn.setEnabled(bool(self.dup_groups))

        # 表格标记
        gray = QBrush(QColor(230, 230, 230))
        red_fg = QBrush(Qt.GlobalColor.darkRed)
        for row in range(self.table.rowCount()):
            if row in self.dup_indices:
                item = QTableWidgetItem("重复")
                item.setForeground(red_fg)
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                for col in range(4):
                    cell = self.table.item(row, col)
                    if cell:
                        cell.setBackground(gray)
            else:
                item = QTableWidgetItem("")
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(row, 4, item)

        # 顶部摘要
        dup_count = len(dup_indices)
        group_count = len(groups)
        if dup_count > 0:
            self.dup_summary_label.setText(
                f"（{group_count} 组共 {dup_count} 个重复文件）"
            )
        else:
            self.dup_summary_label.setText("（无重复文件）")
            self.status_bar.showMessage("未发现重复文件")
            return

        self.status_bar.showMessage(
            f"重复文件识别完成，共 {group_count} 组 {dup_count} 个重复文件"
        )

        # 延迟保存缓存
        save_hash_cache()

        # 自动弹出管理对话框
        self._open_dup_dialog()

    def _on_hash_error(self, msg: str):
        self.hash_thread = None
        self.pause_btn.setVisible(False)
        self.progress_bar.setVisible(False)
        self.dedup_btn.setEnabled(True)
        self.dedup_btn.setText("扫描重复文件")
        self.status_bar.showMessage("哈希计算出错")
        QMessageBox.critical(self, "错误", f"哈希计算失败:\n{msg}")

    def _open_dup_dialog(self):
        if not self.dup_groups:
            QMessageBox.information(self, "提示", "没有重复文件需要管理")
            return

        prev_checked = self._get_current_checked()
        source = ""  # 多源目录，显示全路径
        all_count = len(self.scan_results)

        dialog = DuplicateDialog(
            self.dup_groups, source, all_count, prev_checked, self
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            selections = dialog.get_selections()
            self._apply_selections_to_table(selections)

    def _open_multi_dir_dedup(self):
        """打开多目录重复比对二级窗口"""
        self._multi_dedup_window = MultiDirDedupWindow(self)
        self._multi_dedup_window.show()

    def _open_rename_window(self):
        """打开文件重命名独立窗口"""
        self._rename_window = RenameWindow(self)
        self._rename_window.show()

    def _open_diff_window(self):
        """打开文件 Diff 比对独立窗口"""
        self._diff_window = DiffWindow(self)
        self._diff_window.show()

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

    # ── 拷贝 ─────────────────────────────────────

    def _get_files_for_copy(self) -> list:
        """获取实际需要拷贝的文件列表，返回 3-tuple (path, size, src_dir)"""
        all_checked = []
        dup_rows = set()
        for row in range(self.table.rowCount()):
            chk = self.table.item(row, 0)
            if chk and chk.checkState() == Qt.CheckState.Checked:
                all_checked.append(row)
                status_item = self.table.item(row, 4)
                if status_item and status_item.text() == "重复":
                    dup_rows.add(row)

        if self.dedup_mode.currentIndex() == 0:
            # 全部拷贝：所有勾选的文件
            return [self.scan_results[r] for r in all_checked]
        else:
            # 只拷贝一份：跳过重复文件
            return [self.scan_results[r] for r in all_checked if r not in dup_rows]

    @staticmethod
    def _validate_copy_plan(files: list, dest_dir: str) -> Optional[str]:
        """在创建目录和启动 worker 前验证所有目标路径。"""
        dest_abs = os.path.abspath(dest_dir)

        # 目标位于源目录内会让下次扫描把上次输出再当成输入。
        for _, _, src_dir in files:
            src_abs = os.path.abspath(src_dir)
            try:
                if os.path.commonpath([src_abs, dest_abs]) == src_abs:
                    return (f"目标目录不能位于源目录内:\n"
                            f"源: {src_abs}\n目标: {dest_abs}")
            except ValueError:
                pass  # 不同盘符不存在包含关系

        targets: dict[str, tuple[str, str]] = {}
        collisions: list[tuple[str, str, str]] = []
        for entry in files:
            src_path, dest_path, _, _ = CopyThread.resolve_file_entry(
                entry, dest_dir)
            src_key = os.path.normcase(os.path.abspath(src_path))
            dest_key = os.path.normcase(os.path.abspath(dest_path))

            if src_key == dest_key:
                return (f"拷贝目标与源文件相同:\n"
                        f"{src_path}")

            previous = targets.get(dest_key)
            if previous:
                collisions.append((previous[1], src_path, dest_path))
            else:
                targets[dest_key] = (src_key, src_path)

        if collisions:
            details = []
            for first, second, target in collisions[:5]:
                details.append(
                    f"目标: {target}\n  源 1: {first}\n  源 2: {second}")
            extra = (f"\n…另有 {len(collisions) - 5} 组冲突"
                     if len(collisions) > 5 else "")
            return ("多个源文件会写入同一目标路径，"
                    "已阻止并发拷贝:\n\n"
                    + "\n\n".join(details) + extra)

        return None

    def _start_copy(self):
        dest = self.dest_edit.text().strip()
        if not dest:
            QMessageBox.warning(self, "提示", "请先选择目标目录")
            return

        files = self._get_files_for_copy()
        if not files:
            QMessageBox.warning(self, "提示", "没有选中任何文件")
            return

        plan_error = self._validate_copy_plan(files, dest)
        if plan_error:
            QMessageBox.critical(self, "拷贝路径冲突", plan_error)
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

        # 构建 path→row 映射（供 worker 线程更新表格状态列）
        self._copy_path_to_row = {
            path: row for row, (path, _, _) in enumerate(self.scan_results)
        }
        # 清空状态列（覆盖之前的"重复"标记）
        for row in range(self.table.rowCount()):
            blank = QTableWidgetItem("")
            blank.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(row, 4, blank)

        self._set_copy_ui_state(True)
        self.copy_thread = CopyThread(files, dest,
                                      path_to_row=self._copy_path_to_row)
        self.copy_thread.progress.connect(self._on_copy_progress)
        self.copy_thread.current_file.connect(self._on_copy_current_file)
        self.copy_thread.speed_update.connect(self._on_speed_update)
        self.copy_thread.file_status.connect(self._on_copy_file_status)
        self.copy_thread.finished.connect(self._on_copy_finished)
        self.copy_thread.start()

    def _set_copy_ui_state(self, copying: bool):
        # 禁止修改拷贝参数的操作
        self.copy_btn.setEnabled(not copying)
        self.scan_btn.setEnabled(not copying)
        self.src_list.setEnabled(not copying)
        self.add_dir_btn.setEnabled(not copying)
        self.remove_dir_btn.setEnabled(not copying)
        self.clear_dirs_btn.setEnabled(not copying)
        self.dest_btn.setEnabled(not copying)
        self.min_spin.setEnabled(not copying)
        self.max_spin.setEnabled(not copying)
        self.min_unit.setEnabled(not copying)
        self.max_unit.setEnabled(not copying)
        self.select_all_btn.setEnabled(not copying)
        self.deselect_all_btn.setEnabled(not copying)
        self.dedup_mode.setEnabled(not copying)
        # 独立窗口入口 — 拷贝中仍可打开
        self.multi_dir_btn.setEnabled(True)
        self.rename_btn.setEnabled(True)
        self.diff_btn.setEnabled(True)
        self.dedup_btn.setEnabled(True)
        self.manage_dup_btn.setEnabled(bool(self.dup_groups))
        # 表格 — 拷贝中可滑动查看文件列表和状态
        self.table.setEnabled(True)

        self.progress_bar.setVisible(copying)
        self.pause_btn.setVisible(copying)
        self.cancel_btn.setVisible(copying)
        self.speed_label.setVisible(copying)
        if copying:
            self.progress_bar.setValue(0)
            self.speed_label.setText("")
            self.pause_btn.setText("暂停")

    def _on_copy_progress(self, pct: int):
        try:
            self.progress_bar.setValue(pct)
        except Exception:
            pass  # 独立窗口崩溃不应中断拷贝信号链

    def _on_copy_current_file(self, filename: str):
        try:
            self.status_bar.showMessage(f"最近完成: {filename}")
        except Exception:
            pass

    def _on_copy_file_status(self, row: int, status: str):
        """更新表格状态列 — worker 线程通过信号通知"""
        try:
            if 0 <= row < self.table.rowCount():
                item = QTableWidgetItem(status)
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                if status == "已拷贝":
                    item.setForeground(QBrush(QColor("#2E7D32")))
                elif status == "失败":
                    item.setForeground(QBrush(QColor("#C62828")))
                elif status == "冲突":
                    item.setForeground(QBrush(QColor("#E65100")))
                self.table.setItem(row, 4, item)
        except Exception:
            pass  # 表格被独立窗口异常销毁时静默跳过

    def _on_speed_update(self, rate: str, eta: str, elapsed: str):
        try:
            self.speed_label.setText(f"⚡ {rate}  │  剩余 {eta}  │  已用 {elapsed}")
        except Exception:
            pass

    def _on_copy_finished(self, success: int, fail: int,
                          conflicts: list = None):
        self.copy_thread = None
        try:
            self._set_copy_ui_state(False)
            self.progress_bar.setValue(100)

            # 处理冲突
            if conflicts:
                source = ""  # 多源目录，冲突对话框显示全路径
                dest = self.dest_edit.text().strip()
                dialog = ConflictDialog(conflicts, source, dest, self)
                if dialog.exec() == QDialog.DialogCode.Accepted:
                    files_to_copy = dialog.get_files_to_copy()
                    if files_to_copy:
                        self._set_copy_ui_state(True)
                        self.status_bar.showMessage("正在处理冲突文件…")
                        self.copy_thread = CopyThread(
                            files_to_copy, dest,
                            handle_conflicts=False,
                            path_to_row=getattr(self, '_copy_path_to_row', {}))
                        self.copy_thread.progress.connect(
                            self._on_copy_progress)
                        self.copy_thread.current_file.connect(
                            self._on_copy_current_file)
                        self.copy_thread.speed_update.connect(
                            self._on_speed_update)
                        self.copy_thread.file_status.connect(
                            self._on_copy_file_status)
                        self.copy_thread.finished.connect(
                            self._on_conflict_resolved)
                        self.copy_thread.start()
                        return

            self.status_bar.showMessage("拷贝完成")
            if fail == 0:
                QMessageBox.information(
                    self, "拷贝完成", f"全部成功! 共拷贝 {success} 个文件。"
                )
            else:
                QMessageBox.warning(
                    self, "拷贝完成",
                    f"成功: {success} 个文件\n失败: {fail} 个文件",
                )
        except Exception:
            # 冲突对话框或 UI 操作异常时，确保 UI 状态恢复
            self._set_copy_ui_state(False)
            self.progress_bar.setValue(100)
            self.status_bar.showMessage("拷贝完成（UI 恢复）")

    def _on_conflict_resolved(self, success: int, fail: int,
                              conflicts: list = None):
        """冲突文件拷贝完成的回调"""
        self.copy_thread = None
        try:
            self._set_copy_ui_state(False)
            self.progress_bar.setValue(100)
            self.status_bar.showMessage("拷贝完成")
            QMessageBox.information(
                self, "拷贝完成",
                f"冲突文件处理完毕，成功 {success} 个。")
        except Exception:
            self._set_copy_ui_state(False)
            self.progress_bar.setValue(100)
            self.status_bar.showMessage("拷贝完成（UI 恢复）")

    def _cancel_operation(self):
        if self.scan_thread and self.scan_thread.isRunning():
            self.scan_thread.cancel()
            self.status_bar.showMessage("正在取消扫描…")
        if self.copy_thread and self.copy_thread.isRunning():
            self.copy_thread.cancel()
            self.status_bar.showMessage("正在取消拷贝…")
        if self.hash_thread and self.hash_thread.isRunning():
            self.hash_thread.cancel()
            self.status_bar.showMessage("正在取消哈希计算…")

    def closeEvent(self, event):
        cancel_and_wait_for_threads(
            [self.scan_thread, self.copy_thread, self.hash_thread],
            self.status_bar.showMessage,
        )
        event.accept()


# ═══════════════════════════════════════════════════════
#  入口
# ═══════════════════════════════════════════════════════

def main():
    app = QApplication(sys.argv)
    app.setApplicationName("FileCopyTool")
    app.setOrganizationName("FileCopyTool")
    app.setStyle("Fusion")
    apply_app_theme(app)
    window = FileCopierWindow()
    if "--smoke-test" in sys.argv:
        QTimer.singleShot(0, app.quit)
    else:
        window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
