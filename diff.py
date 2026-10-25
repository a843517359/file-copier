"""
File Copy Tool - File Diff Compare
Compare files between two directories by relative path, skip identical files
"""
import os
import threading
from typing import Optional
from concurrent.futures import wait, FIRST_COMPLETED

from PyQt6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QPushButton, QLineEdit, QLabel, QTableWidget, QTableWidgetItem,
    QHeaderView, QProgressBar, QFileDialog, QComboBox, QCheckBox,
    QMessageBox, QGroupBox, QAbstractItemView, QStatusBar, QMenu,
)
from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtGui import QBrush, QColor

from utils import SIZE_UNITS, parse_size, format_size, format_count
from dedup import compute_file_hash, DeleteThread, MoveThread, save_hash_cache
from recent_dirs import select_directory, remember_directory
from app_runtime import cancel_and_wait_for_threads
from disk_utils import LARGE_FILE_HASH_THRESHOLD, StorageAwareHashExecutor

STATUS_ONLY_IN_A = "仅A"
STATUS_ONLY_IN_B = "仅B"
STATUS_CONTENT_DIFF = "不同"

_FILTER_KEYS = ["全部", STATUS_ONLY_IN_A, STATUS_ONLY_IN_B, STATUS_CONTENT_DIFF]

_STATUS_COLORS = {
    STATUS_ONLY_IN_A: ("#1565C0", "#E3F2FD"),
    STATUS_ONLY_IN_B: ("#E65100", "#FFF3E0"),
    STATUS_CONTENT_DIFF: ("#C62828", "#FFEBEE"),
}

COL_CHECK = 0
COL_NAME = 1
COL_PATH = 2
COL_SIZE = 3
COL_STATUS = 4
COL_DIR_A = 5
COL_DIR_B = 6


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


class DiffScanThread(QThread):
    finished = pyqtSignal(list, list)
    progress = pyqtSignal(str)
    count_progress = pyqtSignal(int, int)
    error = pyqtSignal(str)
    MAX_FILES = 200000

    def __init__(self, dir_a, dir_b, min_bytes, max_bytes,
                 ext_include=None, ext_exclude=None):
        super().__init__()
        self.dir_a = dir_a
        self.dir_b = dir_b
        self.min_bytes = min_bytes
        self.max_bytes = max_bytes
        self.ext_include = ext_include or set()
        self.ext_exclude = ext_exclude or set()
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

    def _scan_dir(self, directory, label):
        results = []
        total_seen = 0
        try:
            for root, dirs, files in os.walk(directory):
                dirs[:] = [d for d in dirs
                          if not d.startswith('.') and not d.startswith('$')
                          and d not in ('System Volume Information',)]
                for f in files:
                    if self._cancelled:
                        return results
                    total_seen += 1
                    full_path = os.path.join(root, f)
                    if not _match_ext(full_path, self.ext_include, self.ext_exclude):
                        continue
                    try:
                        size = os.path.getsize(full_path)
                    except OSError:
                        continue
                    if self.min_bytes <= size <= self.max_bytes:
                        results.append((full_path, size))
                    if total_seen % 1000 == 0:
                        self.count_progress.emit(len(results), self.MAX_FILES)
                    if len(results) >= self.MAX_FILES:
                        return results
        except (PermissionError, OSError):
            pass
        results.sort(key=lambda x: x[1], reverse=True)
        return results

    def run(self):
        try:
            self.progress.emit(f"Scanning A...")
            files_a = self._scan_dir(self.dir_a, "A")
            if self._cancelled: return
            self.progress.emit(f"Scanning B...")
            files_b = self._scan_dir(self.dir_b, "B")
            if self._cancelled: return
            self.finished.emit(files_a, files_b)
        except Exception as e:
            self.error.emit(str(e))


