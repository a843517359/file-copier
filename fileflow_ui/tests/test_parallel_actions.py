"""Real files verify that another window cannot invalidate a running task."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import dedup

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtWidgets import QApplication
from dedup import DeleteThread, MoveThread, compute_file_hash, compute_partial_hash
from file_identity import snapshot_file
from fill import FillCopyThread, FillScanThread
from main import CopyThread
from operation_history import HistoryStore
from rename import RenameThread
from task_guard import reserve_paths, active_tasks
from diff import DiffScanThread, DiffCompareThread


class ParallelActionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.source, self.target = self.base / 'source', self.base / 'target'
        self.source.mkdir()
        self.target.mkdir()
        self.path = self.source / 'file.bin'
        self.path.write_bytes(b'AAAA')
        self.files = [(str(self.path), 4, str(self.source))]
        self.env = patch.dict(os.environ, {'FILE_COPY_TOOL_DATA_DIR': str(self.base / 'data')})
        self.env.start()
        self.addCleanup(self.env.stop)

    def assert_no_leases(self):
        self.assertEqual(active_tasks(), [])

    def test_active_scan_prevents_delete_even_for_overlapping_child_root(self):
        worker = DeleteThread(self.files)
        worker.source_snapshots = {str(self.path): snapshot_file(self.path)}
        errors = []
        worker.error.connect(errors.append)
        with reserve_paths(read_paths=[str(self.base)], owner='扫描窗口', operation='重复比对'):
            with patch('dedup.send2trash.send2trash') as trash:
                worker.run()
            trash.assert_not_called()
        self.assertTrue(errors)
        self.assertIn('扫描窗口', worker.results[0]['reason'])
        self.assertEqual(worker.results[0]['status'], '失败')
        self.assertEqual(self.path.read_bytes(), b'AAAA')
        self.assertEqual(HistoryStore().get_task(worker.history_id)['counts']['失败'], 1)
        self.assert_no_leases()

    def test_same_size_same_mtime_replacement_is_not_moved(self):
        worker = MoveThread(self.files, str(self.target))
        worker.source_snapshots = {str(self.path): snapshot_file(self.path)}
        original = self.path.stat()
        replacement = self.source / 'replacement.tmp'
        replacement.write_bytes(b'BBBB')
        os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
        os.replace(replacement, self.path)
        worker.run()
        self.assertEqual(worker.results[0]['status'], '失败')
        self.assertIn('已更改', worker.results[0]['reason'])
        self.assertEqual(self.path.read_bytes(), b'BBBB')
        self.assertEqual(list(self.target.iterdir()), [])
        self.assert_no_leases()

    def test_missing_scan_snapshot_does_not_reach_recycle_or_permanent_fallback(self):
        worker = DeleteThread(self.files, force_permanent=True)
        worker.source_snapshots = {}
        with patch('dedup.send2trash.send2trash') as trash, patch('dedup.os.remove') as remove:
            worker.run()
        trash.assert_not_called()
        remove.assert_not_called()
        self.assertEqual(worker.results[0]['status'], '失败')
        self.assertIn('无法确认文件是否与上次扫描时相同', worker.results[0]['reason'])

    def test_successful_cleanup_keeps_original_snapshot_in_durable_history(self):
        snapshot = snapshot_file(self.path)
        worker = DeleteThread(self.files)
        worker.source_snapshots = {str(self.path): snapshot}
        recycled = self.base / 'recycled.bin'
        with patch('dedup.send2trash.send2trash', side_effect=lambda path: os.rename(path, recycled)):
            worker.run()
        self.assertEqual(worker.results[0]['status'], '成功')
        self.assertEqual(recycled.read_bytes(), b'AAAA')
        record = HistoryStore().get_task(worker.history_id)['records'][0]
        self.assertEqual(record['source_snapshot'], snapshot)
        self.assert_no_leases()

    def test_copy_fill_rename_and_move_respect_another_windows_source_read(self):
        scan = FillScanThread(str(self.source), str(self.target))
        scan.run()
        workers = [
            CopyThread(self.files, str(self.target)),
            FillCopyThread(str(self.source), str(self.target), scan.records),
            RenameThread([(str(self.path), str(self.source / 'renamed.bin'))]),
            MoveThread(self.files, str(self.target)),
        ]
        # Copy/fill may read the same source; writing that source must be denied.
        with reserve_paths(read_paths=[str(self.source)], owner='另一窗口', operation='扫描'):
            for worker in workers[2:]:
                worker.run()
                self.assertEqual(worker.results[0]['status'], '失败')
        # An active reader of the destination blocks both copy and fill writes.
        with reserve_paths(read_paths=[str(self.target)], owner='目标扫描窗口', operation='扫描'):
            for worker in workers[:2]:
                worker.run()
                self.assertEqual(worker.results[0]['status'], '失败')
                self.assertIn('目标扫描窗口', worker.results[0]['reason'])
        self.assertEqual(self.path.read_bytes(), b'AAAA')
        self.assertEqual(list(self.target.iterdir()), [])
        self.assert_no_leases()

    def test_old_hash_cache_does_not_reuse_another_files_identity(self):
        for hash_function in (compute_file_hash, compute_partial_hash):
            first = hash_function(str(self.path))
            original = self.path.stat()
            replacement = self.source / 'replacement.tmp'
            replacement.write_bytes(b'BBBB' if self.path.read_bytes() == b'AAAA' else b'AAAA')
            os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
            os.replace(replacement, self.path)
            second = hash_function(str(self.path))
            self.assertTrue(first and second)
            self.assertNotEqual(first, second)

    def test_guard_resolution_errors_still_report_every_file_and_release_ui(self):
        scan = FillScanThread(str(self.source), str(self.target))
        scan.run()
        cases = [
            (CopyThread(self.files, str(self.target)), 'main.reserve_paths', 'finished'),
            (FillCopyThread(str(self.source), str(self.target), scan.records), 'fill.reserve_paths', 'completed'),
            (RenameThread([(str(self.path), str(self.source / 'renamed.bin'))]), 'task_guard.reserve_paths', 'finished'),
            (DeleteThread(self.files), 'dedup.reserve_paths', 'error'),
            (MoveThread(self.files, str(self.target)), 'dedup.reserve_paths', 'error'),
        ]
        for worker, target, signal in cases:
            with self.subTest(worker=type(worker).__name__):
                terminal = []
                getattr(worker, signal).connect(lambda *args: terminal.append(args))
                with patch(target, side_effect=PermissionError('cannot resolve resource')):
                    worker.run()
                self.assertEqual(len(terminal), 1)
                self.assertEqual(len(worker.results), 1)
                self.assertEqual(worker.results[0]['status'], '失败')
                self.assertTrue(self.path.exists())
        self.assert_no_leases()

    def test_files_changed_during_actual_hashing_are_never_cached(self):
        for hash_function, cache in [(compute_file_hash, dedup._hash_cache),
                                     (compute_partial_hash, dedup._partial_hash_cache)]:
            self.path.write_bytes(b'AAAA')
            initial = self.path.stat()
            real_hasher = dedup.xxhash.xxh128()
            path = self.path

            class ChangingHasher:
                changed = False
                def update(self, value):
                    real_hasher.update(value)
                    if not self.changed:
                        self.changed = True
                        path.write_bytes(b'BBBB')
                        os.utime(path, ns=(initial.st_atime_ns, initial.st_mtime_ns + 10**9))
                def hexdigest(self):
                    return real_hasher.hexdigest()

            with dedup._cache_lock:
                cache.pop(str(self.path), None)
            with patch('dedup.xxhash.xxh128', return_value=ChangingHasher()):
                self.assertEqual(hash_function(str(self.path)), '')
            self.assertNotIn(str(self.path), cache)

    def test_difference_reads_are_refused_while_another_window_writes(self):
        scanner = DiffScanThread(str(self.source), str(self.target), 0, 100)
        comparer = DiffCompareThread(self.files_as_pairs(), [], str(self.source), str(self.target))
        for worker in (scanner, comparer):
            terminal = []
            worker.finished.connect(lambda *args: terminal.append(args))
            with reserve_paths(write_paths=[str(self.source)], owner='写入窗口'):
                worker.run()
            self.assertEqual(len(terminal), 1)
            self.assertIn('写入窗口', worker.failure_message)
        self.assert_no_leases()

    def test_history_storage_failure_keeps_success_and_emits_terminal_once(self):
        for kind in ('删除', '移动'):
            with self.subTest(kind=kind):
                self.path.write_bytes(b'AAAA')
                worker = (DeleteThread(self.files) if kind == '删除'
                          else MoveThread(self.files, str(self.target)))
                terminal = []
                worker.finished.connect(lambda *args: terminal.append(args))
                recycled = self.base / 'recycled.bin'
                with patch('dedup.record_operation', side_effect=PermissionError('history read only')), \
                        patch('dedup.send2trash.send2trash', side_effect=lambda path: os.replace(path, recycled)):
                    worker.run()
                self.assertEqual(len(terminal), 1)
                self.assertEqual(len(worker.results), 1)
                self.assertEqual(worker.results[0]['status'], '成功')
                self.assertIn('操作记录未能保存', worker.history_error)
                self.assert_no_leases()

    def files_as_pairs(self):
        return [(str(self.path), 4)]


if __name__ == '__main__':
    unittest.main()
