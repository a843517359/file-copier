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
from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor, as_completed, wait, FIRST_COMPLETED, Future, CancelledError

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

from photo_preview import PHOTO_EXTENSIONS
from task_center import TaskCenter, track, remember_result
from operation_results import completion_text
from utils import SIZE_UNITS, UNIT_TO_BYTES, parse_size, format_size
from recent_dirs import select_directory, select_directories, remember_directory
from app_runtime import cancel_and_wait_for_threads, install_crash_logging
from theme import apply_app_theme, make_header, style_table, icon
from operation_results import describe_file_error, summarize_results, OperationResultsDialog
from copy_preflight import build_copy_plan, CopyPlanDialog, available_space, prepare_copy_plan
from operation_history import record_operation
from transfer_journal import TransferJournal, TRANSFER_KINDS, under_saved_root
from task_guard import reserve_paths, TaskConflictError
from file_identity import FileChangedError, snapshot_file, snapshot_from_stat, same_snapshot, require_snapshot
from disk_utils import StorageAwareHashExecutor, LARGE_FILE_HASH_THRESHOLD

# 尽早安装异常钩子，覆盖后续业务模块的导入和初始化阶段。
install_crash_logging()

from dedup import (DuplicateDialog, HashThread, MultiDirScanThread, MultiDirHashThread,
    DeleteThread, MoveThread, MultiDirDedupWindow,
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
        self.snapshots = {}
        self.failures = []

    def cancel(self):
        self._cancelled = True

    def run(self):
        try:
            with reserve_paths(read_paths=self.source_dirs, owner='复制文件窗口', operation='扫描来源文件夹'):
                self._run_reserved()
        except Exception as error:
            self.error.emit(str(error))

    def _run_reserved(self):
        results = []
        def unreadable(path, error):
            self.failures.append(dict(path=path, target='', size=0, status='未能验证',
                reason='扫描时无法读取，未加入复制清单。请处理后重新扫描。\n' + describe_file_error(error)))

        try:
            for src_dir in self.source_dirs:
                if self._cancelled:
                    return
                def on_error(error):
                    unreadable(error.filename or src_dir, error)
                for root, dirs, files in os.walk(src_dir, onerror=on_error):
                    if self._cancelled:
                        return
                    for f in files:
                        if self._cancelled:
                            return
                        full_path = os.path.join(root, f)
                        try:
                            observed = snapshot_file(full_path)
                            size = observed['size']
                        except (OSError, FileChangedError) as error:
                            unreadable(full_path, error)
                            continue
                        if self.min_bytes <= size <= self.max_bytes:
                            results.append((full_path, size, src_dir))
                            self.snapshots[full_path] = observed
            results.sort(key=lambda x: x[1], reverse=True)
            self.finished.emit(results)
        except PermissionError as e:
            self.error.emit(f"无法打开来源文件夹，请检查访问权限：\n{str(e)}")
        except Exception as e:
            self.error.emit(f"扫描出错:\n{str(e)}")


class CopyThread(QThread):
    """Atomic copies with a terminal outcome for every requested file."""
    BUFFER_SIZE = 16 * 1024 * 1024
    MAX_WORKERS = 4
    SPEED_INTERVAL = 0.5
    progress = pyqtSignal(int)
    current_file = pyqtSignal(str)
    speed_update = pyqtSignal(str, str, str)
    file_status = pyqtSignal(int, str)
    file_result = pyqtSignal(str, str, str, str)
    finished = pyqtSignal(int, int, list)

    def __init__(self, files, dest_dir, handle_conflicts=True, path_to_row=None,
                 overwrite_targets=None, duplicate_groups=None, source_snapshots=None):
        super().__init__()
        self.files = list(files)
        self.dest_dir = dest_dir
        self.handle_conflicts = handle_conflicts
        # None preserves explicit-overwrite callers of the original API.
        self.overwrite_targets = (None if overwrite_targets is None else {
            os.path.normcase(os.path.abspath(path)) for path in overwrite_targets})
        self.duplicate_groups = duplicate_groups or []
        self.source_snapshots = source_snapshots or {}
        self._cancel_event = threading.Event()
        self._verification_executor = None
        self._path_to_row = path_to_row or {}
        self._cancelled = False
        self.cancelled = False
        self._paused = False
        self._pause_cond = threading.Condition()
        self._bytes_written = 0
        self._bytes_conflict = 0
        self._total_bytes = sum(self._entry_size(e) for e in self.files)
        self._lock = threading.Lock()
        self._start_time = 0.0
        self._last_speed_emit = 0.0
        self._paused_at = None
        self._pause_seconds = 0.0
        self.conflicts = []
        self.results = []
        self._result_keys = set()
        self.journal = None
        self.previous_results = ()
        self.previous_copies = {}
        self._copy_groups = {}
        self.restored = False

    def cancel(self):
        self._cancelled = True
        self._cancel_event.set()
        self.cancelled = True
        self.resume()

    def pause(self):
        with self._pause_cond:
            if not self._paused:
                self._paused = True
                self._paused_at = time.monotonic()

    def resume(self):
        with self._pause_cond:
            if self._paused_at is not None:
                self._pause_seconds += time.monotonic() - self._paused_at
            self._paused_at = None
            self._paused = False
            self._pause_cond.notify_all()

    def is_paused(self):
        return self._paused

    @staticmethod
    def _entry_size(entry):
        return entry[1] if isinstance(entry[1], int) else entry[2]

    @staticmethod
    def resolve_file_entry(entry, dest_dir):
        if isinstance(entry[1], int):
            src, size, source_dir = entry
            try:
                relative = os.path.relpath(src, source_dir)
            except ValueError:
                relative = os.path.basename(src)
            prefix = os.path.basename(source_dir) or source_dir.replace(':', '_')
            target = os.path.join(dest_dir, prefix, relative)
            name = os.path.join(prefix, relative)
        else:
            src, target, size = entry
            name = os.path.basename(target)
        return src, target, size, name

    @staticmethod
    def _files_identical(src, dst, cancel_event=None):
        try:
            if os.path.getsize(src) != os.path.getsize(dst):
                return False
            first = compute_file_hash(src, cancel_event=cancel_event)
            second = compute_file_hash(dst, cancel_event=cancel_event)
            return bool(first and second and first == second)
        except OSError:
            return False

    def _file_record(self, entry, status='未处理', reason=''):
        src, target, size, _ = self.resolve_file_entry(entry, self.dest_dir)
        record = dict(path=src, target=target, size=size, status=status,
                      reason=reason, entry=entry)
        if src in self.source_snapshots:
            record['source_snapshot'] = self.source_snapshots[src]
        if src in self._copy_groups:
            record['copy_group'] = self._copy_groups[src]
        if src in self.previous_copies:
            record['previous_copy'] = self.previous_copies[src]
        return record

    def _record(self, entry, status, reason=''):
        record = self._file_record(entry, status, reason)
        key = src, target = record['path'], record['target']
        with self._lock:
            if key in self._result_keys:
                return
            self._result_keys.add(key)
            self.results.append(record)
        if self.journal:
            self.journal.record(record)
        row = self._path_to_row.get((src, target), self._path_to_row.get(src))
        if row is not None:
            self.file_status.emit(row, {'成功': '已拷贝', '待确认': '冲突'}.get(status, status))
        self.file_result.emit(src, target, status, reason)

    def _wait_if_paused(self):
        with self._pause_cond:
            while self._paused and not self._cancelled:
                self._pause_cond.wait()
        return not self._cancelled

    def _conflict(self, entry, src, target, size):
        self.current_file.emit('核对同名文件: ' + os.path.basename(src))
        same = self._files_identical(src, target, self._cancel_event)
        with self._lock:
            self.conflicts.append((src, target, size, same))
            self._bytes_conflict += size
        self._record(entry, '待确认', '已有内容相同的文件' if same else '目标已有同名文件，需选择处理方式')
        return 'conflict'

    def _copy_file(self, entry):
        src, target, size, name = self.resolve_file_entry(entry, self.dest_dir)
        temporary = None
        guarded = ExitStack() if self.restored else None
        try:
            if not self._wait_if_paused():
                self._record(entry, '未处理', '任务已取消，这个文件还没有复制完成。')
                return None
            target_dir = os.path.dirname(target) or self.dest_dir
            if guarded is not None:
                # A saved directory may have become a junction. Pin every
                # existing ancestor before creating any new folders or files.
                from fill import _pinned_directories, _create_parents
                nearest = target_dir
                while not os.path.lexists(nearest):
                    parent = os.path.dirname(nearest)
                    if parent == nearest:
                        raise FileNotFoundError('原目标磁盘不可用，请重新连接后继续。')
                    nearest = parent
                guarded.enter_context(_pinned_directories([os.path.dirname(src), nearest]))
                if os.path.lexists(target):
                    snapshot_file(target)  # Reject links before conflict comparison.
            initial = snapshot_file(src)
            expected = self.source_snapshots.get(src, initial)
            if initial['size'] != size or not same_snapshot(expected, initial):
                raise FileChangedError('来源文件与确认时不同，请重新扫描并确认。')
            if guarded is None:
                os.makedirs(target_dir, exist_ok=True)
            elif nearest != target_dir:
                guarded.enter_context(_create_parents(self.dest_dir, target_dir))
            if self.handle_conflicts and os.path.exists(target):
                return self._conflict(entry, src, target, size)
            with open(src, 'rb') as input_file, tempfile.NamedTemporaryFile(
                    mode='wb', delete=False, dir=target_dir,
                    prefix='.filecopy-', suffix='.part') as output_file:
                temporary = output_file.name
                copied = 0
                if not same_snapshot(initial, snapshot_from_stat(os.fstat(input_file.fileno()))):
                    raise FileChangedError('打开时发现来源文件已改变，请重新扫描。')
                while True:
                    if not self._wait_if_paused():
                        self._record(entry, '未处理', '任务已取消，未完成的副本已清理，原文件保留。')
                        return None
                    block = input_file.read(self.BUFFER_SIZE)
                    if not block:
                        break
                    copied += output_file.write(block)
                    if copied > size:
                        raise FileChangedError('复制时来源文件增长，请等待写入结束后重新扫描。')
                    self._add_bytes(len(block))
                output_file.flush()
                os.fsync(output_file.fileno())
                if (copied != size or os.fstat(output_file.fileno()).st_size != size
                        or not same_snapshot(initial, snapshot_from_stat(os.fstat(input_file.fileno())))):
                    raise FileChangedError('复制时来源文件发生变化，本次副本未保存，请重新扫描。')
            shutil.copystat(src, temporary)
            require_snapshot(src, initial)
            if self._cancelled:
                self._record(entry, '未处理', '任务已取消，未完成的副本已清理，原文件保留。')
                return None
            if self.handle_conflicts and os.path.exists(target):
                return self._conflict(entry, src, target, size)
            replace = (not self.handle_conflicts and (self.overwrite_targets is None or
                       os.path.normcase(os.path.abspath(target)) in self.overwrite_targets))
            if replace:
                os.replace(temporary, target)
            else:
                try:
                    self._commit_without_overwrite(temporary, target)
                except FileExistsError:
                    if self.handle_conflicts:
                        return self._conflict(entry, src, target, size)
                    raise FileExistsError('另存位置已出现同名文件，本项未覆盖。请重试并重新选择处理方式：' + target)
            temporary = None
            self._record(entry, '成功')
            return name
        except Exception as error:
            self._record(entry, '失败', describe_file_error(error))
            return None
        finally:
            if temporary:
                try:
                    os.remove(temporary)
                except OSError:
                    pass
            if guarded is not None:
                guarded.close()

    @staticmethod
    def _commit_without_overwrite(temporary, target):
        if os.name == 'nt':
            os.rename(temporary, target)
        else:
            os.link(temporary, target)
            os.unlink(temporary)

    def _fresh_hash(self, path):
        if not self._wait_if_paused():
            return '', None
        try:
            if self.restored:
                from fill import _check_chain
                _check_chain(os.path.dirname(path))
            before = snapshot_file(path)
            future = self._verification_executor.submit(
                path, compute_file_hash, path, cancel_event=self._cancel_event)
            while not future.done():
                if self._cancel_event.is_set():
                    future.cancel()
                    return '', None
                wait((future,), timeout=0.1, return_when=FIRST_COMPLETED)
            digest = future.result()
            after = snapshot_file(path)
            return (digest, after) if same_snapshot(before, after) else ('', None)
        except (OSError, ValueError, CancelledError):
            return '', None

    def _copy_batch(self, entries):
        # Reuse a completed copy as the witness. A failed/conflicting copy can
        # never justify omitting another file, and both contents are read fresh.
        witnesses = {}
        previous = self.previous_copies.get(entries[0][0])
        if previous:
            # Treat an old success as a hint only. A missing, inaccessible or
            # changed candidate must not prevent a fresh copy.
            digest, _ = self._fresh_hash(previous)
            if digest:
                witnesses[digest] = previous
        for entry in entries:
            src, target, _, _ = self.resolve_file_entry(entry, self.dest_dir)
            digest, observed = self._fresh_hash(src) if witnesses else ('', None)
            witness = witnesses.get(digest) if digest else None
            if witness:
                witness_digest, _ = self._fresh_hash(witness)
                try:
                    unchanged = (same_snapshot(observed, snapshot_file(src))
                                 and same_snapshot(self.source_snapshots.get(src, observed), observed)
                                 and observed['size'] == self._entry_size(entry))
                except (OSError, ValueError):
                    unchanged = False
                if (witness_digest == digest and unchanged and self._wait_if_paused()):
                    self._record(entry, '跳过', '已重新检查内容，与已成功复制的文件相同：' + witness)
                    continue
            name = self._copy_file(entry)
            if name and name != 'conflict':
                self.current_file.emit(name)
                if len(entries) > 1:
                    copied_digest, _ = self._fresh_hash(target)
                    if copied_digest:
                        witnesses[copied_digest] = target

    def _copy_batches(self):
        positions = {}
        for index, entry in enumerate(self.files):
            positions.setdefault(entry[0], []).append(index)
        assigned, batches = set(), []
        for paths in self.duplicate_groups:
            indexes = sorted(index for path in dict.fromkeys(paths)
                             for index in positions.get(path, ()) if index not in assigned)
            if len(indexes) > 1:
                batches.append([self.files[index] for index in indexes])
                assigned.update(indexes)
        batches.extend([[entry] for index, entry in enumerate(self.files) if index not in assigned])
        return batches

    def _add_bytes(self, count):
        with self._lock:
            self._bytes_written += count
            now = time.monotonic()
            emit = now - self._last_speed_emit >= self.SPEED_INTERVAL
            if emit:
                self._last_speed_emit = now
            done = self._bytes_written + self._bytes_conflict
        if emit:
            self._emit_speed(now)
            self.progress.emit(min(int(done / self._total_bytes * 100), 99)
                               if self._total_bytes else 0)

    def _emit_speed(self, now):
        elapsed = now - self._start_time - self._pause_seconds
        if elapsed < 0.01:
            return
        rate = self._bytes_written / elapsed
        remaining = max(self._total_bytes - self._bytes_written - self._bytes_conflict, 0)
        def duration(seconds):
            if seconds < 60:
                return f'{seconds:.0f} 秒'
            if seconds < 3600:
                return f'{seconds / 60:.0f} 分'
            return f'{seconds / 3600:.1f} 小时'
        self.speed_update.emit(format_size(int(rate)) + '/s',
                               duration(remaining / rate) if rate > 0 else '—', duration(elapsed))

    def run(self):
        try:
            sources = []
            targets = [self.dest_dir]
            for entry in self.files:
                source, target, _, _ = self.resolve_file_entry(entry, self.dest_dir)
                sources.append(os.path.dirname(source))
                sources.append(source)
                targets.append(os.path.dirname(target))
            with reserve_paths(read_paths=sources, write_paths=targets, owner='复制文件窗口', operation='复制文件'):
                if self.journal:
                    self._copy_groups = {path: group for group, paths in enumerate(self.duplicate_groups)
                                         for path in paths}
                    self.journal.begin((self._file_record(entry) for entry in self.files),
                                       self.previous_results)
                self._run_reserved()
        except Exception as error:
            for entry in self.files:
                self._record(entry, '未处理' if self._cancelled else '失败', str(error))
            self.cancelled = self._cancelled
            self.finished.emit(0, sum(row['status'] == '失败' for row in self.results), [])

    def _run_reserved(self):
        self._start_time = time.monotonic()
        cursor = 0
        batches = self._copy_batches()
        try:
            if self.duplicate_groups:
                paths = [path for entry in self.files
                         for path in self.resolve_file_entry(entry, self.dest_dir)[:2]]
                large_paths = []
                for entry in self.files:
                    source, target, size, _ = self.resolve_file_entry(entry, self.dest_dir)
                    try:
                        size = max(size, os.path.getsize(source))
                    except OSError:
                        pass
                    if size >= LARGE_FILE_HASH_THRESHOLD:
                        large_paths.extend((source, target))
                self._verification_executor = StorageAwareHashExecutor(paths, large_paths)
            with ThreadPoolExecutor(max_workers=self.MAX_WORKERS) as pool:
                pending = {}
                while pending or (cursor < len(batches) and not self._cancelled):
                    while (not self._cancelled and cursor < len(batches)
                           and len(pending) < self.MAX_WORKERS * 2):
                        batch = batches[cursor]
                        cursor += 1
                        pending[pool.submit(self._copy_batch, batch)] = batch
                    if not pending:
                        break
                    completed, _ = wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
                    for future in completed:
                        batch = pending.pop(future)
                        try:
                            future.result()
                        except Exception as error:
                            for entry in batch:
                                self._record(entry, '失败', describe_file_error(error))
                    if completed:
                        with self._lock:
                            finished_count = len(self.results)
                        self.progress.emit(min(int(finished_count / len(self.files) * 100), 99)
                                           if self.files else 0)
        except Exception as error:
            for entry in self.files:
                self._record(entry, '失败', describe_file_error(error))
        finally:
            if self._verification_executor:
                self._verification_executor.shutdown(wait=True, cancel_futures=True)
        for entry in self.files:
            self._record(entry, '未处理', '用户取消，尚未执行' if self._cancelled else '未执行完成')
        self.cancelled = self._cancelled
        self._emit_speed(time.monotonic())
        if not self.cancelled:
            self.progress.emit(100)
        success = sum(row['status'] == '成功' for row in self.results)
        failed = sum(row['status'] == '失败' for row in self.results)
        self.finished.emit(success, failed, self.conflicts)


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

        self.setWindowTitle("FileFlow · 处理同名文件")
        self.setMinimumSize(880, 560)
        self.resize(1000, 740)
        self._build_ui()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.addWidget(make_header(
            "复制前确认", f"保存位置已有 {len(self.conflicts):,} 个同名文件",
            "跳过会保留原文件，覆盖会替换原文件。选择「另存一份」会为新文件加上序号。"))

        # 分割冲突
        same_files = [(i, c) for i, c in enumerate(self.conflicts) if c[3]]
        diff_files = [(i, c) for i, c in enumerate(self.conflicts) if not c[3]]

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll_content = QWidget()
        groups_layout = QVBoxLayout(scroll_content)
        groups_layout.setContentsMargins(0, 0, 0, 0)
        groups_layout.setSpacing(8)

        if same_files:
            groups_layout.addWidget(
                self._build_group("内容相同的文件", same_files,
                                  "#DAEDE5", self.ACTION_SKIP))
        if diff_files:
            groups_layout.addWidget(
                self._build_group("内容不同或未能确认的文件", diff_files,
                                  "#F1DCD4", self.ACTION_RENAME))
        groups_layout.addStretch()
        scroll.setWidget(scroll_content)
        layout.addWidget(scroll, stretch=1)

        # 底部
        bottom = QHBoxLayout()
        hint = QLabel("默认跳过内容相同的文件，其他文件另存一份。")
        hint.setObjectName("muted")
        bottom.addWidget(hint)
        bottom.addStretch()
        cancel_btn = QPushButton("全部跳过")
        cancel_btn.setFixedWidth(100)
        cancel_btn.setToolTip("这些同名文件都不再复制，目标中的文件保持不变")
        bottom.addWidget(cancel_btn)
        apply_btn = QPushButton("确认处理方式")
        apply_btn.setMinimumWidth(140)
        apply_btn.setIcon(icon("check", "#FFFFFF", 16))
        apply_btn.setProperty("role", "primary")
        bottom.addWidget(apply_btn)
        layout.addLayout(bottom)

        cancel_btn.clicked.connect(self.reject)
        apply_btn.clicked.connect(self.accept)

    def _build_group(self, title: str,
                     items: list[tuple[int, tuple]],
                     color: str, default_action: int) -> QGroupBox:
        gb = QGroupBox(f"{title} ({len(items)} 个)")
        gb.setStyleSheet(
            f"QGroupBox {{ background-color: #FFFFFF; border-color: {color}; padding: 12px 11px 10px; }}")
        gl = QVBoxLayout(gb)
        gl.setContentsMargins(4, 5, 4, 4)
        gl.setSpacing(8)

        # 组内批量按钮
        bulk = QHBoxLayout()
        bulk.setSpacing(7)
        bulk.addWidget(QLabel("批量设置本组"))
        for label, action in [("全部跳过", self.ACTION_SKIP),
                               ("全部覆盖", self.ACTION_REPLACE),
                               ("全部另存", self.ACTION_RENAME)]:
            btn = QPushButton(label)
            if action == self.ACTION_REPLACE:
                btn.setProperty('role', 'danger')
            btn.setMinimumHeight(20)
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
            ["文件名", "大小", "处理方式", "来源位置"])
        tbl.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows)
        tbl.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers)
        tbl.horizontalHeader().setStretchLastSection(True)
        tbl.setColumnWidth(0, 200)
        tbl.setColumnWidth(1, 90)
        tbl.setColumnWidth(2, 210)
        tbl.setAlternatingRowColors(True)
        tbl.verticalHeader().setVisible(False)
        style_table(tbl)
        tbl.setWordWrap(False)
        tbl.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        tbl.verticalHeader().setDefaultSectionSize(44)
        tbl.setMinimumHeight(min(len(items), 5) * 44 + 44)

        for row, (orig_idx, (src, dst, size, same)) in enumerate(items):
            tbl.insertRow(row)

            name_item = QTableWidgetItem(os.path.basename(src))
            name_item.setToolTip(f"要复制的文件：{src}\n保存位置已有的文件：{dst}")
            tbl.setItem(row, 0, name_item)

            size_item = QTableWidgetItem(format_size(size))
            size_item.setTextAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            tbl.setItem(row, 1, size_item)

            combo = QComboBox()
            combo.addItems(["跳过，保留目标文件", "覆盖目标文件", "另存一份（加序号）"])
            combo.setToolTip('覆盖会替换目标中的原文件内容；另存一份会保留两份文件。')
            combo.setCurrentIndex(default_action)
            tbl.setCellWidget(row, 2, combo)
            # 确保 _combos 与 conflicts 原始索引对应
            while len(self._combos) <= orig_idx:
                self._combos.append(None)
            self._combos[orig_idx] = combo

            try:
                display_path = os.path.relpath(src, self.source_dir) if self.source_dir else src
            except ValueError:
                display_path = src
            src_item = QTableWidgetItem(display_path)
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
        self.setWindowTitle("FileFlow · 文件管理工作台")
        self.setMinimumSize(1120, 760)
        self.resize(1320, 900)

        # 状态变量
        self.scan_results: list[tuple[str, int, str]] = []
        self._scan_snapshots = {}
        self._scan_failures = []
        self._approved_snapshots = {}
        self.prepare_thread = None
        self.scan_thread: Optional[ScanThread] = None
        self.copy_thread: Optional[CopyThread] = None
        self.hash_thread: Optional[HashThread] = None
        self.dup_indices: set[int] = set()
        self.dup_groups: list[dict] = []

        self._last_copy_report = []
        self._copy_records = {}
        self._last_copy_dest = ''
        self._copy_cancelled = False
        self._copy_row_aliases = {}
        self._dedup_verified = False
        self._scan_attempted = False
        self._filter_pending = False
        self._copy_history_parent_id = None
        self._last_copy_history_id = None
        self._remaining_history_id = None
        self._remaining_histories = {}
        self._copy_attempt_keys = set()
        self._copy_started_at = None
        self._copy_history_source_dirs = []
        self._copy_history_saved = False
        self._current_history_payload = None
        self._pending_copy_histories = []
        self._copy_journal = None
        self._deferred_journals = {}
        self._history_retry_targets = {}
        self._history_retry_destination = ''
        self._build_ui()
        self._connect_signals()
        self._filter_view()
        track(self, '复制文件')
        self.task_center = TaskCenter(self)
        self.workspace_stack.addWidget(self.task_center)
        self.tasks_btn.clicked.connect(lambda: self._show_workspace('tasks'))
        self._cancel_poll = QTimer(self)
        self._cancel_poll.setInterval(100)
        self._cancel_poll.timeout.connect(self._poll_cancelled_background)

    # ── 构建 UI ───────────────────────────────────

    def _build_ui(self):
        from main_ui import build_main
        build_main(self)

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
        self.table.source.selection_changed.connect(self._on_check_changed)
        self.filter_only_btn.clicked.connect(self._select_only_filtered)
        self.rename_btn.clicked.connect(self._open_rename_window)
        self.diff_btn.clicked.connect(self._open_diff_window)
        self.copy_nav_btn.clicked.connect(lambda: self._show_workspace('copy'))
        self.history_btn.clicked.connect(self._open_history_window)
        self.src_list.directories_dropped.connect(self._drop_source_dirs)
        self.src_list.drop_rejected.connect(self._show_drop_message)
        self.dest_edit.directory_dropped.connect(self._drop_dest_dir)
        self.dest_edit.drop_rejected.connect(self._show_drop_message)
        self.dest_edit.textChanged.connect(self._on_destination_changed)
        self.src_list.model().rowsMoved.connect(self._source_order_changed)
        # 文件名过滤
        self.filter_edit.returnPressed.connect(self._filter_view)
        self.filter_select_btn.clicked.connect(self._apply_filter_select)
        self.filter_exclude_btn.clicked.connect(self._apply_filter_exclude)
        self.filter_clear_btn.clicked.connect(self._clear_filter)
        self.filter_edit.textChanged.connect(self._filter_view)
        self.type_filter_combo.currentIndexChanged.connect(self._filter_view)
        self.view_filter_combo.currentIndexChanged.connect(self._filter_view)
        self.dedup_mode.currentIndexChanged.connect(self._update_selection_label)
        self.results_btn.clicked.connect(self._show_copy_results)
        self.scan_issues_btn.clicked.connect(self._show_scan_failures)
        self.retry_history_btn.clicked.connect(self._retry_copy_histories)
        self.retry_failed_btn.clicked.connect(lambda: self._retry_failed_copy())

    def _duplicate_rows(self):
        rows = set(self.dup_indices)
        for group in self.dup_groups:
            rows.update(entry[0] for entry in group['files'])
        return rows

    def _filter_view(self, *_):
        keyword = self.filter_edit.text().strip().casefold()
        category = self.type_filter_combo.currentIndex()
        view = self.view_filter_combo.currentIndex()
        groups = [set(),
                  PHOTO_EXTENSIONS,
                  {'.mp4', '.mov', '.mkv', '.avi', '.wmv', '.webm', '.m4v', '.mpeg'},
                  {'.mp3', '.flac', '.wav', '.aac', '.ogg', '.m4a', '.wma'},
                  {'.txt', '.pdf', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx', '.csv', '.md', '.rtf', '.odt'}]
        known = set().union(*groups)
        duplicate_rows = self._duplicate_rows() if view == 2 else set()
        model = self.table.source
        hidden = set()
        if keyword or category or view:
            for row, (path, _, _) in enumerate(model.rows):
                if (view == 1 and row not in model.checked or view == 2 and row not in duplicate_rows
                        or view == 3 and model.label(row) != '失败'):
                    hidden.add(row)
                    continue
                if keyword and keyword not in os.path.basename(path).casefold():
                    hidden.add(row)
                    continue
                if category:
                    ext = os.path.splitext(path)[1].casefold()
                    if (ext in known if category == 5 else ext not in groups[category]):
                        hidden.add(row)
        self.table.show_matches(hidden)
        total = self.table.rowCount()
        visible = total - len(hidden)
        n_hidden = len(hidden.intersection(model.checked))
        note = f' · 隐藏的已选文件 {n_hidden:,} 个' if n_hidden else ''
        summary = f'显示 {visible:,} / {total:,}{note}' if total and hidden else ''
        self.filter_summary_label.setText(summary)
        self.filter_summary_label.setVisible(bool(summary))
        self.filter_summary_label.setToolTip(summary)
        self.filter_summary_label.setStyleSheet('color: #985512;' if n_hidden else '')
        self.steps.set_stage(2 if total else 1 if self.src_list.count() else 0)
        self.manage_dup_btn.setVisible(bool(self.dup_groups))
        for button in (self.filter_only_btn, self.filter_select_btn, self.filter_exclude_btn):
            button.setEnabled(bool(visible) and not model.locked)
        for button in (self.select_all_btn, self.deselect_all_btn):
            button.setEnabled(bool(total) and not model.locked)
        force_empty = total > 0 and visible == 0
        self.table.setProperty('emptyStateForceVisible', force_empty)
        if force_empty:
            title, hint = '没有符合当前筛选的文件', '清除关键词或切换文件类型、显示范围后重试。'
        elif total == 0 and self._scan_attempted:
            title, hint = '没有找到符合条件的文件', '请检查来源文件夹和大小范围，再点击「扫描文件」。'
        else:
            title, hint = ('等待扫描', '点击「扫描文件」查看可复制的文件。') if self.src_list.count() else (
                '还没有文件', '添加来源文件夹后，点击「扫描文件」查看文件列表。')
        self.table.setProperty('emptyStateTitle', title)
        self.table.setProperty('emptyStateHint', hint)
        self.table_empty_state.refresh()

    def _schedule_filter_view(self):
        if self._filter_pending:
            return
        self._filter_pending = True
        QTimer.singleShot(0, self._flush_filter_view)

    def _flush_filter_view(self):
        self._filter_pending = False
        self._filter_view()

    def _select_only_filtered(self):
        self.table.source.replace_checked(set(range(self.table.rowCount())) - self.table.hidden_rows)

    def _set_visible_check(self, state):
        selected = self.table.source.checked
        hidden = self.table.hidden_rows
        if state == Qt.CheckState.Checked:
            selected = selected | (set(range(self.table.rowCount())) - hidden)
        else:
            selected = selected & hidden
        self.table.source.replace_checked(selected)

    def _update_copy_plan(self):
        if self.steps.current == 3:
            self.steps.set_stage(2)
        files = self._get_files_for_copy()
        total = sum(CopyThread._entry_size(entry) for entry in files)
        verifying = self.dedup_mode.currentIndex() == 1 and bool(self.dup_groups)
        self.copy_plan_label.setVisible(self.dedup_mode.currentIndex() == 1)
        self.copy_plan_label.setText(
            f'最多复制 {len(files)} 个文件 · {format_size(total)} · 执行时重新检查内容，重复文件只复制一份'
            if verifying else '未识别到重复组，将复制所有勾选文件。可先点击「查找重复」。')
        destination = self.dest_edit.text().strip()
        if files and destination:
            target = CopyThread.resolve_file_entry(files[0], destination)[1]
            self.copy_path_label.setText('保存位置示例：' + self.copy_path_label.fontMetrics().elidedText(
                target, Qt.TextElideMode.ElideMiddle, max(300, self.copy_path_label.width() - 80)))
            self.copy_path_label.setToolTip(target)
        else:
            self.copy_path_label.setText('请先选择保存位置' if files else '确认前会检查保存路径和可用空间')
            self.copy_path_label.setToolTip('')

    def _confirm_copy_plan(self, files, destination, skipped=0, handle_conflicts=True):
        if getattr(self, '_closing', False):
            return False
        visibility = {}
        for row, entry in enumerate(self.scan_results):
            visibility[entry[0]] = visibility.get(entry[0], False) or not self.table.isRowHidden(row)
        hidden = sum(entry[0] in visibility and not visibility[entry[0]] for entry in files)
        plan = prepare_copy_plan(self, self._validate_copy_plan, files, destination,
                                 CopyThread.resolve_file_entry, skipped, handle_conflicts, hidden,
                                 self._scan_snapshots if handle_conflicts else self._approved_snapshots)
        if plan is None:
            return False
        plan['scan_failure_count'] = len(self._scan_failures)
        plan['verify_duplicates'] = handle_conflicts and (
            getattr(self, '_check_resumed_duplicates', False)
            or (self.dedup_mode.currentIndex() == 1 and bool(self.dup_groups)))
        dialog = CopyPlanDialog(plan, self)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        if getattr(self, '_closing', False):
            return False
        confirmed = accepted and dialog.confirm_button.isEnabled() and not self._directories_busy()
        dialog.deleteLater()
        if confirmed:
            self._approved_snapshots = plan['snapshots']
            self._approved_keys = (files, destination, plan['keys'])
            return True
        return False

    def _begin_copy(self, files, destination, handle_conflicts=True,
                    overwrite_targets=None, duplicate_groups=None, previous_copies=None):
        if getattr(self, '_closing', False) or self._directories_busy():
            return
        self._last_copy_dest = destination
        self._active_copy_files = list(files)
        approved = getattr(self, '_approved_keys', None)
        self._approved_keys = None
        keys = (approved[2] if approved and approved[0] is files and approved[1] == destination else
                [CopyThread.resolve_file_entry(entry, destination)[:2] for entry in files])
        self._copy_attempt_keys.update(keys)
        self._copy_path_to_row = {}
        planned_rows = {}
        for row, entry in enumerate(self.scan_results):
            planned = getattr(self, '_history_retry_targets', {}).get(row, entry)
            planned_rows[tuple(planned)] = row
            self._copy_path_to_row.setdefault(planned[0], row)
        for key, entry in zip(keys, files):
            row = self._copy_row_aliases.get(key, planned_rows.get(tuple(entry),
                                              self._copy_path_to_row.get(key[0])))
            if row is not None:
                self._copy_path_to_row[key] = row
                self.table.source.status[row] = '等待复制'
                self.table.source.tips.pop(row, None)
        self.table.source.refresh(4)
        self._set_copy_ui_state(True)
        self.status_bar.showMessage(f'正在复制 {len(files)} 个文件…')
        thread = CopyThread(files, destination, handle_conflicts=handle_conflicts,
                            path_to_row=self._copy_path_to_row,
                            overwrite_targets=overwrite_targets, duplicate_groups=duplicate_groups,
                            source_snapshots=self._approved_snapshots or self._scan_snapshots)
        if handle_conflicts or not getattr(self, '_copy_journal', None):
            self._copy_journal = TransferJournal('文件拷贝',
                source_dirs=self._copy_history_source_dirs, target_dir=destination,
                parent_id=self._copy_history_parent_id, started_at=self._copy_started_at)
        thread.journal = self._copy_journal
        thread.restored = bool(self._history_retry_targets)
        thread.previous_copies = previous_copies or {}
        thread.previous_results = [row for key, row in self._copy_records.items()
                                   if key in self._copy_attempt_keys and row['status'] != '待确认']
        self.copy_thread = thread
        thread.progress.connect(self._on_copy_progress)
        thread.current_file.connect(self._on_copy_current_file)
        thread.speed_update.connect(self._on_speed_update)
        thread.file_status.connect(self._on_copy_file_status)
        thread.file_result.connect(self._on_copy_file_result)
        thread.finished.connect(lambda success, fail, conflicts, worker=thread:
                                self._on_copy_finished(success, fail, conflicts, worker))
        thread.start()

    def _on_copy_file_result(self, path, target, status, reason):
        row = self._copy_path_to_row.get((path, target), self._copy_path_to_row.get(path))
        if row is not None:
            item = self.table.item(row, 4)
            if item:
                item.setToolTip(reason or target)

    def _finish_copy_report(self):
        self._last_copy_report = list(self._copy_records.values())
        attempt_keys = getattr(self, '_copy_attempt_keys', set())
        attempt = [row for row in self._last_copy_report
                   if (row['path'], row['target']) in attempt_keys]
        if attempt and not self._copy_history_saved and self._current_history_payload is None:
            # A failed-file retry retains earlier unprocessed rows in this
            # summary, but its own child history only contains retried files.
            if not any(row['status'] == '未处理' and (row['path'], row['target']) not in attempt_keys
                       for row in self._last_copy_report):
                self._remaining_histories.clear()
            journal = getattr(self, '_copy_journal', None)
            payload = dict(records=attempt,
                source_dirs=self._copy_history_source_dirs or list(dict.fromkeys(
                    row['entry'][2] for row in attempt
                    if isinstance(row.get('entry'), (list, tuple))
                    and len(row['entry']) > 2 and isinstance(row['entry'][1], int))),
                target_dir=self._last_copy_dest, cancelled=self._copy_cancelled,
                parent_id=self._copy_history_parent_id,
                started_at=self._copy_started_at,
                options=journal.metadata['options'] if journal else {},
                transfer_id=journal.id if journal else None,
            )
            self._last_copy_history_id = record_operation('文件拷贝', **payload)
            if any(row['status'] == '未处理' for row in attempt):
                self._remaining_histories[payload['transfer_id']] = self._last_copy_history_id
            self._copy_history_saved = bool(self._last_copy_history_id)
            if not self._copy_history_saved:
                self._current_history_payload = payload
                self._pending_copy_histories.append(payload)
                if journal:
                    self._deferred_journals[journal.id] = journal
            elif journal:
                journal.close(saved=True)
            self._copy_journal = None
        self._copy_history_parent_id = None
        self._display_copy_summary()
        if not self._copy_cancelled:
            self.progress_bar.setValue(100)
        for record in self._last_copy_report:
            row = self._copy_path_to_row.get((record['path'], record['target']),
                                            self._copy_path_to_row.get(record['path']))
            if row is not None:
                self._on_copy_file_status(row, {'成功': '已拷贝'}.get(record['status'], record['status']))
                item = self.table.item(row, 4)
                if item:
                    item.setToolTip(record.get('reason', '') or record['target'])
        self._set_copy_ui_state(False)
        self._filter_view()
        if (self._last_copy_report and not self._copy_cancelled
                and all(row['status'] == '成功' for row in self._last_copy_report)):
            self.steps.set_stage(3)

    def _display_copy_summary(self):
        self.last_result_strip.show()
        summary = completion_text(self._last_copy_report, self._copy_cancelled)
        pending = len(self._pending_copy_histories)
        self.retry_history_btn.setVisible(bool(pending))
        if pending:
            summary += f' · {pending} 条历史未保存，可重新保存'
        has_failures = any(row['status'] == '失败' for row in self._last_copy_report)
        incomplete = pending or self._copy_cancelled or any(
            row['status'] in ('未能验证', '未处理') for row in self._last_copy_report)
        color = '#B65349' if has_failures else '#926420' if incomplete else '#147D70'
        backdrop = '#FCEDEA' if has_failures else '#FBF3E3' if incomplete else '#E6F5F0'
        self.result_summary_label.setStyleSheet(
            f'color: {color}; background: {backdrop}; border-radius: 5px; padding: 6px 8px; font-weight: 600;')
        self.result_summary_label.setWordWrap(True)
        self.retry_failed_btn.setVisible(has_failures)
        self.open_dest_btn.setVisible(bool(self._last_copy_dest) and any(
            row['status'] == '成功' for row in self._last_copy_report))
        self.open_dest_btn.setToolTip(self._last_copy_dest)
        unprocessed = sum(row['status'] == '未处理' for row in self._last_copy_report)
        self._remaining_history_id = next((history_id for history_id in
            reversed(self._remaining_histories.values()) if history_id), None)
        self.remaining_btn.setVisible(bool(unprocessed and self._remaining_history_id))
        self.remaining_btn.setText('查看未处理')
        self.remaining_btn.setToolTip('前往操作历史，核对后继续未处理的文件')
        remember_result('复制文件', self._last_copy_history_id, summary, self._last_copy_dest)
        self.result_summary_label.setText(summary)
        self.result_summary_label.setToolTip(summary)
        self.status_bar.showMessage(summary)

    def _retry_copy_histories(self):
        remaining = []
        for payload in self._pending_copy_histories:
            history_id = record_operation('文件拷贝', **payload)
            if history_id:
                if payload.get('transfer_id') in self._remaining_histories:
                    self._remaining_histories[payload['transfer_id']] = history_id
                journal = self._deferred_journals.pop(payload.get('transfer_id'), None)
                if journal:
                    journal.close(saved=True)
            if not history_id:
                remaining.append(payload)
            elif payload is self._current_history_payload:
                self._copy_history_saved = True
                self._last_copy_history_id = history_id
                self._current_history_payload = None
        self._pending_copy_histories = remaining
        self._display_copy_summary()

    def _show_scan_failures(self):
        if self._scan_failures:
            dialog = OperationResultsDialog('未能扫描的文件和文件夹', self._scan_failures, self)
            dialog.exec()
            if not getattr(self, '_closing', False):
                dialog.deleteLater()

    def _show_copy_results(self):
        if self._last_copy_report:
            dialog = OperationResultsDialog('上次复制结果', self._last_copy_report, self,
                                            self._retry_failed_copy, cancelled=self._copy_cancelled,
                                            destination=self._last_copy_dest)
            dialog.exec()
            if not getattr(self, '_closing', False):
                dialog.deleteLater()

    def _retry_failed_copy(self, failed=None):
        if self.copy_thread or self.scan_thread or self.hash_thread:
            return
        failed = failed if failed is not None else [record for record in self._last_copy_report
                                                    if record['status'] == '失败']
        files = [record['entry'] for record in failed if 'entry' in record]
        if not files:
            return
        if not self._confirm_copy_plan(files, self._last_copy_dest):
            return
        self._copy_records = {(row['path'], row['target']): dict(row) for row in self._last_copy_report}
        for row in failed:
            self._copy_records.pop((row['path'], row['target']), None)
        self._copy_cancelled = False
        self._copy_history_parent_id = self._last_copy_history_id
        self._copy_attempt_keys = {(row['path'], row['target']) for row in failed}
        self._copy_started_at = time.time()
        self._copy_history_saved = False
        self._current_history_payload = None
        self._begin_copy(files, self._last_copy_dest)

    def _poll_cancelled_background(self):
        waiting = False
        for attribute in ('scan_thread', 'hash_thread'):
            thread = getattr(self, attribute)
            if thread and getattr(thread, '_cancelled', False):
                if thread.isRunning():
                    waiting = True
                    continue
                setattr(self, attribute, None)
                self.scan_btn.setEnabled(True)
                self.scan_btn.setText('扫描文件')
                self.dedup_btn.setEnabled(True)
                self.dedup_btn.setText('查找重复')
                self.pause_btn.hide()
                self.progress_bar.hide()
                self.cancel_btn.hide()
                if attribute == 'scan_thread':
                    self.result_label.setText('扫描已取消')
                    self.status_bar.showMessage('扫描已取消。请重新扫描后选择要复制的文件。')
                else:
                    self._dedup_verified = False
                    self._show_duplicate_count('已取消检查')
                    self.status_bar.showMessage('任务已取消，尚未比较完成，不能据此判断哪些文件相同。')
                self._update_selection_label()
                self._set_directory_inputs_enabled(True)
        if self.copy_thread:
            waiting = True
        if not waiting:
            self.cancel_btn.setEnabled(True)
            self._cancel_poll.stop()

    # ── 目录选择 ─────────────────────────────────

    def _directories_busy(self):
        return any((self.scan_thread, self.copy_thread, self.hash_thread, self.prepare_thread))

    def _show_drop_message(self, message):
        self.status_bar.showMessage(message, 7000)

    def _drop_source_dirs(self, paths):
        if self._directories_busy():
            self._show_drop_message('任务正在运行，请结束任务后再添加来源文件夹。')
            return
        destination = self.dest_edit.text().strip()
        target_key = os.path.normcase(os.path.realpath(destination)) if destination else ''
        before = self.src_list.count()
        rejected = 0
        for path in paths:
            if target_key and os.path.normcase(os.path.realpath(path)) == target_key:
                rejected += 1
                continue
            self._add_source_path(path)
        added = self.src_list.count() - before
        message = f'已添加 {added} 个来源文件夹，已在列表中的不会重复添加。请点击「扫描文件」继续。'
        if rejected:
            message += f' 有 {rejected} 个与保存位置相同，未添加。'
        self._show_drop_message(message)

    def _drop_dest_dir(self, path):
        if self._directories_busy():
            self._show_drop_message('任务正在运行，请结束任务后再更换保存位置。')
            return
        key = os.path.normcase(os.path.realpath(path))
        if key in {os.path.normcase(os.path.realpath(p)) for p in self._get_source_dirs()}:
            self._show_drop_message('这个文件夹已选作来源，请选择其他保存位置。')
            return
        current = self.dest_edit.text().strip()
        if current and os.path.normcase(os.path.realpath(current)) != key:
            reply = QMessageBox.question(
                self, '更换保存位置？',
                f'当前保存到：{current}\n\n改为保存到：{path}\n\n只更换位置，现有文件不会被移动或删除。是否更换？',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if reply != QMessageBox.StandardButton.Yes:
                return
        self._set_dest_dir(path)
        self._show_drop_message('保存位置已设置，尚未开始复制。')

    def _source_order_changed(self, *_):
        if not self._directories_busy():
            self._invalidate_source_scan()

    def _invalidate_source_scan(self):
        self._history_retry_targets = {}
        self._history_retry_destination = ''
        self.scan_results = []
        self._scan_failures = []
        self._scan_snapshots = {}
        self._approved_snapshots = {}
        self.scan_issues_btn.hide()
        self.dup_indices = set()
        self.dup_groups = []
        self._dedup_verified = False
        self._scan_attempted = False
        self._copy_row_aliases = {}
        self.table.load([])
        self.result_label.setText('扫描结果')
        self._show_duplicate_count('')
        self.manage_dup_btn.setEnabled(False)
        self._update_selection_label()
        self._filter_view()

    def _set_directory_inputs_enabled(self, enabled):
        for name in ('src_list', 'add_dir_btn', 'remove_dir_btn', 'clear_dirs_btn',
                     'dest_edit', 'dest_btn'):
            getattr(self, name).setEnabled(enabled)

    def _add_source_dir(self):
        """添加源目录（支持多选）"""
        paths = select_directories(self, "选择来源文件夹（可多选）")
        for path in paths:
            self._add_source_path(path)

    def _add_source_path(self, path: str):
        """Add one source directory and promote it in the recent list."""
        if self._directories_busy():
            return
        if not os.path.isdir(path):
            return
        path = os.path.normpath(os.path.abspath(path))
        existing = {
            os.path.normcase(os.path.realpath(self._get_source_dir_full(i)))
            for i in range(self.src_list.count())
        }
        remember_directory(path)
        if os.path.normcase(os.path.realpath(path)) in existing:
            return
        label = os.path.basename(path) or path.replace(":", "")
        item = QListWidgetItem(label)
        item.setIcon(icon('folder', '#087F72', 17))
        item.setToolTip(path)
        self.src_list.addItem(item)
        self._invalidate_source_scan()

    def _remove_source_dir(self):
        """移除选中的源目录"""
        if self._directories_busy():
            return
        changed = bool(self.src_list.selectedItems())
        for item in self.src_list.selectedItems():
            self.src_list.takeItem(self.src_list.row(item))
        if changed:
            self._invalidate_source_scan()

    def _clear_all_dirs(self):
        """清空所有源目录"""
        if self._directories_busy():
            return
        self.src_list.clear()
        self._invalidate_source_scan()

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
            self, "选择保存文件夹", self.dest_edit.text().strip())
        if path:
            self._set_dest_dir(path)

    def _set_dest_dir(self, path: str):
        if not os.path.isdir(path):
            return
        path = os.path.normpath(os.path.abspath(path))
        previous = self.dest_edit.text().strip()
        if (getattr(self, '_history_retry_targets', {}) and previous
                and os.path.normcase(os.path.realpath(previous)) != os.path.normcase(os.path.realpath(path))):
            self._history_retry_targets = {}
            self.result_label.setText(f'扫描结果（{len(self.scan_results)} 个文件）')
        remember_directory(path)
        self.dest_edit.setText(path)
        if self.dest_edit.hasFocus():
            self.scan_btn.setFocus()
        self._update_copy_plan()

    def _on_destination_changed(self, path):
        fixed = getattr(self, '_history_retry_destination', '')
        if (getattr(self, '_history_retry_targets', {}) and
                os.path.normcase(os.path.realpath(path)) != os.path.normcase(os.path.realpath(fixed))):
            self._history_retry_targets = {}
            self._history_retry_destination = ''
            self.result_label.setText(f'扫描结果（{len(self.scan_results)} 个文件）')
        self._update_copy_plan()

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
        if self._directories_busy():
            return
        self._history_retry_targets = {}
        source_dirs = self._get_source_dirs()
        if not source_dirs:
            QMessageBox.warning(self, "尚未选择来源", "请先添加至少一个来源文件夹，再扫描文件。")
            return
        for d in source_dirs:
            if not os.path.isdir(d):
                QMessageBox.warning(self, "找不到来源文件夹", f"这个文件夹已不存在或设备未连接，请重新选择：\n{d}")
                return

        parsed = self._parse_filter()
        if parsed is None:
            return
        min_bytes, max_bytes = parsed

        self._scan_attempted = True
        self._scan_snapshots = {}
        self._scan_failures = []
        self._approved_snapshots = {}
        self.scan_issues_btn.hide()
        self.result_label.setText('正在扫描')
        self._copy_row_aliases = {}
        self._dedup_verified = False
        # 重置去重状态
        self.dup_indices = set()
        self.dup_groups = []
        self.manage_dup_btn.setEnabled(False)
        self._show_duplicate_count('')

        self.scan_btn.setEnabled(False)
        self._set_directory_inputs_enabled(False)
        self.scan_btn.setText("扫描中…")
        self.cancel_btn.setEnabled(True)
        self.cancel_btn.show()
        self.copy_btn.setEnabled(False)
        self.table.load([])
        self.scan_results = []
        self._filter_view()
        self._update_selection_label()
        self.copy_btn.setEnabled(False)
        self.status_bar.showMessage("正在扫描文件…")

        self.scan_thread = ScanThread(source_dirs, min_bytes, max_bytes)
        self.scan_thread.finished.connect(self._on_scan_finished)
        self.scan_thread.error.connect(self._on_scan_error)
        self.scan_thread.start()

    def _on_scan_finished(self, results: list):
        worker = self.sender()
        if isinstance(worker, ScanThread) and (worker is not self.scan_thread or worker._cancelled):
            return
        self._scan_snapshots = getattr(self.scan_thread, 'snapshots', {})
        self._scan_failures = getattr(self.scan_thread, 'failures', [])
        if isinstance(worker, ScanThread):
            worker.wait()
        self.scan_thread = None
        self.cancel_btn.hide()
        self._set_directory_inputs_enabled(True)
        self.scan_btn.setEnabled(True)
        self.scan_btn.setText("扫描文件")

        self.scan_results = results
        self._populate_table(results)

        total_count = len(results)
        missing = f' · {len(self._scan_failures)} 项未能扫描' if self._scan_failures else ''
        self.scan_issues_btn.setVisible(bool(self._scan_failures))
        self.result_label.setText(f'扫描结果（{total_count:,}）{missing}')
        self.status_bar.showMessage(
            f'找到 {total_count} 个文件{missing}。请勾选要复制的文件。'
        )
        self._update_selection_label()

    def _on_scan_error(self, msg: str):
        worker = self.sender()
        if isinstance(worker, ScanThread):
            if worker is not self.scan_thread:
                return
            worker.wait()
        self.scan_thread = None
        self.cancel_btn.hide()
        self.result_label.setText('扫描失败')
        self._set_directory_inputs_enabled(True)
        self.scan_btn.setEnabled(True)
        self.scan_btn.setText("扫描文件")
        self.status_bar.showMessage("扫描出错")
        if not getattr(self, '_closing', False):
            QMessageBox.critical(self, "扫描错误", msg)

    # ── 表格填充 ─────────────────────────────────

    def _populate_table(self, results: list):
        self.table.load(results)
        self._filter_view()

    def _on_check_changed(self):
        self._update_selection_label()
        self._filter_view()

    def _update_selection_label(self):
        selected = self._get_current_checked()
        total = sum(self.scan_results[row][1] for row in selected if row < len(self.scan_results))
        self.selection_label.setText(f'已选 {len(selected):,} 个文件  ·  {format_size(total)}')
        self.copy_btn.setText(f'确认复制（{len(selected):,}）' if selected else '确认复制')
        busy = self._directories_busy() or self.table.source.locked
        self.copy_btn.setEnabled(bool(selected) and not busy)
        self._update_copy_plan()

    def _select_all(self):
        self._set_all_check(Qt.CheckState.Checked)

    def _deselect_all(self):
        self._set_all_check(Qt.CheckState.Unchecked)

    def _set_all_check(self, state: Qt.CheckState):
        self.table.source.replace_checked(range(self.table.rowCount()) if state == Qt.CheckState.Checked else ())

    def _apply_filter_select(self):
        self._set_visible_check(Qt.CheckState.Checked)

    def _apply_filter_exclude(self):
        self._set_visible_check(Qt.CheckState.Unchecked)

    def _clear_filter(self):
        widgets = [self.filter_edit, self.type_filter_combo, self.view_filter_combo]
        for widget in widgets:
            widget.blockSignals(True)
        self.filter_edit.clear()
        self.type_filter_combo.setCurrentIndex(0)
        self.view_filter_combo.setCurrentIndex(0)
        for widget in widgets:
            widget.blockSignals(False)
        self._filter_view()

    def _apply_selections_to_table(self, selections: dict[int, bool]):
        checked = self._get_current_checked()
        for row, state in selections.items():
            if 0 <= row < self.table.rowCount():
                (checked.add if state else checked.discard)(row)
        self.table.source.replace_checked(checked)

    def _get_current_checked(self) -> set[int]:
        return self.table.source.checked.copy()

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
        folder_action.setToolTip("在资源管理器中打开这个文件所在的文件夹")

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

    def _show_duplicate_count(self, text):
        self.dup_summary_label.setText(text)
        self.dup_summary_label.setVisible(bool(text))

    def _start_dedup(self):
        if not self.scan_results:
            QMessageBox.warning(self, "提示", "请先扫描文件")
            return

        if self.copy_thread or self.scan_thread or self.hash_thread:
            return
        self.dup_indices = set()
        self.dup_groups = []
        self._dedup_verified = False
        self.copy_btn.setEnabled(False)
        self.scan_btn.setEnabled(False)
        self._set_directory_inputs_enabled(False)

        self.dedup_btn.setEnabled(False)
        self.dedup_btn.setText("比较内容中…")
        self.manage_dup_btn.setEnabled(False)
        self.manage_dup_btn.hide()
        self._show_duplicate_count('')
        self.status_bar.showMessage("正在比较文件内容，查找重复文件…")

        self.pause_btn.setVisible(True)
        self.pause_btn.setText("暂停")
        self.cancel_btn.setVisible(True)
        self.progress_bar.setVisible(True)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("准备候选筛选…")

        self.table.source.mark_duplicates(())

        # 传给 HashThread 2-tuple 格式（兼容 dedup.py）
        files_2tuple = [(p, s) for p, s, _ in self.scan_results]
        self.hash_thread = HashThread(files_2tuple, "", source_roots=[root for _, _, root in self.scan_results])
        self.hash_thread.progress.connect(self._on_hash_progress)
        self.hash_thread.current_file.connect(
            lambda name: self.status_bar.showMessage(
                f"正在比较内容：{name}"))
        self.hash_thread.finished.connect(self._on_hash_finished)
        self.hash_thread.error.connect(self._on_hash_error)
        self.hash_thread.start()

    def _toggle_pause(self):
        """暂停/继续当前操作（哈希计算或拷贝）"""
        if self.hash_thread and self.hash_thread.isRunning():
            if self.hash_thread.is_paused():
                self.hash_thread.resume()
                self.pause_btn.setText("暂停")
                self.status_bar.showMessage("继续比较文件内容…")
            else:
                self.hash_thread.pause()
                self.pause_btn.setText("继续")
                self.status_bar.showMessage("文件内容比较已暂停，点击「继续」恢复。")
        elif self.copy_thread and self.copy_thread.isRunning():
            if self.copy_thread.is_paused():
                self.copy_thread.resume()
                self.pause_btn.setText("暂停")
                self.status_bar.showMessage("继续复制文件…")
            else:
                self.copy_thread.pause()
                self.pause_btn.setText("继续")
                self.status_bar.showMessage("复制已暂停，点击「继续」恢复。")

    def _on_hash_progress(self, stage: str, done: int,
                          total: int, overall: int):
        if isinstance(self.sender(), HashThread) and self.sender() is not self.hash_thread:
            return
        self.progress_bar.setValue(overall)
        self.progress_bar.setFormat(f"{stage}  %p%")
        detail = f"{done}/{total}" if total else "已完成"
        self.status_bar.showMessage(f"{stage}: {detail}")

    def _on_hash_finished(self, dup_indices: set[int], groups: list[dict]):
        worker = self.sender()
        if isinstance(worker, HashThread) and worker is not self.hash_thread:
            return
        if getattr(self.hash_thread, '_cancelled', False):
            self._cancel_poll.start()
            return
        if isinstance(worker, HashThread):
            worker.wait()
        self.hash_thread = None
        self.cancel_btn.hide()
        self._set_directory_inputs_enabled(True)
        self.scan_btn.setEnabled(True)
        self.dup_indices = dup_indices
        self.dup_groups = groups
        self._dedup_verified = True
        self._update_selection_label()
        self._filter_view()

        self.pause_btn.setVisible(False)
        self.progress_bar.setVisible(False)
        self.dedup_btn.setEnabled(True)
        self.dedup_btn.setText("查找重复")
        self.manage_dup_btn.setEnabled(bool(self.dup_groups))

        self.table.source.mark_duplicates(self.dup_indices)

        # 顶部摘要
        dup_count = len(dup_indices)
        group_count = len(groups)
        if dup_count > 0:
            self._show_duplicate_count(
                f"{group_count:,} 组重复 · {dup_count:,} 个文件"
            )
        else:
            self._show_duplicate_count("无重复文件")
            self.status_bar.showMessage("未发现重复文件")
            return

        self.status_bar.showMessage(
            f"重复文件识别完成，共 {group_count} 组 {dup_count} 个重复文件"
        )

        # 自动弹出管理对话框
        self._open_dup_dialog()

    def _on_hash_error(self, msg: str):
        worker = self.sender()
        if isinstance(worker, HashThread) and worker is not self.hash_thread:
            return
        if getattr(self.hash_thread, '_cancelled', False):
            self._cancel_poll.start()
            return
        if isinstance(worker, HashThread):
            worker.wait()
        self.hash_thread = None
        self._set_directory_inputs_enabled(True)
        self.scan_btn.setEnabled(True)
        self.pause_btn.setVisible(False)
        self.progress_bar.setVisible(False)
        self.dedup_btn.setEnabled(True)
        self.dedup_btn.setText("查找重复")
        self.status_bar.showMessage("文件内容比较失败，请查看原因后重试。")
        self.cancel_btn.hide()
        self._update_selection_label()
        QMessageBox.critical(self, "未能完成比较", f"文件内容比较没有完成，请检查下方原因后重试：\n{msg}")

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
        self._show_tool_window(MultiDirDedupWindow(self), '_multi_dedup_window')

    def _open_rename_window(self):
        """打开文件重命名独立窗口"""
        self._show_tool_window(RenameWindow(self), '_rename_window')

    def _show_tool_window(self, window, attribute):
        setattr(self, attribute, window)
        token = id(window)
        def forget():
            if id(getattr(self, attribute, None)) == token:
                setattr(self, attribute, None)
        window.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        window.destroyed.connect(forget)
        window.show()

    def _open_diff_window(self):
        """Keep comparison and its fill actions in one shared workspace."""
        if not getattr(self, '_diff_window', None):
            self._diff_window = DiffWindow(self)
            self._diff_window.setWindowFlags(Qt.WindowType.Widget)
            self._diff_window.setMinimumSize(0, 0)
            self._diff_window.status_bar.hide()
            self.workspace_stack.addWidget(self._diff_window)
            if hasattr(self._diff_window, 'history_requested'):
                self._diff_window.history_requested.connect(self._open_history_window)
            self._diff_window.status_bar.messageChanged.connect(self._diff_status_changed)
        self._show_workspace('diff')

    def _open_fill_window(self):
        # Compatibility for previous callers; there is only one product entry.
        self._open_diff_window()

    def _diff_status_changed(self, message):
        if self.workspace_stack.currentWidget() is getattr(self, '_diff_window', None):
            self.status_bar.showMessage(message)

    def _open_history_window(self, task_id=None):
        from history_window import HistoryWindow
        if not getattr(self, '_history_window', None):
            self._history_window = HistoryWindow(self)
            self._history_window.setWindowFlags(Qt.WindowType.Widget)
            self._history_window.setMinimumSize(0, 0)
            self.workspace_stack.addWidget(self._history_window)
            self._history_window.set_retry_handler(self._retry_history_task)
        self._show_workspace('history')
        if isinstance(task_id, str) and hasattr(self._history_window, 'open_task'):
            self._history_window.open_task(task_id)

    def _show_workspace(self, page):
        if page == 'fill':
            page = 'diff'
        widgets = {'copy': self.copy_workspace,
                   'diff': getattr(self, '_diff_window', None),
                   'tasks': self.task_center,
                   'history': getattr(self, '_history_window', None)}
        widget = widgets.get(page)
        if widget is None:
            return
        self.workspace_stack.setCurrentWidget(widget)
        for key, button, glyph in [('copy', self.copy_nav_btn, 'copy'),
                                   ('diff', self.diff_btn, 'diff'),
                                   ('tasks', self.tasks_btn, 'tasks'),
                                   ('history', self.history_btn, 'history')]:
            active = page == key
            button.setProperty('active', active)
            button.setIcon(icon(glyph, '#D2FFF8' if active else '#B7CDDE', 18))
            button.style().unpolish(button)
            button.style().polish(button)
        if page == 'tasks':
            self.task_center.refresh()
            self.status_bar.showMessage('任务中心 · 可查看本次打开的所有窗口，暂停或取消单个任务。')
        elif page == 'history':
            self._history_window.refresh()
            self.status_bar.showMessage('操作历史 · 记录保存在本机，重试前会重新检查文件。')
        elif page == 'diff':
            self.status_bar.showMessage('比较与补齐 · 先比较两个文件夹，再选择把缺少的文件补到哪一边。已有文件不会覆盖。')
        elif not self._directories_busy():
            self.status_bar.showMessage('复制文件 · 更换来源后请重新扫描，开始前会确认保存位置。')

    def _retry_history_task(self, task, records):
        """Retry a stored attempt through current previews and confirmations."""
        kind = task.get('kind', '')
        resume = bool(task.get('resume_pending'))
        if resume and kind not in TRANSFER_KINDS:
            return
        wanted = '未处理' if resume else '失败'
        selected = [dict(row) for row in records if row.get('status') == wanted]
        if not selected:
            return
        if kind == '目录补齐':
            self._open_diff_window()
            self._diff_window.retry_history(task, selected)
            return
        if kind == '文件拷贝':
            window = FileCopierWindow()
            self._retain_history_retry_window(window)
            window._prepare_history_copy(task, selected)
            return
        failed = selected
        if kind in ('批量重命名', '重命名撤销'):
            window = RenameWindow(self)
            self._retain_history_retry_window(window)
            details = '\n'.join(row['path'] + ' → ' + row.get('target', '') for row in failed)
            dialog = QMessageBox(window)
            dialog.setWindowTitle('重试失败的重命名')
            rule = ('原名称被占用时会保留当前名称，不会覆盖或追加序号。'
                    if kind == '重命名撤销' else '重名目标会自动追加序号。')
            dialog.setText(f'将重试 {len(failed)} 个失败的文件。\n将重新检查当前文件。' + rule)
            dialog.setDetailedText(details)
            dialog.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            dialog.setDefaultButton(QMessageBox.StandardButton.No)
            if dialog.exec() != QMessageBox.StandardButton.Yes:
                return
            window._next_history_parent_id = task.get('id')
            sources = task.get('source_dirs') or []
            if sources:
                window._set_target_dir(sources[0])
            window._retry_rename_results(failed, operation_kind=kind)
            return
        if kind in ('删除', '移动'):
            window = MultiDirDedupWindow(self)
            self._retain_history_retry_window(window)
            window._next_history_parent_id = task.get('id')
            if kind == '删除':
                window._retry_delete_results(failed)
            else:
                window.move_dest_edit.setText(task.get('target_dir', ''))
                window._retry_move_results(failed)
            return
        QMessageBox.information(self, '无法自动重试', '该任务类型可查看明细，请在对应工具中重新检查后执行。')

    def _retain_history_retry_window(self, window):
        if not hasattr(self, '_history_retry_windows'):
            self._history_retry_windows = []
        self._history_retry_windows.append(window)
        token = id(window)
        def forget():
            self._history_retry_windows[:] = [item for item in self._history_retry_windows if id(item) != token]
        window.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        window.destroyed.connect(forget)
        window.show()
        window.raise_()
        window.activateWindow()

    def _prepare_history_copy(self, task, records):
        resume = bool(task.get('resume_pending'))
        sources = task.get('source_dirs') or list(dict.fromkeys(
            os.path.dirname(row['path']) for row in records if row.get('path')))
        for source in sources:
            self._add_source_path(source)
        destination = task.get('target_dir', '')
        if not destination:
            destination = os.path.dirname(records[0].get('target', ''))
        self.dest_edit.setText(destination)
        jobs = []
        groups, previous_copies = {}, {}
        for row in records:
            if resume and row.get('status') != '未处理':
                continue
            if (not under_saved_root(row.get('path'), sources)
                    or not under_saved_root(row.get('target'), [destination])):
                QMessageBox.warning(self, '无法继续此记录',
                    '文件不在原任务的来源或目标文件夹内。请重新选择文件夹并扫描。')
                return
            expected = row.get('source_snapshot')
            if resume and not (isinstance(expected, dict) and all(
                    type(expected.get(key)) is int for key in ('size', 'mtime_ns', 'dev', 'ino'))):
                QMessageBox.warning(self, '无法继续此记录',
                    '这条记录缺少原文件的检查信息，无法确认文件是否已更改。请重新扫描后复制。')
                return
            size = row.get('size', 0)
            if isinstance(expected, dict):
                # The asynchronous preflight and the worker both compare with
                # the original snapshot. Do not replace it with today's file.
                self._scan_snapshots[row['path']] = expected
            else:
                # Legacy failed jobs have no snapshots. Keep the explicit
                # failed-file retry flow, never use it to resume a transfer.
                try:
                    observed = snapshot_file(row['path'])
                    self._scan_snapshots[row['path']] = observed
                    size = observed['size']
                except (OSError, FileChangedError):
                    pass
            jobs.append((row['path'], row['target'], size))
            if resume and type(row.get('copy_group')) is int:
                groups.setdefault(row['copy_group'], []).append(row['path'])
                if under_saved_root(row.get('previous_copy'), [destination]):
                    previous_copies[row['path']] = row['previous_copy']
        if not jobs:
            QMessageBox.warning(self, '无法重试', '历史记录缺少完整的源文件或目标路径。')
            return
        self.scan_results = [(source, size, next((root for root in sources
                              if source.startswith(root + os.sep)), os.path.dirname(source)))
                             for source, target, size in jobs]
        self._history_retry_targets = dict(enumerate(jobs))
        self._history_retry_destination = destination
        self._populate_table(self.scan_results)
        label = '继续上次未处理的文件' if resume else '历史任务失败项'
        self.result_label.setText(f'{label}（{len(jobs)} 个文件）')
        self._update_selection_label()
        self._check_resumed_duplicates = bool(groups)
        try:
            if not self._confirm_copy_plan(jobs, destination):
                return
        finally:
            self._check_resumed_duplicates = False
        self._copy_records = {}
        self._copy_cancelled = False
        self._copy_history_parent_id = task.get('id')
        self._copy_attempt_keys = set()
        self._copy_started_at = time.time()
        self._copy_history_source_dirs = list(sources)
        self._copy_history_saved = False
        self._current_history_payload = None
        self._begin_copy(jobs, destination, duplicate_groups=list(groups.values()),
                         previous_copies=previous_copies)

    # ── 拷贝 ─────────────────────────────────────

    def _get_files_for_copy(self):
        checked = self._get_current_checked()
        targets = getattr(self, '_history_retry_targets', {})
        return [targets.get(row, entry) for row, entry in enumerate(self.scan_results)
                if row in checked]

    def _copy_duplicate_groups(self):
        if self.dedup_mode.currentIndex() != 1:
            return []
        return [[self.scan_results[member[0]][0] for member in group['files']
                 if 0 <= member[0] < len(self.scan_results)] for group in self.dup_groups]

    @staticmethod
    def _validate_copy_plan(files: list, dest_dir: str, cancelled=None) -> Optional[str]:
        """在创建目录和启动 worker 前验证所有目标路径。"""
        dest_abs = os.path.abspath(dest_dir)

        # 目标位于源目录内会让下次扫描把上次输出再当成输入。
        visited = set()
        for entry in files:
            if cancelled and cancelled():
                return None
            if not isinstance(entry[1], int) or entry[2] in visited:
                continue
            src_dir = entry[2]
            visited.add(src_dir)
            src_abs = os.path.abspath(src_dir)
            try:
                if os.path.commonpath([src_abs, dest_abs]) == src_abs:
                    return (f"保存文件夹不能放在来源文件夹里面，请选择其他位置，以免下次扫描重复包含已复制的文件。\n"
                            f"来源：{src_abs}\n保存到：{dest_abs}")
            except ValueError:
                pass  # 不同盘符不存在包含关系

        targets: dict[str, tuple[str, str]] = {}
        collisions: list[tuple[str, str, str]] = []
        for entry in files:
            if cancelled and cancelled():
                return None
            src_path, dest_path, _, _ = CopyThread.resolve_file_entry(
                entry, dest_dir)
            src_key = os.path.normcase(os.path.abspath(src_path))
            dest_key = os.path.normcase(os.path.abspath(dest_path))

            if src_key == dest_key:
                return (f"复制前后的文件位置相同，请选择其他保存位置：\n"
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
                    f"将保存到：{target}\n  来源 1：{first}\n  来源 2：{second}")
            extra = (f"\n…另有 {len(collisions) - 5} 组重名文件"
                     if len(collisions) > 5 else "")
            return ("多个来源文件会保存到同一目标路径，暂时无法复制。"
                    "请移除重名的来源文件夹，或更换保存位置后重试：\n\n"
                    + "\n\n".join(details) + extra)

        return None

    def _start_copy(self):
        if self._directories_busy():
            return
        destination = self.dest_edit.text().strip()
        if not destination:
            QMessageBox.warning(self, '尚未选择保存位置', '请先选择复制后的保存文件夹。')
            return
        files = self._get_files_for_copy()
        if not files:
            QMessageBox.warning(self, '尚未选择文件', '请先扫描并勾选要复制的文件。')
            return
        skipped = len(self._get_current_checked()) - len(files)
        if not self._confirm_copy_plan(files, destination, skipped):
            return
        self._copy_records = {(row['path'], ''): dict(row) for row in self._scan_failures}
        self._copy_history_parent_id = None
        self._copy_attempt_keys = set(self._copy_records)
        self._copy_started_at = time.time()
        self._copy_history_source_dirs = self._get_source_dirs()
        self._copy_history_saved = False
        self._current_history_payload = None
        self._copy_cancelled = False
        self._last_copy_dest = destination
        self._copy_row_aliases = {}
        self._begin_copy(files, destination, duplicate_groups=self._copy_duplicate_groups())

    def _set_copy_ui_state(self, copying):
        for name in ('copy_btn', 'scan_btn', 'src_list', 'add_dir_btn', 'remove_dir_btn',
                     'clear_dirs_btn', 'dest_edit', 'dest_btn', 'min_spin', 'max_spin', 'min_unit',
                     'max_unit', 'select_all_btn', 'deselect_all_btn', 'dedup_mode',
                     'dedup_btn', 'manage_dup_btn', 'filter_select_btn', 'filter_exclude_btn',
                     'retry_failed_btn'):
            getattr(self, name).setEnabled(not copying)
        self.table.source.locked = copying
        self.table.source.refresh()
        self.filter_only_btn.setEnabled(not copying and self.table.rowCount() > len(self.table.hidden_rows))
        self.multi_dir_btn.setEnabled(True)
        self.rename_btn.setEnabled(True)
        self.diff_btn.setEnabled(True)
        self.table.setEnabled(True)
        for widget in (self.progress_bar, self.pause_btn, self.cancel_btn, self.speed_label):
            widget.setVisible(copying)
        self.cancel_btn.setEnabled(True)
        if copying:
            self.last_result_strip.hide()
            self.result_summary_label.setText('正在复制，完成后将在这里显示结果')
            self.result_summary_label.setStyleSheet('color: #526579;')
            for action in (self.open_dest_btn, self.remaining_btn, self.retry_failed_btn):
                action.hide()
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(0)
            self.progress_bar.setFormat('%p%')
            self.speed_label.clear()
            self.pause_btn.setText('暂停')
            self.results_btn.setEnabled(False)
        else:
            self.manage_dup_btn.setEnabled(bool(self.dup_groups))
            self._update_selection_label()
            self.results_btn.setEnabled(bool(self._last_copy_report))
            self.retry_failed_btn.setEnabled(any(row['status'] == '失败' for row in self._last_copy_report))

    def _on_copy_progress(self, pct: int):
        try:
            self.progress_bar.setValue(max(self.progress_bar.value(), pct))
        except Exception:
            pass  # 独立窗口崩溃不应中断拷贝信号链

    def _on_copy_current_file(self, filename: str):
        try:
            self.status_bar.showMessage(f"最近完成: {filename}")
        except Exception:
            pass

    def _on_copy_file_status(self, row, status):
        if 0 <= row < self.table.rowCount():
            display = {'已拷贝': '已复制', '等待拷贝': '等待复制', '冲突': '同名待确认'}.get(status, status)
            self.table.source.set_status(row, display)
            if self.view_filter_combo.currentIndex() == 3:
                self._schedule_filter_view()

    def _on_speed_update(self, rate: str, eta: str, elapsed: str):
        try:
            self.speed_label.setText(f"{rate}  │  预计还需 {eta}  │  已运行 {elapsed}")
        except Exception:
            pass

    def _on_copy_finished(self, success, fail, conflicts=None, thread=None):
        thread = thread or self.copy_thread
        if thread is None or getattr(thread, '_controller_finished', False):
            return
        thread._controller_finished = True
        if isinstance(thread, CopyThread) and thread.isRunning() and QThread.currentThread() is not thread:
            thread.wait()
        self.copy_thread = None
        for record in thread.results:
            self._copy_records[(record['path'], record['target'])] = dict(record)
        self._copy_cancelled = self._copy_cancelled or thread.cancelled
        if conflicts and getattr(self, '_closing', False):
            self._copy_cancelled = True
        if conflicts and not thread.cancelled and not getattr(self, '_closing', False):
            dialog = ConflictDialog(conflicts, '', self._last_copy_dest, self)
            accepted = dialog.exec() == QDialog.DialogCode.Accepted
            if getattr(self, '_closing', False):
                self._copy_cancelled = True
                for record in self._copy_records.values():
                    if record['status'] == '待确认':
                        record.update(status='未处理', reason='窗口已关闭，未处理同名文件')
                self._finish_copy_report()
                return
            jobs = dialog.get_files_to_copy() if accepted else []
            job_iterator = iter(jobs)
            selected_keys = []
            overwrite_targets = set()
            for index, (src, target, size, same) in enumerate(conflicts):
                key = (src, target)
                choice = dialog._combos[index].currentIndex() if accepted else 0
                if choice == 0:
                    self._copy_records[key]['status'] = '跳过'
                    self._copy_records[key]['reason'] = '内容相同，跳过' if same else '用户选择跳过同名文件'
                else:
                    entry = next(job_iterator)
                    row = self._copy_path_to_row.get(key, self._copy_path_to_row.get(src))
                    if row is not None:
                        self._copy_row_aliases[(entry[0], entry[1])] = row
                    selected_keys.append((key, entry))
                    if choice == ConflictDialog.ACTION_REPLACE:
                        overwrite_targets.add(entry[1])
            dialog.deleteLater()
            if jobs:
                if self._confirm_copy_plan(jobs, self._last_copy_dest, handle_conflicts=False):
                    for key, _ in selected_keys:
                        self._copy_records.pop(key, None)
                    self._begin_copy(jobs, self._last_copy_dest, handle_conflicts=False,
                                     overwrite_targets=overwrite_targets)
                    return
                self._copy_cancelled = True
                for key, _ in selected_keys:
                    self._copy_records[key]['status'] = '未处理'
                    self._copy_records[key]['reason'] = '用户返回调整，未执行同名文件处理'
        else:
            for record in self._copy_records.values():
                if record['status'] == '待确认':
                    record['status'] = '未处理'
                    record['reason'] = '用户取消，未处理同名文件'
        self._finish_copy_report()

    def _on_conflict_resolved(self, success, fail, conflicts=None):
        self._on_copy_finished(success, fail, conflicts)

    def _cancel_operation(self):
        for thread in (self.scan_thread, self.copy_thread, self.hash_thread):
            if thread and thread.isRunning():
                thread.cancel()
        self.cancel_btn.setEnabled(False)
        self.status_bar.showMessage('正在取消，等待当前文件处理结束。已完成的文件会保留。')
        self._cancel_poll.start()

    def closeEvent(self, event):
        self._closing = True
        for child in self.findChildren(QMainWindow):
            if child is not self:
                worker = getattr(child, '_worker', None)
                if worker is not None:
                    cancel_and_wait_for_threads([worker], self.status_bar.showMessage)
                child.close()
        for child in list(getattr(self, '_history_retry_windows', [])):
            child.close()
        if getattr(self, '_history_window', None):
            self._history_window.close()
        cancel_and_wait_for_threads(
            [self.scan_thread, self.copy_thread, self.hash_thread, self.prepare_thread],
            self.status_bar.showMessage,
        )
        worker = self.copy_thread
        if worker is not None and not worker.isRunning():
            self._on_copy_finished(0, 0, worker.conflicts, worker)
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
        if not getattr(app, '_fileflow_translator', None):
            raise RuntimeError('中文界面资源未能加载')
        from PIL import Image
        from photo_preview import _decode
        with tempfile.TemporaryDirectory(prefix='fileflow-qa-') as scratch:
            photo = os.path.join(scratch, '示例.jpg')
            Image.new('RGB', (60, 40), '#147D70').save(photo)
            preview = _decode(photo, 128)
            if preview is None or preview.isNull():
                raise RuntimeError('照片预览初始化失败')
        window._show_workspace('tasks')
        window._open_diff_window()
        window._open_history_window()
        window._smoke_parallel_windows = [MultiDirDedupWindow(window), MultiDirDedupWindow(window)]
        QTimer.singleShot(0, app.quit)
    else:
        window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
