"""Virtual copy list. Row numbers remain stable when filtering and reporting progress."""
import os
from PyQt6.QtCore import QAbstractTableModel, QModelIndex, Qt, pyqtSignal
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import QTableView
from utils import format_size

Role = Qt.ItemDataRole
Flag = Qt.ItemFlag
Check = Qt.CheckState


class CopyListModel(QAbstractTableModel):
    headers = ('复制', '文件名', '大小', '文件夹内位置', '状态', '来源文件夹')
    selection_changed = pyqtSignal()

    def __init__(self, parent):
        super().__init__(parent)
        self.rows = []
        self.checked = set()
        self.duplicates = set()
        self.status = {}
        self.tips = {}
        self.locked = False

    def load(self, rows):
        self.beginResetModel()
        self.rows = rows
        self.checked = set(range(len(rows)))
        self.status.clear()
        self.tips.clear()
        self.duplicates = set()
        self.endResetModel()

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.headers)

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def headerData(self, section, orientation, role=Role.DisplayRole):
        if role == Role.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return self.headers[section]
        return super().headerData(section, orientation, role)

    def flags(self, index):
        if index.column() == 0:
            return Flag.NoItemFlags if self.locked else Flag.ItemIsUserCheckable | Flag.ItemIsEnabled
        return super().flags(index)

    def data(self, index, role=Role.DisplayRole):
        if not index.isValid():
            return None
        i, col = index.row(), index.column()
        path, size, root = self.rows[i]
        if role == Role.CheckStateRole and col == 0:
            return Check.Checked if i in self.checked else Check.Unchecked
        if role == Role.ToolTipRole:
            return self.tips.get(i, '') if col == 4 else root if col == 5 else path
        if role == Role.BackgroundRole and i in self.duplicates and col < 4:
            return QColor('#F5F1E8')
        if role == Role.TextAlignmentRole:
            if col == 2:
                return Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            if col == 4:
                return Qt.AlignmentFlag.AlignCenter
        if role == Role.ForegroundRole and col == 4:
            return QColor({'失败': '#B65349', '已复制': '#147D70', '同名待确认': '#A87525',
                           '重复': '#A56024', '未处理': '#8A794B'}.get(self.label(i), '#617786'))
        if role != Role.DisplayRole:
            return None
        if col == 1:
            return os.path.basename(path)
        if col == 2:
            return format_size(size)
        if col == 3:
            try:
                return os.path.dirname(os.path.relpath(path, root)) or '.'
            except ValueError:
                return os.path.dirname(path)
        if col == 4:
            return self.label(i)
        if col == 5:
            return os.path.basename(root) or root.replace(':', '_')
        return None

    def label(self, row):
        return self.status.get(row, '重复' if row in self.duplicates else '')

    def setData(self, index, value, role=Role.EditRole):
        if not index.isValid():
            return False
        row = index.row()
        if role == Role.ToolTipRole and index.column() == 4:
            self.tips[row] = value
            return True
        if self.locked or role != Role.CheckStateRole or index.column() != 0:
            return False
        (self.checked.add if value in (Check.Checked, Check.Checked.value) else self.checked.discard)(row)
        self.dataChanged.emit(index, index, [role])
        self.selection_changed.emit()
        return True

    def refresh(self, last_column=0):
        if self.rows:
            self.dataChanged.emit(self.index(0, 0), self.index(len(self.rows)-1, last_column), [])

    def replace_checked(self, rows):
        if self.locked:
            return
        self.checked = set(rows)
        self.refresh()
        self.selection_changed.emit()

    def mark_duplicates(self, rows):
        self.status.clear()
        self.tips.clear()
        self.duplicates = set(rows)
        self.refresh(4)

    def set_status(self, row, text):
        if self.status.get(row) != text:
            self.status[row] = text
            idx = self.index(row, 4)
            self.dataChanged.emit(idx, idx, [Role.DisplayRole, Role.ForegroundRole])


class _Cell:
    """Lightweight item access for code that inspects a specific result cell."""
    def __init__(self, index):
        self.index = index

    def text(self):
        return self.index.data() or ''

    def checkState(self):
        return Check(self.index.data(Role.CheckStateRole))

    def setCheckState(self, state):
        self.index.model().setData(self.index, state, Role.CheckStateRole)

    def setToolTip(self, tip):
        self.index.model().setData(self.index, tip, Role.ToolTipRole)

    def toolTip(self):
        return self.index.data(Role.ToolTipRole)


class CopyList(QTableView):
    def __init__(self):
        super().__init__()
        self.source = CopyListModel(self)
        self.setModel(self.source)
        self.hidden_rows = set()

    def load(self, rows):
        self.show_matches(set())
        self.source.load(rows)

    def show_matches(self, hidden):
        for row in self.hidden_rows - hidden:
            self.setRowHidden(row, False)
        for row in hidden - self.hidden_rows:
            self.setRowHidden(row, True)
        self.hidden_rows = hidden

    def rowCount(self):
        return self.source.rowCount()

    def item(self, row, column):
        idx = self.source.index(row, column)
        return _Cell(idx) if idx.isValid() else None
