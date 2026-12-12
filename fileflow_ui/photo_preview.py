"""On-demand photo previews. The GUI only handles drawing and navigation."""
from collections import OrderedDict
import io
import os
import subprocess
import weakref

from PyQt6 import sip
from PyQt6.QtCore import (QEvent, QObject, QRect, QRunnable, Qt,
                          QThreadPool, QTimer, pyqtSignal, pyqtSlot)
from PyQt6.QtGui import (QColor, QImage, QKeySequence, QPainter, QPainterPath,
                         QPixmap, QPen, QShortcut)
from PyQt6.QtWidgets import (QAbstractButton, QApplication, QDialog, QHBoxLayout,
                             QLabel, QMessageBox, QPushButton, QSizePolicy,
                             QStyledItemDelegate, QStyleOptionViewItem,
                             QToolTip, QVBoxLayout, QWidget)

from file_identity import snapshot_file, same_snapshot, snapshot_from_stat
from theme import icon


RAW_EXTENSIONS = frozenset({
    '.raw', '.cr2', '.cr3', '.crw', '.nef', '.nrw', '.arw', '.sr2', '.srf',
    '.dng', '.raf', '.rw2', '.orf', '.pef', '.srw', '.rwl', '.3fr', '.iiq',
})
PHOTO_EXTENSIONS = RAW_EXTENSIONS | frozenset({
    '.jpg', '.jpeg', '.jfif', '.jpe', '.png', '.gif', '.bmp', '.webp',
    '.tif', '.tiff', '.heic', '.heif', '.avif',
})


def is_photo(path):
    return bool(path) and os.path.splitext(path)[1].casefold() in PHOTO_EXTENSIONS


def _open_photo(path):
    if os.name != 'nt':
        return open(path, 'rb')
    # A background thumbnail must never keep a rename or move from succeeding.
    import msvcrt
    import win32file
    handle = win32file.CreateFile(
        path, win32file.GENERIC_READ, win32file.FILE_SHARE_READ |
        win32file.FILE_SHARE_WRITE | win32file.FILE_SHARE_DELETE,
        None, win32file.OPEN_EXISTING, win32file.FILE_FLAG_OPEN_REPARSE_POINT, None)
    try:
        descriptor = msvcrt.open_osfhandle(int(handle), os.O_RDONLY | os.O_BINARY)
        handle.Detach()  # the descriptor now owns the Windows handle
        return os.fdopen(descriptor, 'rb')
    finally:
        if int(handle):
            handle.Close()


def _scaled_image(source, edge, formats):
    from PIL import Image, ImageOps
    with Image.open(source, formats=formats) as image:
        # Bound decoded memory. JPEG draft sampling is applied before decoding.
        if image.width * image.height > 90_000_000:
            raise ValueError('图片像素过多')
        image.draft('RGB', (edge, edge))
        if image.width * image.height > 40_000_000:
            raise ValueError('图片像素过多')
        image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
        result = ImageOps.exif_transpose(image).convert('RGBA')
        return QImage(result.tobytes(), result.width, result.height,
                      result.width * 4, QImage.Format.Format_RGBA8888).copy()


def _embedded_image(stream, edge):
    """Prefer embedded JPEGs in camera files. Never read an entire large RAW."""
    stream.seek(0)
    data = stream.read(8 * 1024 * 1024)
    best = None
    start = 0
    for _ in range(8):
        start = data.find(b'\xff\xd8\xff', start)
        if start < 0:
            break
        try:
            image = _scaled_image(io.BytesIO(data[start:]), edge, ('JPEG',))
            if best is None or max(image.width(), image.height()) > max(best.width(), best.height()):
                best = image
            if max(best.width(), best.height()) >= edge:
                break
        except (ValueError, OSError, SyntaxError):
            pass
        start += 3
    return best


def _decode(path, edge):
    """Decode to a detached, thread-safe image. Never operate on Qt widgets here."""
    before = snapshot_file(path)
    with _open_photo(path) as stream:
        if not same_snapshot(before, snapshot_from_stat(os.fstat(stream.fileno()))):
            return None
        image = None
        if os.path.splitext(path)[1].casefold() in RAW_EXTENSIONS:
            image = _embedded_image(stream, edge)
        if image is None:
            stream.seek(0)
            image = _scaled_image(stream, edge, ('JPEG', 'PNG', 'TIFF', 'BMP', 'WEBP', 'GIF', 'AVIF'))
    return image if same_snapshot(before, snapshot_file(path)) else None


_THUMB = 128
_LARGE = 2048
_WAITING = object()


