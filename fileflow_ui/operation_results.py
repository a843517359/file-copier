"""Shared, in-memory operation reports and readable filesystem errors."""
import errno
import os
from collections import Counter

from PyQt6.QtCore import Qt, QUrl
from PyQt6.QtGui import QDesktopServices, QColor
from PyQt6.QtWidgets import (
    QApplication, QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QComboBox, QTableWidget, QTableWidgetItem, QHeaderView, QAbstractItemView,
)
from theme import make_header, style_table, icon


def describe_file_error(error):
    code = getattr(error, 'errno', None)
    windows_code = getattr(error, 'winerror', None)
    if code == errno.ENOSPC or windows_code in (39, 112):
        explanation = '目标磁盘空间不足，请清理空间或选择其他保存位置'
    elif windows_code in (32, 33) or code == errno.EBUSY:
        explanation = '文件正在被其他程序使用，请关闭占用程序后重试'
    elif isinstance(error, FileNotFoundError) or code == errno.ENOENT:
        explanation = '找不到文件或文件夹，可能已被移动，或设备已断开。请检查后重试'
    elif isinstance(error, PermissionError) or code in (errno.EACCES, errno.EPERM):
        explanation = '没有访问权限，文件也可能被占用，或保存位置不允许写入。请关闭相关程序或更换位置后重试'
    elif windows_code in (21, 55, 1167) or code in (errno.ENODEV, errno.ENXIO):
        explanation = '设备未就绪或已断开，请重新连接后重试'
    elif code == errno.ENAMETOOLONG or windows_code == 206:
        explanation = '文件路径过长，请缩短文件夹名或文件名后重试'
    else:
        explanation = '文件操作失败'
    detail = str(error).strip()
    return f'{explanation}\n系统提示：{detail}' if detail else explanation


def summarize_results(records, cancelled=False):
    counts = Counter(row.get('status', '未处理') for row in records)
    if cancelled:
        state = '已取消'
    elif counts['失败'] or counts['未处理'] or counts['未能验证']:
        state = '部分完成' if counts['成功'] else '未完成'
    else:
        state = '已完成'
    summary = (f"{state} · 成功 {counts['成功']} · 跳过 {counts['跳过']}"
               f" · 失败 {counts['失败']} · 未处理 {counts['未处理']}")
    if counts['未能验证']:
        summary += f" · 未能验证 {counts['未能验证']}"
    return summary


class OperationResultsDialog(QDialog):
    """The last report remains owned by its window, including after closing this dialog."""
    def __init__(self, title, records, parent=None, retry_callback=None, cancelled=False):
        super().__init__(parent)
        self.records = [dict(row) for row in records]
        self.retry_callback = retry_callback
        self.setWindowTitle('FileFlow · ' + title)
        self.setMinimumSize(800, 500)
        self.resize(1060, 660)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(12)
        layout.addWidget(make_header('任务结果', title,
                                    '查看每个文件是否完成，以及未完成的原因。解决问题后可重试失败文件。'))
        header = QHBoxLayout()
        self.summary_label = QLabel(summarize_results(self.records, cancelled))
        self.summary_label.setToolTip('成功：操作已完成。跳过：按规则保留，未执行。失败：执行时遇到问题。未处理：尚未执行或任务已取消。')
        header.addWidget(self.summary_label)
        header.addStretch()
        self.filter_combo = QComboBox()
        self.filter_combo.addItems(['全部结果', '失败', '未处理', '成功', '跳过', '未能验证'])
        header.addWidget(self.filter_combo)
        layout.addLayout(header)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(['结果', '来源文件', '保存位置', '原因与下一步'])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.table.setColumnWidth(0, 86)
        self.table.setColumnWidth(1, 250)
        self.table.setColumnWidth(2, 235)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        style_table(self.table)
        layout.addWidget(self.table, 1)
        actions = QHBoxLayout()
        copy_button = QPushButton('复制清单文字')
        copy_button.setToolTip('把当前筛选出的所有记录复制到剪贴板，可粘贴到表格或聊天中。不会复制实际文件。')
        copy_button.clicked.connect(self._copy_records)
        actions.addWidget(copy_button)
        open_button = QPushButton('打开所在文件夹')
        open_button.setToolTip('先选中一条记录，再打开这个文件所在的文件夹')
        open_button.setIcon(icon('folder'))
        open_button.clicked.connect(self._open_folder)
        actions.addWidget(open_button)
        actions.addStretch()
        self.retry_button = QPushButton('重试失败文件')
        self.retry_button.setToolTip('重试本次任务的所有失败文件，已成功的文件不会重复处理；不受当前筛选影响')
        self.retry_button.setProperty('role', 'primary')
        self.retry_button.setEnabled(bool(retry_callback) and any(
            row.get('status') == '失败' for row in self.records))
        self.retry_button.clicked.connect(self._retry)
        actions.addWidget(self.retry_button)
        layout.addLayout(actions)
        self.filter_combo.currentTextChanged.connect(self._populate)
        self._populate()

    def _populate(self, *_):
        wanted = self.filter_combo.currentText()
        self.visible_records = [row for row in self.records
                                if wanted == '全部结果' or row.get('status') == wanted]
        self.table.setRowCount(len(self.visible_records))
        for index, row in enumerate(self.visible_records):
            for column, key in enumerate(('status', 'path', 'target', 'reason')):
                value = str(row.get(key, ''))
                item = QTableWidgetItem(os.path.basename(value) if key == 'path' else value)
                item.setToolTip(value)
                if column == 0:
                    item.setForeground(QColor({'成功': '#147D70', '失败': '#B65349',
                                               '未处理': '#9C752F', '未能验证': '#9C752F'}
                                              .get(item.text(), '#617786')))
                self.table.setItem(index, column, item)

    def _copy_records(self):
        lines = ['结果\t来源文件\t保存位置\t原因与下一步']
        lines.extend('\t'.join(str(row.get(key, '')).replace('\n', ' ')
                               for key in ('status', 'path', 'target', 'reason'))
                     for row in self.visible_records)
        QApplication.clipboard().setText('\n'.join(lines))

    def _open_folder(self):
        row = self.table.currentRow()
        if row < 0 or row >= len(self.visible_records):
            return
        record = self.visible_records[row]
        path = record.get('target') if record.get('status') == '成功' else record.get('path')
        directory = os.path.dirname(path or record.get('path', ''))
        if os.path.isdir(directory):
            QDesktopServices.openUrl(QUrl.fromLocalFile(directory))

    def _retry(self):
        failed = [row for row in self.records if row.get('status') == '失败']
        if self.retry_callback and failed:
            self.accept()
            self.retry_callback(failed)
