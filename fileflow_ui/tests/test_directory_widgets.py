import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtCore import Qt, QMimeData, QPoint, QPointF, QUrl
from PyQt6.QtGui import QDragEnterEvent, QDragMoveEvent, QDragLeaveEvent, QDropEvent
from PyQt6.QtWidgets import QApplication, QListWidget
from directory_widgets import DirectoryListWidget, DirectoryLineEdit


class InternalDropEvent(QDropEvent):
    """Native events know their QDrag source; direct test events provide it here."""
    def __init__(self, mime, source):
        super().__init__(QPointF(10, 10), Qt.DropAction.MoveAction, mime,
                         Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        self._source_widget = source

    def source(self):
        return self._source_widget


class DirectoryWidgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.first = self.root / 'first'
        self.second = self.root / 'second'
        self.first.mkdir()
        self.second.mkdir()
        self.file = self.root / 'document.txt'
        self.file.write_text('data')
        self.widgets = []

    def tearDown(self):
        for widget in self.widgets:
            widget.close()
            widget.deleteLater()
        self.app.processEvents()
        self.temp.cleanup()

    def make_widget(self, kind):
        widget = kind()
        widget.resize(500, 90)
        widget.show()
        self.widgets.append(widget)
        self.app.processEvents()
        return widget

    def mime(self, *paths):
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(path)) for path in paths])
        return mime

    def event(self, kind, mime, actions=None):
        actions = actions if actions is not None else Qt.DropAction.CopyAction | Qt.DropAction.MoveAction
        point = QPointF(15, 15) if kind is QDropEvent else QPoint(15, 15)
        event = kind(point, actions, mime, Qt.MouseButton.LeftButton,
                     Qt.KeyboardModifier.NoModifier)
        # Qt borrows the MIME pointer; direct events must retain its owner.
        event._test_mime = mime
        return event

    def test_source_accepts_multiple_directories_without_mutating_or_deduplicating(self):
        widget = self.make_widget(DirectoryListWidget)
        widget.addItem('existing')
        received = []
        widget.directories_dropped.connect(received.append)
        mime = self.mime(self.first, self.second, self.first)
        enter = self.event(QDragEnterEvent, mime)
        widget.dragEnterEvent(enter)
        self.assertTrue(enter.isAccepted())
        self.assertEqual(enter.dropAction(), Qt.DropAction.CopyAction)
        self.assertTrue(widget.property('directoryDropActive'))
        self.assertIn('3 个文件夹', widget._drop_hint.text())
        self.assertIn('不会立即处理文件', widget._drop_hint.text())
        drop = self.event(QDropEvent, mime)
        widget.dropEvent(drop)
        self.assertTrue(drop.isAccepted())
        self.assertEqual(received, [[str(self.first), str(self.second), str(self.first)]])
        self.assertEqual(widget.count(), 1)
        self.assertEqual(widget.item(0).text(), 'existing')
        self.assertFalse(widget.property('directoryDropActive'))

    def test_read_only_target_emits_candidate_but_preserves_existing_text(self):
        widget = self.make_widget(DirectoryLineEdit)
        widget.setReadOnly(True)
        widget.setText(str(self.first))
        received = []
        widget.directory_dropped.connect(received.append)
        mime = self.mime(self.second)
        enter = self.event(QDragEnterEvent, mime)
        widget.dragEnterEvent(enter)
        self.assertTrue(enter.isAccepted())
        self.assertIn('设为保存位置', widget._drop_hint.text())
        drop = self.event(QDropEvent, mime)
        widget.dropEvent(drop)
        self.assertEqual(received, [str(self.second)])
        self.assertEqual(widget.text(), str(self.first))
        self.assertTrue(widget.isReadOnly())

    def test_multiple_targets_rejected_as_one_atomic_operation(self):
        widget = self.make_widget(DirectoryLineEdit)
        rejected, received = [], []
        widget.drop_rejected.connect(rejected.append)
        widget.directory_dropped.connect(received.append)
        mime = self.mime(self.first, self.second)
        event = self.event(QDragEnterEvent, mime)
        widget.dragEnterEvent(event)
        self.assertFalse(event.isAccepted())
        self.assertIn('一次拖入一个文件夹', rejected[-1])
        widget.dropEvent(self.event(QDropEvent, mime))
        self.assertEqual(received, [])
        self.assertEqual(len(rejected), 1)

    def test_file_and_missing_path_reject_the_whole_source_batch(self):
        widget = self.make_widget(DirectoryListWidget)
        rejected, received = [], []
        widget.drop_rejected.connect(rejected.append)
        widget.directories_dropped.connect(received.append)
        for path, expected in [(self.file, '文件夹'), (self.root / 'missing', '无法打开')]:
            event = self.event(QDragEnterEvent, self.mime(self.first, path))
            widget.dragEnterEvent(event)
            self.assertFalse(event.isAccepted())
            self.assertIn(expected, rejected[-1])
        self.assertEqual(received, [])
        self.assertEqual(widget.count(), 0)

    def test_remote_url_and_plain_text_have_actionable_messages(self):
        widget = self.make_widget(DirectoryLineEdit)
        rejected = []
        widget.drop_rejected.connect(rejected.append)
        mime = QMimeData()
        mime.setUrls([QUrl('https://example.com/files')])
        event = self.event(QDragEnterEvent, mime)
        widget.dragEnterEvent(event)
        self.assertFalse(event.isAccepted())
        self.assertIn('网络链接', rejected[-1])
        text = QMimeData()
        text.setText(str(self.first))
        event = self.event(QDragEnterEvent, text)
        widget.dragEnterEvent(event)
        self.assertFalse(event.isAccepted())
        self.assertIn('资源管理器', rejected[-1])

    def test_hover_clears_on_leave_disable_and_rejected_drop(self):
        for kind in (DirectoryListWidget, DirectoryLineEdit):
            widget = self.make_widget(kind)
            mime = self.mime(self.first)
            widget.dragEnterEvent(self.event(QDragEnterEvent, mime))
            self.assertTrue(widget._drop_hint.isVisible())
            widget.resize(570, 100)
            self.app.processEvents()
            self.assertEqual(widget._drop_hint.geometry(), widget._drop_surface.rect().adjusted(2, 2, -2, -2))
            widget.dragLeaveEvent(QDragLeaveEvent())
            self.assertFalse(widget._drop_hint.isVisible())
            widget.dragMoveEvent(self.event(QDragMoveEvent, mime))
            self.assertTrue(widget._drop_hint.isVisible())
            widget.setEnabled(False)
            self.assertFalse(widget._drop_hint.isVisible())
            rejected = []
            widget.drop_rejected.connect(rejected.append)
            event = self.event(QDropEvent, mime)
            widget.dropEvent(event)
            self.assertFalse(event.isAccepted())
            self.assertIn('任务正在运行', rejected[-1])

    def test_move_only_external_drop_is_rejected_to_avoid_moving_directories(self):
        widget = self.make_widget(DirectoryListWidget)
        rejected = []
        widget.drop_rejected.connect(rejected.append)
        event = self.event(QDropEvent, self.mime(self.first), Qt.DropAction.MoveAction)
        widget.dropEvent(event)
        self.assertFalse(event.isAccepted())
        self.assertIn('不会移动电脑上的文件夹', rejected[-1])
        self.assertTrue(self.first.is_dir())

    def test_internal_model_drop_is_delegated_to_qlistwidget(self):
        widget = self.make_widget(DirectoryListWidget)
        widget.addItems(['first', 'second'])
        mime = widget.model().mimeData([widget.model().index(0, 0)])
        self.assertTrue(mime.hasFormat('application/x-qabstractitemmodeldatalist'))
        received = []
        widget.directories_dropped.connect(received.append)
        event = InternalDropEvent(mime, widget)
        with patch.object(QListWidget, 'dropEvent') as native_drop:
            widget.dropEvent(event)
        native_drop.assert_called_once_with(event)
        self.assertEqual(received, [])
        self.assertEqual(widget.dragDropMode(), QListWidget.DragDropMode.InternalMove)
        self.assertEqual(widget.defaultDropAction(), Qt.DropAction.MoveAction)

    def test_external_model_payload_never_inserts_items(self):
        widget = self.make_widget(DirectoryListWidget)
        mime = QMimeData()
        mime.setData('application/x-qabstractitemmodeldatalist', b'untrusted')
        event = self.event(QDropEvent, mime)
        widget.dropEvent(event)
        self.assertFalse(event.isAccepted())
        self.assertEqual(widget.count(), 0)

    def test_native_event_dispatch_reaches_list_viewport_drop_surface(self):
        widget = self.make_widget(DirectoryListWidget)
        received = []
        widget.directories_dropped.connect(received.append)
        mime = self.mime(self.first, self.second)
        enter = self.event(QDragEnterEvent, mime)
        self.app.sendEvent(widget.viewport(), enter)
        self.assertTrue(enter.isAccepted())
        move = self.event(QDragMoveEvent, mime)
        self.app.sendEvent(widget.viewport(), move)
        self.assertTrue(move.isAccepted())
        drop = self.event(QDropEvent, mime)
        self.app.sendEvent(widget.viewport(), drop)
        self.assertTrue(drop.isAccepted())
        self.assertEqual(received, [[str(self.first), str(self.second)]])
        self.assertEqual(widget.count(), 0)


if __name__ == '__main__':
    unittest.main()
