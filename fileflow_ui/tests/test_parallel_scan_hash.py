"""Read leases and original identities survive concurrent multi-directory work."""
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtWidgets import QApplication

import dedup
from dedup import MultiDirScanThread, MultiDirHashThread
from file_identity import snapshot_file
from task_guard import reserve_paths, TaskConflictError


class ParallelScanHashTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.a, self.b = self.base / 'A', self.base / 'B'
        self.a.mkdir()
        self.b.mkdir()
        self.first, self.second = self.a / 'first.bin', self.b / 'second.bin'
        for path in (self.first, self.second):
            path.write_bytes(b'original data' * 200)

    def scan(self, roots=None):
        worker = MultiDirScanThread([str(p) for p in (roots or [self.a, self.b])], 0, 2**60)
        result = []
        worker.finished.connect(result.extend)
        worker.run()
        return worker, result

    def hashed(self, files, snapshots, **kwargs):
        worker = MultiDirHashThread(files, file_snapshots=snapshots, **kwargs)
        result = []
        worker.finished.connect(result.append)
        worker.run()
        self.assertEqual(len(result), 1)
        return worker, result[0]

    def change(self, path):
        before = path.stat()
        path.write_bytes(b'x' * before.st_size)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 2_000_000_000))

    def test_scan_captures_original_snapshots_and_overlapping_roots_are_deduplicated(self):
        worker, rows = self.scan([self.base, self.a])
        self.assertEqual(len(rows), 2)
        self.assertEqual(len(worker.file_snapshots), 2)
        self.assertFalse(worker.failures)
        for path, size, _ in rows:
            self.assertEqual(worker.file_snapshots[path], snapshot_file(path))
            self.assertEqual(size, worker.file_snapshots[path]['size'])

    def test_hardlink_aliases_are_not_two_deletable_duplicates(self):
        alias = self.b / 'same-physical-file.bin'
        try:
            os.link(self.first, alias)
        except OSError as error:
            self.skipTest('Hardlink creation unavailable: ' + str(error))
        worker, rows = self.scan()
        self.assertEqual(len(rows), 2)
        identities = {(value['dev'], value['ino']) for value in worker.file_snapshots.values()}
        self.assertEqual(len(identities), 2)

    def test_scan_reports_walk_errors_and_keeps_a_terminal_signal(self):
        worker = MultiDirScanThread([str(self.a)], 0, 2**60)
        result = []
        worker.finished.connect(result.append)
        def failed_walk(directory, onerror, **kwargs):
            onerror(PermissionError(13, 'blocked directory', str(self.a / 'private')))
            return iter(())
        with patch('dedup.os.walk', side_effect=failed_walk):
            worker.run()
        self.assertEqual(result, [[]])
        self.assertEqual(len(worker.failures), 1)
        self.assertIn('权限', worker.failures[0]['reason'])

    def test_missing_root_is_visible_without_losing_other_scanned_files(self):
        worker, rows = self.scan([self.a, self.base / 'missing'])
        self.assertEqual(len(rows), 1)
        self.assertTrue(worker.failures)
        self.assertIn('missing', worker.failures[0]['path'])

    def test_scan_read_lease_blocks_a_writer_and_cancellation_releases_it(self):
        entered, proceed = threading.Event(), threading.Event()
        real_walk = os.walk
        worker = MultiDirScanThread([str(self.a)], 0, 2**60)
        def delayed_walk(*args, **kwargs):
            entered.set()
            proceed.wait(timeout=3)
            return real_walk(*args, **kwargs)
        with patch('dedup.os.walk', side_effect=delayed_walk):
            thread = threading.Thread(target=worker.run)
            thread.start()
            try:
                self.assertTrue(entered.wait(timeout=2))
                with self.assertRaises(TaskConflictError):
                    reserve_paths(write_paths=[self.first], owner='删除窗口')
                worker.cancel()
            finally:
                proceed.set()
                thread.join(timeout=4)
        self.assertFalse(thread.is_alive())
        with reserve_paths(write_paths=[self.a]):
            pass

    def test_scan_conflict_is_reported_before_filesystem_walk(self):
        worker = MultiDirScanThread([str(self.a)], 0, 2**60)
        errors, result = [], []
        worker.error.connect(errors.append)
        worker.finished.connect(result.append)
        with reserve_paths(write_paths=[self.a], owner='移动窗口', operation='移动文件'):
            with patch('dedup.os.walk') as walk:
                worker.run()
        walk.assert_not_called()
        self.assertEqual(result, [[]])
        self.assertIn('移动窗口', errors[0])

    def test_valid_original_files_still_form_a_full_hash_group(self):
        scanned, rows = self.scan()
        worker, groups = self.hashed(rows, scanned.file_snapshots)
        self.assertEqual(len(groups), 1)
        self.assertEqual(len(groups[0]['files']), 2)
        self.assertFalse(worker.failures)

    def test_changed_source_before_hash_is_excluded_without_rebasing(self):
        scanned, rows = self.scan()
        self.change(self.first)
        with patch('dedup.compute_partial_hash') as partial:
            worker, groups = self.hashed(rows, scanned.file_snapshots)
        partial.assert_not_called()
        self.assertEqual(groups, [])
        self.assertEqual(len(worker.failures), 1)
        self.assertIn('已更改', worker.failures[0]['reason'])

    def test_missing_strict_snapshot_never_trusts_candidate_file(self):
        _, rows = self.scan()
        with patch('dedup.compute_partial_hash') as partial:
            worker, groups = self.hashed(rows, {})
        partial.assert_not_called()
        self.assertEqual(groups, [])
        self.assertEqual(len(worker.failures), 2)
        self.assertIn('无法确认文件是否与上次扫描时相同', worker.failures[0]['reason'])

    def test_partial_hash_change_is_reported_and_does_not_reach_full_hash(self):
        scanned, rows = self.scan()
        def partial(path, *args):
            if path == str(self.first):
                self.change(self.first)
            return 'matching-sample'
        with patch('dedup.compute_partial_hash', side_effect=partial), patch('dedup.compute_file_hash') as full:
            worker, groups = self.hashed(rows, scanned.file_snapshots)
        full.assert_not_called()
        self.assertEqual(groups, [])
        self.assertEqual(worker.failures[0]['path'], str(self.first))

    def test_full_hash_change_cannot_enter_duplicate_groups(self):
        scanned, rows = self.scan()
        def full(path, *args):
            if path == str(self.first):
                self.change(self.first)
            return 'same-hash'
        with patch('dedup.compute_partial_hash', return_value='same-sample'), patch('dedup.compute_file_hash', side_effect=full):
            worker, groups = self.hashed(rows, scanned.file_snapshots)
        self.assertEqual(groups, [])
        self.assertEqual(worker.failures[0]['path'], str(self.first))

    def test_final_group_confirmation_rejects_a_change_after_hash_completion(self):
        scanned, rows = self.scan()
        worker = MultiDirHashThread(rows, file_snapshots=scanned.file_snapshots)
        original = worker._build_multi_groups_from_full
        result = []
        worker.finished.connect(result.append)
        def changed_after_hash(mapping):
            groups = original(mapping)
            self.change(self.first)
            return groups
        with patch.object(worker, '_build_multi_groups_from_full', side_effect=changed_after_hash):
            worker.run()
        self.assertEqual(result, [[]])
        self.assertIn('已更改', worker.failures[0]['reason'])

    def test_empty_hash_is_unverified_instead_of_a_silent_nonduplicate(self):
        scanned, rows = self.scan()
        with patch('dedup.compute_partial_hash', return_value=''):
            worker, groups = self.hashed(rows, scanned.file_snapshots)
        self.assertEqual(groups, [])
        self.assertEqual(len(worker.failures), 2)
        self.assertIn('无法检查文件内容', worker.failures[0]['reason'])

    def test_size_only_opt_in_still_checks_original_identity(self):
        scanned, rows = self.scan()
        worker = MultiDirHashThread(rows, size_only_threshold_bytes=1, file_snapshots=scanned.file_snapshots)
        result = []
        worker.finished.connect(result.append)
        original = worker._build_multi_groups_from_size
        def changed_after_size_check(mapping):
            groups = original(mapping)
            self.change(self.first)
            return groups
        with patch.object(worker, '_build_multi_groups_from_size', side_effect=changed_after_size_check), \
                patch('dedup.compute_partial_hash') as partial, patch('dedup.compute_file_hash') as full:
            worker.run()
        partial.assert_not_called()
        full.assert_not_called()
        self.assertEqual(result, [[]])
        self.assertTrue(worker.failures)

    def test_hash_lease_remains_until_cancelled_reads_have_finished(self):
        scanned, rows = self.scan()
        worker = MultiDirHashThread(rows, file_snapshots=scanned.file_snapshots)
        entered, proceed = threading.Event(), threading.Event()
        def partial(path, *args):
            entered.set()
            proceed.wait(timeout=3)
            return 'same-sample'
        with patch('dedup.compute_partial_hash', side_effect=partial):
            thread = threading.Thread(target=worker.run)
            thread.start()
            try:
                self.assertTrue(entered.wait(timeout=2))
                with self.assertRaises(TaskConflictError):
                    reserve_paths(write_paths=[self.first])
                worker.cancel()
            finally:
                proceed.set()
                thread.join(timeout=4)
        self.assertFalse(thread.is_alive())
        self.assertEqual(worker._groups_result, [])
        with reserve_paths(write_paths=[self.a, self.b]):
            pass

    def test_hash_conflict_finishes_without_starting_content_reads(self):
        scanned, rows = self.scan()
        worker = MultiDirHashThread(rows, file_snapshots=scanned.file_snapshots)
        result, errors = [], []
        worker.finished.connect(result.append)
        worker.error.connect(errors.append)
        with reserve_paths(write_paths=[self.a], owner='复制窗口', operation='写入文件'):
            with patch('dedup.compute_partial_hash') as partial:
                worker.run()
        partial.assert_not_called()
        self.assertEqual(result, [[]])
        self.assertIn('复制窗口', errors[0])

    def test_source_junction_is_not_followed_outside_scan_roots(self):
        outside = self.base / 'outside'
        outside.mkdir()
        (outside / 'secret.bin').write_bytes(b'secret')
        alias = self.a / 'escape'
        try:
            alias.symlink_to(outside, target_is_directory=True)
        except OSError:
            if os.name != 'nt':
                raise
            result = subprocess.run(['cmd', '/c', 'mklink', '/J', str(alias), str(outside)],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if result.returncode:
                self.skipTest('Directory link creation is unavailable')
        def cleanup():
            if os.path.lexists(alias):
                if os.name == 'nt' and not alias.is_symlink():
                    os.rmdir(alias)
                else:
                    alias.unlink()
        self.addCleanup(cleanup)
        worker, rows = self.scan([self.a])
        self.assertEqual([Path(item[0]).name for item in rows], ['first.bin'])
        self.assertTrue(any('escape' in item['path'] for item in worker.failures))


if __name__ == '__main__':
    unittest.main()
