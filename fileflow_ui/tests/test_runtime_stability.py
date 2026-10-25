import atexit
import logging
import os
import pickle
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
_DATA_DIR = tempfile.mkdtemp(prefix="file-copier-runtime-tests-")
atexit.register(shutil.rmtree, _DATA_DIR, True)
os.environ.setdefault("FILE_COPY_TOOL_DATA_DIR", _DATA_DIR)

from PyQt6.QtCore import QThread
from PyQt6.QtWidgets import QApplication

import dedup
from app_runtime import (
    APP_NAME,
    cancel_and_wait_for_threads,
    get_app_data_dir,
    install_crash_logging,
)


class _DelayedCancelThread(QThread):
    def __init__(self):
        super().__init__()
        self.cancel_called = False

    def cancel(self):
        self.cancel_called = True

    def run(self):
        while not self.cancel_called:
            self.msleep(5)
        # 模拟正在收尾的文件操作，确保关闭逻辑不会只等待固定 2 秒。
        self.msleep(120)


class RuntimeStabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_shutdown_waits_until_thread_has_really_finished(self):
        thread = _DelayedCancelThread()
        thread.start()
        deadline = time.monotonic() + 1
        while not thread.isRunning() and time.monotonic() < deadline:
            time.sleep(0.005)

        started = time.monotonic()
        count = cancel_and_wait_for_threads([thread, thread, None])
        elapsed = time.monotonic() - started

        self.assertEqual(count, 1)
        self.assertTrue(thread.cancel_called)
        self.assertFalse(thread.isRunning())
        self.assertGreaterEqual(elapsed, 0.1)

    def test_completed_hash_removes_inflight_marker(self):
        with tempfile.TemporaryDirectory(dir=_DATA_DIR) as temp_dir:
            marker_dir = os.path.join(temp_dir, "markers")
            file_path = os.path.join(temp_dir, "sample.bin")
            with open(file_path, "wb") as sample:
                sample.write(b"stable hash input")

            with patch.object(dedup, "_HASH_MARKER_DIR", marker_dir):
                result = dedup.compute_file_hash(file_path)

            self.assertTrue(result)
            markers = os.listdir(marker_dir) if os.path.isdir(marker_dir) else []
            self.assertEqual(markers, [])

    def test_crashed_hash_marker_is_skipped_on_next_start(self):
        with tempfile.TemporaryDirectory(dir=_DATA_DIR) as temp_dir:
            marker_dir = os.path.join(temp_dir, "markers")
            os.makedirs(marker_dir)
            file_path = os.path.join(temp_dir, "crashing.bin")
            with open(file_path, "wb") as sample:
                sample.write(b"data")
            marker_path = os.path.join(
                marker_dir, f"{os.getpid()}-12345.txt")
            with open(marker_path, "w", encoding="utf-8") as marker:
                marker.write(file_path)

            with patch.object(dedup, "_HASH_MARKER_DIR", marker_dir), \
                    patch.object(dedup, "_CRASH_LOG",
                                 os.path.join(temp_dir, "legacy.txt")):
                dedup._SKIP_PATHS.clear()
                dedup._load_skip_list()
                result = dedup.compute_file_hash(file_path)

            self.assertEqual(result, "")
            self.assertFalse(os.path.exists(marker_path))

    def test_windows_invalid_process_handle_is_treated_as_stopped(self):
        with patch("dedup.os.kill", side_effect=SystemError("invalid handle")):
            self.assertFalse(dedup._process_is_running(999999))

    def test_rotating_crash_log_is_written(self):
        log_dir = os.path.join(_DATA_DIR, "logging-test")
        log_path = install_crash_logging(
            log_dir,
            install_hooks=False,
            enable_faulthandler=False,
        )
        logger = logging.getLogger(APP_NAME)
        logger.error("runtime stability test entry")
        for handler in logger.handlers:
            handler.flush()

        self.assertEqual(log_path, os.path.join(log_dir, "file-copier.log"))
        with open(log_path, "r", encoding="utf-8") as log_file:
            self.assertIn("runtime stability test entry", log_file.read())

    def test_hash_caches_use_app_local_data_directory(self):
        expected = os.path.join(get_app_data_dir(), "cache")
        self.assertEqual(dedup._CACHE_DIR, expected)
        self.assertEqual(
            dedup._CACHE_FILE,
            os.path.join(expected, "full_hash_cache.pkl"),
        )
        self.assertEqual(
            dedup._PARTIAL_CACHE_FILE,
            os.path.join(expected, "partial_hash_cache.pkl"),
        )

    def test_partial_hash_is_persisted_but_comparisons_reread_content(self):
        with tempfile.TemporaryDirectory(dir=_DATA_DIR) as temp_dir:
            file_path = os.path.join(temp_dir, "partial.bin")
            with open(file_path, "wb") as output:
                output.write(b"partial-cache-data" * 1024)
            with dedup._cache_lock:
                dedup._partial_hash_cache.pop(
                    os.path.abspath(file_path), None)

            with patch.object(dedup, "_maybe_checkpoint_cache"):
                first = dedup.compute_partial_hash(file_path)
            with patch("builtins.open", wraps=open) as reading:
                second = dedup.compute_partial_hash(file_path)

            self.assertTrue(first)
            self.assertEqual(second, first)
            reading.assert_any_call(os.path.abspath(file_path), "rb")
            self.assertIn(os.path.abspath(file_path), dedup._partial_hash_cache)

    def test_adaptive_partial_hash_detects_middle_block_difference(self):
        with tempfile.TemporaryDirectory(dir=_DATA_DIR) as temp_dir:
            first_path = os.path.join(temp_dir, "first.bin")
            second_path = os.path.join(temp_dir, "second.bin")
            first_data = bytearray(b"A" * 256)
            second_data = bytearray(first_data)
            second_data[124] = ord("B")
            with open(first_path, "wb") as output:
                output.write(first_data)
            with open(second_path, "wb") as output:
                output.write(second_data)

            with patch.object(dedup, "_MEDIUM_SAMPLE_THRESHOLD", 64), \
                    patch.object(dedup, "_MEDIUM_SAMPLE_BYTES", 8), \
                    patch.object(dedup, "_maybe_checkpoint_cache"):
                first_hash = dedup.compute_partial_hash(
                    first_path, head_bytes=8, tail_bytes=8)
                second_hash = dedup.compute_partial_hash(
                    second_path, head_bytes=8, tail_bytes=8)

            self.assertNotEqual(first_hash, second_hash)

    def test_dirty_cache_checkpoints_after_sixty_seconds(self):
        original_dirty = dedup._cache_dirty
        original_checkpoint = dedup._last_checkpoint_monotonic
        try:
            dedup._cache_dirty = True
            dedup._last_checkpoint_monotonic = 100.0
            with patch.object(dedup.time, "monotonic", return_value=160.1), \
                    patch.object(dedup, "save_hash_cache") as save:
                dedup._maybe_checkpoint_cache()
            save.assert_called_once_with()
            self.assertEqual(dedup._last_checkpoint_monotonic, 160.1)
        finally:
            dedup._cache_dirty = original_dirty
            dedup._last_checkpoint_monotonic = original_checkpoint

    def test_full_and_partial_caches_are_persisted_separately(self):
        with tempfile.TemporaryDirectory(dir=_DATA_DIR) as temp_dir:
            full_path = os.path.join(temp_dir, "full.pkl")
            partial_path = os.path.join(temp_dir, "partial.pkl")
            original_full = dedup._hash_cache
            original_partial = dedup._partial_hash_cache
            try:
                dedup._hash_cache = {
                    "C:\\full.bin": ("full-hash", 1.0, 100),
                }
                dedup._partial_hash_cache = {
                    "C:\\partial.bin": (
                        "partial-hash", 2.0, 200,
                        "edges-v2:4096:4096"),
                }
                with patch.object(dedup, "_CACHE_FILE", full_path), \
                        patch.object(dedup, "_PARTIAL_CACHE_FILE",
                                     partial_path):
                    dedup._save_hash_cache_sync()
            finally:
                dedup._hash_cache = original_full
                dedup._partial_hash_cache = original_partial

            with open(full_path, "rb") as full_file:
                full_data = pickle.load(full_file)
            with open(partial_path, "rb") as partial_file:
                partial_data = pickle.load(partial_file)
            self.assertIn("C:\\full.bin", full_data["entries"])
            self.assertNotIn("C:\\partial.bin", full_data["entries"])
            self.assertIn("C:\\partial.bin", partial_data["entries"])
            self.assertNotIn("C:\\full.bin", partial_data["entries"])

    def test_legacy_full_hash_cache_is_migrated(self):
        with tempfile.TemporaryDirectory(dir=_DATA_DIR) as temp_dir:
            legacy_path = os.path.join(temp_dir, "_hash_cache.pkl")
            full_path = os.path.join(temp_dir, "full_hash_cache.pkl")
            partial_path = os.path.join(temp_dir, "partial_hash_cache.pkl")
            legacy_entries = {
                "C:\\legacy.bin": ("legacy-full-hash", 3.0, 300),
            }
            with open(legacy_path, "wb") as legacy_file:
                pickle.dump(
                    {"_v": dedup._CACHE_VERSION,
                     "entries": legacy_entries},
                    legacy_file,
                    protocol=pickle.HIGHEST_PROTOCOL,
                )

            original_full = dedup._hash_cache
            original_partial = dedup._partial_hash_cache
            original_dirty = dedup._cache_dirty
            original_generation = dedup._cache_generation
            try:
                with patch.object(dedup, "_CACHE_FILE", full_path), \
                        patch.object(dedup, "_PARTIAL_CACHE_FILE",
                                     partial_path), \
                        patch.object(dedup, "_LEGACY_CACHE_FILE",
                                     legacy_path):
                    dedup._load_hash_cache()
                    self.assertEqual(dedup._hash_cache, legacy_entries)
                    self.assertEqual(dedup._partial_hash_cache, {})
                    self.assertTrue(os.path.isfile(full_path))
            finally:
                dedup._hash_cache = original_full
                dedup._partial_hash_cache = original_partial
                dedup._cache_dirty = original_dirty
                dedup._cache_generation = original_generation

            with open(full_path, "rb") as full_file:
                migrated = pickle.load(full_file)
            self.assertEqual(migrated["entries"], legacy_entries)


if __name__ == "__main__":
    unittest.main()
