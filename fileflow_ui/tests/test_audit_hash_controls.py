import os
import threading
import unittest
from concurrent.futures import Future
from unittest.mock import patch

import dedup
from disk_utils import StorageAwareHashExecutor


class HashControlTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'Windows drive-letter paths')
    def test_backup_groups_keep_external_drive_paths_distinguishable(self):
        files = [(r'Q:\Album\a.jpg', 10), (r'R:\Album\a.jpg', 10)]
        for roots, expected in [
            (None, [row[0] for row in files]),
            ([r'Q:\Album', r'R:\Album'], [row[0] for row in files]),
            ([r'Q:\Album', r'Q:\Album'], ['a.jpg', files[1][0]]),
        ]:
            worker = dedup.HashThread(files, '', source_roots=roots)
            groups, _ = worker._build_groups_from_full({'digest': [0, 1]})
            self.assertCountEqual([item[1] for item in groups[0]['files']], expected)

    def test_both_windows_bound_futures_before_the_first_wait(self):
        class QueueProbe:
            total_workers = 2
            description = 'test queue'

            def __init__(self, *args):
                self.submissions = 0

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def submit(self, *args):
                self.submissions += 1
                return Future()

        rows = [('a.jpg', 10, 'root')] * 100000
        for create_worker in (lambda: dedup.HashThread([row[:2] for row in rows], ''),
                              lambda: dedup.MultiDirHashThread(rows)):
            for partial in (True, False):
                worker = create_worker()
                executor = QueueProbe()
                def stop_at_first_wait(pending, **kwargs):
                    self.assertLessEqual(executor.submissions, 4)
                    self.assertEqual(executor.submissions, len(pending))
                    worker.cancel()
                    return set(), set(pending)
                with patch.object(dedup, 'StorageAwareHashExecutor', return_value=executor), \
                        patch.object(dedup, 'wait', side_effect=stop_at_first_wait):
                    self.assertEqual(list(worker._hash_stage(range(len(rows)), partial)), [])

    def test_pause_releases_disk_lane_and_resume_retries_unfinished_hash(self):
        worker = dedup.HashThread([('a.jpg', 1), ('b.jpg', 1)], '')
        entered, interrupted = threading.Event(), threading.Event()
        reads, result = [], []

        def sample(path, head, tail, token):
            if token.is_set():
                return ''
            reads.append(path)
            if not entered.is_set():
                entered.set()
                if not token.wait(5):
                    raise AssertionError('pause never interrupted the reader')
                interrupted.set()
                return ''
            return 'sample'

        def collect():
            result.extend(worker._hash_stage([0, 1], partial=True))

        with patch.dict(os.environ, FILE_COPY_TOOL_HASH_WORKERS='1'), \
                patch.object(dedup, 'compute_partial_hash', side_effect=sample):
            runner = threading.Thread(target=collect)
            runner.start()
            try:
                self.assertTrue(entered.wait(3))
                worker.pause()
                self.assertTrue(interrupted.wait(3))
                with StorageAwareHashExecutor(['a.jpg']) as independent:
                    self.assertEqual(independent.submit('a.jpg', str, 'ok').result(3), 'ok')
                self.assertEqual(reads, ['a.jpg'])
                worker.resume()
                runner.join(5)
                self.assertFalse(runner.is_alive())
                self.assertCountEqual(result, [(0, 'sample'), (1, 'sample')])
            finally:
                worker.cancel()
                runner.join(5)