class _DecodeJob(QRunnable):
    def __init__(self, key, owner):
        super().__init__()
        self.key = key
        self.owner = owner

    def run(self):
        _, path, edge = self.key
        try:
            result = _decode(path, edge)
        except Exception:
            # Missing files, damaged images and unavailable codecs use a fallback.
            result = None
        try:
            self.owner.decoded.emit(self.key, result)
        except RuntimeError:
            pass  # QApplication has already shut down.


class _PreviewCache(QObject):
    """A bounded memory-only cache and two readers shared by all windows."""
    decoded = pyqtSignal(object, object)

    def __init__(self, app):
        super().__init__(app)
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(2)
        self.queue = OrderedDict()
        self.active = {}
        self.images = {size: OrderedDict() for size in (_THUMB, _LARGE)}
        self.decoded.connect(self._finished, Qt.ConnectionType.QueuedConnection)

    def get(self, scope, path, edge, target, cell):
        key = (scope, path, edge)
        images = self.images[edge]
        if key in images:
            images.move_to_end(key)
            return images[key]
        if key in self.active:
            self.active[key][target] = cell
        else:
            self.queue.setdefault(key, weakref.WeakKeyDictionary())[target] = cell
            self.queue.move_to_end(key)
            # Prefer the current preview and newly visible rows after scrolling.
            if len(self.queue) > 192:
                stale = next((k for k in self.queue if k[2] == _THUMB), next(iter(self.queue)))
                self.queue.pop(stale)
            self._pump()
        return _WAITING

    @staticmethod
    def _needed(widget, key, cell):
        if sip.isdeleted(widget) or not widget.isVisible():
            return False
        if cell is None:
            return widget.path == key[1] and not widget.visibleRegion().isEmpty()
        delegate = widget._photo_delegate
        return (key[0] is delegate.scope and key[1] == delegate._photo(*cell)
                and widget.viewport().rect().intersects(widget.visualRect(widget.model().index(*cell))))

    def _pump(self):
        while self.queue and len(self.active) < 2:
            key = next((k for k in reversed(self.queue) if k[2] == _LARGE),
                       next(reversed(self.queue)))
            listeners = self.queue.pop(key)
            if not any(self._needed(w, key, cell) for w, cell in listeners.items()):
                continue
            self.active[key] = listeners
            self.pool.start(_DecodeJob(key, self))

    @pyqtSlot(object, object)
    def _finished(self, key, image):
        images = self.images[key[2]]
        images[key] = QPixmap.fromImage(image) if image is not None else None
        if len(images) > (256 if key[2] == _THUMB else 2):
            images.popitem(last=False)
        for widget, cell in self.active.pop(key).items():
            if not self._needed(widget, key, cell):
                continue
            if cell is None:
                widget.update()
            else:
                widget.viewport().update(widget.visualRect(widget.model().index(*cell)))
        self._pump()


def _load(scope, path, edge, target, cell=None):
    app = QApplication.instance()
    if not hasattr(app, '_photo_cache'):
        app._photo_cache = _PreviewCache(app)
    return app._photo_cache.get(scope, path, edge, target, cell)


def _draw_thumbnail(painter, rect, image, selected=False):
    painter.save()
    painter.setRenderHints(QPainter.RenderHint.Antialiasing |
                           QPainter.RenderHint.SmoothPixmapTransform)
    clip = QPainterPath()
    clip.addRoundedRect(float(rect.x()), float(rect.y()), float(rect.width()),
                        float(rect.height()), 5, 5)
    painter.fillPath(clip, QColor('#E6EFF0'))
    if isinstance(image, QPixmap):
        size = image.size().scaled(rect.size(), Qt.AspectRatioMode.KeepAspectRatioByExpanding)
        area = QRect(rect.topLeft(), size)
        area.moveCenter(rect.center())
        painter.save()
        painter.setClipPath(clip, Qt.ClipOperation.IntersectClip)
        painter.drawPixmap(area, image)
        painter.restore()
    else:
        painter.setPen(QColor('#526579'))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, '…' if image is _WAITING else '预览')
    if selected:
        painter.setPen(QPen(QColor('#128576'), 2))
        painter.drawPath(clip)
    painter.restore()


class _Thumbnail(QAbstractButton):
    def __init__(self, scope, path, size):
        super().__init__()
        self.setFixedSize(size, size)
        self.scope = scope
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.set_path(path)

    def set_path(self, path):
        self.path = path
        self.setAccessibleName('预览 ' + os.path.basename(path))
        self.setToolTip('点击放大图片\n' + path)
        self.update()

    def paintEvent(self, event):
        pixmap = _load(self.scope, self.path, _THUMB, self)
        painter = QPainter(self)
        _draw_thumbnail(painter, self.rect().adjusted(2, 2, -2, -2), pixmap,
                        self.isChecked() or self.hasFocus() or self.underMouse())
        painter.end()


