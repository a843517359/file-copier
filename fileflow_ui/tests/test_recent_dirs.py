import atexit
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
_DATA_DIR = tempfile.mkdtemp(prefix="file-copier-recent-tests-")
atexit.register(shutil.rmtree, _DATA_DIR, True)
os.environ.setdefault("FILE_COPY_TOOL_DATA_DIR", _DATA_DIR)

from PyQt6.QtCore import QUrl
from PyQt6.QtWidgets import QApplication, QFileDialog, QPushButton, QAbstractItemView

from dedup import MultiDirDedupWindow
from diff import DiffWindow
from main import FileCopierWindow
from recent_dirs import (
    MAX_RECENT_DIRECTORIES,
    add_recent_directories_to_sidebar,
    clear_recent_directories,
    create_directory_dialog,
    get_recent_directories,
    remember_directory,
)
from rename import RenameWindow


class RecentDirectoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.settings_path = os.path.join(self.temp_dir.name, "settings.ini")
        self.settings_env = patch.dict(os.environ, {"FILE_COPY_TOOL_SETTINGS_PATH": self.settings_path})
        self.settings_env.start()
        clear_recent_directories()

    def tearDown(self):
        clear_recent_directories()
        self.settings_env.stop()
        self.temp_dir.cleanup()

    def _make_directories(self, count):
        paths = []
        for index in range(count):
            path = os.path.join(self.temp_dir.name, f"directory-{index}")
            os.makedirs(path)
            paths.append(os.path.normpath(os.path.abspath(path)))
        return paths

    def test_keeps_only_fifteen_directories_newest_first(self):
        paths = self._make_directories(20)
        for path in paths:
            remember_directory(path)

        self.assertEqual(
            get_recent_directories(),
            list(reversed(paths))[:MAX_RECENT_DIRECTORIES],
        )
        self.assertEqual(MAX_RECENT_DIRECTORIES, 15)
        self.assertEqual(len(get_recent_directories()), 15)

    def test_reselect_moves_directory_to_front_without_duplicate(self):
        paths = self._make_directories(3)
        for path in paths:
            remember_directory(path)
        remember_directory(paths[0])

        recent = get_recent_directories()
        self.assertEqual(recent[0], paths[0])
        self.assertEqual(len(recent), len(set(recent)))

    def test_missing_directories_are_removed_from_storage(self):
        paths = self._make_directories(2)
        for path in paths:
            remember_directory(path)
        os.rmdir(paths[0])

        self.assertNotIn(paths[0], get_recent_directories())

    def test_recent_directories_appear_in_dialog_left_sidebar(self):
        paths = self._make_directories(3)
        for path in paths:
            remember_directory(path)

        dialog = create_directory_dialog(
            None, "选择目录", multi_select=True)
        try:
            sidebar_paths = [
                os.path.normpath(url.toLocalFile())
                for url in dialog.sidebarUrls()
                if url.isLocalFile() and url.toLocalFile()
            ]
            self.assertEqual(sidebar_paths[:3], list(reversed(paths)))
            self.assertTrue(dialog.testOption(
                QFileDialog.Option.DontUseNativeDialog))
            self.assertEqual(
                dialog.fileMode(), QFileDialog.FileMode.Directory)
        finally:
            dialog.close()

    def test_qt_cached_shortcuts_cannot_survive_or_precede_recent_directories(self):
        paths = self._make_directories(4)
        remember_directory(paths[0])
        remember_directory(paths[1])
        missing = os.path.join(self.temp_dir.name, 'removed-directory')
        dialog = QFileDialog()
        dialog.setOption(QFileDialog.Option.DontUseNativeDialog, True)
        dialog.setSidebarUrls([QUrl.fromLocalFile(paths[2]), QUrl.fromLocalFile(missing),
                               QUrl.fromLocalFile(paths[0])])
        try:
            add_recent_directories_to_sidebar(dialog)
            # Rebuilding is idempotent and never imports cached paths back in.
            add_recent_directories_to_sidebar(dialog)
            local = [os.path.normpath(url.toLocalFile()) for url in dialog.sidebarUrls()
                     if url.isLocalFile() and url.toLocalFile()]
            self.assertEqual(local[:2], [paths[1], paths[0]])
            self.assertNotIn(paths[2], local)
            self.assertNotIn(missing, local)
            self.assertTrue(any(url.toString() == 'file:' for url in dialog.sidebarUrls()))
        finally:
            dialog.close()

    def test_stored_list_prunes_missing_paths_and_enforces_limit_when_opening(self):
        from recent_dirs import _settings
        paths = self._make_directories(20)
        stored = [paths[19], os.path.join(self.temp_dir.name, 'missing'),
                  paths[19], *reversed(paths[:19])]
        settings = _settings()
        settings.setValue('recent/directories', stored)
        settings.sync()
        dialog = create_directory_dialog(None, '选择目录')
        try:
            expected = list(reversed(paths))[:15]
            self.assertEqual(get_recent_directories(), expected)
            self.assertEqual(_settings().value('recent/directories'), expected)
            self.assertEqual([os.path.normpath(url.toLocalFile())
                              for url in dialog.sidebarUrls()][:15], expected)
        finally:
            dialog.close()

    def test_opened_dialog_starts_at_newest_directory_at_top(self):
        paths = self._make_directories(17)
        for path in paths:
            remember_directory(path)
        remember_directory(paths[4])
        dialog = create_directory_dialog(None, '选择目录', initial_directory=self.temp_dir.name)
        try:
            dialog.resize(700, 420)
            dialog.show()
            self.app.processEvents()
            sidebar = dialog.findChild(QAbstractItemView, 'sidebar')
            self.assertIsNotNone(sidebar)
            self.assertEqual(os.path.normpath(dialog.sidebarUrls()[0].toLocalFile()), paths[4])
            self.assertEqual(sidebar.verticalScrollBar().value(), sidebar.verticalScrollBar().minimum())
        finally:
            dialog.close()

    def test_all_nine_directory_entries_use_shared_dialog(self):
        path = self._make_directories(1)[0]
        windows = [
            FileCopierWindow(),
            MultiDirDedupWindow(),
            RenameWindow(),
            DiffWindow(),
        ]
        try:
            buttons = [
                windows[0].add_dir_btn,
                windows[0].dest_btn,
                windows[1].add_dir_btn,
                windows[1].exclude_add_btn,
                windows[1].move_dest_btn,
                windows[2].dir_btn,
                windows[3].browse_a_btn,
                windows[3].browse_b_btn,
                windows[3].move_dest_btn,
            ]
            self.assertTrue(all(
                isinstance(button, QPushButton) and button.menu() is None
                for button in buttons
            ))

            with patch("main.select_directories", return_value=[path]):
                windows[0]._add_source_dir()
            with patch("main.select_directory", return_value=path):
                windows[0]._browse_dest()
            with patch("dedup.select_directories", return_value=[path]):
                windows[1]._add_source_dir()
                windows[1]._add_exclude_dir()
            with patch("dedup.select_directory", return_value=path):
                windows[1]._browse_move_dest()
            with patch("rename.select_directory", return_value=path):
                windows[2]._browse_dir()
            with patch("diff.select_directory", return_value=path):
                windows[3]._browse_dir("A")
                windows[3]._browse_dir("B")
                windows[3]._browse_move_dest()

            self.assertEqual(windows[0].dest_edit.text(), path)
            self.assertEqual(windows[1].move_dest_edit.text(), path)
            self.assertEqual(windows[2].dir_edit.text(), path)
            self.assertEqual(windows[3].dir_a_edit.text(), path)
            self.assertEqual(windows[3].dir_b_edit.text(), path)
            self.assertEqual(windows[3].move_dest_edit.text(), path)
        finally:
            for window in windows:
                window.close()


if __name__ == "__main__":
    unittest.main()
