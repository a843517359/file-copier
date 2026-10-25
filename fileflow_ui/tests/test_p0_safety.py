import atexit
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch


# PyQt 测试不打开真实窗口。dedup 在 import 时会确定缓存位置，
# 这里将其定向临时目录，避免测试改写项目真实哈希缓存。
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
_CACHE_DIR = tempfile.mkdtemp(prefix="file-copier-tests-")
atexit.register(shutil.rmtree, _CACHE_DIR, True)
os.environ.setdefault("FILE_COPY_TOOL_DATA_DIR", _CACHE_DIR)
_ORIGINAL_EXECUTABLE = sys.executable
sys.frozen = True
sys.executable = os.path.join(_CACHE_DIR, "python.exe")

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QMessageBox

from dedup import HashThread
from diff import DiffWindow, STATUS_CONTENT_DIFF
from main import CopyThread, FileCopierWindow
from rename import RenamePreviewDialog, RenameThread

sys.executable = _ORIGINAL_EXECUTABLE
del sys.frozen


class P0SafetyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_cancelled_replace_preserves_existing_destination(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "source.bin")
            dst = os.path.join(tmp, "destination.bin")
            with open(src, "wb") as f:
                f.write(b"abcdefghij")
            with open(dst, "wb") as f:
                f.write(b"ORIGINAL")

            entry = (src, dst, 10)
            thread = CopyThread([entry], tmp, handle_conflicts=False)
            self.assertEqual(thread._total_bytes, 10)
            thread.BUFFER_SIZE = 4
            original_add_bytes = thread._add_bytes

            def cancel_after_first_chunk(count):
                original_add_bytes(count)
                thread.cancel()

            thread._add_bytes = cancel_after_first_chunk
            self.assertIsNone(thread._copy_file(entry))

            with open(dst, "rb") as f:
                self.assertEqual(f.read(), b"ORIGINAL")
            self.assertFalse(any(name.endswith(".part")
                                 for name in os.listdir(tmp)))

    def test_successful_replace_is_committed_after_complete_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "source.bin")
            dst = os.path.join(tmp, "destination.bin")
            with open(src, "wb") as f:
                f.write(b"NEW-CONTENT")
            with open(dst, "wb") as f:
                f.write(b"OLD")

            entry = (src, dst, 11)
            thread = CopyThread([entry], tmp, handle_conflicts=False)
            self.assertEqual(thread._copy_file(entry), "destination.bin")
            with open(dst, "rb") as f:
                self.assertEqual(f.read(), b"NEW-CONTENT")

    def test_external_target_created_during_copy_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_root = os.path.join(tmp, "source")
            destination = os.path.join(tmp, "destination")
            os.makedirs(src_root)
            src = os.path.join(src_root, "item.bin")
            with open(src, "wb") as f:
                f.write(b"SOURCE-DATA")

            entry = (src, os.path.getsize(src), src_root)
            thread = CopyThread([entry], destination, handle_conflicts=True)
            thread.BUFFER_SIZE = 4
            _, dst, _, _ = CopyThread.resolve_file_entry(entry, destination)
            original_add_bytes = thread._add_bytes
            created = False

            def create_external_target(count):
                nonlocal created
                original_add_bytes(count)
                if not created:
                    with open(dst, "wb") as f:
                        f.write(b"EXTERNAL")
                    created = True

            thread._add_bytes = create_external_target
            self.assertEqual(thread._copy_file(entry), "conflict")
            with open(dst, "rb") as f:
                self.assertEqual(f.read(), b"EXTERNAL")
            self.assertFalse(any(name.endswith(".part")
                                 for name in os.listdir(os.path.dirname(dst))))

    def test_copy_plan_rejects_duplicate_targets_and_nested_destination(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_a = os.path.join(tmp, "left", "same")
            src_b = os.path.join(tmp, "right", "same")
            os.makedirs(src_a)
            os.makedirs(src_b)
            file_a = os.path.join(src_a, "item.txt")
            file_b = os.path.join(src_b, "item.txt")
            for path in (file_a, file_b):
                with open(path, "w", encoding="utf-8") as f:
                    f.write(path)

            files = [(file_a, os.path.getsize(file_a), src_a),
                     (file_b, os.path.getsize(file_b), src_b)]
            error = FileCopierWindow._validate_copy_plan(
                files, os.path.join(tmp, "destination"))
            self.assertIn("同一目标路径", error)

            nested_error = FileCopierWindow._validate_copy_plan(
                [files[0]], os.path.join(src_a, "output"))
            self.assertIn("保存文件夹不能放在来源文件夹里面", nested_error)

    def test_cancelled_hash_does_not_emit_partial_duplicate_groups(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = os.path.join(tmp, "first.bin")
            second = os.path.join(tmp, "second.bin")
            # 首尾一致、中间不同，专门防止部分哈希被当成完整证据。
            with open(first, "wb") as f:
                f.write(b"H" * 4096 + b"A" * 8192 + b"T" * 4096)
            with open(second, "wb") as f:
                f.write(b"H" * 4096 + b"B" * 8192 + b"T" * 4096)

            results = []
            thread = HashThread(
                [(first, os.path.getsize(first)),
                 (second, os.path.getsize(second))], tmp)
            thread.finished.connect(
                lambda duplicate_indices, groups:
                results.append((duplicate_indices, groups)))
            thread.cancel()
            thread.run()

            self.assertEqual(results, [(set(), [])])

    def test_sorted_rename_preview_uses_visible_row_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = [os.path.join(tmp, "a.txt"),
                     os.path.join(tmp, "b.txt")]
            files = []
            for path in paths:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(path)
                stat = os.stat(path)
                files.append((path, stat.st_size, stat.st_mtime))

            dialog = RenamePreviewDialog(files, "{idx}{ext}", tmp)
            dialog.table.sortItems(2, Qt.SortOrder.DescendingOrder)
            dialog._set_all(False)
            dialog.table.item(0, 0).setCheckState(Qt.CheckState.Checked)
            visible_path = dialog.table.item(0, 0).data(
                Qt.ItemDataRole.UserRole)
            visible_new_name = dialog.table.item(0, 2).text()

            with patch.object(
                    QMessageBox, "question",
                    return_value=QMessageBox.StandardButton.Yes):
                dialog._on_apply()

            self.assertEqual(
                dialog.get_rename_pairs(),
                [(visible_path,
                  os.path.join(os.path.dirname(visible_path),
                               visible_new_name))])

    def test_rename_thread_reports_actual_successful_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_path = os.path.join(tmp, "old.txt")
            occupied_path = os.path.join(tmp, "occupied.txt")
            with open(old_path, "w", encoding="utf-8") as f:
                f.write("old")
            with open(occupied_path, "w", encoding="utf-8") as f:
                f.write("occupied")

            results = []
            thread = RenameThread([(old_path, occupied_path)])
            thread.finished.connect(
                lambda success, fail, errors, actual_pairs:
                results.append((success, fail, errors, actual_pairs)))
            thread.run()

            self.assertEqual(results[0][:3], (1, 0, []))
            actual_pairs = results[0][3]
            self.assertEqual(len(actual_pairs), 1)
            self.assertEqual(actual_pairs[0][0], old_path)
            self.assertNotEqual(actual_pairs[0][1], occupied_path)
            self.assertTrue(os.path.exists(actual_pairs[0][1]))

    def test_diff_directory_selection_operates_only_selected_side(self):
        with tempfile.TemporaryDirectory() as tmp:
            path_a = os.path.join(tmp, "a.txt")
            path_b = os.path.join(tmp, "b.txt")
            window = DiffWindow()
            window.dir_a = os.path.join(tmp, "A")
            window.dir_b = os.path.join(tmp, "B")
            window.diff_entries = [{
                "rel_path": "file.txt",
                "filename": "file.txt",
                "status": STATUS_CONTENT_DIFF,
                "path_a": path_a,
                "size_a": 10,
                "path_b": path_b,
                "size_b": 20,
            }]
            window._populate_table(window.diff_entries)

            window._select_by_dir("A")
            self.assertEqual(
                window._get_selected_files(),
                [(path_a, 10, window.dir_a)])

            window._select_by_dir("B")
            self.assertEqual(
                window._get_selected_files(),
                [(path_b, 20, window.dir_b)])
            window.close()


if __name__ == "__main__":
    unittest.main()