class DiffCompareThread(QThread):
    progress = pyqtSignal(int, int)
    status = pyqtSignal(str)
    finished = pyqtSignal()
    error = pyqtSignal(str)
    MAX_CLASSIFY = 100000

    def __init__(self, files_a, files_b, dir_a, dir_b, skip_hash=False):
        super().__init__()
        self.files_a = files_a
        self.files_b = files_b
        self.dir_a = dir_a
        self.dir_b = dir_b
        self.skip_hash = skip_hash
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

    def run(self):
        try:
            entries = []
            cancel_event = threading.Event()

            dir_b_map = {}
            for path_b, size_b in self.files_b:
                rel = os.path.relpath(path_b, self.dir_b)
                dir_b_map[rel] = (path_b, size_b)

            matched_b = set()
            same_size_pending = []

            for path_a, size_a in self.files_a:
                if self._cancelled: return
                if len(entries) + len(same_size_pending) >= self.MAX_CLASSIFY:
                    break
                rel = os.path.relpath(path_a, self.dir_a)
                if rel in dir_b_map:
                    matched_b.add(rel)
                    path_b, size_b = dir_b_map[rel]
                    if size_a != size_b:
                        entries.append(dict(rel_path=rel,
                            filename=os.path.basename(path_a),
                            status=STATUS_CONTENT_DIFF,
                            path_a=path_a, size_a=size_a,
                            path_b=path_b, size_b=size_b))
                    else:
                        same_size_pending.append(
                            (rel, path_a, size_a, path_b, size_b))
                else:
                    entries.append(dict(rel_path=rel,
                        filename=os.path.basename(path_a),
                        status=STATUS_ONLY_IN_A,
                        path_a=path_a, size_a=size_a,
                        path_b="", size_b=0))

            for path_b, size_b in self.files_b:
                if self._cancelled: return
                if len(entries) >= self.MAX_CLASSIFY: break
                rel = os.path.relpath(path_b, self.dir_b)
                if rel not in matched_b:
                    entries.append(dict(rel_path=rel,
                        filename=os.path.basename(path_b),
                        status=STATUS_ONLY_IN_B,
                        path_a="", size_a=0,
                        path_b=path_b, size_b=size_b))

            classify_steps = len(self.files_a) + len(self.files_b)
            hash_steps = len(same_size_pending) * 2
            total = classify_steps + hash_steps
            if total > 0:
                classify_pct = int(classify_steps / total * 50)
                self.progress.emit(classify_pct, 100)

            if same_size_pending and not self.skip_hash:
                hash_paths = [
                    path
                    for _, path_a, _, path_b, _ in same_size_pending
                    for path in (path_a, path_b)
                ]
                large_hash_paths = [
                    path
                    for _, path_a, size_a, path_b, size_b
                    in same_size_pending
                    for path, size in ((path_a, size_a), (path_b, size_b))
                    if size >= LARGE_FILE_HASH_THRESHOLD
                ]
                hash_results = {}
                lock = threading.Lock()
                hash_done = 0

                with StorageAwareHashExecutor(
                        hash_paths, large_hash_paths) as executor:
                    hash_description = executor.description
                    self.status.emit(
                        f"完整校验（{hash_description}）: 0/{hash_steps}")
                    hash_tasks = {}
                    for rel, pa, sa, pb, sb in same_size_pending:
                        for side, p in [("a", pa), ("b", pb)]:
                            if self._cancelled: break
                            f = executor.submit(
                                p, compute_file_hash, p, cancel_event)
                            hash_tasks[f] = (side, rel)
                        if self._cancelled: break

                    pending = set(hash_tasks.keys())
                    while pending:
                        if self._cancelled:
                            cancel_event.set()
                        done_fs, pending = wait(pending, timeout=0.2,
                            return_when=FIRST_COMPLETED)
                        for f in done_fs:
                            side, rel = hash_tasks[f]
                            try:
                                h = f.result(timeout=30)
                            except Exception:
                                h = ""
                            with lock:
                                e = hash_results.setdefault(rel, ("", ""))
                                if side == "a": hash_results[rel] = (h, e[1])
                                else: hash_results[rel] = (e[0], h)
                                hash_done += 1
                            if hash_steps > 0 and hash_done % 10 == 0:
                                pct = 50 + int(hash_done / hash_steps * 50)
                                self.progress.emit(min(pct, 100), 100)
                                self.status.emit(
                                    f"完整校验（{hash_description}）: "
                                    f"{hash_done}/{hash_steps}")

                for rel, pa, sa, pb, sb in same_size_pending:
                    ha, hb = hash_results.get(rel, ("", ""))
                    if ha and hb and ha != hb:
                        entries.append(dict(rel_path=rel,
                            filename=os.path.basename(pa),
                            status=STATUS_CONTENT_DIFF,
                            path_a=pa, size_a=sa,
                            path_b=pb, size_b=sb))

            self.progress.emit(100, 100)
            self._result = entries
            self.finished.emit()
        except Exception as e:
            self.error.emit(str(e))


