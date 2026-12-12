"""Shared, in-memory operation reports and readable filesystem errors."""
import errno
import os
from collections import Counter

from PyQt6.QtCore import Qt, QUrl, QAbstractTableModel, QModelIndex, QRect
from PyQt6.QtGui import QDesktopServices, QColor, QPainter
from PyQt6.QtWidgets import (
    QApplication, QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QComboBox, QTableView, QHeaderView, QAbstractItemView, QStyledItemDelegate,
    QStyle, QStyleOptionViewItem, QStyleOptionButton, QSizePolicy,
)
from theme import make_header, style_table, icon, card, attach_empty_state
from utils import format_size


_SUCCESS = ('#DFF5EC', '#076D5E')
_WARNING = ('#FFF1D9', '#8B530E')
_ERROR = ('#FCEAE9', '#AD423F')
_NEUTRAL = ('#EAF0F7', '#4A637D')
_STATUS_COLORS = {
    '成功': _SUCCESS, '已完成': _SUCCESS,
    '失败': _ERROR, '未完成': _ERROR,
    '未处理': _WARNING, '部分完成': _WARNING, '未能验证': _WARNING,
}


class ResultBadgeDelegate(QStyledItemDelegate):
    """Draw the state without allocating a QWidget for each table cell."""
    def paint(self, painter, option, index):
        cell = QStyleOptionViewItem(option)
        self.initStyleOption(cell, index)
        state = cell.text
        cell.text = ''
        cell.widget.style().drawControl(QStyle.ControlElement.CE_ItemViewItem, cell, painter, cell.widget)
        painter.save()
        painter.setClipRect(cell.rect)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        font = cell.font
        font.setPixelSize(12)
        font.setBold(True)
        painter.setFont(font)
        width = painter.fontMetrics().horizontalAdvance(state) + 20
        pill = QRect(0, 0, width, 23)
        pill.moveCenter(cell.rect.center())
        bg, fg = _STATUS_COLORS.get(state, _NEUTRAL)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(bg))
        painter.drawRoundedRect(pill, 7, 7)
        painter.setPen(QColor(fg))
        painter.drawText(pill, Qt.AlignmentFlag.AlignCenter, state)
        painter.restore()


class _OutcomeFilter(QPushButton):
    """A keyboard-accessible result filter with a status label and a prominent count."""
    def __init__(self, status, count, size=0):
        self.caption = status + (f'  ·  {format_size(size)}' if size else '')
        self.quantity = f'{count:,}'
        super().__init__(f'{self.caption}  {self.quantity}')
        self.setCheckable(True)
        self.setAutoDefault(False)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(f'仅查看{status}的文件，再次点击显示全部结果')
        self.bg, self.fg = _STATUS_COLORS.get(status, _NEUTRAL)
        self.setStyleSheet('QPushButton { background:#FFFFFF; border:1px solid #DCE5EE; border-radius:10px; '
                           'min-height:66px; max-height:66px; padding:0; }'
                           f'QPushButton:hover, QPushButton:focus {{ border-color:{self.fg}; }}'
                           f'QPushButton:checked {{ border-color:{self.fg}; background:{self.bg}; }}')

    def paintEvent(self, event):
        option = QStyleOptionButton()
        self.initStyleOption(option)
        option.text = ''
        painter = QPainter(self)
        self.style().drawControl(QStyle.ControlElement.CE_PushButton, option, painter, self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(self.fg))
        painter.drawEllipse(14, 16, 7, 7)
        font = painter.font()
        font.setPixelSize(12)
        painter.setFont(font)
        painter.setPen(QColor(self.fg))
        align = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        caption = painter.fontMetrics().elidedText(self.caption, Qt.TextElideMode.ElideRight, self.width() - 36)
        painter.drawText(QRect(27, 9, self.width() - 36, 20), align, caption)
        font.setPixelSize(21)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor('#142B43'))
        if painter.fontMetrics().horizontalAdvance(self.quantity) > self.width() - 22:
            font.setPixelSize(16)
            painter.setFont(font)
        painter.drawText(QRect(13, 29, self.width() - 20, 30), align, self.quantity)
        painter.end()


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


