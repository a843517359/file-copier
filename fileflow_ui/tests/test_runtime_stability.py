import atexit
import logging
import os
import subprocess
import sys
from pathlib import Path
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

    @unittest.skipUnless(os.name == 'nt', 'Windows process handles')
    def test_marker_probe_uses_only_read_access_and_keeps_unknown_owners(self):
        with patch('dedup.ctypes.WinDLL') as library, patch('dedup.os.kill') as signal:
            kernel = library.return_value
            kernel.OpenProcess.return_value = 0
            for error, retain in [(87, False), (5, True), (8, True)]:
                with patch('dedup.ctypes.get_last_error', return_value=error):
                    self.assertEqual(dedup._process_is_running(1234), retain)
            kernel.OpenProcess.return_value = 42
            for wait_status, retain in [(0, False), (258, True), (0xFFFFFFFF, True)]:
                kernel.WaitForSingleObject.return_value = wait_status
                self.assertEqual(dedup._process_is_running(1234), retain)
                kernel.OpenProcess.assert_called_with(0x00100000, False, 1234)
                kernel.WaitForSingleObject.assert_called_with(42, 0)
                kernel.CloseHandle.assert_called_with(42)
            signal.assert_not_called()

    @unittest.skipUnless(os.name == 'nt', 'Windows process handles')
    def test_live_sibling_hash_marker_is_preserved(self):
        child = subprocess.Popen([sys.executable, '-c', 'input()'], stdin=subprocess.PIPE)
        try:
            with tempfile.TemporaryDirectory(dir=_DATA_DIR) as directory:
                root = Path(directory)
                marker = root / (str(child.pid) + '-1.txt')
                marker.write_text(str(root / 'photo.jpg'), encoding='utf-8')
                with patch.object(dedup, '_HASH_MARKER_DIR', directory), patch.object(
                        dedup, '_CRASH_LOG', str(root / 'legacy.log')), patch(
                        'dedup.os.kill', side_effect=AssertionError('must not signal a process')):
                    dedup._load_skip_list()
                self.assertTrue(marker.exists())
                self.assertIsNone(child.poll())
        finally:
            child.communicate(input=b'\n', timeout=10)
        self.assertEqual(child.returncode, 0)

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

    def test_partial_hash_rereads_file(self):
        with tempfile.TemporaryDirectory(dir=_DATA_DIR) as temp_dir:
            path = os.path.join(temp_dir, 'sample.bin')
            with open(path, 'wb') as sample:
                sample.write(b'photo-data' * 1024)
            first = dedup.compute_partial_hash(path)
            with patch('builtins.open', wraps=open) as reading:
                self.assertEqual(dedup.compute_partial_hash(path), first)
            self.assertTrue(first)
            reading.assert_any_call(path, 'rb')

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
                    patch.object(dedup, "_MEDIUM_SAMPLE_BYTES", 8):
                first_hash = dedup.compute_partial_hash(
                    first_path, head_bytes=8, tail_bytes=8)
                second_hash = dedup.compute_partial_hash(
                    second_path, head_bytes=8, tail_bytes=8)

            self.assertNotEqual(first_hash, second_hash)

    def test_startup_hashing_and_exit_never_open_legacy_digest_files(self):
        with tempfile.TemporaryDirectory(dir=_DATA_DIR) as temp_dir:
            root = Path(temp_dir)
            (root / 'cache').mkdir()
            legacy = [root / '_hash_cache.pkl', root / 'cache' / 'full_hash_cache.pkl',
                      root / 'cache' / 'partial_hash_cache.pkl']
            for path in legacy:
                path.write_bytes(b'legacy fixture')
            source = root / 'one.jpg'
            source.write_bytes(b'photo')
            script = """
import os, sys
from PyQt6.QtWidgets import QApplication
def watch(event, args):
    if event == 'open' and isinstance(args[0], str) and args[0].endswith('.pkl'):
        print('OPENED_PICKLE', args[0])
sys.addaudithook(watch)
sys.frozen = True
sys.executable = os.path.join(sys.argv[1], 'FileFlow.exe')
import dedup
assert dedup.compute_partial_hash(sys.argv[2])
assert dedup.compute_file_hash(sys.argv[2])
"""
            result = subprocess.run([sys.executable, '-c', script, str(root), str(source)],
                env=dict(os.environ, FILE_COPY_TOOL_DATA_DIR=temp_dir),
                cwd=str(Path(dedup.__file__).parent), capture_output=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn(b'OPENED_PICKLE', result.stdout)
            self.assertTrue(all(path.read_bytes() == b'legacy fixture' for path in legacy))


if __name__ == "__main__":
    unittest.main()
