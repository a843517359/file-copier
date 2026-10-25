import atexit
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
_DATA_DIR = tempfile.mkdtemp(prefix="file-copier-hash-progress-")
atexit.register(shutil.rmtree, _DATA_DIR, True)
os.environ.setdefault("FILE_COPY_TOOL_DATA_DIR", _DATA_DIR)

from PyQt6.QtWidgets import QApplication

from dedup import (
    HashThread,
    MultiDirDedupWindow,
    MultiDirHashThread,
    _build_partial_sample_plan,
)
from disk_utils import (
    LARGE_FILE_HASH_THRESHOLD,
    StorageAwareHashExecutor,
    build_hash_worker_plan,
    choose_hash_worker_count,
)
from main import FileCopierWindow
from theme import APP_STYLESHEET, apply_app_theme


class HashProgressTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_hash_progress_is_monotonic_and_has_two_stages(self):
        with tempfile.TemporaryDirectory(dir=_DATA_DIR) as temp_dir:
            files = []
            for index in range(3):
                path = os.path.join(temp_dir, f"duplicate-{index}.bin")
                with open(path, "wb") as output:
                    output.write(b"same-content" * 1024)
                files.append((path, os.path.getsize(path)))

            events = []
            current_files = []
            thread = HashThread(files, temp_dir)
            thread.progress.connect(lambda *event: events.append(event))
            thread.current_file.connect(current_files.append)
            thread.run()

        percentages = [event[3] for event in events]
        self.assertEqual(percentages, sorted(percentages))
        self.assertEqual(percentages[-1], 100)
        self.assertTrue(any(event[0].startswith("初步检查")
                            for event in events))
        self.assertTrue(any(event[0].startswith("比较文件内容")
                            for event in events))
        full_events = [event for event in events
                       if event[0].startswith("比较文件内容")]
        self.assertGreaterEqual(full_events[0][3], 60)
        self.assertTrue(current_files)
        self.assertTrue(all(os.path.isabs(path) for path in current_files))

    def test_hdd_and_unknown_storage_use_two_workers(self):
        paths = [f"C:\\file-{index}.bin" for index in range(10)]
        with patch("disk_utils.get_path_media_type", return_value="hdd"):
            self.assertEqual(choose_hash_worker_count(paths), 2)
        with patch("disk_utils.get_path_media_type", return_value="unknown"):
            self.assertEqual(choose_hash_worker_count(paths), 2)

    def test_ssd_uses_up_to_eight_workers(self):
        paths = [f"C:\\file-{index}.bin" for index in range(12)]
        with patch("disk_utils.get_path_media_type", return_value="ssd"):
            self.assertEqual(choose_hash_worker_count(paths), 8)

    def test_worker_count_can_be_overridden(self):
        paths = [f"C:\\file-{index}.bin" for index in range(10)]
        with patch.dict(os.environ,
                        {"FILE_COPY_TOOL_HASH_WORKERS": "4"}):
            self.assertEqual(choose_hash_worker_count(paths), 4)

    def test_mixed_disks_receive_independent_worker_pools(self):
        paths = (
            [f"C:\\ssd-{index}.bin" for index in range(12)]
            + [f"D:\\hdd-{index}.bin" for index in range(12)]
        )

        def media_type(path):
            return "ssd" if path.upper().startswith("C:") else "hdd"

        with patch("disk_utils.get_path_media_type",
                   side_effect=media_type):
            plan = build_hash_worker_plan(paths)
            self.assertEqual(plan["C:"]["workers"], 8)
            self.assertEqual(plan["D:"]["workers"], 2)
            self.assertEqual(choose_hash_worker_count(paths), 10)

            with StorageAwareHashExecutor(paths) as executor:
                futures = [
                    executor.submit(path, str.upper, path)
                    for path in paths
                ]
                self.assertEqual(executor.total_workers, 10)
                self.assertIn("C: 固态盘 · 最多同时读取8个文件", executor.description)
                self.assertIn("D: 机械硬盘 · 最多同时读取2个文件", executor.description)
                self.assertEqual(
                    [future.result() for future in futures],
                    [path.upper() for path in paths],
                )

    def test_large_file_sampling_reads_nine_distributed_megabytes(self):
        file_size = 2 * LARGE_FILE_HASH_THRESHOLD
        profile, sample_plan = _build_partial_sample_plan(file_size)

        self.assertEqual(profile, "multipoint-v2:9:1048576")
        self.assertEqual(len(sample_plan), 9)
        self.assertEqual(sum(length for _, length in sample_plan),
                         9 * 1024 * 1024)
        self.assertEqual(sample_plan[0][0], 0)
        self.assertEqual(sample_plan[-1][0], file_size - 1024 * 1024)
        self.assertEqual(
            [offset for offset, _ in sample_plan],
            sorted(offset for offset, _ in sample_plan),
        )

    def test_medium_file_sampling_uses_five_distributed_blocks(self):
        profile, sample_plan = _build_partial_sample_plan(512 * 1024 * 1024)

        self.assertEqual(profile, "multipoint-v2:5:524288")
        self.assertEqual(len(sample_plan), 5)
        self.assertEqual(sum(length for _, length in sample_plan),
                         5 * 512 * 1024)

    def test_large_hdd_hashing_is_single_lane_while_ssd_stays_eight(self):
        paths = (
            [f"C:\\ssd-large-{index}.bin" for index in range(10)]
            + [f"D:\\hdd-large-{index}.bin" for index in range(10)]
        )

        def media_type(path):
            return "ssd" if path.upper().startswith("C:") else "hdd"

        with patch("disk_utils.get_path_media_type",
                   side_effect=media_type):
            plan = build_hash_worker_plan(paths, paths)
            self.assertEqual(plan["C:"]["workers"], 8)
            self.assertEqual(plan["D:"]["workers"], 1)
            self.assertTrue(plan["C:"]["has_large_file"])
            self.assertTrue(plan["D:"]["has_large_file"])

            with StorageAwareHashExecutor(paths, paths) as executor:
                self.assertEqual(executor.total_workers, 9)
                self.assertIn("C: 固态盘 · 最多同时读取8个文件 · 大文件", executor.description)
                self.assertIn("D: 机械硬盘 · 最多同时读取1个文件 · 大文件", executor.description)

    def test_cross_dir_mode_prunes_sizes_repeated_only_in_one_dir(self):
        files = [
            ("C:\\A\\reference.bin", 100, "C:\\A"),
            ("D:\\B\\internal-1.bin", 200, "D:\\B"),
            ("D:\\B\\internal-2.bin", 200, "D:\\B"),
        ]
        results = []
        thread = MultiDirHashThread(files, mode=1)
        thread.finished.connect(results.append)

        with patch("dedup.compute_partial_hash") as partial_hash:
            thread.run()

        partial_hash.assert_not_called()
        self.assertEqual(results, [[]])

    def test_cross_dir_mode_prunes_partial_matches_from_one_dir(self):
        files = [
            ("C:\\A\\reference.bin", 100, "C:\\A"),
            ("D:\\B\\internal-1.bin", 100, "D:\\B"),
            ("D:\\B\\internal-2.bin", 100, "D:\\B"),
        ]

        def partial_hash(path, *_args):
            return "reference-sample" if "reference" in path \
                else "b-only-sample"

        results = []
        thread = MultiDirHashThread(files, mode=1)
        thread.finished.connect(results.append)
        with patch("dedup.compute_partial_hash",
                   side_effect=partial_hash) as partial, \
                patch("dedup.compute_file_hash") as full:
            thread.run()

        self.assertEqual(partial.call_count, 3)
        full.assert_not_called()
        self.assertEqual(results, [[]])

    def test_cross_dir_early_pruning_preserves_real_matches(self):
        files = [
            ("C:\\A\\reference.bin", 100, "C:\\A"),
            ("D:\\B\\match.bin", 100, "D:\\B"),
            ("D:\\B\\other.bin", 100, "D:\\B"),
        ]

        def partial_hash(path, *_args):
            return "matching-sample" if "other" not in path \
                else "other-sample"

        full_paths = []

        def full_hash(path, *_args):
            full_paths.append(path)
            return "matching-full-hash"

        results = []
        thread = MultiDirHashThread(files, mode=1)
        thread.finished.connect(results.append)
        with patch("dedup.compute_partial_hash", side_effect=partial_hash), \
                patch("dedup.compute_file_hash", side_effect=full_hash):
            thread.run()

        self.assertEqual(set(full_paths), {files[0][0], files[1][0]})
        self.assertEqual(len(results), 1)
        self.assertEqual(len(results[0]), 1)
        self.assertEqual(len(results[0][0]["files"]), 2)
        self.assertTrue(results[0][0]["cross_dir"])

    def test_size_only_threshold_skips_hash_for_larger_files(self):
        threshold = 1024 ** 3
        file_size = threshold + 1
        files = [
            ("C:\\A\\large-a.mkv", file_size, "C:\\A"),
            ("C:\\B\\large-b.mkv", file_size, "C:\\B"),
        ]
        results = []
        thread = MultiDirHashThread(
            files, mode=1, size_only_threshold_bytes=threshold)
        thread.finished.connect(results.append)

        with patch("dedup.compute_partial_hash") as partial, \
                patch("dedup.compute_file_hash") as full:
            thread.run()

        partial.assert_not_called()
        full.assert_not_called()
        self.assertEqual(len(results), 1)
        self.assertEqual(len(results[0]), 1)
        self.assertTrue(results[0][0]["size_only"])
        self.assertTrue(results[0][0]["cross_dir"])
        self.assertEqual(results[0][0]["hash"],
                         f"size-only:{file_size}")

    def test_size_only_threshold_is_strictly_greater_than(self):
        threshold = 1024 ** 3
        files = [
            ("C:\\A\\boundary-a.mkv", threshold, "C:\\A"),
            ("C:\\B\\boundary-b.mkv", threshold, "C:\\B"),
        ]
        results = []
        thread = MultiDirHashThread(
            files, mode=1, size_only_threshold_bytes=threshold)
        thread.finished.connect(results.append)

        with patch("dedup.compute_partial_hash",
                   return_value="sample-hash") as partial, \
                patch("dedup.compute_file_hash",
                      return_value="full-hash") as full:
            thread.run()

        self.assertEqual(partial.call_count, 2)
        self.assertEqual(full.call_count, 2)
        self.assertEqual(len(results[0]), 1)
        self.assertFalse(results[0][0].get("size_only", False))

    def test_size_only_cross_dir_mode_ignores_one_directory_groups(self):
        threshold = 1024 ** 3
        file_size = threshold + 1
        files = [
            ("C:\\B\\large-1.mkv", file_size, "C:\\B"),
            ("C:\\B\\large-2.mkv", file_size, "C:\\B"),
        ]
        results = []
        thread = MultiDirHashThread(
            files, mode=1, size_only_threshold_bytes=threshold)
        thread.finished.connect(results.append)

        with patch("dedup.compute_partial_hash") as partial, \
                patch("dedup.compute_file_hash") as full:
            thread.run()

        partial.assert_not_called()
        full.assert_not_called()
        self.assertEqual(results, [[]])

    def test_size_only_ui_is_off_by_default(self):
        window = MultiDirDedupWindow()
        try:
            self.assertFalse(window.size_only_large_cb.isChecked())
            self.assertFalse(window.size_only_threshold_spin.isEnabled())
            self.assertEqual(window.size_only_threshold_spin.value(), 1.0)
            window.size_only_large_cb.setChecked(True)
            self.assertTrue(window.size_only_threshold_spin.isEnabled())
        finally:
            window.close()

    def test_theme_is_applied_and_primary_actions_are_marked(self):
        apply_app_theme(self.app)
        window = FileCopierWindow()
        try:
            self.assertEqual(self.app.styleSheet(), APP_STYLESHEET)
            self.assertEqual(window.scan_btn.property("role"), "primary")
            self.assertEqual(window.copy_btn.property("role"), "primary")
        finally:
            window.close()


if __name__ == "__main__":
    unittest.main()