class _Canvas(QWidget):
    def __init__(self):
        super().__init__()
        self.scope = object()
        self.path = ''
        self.setMinimumHeight(180)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHints(QPainter.RenderHint.Antialiasing |
                               QPainter.RenderHint.SmoothPixmapTransform)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor('#172B37'))
        painter.drawRoundedRect(self.rect(), 9, 9)
        image = _load(self.scope, self.path, _LARGE, self)
        if isinstance(image, QPixmap):
            bounds = self.rect().adjusted(8, 8, -8, -8)
            size = image.size().scaled(bounds.size(), Qt.AspectRatioMode.KeepAspectRatio)
            area = QRect(bounds.topLeft(), size)
            area.moveCenter(bounds.center())
            painter.drawPixmap(area, image)
        else:
            painter.setPen(QColor('#E2EDEE'))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter,
                             '正在加载照片…' if image is _WAITING else
                             '无法预览这张照片\n请检查文件是否存在，或在所在文件夹中用专业软件打开。')
        painter.end()


class PhotoPreviewDialog(QDialog):
    """Read-only browsing, independent of the table's check states."""
    def __init__(self, paths, index, parent=None):
        super().__init__(parent)
        self.paths = paths
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle('照片预览')
        self.setMinimumSize(570, 390)
        available = self.screen().availableGeometry()
        self.resize(min(1050, int(available.width() * .84)),
                    min(790, int(available.height() * .83)))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(11)
        header = QHBoxLayout()
        details = QVBoxLayout()
        self.name = QLabel()
        self.name.setObjectName('sectionTitle')
        self.location = QLabel()
        self.location.setObjectName('muted')
        for label in (self.name, self.location):
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            details.addWidget(label)
        header.addLayout(details, 1)
        self.counter = QLabel()
        self.counter.setObjectName('badge')
        header.addWidget(self.counter)
        locate = QPushButton('定位原文件')
        locate.setIcon(icon('folder'))
        locate.clicked.connect(self._locate)
        header.addWidget(locate)
        layout.addLayout(header)
        self.canvas = _Canvas()
        layout.addWidget(self.canvas, 1)
        filmstrip = QHBoxLayout()
        self.previous = QPushButton('上一张')
        self.next = QPushButton('下一张')
        self.previous.clicked.connect(lambda: self._show_at(self.index - 1))
        self.next.clicked.connect(lambda: self._show_at(self.index + 1))
        filmstrip.addWidget(self.previous)
        filmstrip.addStretch()
        self.thumbs = []
        for _ in range(5):
            thumb = _Thumbnail(self.canvas.scope, '', 54)
            thumb.setCheckable(True)
            thumb.clicked.connect(lambda checked, button=thumb: self._show_at(button.index))
            self.thumbs.append(thumb)
            filmstrip.addWidget(thumb)
        filmstrip.addStretch()
        filmstrip.addWidget(self.next)
        layout.addLayout(filmstrip)
        QShortcut(QKeySequence(Qt.Key.Key_Left), self).activated.connect(self.previous.click)
        QShortcut(QKeySequence(Qt.Key.Key_Right), self).activated.connect(self.next.click)
        self._show_at(index)

    def _show_at(self, index):
        if not 0 <= index < len(self.paths):
            return
        self.index = index
        self.counter.setText(f'{index + 1} / {len(self.paths)}')
        self.previous.setEnabled(index > 0)
        self.next.setEnabled(index + 1 < len(self.paths))
        self.canvas.path = self.paths[index]
        self.canvas.update()
        self._refresh_labels()
        offset = max(0, min(index - 2, len(self.paths) - len(self.thumbs)))
        for position, thumb in enumerate(self.thumbs, offset):
            thumb.setVisible(position < len(self.paths))
            if position >= len(self.paths):
                continue
            thumb.index = position
            thumb.set_path(self.paths[position])
            thumb.setChecked(position == index)

    def _refresh_labels(self):
        path = self.canvas.path
        for label, value in ((self.name, os.path.basename(path)),
                             (self.location, os.path.dirname(path))):
            label.setToolTip(path)
            label.setText(label.fontMetrics().elidedText(
                value, Qt.TextElideMode.ElideMiddle, max(120, self.width() - 285)))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, 'index'):
            self._refresh_labels()

    def _locate(self):
        try:
            subprocess.Popen(['explorer', '/select,', os.path.normpath(self.canvas.path)])
        except OSError as error:
            QMessageBox.warning(self, '无法打开所在文件夹', str(error))


