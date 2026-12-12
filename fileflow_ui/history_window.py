"""Persistent task list and paged file details for the FileFlow desktop UI."""

import logging
import os
from datetime import datetime

from PyQt6.QtCore import Qt, QTimer, QUrl, pyqtSignal, QRect
from PyQt6.QtGui import QColor, QDesktopServices
from PyQt6.QtWidgets import (
    QApplication, QAbstractItemView, QComboBox, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QMainWindow, QPushButton, QStackedWidget, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget, QStyledItemDelegate, QStyle, QStyleOptionViewItem,
    QPlainTextEdit, QFrame,
)

from app_runtime import APP_NAME
from operation_history import HistoryStore
from operation_results import ResultBadgeDelegate
from transfer_journal import TRANSFER_KINDS, recover_interrupted
from theme import attach_empty_state, card, icon, make_header, style_table
from ui_text import operation_label


def _local_time(value):
    try:
        return datetime.fromisoformat(value).astimezone().strftime('%Y-%m-%d %H:%M:%S')
    except (ValueError, TypeError):
        return str(value)


class _TaskLine(QStyledItemDelegate):
    """Keep operation names and dates readable even when paths are elided."""
    def paint(self, painter, option, index):
        cell = QStyleOptionViewItem(option)
        self.initStyleOption(cell, index)
        if index.column() == 0:
            title, _, detail = cell.text.partition(' ')
        else:
            title, _, detail = cell.text.partition(' · ')
        cell.text = ''
        cell.widget.style().drawControl(QStyle.ControlElement.CE_ItemViewItem, cell, painter, cell.widget)
        painter.save()
        painter.setClipRect(cell.rect)
        x = cell.rect.left() + 12
        width = cell.rect.width() - 24
        center = cell.rect.center().y()
        align = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        font = cell.font
        font.setPixelSize(13)
        font.setBold(index.column() == 1)
        painter.setFont(font)
        painter.setPen(QColor('#142B43'))
        painter.drawText(QRect(x, center - 21, width, 21), align, title)
        font.setPixelSize(12)
        font.setBold(False)
        painter.setFont(font)
        painter.setPen(QColor('#586D82'))
        text = painter.fontMetrics().elidedText(detail, Qt.TextElideMode.ElideMiddle, max(width, 0))
        painter.drawText(QRect(x, center + 1, width, 21), align, text)
        painter.restore()


def _search_box(prompt):
    search = QLineEdit()
    search.setPlaceholderText(prompt)
    search.setClearButtonEnabled(True)
    search.addAction(icon('search', '#63778B', 16), QLineEdit.ActionPosition.LeadingPosition)
    return search


