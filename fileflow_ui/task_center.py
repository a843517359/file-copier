"""Process-local task list. A card can control only the worker that created it."""
import weakref
import time
from collections import deque
from PyQt6 import sip
from PyQt6.QtCore import Qt, QTimer, QThread
from PyQt6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
                             QProgressBar, QScrollArea, QFrame, QSizePolicy)
from theme import artwork, card, icon, make_header
from ui_text import operation_label

_windows = weakref.WeakKeyDictionary()
_recent = deque(maxlen=4)


def remember_result(title, task_id, summary, folder=''):
    """Keep only links to completed jobs, never their file lists or windows."""
    if not task_id:
        return
    for record in tuple(_recent):
        if record[0] == task_id:
            _recent.remove(record)
    _recent.appendleft((task_id, title, time.strftime('%H:%M'), summary, folder))


_STAGES = {
    'prepare_thread': '复制前检查', 'copy_thread': '复制文件', 'fill_prepare_thread': '检查补齐范围',
    'fill_thread': '补齐文件', 'fill_check_thread': '更新补齐结果', 'compare_thread': '比较文件',
    'delete_thread': '删除文件', 'move_thread': '移动文件', 'rename_thread': '批量重命名',
    'hash_thread': '检查重复内容', 'scan_thread': '扫描文件',
}


def track(window, kind):
    _windows[window] = kind


def _active(window):
    for name in _STAGES:
        worker = getattr(window, name, None)
        if isinstance(worker, QThread) and not sip.isdeleted(worker) and worker.isRunning():
            return name, worker
    return None, None


def _tasks():
    for window, kind in list(_windows.items()):
        if sip.isdeleted(window) or getattr(window, '_closing', False):
            continue
        stage, worker = _active(window)
        if worker is not None:
            yield window, kind, stage, worker


def _location(window, kind):
    if kind == '比较与补齐':
        paths = (window._last_fill_roots if window.fill_thread or window.fill_check_thread else
                 (window.dir_a, window.dir_b))
        return '   →   '.join(paths or ()) if window.fill_thread else '   /   '.join(paths or ())
    if kind == '批量重命名':
        return window.target_dir
    roots = window._get_source_dirs()
    source = roots[0] if roots else ''
    if len(roots) > 1:
        source += f' 等 {len(roots)} 个文件夹'
    if getattr(window, 'copy_thread', None):
        source += '   →   ' + window._last_copy_dest
    return source


def _label():
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setObjectName('muted')
    label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    return label


def _fit(label, text):
    label.setToolTip(text)
    label.setText(label.fontMetrics().elidedText(text, Qt.TextElideMode.ElideMiddle,
                                                max(300, label.width() - 8)))


def _task_icon(kind):
    label = QLabel()
    glyph = {'复制文件': 'copy', '比较与补齐': 'diff', '补齐文件夹': 'diff',
             '查找重复文件': 'layers', '批量重命名': 'rename', '删除文件': 'trash',
             '移动文件': 'folder', '撤销重命名': 'undo'}.get(kind, 'files')
    fg, bg = ('#3468C5', '#EAF1FD') if glyph in ('rename', 'diff', 'undo') else ('#087F72', '#E5F6F2')
    if glyph == 'trash':
        fg, bg = '#AD443B', '#FDEEEB'
    label.setPixmap(icon(glyph, fg, 18).pixmap(18, 18))
    label.setAlignment(Qt.AlignmentFlag.AlignCenter)
    label.setFixedSize(32, 32)
    label.setStyleSheet(f'background:{bg};border-radius:9px;')
    return label