def result_totals(records):
    counts = Counter()
    size = 0
    for row in records:
        status = row.get('status', '未处理')
        counts[status] += 1
        if status == '成功' and isinstance(row.get('size'), int):
            size += row['size']
    return counts, size


def completion_text(records, cancelled=False):
    counts, size = result_totals(records)
    state = summarize_results(records, cancelled).split(' · ', 1)[0]
    parts = [state, f"成功 {counts['成功']:,} 个"]
    if size:
        parts.append(format_size(size))
    for status in ('跳过', '失败', '未处理', '未能验证'):
        if counts[status] or status == '失败':
            parts.append(f'{status} {counts[status]:,}')
    return '  ·  '.join(parts)


def open_destination(parent, folder):
    from PyQt6.QtWidgets import QMessageBox
    if not folder or not os.path.isdir(folder) or not QDesktopServices.openUrl(QUrl.fromLocalFile(folder)):
        QMessageBox.warning(parent, '无法打开保存位置', '请检查文件夹是否已移动，或重新连接目标设备。')


class _ResultModel(QAbstractTableModel):
    columns = ('status', 'path', 'target', 'reason')
    labels = ('结果', '来源文件', '保存位置', '原因与下一步')

    def __init__(self, rows, parent=None):
        super().__init__(parent)
        self.rows = rows

    def set_rows(self, rows):
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.columns)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.labels[section]
        return super().headerData(section, orientation, role)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        key = self.columns[index.column()]
        value = str(self.rows[index.row()].get(key, ''))
        if role == Qt.ItemDataRole.DisplayRole:
            return os.path.basename(value) if key == 'path' else value
        if role == Qt.ItemDataRole.ToolTipRole:
            return value
        if role == Qt.ItemDataRole.ForegroundRole and key == 'status':
            return QColor({'成功': '#147D70', '失败': '#B65349', '未处理': '#9C752F',
                           '未能验证': '#9C752F'}.get(value, '#617786'))
        return None


