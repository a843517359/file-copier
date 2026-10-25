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

from PyQt6.QtWidgets import QApplication, QFileDialog, QPushButton

from dedup import MultiDirDedupWindow
from diff import DiffWindow
from main import FileCopierWindow
from recent_dirs import (
    MAX_RECENT_DIRECTORIES,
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
        os.environ["FILE_COPY_TOOL_SETTINGS_PATH"] = self.settings_path
        clear_recent_directories()

    def tearDown(self):
        clear_recent_directories()
        os.environ.pop("FILE_COPY_TOOL_SETTINGS_PATH", None)
        self.temp_dir.cleanup()

    def _make_directories(self, count):
        paths = []
        for index in range(count):
            path = os.path.join(self.temp_dir.name, f"directory-{index}")
            os.makedirs(path)
            paths.append(os.path.normpath(os.path.abspath(path)))
        return paths

    def test_keeps_only_eight_directories_newest_first(self):
        paths = self._make_directories(10)
        for path in paths:
            remember_directory(path)

        self.assertEqual(
            get_recent_directories(),
            list(reversed(paths))[:MAX_RECENT_DIRECTORIES],
        )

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
            self.assertEqual(sidebar_paths[-3:], list(reversed(paths)))
            self.assertTrue(dialog.testOption(
                QFileDialog.Option.DontUseNativeDialog))
            self.assertEqual(
                dialog.fileMode(), QFileDialog.FileMode.Directory)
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
