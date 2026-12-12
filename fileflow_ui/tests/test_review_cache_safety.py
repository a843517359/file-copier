"""Fresh comparisons and cleanup checks survive preserved file metadata."""
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PyQt6.QtWidgets import QApplication

import dedup
import disk_utils
from cleanup_safety import build_retained_candidates
from disk_utils import StorageAwareHashExecutor
from file_identity import snapshot_file
from task_guard import active_tasks


class FreshContentSafetyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.source = self.base / 'source'
        self.source.mkdir()
        self.a, self.b = self.source / 'a.bin', self.source / 'b.bin'
        for path in (self.a, self.b):
            path.write_bytes(b'AAAA')
        self.rows = [(str(path), 4, str(self.source)) for path in (self.a, self.b)]
        self.snapshots = {path: snapshot_file(path) for path, _, _ in self.rows}
        self.groups = [dict(hash='original-full-hash', files=[
            (i, Path(path).name, size, root) for i, (path, size, root) in enumerate(self.rows)])]
        self.env = patch.dict(os.environ, {'FILE_COPY_TOOL_DATA_DIR': str(self.base / 'data')})
        self.env.start()
        self.addCleanup(self.env.stop)

    def mutate(self, path, content=b'BBBB'):
        before = path.stat()
        with path.open('r+b') as output:
            output.write(content)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        if os.name == 'nt':
            # On the supported Windows runtime creation time also stays fixed.
            self.assertEqual(snapshot_file(path), self.snapshots[str(path)])

    def plan(self):
        return build_retained_candidates(self.groups, self.rows, self.snapshots, [str(self.b)])

    def worker(self, operation='delete', force=False):
        worker = (dedup.DeleteThread([self.rows[1]], force_permanent=force)
                  if operation == 'delete' else dedup.MoveThread([self.rows[1]], str(self.base / 'moved')))
        worker.source_snapshots = self.snapshots
        worker.retained_candidates = self.plan()
        return worker

    def test_both_hashes_reread_in_place_changes_despite_matching_metadata(self):
        for function in (dedup.compute_file_hash, dedup.compute_partial_hash):
            self.b.write_bytes(b'AAAA')
            before = function(str(self.b))
            self.snapshots[str(self.b)] = snapshot_file(self.b)
            self.mutate(self.b)
            self.assertNotEqual(function(str(self.b)), before)

    def test_new_scan_never_uses_old_cached_content_to_form_false_duplicates(self):
        for path in (self.a, self.b):
            dedup.compute_file_hash(str(path))
            dedup.compute_partial_hash(str(path))
        self.mutate(self.b)
        scan = dedup.MultiDirScanThread([str(self.source)], 0, 100)
        rows = []
        scan.finished.connect(rows.extend)
        scan.run()
        worker = dedup.MultiDirHashThread(rows, file_snapshots=scan.file_snapshots)
        groups = []
        worker.finished.connect(groups.extend)
        worker.run()
        self.assertEqual(groups, [])
        self.assertFalse(worker.failures)
        self.assertEqual(self.b.read_bytes(), b'BBBB')

    def test_deletion_and_move_recheck_changed_selected_content(self):
        for operation in ('delete', 'move'):
            with self.subTest(operation=operation):
                self.b.write_bytes(b'AAAA')
                self.snapshots[str(self.b)] = snapshot_file(self.b)
                worker = self.worker(operation)
                self.mutate(self.b)
                with patch('dedup.send2trash.send2trash') as recycle, \
                        patch('dedup.shutil.move') as moving:
                    worker.run()
                recycle.assert_not_called()
                moving.assert_not_called()
                self.assertEqual(worker.results[0]['status'], '失败')
                self.assertEqual(self.b.read_bytes(), b'BBBB')
        self.assertFalse(active_tasks())

    def test_changed_retained_content_cannot_authorize_deletion(self):
        worker = self.worker()
        self.mutate(self.a)
        with patch('dedup.send2trash.send2trash') as recycle:
            worker.run()
        recycle.assert_not_called()
        self.assertEqual(worker.results[0]['status'], '失败')
        self.assertTrue(self.b.exists())

    def test_permanent_fallback_rechecks_fresh_content_after_recycle_failure(self):
        worker = self.worker(force=True)
        def recycle_failed(path):
            self.mutate(self.a)
            raise OSError('isolated recycle failure')
        with patch('dedup.send2trash.send2trash', side_effect=recycle_failed):
            worker.run()
        self.assertEqual(worker.results[0]['status'], '失败')
        self.assertTrue(self.b.exists())
        self.assertEqual(self.a.read_bytes(), b'BBBB')

    def test_size_only_scan_never_authorizes_cleanup_of_different_contents(self):
        self.groups[0].update(hash='size-only:4', size_only=True)
        self.b.write_bytes(b'BBBB')
        self.snapshots[str(self.b)] = snapshot_file(self.b)
        for operation in ('delete', 'move'):
            with self.subTest(operation=operation):
                worker = self.worker(operation, force=True)
                with patch('dedup.compute_file_hash', wraps=dedup.compute_file_hash) as hashing, \
                        patch('dedup.send2trash.send2trash') as recycle, \
                        patch('dedup.shutil.move') as moving:
                    worker.run()
                self.assertCountEqual([call.args[0] for call in hashing.call_args_list],
                                      [str(self.a), str(self.b)])
                recycle.assert_not_called()
                moving.assert_not_called()
                self.assertEqual(worker.results[0]['status'], '跳过')
                self.assertIn('内容不同', worker.results[0]['reason'])
                self.assertEqual(self.a.read_bytes(), b'AAAA')
                self.assertEqual(self.b.read_bytes(), b'BBBB')

    def test_size_only_candidate_with_equal_contents_is_allowed_after_full_verification(self):
        self.groups[0].update(hash='size-only:4', size_only=True)
        worker = self.worker()
        with patch('dedup.compute_file_hash', wraps=dedup.compute_file_hash) as hashing, \
                patch('dedup.send2trash.send2trash', side_effect=os.unlink):
            worker.run()
        self.assertEqual(hashing.call_count, 2)
        self.assertEqual(worker.results[0]['status'], '成功')
        self.assertFalse(self.b.exists())
        self.assertTrue(self.a.exists())

    def test_size_only_retry_uses_original_witness_but_fresh_contents(self):
        self.groups[0].update(hash='size-only:4', size_only=True)
        self.b.write_bytes(b'BBBB')
        self.snapshots[str(self.b)] = snapshot_file(self.b)
        worker = self.worker()
        with patch('dedup.compute_file_hash', return_value=''), \
                patch('dedup.send2trash.send2trash') as recycle:
            worker.run()
        recycle.assert_not_called()
        self.assertEqual(worker.results[0]['status'], '失败')
        window = dedup.MultiDirDedupWindow()
        self.addCleanup(window.close)
        self.assertTrue(window._prepare_retry_snapshots(worker.results))
        retry = dedup.DeleteThread([self.rows[1]], force_permanent=True)
        retry.retained_candidates = window._cleanup_plan(
            retry.files, window._next_cleanup_is_retry, window._next_retained_candidates)
        retry.source_snapshots = window._next_source_snapshots
        with patch('dedup.send2trash.send2trash') as recycle:
            retry.run()
        recycle.assert_not_called()
        self.assertEqual(retry.results[0]['status'], '跳过')
        self.assertEqual(self.b.read_bytes(), b'BBBB')

    def test_verification_io_error_cannot_trigger_permanent_delete_prompt(self):
        self.groups[0].update(hash='size-only:4', size_only=True)
        worker = self.worker()
        completed = []
        worker.finished.connect(lambda *args: completed.append(args))
        with patch('dedup.verify_retained_content', side_effect=OSError('read error')), \
                patch('dedup.send2trash.send2trash') as recycle:
            worker.run()
        recycle.assert_not_called()
        self.assertEqual(completed[0][-1], [])
        self.assertEqual(worker.results[0]['status'], '失败')

    def test_content_read_failure_never_becomes_a_permanent_delete_candidate(self):
        worker = self.worker(force=True)
        with patch('dedup.compute_file_hash', side_effect=OSError('read failed')), \
                patch('dedup.send2trash.send2trash') as recycle:
            worker.run()
        recycle.assert_not_called()
        self.assertTrue(self.b.exists())
        self.assertEqual(worker.results[0]['status'], '失败')

    def test_cancel_during_cleanup_verification_does_not_touch_files(self):
        for operation in ('delete', 'move'):
            worker = self.worker(operation)
            entered = threading.Event()
            def reading(path, event):
                entered.set()
                event.wait(timeout=3)
                return ''
            with patch('dedup.compute_file_hash', side_effect=reading), \
                    patch('dedup.send2trash.send2trash') as recycle, \
                    patch('dedup.shutil.move') as moving:
                thread = threading.Thread(target=worker.run)
                thread.start()
                try:
                    self.assertTrue(entered.wait(timeout=2))
                    worker.cancel()
                finally:
                    worker.cancel()
                    thread.join(timeout=4)
            self.assertFalse(thread.is_alive())
            recycle.assert_not_called()
            moving.assert_not_called()
            self.assertEqual(worker.results[0]['status'], '未处理')
            self.assertFalse(active_tasks())

    def test_cancel_removes_verification_queued_for_shared_read_budget(self):
        worker = self.worker()
        entered, release, verifier_ready = threading.Event(), threading.Event(), threading.Event()
        def blocking_read():
            entered.set()
            release.wait(timeout=5)
        class ObservedExecutor(StorageAwareHashExecutor):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                verifier_ready.set()
        with patch('disk_utils.GLOBAL_HASH_WORKERS', 1):
            blocker = StorageAwareHashExecutor([str(self.a)])
            blocker.submit(str(self.a), blocking_read)
            self.assertTrue(entered.wait(timeout=2))
            with patch('cleanup_safety.StorageAwareHashExecutor', ObservedExecutor), \
                    patch('dedup.compute_file_hash') as hashing, \
                    patch('dedup.send2trash.send2trash') as recycle:
                thread = threading.Thread(target=worker.run)
                thread.start()
                try:
                    self.assertTrue(verifier_ready.wait(timeout=2))
                    worker.cancel()
                    thread.join(timeout=2)
                    self.assertFalse(thread.is_alive(), 'Cancellation must not wait behind another task')
                    hashing.assert_not_called()
                    recycle.assert_not_called()
                finally:
                    release.set()
                    blocker.shutdown(wait=True)
                    thread.join(timeout=4)
        self.assertEqual(worker.results[0]['status'], '未处理')
        self.assertFalse(active_tasks())


if __name__ == '__main__':
    unittest.main()