class OperationResultsDialog(QDialog):
    """The last report remains owned by its window, including after closing this dialog."""
    def __init__(self, title, records, parent=None, retry_callback=None, cancelled=False,
                 destination=None):
        super().__init__(parent)
        self.records = tuple(records)
        self.retry_callback = retry_callback
        self.setWindowTitle('FileFlow · ' + title)
        self.setMinimumSize(800, 500)
        self.resize(1060, 660)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(12)
        counts, size = result_totals(self.records)
        note = ('任务已取消，已完成的操作已记录。' if cancelled else
                '部分文件需要检查，可按结果筛选并查看原因。' if
                counts['失败'] + counts['未处理'] + counts['未能验证'] else
                '任务已完成。点击下方数字可筛选对应的记录。')
        layout.addWidget(make_header('任务结果', title, note))
        metrics = QHBoxLayout()
        metrics.setSpacing(10)
        self.metrics = {}
        self.filter_combo = QComboBox()
        self.filter_combo.addItems(['全部结果', '失败', '未处理', '成功', '跳过', '未能验证'])
        self.filter_combo.setMinimumWidth(116)
        for key in ('成功', '跳过', '失败', '未处理', '未能验证'):
            if key == '未能验证' and not counts[key]:
                continue
            stat = _OutcomeFilter(key, counts[key], size if key == '成功' else 0)
            stat.clicked.connect(lambda active, status=key:
                                 self.filter_combo.setCurrentText(status if active else '全部结果'))
            self.metrics[key] = stat
            metrics.addWidget(stat, 4 if key == '成功' and size else 3)
        layout.addLayout(metrics)
        frame, content = card('')
        content.setContentsMargins(14, 10, 14, 14)
        content.setSpacing(9)
        header = QHBoxLayout()
        heading = QLabel('文件明细')
        heading.setObjectName('sectionTitle')
        header.addWidget(heading)
        self.state = summarize_results(self.records, cancelled).split(' · ', 1)[0]
        self.summary_label = QLabel()
        self.summary_label.setObjectName('muted')
        self.summary_label.setToolTip('成功：操作已完成。跳过：按规则保留，未执行。失败：执行时遇到问题。未处理：尚未执行或任务已取消。')
        header.addWidget(self.summary_label)
        header.addStretch()
        header.addWidget(self.filter_combo)
        content.addLayout(header)
        self.table = QTableView()
        self.result_model = _ResultModel(self.records, self.table)
        self.table.setModel(self.result_model)
        self.table.setWordWrap(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.table.setColumnWidth(0, 94)
        self.table.setColumnWidth(1, 182)
        self.table.setColumnWidth(2, 222)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        style_table(self.table)
        self.table.setItemDelegateForColumn(0, ResultBadgeDelegate(self.table))
        attach_empty_state(self.table, '没有符合条件的文件', '请切换结果分类，或选择「全部结果」。', 'search')
        content.addWidget(self.table, 1)
        layout.addWidget(frame, 1)
        actions = QHBoxLayout()
        copy_button = QPushButton('复制清单文字')
        copy_button.setIcon(icon('copy', '#586D82', 16))
        copy_button.setToolTip('把当前筛选出的所有记录复制到剪贴板，可粘贴到表格或聊天中。不会复制实际文件。')
        copy_button.clicked.connect(self._copy_records)
        actions.addWidget(copy_button)
        open_button = QPushButton('打开所在文件夹')
        open_button.setToolTip('先选中一条记录，再打开这个文件所在的文件夹')
        open_button.setIcon(icon('folder'))
        open_button.clicked.connect(self._open_folder)
        actions.addWidget(open_button)
        actions.addStretch()
        if destination:
            folder_button = QPushButton('打开保存位置')
            folder_button.setIcon(icon('folder'))
            folder_button.setToolTip(destination)
            folder_button.clicked.connect(lambda: open_destination(self, destination))
            actions.addWidget(folder_button)
        self.retry_button = QPushButton('重试失败文件')
        self.retry_button.setToolTip('重试本次任务的所有失败文件，已成功的文件不会重复处理；不受当前筛选影响')
        self.retry_button.setIcon(icon('undo', '#087F72', 16))
        self.retry_button.setEnabled(bool(retry_callback) and any(
            row.get('status') == '失败' for row in self.records))
        self.retry_button.clicked.connect(self._retry)
        actions.addWidget(self.retry_button)
        self.retry_button.setVisible(self.retry_button.isEnabled())
        done = QPushButton('完成')
        done.setMinimumWidth(82)
        done.clicked.connect(self.accept)
        done.setProperty('role', 'primary')
        done.setDefault(True)
        actions.addWidget(done)
        layout.addLayout(actions)
        self.filter_combo.currentTextChanged.connect(self._populate)
        self._populate()

    def _populate(self, *_):
        wanted = self.filter_combo.currentText()
        for status, stat in self.metrics.items():
            stat.setChecked(status == wanted)
        self.visible_records = (self.records if wanted == '全部结果' else
                                [row for row in self.records if row.get('status') == wanted])
        self.result_model.set_rows(self.visible_records)
        self.summary_label.setText(f'{self.state}   ·   当前显示 {len(self.visible_records):,} / {len(self.records):,} 条记录')

    def _copy_records(self):
        lines = ['结果\t来源文件\t保存位置\t原因与下一步']
        lines.extend('\t'.join(str(row.get(key, '')).replace('\n', ' ')
                               for key in ('status', 'path', 'target', 'reason'))
                     for row in self.visible_records)
        QApplication.clipboard().setText('\n'.join(lines))

    def _open_folder(self):
        row = self.table.currentIndex().row()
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
