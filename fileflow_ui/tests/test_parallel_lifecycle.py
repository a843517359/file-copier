"""Exercise queued Qt results, native thread lifetime and modal task changes."""
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

QA = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '.qa_runtime',
                                  'parallel-lifecycle-tests'))
os.makedirs(QA, exist_ok=True)
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
os.environ.setdefault('FILE_COPY_TOOL_DATA_DIR', os.path.join(QA, 'data'))
os.environ.setdefault('FILE_COPY_TOOL_SETTINGS_PATH', os.path.join(QA, 'settings.ini'))

from PyQt6.QtCore import QThread, pyqtSignal
from PyQt6.QtWidgets import QApplication, QMessageBox
import dedup


class ControlledScan(QThread):
    finished = pyqtSignal(list)
    error = pyqtSignal(str)

    def __init__(self, records, snapshots=None, blocked=False, error=False):
        super().__init__()
        self.records = records
        self.file_snapshots = snapshots or {}
        self.failures = []
        self._cancelled = False
        self.error_result = error
        self.emitted = threading.Event()
        self.release = threading.Event()
        if not blocked:
            self.release.set()

    def cancel(self):
        self._cancelled = True
        self.release.set()

    def run(self):
        if self.error_result:
            self.error.emit('scan incomplete')
        self.finished.emit(self.records)
        self.emitted.set()
        self.release.wait(3)


class ControlledDelete(QThread):
    finished = pyqtSignal(int, int, list, list)
    error = pyqtSignal(str)
    progress = pyqtSignal(int, int)
    current_file = pyqtSignal(str)
    file_result = pyqtSignal(str, str, str, str)

    def __init__(self, results, error=False, blocked=False):
        super().__init__()
        self.results = results
        self.history_id = 'saved-task'
        self.cancelled = False
        self._cancelled = False
        self.error_result = error
        self.emitted = threading.Event()
        self.release = threading.Event()
        if not blocked:
            self.release.set()

    def cancel(self):
        self.cancelled = self._cancelled = True
        self.release.set()

    def run(self):
        if self.error_result:
            self.error.emit('interrupted after partial results')
        else:
            self.finished.emit(0, 1, ['recycle denied'], [self.results[0]['path']])
        self.emitted.set()
        self.release.wait(3)


class ParallelLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='case-', dir=QA)
        self.root = Path(self.temp.name)
        self.source = self.root / 'source'
        self.source.mkdir()
        self.file = self.source / 'only.txt'
        self.file.write_bytes(b'data')
        self.records = [(str(self.file), 4, str(self.source))]
        self.snapshot = dict(size=4, mtime_ns=self.file.stat().st_mtime_ns,
                             ino=self.file.stat().st_ino, dev=self.file.stat().st_dev)
        self.windows = []
        self.threads = []
        self.dialogs = {}
        for name in ('information', 'warning', 'critical', 'question'):
            patcher = patch.object(QMessageBox, name, return_value=QMessageBox.StandardButton.No)
            self.dialogs[name] = patcher.start()
            self.addCleanup(patcher.stop)
        self.env = patch.dict(os.environ, {
            'FILE_COPY_TOOL_DATA_DIR': str(self.root / 'data'),
            'FILE_COPY_TOOL_SETTINGS_PATH': str(self.root / 'settings.ini'),
            'TMP': str(self.root), 'TEMP': str(self.root),
        })
        self.env.start()

    def tearDown(self):
        for thread in self.threads:
            thread.cancel()
        for thread in self.threads:
            self.assertTrue(thread.wait(3000))
        for window in self.windows:
            window.close()
        self.app.processEvents()
        self.env.stop()
        self.temp.cleanup()

    def window(self):
        window = dedup.MultiDirDedupWindow()
        window._add_source_path(str(self.source))
        self.windows.append(window)
        return window

    def drain(self, condition=lambda: True):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            self.app.processEvents()
            if condition():
                self.app.processEvents()
                return
            time.sleep(.002)
        self.fail('Qt background task did not settle')

    def scan(self, window, blocked=False):
        worker = ControlledScan(self.records, {str(self.file): self.snapshot}, blocked)
        self.threads.append(worker)
        with patch.object(dedup, 'MultiDirScanThread', return_value=worker):
            window._start_scan()
        self.assertTrue(worker.emitted.wait(2))
        return worker

    def cleanup_evidence(self, window):
        retained = self.source / 'retained.txt'
        retained.write_bytes(b'data')
        window.scan_results = self.records + [(str(retained), 4, str(self.source))]
        window._scan_evidence_records = list(window.scan_results)
        window._scan_snapshots = {path: dedup.snapshot_file(path)
                                  for path, _, _ in window.scan_results}
        window.dup_groups = [dict(hash='verified-duplicate-content', files=[
            (index, os.path.relpath(path, source), size, source)
            for index, (path, size, source) in enumerate(window.scan_results)])]
        return dict(path=str(retained), source_snapshot=window._scan_snapshots[str(retained)],
                    size_only=False)

    def recycle_fixture(self, path):
        self.assertEqual(os.path.commonpath((os.path.abspath(path), str(self.root))), str(self.root))
        Path(path).unlink()

    def test_cancel_after_scan_stopped_but_before_result_delivery_never_starts_hash(self):
        window = self.window()
        worker = self.scan(window)
        self.assertTrue(worker.wait(2000))
        with patch.object(dedup, 'MultiDirHashThread') as hashing:
            window._cancel_operation()
            self.drain(lambda: window.scan_thread is None)
        hashing.assert_not_called()
        self.assertIn('已取消', window.summary_label.text())
        self.assertFalse(window._task_is_busy())

    def test_close_after_scan_stopped_does_not_launch_hash_or_show_dialog(self):
        window = self.window()
        worker = self.scan(window)
        self.assertTrue(worker.wait(2000))
        with patch.object(dedup, 'MultiDirHashThread') as hashing:
            window.close()
            self.drain(lambda: window.scan_thread is None)
        hashing.assert_not_called()
        for dialog in self.dialogs.values():
            dialog.assert_not_called()

    def test_custom_result_does_not_release_worker_before_native_thread_finishes(self):
        window = self.window()
        worker = self.scan(window, blocked=True)
        with patch.object(dedup, 'MultiDirHashThread') as hashing:
            self.app.processEvents()
            self.assertTrue(worker.isRunning())
            self.assertIs(window.scan_thread, worker)
            self.assertIn(worker, window._lifecycle_workers)
            hashing.assert_not_called()
            window.close()
            self.assertFalse(worker.isRunning())
            self.drain(lambda: not window._lifecycle_workers)
        hashing.assert_not_called()

    def test_new_task_ignores_error_signal_from_previous_worker(self):
        window = self.window()
        old = self.scan(window)
        self.assertTrue(old.wait(2000))
        window._cancel_operation()
        self.drain(lambda: window.scan_thread is None)
        current = self.scan(window, blocked=True)
        old.error.emit('stale result from old generation')
        self.app.processEvents()
        self.assertIs(window.scan_thread, current)
        self.assertFalse(window._cancel_requested)
        self.dialogs['critical'].assert_not_called()
        window.close()

    def test_scan_error_followed_by_finally_result_never_launches_hash(self):
        window = self.window()
        worker = ControlledScan(self.records, error=True)
        self.threads.append(worker)
        with patch.object(dedup, 'MultiDirScanThread', return_value=worker), \
                patch.object(dedup, 'MultiDirHashThread') as hashing:
            window._start_scan()
            self.assertTrue(worker.emitted.wait(2))
            self.assertTrue(worker.wait(2000))
            self.drain(lambda: window.scan_thread is None)
        hashing.assert_not_called()
        self.dialogs['critical'].assert_called_once()

    def test_cancelling_one_window_does_not_cancel_another_window(self):
        first, second = self.window(), self.window()
        worker_a = self.scan(first, blocked=True)
        worker_b = self.scan(second, blocked=True)
        first._cancel_operation()
        self.drain(lambda: first.scan_thread is None)
        self.assertTrue(worker_a._cancelled)
        self.assertFalse(worker_b._cancelled)
        self.assertTrue(worker_b.isRunning())
        self.assertIs(second.scan_thread, worker_b)
        second.close()

    def test_delete_confirmation_returning_after_close_cannot_start_worker(self):
        window = self.window()
        self.cleanup_evidence(window)
        def confirm(*args):
            window.close()
            return True
        with patch.object(window, '_confirm_file_operation', side_effect=confirm), \
                patch.object(dedup, 'DeleteThread') as deletion:
            window._start_delete(files_to_delete=self.records)
        deletion.assert_not_called()

    def test_move_confirmation_returning_after_cancellation_cannot_start_worker(self):
        window = self.window()
        self.cleanup_evidence(window)
        destination = self.root / 'destination'
        destination.mkdir()
        window.move_dest_edit.setText(str(destination))
        def confirm(*args):
            window._cancel_operation()
            return True
        with patch.object(window, '_confirm_file_operation', side_effect=confirm), \
                patch.object(dedup, 'MoveThread') as moving:
            window._start_move(files_to_move=self.records)
        moving.assert_not_called()

    def test_permanent_delete_prompt_cannot_restart_after_window_closes(self):
        window = self.window()
        result = dict(path=str(self.file), size=4, source_dir=str(self.source),
                      status='失败', reason='recycle denied', source_snapshot=self.snapshot)
        window.delete_thread = SimpleNamespace(results=[result], history_id='original', cancelled=False)
        def answer(*args):
            window.close()
            return QMessageBox.StandardButton.Yes
        self.dialogs['question'].side_effect = answer
        with patch.object(dedup, 'DeleteThread') as deletion:
            window._on_delete_finished(0, 1, ['recycle denied'], [str(self.file)])
        deletion.assert_not_called()
        self.assertTrue(self.file.exists())

    def test_closed_window_adopts_completed_delete_without_prompting(self):
        window = self.window()
        result = dict(path=str(self.file), size=4, source_dir=str(self.source),
                      status='失败', reason='recycle denied')
        window.delete_thread = SimpleNamespace(results=[result], history_id='saved', cancelled=False)
        window._closing = True
        window._on_delete_finished(0, 1, ['recycle denied'], [str(self.file)])
        self.assertEqual(window.last_operation_results, [result])
        self.assertEqual(window._last_operation_history_id, 'saved')
        for dialog in self.dialogs.values():
            dialog.assert_not_called()

    def test_worker_error_adopts_partial_results_after_native_exit(self):
        window = self.window()
        self.cleanup_evidence(window)
        result = dict(path=str(self.file), size=4, source_dir=str(self.source),
                      status='失败', reason='device disconnected')
        worker = ControlledDelete([result], error=True, blocked=True)
        self.threads.append(worker)
        with patch.object(window, '_confirm_file_operation', return_value=True), \
                patch.object(dedup, 'DeleteThread', return_value=worker):
            window._start_delete(files_to_delete=self.records)
        self.assertTrue(worker.emitted.wait(2))
        self.app.processEvents()
        self.assertIs(window.delete_thread, worker)
        self.assertEqual(window.last_operation_results, [])
        worker.release.set()
        self.drain(lambda: window.delete_thread is None)
        self.assertEqual(window.last_operation_results, [result])
        self.assertEqual(window._last_operation_history_id, 'saved-task')
        self.assertTrue(window.results_btn.isEnabled())
        self.dialogs['critical'].assert_called_once()

    def test_history_retry_preserves_original_snapshot_and_rejects_legacy_missing_snapshot(self):
        window = self.window()
        retained = self.cleanup_evidence(window)
        old_snapshot = dict(self.snapshot, mtime_ns=1)
        record = dict(path=str(self.file), size=4, source_dir=str(self.source),
                      status='失败', source_snapshot=old_snapshot, duplicate_cleanup=True,
                      retained_candidates=[retained])
        with patch.object(window, '_start_delete') as begin:
            window._retry_delete_results([record])
        begin.assert_called_once()
        self.assertEqual(window._next_source_snapshots, {str(self.file): old_snapshot})
        with patch.object(window, '_start_delete') as begin:
            window._retry_delete_results([dict(record, source_snapshot=None)])
        begin.assert_not_called()
        self.dialogs['warning'].assert_called_once()

    def test_declined_retry_does_not_reuse_old_snapshot_for_a_new_cleanup(self):
        window = self.window()
        retained = self.cleanup_evidence(window)
        record = dict(path=str(self.file), size=4, source_dir=str(self.source), status='失败',
                      source_snapshot=dict(self.snapshot, mtime_ns=1), duplicate_cleanup=True,
                      retained_candidates=[retained])
        with patch.object(window, '_confirm_file_operation', return_value=False):
            window._retry_delete_results([record])
        self.assertIsNone(window._next_source_snapshots)
        self.assertFalse(window._next_cleanup_is_retry)
        self.assertIsNone(window._next_retained_candidates)
        worker = ControlledDelete([dict(record, reason='not changed')])
        self.threads.append(worker)
        with patch.object(window, '_confirm_file_operation', return_value=True), \
                patch.object(dedup, 'DeleteThread', return_value=worker):
            window._start_delete(files_to_delete=self.records)
        self.assertEqual(worker.source_snapshots, {str(self.file): window._scan_snapshots[str(self.file)]})
        self.assertIsNotNone(worker.retained_candidates)
        self.drain(lambda: window.delete_thread is None)

    def test_real_scan_and_hash_transfer_original_snapshots_and_finish_one_task(self):
        second = self.source / 'other.txt'
        second.write_bytes(b'data')
        window = self.window()
        window._start_scan()
        self.drain(lambda: not window._task_is_busy())
        self.assertEqual(len(window.dup_groups), 1)
        self.assertEqual(len(window.dup_groups[0]['files']), 2)
        self.assertEqual(set(window._scan_snapshots), {str(self.file), str(second)})
        self.assertFalse(window._scan_failures)
        self.assertFalse(window._hash_failures)
        self.dialogs['critical'].assert_not_called()

    def test_history_failure_is_visible_without_changing_successful_file_outcome(self):
        window = self.window()
        self.cleanup_evidence(window)
        destination = self.root / 'destination'
        destination.mkdir()
        window.move_dest_edit.setText(str(destination))
        with patch.object(window, '_confirm_file_operation', return_value=True), \
                patch.object(dedup, 'record_operation', return_value=None):
            window._start_move(files_to_move=self.records)
            self.drain(lambda: window.move_thread is None)
        self.assertEqual([row['status'] for row in window.last_operation_results], ['成功'])
        self.assertEqual(Path(window.last_operation_results[0]['target']).read_bytes(), b'data')
        self.assertIn('记录未保存', window.status_bar.currentMessage())
        self.assertIn('记录未保存', window.summary_label.text())
        self.assertIn('记录未保存', window.status_label.toolTip())
        self.assertIn('记录保存位置', window.summary_label.toolTip())
        self.assertTrue(window.results_btn.isEnabled())

        self.file.write_bytes(b'data')
        self.cleanup_evidence(window)
        with patch.object(window, '_confirm_file_operation', return_value=True), \
                patch.object(dedup, 'record_operation', return_value='saved-again'):
            window._start_move(files_to_move=self.records)
            self.drain(lambda: window.move_thread is None)
        self.assertNotIn('记录未保存', window.status_bar.currentMessage())
        self.assertNotIn('记录未保存', window.summary_label.text())
        self.assertEqual(window.status_label.toolTip(), '')

    def test_cross_window_opposite_retained_copies_cannot_delete_the_last_original(self):
        other = self.source / 'other.txt'
        other.write_bytes(b'data')
        first, second = self.window(), self.window()
        for window in (first, second):
            window._start_scan()
            self.drain(lambda window=window: not window._task_is_busy())
            self.assertEqual(len(window.dup_groups), 1)
        with patch.object(first, '_confirm_file_operation', return_value=True), \
                patch.object(dedup.send2trash, 'send2trash', side_effect=self.recycle_fixture):
            first._start_delete(files_to_delete=[(str(other), 4, str(self.source))])
            self.drain(lambda: first.delete_thread is None)
        self.assertFalse(other.exists())
        self.assertTrue(self.file.exists())
        self.assertEqual(first.last_operation_results[0]['status'], '成功')
        with patch.object(dedup, 'DeleteThread') as deleting:
            second._start_delete(files_to_delete=self.records)
        deleting.assert_not_called()
        self.assertTrue(self.file.exists())
        self.assertIn('保留', self.dialogs['warning'].call_args.args[1])

    def test_two_cleanups_reuse_original_group_indexes_after_result_list_pruning(self):
        others = [self.source / 'second.txt', self.source / 'third.txt']
        for path in others:
            path.write_bytes(b'data')
        window = self.window()
        window._start_scan()
        self.drain(lambda: not window._task_is_busy())
        self.assertEqual(len(window._scan_evidence_records), 3)
        with patch.object(window, '_confirm_file_operation', return_value=True), \
                patch.object(dedup.send2trash, 'send2trash', side_effect=self.recycle_fixture):
            for path in others:
                window._start_delete(files_to_delete=[(str(path), 4, str(self.source))])
                self.drain(lambda: window.delete_thread is None)
                self.assertEqual(window.last_operation_results[0]['path'], str(path))
                self.assertEqual(window.last_operation_results[0]['status'], '成功')
        self.assertTrue(self.file.exists())
        self.assertFalse(any(path.exists() for path in others))
        self.assertEqual(len(window.scan_results), 1)
        self.assertEqual(len(window._scan_evidence_records), 3)

    def test_selecting_the_entire_duplicate_group_is_rejected_before_confirmation(self):
        window = self.window()
        self.cleanup_evidence(window)
        destination = self.root / 'destination'
        destination.mkdir()
        window.move_dest_edit.setText(str(destination))
        with patch.object(window, '_confirm_file_operation', return_value=True) as confirm, \
                patch.object(dedup, 'DeleteThread') as deleting, \
                patch.object(dedup, 'MoveThread') as moving:
            window._start_delete(files_to_delete=list(window.scan_results))
            window._start_move(files_to_move=list(window.scan_results))
        confirm.assert_not_called()
        deleting.assert_not_called()
        moving.assert_not_called()
        self.assertTrue(self.file.exists())

    def test_legacy_retry_is_rejected_and_cancelled_diff_retry_does_not_bypass_group_safety(self):
        window = self.window()
        record = dict(path=str(self.file), size=4, source_dir=str(self.source),
                      source_snapshot=dedup.snapshot_file(str(self.file)), status='失败')
        with patch.object(window, '_start_delete') as begin:
            window._retry_delete_results([record])
        begin.assert_not_called()
        with patch.object(window, '_confirm_file_operation', return_value=False) as confirm:
            window._retry_delete_results([dict(record, duplicate_cleanup=False)])
        confirm.assert_called_once()
        self.assertFalse(window._next_cleanup_is_retry)
        self.assertIsNone(window._next_retained_candidates)
        with patch.object(dedup, 'DeleteThread') as deleting:
            window._start_delete(files_to_delete=self.records)
        deleting.assert_not_called()
        self.assertTrue(self.file.exists())

    def test_move_destination_is_not_created_during_ui_confirmation(self):
        window = self.window()
        self.cleanup_evidence(window)
        destination = self.root / 'new-parent' / 'new-target'
        window.move_dest_edit.setText(str(destination))
        self.dialogs['question'].return_value = QMessageBox.StandardButton.Yes
        def decline(*args):
            self.assertFalse(destination.exists())
            return False
        with patch.object(window, '_confirm_file_operation', side_effect=decline):
            window._start_move(files_to_move=self.records)
        self.assertFalse(destination.exists())


if __name__ == '__main__':
    unittest.main()
