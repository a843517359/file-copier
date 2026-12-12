"""Photo filtering, safe background decoding and read-only preview controls."""
import io
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PIL import Image
from PyQt6.QtCore import QEvent, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from dedup import DuplicateDialog, MultiDirDedupWindow
from diff import DiffCompareThread, DiffWindow, STATUS_ONLY_IN_A, STATUS_CONTENT_DIFF, COL_DIR_B
from main import FileCopierWindow
import photo_preview as photos
from rename import RenamePreviewDialog, _IMAGE_EXTENSIONS


class PhotoTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, FILE_COPY_TOOL_DATA_DIR=str(self.root / 'data'),
                         FILE_COPY_TOOL_SETTINGS_PATH=str(self.root / 'settings.ini'))
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self._flush)

    def _flush(self):
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()
        cache = getattr(self.app, '_photo_cache', None)
        if cache:
            deadline = time.monotonic() + 3
            while cache.active and time.monotonic() < deadline:
                QTest.qWait(5)
            self.assertFalse(cache.active)

    def image(self, name, color='green'):
        path = self.root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        Image.new('RGB', (400, 200), color).save(path, format='JPEG')
        return str(path)

    def window(self, instance):
        self.addCleanup(instance.close)
        self.addCleanup(instance.deleteLater)
        return instance

    def click_photo(self, window, row, col):
        window.show()
        self.app.processEvents()
        table = window.table
        index = table.model().index(row, col)
        table.scrollTo(index)
        self.app.processEvents()
        point = table._photo_delegate._area(table.visualRect(index)).center()
        QTest.mouseClick(table.viewport(), Qt.MouseButton.LeftButton, pos=point)
        self.app.processEvents()
        dialog = window.findChild(photos.PhotoPreviewDialog)
        self.assertIsNotNone(dialog)
        return dialog

    def test_camera_formats_match_across_copy_comparison_and_rename(self):
        names = ['p' + ext for ext in ('.CR2', '.CR3', '.NeF', '.ARW', '.RAF',
                                         '.Dng', '.RW2', '.HEIC', '.JPG', '.RAW')]
        all_names = names + ['x.xmp', 'x.mov', 'x.jpg.bak']
        scan = [(str(self.root / n), 10, str(self.root)) for n in all_names]
        copy = self.window(FileCopierWindow())
        copy._on_scan_finished(scan)
        copy.type_filter_combo.setCurrentText('图片')
        visible = [name for i, name in enumerate(all_names) if not copy.table.isRowHidden(i)]
        self.assertEqual(visible, names)
        compare = self.window(DiffWindow())
        compare.diff_entries = [DiffCompareThread._entry(
            n, path_a=str(self.root / n), size_a=10, status=STATUS_ONLY_IN_A) for n in all_names]
        compare.type_filter_combo.setCurrentText('图片')
        self.assertEqual(compare._matching_indexes, list(range(len(names))))
        self.assertIs(_IMAGE_EXTENSIONS, photos.PHOTO_EXTENSIONS)

    def test_exif_orientation_and_embedded_jpeg_in_raw(self):
        data = io.BytesIO()
        exif = Image.Exif()
        exif[274] = 6
        Image.new('RGB', (400, 200), 'green').save(data, 'JPEG', exif=exif)
        raw = self.root / 'camera.CR3'
        raw.write_bytes(b'raw-container' + data.getvalue() + b'end')
        preview = photos._decode(str(raw), 128)
        self.assertEqual((preview.width(), preview.height()), (64, 128))

    def test_open_photo_does_not_prevent_a_concurrent_rename(self):
        path = self.image('rename.jpg')
        target = str(self.root / 'renamed.jpg')
        with photos._open_photo(path) as photo:
            os.rename(path, target)
            self.assertTrue(photo.read(1))
        self.assertTrue(os.path.exists(target))

    def test_only_visible_photos_enter_queue_and_closing_discards_pending_reads(self):
        window = self.window(FileCopierWindow())
        rows = [(str(self.root / f'{i}.jpg'), 1, str(self.root)) for i in range(5000)]
        window._on_scan_finished(rows)
        gate = threading.Event()
        threads = []

        def slow_photo(path, edge):
            threads.append(threading.get_ident())
            gate.wait(3)
            return None

        with patch.object(photos, '_decode', slow_photo):
            try:
                window.show()
                deadline = time.monotonic() + 2
                while not threads and time.monotonic() < deadline:
                    QTest.qWait(10)
                cache = self.app._photo_cache
                self.assertTrue(threads)
                self.assertNotIn(threading.get_ident(), threads)
                self.assertLessEqual(len(cache.active), 2)
                self.assertLess(len(cache.queue), 100)
                window.close()
            finally:
                gate.set()
            self._flush()
            self.assertLessEqual(len(threads), 2)
            self.assertFalse(cache.queue)

    def test_copy_click_browses_only_visible_photos_and_keeps_check_states(self):
        window = self.window(FileCopierWindow())
        a, b, c = [self.image(n) for n in ('a.jpg', 'b.jpg', 'c.jpg')]
        window._on_scan_finished([(p, 1, str(self.root)) for p in
                                 (a, b, str(self.root / 'note.txt'), c)])
        window.table.setRowHidden(1, True)
        before = window._get_current_checked()
        dialog = self.click_photo(window, 0, 1)
        self.assertEqual(dialog.paths, [a, c])
        self.assertFalse(dialog.previous.isEnabled())
        QTest.keyClick(dialog.next, Qt.Key.Key_Right)
        self.assertEqual(dialog.canvas.path, c)
        dialog.thumbs[0].click()
        self.assertEqual(dialog.canvas.path, a)
        with patch('photo_preview.subprocess.Popen') as launch:
            dialog._locate()
            launch.assert_called_once_with(['explorer', '/select,', os.path.normpath(a)])
        dialog.close()
        self.assertEqual(before, window._get_current_checked())

    def test_comparison_can_open_either_side_without_selecting_for_processing(self):
        window = self.window(DiffWindow())
        a, b = self.image('A/a.jpg'), self.image('B/a.jpg', 'blue')
        window.diff_entries = [DiffCompareThread._entry(
            'a.jpg', path_a=a, path_b=b, size_a=10, size_b=20, status=STATUS_CONTENT_DIFF)]
        window._apply_filters()
        dialog = self.click_photo(window, 0, COL_DIR_B)
        self.assertEqual(dialog.canvas.path, b)
        dialog.previous.click()
        self.assertEqual(dialog.canvas.path, a)
        dialog.close()
        self.assertFalse(window._selected_sides)

    def test_preview_after_sort_uses_original_name_and_ignores_invalid_image(self):
        a = self.image('a.jpg')
        b = self.root / 'b.jpg'
        b.write_bytes(b'bad photo')
        window = self.window(RenamePreviewDialog([(a, 4, 0), (str(b), 9, 0)],
                                                  '{idx}{ext}', str(self.root)))
        window.table.sortItems(1, Qt.SortOrder.DescendingOrder)
        dialog = self.click_photo(window, 0, 1)
        self.assertEqual(dialog.paths, [str(b), a])
        self._flush()
        images = self.app._photo_cache.images[photos._LARGE]
        self.assertIsNone(images[(dialog.canvas.scope, str(b), photos._LARGE)])
        dialog.next.click()
        self.assertEqual(dialog.canvas.path, a)
        dialog.close()

    def test_group_previews_browse_living_members_without_marking_for_cleanup(self):
        a, b = self.image('a.jpg'), self.image('b.jpg')
        group = {'hash': 'example', 'files': [(0, 'a.jpg', 4), (1, 'b.jpg', 4)]}
        copy = self.window(DuplicateDialog([group], str(self.root), 2, {1}))
        copy.findChild(photos._Thumbnail).click()
        dialog = copy.findChild(photos.PhotoPreviewDialog)
        self.assertEqual(dialog.paths, [a, b])
        dialog.close()
        self.assertEqual(copy.get_selections(), {0: False, 1: True})
        cleanup = self.window(MultiDirDedupWindow())
        cleanup._row_file_map = {0: (a, 4, str(self.root)), 1: (b, 4, str(self.root))}
        group['files'] = [row + (str(self.root),) for row in group['files']]
        cleanup.dup_groups = [group]
        cleanup._build_results_ui()
        cleanup._row_file_map.pop(1)
        cleanup.findChild(photos._Thumbnail).click()
        dialog = cleanup.findChild(photos.PhotoPreviewDialog)
        self.assertEqual(dialog.paths, [a])
        self.assertFalse(cleanup._get_selected_files())
        dialog.close()