class TaskRow:
    def __init__(self, center, window, kind, stage, worker):
        self.owner = weakref.ref(window)
        self.worker = weakref.ref(worker)
        self.stage = stage
        self.kind = kind
        self.frame, layout = card('')
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(8)
        heading = QHBoxLayout()
        heading.setSpacing(9)
        heading.addWidget(_task_icon(kind))
        self.title = QLabel(_STAGES[stage])
        self.title.setObjectName('sectionTitle')
        heading.addWidget(self.title)
        subtitle = window.windowTitle() if hasattr(window, '_window_number') else kind
        if stage == 'copy_thread':
            subtitle = f'共 {len(worker.files):,} 个文件'
        label = QLabel(subtitle if subtitle != _STAGES[stage] else '')
        label.setObjectName('muted')
        heading.addWidget(label)
        heading.addStretch()
        self.pause = QPushButton('暂停')
        self.pause.setVisible(hasattr(worker, 'is_paused') and hasattr(worker, 'pause'))
        self.pause.clicked.connect(self.toggle_pause)
        self.cancel = QPushButton('取消任务')
        self.cancel.setProperty('role', 'danger')
        self.cancel.clicked.connect(self.stop)
        self.view = QPushButton('查看任务')
        self.view.setProperty('role', 'tint')
        self.view.setIcon(icon('external', '#087F72', 16))
        self.view.clicked.connect(self.reveal)
        for button in (self.pause, self.cancel, self.view):
            heading.addWidget(button)
        layout.addLayout(heading)
        self.location = _location(window, kind)
        self.paths = _label()
        layout.addWidget(self.paths)
        line = QHBoxLayout()
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        line.addWidget(self.progress, 1)
        self.state = QLabel()
        self.state.setStyleSheet('color: #087F72; font-weight: 600;')
        line.addWidget(self.state)
        layout.addLayout(line)
        self.detail = _label()
        layout.addWidget(self.detail)
        center.entries.addWidget(self.frame)
        self.stopping = False
        self._appearance = None

    def current(self):
        window, worker = self.owner(), self.worker()
        if (window is None or worker is None or sip.isdeleted(window) or sip.isdeleted(worker)
                or getattr(window, '_closing', False)
                or getattr(window, self.stage, None) is not worker or not worker.isRunning()):
            return None, None
        return window, worker

    def refresh(self):
        window, worker = self.current()
        if worker is None:
            return
        paused = hasattr(worker, 'is_paused') and worker.is_paused()
        self.stopping |= (getattr(worker, '_cancelled', False) is True or
                          getattr(window, '_cancel_requested', False) is True)
        if self._appearance != (paused, self.stopping):
            self._appearance = (paused, self.stopping)
            color = '#697D92' if self.stopping else '#A66614' if paused else '#087F72'
            self.state.setStyleSheet(f'color:{color};font-weight:600;')
            self.progress.setStyleSheet('QProgressBar { background:#EAF0F5; border-radius:4px; '
                                        'min-height:9px; max-height:9px; }'
                                        f'QProgressBar::chunk {{ background:{color}; border-radius:4px; }}')
            self.pause.setIcon(icon('play' if paused else 'pause', color, 15))
        self.pause.setEnabled(not self.stopping)
        self.pause.setText('继续' if paused else '暂停')
        self.cancel.setEnabled(not self.stopping)
        bar = window.progress_bar
        pending = self.stage in ('scan_thread', 'prepare_thread', 'fill_prepare_thread', 'fill_check_thread')
        self.progress.setRange(0, 0 if pending else 100)
        if not pending:
            self.progress.setValue(max(0, bar.value()))
        state = '正在停止' if self.stopping else '已暂停' if paused else '处理中'
        if not pending:
            state += f'  {max(0, bar.value())}%'
        self.state.setText(state)
        _fit(self.paths, self.location or self.kind)
        if self.stage == 'copy_thread':
            info = window.speed_label.text() or '正在准备文件和保存位置…'
        elif self.stage == 'prepare_thread':
            info = '检查中，确认后才会开始复制。'
        elif self.stage == 'scan_thread' and self.kind == '复制文件':
            info = f'已找到 {len(worker.snapshots):,} 个符合条件的文件'
        elif self.stage == 'hash_thread' and self.kind == '复制文件':
            info = window.progress_bar.text()
        elif self.kind == '比较与补齐':
            info = window.status_label.text()
        else:
            info = window.status_bar.currentMessage()
        _fit(self.detail, info or _STAGES[self.stage] + '…')

    def stop(self):
        window, worker = self.current()
        if worker is None or self.stopping:
            return
        self.stopping = True
        if self.stage == 'prepare_thread':
            worker.cancel()
        else:
            window._cancel_operation()
        self.refresh()

    def toggle_pause(self):
        window, worker = self.current()
        if worker is None or self.stopping or not hasattr(worker, 'is_paused'):
            return
        if hasattr(window, '_toggle_pause'):
            window._toggle_pause()
        elif worker.is_paused():
            worker.resume()
        else:
            worker.pause()
        self.refresh()

    def reveal(self):
        window, worker = self.current()
        if worker is None:
            return
        host = window.window()
        if self.kind == '比较与补齐' and host is not window:
            host._show_workspace('diff')
        elif hasattr(window, 'copy_workspace'):
            window._show_workspace('copy')
        if host.isMinimized():
            host.showNormal()
        host.raise_()
        host.activateWindow()


