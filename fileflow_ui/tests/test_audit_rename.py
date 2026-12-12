import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PIL import Image
from PIL.TiffImagePlugin import IFDRational
from PyQt6.QtCore import QCoreApplication, QEvent, Qt
from PyQt6.QtWidgets import QApplication, QDialog, QMessageBox

from file_identity import snapshot_file
from rename import RenamePreviewDialog, RenameThread, RenameWindow, generate_rename_filename


class AuditRenameTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.a = self.root / '001.jpg'
        self.b = self.root / 'b.jpg'
        self.a.write_bytes(b'a')
        self.b.write_bytes(b'b')
        self.files = [(str(p), p.stat().st_size, p.stat().st_mtime) for p in (self.a, self.b)]
        env = patch.dict(os.environ, {'FILE_COPY_TOOL_DATA_DIR': str(self.root / 'data'),
                                     'FILE_COPY_TOOL_SETTINGS_PATH': str(self.root / 'qa.ini')})
        env.start()
        self.addCleanup(env.stop)

    def window(self):
        window = RenameWindow()
        self.addCleanup(window.close)
        window.rename_files = list(self.files)
        window._populate_table()
        return window

    def preview(self, rule='{idx}{ext}'):
        dialog = RenamePreviewDialog(self.files, rule, str(self.root))
        self.addCleanup(dialog.close)
        return dialog

    def test_reserved_names_and_path_components_are_rejected_in_preview(self):
        for name in ['CON.tif', 'Lpt².jpg', 'a:b.jpg', '../outside.jpg', 'child\\photo.jpg',
                     'x.jpg.', 'x.jpg ', 'a\x01b', '..', '', 'a' * 256, '📷' * 128]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                generate_rename_filename(name, str(self.a), 1)
        dialog = self.preview('CON{ext}')
        self.assertFalse(dialog.apply_btn.isEnabled())
        self.assertEqual(dialog.table.item(0, 2).text(), '名称无效')
        self.assertIn('Windows', dialog.table.item(0, 2).toolTip())

    def test_real_worker_rejects_move_and_device_name_including_history_retry(self):
        child = self.root / 'destination'
        child.mkdir()
        for kind in ('批量重命名', '重命名撤销'):
            worker = RenameThread([(str(self.a), str(child / 'moved.jpg')),
                                   (str(self.b), str(self.root / 'CON.jpg'))])
            worker.history_kind = kind
            worker.source_snapshots = {str(p): snapshot_file(str(p)) for p in (self.a, self.b)}
            worker.run()
            self.assertEqual([row['status'] for row in worker.results], ['失败', '失败'])
            self.assertEqual((self.a.read_bytes(), self.b.read_bytes()), (b'a', b'b'))
            self.assertEqual(list(child.iterdir()), [])

    def test_number_edit_is_recoverable_and_padding_is_bounded(self):
        window = self.window()
        for rule in ['{num:1,,3}{ext}', '{num:1,1,', '{num:1,1,99999999}', '{num:}']:
            window.pattern_edit.setText(rule)
            self.assertFalse(window.apply_btn.isEnabled())
            self.assertFalse(window.preview_btn.isEnabled())
            self.assertIn('序号', window.status_label.text())
        window.pattern_edit.setText('{num:3,-1,2}{ext}')
        self.assertTrue(window.preview_btn.isEnabled())
        self.assertEqual(window.table.item(0, 1).text(), '03.jpg')
        self.assertEqual(window.table.item(1, 1).text(), '02.jpg')

    def test_metadata_placeholders_generate_safe_leaf_names(self):
        exif = Image.Exif()
        exif[0x829D] = IFDRational(28, 10)
        exif[0x829A] = IFDRational(1, 30)
        exif[0x9003] = '2026:03:22 17:02:51'
        Image.new('RGB', (2, 2)).save(self.a, exif=exif)
        pattern = '{exif:FNumber}_{exif:ExposureTime}_{exif:DateTimeOriginal}{ext}'
        self.assertEqual(generate_rename_filename(pattern, str(self.a), 1),
                         'f2.8_1-30_2026-03-22 17-02-51.jpg')
        meta = {'creation_time': datetime(2026, 12, 1, 22, 4, 9), 'duration_sec': 95}
        with patch('rename._parse_mp4_atoms', return_value=meta):
            self.assertEqual(generate_rename_filename('{video:CreationTime}_{video:Duration}{ext}',
                                                      'test.mp4', 1, 0),
                             '2026-12-01 22-04-09_1-35.mp4')
        self.assertRegex(generate_rename_filename('{date:%H:%M:%S}{ext}', str(self.a), 1),
                         r'^\d\d-\d\d-\d\d\.jpg$')

    def test_filters_preserve_unchecked_files_and_include_hidden_checked_files(self):
        dialog = self.preview()
        dialog.filter_changed_btn.click()
        dialog.deselect_all_btn.click()
        dialog.filter_all_btn.click()
        dialog.filter_changed_btn.click()
        dialog.table.sortItems(1, Qt.SortOrder.DescendingOrder)
        self.assertEqual(dialog._selected_paths, {str(self.a)})
        self.assertIn('隐藏的 1 个', dialog.summary_label.text())
        for row in range(2):
            path = dialog.table.item(row, 0).data(Qt.ItemDataRole.UserRole)
            self.assertEqual(dialog.table.isRowHidden(row), path == str(self.a))
            self.assertEqual(dialog.table.item(row, 0).checkState() == Qt.CheckState.Checked,
                             path == str(self.a))
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes) as ask:
            dialog._on_apply()
        self.assertIn('1 个被当前筛选隐藏', ask.call_args.args[2])
        self.assertEqual(dialog.get_rename_pairs(), [(str(self.a), str(self.a))])

    def test_metadata_lookup_visits_input_a_constant_number_of_times(self):
        class CountPasses(list):
            passes = 0

            def __iter__(self):
                self.passes += 1
                return super().__iter__()

        files = CountPasses((str(self.root / f'{i}.jpg'), i, 1) for i in range(200))
        dialog = RenamePreviewDialog(files, '{idx}{ext}', str(self.root))
        self.addCleanup(dialog.close)
        dialog.filter_changed_btn.click()
        dialog.filter_all_btn.click()
        self.assertLessEqual(files.passes, 3)

    def test_repeated_full_previews_release_their_tables(self):
        window = self.window()
        window.pattern_edit.setText('{name}_{idx}{ext}')
        with patch.object(RenamePreviewDialog, 'exec', return_value=QDialog.DialogCode.Rejected):
            for _ in range(4):
                window._open_preview()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.assertEqual(window.findChildren(RenamePreviewDialog), [])