class DiffWindow(QMainWindow):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("文件 Diff 比对")
        self.setMinimumSize(900, 650)
        self.resize(1000, 720)

        self.dir_a = ""
        self.dir_b = ""
        self.scan_results_a = []
        self.scan_results_b = []
        self.diff_entries = []
        self.scan_thread = None
        self.compare_thread = None
        self.delete_thread = None
        self.move_thread = None
        self.current_filter = "全部"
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
        ml.setContentsMargins(16, 14, 16, 14)

        # Dir selection
        dg = QGroupBox("目录选择")
        dgl = QHBoxLayout(dg)
        dgl.setSpacing(12)

        ll = QVBoxLayout()
        lr = QHBoxLayout()
        lr.addWidget(QLabel("目录 A:"))
        self.dir_a_edit = QLineEdit()
        self.dir_a_edit.setPlaceholderText("选择比对目录 A…")
        self.dir_a_edit.setReadOnly(True)
        lr.addWidget(self.dir_a_edit, 1)
        self.browse_a_btn = QPushButton("浏览…")
        self.browse_a_btn.setFixedWidth(70)
        lr.addWidget(self.browse_a_btn)
        ll.addLayout(lr)
        self.dir_a_label = QLabel("")
        self.dir_a_label.setStyleSheet("color: #1565C0;")
        ll.addWidget(self.dir_a_label)
        dgl.addLayout(ll, 1)

        s = QWidget()
        s.setFixedWidth(2)
        s.setStyleSheet("background-color: #BDBDBD;")
        dgl.addWidget(s)

        rl = QVBoxLayout()
        rr = QHBoxLayout()
        rr.addWidget(QLabel("目录 B:"))
        self.dir_b_edit = QLineEdit()
        self.dir_b_edit.setPlaceholderText("选择比对目录 B…")
        self.dir_b_edit.setReadOnly(True)
        rr.addWidget(self.dir_b_edit, 1)
        self.browse_b_btn = QPushButton("浏览…")
        self.browse_b_btn.setFixedWidth(70)
        rr.addWidget(self.browse_b_btn)
        rl.addLayout(rr)
        self.dir_b_label = QLabel("")
        self.dir_b_label.setStyleSheet("color: #E65100;")
        rl.addWidget(self.dir_b_label)
        dgl.addLayout(rl, 1)
        ml.addWidget(dg)

        # Filters
        fg = QGroupBox("过滤")
        fo = QVBoxLayout(fg)
        fo.setSpacing(6)
        fl = QHBoxLayout()
        fl.setSpacing(8)
        fl.addWidget(QLabel("最小:"))
        self.min_spin = QLineEdit()
        self.min_spin.setPlaceholderText("0")
        self.min_spin.setFixedWidth(90)
        fl.addWidget(self.min_spin)
        self.min_unit = QComboBox()
        self.min_unit.addItems(SIZE_UNITS)
        self.min_unit.setCurrentText("MB")
        fl.addWidget(self.min_unit)
        fl.addSpacing(20)
        fl.addWidget(QLabel("最大:"))
        self.max_spin = QLineEdit()
        self.max_spin.setPlaceholderText("不限")
        self.max_spin.setFixedWidth(90)
        fl.addWidget(self.max_spin)
        self.max_unit = QComboBox()
        self.max_unit.addItems(SIZE_UNITS)
        self.max_unit.setCurrentText("GB")
        fl.addWidget(self.max_unit)
        fl.addSpacing(20)
        self.scan_btn = QPushButton("🔍  开始比对")
        self.scan_btn.setFixedHeight(32)
        self.scan_btn.setStyleSheet("font-weight: bold;")
        self.scan_btn.setProperty("role", "primary")
        fl.addWidget(self.scan_btn)
        fl.addStretch()
        fo.addLayout(fl)

        er = QHBoxLayout()
        er.setSpacing(8)
        er.addWidget(QLabel("包含扩展名:"))
        self.ext_include_edit = QLineEdit()
        self.ext_include_edit.setPlaceholderText("如: mp3,flac（空=全部）")
        self.ext_include_edit.setFixedWidth(220)
        er.addWidget(self.ext_include_edit)
        er.addSpacing(20)
        er.addWidget(QLabel("排除扩展名:"))
        self.ext_exclude_edit = QLineEdit()
        self.ext_exclude_edit.setPlaceholderText("如: ini,tmp,sys")
        self.ext_exclude_edit.setText("ini,tmp,sys,db,dat,lnk")
        self.ext_exclude_edit.setFixedWidth(220)
        er.addWidget(self.ext_exclude_edit)
        self.skip_hash_cb = QCheckBox("快速模式（跳过哈希，仅按文件名+大小判定）")
        self.skip_hash_cb.setToolTip("相同路径+相同大小视为相同文件，不计算哈希，大幅加速")
        er.addWidget(self.skip_hash_cb)
        er.addStretch()
        fo.addLayout(er)
        ml.addWidget(fg)

        # Progress
        pr = QHBoxLayout()
        self.progress_bar = QProgressBar()
        self.progress_bar.setVisible(False)
        pr.addWidget(self.progress_bar, 1)
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.setVisible(False)
        self.cancel_btn.setFixedWidth(60)
        pr.addWidget(self.cancel_btn)
        ml.addLayout(pr)
        self.status_label = QLabel("")
        self.status_label.setStyleSheet("color: #1976D2;")
        ml.addWidget(self.status_label)

        # Summary + folder filter + status filters
        sr = QHBoxLayout()
        sr.setSpacing(6)
        self.summary_label = QLabel("尚未比对")
        sr.addWidget(self.summary_label)
        sr.addStretch()
        sr.addWidget(QLabel("文件夹:"))
        self.folder_combo = QComboBox()
        self.folder_combo.setFixedWidth(200)
        self.folder_combo.setEnabled(False)
        self.folder_combo.currentIndexChanged.connect(lambda: self._apply_filters())
        sr.addWidget(self.folder_combo)
        sr.addSpacing(8)

        for label, key in [("全部","全部"),("仅A",STATUS_ONLY_IN_A),
                           ("仅B",STATUS_ONLY_IN_B),("不同",STATUS_CONTENT_DIFF)]:
            btn = QPushButton(label)
            btn.setFixedWidth(60 if key != STATUS_CONTENT_DIFF else 50)
            btn.setEnabled(False)
            btn.setCheckable(True)
            btn.setChecked(key == "全部")
            setattr(self, f"filter_{key.lower()}_btn", btn)
            sr.addWidget(btn)
        ml.addLayout(sr)

        # Selection
        sel = QHBoxLayout()
        sel.setSpacing(8)
        self.select_all_btn = QPushButton("全部")
        self.select_all_btn.setFixedWidth(50)
        self.select_all_btn.setEnabled(False)
        sel.addWidget(self.select_all_btn)
        self.deselect_all_btn = QPushButton("取消全选")
        self.deselect_all_btn.setFixedWidth(60)
        self.deselect_all_btn.setEnabled(False)
        sel.addWidget(self.deselect_all_btn)
        sel.addSpacing(12)
        self.select_a_btn = QPushButton("选 Dir A")
        self.select_a_btn.setFixedWidth(60)
        self.select_a_btn.setEnabled(False)
        sel.addWidget(self.select_a_btn)
        self.select_b_btn = QPushButton("选 Dir B")
        self.select_b_btn.setFixedWidth(60)
        self.select_b_btn.setEnabled(False)
        sel.addWidget(self.select_b_btn)
        sel.addStretch()
        self.selection_label = QLabel("已选: 0")
        sel.addWidget(self.selection_label)
        ml.addLayout(sel)

        # Table
        self.table = QTableWidget()
        self.table.setColumnCount(7)
        self.table.setHorizontalHeaderLabels(
            ["", "文件名", "相对路径", "大小", "状态", "Dir A", "Dir B"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.horizontalHeader().setSectionResizeMode(COL_CHECK, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(COL_CHECK, 30)
        self.table.horizontalHeader().setSectionResizeMode(COL_NAME, QHeaderView.ResizeMode.Interactive)
        self.table.setColumnWidth(COL_NAME, 160)
        self.table.horizontalHeader().setSectionResizeMode(COL_PATH, QHeaderView.ResizeMode.Stretch)
        self.table.setColumnWidth(COL_SIZE, 90)
        self.table.setColumnWidth(COL_STATUS, 60)
        self.table.setColumnWidth(COL_DIR_A, 220)
        self.table.setColumnWidth(COL_DIR_B, 220)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._on_context_menu)
        self.table.doubleClicked.connect(self._on_double_click)
        self.table.itemChanged.connect(self._on_item_changed)
        ml.addWidget(self.table, 1)

        # Actions
        al = QHBoxLayout()
        al.setSpacing(10)
        al.addWidget(QLabel("目标目录:"))
        self.move_dest_edit = QLineEdit()
        self.move_dest_edit.setPlaceholderText("选择移动到的目标文件夹…")
        self.move_dest_edit.setReadOnly(True)
        al.addWidget(self.move_dest_edit, 1)
        self.move_dest_btn = QPushButton("浏览…")
        self.move_dest_btn.setFixedWidth(70)
        self.move_dest_btn.setEnabled(False)
        al.addWidget(self.move_dest_btn)
        self.move_btn = QPushButton("📁  移动选中")
        self.move_btn.setFixedHeight(36)
        self.move_btn.setStyleSheet("font-weight: bold;")
        self.move_btn.setProperty("role", "primary")
        self.move_btn.setEnabled(False)
        al.addWidget(self.move_btn)
        al.addSpacing(20)
        self.delete_btn = QPushButton("🗑  删除选中")
        self.delete_btn.setFixedHeight(36)
        self.delete_btn.setStyleSheet("font-weight: bold; color: #C62828;")
        self.delete_btn.setProperty("role", "danger")
        self.delete_btn.setEnabled(False)
        al.addWidget(self.delete_btn)
        self.fullscreen_btn = QPushButton("🔲 全屏")
        self.fullscreen_btn.setFixedHeight(28)
        self.fullscreen_btn.setFixedWidth(60)
        al.addWidget(self.fullscreen_btn)
        ml.addLayout(al)

        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage("就绪 — 请选择两个目录后开始比对")

    def _connect_signals(self):
        self.browse_a_btn.clicked.connect(lambda: self._browse_dir("A"))
        self.browse_b_btn.clicked.connect(lambda: self._browse_dir("B"))
        self.scan_btn.clicked.connect(self._start_compare)
        self.cancel_btn.clicked.connect(self._cancel_operation)
        self.select_all_btn.clicked.connect(lambda: self._set_all_check(True))
        self.deselect_all_btn.clicked.connect(lambda: self._set_all_check(False))
        self.select_a_btn.clicked.connect(lambda: self._select_by_dir("A"))
        self.select_b_btn.clicked.connect(lambda: self._select_by_dir("B"))
        self.move_dest_btn.clicked.connect(self._browse_move_dest)
        self.move_btn.clicked.connect(self._start_move)
        self.delete_btn.clicked.connect(self._start_delete)
        self.fullscreen_btn.clicked.connect(self._toggle_fullscreen)
        _FILTER_KEYS = ["全部", STATUS_ONLY_IN_A, STATUS_ONLY_IN_B, STATUS_CONTENT_DIFF]
        for key in _FILTER_KEYS:
            btn = getattr(self, f"filter_{key.lower()}_btn")
            btn.clicked.connect(lambda checked, k=key: self._set_filter(k))

    def _browse_dir(self, side):
        current = (self.dir_a_edit.text().strip() if side == "A"
                   else self.dir_b_edit.text().strip())
        path = select_directory(self, f"选择目录 {side}", current)
        if path:
            self._set_directory(side, path)

    def _set_directory(self, side, path):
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
        except ValueError: QMessageBox.warning(self, "错误", f"Bad min: {min_t}"); return None
        try: max_b = parse_size(float(max_t), self.max_unit.currentText()) if max_t else 2**63
        except ValueError: QMessageBox.warning(self, "错误", f"Bad max: {max_t}"); return None
        if min_b > max_b: QMessageBox.warning(self, "错误", "最小值不能大于最大值"); return None
        return min_b, max_b

    def _start_compare(self):
        da = self.dir_a_edit.text().strip()
        db = self.dir_b_edit.text().strip()
        if not da or not db: QMessageBox.warning(self, "错误", "Select both dirs"); return
        if not os.path.isdir(da): QMessageBox.warning(self, "错误", f"Dir A not found: {da}"); return
        if not os.path.isdir(db): QMessageBox.warning(self, "错误", f"Dir B not found: {db}"); return
        parsed = self._parse_filter()
        if parsed is None: return
        min_b, max_b = parsed

        self.dir_a, self.dir_b = da, db
        self.scan_results_a = self.scan_results_b = []
        self.diff_entries = []
        self._selected_sides = {}
        self.table.setRowCount(0)
        self.summary_label.setText("⏳  扫描中…")
        self.dir_a_label.setText(""); self.dir_b_label.setText("")
        self.folder_combo.clear(); self.folder_combo.setEnabled(False)
        for k in _FILTER_KEYS:
            getattr(self, f"filter_{k.lower()}_btn").setEnabled(False)
        getattr(self, "filter_全部_btn").setChecked(True)
        self.current_filter = "全部"
        self._set_action_enabled(False)
        self._set_ui_state(True)
        self.scan_btn.setText("⏳  扫描中…")
        self.status_label.setText("⏳  扫描中…")

        ext_inc = _parse_extensions(self.ext_include_edit.text())
        ext_exc = _parse_extensions(self.ext_exclude_edit.text())
        self.scan_thread = DiffScanThread(da, db, min_b, max_b, ext_inc, ext_exc)
        self.scan_thread.progress.connect(lambda m: self.status_label.setText(m))
        self.scan_thread.count_progress.connect(lambda c, m: self.status_bar.showMessage(f"Scan: {c}/{m}"))
        self.scan_thread.finished.connect(self._on_scan_finished)
        self.scan_thread.error.connect(lambda m: QMessageBox.critical(self, "扫描错误", m))
        self.scan_thread.start()

    def _on_scan_finished(self, fa, fb):
        self.scan_thread = None
        self.scan_results_a = fa
        self.scan_results_b = fb
        self.dir_a_label.setText(f"Scanned: {format_count(len(fa), 'file', 'files')}")
        self.dir_b_label.setText(f"Scanned: {format_count(len(fb), 'file', 'files')}")
        if len(fa) + len(fb) == 0:
            self._set_ui_state(False)
            self.scan_btn.setText("🔍  开始比对")
            self.summary_label.setText("（没有匹配的文件）")
            return
        self.status_label.setText("正在比对…")
        self.compare_thread = DiffCompareThread(
            fa, fb, self.dir_a, self.dir_b,
            skip_hash=self.skip_hash_cb.isChecked())
        self.compare_thread.progress.connect(self._on_compare_progress)
        self.compare_thread.status.connect(lambda m: self.status_label.setText(m))
        self.compare_thread.finished.connect(self._on_compare_finished)
        self.compare_thread.error.connect(lambda m: QMessageBox.critical(self, "比对错误", m))
        self.compare_thread.start()

    def _on_compare_progress(self, done, total):
        if total > 0: self.progress_bar.setValue(int(done / total * 100))

    def _on_compare_finished(self):
        entries = self.compare_thread._result if self.compare_thread else []
        self.compare_thread = None
        self._set_ui_state(False)
        self.scan_btn.setText("🔍  开始比对")
        self.diff_entries = entries
        total = len(entries)

        # Populate folder dropdown with status summaries
        folder_stats = {}
        for e in entries:
            parent = os.path.dirname(e["rel_path"]) or "(根目录)"
            if parent not in folder_stats:
                folder_stats[parent] = [0, 0, 0]  # onlyA, onlyB, diff
            if e["status"] == STATUS_ONLY_IN_A:
                folder_stats[parent][0] += 1
            elif e["status"] == STATUS_ONLY_IN_B:
                folder_stats[parent][1] += 1
            else:
                folder_stats[parent][2] += 1
        self.folder_combo.clear()
        self.folder_combo.addItem("全部文件夹", None)
        for f in sorted(folder_stats.keys()):
            oa, ob, df = folder_stats[f]
            parts = []
            if oa: parts.append(f"仅A:{oa}")
            if ob: parts.append(f"仅B:{ob}")
            if df: parts.append(f"不同:{df}")
            label = f"{f}  ({', '.join(parts)})" if parts else f"{f}  (0)"
            self.folder_combo.addItem(label, f)
        self.folder_combo.setEnabled(True)

        self._populate_table(entries[:20000])
        for k in _FILTER_KEYS:
            getattr(self, f"filter_{k.lower()}_btn").setEnabled(True)
        self._set_action_enabled(True)
        self._update_selection_label()

        try: save_hash_cache()
        except Exception: pass

        oa = sum(1 for e in entries if e["status"] == STATUS_ONLY_IN_A)
        ob = sum(1 for e in entries if e["status"] == STATUS_ONLY_IN_B)
        df = sum(1 for e in entries if e["status"] == STATUS_CONTENT_DIFF)
        if total == 0:
            self.summary_label.setText("（两个目录完全相同）")
            QMessageBox.information(self, "完成", "两个目录完全相同，没有发现差异文件。")
        else:
            msg = f"Total: {total} (A:{oa} B:{ob} Diff:{df})"
            if total > 20000: msg += f" (showing 20000)"
            self.summary_label.setText(msg)

    def _populate_table(self, entries):
        self._selected_sides = {}
        self.table.setRowCount(len(entries))
        for row, e in enumerate(entries):
            # Checkbox
            ci = QTableWidgetItem()
            ci.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            ci.setCheckState(Qt.CheckState.Unchecked)
            self.table.setItem(row, COL_CHECK, ci)

            self.table.setItem(row, COL_NAME, QTableWidgetItem(e["filename"]))
            self.table.setItem(row, COL_PATH, QTableWidgetItem(e["rel_path"]))
            sz = e["size_a"] or e["size_b"]
            si = QTableWidgetItem(format_size(sz))
            si.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(row, COL_SIZE, si)

            st = e["status"]
            sti = QTableWidgetItem(st)
            sti.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(row, COL_STATUS, sti)

            ai = QTableWidgetItem(e["path_a"] or "-")
            if st == STATUS_ONLY_IN_B: ai.setForeground(QBrush(QColor(180, 180, 180)))
            self.table.setItem(row, COL_DIR_A, ai)

            bi = QTableWidgetItem(e["path_b"] or "-")
            if st == STATUS_ONLY_IN_A: bi.setForeground(QBrush(QColor(180, 180, 180)))
            self.table.setItem(row, COL_DIR_B, bi)

            self.table.item(row, COL_NAME).setData(Qt.ItemDataRole.UserRole, row)

    def _set_filter(self, filter_name):
        self.folder_combo.blockSignals(True)
        self.folder_combo.setCurrentIndex(0)
        self.folder_combo.blockSignals(False)
        self.current_filter = filter_name
        _keys = ["全部", STATUS_ONLY_IN_A, STATUS_ONLY_IN_B, STATUS_CONTENT_DIFF]
        for k in _keys:
            btn = getattr(self, f"filter_{k.lower()}_btn")
            btn.blockSignals(True)
            btn.setChecked(k == filter_name)
            btn.blockSignals(False)
        self._apply_filters()

    def _apply_filters(self):
        folder = self.folder_combo.currentData()
        for r in range(self.table.rowCount()):
            item = self.table.item(r, COL_NAME)
            if item is None: continue
            idx = item.data(Qt.ItemDataRole.UserRole)
            if idx is None or idx >= len(self.diff_entries): continue
            e = self.diff_entries[idx]
            ok = True
            if self.current_filter != "全部" and e["status"] != self.current_filter:
                ok = False
            if folder:
                parent = os.path.dirname(e["rel_path"]) or "(根目录)"
                if parent != folder:
                    ok = False
            self.table.setRowHidden(r, not ok)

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
            self._update_selection_label()

    def _get_checked_indices(self):
        indices = []
        for r in self._iter_visible_rows():
            ci = self.table.item(r, COL_CHECK)
            if ci and ci.checkState() == Qt.CheckState.Checked:
                ni = self.table.item(r, COL_NAME)
                if ni:
                    idx = ni.data(Qt.ItemDataRole.UserRole)
                    if idx is not None: indices.append(idx)
        return indices

    def _get_selected_files(self):
        files = []
        for idx in self._get_checked_indices():
            e = self.diff_entries[idx]
            sides = self._selected_sides.get(idx, set())
            if "A" in sides and e["path_a"]:
                files.append((e["path_a"], e["size_a"], self.dir_a))
            if "B" in sides and e["path_b"]:
                files.append((e["path_b"], e["size_b"], self.dir_b))
        return files

    def _update_selection_label(self):
        checked = self._get_checked_indices()
        cnt, sz = 0, 0
        for idx in checked:
            e = self.diff_entries[idx]
            sides = self._selected_sides.get(idx, set())
            if "A" in sides and e["path_a"]:
                cnt += 1
                sz += e["size_a"]
            if "B" in sides and e["path_b"]:
                cnt += 1
                sz += e["size_b"]
        self.selection_label.setText(f"已选: {cnt} 个文件, 总计 {format_size(sz)}")
        has = len(checked) > 0
        self.delete_btn.setEnabled(has)
        self.move_btn.setEnabled(has)

    def _set_all_check(self, checked):
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        self.table.blockSignals(True)
        for r in self._iter_visible_rows():
            ci = self.table.item(r, COL_CHECK)
            ni = self.table.item(r, COL_NAME)
            if ci is None or ni is None:
                continue
            idx = ni.data(Qt.ItemDataRole.UserRole)
            ci.setCheckState(state)
            if idx is None or idx >= len(self.diff_entries):
                continue
            if checked:
                entry = self.diff_entries[idx]
                sides = set()
                if entry["path_a"]:
                    sides.add("A")
                if entry["path_b"]:
                    sides.add("B")
                self._selected_sides[idx] = sides
            else:
                self._selected_sides.pop(idx, None)
        self.table.blockSignals(False)
        self._update_selection_label()

    def _select_by_dir(self, side):
        key = "path_a" if side == "A" else "path_b"
        self.table.blockSignals(True)
        for r in self._iter_visible_rows():
            ni = self.table.item(r, COL_NAME)
            if ni is None: continue
            idx = ni.data(Qt.ItemDataRole.UserRole)
            if idx is not None and idx < len(self.diff_entries):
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
        self._update_selection_label()

    def _set_action_enabled(self, enabled):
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
            menu.addAction("Open A file").triggered.connect(lambda: self._open_file(e["path_a"]))
            menu.addAction("Open A folder").triggered.connect(lambda: self._open_folder(e["path_a"]))
        if e["path_b"]:
            menu.addAction("Open B file").triggered.connect(lambda: self._open_file(e["path_b"]))
            menu.addAction("Open B folder").triggered.connect(lambda: self._open_folder(e["path_b"]))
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

    def _start_delete(self):
        files = self._get_selected_files()
        if not files: QMessageBox.warning(self, "错误", "没有勾选任何文件"); return
        sz = sum(s for _, s, _ in files)
        if QMessageBox.question(self, "确认", f"Move {len(files)} files ({format_size(sz)}) to recycle bin?") != QMessageBox.StandardButton.Yes:
            return
        self._set_del_ui(True)
        self.delete_thread = DeleteThread(files)
        self.delete_thread.progress.connect(lambda d, t: self.progress_bar.setValue(int(d/t*100)) if t else None)
        self.delete_thread.finished.connect(self._on_delete_finished)
        self.delete_thread.start()

    def _on_delete_finished(self, success, fail, errors=None, permanent_candidates=None):
        self.delete_thread = None
        self._set_del_ui(False)
        if fail: QMessageBox.warning(self, "完成", f"Deleted {success}, failed {fail}")
        else: QMessageBox.information(self, "完成", f"Deleted {success} files")
        self._update_selection_label()

    def _browse_move_dest(self):
        p = select_directory(
            self, "目标目录", self.move_dest_edit.text().strip())
        if p:
            self._set_move_dest(p)

    def _set_move_dest(self, path):
        if not os.path.isdir(path):
            return
        path = os.path.normpath(os.path.abspath(path))
        remember_directory(path)
        self.move_dest_edit.setText(path)

    def _start_move(self):
        dest = self.move_dest_edit.text().strip()
        if not dest: QMessageBox.warning(self, "错误", "Select target"); return
        files = self._get_selected_files()
        if not files: QMessageBox.warning(self, "错误", "没有勾选任何文件"); return
        sz = sum(s for _, s, _ in files)
        if QMessageBox.question(self, "确认", f"Move {len(files)} files ({format_size(sz)}) to {dest}?") != QMessageBox.StandardButton.Yes:
            return
        self._set_move_ui(True)
        self.move_thread = MoveThread(files, dest)
        self.move_thread.progress.connect(lambda d, t: self.progress_bar.setValue(int(d/t*100)) if t else None)
        self.move_thread.finished.connect(self._on_move_finished)
        self.move_thread.start()

    def _on_move_finished(self, success, fail):
        self.move_thread = None
        self._set_move_ui(False)
        if fail: QMessageBox.warning(self, "完成", f"Moved {success}, failed {fail}")
        else: QMessageBox.information(self, "完成", f"Moved {success} files")
        self._update_selection_label()

    def _set_del_ui(self, active):
        self.delete_btn.setEnabled(not active)
        self.move_btn.setEnabled(not active)
        self.move_dest_btn.setEnabled(not active)
        self.progress_bar.setVisible(active)
        self.cancel_btn.setVisible(active)
        if active: self.progress_bar.setValue(0)

    def _set_move_ui(self, active):
        self._set_del_ui(active)

    def _set_ui_state(self, busy):
        self.dir_a_edit.setEnabled(not busy); self.dir_b_edit.setEnabled(not busy)
        self.browse_a_btn.setEnabled(not busy); self.browse_b_btn.setEnabled(not busy)
        self.min_spin.setEnabled(not busy); self.max_spin.setEnabled(not busy)
        self.min_unit.setEnabled(not busy); self.max_unit.setEnabled(not busy)
        self.ext_include_edit.setEnabled(not busy); self.ext_exclude_edit.setEnabled(not busy)
        self.scan_btn.setEnabled(not busy)
        self.progress_bar.setVisible(busy); self.cancel_btn.setVisible(busy)
        if busy: self.progress_bar.setValue(0)

    def _cancel_operation(self):
        for t in [self.scan_thread, self.compare_thread, self.delete_thread, self.move_thread]:
            if t and t.isRunning(): t.cancel()

    def closeEvent(self, event):
        cancel_and_wait_for_threads(
            [self.scan_thread, self.compare_thread,
             self.delete_thread, self.move_thread],
            self.status_bar.showMessage,
        )
        event.accept()

    def _toggle_fullscreen(self):
        if self.isMaximized(): self.showNormal()
        else: self.showMaximized()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape and self.isMaximized():
            self.showNormal()
        super().keyPressEvent(event)


if __name__ == "__main__":
    from PyQt6.QtWidgets import QApplication
    import sys
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    w = DiffWindow()
    w.show()
    sys.exit(app.exec())
