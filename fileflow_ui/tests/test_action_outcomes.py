"""Regression checks for real file outcomes, cancellation, and stale selections."""
import errno
import os
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtWidgets import QApplication, QMessageBox
from dedup import (DeleteThread, MoveThread, MultiDirDedupWindow,
                   MultiDirScanThread, DuplicateDialog)
from rename import RenameThread, RenameWindow, RenameScanThread
from operation_results import OperationResultsDialog


class ActionOutcomeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_large_result_model_filters_and_retries_across_whole_report(self):
        records = [dict(path=f'{i}.jpg', status='成功') for i in range(20000)]
        records[-1]['status'] = '失败'
        received = []
        dialog = OperationResultsDialog('复制结果', records, retry_callback=received.extend)
        try:
            self.assertEqual(dialog.table.model().rowCount(), 20000)
            dialog.filter_combo.setCurrentText('失败')
            self.assertEqual(dialog.table.model().rowCount(), 1)
            dialog._copy_records()
            self.assertIn('19999.jpg', self.app.clipboard().text())
            dialog.filter_combo.setCurrentText('成功')
            dialog._retry()
            self.assertEqual(received, [records[-1]])
        finally:
            dialog.close()

    def test_cancelled_delete_retains_unprocessed_and_never_permanently_deletes(self):
        files = [('first.txt', 3, 'source'), ('second.txt', 4, 'source')]
        thread = DeleteThread(files)
        completed = []
        thread.finished.connect(lambda *args: completed.append(args))
        thread.cancel()
        with patch('dedup.send2trash.send2trash') as trash, patch('dedup.os.remove') as remove:
            thread.run()
        trash.assert_not_called()
        remove.assert_not_called()
        self.assertEqual(completed, [(0, 0, [], [])])
        self.assertEqual([row['status'] for row in thread.results], ['未处理', '未处理'])
        self.assertTrue(thread.cancelled)

    def test_delete_failure_records_reason_and_requires_explicit_permanent_confirmation(self):
        thread = DeleteThread([('blocked.txt', 8, 'source')])
        completed = []
        thread.finished.connect(lambda *args: completed.append(args))
        error = PermissionError(errno.EACCES, 'access denied')
        with patch('dedup.send2trash.send2trash', side_effect=error), \
                patch('dedup.os.remove') as remove:
            thread.run()
        remove.assert_not_called()
        self.assertEqual(completed[0][0:2], (0, 1))
        self.assertEqual(completed[0][3], ['blocked.txt'])
        self.assertEqual(thread.results[0]['status'], '失败')
        self.assertIn('没有访问权限', thread.results[0]['reason'])
        self.assertEqual(thread.results[0]['size'], 8)

    def test_cancel_during_recycle_failure_prevents_permanent_fallback(self):
        thread = DeleteThread([('keep.txt', 8, 'source')], force_permanent=True)
        def fail_after_cancellation(path):
            thread.cancel()
            raise PermissionError('recycle failed')
        with patch('dedup.send2trash.send2trash', side_effect=fail_after_cancellation), \
                patch('dedup.os.remove') as remove:
            thread.run()
        remove.assert_not_called()
        self.assertEqual(thread.results[0]['status'], '未处理')
        self.assertTrue(thread.cancelled)

    def test_overlapping_roots_never_make_one_file_a_duplicate_of_itself(self):
        with tempfile.TemporaryDirectory() as source:
            child = os.path.join(source, 'child')
            os.makedirs(child)
            unique_path = os.path.join(child, 'only-copy.txt')
            with open(unique_path, 'w', encoding='utf-8') as output:
                output.write('the only physical file')
            for roots in ([source, child], [child, source]):
                worker = MultiDirScanThread(roots, 0, 10000)
                scanned = []
                worker.finished.connect(scanned.extend)
                worker.run()
                self.assertEqual(len(scanned), 1)
                self.assertEqual(os.path.normcase(scanned[0][0]), os.path.normcase(unique_path))
            self.assertTrue(os.path.isfile(unique_path))

    def test_move_partial_success_and_cancel_do_not_lose_remaining_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            source = os.path.join(directory, 'source')
            destination = os.path.join(directory, 'destination')
            os.makedirs(source)
            files = []
            for name in ('one.txt', 'two.txt'):
                path = os.path.join(source, name)
                with open(path, 'w', encoding='utf-8') as output:
                    output.write(name)
                files.append((path, len(name), source))
            thread = MoveThread(files, destination)
            thread.current_file.connect(lambda _: thread.cancel())
            thread.run()
            self.assertEqual([row['status'] for row in thread.results], ['成功', '未处理'])
            self.assertTrue(os.path.isfile(thread.results[0]['target']))
            self.assertFalse(os.path.exists(files[0][0]))
            self.assertTrue(os.path.isfile(files[1][0]))

    def test_move_failure_records_specific_disk_space_reason(self):
        thread = MoveThread([('C:/source/item.txt', 5, 'C:/source')], 'C:/destination')
        with patch('dedup.os.makedirs'), patch('dedup.os.path.exists', return_value=False), \
                patch('dedup.shutil.move', side_effect=OSError(errno.ENOSPC, 'disk full')):
            thread.run()
        self.assertEqual(thread.results[0]['status'], '失败')
        self.assertIn('磁盘空间不足', thread.results[0]['reason'])
        self.assertTrue(thread.results[0]['target'].endswith('item.txt'))

    def test_successful_file_is_removed_without_invalidating_failed_selection(self):
        with tempfile.TemporaryDirectory() as source:
            first = os.path.join(source, 'one.txt')
            second = os.path.join(source, 'two.txt')
            window = MultiDirDedupWindow()
            window.scan_results = [(first, 5, source), (second, 5, source)]
            window._on_hash_finished([{'hash': 'abcdef', 'files': [
                (0, 'one.txt', 5, source), (1, 'two.txt', 5, source)]}])
            window._set_all_check(True)
            original_checkboxes = list(window._checkboxes)
            window._on_operation_file_result(first, '', '成功', '已移到回收站')
            self.assertEqual(window.scan_results, [(second, 5, source)])
            self.assertEqual(window._get_selected_files(), [(second, 5, source)])
            self.assertEqual(window.dup_groups[0]['files'], [(1, 'two.txt', 5, source)])
            self.assertIn('5.0 B', window.selection_label.text())
            self.assertIn('0 组重复', window.summary_label.text())
            window._on_operation_file_result(second, '', '失败', '被占用')
            self.assertEqual(window._get_selected_files(), [(second, 5, source)])
            window._batched_set_group_check(original_checkboxes, keep_first=True)
            self.assertEqual(window._get_selected_files(), [])
            window.close()

    def test_duplicate_selection_explicitly_counts_retained_copy_files(self):
        dialog = DuplicateDialog([{'hash': 'abcdef', 'files': [
            (0, 'one.txt', 5), (1, 'two.txt', 5)]}], 'source', 2, {0})
        self.assertIn('将复制 1 个', dialog.selection_label.text())
        self.assertIn('复制此文件', dialog._checkboxes[0][1].text())
        dialog._on_select_all()
        self.assertIn('将复制 2 个', dialog.selection_label.text())
        self.assertIn('不复制 0 个', dialog.selection_label.text())
        dialog.close()

    def test_rename_cancel_records_only_actual_success_and_preserves_undo_mapping(self):
        with tempfile.TemporaryDirectory() as source:
            pairs = []
            files = []
            for name in ('one.txt', 'two.txt'):
                path = os.path.join(source, name)
                with open(path, 'w', encoding='utf-8') as output:
                    output.write(name)
                files.append((path, len(name), os.path.getmtime(path)))
                pairs.append((path, os.path.join(source, 'new_' + name)))
            thread = RenameThread(pairs)
            thread.current_file.connect(lambda _: thread.cancel())
            completed = []
            thread.finished.connect(lambda *args: completed.append(args))
            thread.run()
            self.assertEqual([row['status'] for row in thread.results], ['成功', '未处理'])
            window = RenameWindow()
            window.rename_files = files
            window.rename_thread = thread
            with patch.object(QMessageBox, 'information'):
                window._on_rename_finished(*completed[0])
            self.assertEqual(window.rename_history, [pairs[0]])
            self.assertEqual(window.rename_pending, [pairs[1]])
            self.assertEqual(window.rename_files[0][0], pairs[0][1])
            self.assertIn('已取消', window.summary_label.text())
            self.assertTrue(os.path.isfile(pairs[1][0]))
            with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes), \
                    patch.object(QMessageBox, 'information'):
                window._undo_rename()
            self.assertEqual(window.rename_history, [])
            self.assertEqual(window.rename_files[0][0], pairs[0][0])
            self.assertTrue(os.path.isfile(pairs[0][0]))
            window.close()

    def test_cancelled_scans_still_emit_terminal_result(self):
        with tempfile.TemporaryDirectory() as source:
            for thread in (MultiDirScanThread([source], 0, 999), RenameScanThread(source)):
                result = []
                thread.finished.connect(lambda rows: result.append(rows))
                thread.cancel()
                thread.run()
                self.assertEqual(result, [[]])


if __name__ == '__main__':
    unittest.main()
