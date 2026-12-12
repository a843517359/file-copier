"""Directory drop surfaces that leave all file operations to their controllers."""
import os

from PyQt6.QtCore import Qt, QEvent, pyqtSignal
from PyQt6.QtGui import QPainter
from PyQt6.QtWidgets import (
    QLabel, QLineEdit, QListWidget, QAbstractItemView, QStyle, QStyleOptionFrame,
)


def _directory_paths(mime, single=False):
    """Validate a drop atomically; controllers decide how to merge accepted paths."""
    if not mime.hasUrls() or not mime.urls():
        return [], '请从资源管理器拖入文件夹。'
    urls = mime.urls()
    if single and len(urls) != 1:
        return [], '这里只能设置一个保存位置，请一次拖入一个文件夹。'
    paths = []
    for url in urls:
        if not url.isLocalFile():
            return [], '这里只接受本地文件夹，不能拖入网页或网络链接。'
        path = os.path.abspath(os.path.normpath(url.toLocalFile()))
        if not os.path.isdir(path):
            if os.path.isfile(path):
                return [], '请拖入整个文件夹，不能直接拖入单个文件。'
            return [], '无法打开这个文件夹，可能已被移动或设备未连接。请检查后再拖入。'
        paths.append(path)
    return paths, ''


class _DirectoryDropSurface:
    """Shared hover feedback; no signal from this helper mutates widget content."""

    def _init_directory_drop(self, surface, single=False):
        self._drop_surface = surface
        self._single_directory = single
        self._drop_rejection = ''
        self._directory_hover = False
        self._drop_hint = QLabel(surface)
        self._drop_hint.setObjectName('directoryDropHint')
        self._drop_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._drop_hint.setWordWrap(True)
        self._drop_hint.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._drop_hint.setStyleSheet(
            'QLabel#directoryDropHint { color: #136C58; background: #E8F5EF; '
            'border: 1px dashed #36A185; border-radius: 5px; '
            'padding: 2px 7px; font-size: 11px; font-weight: 600; }')
        self._drop_hint.hide()
        surface.installEventFilter(self)
        self.setAcceptDrops(True)
        surface.setAcceptDrops(True)

    def _show_drop_hint(self, paths):
        self._directory_hover = True
        self._drop_rejection = ''
        self.setProperty('directoryDropActive', True)
        self._drop_hint.setText(
            '松开后设为%s · 不会立即处理文件' % (self.property('directoryDropLabel') or '保存位置')
            if self._single_directory
            else '松开后添加 %d 个文件夹 · 不会立即处理文件' % len(paths))
        self._drop_hint.setGeometry(self._drop_surface.rect().adjusted(2, 2, -2, -2))
        self._drop_hint.show()
        self._drop_hint.raise_()

    def _reset_drop_hint(self):
        self._directory_hover = False
        self.setProperty('directoryDropActive', False)
        self._drop_hint.hide()

    def _reject_drop(self, event, message):
        self._reset_drop_hint()
        event.ignore()
        if message != self._drop_rejection:
            self._drop_rejection = message
            self.drop_rejected.emit(message)

    def _validate_external_drop(self, event):
        if not self.isEnabled():
            return [], '任务正在运行，请等待任务结束后再添加文件夹。'
        if not (event.possibleActions() & Qt.DropAction.CopyAction):
            return [], '请以复制方式拖入文件夹。拖入这里只选择位置，不会移动电脑上的文件夹。'
        return _directory_paths(event.mimeData(), self._single_directory)

    def _accept_external_drag(self, event):
        paths, message = self._validate_external_drop(event)
        if message:
            self._reject_drop(event, message)
            return False
        self._show_drop_hint(paths)
        # A file-manager move gesture must never move the dragged directory.
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()
        return True

    def eventFilter(self, watched, event):
        if watched is self._drop_surface and event.type() == QEvent.Type.Resize:
            self._drop_hint.setGeometry(watched.rect().adjusted(2, 2, -2, -2))
        return super().eventFilter(watched, event)

    def changeEvent(self, event):
        if event.type() == QEvent.Type.EnabledChange and not self.isEnabled():
            self._reset_drop_hint()
        super().changeEvent(event)

    def dragLeaveEvent(self, event):
        self._reset_drop_hint()
        self._drop_rejection = ''
        super().dragLeaveEvent(event)


class DirectoryListWidget(_DirectoryDropSurface, QListWidget):
    """Append candidate directories via a signal while retaining InternalMove."""
    directories_dropped = pyqtSignal(list)
    drop_rejected = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self._init_directory_drop(self.viewport())

    def _is_internal(self, event):
        return event.source() is self or event.source() is self.viewport()

    def dragEnterEvent(self, event):
        self._drop_rejection = ''
        if self._is_internal(event) and self.isEnabled():
            self._reset_drop_hint()
            super().dragEnterEvent(event)
            return
        self._accept_external_drag(event)

    def dragMoveEvent(self, event):
        if self._is_internal(event) and self.isEnabled():
            super().dragMoveEvent(event)
            return
        self._accept_external_drag(event)

    def dropEvent(self, event):
        self._reset_drop_hint()
        if self._is_internal(event) and self.isEnabled():
            super().dropEvent(event)
            return
        paths, message = self._validate_external_drop(event)
        if message:
            self._reject_drop(event, message)
            return
        self._drop_rejection = ''
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()
        self.directories_dropped.emit(paths)


class PathLineEdit(QLineEdit):
    """Preserve the drive and folder name visually, retaining native editing on focus."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.textChanged.connect(self.setToolTip)

    def paintEvent(self, event):
        if not self.text() or self.hasFocus() or self.hasSelectedText():
            return super().paintEvent(event)
        option = QStyleOptionFrame()
        self.initStyleOption(option)
        painter = QPainter(self)
        self.style().drawPrimitive(QStyle.PrimitiveElement.PE_PanelLineEdit, option, painter, self)
        self._draw_path(painter, option)
        painter.end()

    def _draw_path(self, painter, option):
        box = self.style().subElementRect(QStyle.SubElement.SE_LineEditContents, option, self)
        box.adjust(2, 0, -2, 0)
        display = self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideMiddle, box.width())
        painter.setPen(option.palette.text().color())
        painter.drawText(box, Qt.AlignmentFlag.AlignVCenter, display)


class DirectoryLineEdit(_DirectoryDropSurface, PathLineEdit):
    """Read-only compatible directory target; controller owns replacement consent."""
    directory_dropped = pyqtSignal(str)
    drop_rejected = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._init_directory_drop(self, single=True)

    def dragEnterEvent(self, event):
        self._drop_rejection = ''
        self._accept_external_drag(event)

    def dragMoveEvent(self, event):
        self._accept_external_drag(event)

    def dropEvent(self, event):
        self._reset_drop_hint()
        paths, message = self._validate_external_drop(event)
        if message:
            self._reject_drop(event, message)
            return
        self._drop_rejection = ''
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()
        self.directory_dropped.emit(paths[0])
