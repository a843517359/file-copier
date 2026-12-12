"""Task-center and independent-window controls must share the same hash job."""
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PyQt6.QtWidgets import QApplication, QMessageBox, QVBoxLayout, QWidget
from dedup import MultiDirDedupWindow, MultiDirHashThread
from task_center import TaskRow


class DuplicateTaskPauseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        for name in ('a.bin', 'b.bin'):
            (self.folder / name).write_bytes(b'photo')
        self.window = MultiDirDedupWindow()
        self.addCleanup(self.window.close)
        with patch('dedup.remember_directory'):
            self.window._add_source_path(str(self.folder))
        self.frame = QWidget()
        self.addCleanup(self.frame.close)
        self.center = SimpleNamespace(entries=QVBoxLayout(self.frame))
        self.started, self.stopped, self.release = (threading.Event() for _ in range(3))
        self.addCleanup(self.release.set)
        for name in ('information', 'warning', 'critical'):
            dialog = patch.object(QMessageBox, name)
            dialog.start()
            self.addCleanup(dialog.stop)

    def wait_for(self, predicate):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return
            time.sleep(0.005)
        self.fail('Expected task state was not reached')

    def slow_sample(self, path, head, tail, token):
        self.started.set()
        while not self.release.wait(0.01):
            if token.is_set():
                self.stopped.set()
                return ''
        return 'same-sample'

    def running_task(self):
        self.window._start_scan()
        self.wait_for(self.started.is_set)
        return TaskRow(self.center, self.window, '查找重复文件', 'hash_thread', self.window.hash_thread)

    def test_center_pause_then_window_resume_retries_interrupted_reads(self):
        window = self.window
        with patch('dedup.compute_partial_hash', side_effect=self.slow_sample):
            row = self.running_task()
            row.pause.click()
            self.wait_for(self.stopped.is_set)
            self.assertTrue(window.hash_thread.is_paused())
            self.assertIn('已暂停', row.state.text())
            self.assertIn('已暂停', window.status_label.text())
            self.assertEqual(window.pause_btn.text(), '继续')
            self.release.set()
            window.pause_btn.click()
            self.wait_for(lambda: not window._task_is_busy())
        self.assertTrue(window.pause_btn.isHidden())
        self.assertFalse(window._hash_failures)
        self.assertEqual(len(window.dup_groups), 1)
        self.assertEqual(row.current(), (None, None))

    def test_window_pause_then_center_cancel_wakes_coordinator(self):
        window = self.window
        with patch('dedup.compute_partial_hash', side_effect=self.slow_sample):
            row = self.running_task()
            window.pause_btn.click()
            self.wait_for(self.stopped.is_set)
            row.refresh()
            self.assertEqual(row.pause.text(), '继续')
            row.cancel.click()
            self.wait_for(lambda: not window._task_is_busy())
        self.assertFalse(window.dup_groups)
        self.assertIn('已取消', window.summary_label.text())
        self.assertTrue(window.pause_btn.isHidden())

    def test_size_only_group_honors_pause_during_metadata_checks(self):
        worker = MultiDirHashThread([(str(path), 5, str(self.folder))
                                     for path in self.folder.iterdir()], size_only_threshold_bytes=1)
        entered = threading.Event()
        checkpoint = worker._pause_checkpoint
        def observe_checkpoint():
            entered.set()
            return checkpoint()
        worker.pause()
        with patch.object(worker, '_pause_checkpoint', side_effect=observe_checkpoint):
            worker.start()
            try:
                self.assertTrue(entered.wait(timeout=3))
                self.assertTrue(worker.isRunning())
                worker.resume()
                self.assertTrue(worker.wait(3000))
                self.assertEqual(len(worker._groups_result), 1)
            finally:
                worker.cancel()
                worker.wait(3000)


if __name__ == '__main__':
    unittest.main()
