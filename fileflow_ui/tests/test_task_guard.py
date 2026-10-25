"""Concurrent resource reservations prevent overlapping filesystem mutations."""
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor, CancelledError
from pathlib import Path
from unittest.mock import patch

from task_guard import reserve_paths, active_tasks, normalize_path, TaskConflictError


class TaskGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.source = self.base / 'source'
        self.source.mkdir()
        self.file = self.source / 'data.txt'
        self.file.write_bytes(b'original bytes')
        self.reservations = []
        self.addCleanup(self._release_all)

    def _release_all(self):
        for reservation in self.reservations:
            reservation.release()

    def hold(self, **kwargs):
        reservation = reserve_paths(**kwargs)
        self.reservations.append(reservation)
        return reservation

    def test_multiple_nested_readers_can_run_at_the_same_time(self):
        reader = self.hold(read_paths=[self.source], owner='比对窗口', operation='扫描')
        with reserve_paths(read_paths=[self.file], owner='去重窗口', operation='哈希校验'):
            self.assertEqual(self.file.read_bytes(), b'original bytes')
            self.assertIn(reader.id, [task['id'] for task in active_tasks()])
        self.assertFalse(reader.released)

    def test_reader_blocks_overlapping_write_and_reason_names_current_task(self):
        self.hold(read_paths=[self.source], owner='目录比对', operation='读取文件内容')
        with self.assertRaises(TaskConflictError) as caught:
            reserve_paths(write_paths=[self.file], owner='重命名窗口', operation='重命名')
        self.assertIn('目录比对', str(caught.exception))
        self.assertIn('读取文件内容', str(caught.exception))
        self.assertIn('等待', str(caught.exception))
        self.assertEqual(caught.exception.requested_access, 'write')
        self.assertEqual(self.file.read_bytes(), b'original bytes')

    def test_writer_blocks_parent_reader_and_descendant_writer(self):
        self.hold(write_paths=[self.source], owner='补齐任务', operation='写入目标目录')
        for kwargs in [dict(read_paths=[self.base]), dict(write_paths=[self.file])]:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(TaskConflictError):
                    reserve_paths(**kwargs)

    def test_sibling_names_are_not_treated_as_parent_and_child(self):
        first, second = self.base / 'foo', self.base / 'foobar'
        self.hold(write_paths=[first])
        with reserve_paths(write_paths=[second]):
            first.mkdir()
            second.mkdir()
        self.assertTrue(first.is_dir())
        self.assertTrue(second.is_dir())

    def test_trailing_separator_relative_spelling_and_windows_case_share_identity(self):
        self.hold(write_paths=[str(self.source) + os.sep])
        alias = self.source / 'child' / '..' / 'data.txt'
        with self.assertRaises(TaskConflictError):
            reserve_paths(read_paths=[alias])
        if os.name == 'nt':
            with self.assertRaises(TaskConflictError):
                reserve_paths(read_paths=[str(self.source).swapcase()])

    def test_nonexistent_nested_target_paths_still_conflict(self):
        target = self.base / 'not-created-yet'
        self.hold(write_paths=[target])
        with self.assertRaises(TaskConflictError):
            reserve_paths(write_paths=[target / 'sub' / 'file.txt'])
        self.assertFalse(target.exists())

    @unittest.skipUnless(os.name == 'nt', 'Drive letters apply to Windows')
    def test_different_drives_do_not_conflict(self):
        self.hold(write_paths=[r'C:\fileflow-guard-uncreated'])
        with reserve_paths(write_paths=[r'Z:\fileflow-guard-uncreated']):
            pass

    @unittest.skipUnless(os.name == 'nt', 'Extended Windows path syntax')
    def test_extended_windows_alias_cannot_bypass_normal_path_reservation(self):
        self.hold(write_paths=[self.source])
        with self.assertRaises(TaskConflictError):
            reserve_paths(read_paths=['\\\\?\\' + str(self.file)])

    def test_failed_multi_resource_acquisition_never_holds_the_first_resource(self):
        a, b = self.base / 'A', self.base / 'B'
        self.hold(write_paths=[b], owner='已有任务')
        before = {task['id'] for task in active_tasks()}
        with self.assertRaises(TaskConflictError):
            reserve_paths(write_paths=[a, b], owner='被拒绝任务')
        self.assertEqual({task['id'] for task in active_tasks()}, before)
        with reserve_paths(write_paths=[a], owner='独立任务'):
            a.mkdir()
        self.assertTrue(a.is_dir())

    def _simultaneous_claims(self, first, second):
        start = threading.Barrier(3)
        attempts_done = threading.Event()
        release_winner = threading.Event()
        outcomes, outcomes_lock = [], threading.Lock()
        def task(paths):
            start.wait(timeout=3)
            reservation = None
            try:
                reservation = reserve_paths(write_paths=paths)
                result = 'acquired'
            except TaskConflictError:
                result = 'rejected'
            with outcomes_lock:
                outcomes.append(result)
                if len(outcomes) == 2:
                    attempts_done.set()
            try:
                if reservation:
                    release_winner.wait(timeout=3)
            finally:
                if reservation:
                    reservation.release()
        with ThreadPoolExecutor(max_workers=2) as executor:
            one, two = executor.submit(task, first), executor.submit(task, second)
            start.wait(timeout=3)
            try:
                self.assertTrue(attempts_done.wait(timeout=2), 'Claims must reject immediately rather than wait')
                self.assertCountEqual(outcomes, ['acquired', 'rejected'])
            finally:
                release_winner.set()
            one.result(timeout=3)
            two.result(timeout=3)

    def test_simultaneous_writers_get_exactly_one_reservation(self):
        before = {task['id'] for task in active_tasks()}
        self._simultaneous_claims([self.source], [self.file])
        self.assertEqual({task['id'] for task in active_tasks()}, before)

    def test_reversed_multi_path_claims_do_not_deadlock_or_partially_acquire(self):
        a, b = self.base / 'A', self.base / 'B'
        self._simultaneous_claims([a, b], [b, a])
        with reserve_paths(write_paths=[a, b]):
            pass

    def test_independent_copies_really_run_concurrently(self):
        source_two = self.base / 'other-source'
        source_two.mkdir()
        (source_two / 'data.txt').write_bytes(b'other bytes')
        target_one, target_two = self.base / 'target-one', self.base / 'target-two'
        both_acquired = threading.Barrier(2)
        def copy(source, target):
            with reserve_paths(read_paths=[source], write_paths=[target], operation='复制'):
                both_acquired.wait(timeout=3)
                target.mkdir()
                shutil.copy2(source / 'data.txt', target / 'data.txt')
        with ThreadPoolExecutor(max_workers=2) as executor:
            one = executor.submit(copy, self.source, target_one)
            two = executor.submit(copy, source_two, target_two)
            one.result(timeout=4)
            two.result(timeout=4)
        self.assertEqual((target_one / 'data.txt').read_bytes(), b'original bytes')
        self.assertEqual((target_two / 'data.txt').read_bytes(), b'other bytes')

    def test_cancellation_unwinds_context_and_does_not_leave_a_lock(self):
        acquired, cancel = threading.Event(), threading.Event()
        def cancellable_job():
            with reserve_paths(write_paths=[self.source], operation='可取消任务'):
                acquired.set()
                cancel.wait(timeout=3)
                raise CancelledError()
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(cancellable_job)
            try:
                self.assertTrue(acquired.wait(timeout=2))
                with self.assertRaises(TaskConflictError):
                    reserve_paths(read_paths=[self.source])
            finally:
                cancel.set()
            with self.assertRaises(CancelledError):
                future.result(timeout=3)
        with reserve_paths(write_paths=[self.source]):
            self.assertEqual(self.file.read_bytes(), b'original bytes')

    def test_exceptions_release_and_explicit_release_is_idempotent(self):
        reservation = reserve_paths(write_paths=[self.file])
        with self.assertRaises(OSError):
            with reservation:
                raise OSError('simulated operation failure')
        self.assertTrue(reservation.released)
        reservation.release()
        with reserve_paths(write_paths=[self.file]):
            pass
        with self.assertRaises(RuntimeError):
            with reservation:
                pass

    def test_active_summary_is_detached_and_release_may_happen_on_another_thread(self):
        reservation = self.hold(read_paths=[self.source], owner='原任务', operation='扫描')
        summary = next(item for item in active_tasks() if item['id'] == reservation.id)
        summary['read_paths'].clear()
        summary['owner'] = 'edited'
        with self.assertRaises(TaskConflictError) as caught:
            reserve_paths(write_paths=[self.source])
        self.assertEqual(caught.exception.owner, '原任务')
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(reservation.release).result(timeout=2)
        self.assertTrue(reservation.released)
        with reserve_paths(write_paths=[self.source]):
            pass

    def test_slow_filesystem_resolution_does_not_hold_the_registry_mutex(self):
        import task_guard
        slow = self.base / 'slow-target'
        entered, proceed = threading.Event(), threading.Event()
        realpath = os.path.realpath
        def slow_realpath(path):
            if path == str(slow):
                entered.set()
                proceed.wait(timeout=3)
            return realpath(path)
        with patch.object(task_guard.os.path, 'realpath', side_effect=slow_realpath):
            with ThreadPoolExecutor(max_workers=2) as executor:
                future = executor.submit(reserve_paths, write_paths=[slow])
                try:
                    self.assertTrue(entered.wait(timeout=2))
                    executor.submit(active_tasks).result(timeout=1)
                finally:
                    proceed.set()
                reservation = future.result(timeout=3)
                reservation.release()

    def test_invalid_paths_do_not_register_a_partial_task(self):
        before = {task['id'] for task in active_tasks()}
        for invalid in ['', None, b'bytes-path', 'bad\x00path']:
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    reserve_paths(read_paths=[self.source], write_paths=[invalid])
        self.assertEqual({task['id'] for task in active_tasks()}, before)

    def test_parent_resources_fold_children_even_if_parent_is_added_last(self):
        child = self.source / 'folder' / 'file.txt'
        reservation = self.hold(read_paths=[child, self.source / 'other.txt', self.source])
        self.assertEqual(reservation.read_paths, (normalize_path(self.source),))
        with self.assertRaises(TaskConflictError):
            reserve_paths(write_paths=[child])

    def test_large_disjoint_file_sets_do_not_need_pairwise_path_comparisons(self):
        first = [self.base / 'first' / f'{index}.txt' for index in range(2500)]
        second = [self.base / 'second' / f'{index}.txt' for index in range(2500)]
        self.hold(write_paths=first)
        # A trie lookup has no commonpath calls per pair. Thousands of selected
        # files in independent windows must stay independent and responsive.
        import task_guard
        with patch.object(task_guard.os.path, 'commonpath', side_effect=AssertionError('pairwise scan')):
            with reserve_paths(read_paths=second):
                pass
        with self.assertRaises(TaskConflictError):
            reserve_paths(read_paths=[first[-1]])

    def make_directory_link(self, path, destination):
        try:
            path.symlink_to(destination, target_is_directory=True)
        except OSError:
            if os.name != 'nt':
                raise
            result = subprocess.run(['cmd', '/c', 'mklink', '/J', str(path), str(destination)],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if result.returncode:
                self.skipTest('Creating a directory link is unavailable in this environment')
        def cleanup():
            if os.path.lexists(path):
                if os.name == 'nt' and not path.is_symlink():
                    os.rmdir(path)
                else:
                    path.unlink()
        self.addCleanup(cleanup)

    def test_directory_link_alias_conflicts_with_physical_path(self):
        alias = self.base / 'alias'
        self.make_directory_link(alias, self.source)
        self.hold(read_paths=[alias], operation='通过联接扫描')
        with self.assertRaises(TaskConflictError):
            reserve_paths(write_paths=[self.file])
        self.assertEqual(normalize_path(alias / 'not-yet-created'),
                         normalize_path(self.source / 'not-yet-created'))


if __name__ == '__main__':
    unittest.main()