def add_group_thumbnail(layout, path, album, live=None):
    """Group rows are scroll widgets rather than standard item views."""
    if not is_photo(path) or not os.path.isabs(path):
        return
    button = _Thumbnail(object(), path, 44)

    def browse():
        paths = [p for row, p in album.items() if is_photo(p) and (live is None or row in live)]
        if path in paths:
            PhotoPreviewDialog(paths, paths.index(path), button.window()).open()

    button.clicked.connect(browse)
    layout.addWidget(button)


class _PhotoDelegate(QStyledItemDelegate):
    """Decorate only painted cells. No extra table items or check state signals."""
    def __init__(self, table, name_column, get_entry, side_columns):
        super().__init__(table)
        self.table = table
        self.get_entry = get_entry
        self.sides = dict(zip(side_columns, ('path_a', 'path_b')))
        self.columns = tuple(side_columns) or (name_column,)
        self.scope = object()
        self._painted = False
        self.pressed = None
        for column in self.columns:
            table.setItemDelegateForColumn(column, self)
        table.viewport().installEventFilter(self)
        table.model().modelReset.connect(self._reset)
        table.model().rowsRemoved.connect(self._reset)
        table.model().rowsInserted.connect(self._reset)
        table.model().dataChanged.connect(self._changed)

    def _reset(self, *_):
        self.scope = object()
        self.pressed = None
        self._painted = False

    def _changed(self, start, end, *_):
        if self._painted and any(start.column() <= c <= end.column() for c in self.columns):
            self._reset()

    def _photo(self, row, column):
        if column not in self.columns:
            return None
        try:
            entry = self.get_entry(row)
            if self.sides:
                if entry.get('scan_failure'):
                    return None
                entry = entry.get(self.sides[column])
            return entry if is_photo(entry) and os.path.isabs(entry) else None
        except (AttributeError, KeyError, IndexError, TypeError):
            return None  # table is being rebuilt or sorted

    @staticmethod
    def _area(cell):
        return QRect(cell.left() + 7, cell.center().y() - 15, 31, 31)

    def paint(self, painter, option, index):
        path = self._photo(index.row(), index.column())
        if not path or option.rect.width() < 45:
            return super().paint(painter, option, index)
        cell = QStyleOptionViewItem(option)
        cell.rect = cell.rect.adjusted(39, 0, 0, 0)
        super().paint(painter, cell, index)
        self._painted = True
        image = _load(self.scope, path, _THUMB, self.table, (index.row(), index.column()))
        _draw_thumbnail(painter, self._area(option.rect), image)

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind not in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease,
                         QEvent.Type.MouseButtonDblClick, QEvent.Type.ToolTip):
            return False
        if kind != QEvent.Type.ToolTip and event.button() != Qt.MouseButton.LeftButton:
            return False
        index = self.table.indexAt(event.pos())
        rect = self.table.visualRect(index)
        path = (self._photo(index.row(), index.column())
                if rect.width() >= 45 and self._area(rect).contains(event.pos()) else None)
        if kind == QEvent.Type.MouseButtonRelease:
            pressed, self.pressed = self.pressed, None
            if not pressed:
                return False
            if pressed == path:
                self._browse(index)
            return True
        if not path:
            return False
        if kind == QEvent.Type.ToolTip:
            QToolTip.showText(event.globalPos(), '点击放大图片\n' + path, watched)
        elif kind == QEvent.Type.MouseButtonPress:
            self.pressed = path
        return True

    def _browse(self, index):
        # Show the clicked photo immediately, even with hundreds of thousands
        # of scanned files. Walk only the filtered list in short GUI batches.
        selected = index.row(), index.column()
        opening = self._photo(*selected)
        if not opening:
            return
        scope = self.scope
        dialog = PhotoPreviewDialog([opening], 0, self.table.window())
        dialog.open()
        timer = QTimer(dialog)
        count = self.table.model().rowCount()
        first = 0
        photos = []
        current = None

        def collect():
            nonlocal first, current
            if not dialog.isVisible() or sip.isdeleted(self.table) or self.scope is not scope:
                timer.stop()
                dialog._show_at(0)
                return
            last = min(first + 700, count)
            for row in range(first, last):
                if self.table.isRowHidden(row):
                    continue
                for column in self.columns:
                    path = self._photo(row, column)
                    if path:
                        if (row, column) == selected:
                            current = len(photos)
                        photos.append(path)
            first = last
            if last >= count:
                timer.stop()
                if current is not None and opening == photos[current]:
                    dialog.paths = photos
                    dialog._show_at(current)
                else:
                    dialog._show_at(0)

        dialog.counter.setText('整理列表中…')
        timer.timeout.connect(collect)
        timer.start(0)
        collect()


def attach_photo_previews(table, name_column, get_entry, side_columns=()):
    table._photo_delegate = _PhotoDelegate(table, name_column, get_entry, side_columns)
