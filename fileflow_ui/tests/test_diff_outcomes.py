"""Directory comparison must distinguish evidence, partial scans and operation sides."""
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication

from diff import (
    DiffScanThread, DiffCompareThread, DiffWindow,
    STATUS_CONTENT_DIFF, STATUS_ONLY_IN_A, STATUS_ONLY_IN_B, STATUS_UNVERIFIED,
)


class DiffOutcomeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _pair(self, root, name="file.bin"):
        a, b = os.path.join(root, "A"), os.path.join(root, "B")
        os.makedirs(a, exist_ok=True)
        os.makedirs(b, exist_ok=True)
        pa, pb = os.path.join(a, name), os.path.join(b, name)
        for path in (pa, pb):
            with open(path, "wb") as output:
                output.write(b"abcd")
        return a, b, pa, pb

    def test_hash_read_failure_is_visible_and_not_counted_equal(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b, pa, pb = self._pair(tmp)
            worker = DiffCompareThread([(pa, 4)], [(pb, 4)], a, b)
            finished = []
            worker.finished.connect(lambda: finished.append(True))
            with patch("diff.compute_file_hash", side_effect=lambda path, *_: "hash" if path == pa else ""):
                worker.run()
            self.assertEqual(finished, [True])
            self.assertEqual(worker.equal_count, 0)
            self.assertEqual(worker._result[0]["status"], STATUS_UNVERIFIED)
            self.assertIn("B：", worker._result[0]["reason"])

    def test_fast_mode_never_claims_content_equality(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b, pa, pb = self._pair(tmp)
            worker = DiffCompareThread([(pa, 4)], [(pb, 4)], a, b, skip_hash=True)
            with patch("diff.compute_file_hash") as hashing:
                worker.run()
            hashing.assert_not_called()
            window = DiffWindow()
            try:
                window.scan_results_a, window.scan_results_b = [(pa, 4)], [(pb, 4)]
                window.compare_thread = worker
                window._on_compare_finished()
                self.assertIn("文件位置和大小未发现差异", window.summary_label.text())
                self.assertIn("未检查内容", window.scope_label.text())
                self.assertNotIn("完全相同", window.summary_label.text())
            finally:
                window.close()

    def test_file_changed_during_hash_is_unverified(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b, pa, pb = self._pair(tmp)
            worker = DiffCompareThread([(pa, 4)], [(pb, 4)], a, b)
            def change_file(path, *_):
                if path == pa:
                    stat = os.stat(path)
                    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1000000000))
                return "same-hash"
            with patch("diff.compute_file_hash", side_effect=change_file):
                worker.run()
            self.assertEqual(worker.equal_count, 0)
            self.assertEqual(worker._result[0]["status"], STATUS_UNVERIFIED)
            self.assertIn("发生更改", worker._result[0]["reason"])

    def test_cancelled_scan_always_finishes_and_releases_ui(self):
        worker = DiffScanThread("A", "B", 0, 100)
        finished = []
        worker.finished.connect(lambda a, b: finished.append((a, b)))
        worker.cancel()
        worker.run()
        self.assertEqual(finished, [([], [])])
        window = DiffWindow()
        try:
            window.scan_thread = worker
            window._set_ui_state(True)
            window._on_scan_finished([], [])
            self.assertTrue(window.scan_btn.isEnabled())
            self.assertIn("已取消", window.summary_label.text())
            self.assertIsNone(window.compare_thread)
        finally:
            window.close()

    def test_cancelled_comparison_has_finished_signal_and_partial_status(self):
        worker = DiffCompareThread([("A/file.txt", 4)], [], "A", "B")
        finished = []
        worker.finished.connect(lambda: finished.append(True))
        worker.cancel()
        worker.run()
        self.assertEqual(finished, [True])
        window = DiffWindow()
        try:
            window.compare_thread = worker
            window._on_compare_finished()
            self.assertIn("已取消", window.summary_label.text())
            self.assertIn("不能确认全部一致", window.summary_label.text())
        finally:
            window.close()

    def test_classification_limit_never_mislabels_known_counterpart(self):
        worker = DiffCompareThread(
            [("A/one", 4), ("A/two", 4)],
            [("B/one", 4), ("B/two", 4)], "A", "B", skip_hash=True)
        worker.MAX_CLASSIFY = 1
        worker.run()
        self.assertTrue(worker.limited)
        self.assertEqual(worker.classified_count, 1)
        self.assertEqual(worker.total_paths, 2)
        self.assertEqual(worker._result, [])
        window = DiffWindow()
        try:
            window.compare_thread = worker
            window._on_compare_finished()
            self.assertIn("只完成了部分比较", window.summary_label.text())
            self.assertIn("上限", window.scope_label.text())
        finally:
            window.close()

    def test_incomplete_other_side_is_unverified_not_only_a(self):
        worker = DiffCompareThread([("A/file.txt", 4)], [], "A", "B",
                                   skip_hash=True, incomplete_sides={"B"})
        worker.run()
        self.assertEqual(worker._result[0]["status"], STATUS_UNVERIFIED)

    def test_scan_limit_and_read_failure_are_retained(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("one", "two"):
                with open(os.path.join(tmp, name), "wb") as output:
                    output.write(b"a")
            worker = DiffScanThread(tmp, tmp, 0, 100)
            worker.MAX_FILES = 1
            self.assertEqual(len(worker._scan_dir(tmp, "A")), 1)
            self.assertEqual(worker.limited_sides, {"A"})
            error = PermissionError("read denied")
            with patch("diff.os.path.getsize", side_effect=error):
                self.assertEqual(worker._scan_dir(tmp, "B"), [])
            self.assertEqual(len(worker.failures), 2)
            self.assertIn("没有访问权限", worker.failures[0]["reason"])

    def test_filter_works_on_all_results_beyond_display_limit(self):
        window = DiffWindow()
        try:
            window.MAX_DISPLAY = 2
            window.diff_entries = [DiffCompareThread._entry(
                name, path_a="A/" + name, size_a=4, status=STATUS_ONLY_IN_A)
                for name in ("first.txt", "second.txt", "last.jpg")]
            window._apply_filters()
            self.assertEqual(window.table.rowCount(), 2)
            window.name_filter_edit.setText("last")
            self.assertEqual(window.table.rowCount(), 1)
            self.assertEqual(window.table.item(0, 1).text(), "last.jpg")
            self.assertEqual(window.table.item(0, 1).data(Qt.ItemDataRole.UserRole), 2)
            self.assertIn("当前筛选 1 个", window.scope_label.text())
        finally:
            window.close()

    def test_unverified_entries_are_not_bulk_selected(self):
        window = DiffWindow()
        try:
            window.diff_entries = [DiffCompareThread._entry(
                "file.txt", "A/file.txt", 4, "B/file.txt", 4,
                STATUS_UNVERIFIED, "无法读取")]
            window._populate_table(window.diff_entries)
            window._set_all_check(True)
            window._select_by_dir("A")
            self.assertEqual(window._get_selected_files(), [])
            self.assertEqual(window.table.item(0, 0).checkState(), Qt.CheckState.Unchecked)
        finally:
            window.close()

    def test_successful_delete_updates_only_affected_side_and_is_idempotent(self):
        window = DiffWindow()
        try:
            window.dir_a, window.dir_b = "A", "B"
            entry = DiffCompareThread._entry("file.txt", "A/file.txt", 4,
                                             "B/file.txt", 8, STATUS_CONTENT_DIFF)
            window.diff_entries = [entry]
            window._populate_table(window.diff_entries)
            window._select_by_dir("A")
            window._apply_successful_file("A/file.txt")
            window._apply_successful_file("A/file.txt")
            self.assertEqual(entry["path_a"], "")
            self.assertEqual(entry["path_b"], "B/file.txt")
            self.assertEqual(entry["status"], STATUS_ONLY_IN_B)
            self.assertEqual(window.table.rowCount(), 1)
            self.assertEqual(window._get_selected_files(), [])
            window._apply_successful_file("B/file.txt")
            self.assertEqual(window.table.rowCount(), 0)
        finally:
            window.close()

    def test_finish_reads_all_results_even_if_live_signal_was_not_delivered(self):
        window = DiffWindow()
        try:
            entry = DiffCompareThread._entry("file.txt", "A/file.txt", 4,
                                             status=STATUS_ONLY_IN_A)
            window.diff_entries = [entry]
            window._last_operation = "删除"
            worker = SimpleNamespace(results=[dict(path="A/file.txt", target="",
                                                   status="成功", reason="已删除")],
                                     cancelled=True)
            with patch.object(window, "_show_last_results"):
                window._finish_operation(worker)
            self.assertEqual(window.table.rowCount(), 0)
            self.assertIn("已取消", window.status_label.text())
            self.assertEqual(len(window._last_results), 1)
        finally:
            window._retired_threads.clear()
            window.close()

    def test_retry_includes_only_failed_files_and_retains_original_destination(self):
        window = DiffWindow()
        try:
            window._last_operation = "移动"
            records = [dict(path="A/success.txt", size=4, source_dir="A", status="成功", dest_dir="out"),
                       dict(path="A/failure.txt", size=8, source_dir="A", status="失败", dest_dir="out")]
            with patch.object(window, "_confirm_operation", return_value=True), \
                    patch.object(window, "_begin_operation") as begin:
                window._retry_failed(records)
            begin.assert_called_once_with("移动", [("A/failure.txt", 8, "A")], "out")
        finally:
            window.close()


if __name__ == "__main__":
    unittest.main()
