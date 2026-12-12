"""The merged comparison flow must fill only reviewed missing paths."""
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtWidgets import QApplication, QDialog

from diff import (DiffWindow, DiffScanThread, DiffCompareThread,
                  STATUS_ONLY_IN_A, STATUS_ONLY_IN_B, STATUS_CONTENT_DIFF,
                  STATUS_UNVERIFIED)
from diff_fill import build_diff_fill_records
from fill import FillCopyThread, FillSafetyError, _snapshot


class MergedDiffTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.a = os.path.join(self.tmp.name, 'A')
        self.b = os.path.join(self.tmp.name, 'B')
        os.makedirs(self.a)
        os.makedirs(self.b)
        self.window = DiffWindow()

    def tearDown(self):
        self.window.close()
        self.tmp.cleanup()

    def write(self, root, relative, data=b'data'):
        path = os.path.normpath(os.path.join(root, relative))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as output:
            output.write(data)
        return path

    def compare(self):
        window = self.window
        window._set_directory('A', self.a)
        window._set_directory('B', self.b)
        window.dir_a, window.dir_b = self.a, self.b
        scan = DiffScanThread(self.a, self.b, 0, 2**63)
        a, b = scan._scan_dir(self.a, 'A'), scan._scan_dir(self.b, 'B')
        compare = DiffCompareThread(a, b, self.a, self.b,
                                    file_snapshots=scan.file_snapshots)
        compare.run()
        window.scan_results_a, window.scan_results_b = a, b
        window._scan_snapshots = dict(scan.file_snapshots)
        window.compare_thread = compare
        window._on_compare_finished()
        return window

    def test_scan_captures_original_identity_and_includes_dot_directories(self):
        path = self.write(self.a, '.config/settings.ini')
        worker = DiffScanThread(self.a, self.b, 0, 2**63)
        entries = worker._scan_dir(self.a, 'A')
        self.assertIn((path, 4), entries)
        self.assertEqual(worker.file_snapshots[path], _snapshot(os.lstat(path)))

    def test_only_explicitly_planned_missing_root_is_an_empty_inventory(self):
        missing = os.path.join(self.tmp.name, 'new-target')
        planned = DiffScanThread(self.a, missing, 0, 100, planned_missing_sides={'B'})
        self.assertEqual(planned._scan_dir(missing, 'B'), [])
        self.assertNotIn('B', planned.incomplete_sides)
        dropped = DiffScanThread(self.a, missing, 0, 100)
        dropped._scan_dir(missing, 'B')
        self.assertIn('B', dropped.incomplete_sides)
        self.assertFalse(os.path.exists(missing))

    def test_default_fill_scope_tracks_all_filtered_results_beyond_display_cap(self):
        for name in ['one.txt', 'two.txt', 'three.txt']:
            self.write(self.a, name)
        window = self.compare()
        window.MAX_DISPLAY = 1
        window.name_filter_edit.setText('.txt')
        self.assertEqual(window.table.rowCount(), 1)
        self.assertEqual(len(window._fill_candidate_indexes('A')), 3)
        window.name_filter_edit.setText('three')
        self.assertEqual(len(window._fill_candidate_indexes('A')), 1)

    def test_selection_scope_does_not_include_unselected_or_opposite_side(self):
        self.write(self.a, 'a.txt')
        self.write(self.a, 'other.txt')
        self.write(self.b, 'b.txt')
        window = self.compare()
        index_a = next(i for i, e in enumerate(window.diff_entries) if e['filename'] == 'a.txt')
        index_b = next(i for i, e in enumerate(window.diff_entries) if e['filename'] == 'b.txt')
        window._selected_sides = {index_a: {'A'}, index_b: {'B'}}
        window.fill_scope_combo.setCurrentIndex(1)
        self.assertEqual(window._fill_candidate_indexes('A'), [index_a])
        self.assertEqual(window._fill_candidate_indexes('B'), [index_b])

    def test_content_difference_and_unverified_are_never_fill_candidates(self):
        self.write(self.a, 'different.txt', b'A')
        self.write(self.b, 'different.txt', b'BBBB')
        window = self.compare()
        window.diff_entries.append(DiffCompareThread._entry('unknown.txt',
            path_a=self.write(self.a, 'unknown.txt'), size_a=4, status=STATUS_UNVERIFIED))
        window._apply_filters()
        self.assertEqual(window._fill_candidate_indexes('A'), [])
        self.assertEqual(window._fill_candidate_indexes('B'), [])

    def test_opposite_file_filtered_by_size_is_not_offered_for_fill(self):
        left = self.write(self.a, 'album.jpg', b'abc')
        self.write(self.b, 'album.jpg', b'12345')
        worker = DiffCompareThread([(left, 3)], [], self.a, self.b, size_filtered=True)
        worker.run()
        self.assertEqual(worker._result[0]['status'], STATUS_UNVERIFIED)
        self.assertIn('大小范围', worker._result[0]['reason'])
        self.assertEqual(build_diff_fill_records(worker._result, self.a, self.b, 'A'), [])

    def test_fill_preparation_can_be_cancelled_after_native_completion(self):
        self.write(self.a, 'source.jpg')
        window = self.compare()
        with patch('diff.FillPlanDialog') as dialog:
            window._start_fill('A')
            self.assertTrue(window.fill_prepare_thread.wait(5000))
            window._cancel_operation()
            self.app.processEvents()
            dialog.assert_not_called()
        self.assertFalse(window._is_busy())
        self.assertFalse(os.listdir(self.b))

    def test_preflight_reuses_one_source_check_before_confirmation(self):
        import diff_fill
        self.write(self.a, 'first.jpg')
        self.write(self.a, 'second.jpg')
        window = self.compare()
        with patch('diff_fill._source_info', wraps=diff_fill._source_info) as check, \
                patch('fill._source_info', side_effect=AssertionError('duplicate check')), \
                patch('diff.FillPlanDialog') as dialog:
            dialog.return_value.exec.return_value = QDialog.DialogCode.Rejected
            window._start_fill('A')
            self.assertTrue(window.fill_prepare_thread.wait(5000))
            self.app.processEvents()
            self.assertEqual(check.call_count, 2)
            self.assertEqual(dialog.call_args.args[0]['count'], 2)

    def test_scan_parameter_change_invalidates_existing_results(self):
        self.write(self.a, 'a.txt')
        window = self.compare()
        self.assertTrue(window._results_valid)
        window.ext_exclude_edit.setText('txt')
        self.assertFalse(window._results_valid)
        self.assertEqual(window.diff_entries, [])
        self.assertFalse(window.fill_a_to_b_btn.isEnabled())

    def test_source_changed_after_scan_is_rejected_without_new_identity(self):
        source = self.write(self.a, 'a.txt')
        window = self.compare()
        with open(source, 'ab') as output:
            output.write(b'changed')
        with self.assertRaises(FillSafetyError):
            build_diff_fill_records(window.diff_entries, self.a, self.b, 'A')

    def test_fill_success_updates_inventory_removes_only_filled_difference(self):
        source = self.write(self.a, 'a.txt')
        self.write(self.b, 'b.txt')
        window = self.compare()
        records = build_diff_fill_records(window.diff_entries, self.a, self.b, 'A')
        worker = FillCopyThread(self.a, self.b, records)
        worker.run()
        window._last_fill_roots, window._last_fill_side = (self.a, self.b), 'A'
        window.fill_thread = worker
        window._on_fill_complete(worker.results, False)
        self.assertTrue(os.path.isfile(source))
        self.assertEqual([e['filename'] for e in window.diff_entries], ['b.txt'])
        self.assertIn((os.path.join(self.b, 'a.txt'), 4), window.scan_results_b)
        self.assertEqual(window.table.rowCount(), 1)

    def test_target_created_since_scan_is_preserved_and_becomes_unverified(self):
        self.write(self.a, 'a.txt')
        window = self.compare()
        records = build_diff_fill_records(window.diff_entries, self.a, self.b, 'A')
        target = self.write(self.b, 'a.txt', b'keep existing target')
        worker = FillCopyThread(self.a, self.b, records)
        worker.run()
        window._last_fill_roots, window._last_fill_side = (self.a, self.b), 'A'
        window.fill_thread = worker
        window._on_fill_complete(worker.results, False)
        with open(target, 'rb') as input_file:
            self.assertEqual(input_file.read(), b'keep existing target')
        self.assertEqual(window.diff_entries[0]['status'], STATUS_UNVERIFIED)
        self.assertEqual(window.diff_entries[0]['path_b'], target)
        self.assertEqual(len(window.scan_results_b), 1)

    def test_fill_reverse_preserves_source_and_updates_a_inventory(self):
        source = self.write(self.b, 'nested/b.txt')
        window = self.compare()
        records = build_diff_fill_records(window.diff_entries, self.b, self.a, 'B')
        worker = FillCopyThread(self.b, self.a, records)
        worker.run()
        window._last_fill_roots, window._last_fill_side = (self.b, self.a), 'B'
        window.fill_thread = worker
        window._on_fill_complete(worker.results, False)
        self.assertTrue(os.path.isfile(source))
        self.assertEqual(window.diff_entries, [])
        self.assertEqual(window.scan_results_a, [(os.path.join(self.a, 'nested', 'b.txt'), 4)])

    def test_replaced_target_after_success_is_not_declared_identical(self):
        self.write(self.a, 'a.txt')
        window = self.compare()
        records = build_diff_fill_records(window.diff_entries, self.a, self.b, 'A')
        worker = FillCopyThread(self.a, self.b, records)
        worker.run()
        target = os.path.join(self.b, 'a.txt')
        original = os.stat(target)
        replacement = self.write(self.b, 'replacement.tmp', b'xxxx')
        os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
        os.replace(replacement, target)
        window._last_fill_roots, window._last_fill_side = (self.a, self.b), 'A'
        window.fill_thread = worker
        window._on_fill_complete(worker.results, False)
        self.assertEqual(window.diff_entries[0]['status'], STATUS_UNVERIFIED)
        self.assertNotEqual(worker.results[0]['target_snapshot']['ino'], os.stat(target).st_ino)

    def test_cancelled_fill_keeps_unprocessed_rows(self):
        self.write(self.a, 'a.txt')
        window = self.compare()
        records = build_diff_fill_records(window.diff_entries, self.a, self.b, 'A')
        worker = FillCopyThread(self.a, self.b, records)
        worker.cancel()
        worker.run()
        window._last_fill_roots, window._last_fill_side = (self.a, self.b), 'A'
        window.fill_thread = worker
        window._on_fill_complete(worker.results, True)
        self.assertEqual(window.diff_entries[0]['status'], STATUS_ONLY_IN_A)
        self.assertFalse(os.path.exists(os.path.join(self.b, 'a.txt')))
        self.assertTrue(window._last_fill_cancelled)

    def test_busy_fill_cannot_start_scan_move_delete_or_another_fill(self):
        window = self.window
        window._operation_busy = True
        with patch('diff.QMessageBox.warning'), patch.object(window, '_confirm_operation') as confirm, \
                patch.object(window, '_begin_fill') as fill:
            window._start_compare()
            window._start_move()
            window._start_delete()
            window._start_fill('A')
        confirm.assert_not_called()
        fill.assert_not_called()

    def test_history_retry_restores_original_roots_and_failed_records_only(self):
        source = self.write(self.a, 'a.txt')
        failure = dict(relative_path='a.txt', path=source, target='forged', size=4,
                       status='失败', source_snapshot=_snapshot(os.lstat(source)))
        success = dict(failure, relative_path='success.txt', status='成功')
        task = dict(id='parent-task', source_dirs=[self.a], target_dir=self.b)
        with patch.object(self.window, '_begin_fill') as begin:
            self.window.retry_history(task, [success, failure])
        args, kwargs = begin.call_args
        self.assertEqual(len(args[0]), 1)
        self.assertEqual(args[1], (self.a, self.b))
        self.assertEqual(args[0][0]['target'], os.path.join(self.b, 'a.txt'))
        self.assertEqual(kwargs['parent_id'], 'parent-task')
        self.assertEqual(self.window.dir_a_edit.text(), self.a)
        self.assertEqual(self.window.dir_b_edit.text(), self.b)

    def test_preflight_sets_reverse_direction_and_does_not_copy_on_cancel(self):
        self.write(self.b, 'b.txt')
        window = self.compare()
        with patch('diff.FillPlanDialog') as dialog, patch('diff.FillCopyThread') as thread:
            dialog.return_value.exec.return_value = QDialog.DialogCode.Rejected
            window._start_fill('B')
            self.assertTrue(window.fill_prepare_thread.wait(5000))
            self.app.processEvents()
        plan = dialog.call_args.args[0]
        self.assertEqual(plan['source_label'], 'B')
        self.assertEqual(plan['target_label'], 'A')
        self.assertIn('当前筛选', plan['scope_description'])
        thread.assert_not_called()

    def test_queued_scan_completion_cannot_start_comparison_after_close(self):
        worker = DiffScanThread(self.a, self.b, 0, 100)
        self.window.scan_thread = worker
        self.window._closing = True
        with patch('diff.DiffCompareThread') as compare:
            self.window._on_scan_finished([], [])
        compare.assert_not_called()
        self.assertIsNone(self.window.compare_thread)

    def test_modal_fill_review_cannot_start_copy_after_close(self):
        self.write(self.a, 'a.txt')
        window = self.compare()
        def close_during_review():
            window._closing = True
            return QDialog.DialogCode.Accepted
        with patch('diff.FillPlanDialog') as dialog, patch('diff.FillCopyThread') as worker:
            dialog.return_value.exec.side_effect = close_during_review
            window._start_fill('A')
            self.assertTrue(window.fill_prepare_thread.wait(5000))
            self.app.processEvents()
        worker.assert_not_called()


if __name__ == '__main__':
    unittest.main()