class HistoryWindow(QMainWindow):
    """Retry signals request a fresh preview; this window never runs old paths."""

    retry_requested = pyqtSignal(dict, list)
    TASK_PAGE_SIZE = 100
    RECORD_PAGE_SIZE = 200

    def __init__(self, parent=None, store=None):
        super().__init__(parent, Qt.WindowType.Window)
        self.setWindowTitle('FileFlow · 操作历史')
        self.setMinimumSize(1000, 700)
        self.resize(1180, 820)
        self._store = store
        self._retry_handler = None
        self._task_offset = self._record_offset = 0
        self._current_task = None
        self._signature = None
        self.tasks = []
        self.visible_records = []

        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(24, 18, 24, 16)
        layout.setSpacing(14)
        layout.addWidget(make_header('任务管理', '操作历史',
                                    '查看文件处理结果，继续中断的复制或补齐任务，或重试失败文件。'))
        self.error_label = QLabel()
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet('color:#A14D42;background:#FFF0EB;padding:10px;border-radius:6px;')
        self.error_label.hide()
        layout.addWidget(self.error_label)
        self.pages = QStackedWidget()
        layout.addWidget(self.pages, 1)
        self._build_list()
        self._build_detail()
        self.storage_label = QLabel('记录只保存在本机，双击记录可查看文件明细。')
        self.storage_label.setObjectName('muted')
        self.storage_label.setWordWrap(True)
        self.pages.currentChanged.connect(lambda index: self.storage_label.setVisible(index == 0))
        layout.addWidget(self.storage_label)
        self._filter_timer = QTimer(self)
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(200)
        self._filter_timer.timeout.connect(self._reset_tasks)
        self.search_edit.textChanged.connect(lambda *_: self._filter_timer.start())
        self.kind_combo.currentTextChanged.connect(self._reset_tasks)
        self.state_combo.currentTextChanged.connect(self._reset_tasks)
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(3000)
        self._refresh_timer.timeout.connect(self._refresh_if_changed)
        self._refresh_timer.start()
        self.refresh()

    def _build_list(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        frame, content = card('')
        content.setContentsMargins(16, 14, 16, 12)
        content.setSpacing(12)
        filters = QHBoxLayout()
        filters.setSpacing(9)
        self.search_edit = _search_box('搜索文件夹或记录编号')
        self.search_edit.setToolTip('按文件夹路径或记录编号搜索；用右侧下拉框筛选操作类型和完成情况。')
        filters.addWidget(self.search_edit, 1)
        self.kind_combo = QComboBox()
        self.kind_combo.setMinimumWidth(136)
        self.kind_combo.addItem('全部操作', '')
        for kind in ('文件拷贝', '目录补齐', '删除', '移动', '批量重命名', '重命名撤销'):
            self.kind_combo.addItem(operation_label(kind), kind)
        self.kind_combo.setToolTip('选择要查看的操作类型，不会更改以前的记录。')
        filters.addWidget(self.kind_combo)
        self.state_combo = QComboBox()
        self.state_combo.setMinimumWidth(126)
        self.state_combo.addItems(['全部状态', '已完成', '部分完成', '未完成', '已取消'])
        self.state_combo.setToolTip('按整次操作的完成情况筛选；打开记录可查看每个文件的结果。')
        filters.addWidget(self.state_combo)
        refresh = QPushButton('刷新')
        refresh.setIcon(icon('reset', '#586D82', 16))
        refresh.clicked.connect(self.refresh)
        filters.addWidget(refresh)
        content.addLayout(filters)
        self.task_table = QTableWidget(0, 5)
        self.task_table.setHorizontalHeaderLabels(['执行时间', '操作与文件夹', '状态', '文件处理结果', '操作'])
        self._setup_table(self.task_table)
        self.task_table.verticalHeader().setDefaultSectionSize(60)
        self.task_table.setColumnWidth(0, 119)
        self.task_table.setColumnWidth(1, 231)
        self.task_table.setColumnWidth(2, 96)
        self.task_table.setColumnWidth(4, 103)
        for col in (0, 1):
            self.task_table.setItemDelegateForColumn(col, _TaskLine(self.task_table))
        self.task_table.setItemDelegateForColumn(2, ResultBadgeDelegate(self.task_table))
        self.task_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.task_empty = attach_empty_state(self.task_table, '还没有操作记录', '文件操作完成后，结果会自动保存在这里。', 'history')
        self.task_table.cellDoubleClicked.connect(self._open_task_row)
        self.task_table.cellClicked.connect(lambda row, column: self._open_task_row(row) if column == 4 else None)
        content.addWidget(self.task_table, 1)
        layout.addWidget(frame, 1)
        paging = QHBoxLayout()
        self.task_page_label = QLabel()
        self.task_page_label.setObjectName('muted')
        paging.addWidget(self.task_page_label, 1)
        self.task_previous = QPushButton('上一页')
        self.task_next = QPushButton('下一页')
        self.task_previous.clicked.connect(lambda: self._task_page(-1))
        self.task_next.clicked.connect(lambda: self._task_page(1))
        paging.addWidget(self.task_previous)
        paging.addWidget(self.task_next)
        content.addLayout(paging)
        self.pages.addWidget(page)

    def _build_detail(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(11)
        top = QHBoxLayout()
        back = QPushButton('返回操作列表')
        back.setIcon(icon('undo', '#586D82', 16))
        back.clicked.connect(self.show_list)
        top.addWidget(back)
        self.parent_button = QPushButton('查看上一次操作')
        self.parent_button.setToolTip('打开本次重试之前的那条操作记录。')
        self.parent_button.clicked.connect(self._open_parent)
        top.addWidget(self.parent_button)
        top.addStretch()
        self.resume_button = QPushButton('继续剩余文件')
        self.resume_button.setProperty('role', 'primary')
        self.resume_button.setIcon(icon('play', '#FFFFFF', 16))
        self.resume_button.clicked.connect(self._resume)
        top.addWidget(self.resume_button)
        self.retry_button = QPushButton('重试失败文件')
        self.retry_button.setIcon(icon('reset', '#087F72', 16))
        self.retry_button.clicked.connect(self._retry)
        top.addWidget(self.retry_button)
        layout.addLayout(top)
        frame, info = card('')
        info.setContentsMargins(16, 12, 16, 12)
        info.setSpacing(8)
        line = QHBoxLayout()
        self.detail_title = QLabel()
        self.detail_title.setObjectName('sectionTitle')
        line.addWidget(self.detail_title)
        self.detail_summary = QLabel()
        self.detail_summary.setWordWrap(True)
        self.detail_summary.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.detail_summary.setObjectName('muted')
        line.addWidget(self.detail_summary, 1)
        info.addLayout(line)
        self.detail_paths = QPlainTextEdit()
        self.detail_paths.setReadOnly(True)
        self.detail_paths.setFrameShape(QFrame.Shape.NoFrame)
        self.detail_paths.setTabChangesFocus(True)
        self.detail_paths.setFixedHeight(86)
        self.detail_paths.setStyleSheet('QPlainTextEdit { color:#475F76; background:#F5F8FB; '
                                       'border-radius:7px; padding:2px 6px; font-size:12px; }')
        info.addWidget(self.detail_paths)
        self.retry_hint = QLabel('只重试这次操作中标为「失败」的文件，执行前会检查当前文件和目标位置，再请你确认。'
                                '成功、跳过和未处理的文件不会重试。重试结果另存一条记录，原记录保持不变。')
        self.retry_hint.setObjectName('muted')
        self.retry_hint.setWordWrap(True)
        info.addWidget(self.retry_hint)
        layout.addWidget(frame)
        filters = QHBoxLayout()
        self.record_search = _search_box('搜索文件路径或失败原因')
        self.record_search.setToolTip('搜索本次操作的全部文件，不限于当前页。')
        self.record_search.textChanged.connect(self._reset_records)
        filters.addWidget(self.record_search, 1)
        self.record_status = QComboBox()
        self.record_status.setMinimumWidth(122)
        self.record_status.addItems(['全部结果', '失败', '未处理', '成功', '跳过', '未能验证'])
        self.record_status.setToolTip('「未处理」表示没有执行；「未能验证」表示还无法确认结果，需要重新检查文件。')
        self.record_status.currentTextChanged.connect(self._reset_records)
        filters.addWidget(self.record_status)
        table_frame, content = card('')
        content.setContentsMargins(14, 11, 14, 11)
        content.setSpacing(9)
        content.addLayout(filters)
        self.record_table = QTableWidget(0, 4)
        self.record_table.setHorizontalHeaderLabels(['结果', '原文件', '目标位置', '原因 / 下一步'])
        self._setup_table(self.record_table)
        self.record_table.setColumnWidth(0, 94)
        self.record_table.setColumnWidth(1, 180)
        self.record_table.setColumnWidth(2, 225)
        self.record_table.setItemDelegateForColumn(0, ResultBadgeDelegate(self.record_table))
        self.record_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        attach_empty_state(self.record_table, '当前筛选没有结果', '可切换结果分类或清空搜索条件。', 'search')
        content.addWidget(self.record_table, 1)
        paging = QHBoxLayout()
        self.record_page_label = QLabel()
        self.record_page_label.setObjectName('muted')
        paging.addWidget(self.record_page_label, 1)
        self.record_previous = QPushButton('上一页')
        self.record_next = QPushButton('下一页')
        self.record_previous.clicked.connect(lambda: self._record_page(-1))
        self.record_next.clicked.connect(lambda: self._record_page(1))
        paging.addWidget(self.record_previous)
        paging.addWidget(self.record_next)
        content.addLayout(paging)
        layout.addWidget(table_frame, 1)
        actions = QHBoxLayout()
        copy_button = QPushButton('复制全部结果文字')
        copy_button.setIcon(icon('copy', '#586D82', 16))
        copy_button.setToolTip('将本次操作的全部文件结果复制为文字，可粘贴到表格或聊天；包含其他页和筛选隐藏的文件，不会复制文件本身。')
        copy_button.clicked.connect(self._copy_records)
        actions.addWidget(copy_button)
        open_source = QPushButton('打开原文件夹')
        open_source.setToolTip('打开选中文件原来所在的文件夹；文件移动或重命名后，仍按记录中的原位置查找。')
        open_source.setIcon(icon('folder'))
        open_source.clicked.connect(lambda: self._open_directory(False))
        actions.addWidget(open_source)
        open_target = QPushButton('打开目标文件夹')
        open_target.setIcon(icon('folder_fill', '#087F72', 16))
        open_target.setToolTip('打开选中文件在记录中对应的目标文件夹。')
        open_target.clicked.connect(lambda: self._open_directory(True))
        actions.addWidget(open_target)
        actions.addStretch()
        layout.addLayout(actions)
        self.pages.addWidget(page)

    @staticmethod
    def _setup_table(table):
        table.setWordWrap(False)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        style_table(table)

    def set_retry_handler(self, callback):
        if self._retry_handler is not None:
            try:
                self.retry_requested.disconnect(self._retry_handler)
            except (TypeError, RuntimeError):
                pass
        self._retry_handler = callback
        if callback is not None:
            self.retry_requested.connect(callback)
        self._update_retry_button()

    def _update_retry_button(self):
        task = self._current_task or {}
        connected = self.receivers(self.retry_requested) > 0
        remaining = task.get('counts', {}).get('未处理', 0) if task.get('kind') in TRANSFER_KINDS else 0
        self.resume_button.setVisible(bool(remaining))
        self.resume_button.setEnabled(connected and bool(remaining))
        self.resume_button.setText(f'继续剩余 {remaining:,} 项')
        self.resume_button.setToolTip('仅继续这条记录中所有未处理的文件，包括其他页和筛选隐藏的文件。'
                                      '中断的单个文件会从头复制，已有文件不会自动覆盖。')
        self.retry_hint.setText(
            '继续时只处理未完成的文件，单个文件从头复制。会重新检查来源和目标，再请你确认。'
            '失败文件可单独重试。结果另存一条记录，原记录保持不变。'
            if remaining else
            '只重试这次操作中标为「失败」的文件，执行前会检查当前文件和目标位置，再请你确认。'
            '成功、跳过和未处理的文件不会重试。重试结果另存一条记录，原记录保持不变。')
        self.retry_button.setEnabled(connected and bool(task.get('counts', {}).get('失败')))
        failed = bool(task.get('counts', {}).get('失败'))
        self.retry_button.setVisible(failed)
        self.retry_hint.setVisible(bool(remaining or failed))
        self.retry_button.setToolTip('重试这条记录中的全部失败文件，包含其他页和筛选隐藏的失败文件；检查后再请你确认。'
                                    if connected else '请从主窗口打开「操作历史」后，再重试失败文件。')

    def _error(self, error):
        logging.getLogger(APP_NAME).error('读取操作历史失败: %s', error)
        self.error_label.setText('无法读取操作历史：%s。请确认保存记录的文件夹可访问，再点击「刷新」。' % str(error))
        self.error_label.show()

    def _ensure_store(self):
        if self._store is None:
            self._store = HistoryStore()
        return self._store

    def refresh(self, *_):
        try:
            store = self._ensure_store()
            recover_interrupted(store)
            query = self.search_edit.text().strip()
            kind = self.kind_combo.currentData() or ''
            state = '' if self.state_combo.currentIndex() == 0 else self.state_combo.currentText()
            total = store.count_tasks(query, kind, state)
            if self._task_offset >= total:
                self._task_offset = max(0, ((total - 1) // self.TASK_PAGE_SIZE) * self.TASK_PAGE_SIZE)
            selected_id = None
            previous_row = self.task_table.currentRow()
            if 0 <= previous_row < len(self.tasks):
                selected_id = self.tasks[previous_row]['id']
            self.tasks = store.list_tasks(query, kind, state, self.TASK_PAGE_SIZE, self._task_offset)
            filtered = bool(query or kind or state)
            self.task_table.setProperty('emptyStateTitle', '没有匹配的记录' if filtered else '还没有操作记录')
            self.task_table.setProperty('emptyStateHint', '试试其他关键词或切换筛选条件。' if filtered
                                       else '文件操作完成后，结果会自动保存在这里。')
            self.task_table.setRowCount(len(self.tasks))
            self.task_empty.refresh()
            for row, task in enumerate(self.tasks):
                values = (_local_time(task['completed_at']), operation_label(task['kind']) + ' · ' +
                          (task['target_dir'] or ' / '.join(task['source_dirs']) or '本地文件'),
                          task['state'], task['summary'].split(' · ', 1)[-1],
                          '查看并继续' if task['kind'] in TRANSFER_KINDS
                          and task['counts'].get('未处理') else '查看结果')
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    item.setToolTip(value if column != 1 else '\n'.join(
                        [operation_label(task['kind']), *task['source_dirs'], task['target_dir'], '记录编号：' + task['id']]))
                    if column == 2:
                        item.setForeground(QColor('#147D70' if value == '已完成' else '#A16C35'))
                    elif column == 3:
                        font = item.font()
                        font.setPixelSize(12)
                        item.setFont(font)
                    elif column == 4:
                        item.setForeground(QColor('#087F72'))
                        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                        font = item.font()
                        font.setBold(True)
                        item.setFont(font)
                    self.task_table.setItem(row, column, item)
                if task['id'] == selected_id:
                    self.task_table.selectRow(row)
            self.task_page_label.setText(self._page_text(total, self._task_offset, len(self.tasks), self.TASK_PAGE_SIZE, '条记录'))
            self.task_previous.setEnabled(self._task_offset > 0)
            self.task_next.setEnabled(self._task_offset + len(self.tasks) < total)
            self.error_label.hide()
            self.storage_label.setToolTip(store.path)
            self._signature = self._database_signature()
            self._update_retry_button()
        except Exception as error:
            self._error(error)

    def _database_signature(self):
        if self._store is None:
            return None
        try:
            stat = os.stat(self._store.path)
            return stat.st_mtime_ns, stat.st_size
        except OSError:
            return None

    def _refresh_if_changed(self):
        if self.isVisible() and self._database_signature() != self._signature:
            self.refresh()
        self._update_retry_button()

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()

    def show_list(self):
        self.pages.setCurrentIndex(0)
        self.refresh()

    def _reset_tasks(self, *_):
        self._task_offset = 0
        self.refresh()

    def _task_page(self, direction):
        self._task_offset = max(0, self._task_offset + direction * self.TASK_PAGE_SIZE)
        self.refresh()

    @staticmethod
    def _page_text(total, offset, displayed, page_size, unit):
        start = offset + 1 if displayed else 0
        return '共 %d %s · 当前第 %d–%d 项 · 每页最多 %d 项，搜索和筛选包含所有页' % (
            total, unit, start, offset + displayed, page_size)

    def _open_task_row(self, row, *_):
        if 0 <= row < len(self.tasks):
            self.open_task(self.tasks[row]['id'])

    def open_task(self, task_id):
        try:
            task = self._ensure_store().get_task(task_id, include_records=False)
            if task is None:
                self.error_label.setText('找不到这条操作记录，请返回列表并点击「刷新」。')
                self.error_label.show()
                return
            self._current_task = task
            self._record_offset = 0
            self.record_search.blockSignals(True)
            self.record_search.clear()
            self.record_search.blockSignals(False)
            self.record_status.blockSignals(True)
            self.record_status.setCurrentIndex(0)
            self.record_status.blockSignals(False)
            self.detail_title.setText(operation_label(task['kind']) + ' · ' + _local_time(task['completed_at']))
            self.detail_summary.setText(task['summary'])
            source_dirs = task['source_dirs']
            sources = '\n'.join(source_dirs) or '见下方文件结果'
            lines = ['来源文件夹：' + sources, '目标文件夹：' + (task['target_dir'] or '见下方文件结果'),
                     '开始：' + _local_time(task['started_at']) + '    完成：' + _local_time(task['completed_at']),
                     '记录编号：' + task['id']]
            if task['parent_id']:
                lines.append('上一次操作的记录编号：' + task['parent_id'])
            self.detail_paths.setPlainText('\n'.join(lines))
            self.detail_paths.setToolTip('\n'.join(source_dirs + [task['target_dir']]))
            self.parent_button.setVisible(bool(task['parent_id']))
            self.pages.setCurrentIndex(1)
            self._populate_records()
            self._update_retry_button()
        except Exception as error:
            self._error(error)

    def _open_parent(self):
        if self._current_task and self._current_task.get('parent_id'):
            self.open_task(self._current_task['parent_id'])

    def _reset_records(self, *_):
        self._record_offset = 0
        self._populate_records()

    def _record_page(self, direction):
        self._record_offset = max(0, self._record_offset + direction * self.RECORD_PAGE_SIZE)
        self._populate_records()

    def _populate_records(self):
        if self._current_task is None:
            return
        try:
            task_id = self._current_task['id']
            status = '' if self.record_status.currentIndex() == 0 else self.record_status.currentText()
            query = self.record_search.text().strip()
            total = self._store.count_records(task_id, status=status, query=query)
            self.visible_records = self._store.list_records(task_id, status=status, query=query,
                                                          limit=self.RECORD_PAGE_SIZE,
                                                          offset=self._record_offset)
            self.record_table.setRowCount(len(self.visible_records))
            for row, record in enumerate(self.visible_records):
                for column, key in enumerate(('status', 'path', 'target', 'reason')):
                    value = record.get(key, '')
                    item = QTableWidgetItem(os.path.basename(value) if key == 'path' else value)
                    item.setToolTip(value)
                    if column == 0:
                        item.setForeground(QColor({'成功': '#147D70', '失败': '#B65349'}.get(value, '#71818A')))
                    self.record_table.setItem(row, column, item)
            self.record_page_label.setText(self._page_text(total, self._record_offset, len(self.visible_records), self.RECORD_PAGE_SIZE, '个文件'))
            self.record_previous.setEnabled(self._record_offset > 0)
            self.record_next.setEnabled(self._record_offset + len(self.visible_records) < total)
            self.error_label.hide()
        except Exception as error:
            self._error(error)

    def _copy_records(self):
        if self._current_task is None:
            return
        try:
            task = self._current_task
            rows = self._store.all_records(task['id'])
            lines = [operation_label(task['kind']) + ' · ' + task['summary'], '记录编号：' + task['id'],
                     '来源文件夹：' + ' / '.join(task['source_dirs']), '目标文件夹：' + task['target_dir'],
                     '结果\t原文件\t目标位置\t原因 / 下一步']
            lines.extend('\t'.join(str(row.get(key, '')).replace('\r', ' ').replace('\n', ' ').replace('\t', ' ')
                                   for key in ('status', 'path', 'target', 'reason')) for row in rows)
            QApplication.clipboard().setText('\n'.join(lines))
            self.record_page_label.setText('已将全部 %d 个文件的结果复制为文字，包含其他页和筛选隐藏的文件。' % len(rows))
        except Exception as error:
            self._error(error)

    def _open_directory(self, target):
        row = self.record_table.currentRow()
        if not 0 <= row < len(self.visible_records):
            self.record_page_label.setText('请先在列表中点击一个文件，再打开它的文件夹。')
            return
        record = self.visible_records[row]
        path = record.get('target' if target else 'path', '')
        directory = path if os.path.isdir(path) else os.path.dirname(path)
        if directory and os.path.isdir(directory):
            QDesktopServices.openUrl(QUrl.fromLocalFile(directory))
        else:
            self.record_page_label.setText('找不到这个文件夹。请确认文件夹是否已移动，或重新连接移动硬盘、网络共享后再试。')

    def _retry(self):
        self._request_records('失败')

    def _resume(self):
        self._request_records('未处理')

    def _request_records(self, status):
        if self._current_task is None or self.receivers(self.retry_requested) == 0:
            return
        try:
            task = self._store.get_task(self._current_task['id'], include_records=False)
            if task is None:
                return
            if status == '未处理':
                if task['kind'] not in TRANSFER_KINDS:
                    return
                task['resume_pending'] = True
            rows = self._store.all_records(task['id'], status=status)
            if rows:
                self.retry_requested.emit(task, rows)
        except Exception as error:
            self._error(error)
