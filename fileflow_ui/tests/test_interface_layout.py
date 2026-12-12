"""Regression coverage for the compact copy workspace and its folder pickers."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PyQt6 import sip
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from main import FileCopierWindow
from theme import apply_app_theme, artwork


class InterfaceLayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        previous_style = cls.app.styleSheet()
        previous_font = cls.app.font()
        cls.addClassCleanup(cls.app.setWindowIcon, cls.app.windowIcon())
        cls.addClassCleanup(cls.app.setPalette, cls.app.palette())
        cls.addClassCleanup(cls.app.setStyleSheet, previous_style)
        cls.addClassCleanup(cls.app.setFont, previous_font)
        apply_app_theme(cls.app)

    def setUp(self):
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        base = Path(storage.name)
        self.src, self.dst = base / '照片 & 视频', base / '归档'
        self.src.mkdir()
        self.dst.mkdir()
        env = patch.dict(os.environ, FILE_COPY_TOOL_DATA_DIR=str(base / 'data'),
                         FILE_COPY_TOOL_SETTINGS_PATH=str(base / 'prefs.ini'))
        env.start()
        self.addCleanup(env.stop)
        self.window = FileCopierWindow()
        self.addCleanup(self.dispose)
        self.window.resize(1120, 760)
        self.window.show()
        self.app.processEvents()

    def dispose(self):
        if not sip.isdeleted(self.window):
            self.window.close()
            sip.delete(self.window)

    def click(self, surface):
        QTest.mouseClick(surface, Qt.MouseButton.LeftButton, pos=surface.rect().center())
        self.app.processEvents()

    def test_click_empty_panels_then_interact_with_chosen_paths(self):
        w = self.window
        self.assertEqual(w.steps.current, 0)
        self.assertTrue(w.source_prompt.isVisible() and w.target_prompt.isVisible())
        with patch('main.select_directories', return_value=[str(self.src)]) as source, \
                patch('main.select_directory', return_value=str(self.dst)) as target:
            self.click(w.src_list.viewport())
            self.assertEqual(w.steps.current, 1)
            self.click(w.dest_edit)
            self.assertFalse(w.source_prompt.isVisible() or w.target_prompt.isVisible())
            self.assertEqual(w._get_source_dirs(), [str(self.src)])
            self.assertEqual(w.dest_edit.text(), str(self.dst))
            self.assertEqual(w.dest_edit.toolTip(), str(self.dst))
            self.click(w.src_list.viewport())
            self.click(w.dest_edit)
            w.dest_edit.selectAll()
            self.assertEqual(w.dest_edit.selectedText(), str(self.dst))
            source.assert_called_once()
            target.assert_called_once()
        w.clear_dirs_btn.click()
        w.dest_edit.clear()
        self.assertEqual(w.steps.current, 0)
        self.assertTrue(w.source_prompt.isVisible() and w.target_prompt.isVisible())

    def test_minimum_width_handles_filter_and_scan_warnings_together(self):
        w = self.window
        self.assertFalse(w.select_all_btn.isEnabled())
        w._add_source_path(str(self.src))
        w._set_dest_dir(str(self.dst))
        w._on_scan_finished([(str(self.src / f'{n}.jpg'), n, str(self.src)) for n in range(3)])
        self.assertEqual(w.steps.current, 2)
        w.filter_edit.setText('1')
        w.manage_dup_btn.show()
        w._show_duplicate_count('50,000 组重复 · 100,000 个文件')
        w.result_label.setText('扫描结果（150,000） · 100 项未能扫描')
        w.scan_issues_btn.show()
        w.dedup_mode.setCurrentIndex(1)
        self.app.processEvents()
        self.assertIn('隐藏', w.filter_summary_label.text())
        self.assertLessEqual(w.minimumSizeHint().width(), 1120)
        self.assertGreaterEqual(w.table.height(), 150)
        for label in (w.result_label, w.dup_summary_label, w.filter_summary_label):
            self.assertTrue(label.isVisible())
            self.assertGreaterEqual(label.width(), label.sizeHint().width())
        self.assertTrue(w.filter_only_btn.isEnabled())
        w.filter_edit.setText('no match')
        self.assertFalse(w.filter_only_btn.isEnabled())
        self.assertTrue(w.table_empty_state.isVisible())
        w.filter_clear_btn.click()
        self.assertFalse(w.filter_summary_label.isVisible())

    def test_illustrations_render_non_empty_pixels(self):
        for name in ('drive', 'source', 'files', 'tasks', 'landscape'):
            with self.subTest(name=name):
                picture = artwork(name, 64, 48).toImage()
                self.assertTrue(any(picture.pixelColor(x, y).alpha() for x in range(0, 64, 4)
                                    for y in range(0, 48, 4)))

    def test_populated_source_list_is_safe_to_destroy(self):
        self.window._add_source_path(str(self.src))
        with patch('sys.excepthook') as unhandled:
            self.dispose()
            self.app.processEvents()
        unhandled.assert_not_called()
