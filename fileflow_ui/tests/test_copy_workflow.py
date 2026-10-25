import errno
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QTableWidget
from main import CopyThread, FileCopierWindow, ConflictDialog
from copy_preflight import build_copy_plan, CopyPlanDialog
from operation_results import describe_file_error, summarize_results, OperationResultsDialog


class CopyWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_files(self, root, names=('a.txt', 'b.txt')):
        source = Path(root) / 'source'
        source.mkdir()
        files = []
        for name in names:
            path = source / name
            path.write_bytes(b'original content')
            files.append((str(path), path.stat().st_size, str(source)))
        destination = Path(root) / 'output'
        destination.mkdir()
        return files, str(destination)

    def test_cancel_before_start_accounts_for_every_unprocessed_file(self):
        with tempfile.TemporaryDirectory() as root:
            files, destination = self.make_files(root)
            worker = CopyThread(files, destination)
            finished, progress = [], []
            worker.finished.connect(lambda *result: finished.append(result))
            worker.progress.connect(progress.append)
            worker.cancel()
            worker.run()
            self.assertEqual(finished[0][:2], (0, 0))
            self.assertEqual([row['status'] for row in worker.results], ['未处理', '未处理'])
            self.assertNotIn(100, progress)
            self.assertIn('已取消', summarize_results(worker.results, worker.cancelled))
            self.assertEqual(list(Path(destination).iterdir()), [])

    def test_cancel_after_one_commit_keeps_success_and_marks_remaining(self):
        with tempfile.TemporaryDirectory() as root:
            files, destination = self.make_files(root, tuple(f'{i}.txt' for i in range(8)))
            worker = CopyThread(files, destination)
            worker.MAX_WORKERS = 1
            copy_file = worker._copy_file
            def cancel_after_commit(entry):
                result = copy_file(entry)
                worker.cancel()
                return result
            worker._copy_file = cancel_after_commit
            worker.run()
            self.assertEqual(sum(row['status'] == '成功' for row in worker.results), 1)
            self.assertEqual(sum(row['status'] == '未处理' for row in worker.results), 7)
            self.assertEqual(len(list(Path(destination).rglob('*.txt'))), 1)
            self.assertEqual(len(worker.results), len(files))

    def test_copy_failure_keeps_reason_and_does_not_damage_existing_success(self):
        with tempfile.TemporaryDirectory() as root:
            files, destination = self.make_files(root)
            commit = CopyThread._commit_without_overwrite
            def commit_with_one_failure(source, target):
                if os.path.basename(target) == 'b.txt':
                    raise OSError(errno.ENOSPC, 'disk full')
                return commit(source, target)
            worker = CopyThread(files, destination)
            with patch.object(CopyThread, '_commit_without_overwrite', side_effect=commit_with_one_failure):
                worker.run()
            statuses = {Path(row['path']).name: row for row in worker.results}
            self.assertEqual(statuses['a.txt']['status'], '成功')
            self.assertEqual(statuses['b.txt']['status'], '失败')
            self.assertIn('空间不足', statuses['b.txt']['reason'])
            self.assertFalse(list(Path(destination).rglob('*.part')))
            self.assertEqual((Path(destination) / 'source' / 'a.txt').read_bytes(), b'original content')

    def test_destination_creation_failure_is_a_reported_file_failure(self):
        with tempfile.TemporaryDirectory() as root:
            files, destination = self.make_files(root, ('a.txt',))
            worker = CopyThread(files, destination)
            with patch('main.os.makedirs', side_effect=PermissionError('read only')):
                worker.run()
            self.assertEqual(worker.results[0]['status'], '失败')
            self.assertIn('权限', worker.results[0]['reason'])

    def test_preflight_blocks_space_shortage_before_writes(self):
        with tempfile.TemporaryDirectory() as root:
            files, destination = self.make_files(root)
            with patch('copy_preflight.available_space', return_value=1):
                plan = build_copy_plan(files, destination, CopyThread.resolve_file_entry)
            dialog = CopyPlanDialog(plan)
            try:
                self.assertFalse(dialog.confirm_button.isEnabled())
                self.assertEqual(plan['required_bytes'], 32)
                self.assertEqual(list(Path(destination).iterdir()), [])
                self.assertEqual(plan['examples'][0][1], os.path.join(destination, 'source', 'a.txt'))
            finally:
                dialog.close()

    def test_existing_conflict_space_is_rechecked_for_the_selected_action(self):
        with tempfile.TemporaryDirectory() as root:
            files, destination = self.make_files(root, ('a.txt',))
            target = Path(destination) / 'source' / 'a.txt'
            target.parent.mkdir()
            target.write_bytes(b'old')
            with patch('copy_preflight.available_space', return_value=1):
                first = build_copy_plan(files, destination, CopyThread.resolve_file_entry)
                replacement = build_copy_plan([(files[0][0], str(target), 16)], destination,
                                              CopyThread.resolve_file_entry, handle_conflicts=False)
            self.assertEqual(first['required_bytes'], 0)
            self.assertTrue(first['enough_space'])
            self.assertFalse(replacement['enough_space'])
            self.assertEqual(target.read_bytes(), b'old')

    def test_filename_and_type_filters_only_change_visibility(self):
        with tempfile.TemporaryDirectory() as root:
            files, _ = self.make_files(root, ('Photo.JPG', 'movie.mp4', 'notes.txt'))
            window = FileCopierWindow()
            try:
                window._on_scan_finished(files)
                window.filter_edit.setText('PHOTO')
                self.assertEqual([window.table.isRowHidden(i) for i in range(3)], [False, True, True])
                self.assertEqual(len(window._get_current_checked()), 3)
                window.table.item(0, 0).setCheckState(Qt.CheckState.Unchecked)
                window.filter_edit.returnPressed.emit()
                self.assertEqual(window._get_current_checked(), {1, 2})
                window.filter_exclude_btn.click()
                self.assertEqual(window._get_current_checked(), {1, 2})
                window._clear_filter()
                window.type_filter_combo.setCurrentIndex(2)
                self.assertFalse(window.table.isRowHidden(1))
                self.assertTrue(window.table.isRowHidden(0))
                window.filter_edit.setText('no match')
                self.assertTrue(window.table.property('emptyStateForceVisible'))
            finally:
                window.close()

    def test_dedup_preflight_keeps_all_selected_candidates_for_fresh_verification(self):
        with tempfile.TemporaryDirectory() as root:
            files, _ = self.make_files(root)
            window = FileCopierWindow()
            try:
                window._on_scan_finished(files)
                window.dup_groups = [{'files': [(0, 'a.txt', 16), (1, 'b.txt', 16)]}]
                window.dup_indices = {1}
                window.table.item(0, 0).setCheckState(Qt.CheckState.Unchecked)
                window.dedup_mode.setCurrentIndex(1)
                self.assertEqual(window._get_files_for_copy(), [files[1]])
                window.table.item(0, 0).setCheckState(Qt.CheckState.Checked)
                self.assertEqual(window._get_files_for_copy(), files)
                self.assertIn('执行时重新检查内容', window.copy_plan_label.text())
            finally:
                window.close()

    def test_cancelled_ui_report_never_claims_completion(self):
        with tempfile.TemporaryDirectory() as root:
            files, destination = self.make_files(root)
            window = FileCopierWindow()
            try:
                window._on_scan_finished(files)
                worker = CopyThread(files, destination)
                worker.cancel()
                worker.run()
                window._copy_path_to_row = {entry[0]: row for row, entry in enumerate(files)}
                window._on_copy_finished(0, 0, [], worker)
                self.assertIn('已取消', window.result_summary_label.text())
                self.assertIn('未处理 2', window.result_summary_label.text())
                self.assertNotIn('全部成功', window.status_bar.currentMessage())
                self.assertTrue(window.results_btn.isEnabled())
                self.assertFalse(window.retry_failed_btn.isEnabled())
                report = OperationResultsDialog('拷贝结果', window._last_copy_report,
                                                cancelled=worker.cancelled)
                self.assertIn('已取消', report.summary_label.text())
                report.close()
            finally:
                window.close()

    def test_conflict_dialog_keeps_full_path_for_other_drives(self):
        source = 'F:\\素材\\same.txt'
        with patch('main.os.path.relpath', side_effect=ValueError('different drives')):
            dialog = ConflictDialog([(source, 'D:\\归档\\same.txt', 10, False)], 'C:\\source', 'D:\\归档')
        try:
            table = dialog.findChild(QTableWidget)
            self.assertEqual(table.item(0, 3).text(), source)
        finally:
            dialog.close()

    def test_retry_uses_only_failed_entries_and_original_destination(self):
        with tempfile.TemporaryDirectory() as root:
            files, destination = self.make_files(root)
            window = FileCopierWindow()
            try:
                window._on_scan_finished(files)
                window._last_copy_dest = destination
                window._last_copy_report = [dict(path=entry[0], target=CopyThread.resolve_file_entry(entry, destination)[1],
                    entry=entry, status='成功' if index == 0 else '失败', reason='')
                    for index, entry in enumerate(files)]
                with patch.object(window, '_confirm_copy_plan', return_value=True), \
                        patch.object(window, '_begin_copy') as start:
                    window._retry_failed_copy()
                start.assert_called_once_with([files[1]], destination)
            finally:
                window.close()


if __name__ == '__main__':
    unittest.main()
