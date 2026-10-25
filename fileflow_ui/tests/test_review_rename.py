"""Real-file regressions for confirmed plans, undo retries and case-only names."""
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtWidgets import QApplication, QMessageBox

from operation_history import HistoryStore
from rename import RenameWindow, RenameScanThread, RenamePreviewDialog


class ReviewedRenameTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.source = os.path.join(self.root, 'source')
        os.mkdir(self.source)
        self.environment = patch.dict(os.environ, {
            'FILE_COPY_TOOL_DATA_DIR': os.path.join(self.root, 'history'),
            'FILE_COPY_TOOL_SETTINGS_PATH': os.path.join(self.root, 'settings.json'),
        })
        self.environment.start()
        self.dialogs = [
            patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes),
            patch.object(QMessageBox, 'information'),
            patch.object(QMessageBox, 'warning'),
        ]
        for dialog in self.dialogs:
            dialog.start()
        self.windows = []

    def tearDown(self):
        for window in self.windows:
            window.close()
        for dialog in reversed(self.dialogs):
            dialog.stop()
        self.environment.stop()
        self.tmp.cleanup()

    def write(self, name, contents=b'original contents'):
        path = os.path.join(self.source, name)
        with open(path, 'wb') as output:
            output.write(contents)
        return path

    def window(self, folder=None):
        window = RenameWindow()
        self.windows.append(window)
        window._set_target_dir(folder or self.source)
        self.scan(window)
        return window

    def scan(self, window):
        window.target_dir = window.dir_edit.text()
        worker = RenameScanThread(window.target_dir)
        window.scan_thread = worker
        worker.finished.connect(window._on_scan_finished)
        worker.run()

    def confirm(self, window, pattern):
        window.pattern_edit.setText(pattern)
        def accept_preview(dialog):
            dialog._on_apply()
            return dialog.result()
        with patch.object(RenamePreviewDialog, 'exec', accept_preview):
            window._open_preview()
        self.assertTrue(window.rename_pending)
        self.assertTrue(window.apply_btn.isEnabled())

    def finish(self, window):
        deadline = time.monotonic() + 5
        while window.rename_thread is not None and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(.005)
        self.assertIsNone(window.rename_thread, 'rename worker did not finish')

    def execute(self, window):
        window._start_rename()
        self.finish(window)

    def rename_then_fail_undo(self, names=('report.txt',)):
        originals = [self.write(name) for name in names]
        window = self.window()
        self.confirm(window, '{name}_renamed{ext}')
        self.execute(window)
        pairs = list(window.rename_history)
        for path in originals:
            with open(path, 'wb') as output:
                output.write(b'unrelated occupant')
        window._undo_rename()
        self.assertTrue(all(row['status'] == '失败' for row in window.last_operation_results))
        return window, pairs, [dict(row) for row in window.last_operation_results]

    def test_rule_edit_invalidates_confirmation_and_new_preview_executes_new_rule(self):
        source = self.write('report.txt')
        window = self.window()
        self.confirm(window, '{name}_old{ext}')
        window.pattern_edit.setText('{name}_new{ext}')
        self.assertFalse(window.apply_btn.isEnabled())
        self.assertEqual(window.rename_pending, [])
        self.assertEqual(window.table.item(0, 1).text(), 'report_new.txt')
        self.execute(window)
        self.assertTrue(os.path.isfile(source))
        self.assertFalse(os.path.exists(os.path.join(self.source, 'report_old.txt')))
        self.confirm(window, '{name}_new{ext}')
        self.execute(window)
        self.assertEqual(os.listdir(self.source), ['report_new.txt'])

    def test_sort_edit_requires_confirmation_of_new_number_order(self):
        self.write('a.txt', b'first')
        self.write('b.txt', b'second')
        window = self.window()
        self.confirm(window, '{idx}{ext}')
        window.sort_combo.setCurrentIndex(2)
        self.assertEqual(window.rename_pending, [])
        self.assertFalse(window.apply_btn.isEnabled())
        self.execute(window)
        self.assertEqual(sorted(os.listdir(self.source)), ['a.txt', 'b.txt'])
        self.confirm(window, '{idx}{ext}')
        self.execute(window)
        with open(os.path.join(self.source, '001.txt'), 'rb') as output:
            self.assertEqual(output.read(), b'second')

    def test_folder_change_discards_old_scan_and_requires_new_scan_and_preview(self):
        self.write('report.txt', b'folder A')
        other = os.path.join(self.root, 'other')
        os.mkdir(other)
        with open(os.path.join(other, 'report.txt'), 'wb') as output:
            output.write(b'folder B')
        window = self.window()
        self.confirm(window, '{name}_renamed{ext}')
        window._set_target_dir(other)
        self.assertFalse(window.preview_btn.isEnabled())
        self.assertFalse(window.apply_btn.isEnabled())
        self.assertEqual(window.rename_files, [])
        self.assertEqual(window.rename_pending, [])
        self.assertEqual(window.table.rowCount(), 0)
        self.execute(window)
        self.assertEqual(os.listdir(self.source), ['report.txt'])
        self.assertEqual(os.listdir(other), ['report.txt'])
        self.scan(window)
        self.confirm(window, '{name}_renamed{ext}')
        self.execute(window)
        self.assertEqual(os.listdir(self.source), ['report.txt'])
        self.assertEqual(os.listdir(other), ['report_renamed.txt'])

    def test_start_rechecks_context_even_when_widget_signals_were_blocked(self):
        self.write('report.txt')
        window = self.window()
        self.confirm(window, '{name}_old{ext}')
        window.pattern_edit.blockSignals(True)
        window.pattern_edit.setText('{name}_new{ext}')
        window.pattern_edit.blockSignals(False)
        self.execute(window)
        self.assertEqual(window.rename_pending, [])
        self.assertEqual(os.listdir(self.source), ['report.txt'])

    def test_changed_settings_during_preview_cannot_stage_the_old_dialog_plan(self):
        self.write('report.txt')
        window = self.window()
        window.pattern_edit.setText('{name}_old{ext}')
        def change_settings(dialog):
            window.pattern_edit.setText('{name}_new{ext}')
            dialog._on_apply()
            return dialog.result()
        with patch.object(RenamePreviewDialog, 'exec', change_settings):
            window._open_preview()
        self.assertEqual(window.rename_pending, [])
        self.assertFalse(window.apply_btn.isEnabled())
        self.assertEqual(os.listdir(self.source), ['report.txt'])

    def test_cancelled_forward_plan_is_invalidated_without_losing_successful_undo(self):
        self.write('a.txt')
        self.write('b.txt')
        window = self.window()
        self.confirm(window, '{name}_new{ext}')
        original_rename = os.rename
        def cancel_after_first(source, target):
            original_rename(source, target)
            window.rename_thread.cancel()
        with patch('rename.os.rename', side_effect=cancel_after_first):
            self.execute(window)
        self.assertEqual(len(window.rename_pending), 1)
        self.assertEqual(len(window.rename_history), 1)
        window.pattern_edit.setText('{name}_different{ext}')
        self.assertEqual(window.rename_pending, [])
        self.assertFalse(window.apply_btn.isEnabled())
        self.assertTrue(window.undo_btn.isEnabled())
        window._undo_rename()
        self.assertEqual(sorted(os.listdir(self.source)), ['a.txt', 'b.txt'])

    def test_failed_undo_retry_consumes_original_history_without_creating_reverse_undo(self):
        window, pairs, failed = self.rename_then_fail_undo()
        os.unlink(pairs[0][0])
        window._retry_rename_results(failed)
        self.finish(window)
        self.assertEqual(os.listdir(self.source), ['report.txt'])
        self.assertEqual(window.rename_history, [])
        self.assertFalse(window.undo_btn.isEnabled())
        self.assertEqual(window._undo_snapshots, {})
        task = HistoryStore().get_task(window._last_history_id)
        self.assertEqual(task['kind'], '重命名撤销')
        self.assertEqual(task['counts'], {'成功': 1})
        window._undo_rename()
        self.assertEqual(os.listdir(self.source), ['report.txt'])

    def test_failed_undo_retry_preserves_occupied_original_instead_of_adding_suffix(self):
        window, pairs, failed = self.rename_then_fail_undo()
        window._retry_rename_results(failed)
        self.finish(window)
        self.assertEqual(window.rename_history, pairs)
        self.assertEqual(window.last_operation_results[0]['status'], '失败')
        self.assertEqual(sorted(os.listdir(self.source)), ['report.txt', 'report_renamed.txt'])
        with open(pairs[0][0], 'rb') as output:
            self.assertEqual(output.read(), b'unrelated occupant')

    def test_legacy_undo_history_retry_in_fresh_window_keeps_original_operation_kind(self):
        window, pairs, failed = self.rename_then_fail_undo()
        old_record = dict(failed[0])
        old_record.pop('operation_kind', None)
        os.unlink(pairs[0][0])
        retry_window = RenameWindow()
        self.windows.append(retry_window)
        retry_window._retry_rename_results([old_record], operation_kind='重命名撤销')
        self.finish(retry_window)
        self.assertEqual(retry_window.rename_history, [])
        self.assertFalse(retry_window.undo_btn.isEnabled())
        self.assertEqual(os.listdir(self.source), ['report.txt'])
        self.assertEqual(HistoryStore().get_task(retry_window._last_history_id)['kind'], '重命名撤销')

    def test_cancelled_undo_retry_keeps_only_unrestored_history(self):
        window, pairs, failed = self.rename_then_fail_undo(('a.txt', 'b.txt'))
        for source, _ in pairs:
            os.unlink(source)
        original_rename = os.rename
        def cancel_after_first(source, target):
            original_rename(source, target)
            window.rename_thread.cancel()
        with patch('rename.os.rename', side_effect=cancel_after_first):
            window._retry_rename_results(failed)
            self.finish(window)
        self.assertEqual(len(window.rename_history), 1)
        self.assertIn(window.rename_history[0], pairs)
        self.assertEqual(window.rename_pending, [])
        self.assertEqual([row['status'] for row in window.last_operation_results], ['成功', '未处理'])
        window._undo_rename()
        self.assertEqual(window.rename_history, [])
        self.assertEqual(sorted(os.listdir(self.source)), ['a.txt', 'b.txt'])

    def test_forward_retry_still_adds_successes_to_the_same_undo_batch(self):
        self.write('a.txt')
        self.write('b.txt')
        window = self.window()
        self.confirm(window, '{name}_new{ext}')
        original_rename = os.rename
        def fail_one(source, target):
            if os.path.basename(source) == 'b.txt':
                raise PermissionError('held open during first attempt')
            original_rename(source, target)
        with patch('rename.os.rename', side_effect=fail_one):
            self.execute(window)
        self.assertEqual(len(window.rename_history), 1)
        window._retry_rename_results(window.last_operation_results)
        self.finish(window)
        self.assertEqual(len(window.rename_history), 2)
        window._undo_rename()
        self.assertEqual(sorted(os.listdir(self.source)), ['a.txt', 'b.txt'])

    def test_settings_change_during_active_retry_preserves_completed_undo_history(self):
        self.write('a.txt')
        self.write('b.txt')
        window = self.window()
        self.confirm(window, '{name}_new{ext}')
        original_rename = os.rename
        def fail_one(source, target):
            if os.path.basename(source) == 'b.txt':
                raise PermissionError('held open during first attempt')
            original_rename(source, target)
        with patch('rename.os.rename', side_effect=fail_one):
            self.execute(window)
        entered, release = threading.Event(), threading.Event()
        def pause_commit(source, target):
            original_rename(source, target)
            entered.set()
            if not release.wait(3):
                raise TimeoutError('test did not release worker')
        with patch('rename.os.rename', side_effect=pause_commit):
            window._retry_rename_results(window.last_operation_results)
            try:
                self.assertTrue(entered.wait(3))
                self.assertFalse(window.btn_name.isEnabled())
                window.pattern_edit.setText('{name}_different{ext}')
            finally:
                release.set()
            self.finish(window)
        self.assertEqual(len(window.rename_history), 2)
        self.assertEqual(window.rename_pending, [])
        window._undo_rename()
        self.assertEqual(sorted(os.listdir(self.source)), ['a.txt', 'b.txt'])

    @unittest.skipUnless(os.name == 'nt', 'Windows filename aliases')
    def test_windows_case_only_rename_uses_exact_preview_name_and_undo_restores_case(self):
        original = self.write('photo.txt')
        before = os.stat(original)
        window = self.window()
        self.confirm(window, 'PHOTO{ext}')
        self.assertEqual(os.path.basename(window.rename_pending[0][1]), 'PHOTO.txt')
        self.execute(window)
        self.assertEqual(os.listdir(self.source), ['PHOTO.txt'])
        self.assertEqual(os.stat(os.path.join(self.source, 'PHOTO.txt')).st_ino, before.st_ino)
        window._undo_rename()
        self.assertEqual(os.listdir(self.source), ['photo.txt'])


if __name__ == '__main__':
    unittest.main()
