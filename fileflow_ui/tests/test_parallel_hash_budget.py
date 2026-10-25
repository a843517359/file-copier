"""Multiple hashing windows share disk and process budgets without sharing cancellation."""
from concurrent.futures import wait
from contextlib import ExitStack
import os
import ctypes
import threading
import time
import subprocess
import sys
import unittest
from unittest.mock import patch, MagicMock

from disk_utils import (
    GLOBAL_HASH_WORKERS, StorageAwareHashExecutor, _get_path_budget_key,
    clear_media_type_cache,
    _SharedHashScheduler, _query_windows_physical_disk, _VolumeDiskExtents,
)


class ParallelHashBudgetTests(unittest.TestCase):
    def setUp(self):
        clear_media_type_cache()
        self.stack = ExitStack()
        self.stack.enter_context(patch.dict(os.environ, {'FILE_COPY_TOOL_HASH_WORKERS': ''}))
        self.stack.enter_context(patch('disk_utils._get_path_budget_key',
                                      side_effect=lambda path: 'disk:' + path[0]))
        self.stack.enter_context(patch('disk_utils.get_path_storage_key',
                                      side_effect=lambda path: path[0] + ':'))
        self.stack.enter_context(patch('disk_utils.get_path_media_type', return_value='hdd'))
        self.executors = []
        self.gates = []

    def tearDown(self):
        for event in self.gates:
            event.set()
        for executor in self.executors:
            executor.shutdown(wait=True, cancel_futures=True)
        self.stack.close()
        clear_media_type_cache()

    def executor(self, drive='C', count=16, large=False):
        paths = [drive + ':\\file-%d.bin' % index for index in range(count)]
        executor = StorageAwareHashExecutor(paths, paths if large else None)
        self.executors.append(executor)
        return executor, paths

    def tracker(self, expected, fail=False):
        gate, started, lock = threading.Event(), threading.Event(), threading.Lock()
        self.gates.append(gate)
        state = {'active': 0, 'peak': 0, 'calls': 0}
        def work(value=1):
            with lock:
                state['active'] += 1
                state['calls'] += 1
                state['peak'] = max(state['peak'], state['active'])
                if state['active'] >= expected:
                    started.set()
            try:
                if not gate.wait(3):
                    raise TimeoutError('test did not release work gate')
                time.sleep(0.005)
                if fail:
                    raise ValueError('hash read failed')
                return value
            finally:
                with lock:
                    state['active'] -= 1
        return work, state, started, gate

    def test_two_hdd_executors_share_two_actual_readers(self):
        work, state, started, gate = self.tracker(2)
        left, paths = self.executor()
        right, _ = self.executor()
        futures = [executor.submit(path, work) for executor in (left, right) for path in paths]
        self.assertTrue(started.wait(1))
        self.assertEqual(state['calls'], 2)
        gate.set()
        self.assertTrue(all(future.result(timeout=2) == 1 for future in futures))
        self.assertEqual(state['peak'], 2)

    def test_three_ssd_executors_share_eight_actual_readers(self):
        self.stack.enter_context(patch('disk_utils.get_path_media_type', return_value='ssd'))
        work, state, started, gate = self.tracker(8)
        owners = [self.executor(count=12) for _ in range(3)]
        futures = [owner.submit(path, work) for owner, paths in owners for path in paths]
        self.assertTrue(started.wait(1))
        self.assertEqual(state['calls'], 8)
        gate.set()
        for future in futures:
            future.result(timeout=2)
        self.assertEqual(state['peak'], 8)

    def test_large_hdd_plan_shares_single_lane_with_other_window(self):
        large, paths = self.executor(count=8, large=True)
        ordinary, _ = self.executor(count=8)
        work, state, started, gate = self.tracker(1)
        futures = [executor.submit(path, work) for executor in (large, ordinary) for path in paths]
        self.assertTrue(started.wait(1))
        self.assertEqual(state['calls'], 1)
        gate.set()
        for future in futures:
            future.result(timeout=2)
        self.assertEqual(state['peak'], 1)

    def test_large_ssd_keeps_eight_lane_budget(self):
        self.stack.enter_context(patch('disk_utils.get_path_media_type', return_value='ssd'))
        left, paths = self.executor(large=True)
        right, _ = self.executor(large=True)
        work, state, started, gate = self.tracker(8)
        futures = [executor.submit(path, work) for executor in (left, right) for path in paths]
        self.assertTrue(started.wait(1))
        gate.set()
        for future in futures:
            future.result(timeout=2)
        self.assertEqual(state['peak'], 8)

    def test_windows_on_different_letters_share_verified_physical_disk(self):
        self.stack.enter_context(patch('disk_utils._get_path_budget_key', return_value='physical:17'))
        left, paths_a = self.executor('C', count=8)
        right, paths_b = self.executor('D', count=8)
        work, state, started, gate = self.tracker(2)
        futures = [owner.submit(path, work) for owner, paths in
                   [(left, paths_a), (right, paths_b)] for path in paths]
        self.assertTrue(started.wait(1))
        self.assertEqual(state['calls'], 2)
        gate.set()
        for future in futures:
            future.result(timeout=2)
        self.assertEqual(state['peak'], 2)

    def test_global_budget_caps_many_unrelated_ssd_volumes(self):
        self.stack.enter_context(patch('disk_utils.get_path_media_type', return_value='ssd'))
        owners = [self.executor(drive, count=8) for drive in 'CDEF']
        work, state, started, gate = self.tracker(GLOBAL_HASH_WORKERS)
        futures = [owner.submit(path, work) for owner, paths in owners for path in paths]
        self.assertTrue(started.wait(1))
        self.assertEqual(state['calls'], GLOBAL_HASH_WORKERS)
        gate.set()
        for future in futures:
            future.result(timeout=2)
        self.assertEqual(state['peak'], GLOBAL_HASH_WORKERS)

    def test_cancelling_waiter_is_immediate_and_wait_recognizes_cancellation(self):
        busy, busy_paths = self.executor(count=2)
        waiting, waiting_paths = self.executor(count=1)
        work, _, started, gate = self.tracker(2)
        running = [busy.submit(path, work) for path in busy_paths]
        self.assertTrue(started.wait(1))
        queued = waiting.submit(waiting_paths[0], lambda: self.fail('cancelled waiter ran'))
        self.assertTrue(queued.cancel())
        done, pending = wait([queued], timeout=0.2)
        self.assertEqual(done, {queued})
        self.assertFalse(pending)
        start = time.monotonic()
        waiting.shutdown(wait=True, cancel_futures=True)
        self.assertLess(time.monotonic() - start, 0.2)
        self.assertTrue(all(not future.done() for future in running))
        gate.set()

    def test_owner_shutdown_cancels_only_its_queue(self):
        left, paths = self.executor(count=12)
        right, right_paths = self.executor(count=4)
        work, _, started, gate = self.tracker(2)
        left_futures = [left.submit(path, work) for path in paths]
        self.assertTrue(started.wait(1))
        right_futures = [right.submit(path, lambda: 'other-window') for path in right_paths]
        left.shutdown(wait=False, cancel_futures=True)
        self.assertEqual(sum(future.cancelled() for future in left_futures), 10)
        self.assertFalse(any(future.cancelled() for future in right_futures))
        gate.set()
        self.assertEqual([future.result(timeout=2) for future in right_futures], ['other-window'] * 4)
        right.shutdown()
        fresh, fresh_paths = self.executor(count=1)
        self.assertEqual(fresh.submit(fresh_paths[0], lambda: 42).result(timeout=1), 42)

    def test_exception_releases_disk_slot_for_another_owner(self):
        left, paths = self.executor(count=2)
        right, right_paths = self.executor(count=2)
        work, _, started, gate = self.tracker(2, fail=True)
        failed = [left.submit(path, work) for path in paths]
        self.assertTrue(started.wait(1))
        following = [right.submit(path, lambda: 42) for path in right_paths]
        gate.set()
        for future in failed:
            with self.assertRaisesRegex(ValueError, 'hash read failed'):
                future.result(timeout=2)
        self.assertEqual([future.result(timeout=2) for future in following], [42, 42])

    def test_override_cannot_exceed_shared_hdd_budget(self):
        self.stack.enter_context(patch.dict(os.environ, {'FILE_COPY_TOOL_HASH_WORKERS': '16'}))
        left, paths = self.executor()
        self.assertEqual(left.total_workers, 16)
        work, state, started, gate = self.tracker(2)
        futures = [left.submit(path, work) for path in paths]
        self.assertTrue(started.wait(1))
        self.assertEqual(state['calls'], 2)
        gate.set()
        for future in futures:
            future.result(timeout=2)
        self.assertEqual(state['peak'], 2)

    def test_logical_fallback_is_honest_and_cached(self):
        # Call the original imported helper, outside the executor routing patch.
        with patch('disk_utils._query_windows_physical_disk', return_value='') as query:
            self.assertEqual(_get_path_budget_key('Z:\\x'), 'volume:Z:')
            self.assertEqual(_get_path_budget_key('Z:\\y'), 'volume:Z:')
        query.assert_called_once_with('Z:')

    def test_verified_physical_identity_is_cached_across_same_volume(self):
        with patch('disk_utils._query_windows_physical_disk', return_value='physical:9') as query:
            self.assertEqual(_get_path_budget_key('Z:\\x'), 'physical:9')
            self.assertEqual(_get_path_budget_key('Z:\\y'), 'physical:9')
        query.assert_called_once_with('Z:')

    def test_pool_shutdown_does_not_leave_pending_futures_or_recurse(self):
        scheduler = _SharedHashScheduler()
        try:
            with patch('disk_utils._get_shared_scheduler', return_value=scheduler):
                owner, paths = self.executor(count=100)
            # First occupy both disk lanes, then make admission of queued work
            # fail as it does when Python's executor shutdown has started.
            work, _, started, gate = self.tracker(2)
            initial = [owner.submit(path, work) for path in paths[:2]]
            self.assertTrue(started.wait(1))
            queued = [owner.submit(path, lambda: 1) for path in paths[2:]]
            with patch.object(scheduler._pool, 'submit', side_effect=RuntimeError('interpreter shutdown')):
                gate.set()
                for future in initial:
                    future.result(timeout=2)
                done, pending = wait(queued, timeout=2)
            self.assertFalse(pending)
            self.assertEqual(len(done), len(queued))
            owner.shutdown(wait=True, cancel_futures=True)
            self.assertFalse(owner._jobs)
        finally:
            scheduler._pool.shutdown(wait=True, cancel_futures=True)

    @unittest.skipUnless(os.name == 'nt', 'Windows volume IOCTL only')
    def test_physical_query_accepts_only_complete_single_extent_reply(self):
        kernel = MagicMock()
        kernel.CreateFileW.return_value = 123
        def reply(handle, ioctl, source, source_size, output, output_size, returned, overlapped):
            result = ctypes.cast(output, ctypes.POINTER(_VolumeDiskExtents)).contents
            result.NumberOfDiskExtents = 1
            result.Extents[0].DiskNumber = 6
            ctypes.cast(returned, ctypes.POINTER(ctypes.c_ulong)).contents.value = ctypes.sizeof(result)
            return True
        kernel.DeviceIoControl.side_effect = reply
        with patch('disk_utils.ctypes.WinDLL', return_value=kernel):
            self.assertEqual(_query_windows_physical_disk('C:'), 'physical:6')
            kernel.DeviceIoControl.side_effect = None
            kernel.DeviceIoControl.return_value = False
            self.assertEqual(_query_windows_physical_disk('C:'), '')
        self.assertEqual(kernel.CloseHandle.call_count, 2)

    def test_process_exit_does_not_drain_thousands_of_budget_waiters(self):
        code = (
            "import time;from unittest.mock import patch;"
            "from disk_utils import StorageAwareHashExecutor;"
            "media=patch('disk_utils.get_path_media_type',return_value='hdd');media.start();"
            "paths=['C:/file-%d'%i for i in range(1000)];"
            "owner=StorageAwareHashExecutor(paths);"
            "[owner.submit(path,time.sleep,0.02) for path in paths]"
        )
        completed = subprocess.run([sys.executable, '-c', code],
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=3,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        self.assertEqual(completed.returncode, 0, completed.stderr.decode(errors='replace'))


if __name__ == '__main__':
    unittest.main()
