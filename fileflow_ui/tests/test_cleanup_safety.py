"""Two stale duplicate-cleanup windows must never remove the last original file."""
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtWidgets import QApplication

from cleanup_safety import (
    CleanupSafetyError, build_retained_candidates, validate_retained_candidates,
    retained_read_paths,
)
from dedup import DeleteThread, MoveThread
from file_identity import FileChangedError, snapshot_file
from task_guard import normalize_path


class CleanupSafetyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.a, self.b = self.base / 'A' / 'copy.bin', self.base / 'B' / 'copy.bin'
        for path in (self.a, self.b):
            path.parent.mkdir()
            path.write_bytes(b'original matching data')
        self.files = [(str(path), path.stat().st_size, str(path.parent)) for path in (self.a, self.b)]
        self.snapshots = {str(path): snapshot_file(path) for path in (self.a, self.b)}
        self.groups = [dict(hash='full-verified-hash', files=[
            (index, Path(path).name, size, root) for index, (path, size, root) in enumerate(self.files)])]

    def plan(self, selected, groups=None):
        return build_retained_candidates(groups or self.groups, self.files, self.snapshots,
                                         [str(path) for path in selected])

    def delete_worker(self, selected, plan, force=False):
        worker = DeleteThread([row for row in self.files if row[0] == str(selected)], force_permanent=force)
        worker.source_snapshots = dict(self.snapshots)
        worker.retained_candidates = plan
        return worker

    def test_plan_uses_unselected_original_snapshots_and_copies_evidence(self):
        plan = self.plan([self.b])
        candidates = plan[normalize_path(self.b)]
        self.assertEqual(candidates[0]['path'], str(self.a))
        self.assertFalse(candidates[0]['size_only'])
        self.assertEqual(validate_retained_candidates(plan, self.b), str(self.a))
        self.assertEqual(retained_read_paths(plan), [str(self.a)])
        self.snapshots[str(self.a)]['size'] = 9999
        self.groups[0]['files'].clear()
        self.assertEqual(validate_retained_candidates(plan, self.b), str(self.a))

    def test_all_selected_is_rejected_before_any_cleanup(self):
        with self.assertRaisesRegex(CleanupSafetyError, '至少.*保留'):
            self.plan([self.a, self.b])
        self.assertTrue(self.a.exists())
        self.assertTrue(self.b.exists())

    def test_missing_group_or_original_snapshot_fails_closed(self):
        with self.assertRaises(CleanupSafetyError):
            build_retained_candidates([], self.files, self.snapshots, [str(self.b)])
        with self.assertRaisesRegex(CleanupSafetyError, '无法确认文件是否与上次比较时相同'):
            build_retained_candidates(self.groups, self.files, {}, [str(self.b)])
        with self.assertRaises(CleanupSafetyError):
            validate_retained_candidates(None, self.b)
        with self.assertRaises(CleanupSafetyError):
            validate_retained_candidates({}, self.b)

    def test_retained_file_replaced_with_same_size_and_mtime_is_not_rebased(self):
        plan = self.plan([self.b])
        original = self.a.stat()
        replacement = self.base / 'replacement.bin'
        replacement.write_bytes(b'x' * original.st_size)
        os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
        os.replace(replacement, self.a)
        with self.assertRaisesRegex(CleanupSafetyError, '本项未执行'):
            validate_retained_candidates(plan, self.b)
        self.assertTrue(self.b.exists())

    def test_chosen_original_witness_change_requires_rescan_even_if_other_files_remain(self):
        third = self.base / 'C' / 'copy.bin'
        third.parent.mkdir()
        third.write_bytes(self.a.read_bytes())
        self.files.append((str(third), third.stat().st_size, str(third.parent)))
        self.snapshots[str(third)] = snapshot_file(third)
        self.groups[0]['files'].append((2, third.name, third.stat().st_size, str(third.parent)))
        plan = self.plan([self.b])
        self.assertEqual(len(plan[normalize_path(self.b)]), 1)
        self.a.unlink()
        with self.assertRaises(CleanupSafetyError):
            validate_retained_candidates(plan, self.b)
        self.assertTrue(third.exists())

    def test_plan_can_choose_another_unchanged_witness_before_confirmation(self):
        third = self.base / 'C' / 'copy.bin'
        third.parent.mkdir()
        third.write_bytes(self.a.read_bytes())
        self.files.append((str(third), third.stat().st_size, str(third.parent)))
        self.snapshots[str(third)] = snapshot_file(third)
        self.groups[0]['files'].append((2, third.name, third.stat().st_size, str(third.parent)))
        self.a.unlink()
        plan = self.plan([self.b])
        self.assertEqual(validate_retained_candidates(plan, self.b), str(third))

    def test_large_group_plan_and_history_evidence_stay_linear(self):
        import cleanup_safety
        import json
        # A large real group has many selected and many retained files. History
        # stores each result independently, so sharing alone is not sufficient.
        count = 240
        folder = self.base / 'many'
        folder.mkdir()
        files, snapshots = [], {}
        for index in range(count):
            path = folder / f'{index:04}.bin'
            path.write_bytes(b'identical')
            files.append((str(path), 9, str(folder)))
            snapshots[str(path)] = snapshot_file(path)
        groups = [dict(hash='same-full-hash', files=[
            (index, Path(path).name, size, root) for index, (path, size, root) in enumerate(files)])]
        real_normalize = cleanup_safety.normalize_path
        with patch('cleanup_safety.normalize_path', wraps=real_normalize) as normalization:
            plan = build_retained_candidates(groups, files, snapshots, [row[0] for row in files[:120]])
            read_paths = retained_read_paths(plan)
        self.assertEqual(len(plan), 120)
        self.assertEqual(len(read_paths), 1)
        self.assertTrue(all(len(candidates) == 1 for candidates in plan.values()))
        self.assertLessEqual(normalization.call_count, count * 3)
        encoded = json.dumps([dict(path=path, retained_candidates=plan[normalize_path(path)])
                              for path, _, _ in files[:120]])
        self.assertLess(len(encoded), 120 * 1200)

    def test_size_only_mode_requires_a_retained_original_file_without_claiming_content(self):
        self.groups[0].update(hash='size-only:22', size_only=True)
        plan = self.plan([self.b])
        self.assertTrue(plan[normalize_path(self.b)][0]['size_only'])
        self.a.unlink()
        with self.assertRaises(CleanupSafetyError) as caught:
            validate_retained_candidates(plan, self.b)
        self.assertIn('只比较了文件大小', str(caught.exception))
        self.assertIn('未检查内容', str(caught.exception))

    def test_partial_hash_evidence_cannot_authorize_cleanup(self):
        self.groups[0]['hash'] = 'partial:sample-only'
        with self.assertRaisesRegex(CleanupSafetyError, '内容还没检查完整'):
            self.plan([self.b])

    def test_selected_file_itself_never_counts_as_a_retained_file(self):
        mapping = {normalize_path(self.b): [dict(path=str(self.b), source_snapshot=self.snapshots[str(self.b)])]}
        with self.assertRaises(CleanupSafetyError):
            validate_retained_candidates(mapping, self.b)

    def test_single_directory_hash_group_shape_is_supported(self):
        groups = [dict(hash='full-hash', files=[
            (index, os.path.relpath(path, self.base), size)
            for index, (path, size, _) in enumerate(self.files)])]
        plan = self.plan([self.b], groups)
        self.assertEqual(validate_retained_candidates(plan, self.b), str(self.a))

    def test_stale_two_windows_cannot_delete_the_last_file_in_sequence(self):
        # Both windows build from the same completed scan before either acts.
        first_plan, second_plan = self.plan([self.b]), self.plan([self.a])
        first = self.delete_worker(self.b, first_plan)
        second = self.delete_worker(self.a, second_plan)
        with patch('dedup.record_operation', return_value='test-history'), \
                patch('dedup.send2trash.send2trash', side_effect=lambda path: os.unlink(path)) as recycle:
            first.run()
            second.run()
        self.assertEqual(first.results[0]['status'], '成功')
        self.assertEqual(second.results[0]['status'], '失败')
        self.assertIn('保留文件', second.results[0]['reason'])
        self.assertEqual(recycle.call_count, 1)
        self.assertEqual(self.a.read_bytes(), b'original matching data')
        self.assertFalse(self.b.exists())
        self.assertTrue(second.results[0]['duplicate_cleanup'])
        self.assertTrue(second.results[0]['retained_candidates'])

    def test_opposite_keep_choices_are_atomic_under_real_concurrent_workers(self):
        workers = [self.delete_worker(self.b, self.plan([self.b])),
                   self.delete_worker(self.a, self.plan([self.a]))]
        start = threading.Barrier(3)
        release_winner = threading.Event()
        loser_finished = threading.Event()
        def recycle(path):
            release_winner.wait(timeout=3)
            os.unlink(path)
        def task(worker):
            start.wait(timeout=3)
            worker.run()
            if worker.results and worker.results[0]['status'] == '失败':
                loser_finished.set()
        with patch('dedup.record_operation', return_value='test-history'), \
                patch('dedup.send2trash.send2trash', side_effect=recycle):
            threads = [threading.Thread(target=task, args=(worker,)) for worker in workers]
            for thread in threads:
                thread.start()
            start.wait(timeout=3)
            try:
                self.assertTrue(loser_finished.wait(timeout=2), 'Conflicting plans must not both enter cleanup')
            finally:
                release_winner.set()
                for thread in threads:
                    thread.join(timeout=4)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertCountEqual([worker.results[0]['status'] for worker in workers], ['成功', '失败'])
        remaining = [path for path in (self.a, self.b) if path.exists()]
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0].read_bytes(), b'original matching data')
        loser = next(worker for worker in workers if worker.results[0]['status'] == '失败')
        with self.assertRaises(CleanupSafetyError):
            validate_retained_candidates(loser.retained_candidates, remaining[0])

    def test_permanent_fallback_rechecks_after_recycle_failure(self):
        worker = self.delete_worker(self.b, self.plan([self.b]), force=True)
        def lost_retained(path):
            self.a.unlink()
            raise OSError('recycle unavailable')
        with patch('dedup.record_operation', return_value='test-history'), \
                patch('dedup.send2trash.send2trash', side_effect=lost_retained), \
                patch('dedup.os.remove') as permanent:
            worker.run()
        self.assertNotIn(str(self.b), [call.args[0] for call in permanent.call_args_list])
        self.assertEqual(worker.results[0]['status'], '失败')
        self.assertEqual(self.b.read_bytes(), b'original matching data')

    def test_move_also_refuses_if_the_planned_retained_file_disappears(self):
        plan = self.plan([self.b])
        self.a.unlink()
        target = self.base / 'moved'
        worker = MoveThread([self.files[1]], str(target))
        worker.source_snapshots = self.snapshots
        worker.retained_candidates = plan
        with patch('dedup.record_operation', return_value='test-history'), patch('dedup.shutil.move') as move:
            worker.run()
        move.assert_not_called()
        self.assertEqual(worker.results[0]['status'], '失败')
        self.assertTrue(self.b.exists())
        self.assertFalse(target.exists())


if __name__ == '__main__':
    unittest.main()