class TaskCenter(QWidget):
    def __init__(self, host):
        super().__init__()
        self.host = host
        self.rows = {}
        body = QVBoxLayout(self)
        body.setContentsMargins(24, 18, 24, 16)
        body.setSpacing(14)
        top = QHBoxLayout()
        top.addWidget(make_header('任务管理', '任务中心',
            '查看各窗口的进度。切换页面或最小化窗口后，任务会继续运行。'), 1)
        history = QPushButton('查看操作历史')
        history.setIcon(icon('history'))
        history.clicked.connect(lambda: host._open_history_window())
        top.addWidget(history)
        body.addLayout(top)
        self.summary = QLabel()
        self.summary.setObjectName('sectionTitle')
        body.addWidget(self.summary)
        self.empty, layout = card('')
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(9)
        layout.addStretch()
        mark = QLabel()
        mark.setPixmap(artwork('tasks', 134, 90))
        layout.addWidget(mark, 0, Qt.AlignmentFlag.AlignHCenter)
        title = QLabel('当前没有运行中的任务')
        title.setStyleSheet('font-size:17px; font-weight:600; color:#142B43;')
        layout.addWidget(title, 0, Qt.AlignmentFlag.AlignHCenter)
        hint = QLabel('从下方开始新任务，或在操作历史中继续未完成的复制和补齐。')
        hint.setObjectName('muted')
        layout.addWidget(hint, 0, Qt.AlignmentFlag.AlignHCenter)
        buttons = QHBoxLayout()
        buttons.setSpacing(10)
        buttons.addStretch()
        for text, glyph, callback in [('复制文件', 'copy', lambda: host._show_workspace('copy')),
                                      ('比较与补齐', 'diff', host._open_diff_window),
                                      ('查找重复文件', 'layers', host._open_multi_dir_dedup)]:
            button = QPushButton(text)
            if glyph == 'copy':
                button.setProperty('role', 'primary')
            button.setIcon(icon(glyph, '#FFFFFF' if glyph == 'copy' else '#506A83', 16))
            button.clicked.connect(callback)
            buttons.addWidget(button)
        buttons.addStretch()
        layout.addSpacing(8)
        layout.addLayout(buttons)
        layout.addStretch()
        body.addWidget(self.empty, 1)
        scroll = QScrollArea()
        self.scroll = scroll
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setStyleSheet('QScrollArea { background: transparent; }')
        inside = QWidget()
        inside.setObjectName('workspace')
        self.entries = QVBoxLayout(inside)
        self.entries.setContentsMargins(0, 0, 6, 0)
        self.entries.setSpacing(12)
        self.entries.setAlignment(Qt.AlignmentFlag.AlignTop)
        scroll.setWidget(inside)
        body.addWidget(scroll, 1)
        self.recent_box, self.recent = card('最近任务')
        self.recent.setContentsMargins(18, 14, 18, 12)
        self.recent.setSpacing(10)
        self.recent_box.hide()
        self.last_snapshot = ()
        body.addWidget(self.recent_box)
        self.timer = QTimer(self)
        self.timer.setInterval(400)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()

    def refresh(self):
        tasks = list(_tasks())
        count = len(tasks)
        caption = '  任务中心' + (f'  ({count})' if count else '')
        if self.host.tasks_btn.text() != caption:
            self.host.tasks_btn.setText(caption)
        if self.host.workspace_stack.currentWidget() is not self:
            return
        self.summary.setText(f'当前任务  ·  {count}')
        self.summary.setVisible(bool(count))
        self.scroll.setVisible(bool(count))
        self.empty.setVisible(not count)
        if self.last_snapshot != tuple(_recent):
            self.last_snapshot = tuple(_recent)
            self.recent_box.setVisible(bool(self.last_snapshot))
            while self.recent.count() > 1:
                old = self.recent.takeAt(1).widget()
                old.hide()
                old.deleteLater()
            for task_id, title, when, summary, folder in self.last_snapshot:
                title = operation_label(title)
                line = QWidget()
                layout = QHBoxLayout(line)
                layout.setContentsMargins(0, 0, 0, 0)
                layout.setSpacing(10)
                layout.addWidget(_task_icon(title))
                title_label = QLabel(title)
                title_label.setMinimumWidth(76)
                title_label.setStyleSheet('font-weight: 600; color:#243F58;')
                layout.addWidget(title_label)
                time_label = QLabel(when)
                time_label.setObjectName('muted')
                time_label.setMinimumWidth(45)
                layout.addWidget(time_label)
                detail = _label()
                detail.setText(summary)
                detail.setToolTip(summary + ('\n' + folder if folder else ''))
                layout.addWidget(detail, 1)
                if folder:
                    from operation_results import open_destination
                    show = QPushButton('打开保存位置')
                    show.setProperty('role', 'ghost')
                    show.setIcon(icon('folder', '#506A83', 16))
                    show.setToolTip(folder)
                    show.clicked.connect(lambda checked=False, dest=folder: open_destination(self, dest))
                    layout.addWidget(show)
                result = QPushButton('查看明细')
                result.setProperty('role', 'tint')
                result.clicked.connect(lambda checked=False, key=task_id: self.host._open_history_window(key))
                layout.addWidget(result)
                self.recent.addWidget(line)
        for key, row in list(self.rows.items()):
            if row.current()[0] is None:
                del self.rows[key]
                self.entries.removeWidget(row.frame)
                row.frame.hide()
                row.frame.deleteLater()
        for window, kind, stage, worker in tasks:
            key = id(worker)
            if key not in self.rows:
                self.rows[key] = TaskRow(self, window, kind, stage, worker)
            self.rows[key].refresh()
