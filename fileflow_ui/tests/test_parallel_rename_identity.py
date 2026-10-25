"""Rename and undo keep the identity confirmed by the original scan."""
import os
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtWidgets import QApplication, QMessageBox, QDialog

from file_identity import snapshot_file
from rename import RenameScanThread, RenameThread, RenameWindow
from task_guard import reserve_paths


class ParallelRenameIdentityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.source = os.path.join(self.root, 'original.txt')
        self.target = os.path.join(self.root, 'renamed.txt')
        self.write(self.source, b'original')
        self.window = None

    def tearDown(self):
        if self.window is not None:
            self.window.close()
        self.tmp.cleanup()

    @staticmethod
    def write(path, value):
        with open(path, 'wb') as output:
            output.write(value)

    def worker(self, pairs=None, snapshots=True):
        worker = RenameThread(pairs or [(self.source, self.target)])
        if snapshots:
            worker.source_snapshots = {path: snapshot_file(path) for path, _ in worker.rename_pairs}
        done = []
        worker.finished.connect(lambda *args: done.append(args))
        return worker, done

    def finish_window(self, worker, done):
        self.window = RenameWindow()
        self.window.target_dir = self.root
        self.window.rename_files = [(self.source, 8, os.path.getmtime(self.target))]
        self.window.rename_thread = worker
        with patch.object(QMessageBox, 'information'):
            self.window._on_rename_finished(*done[0])
        return self.window

    def undo(self, window):
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes), \
                patch.object(QMessageBox, 'information'), patch.object(QMessageBox, 'warning'):
            window._undo_rename()

    def test_scan_records_full_original_identity(self):
        scan = RenameScanThread(self.root)
        results = []
        scan.finished.connect(results.append)
        scan.run()
        self.assertEqual(len(results[0]), 1)
        self.assertEqual(scan.file_snapshots[self.source], snapshot_file(self.source))

    def test_source_replaced_with_same_size_and_mtime_is_rejected(self):
        worker, done = self.worker()
        info = os.stat(self.source)
        replacement = os.path.join(self.root, 'replacement.bin')
        self.write(replacement, b'changed!')
        os.utime(replacement, ns=(info.st_atime_ns, info.st_mtime_ns))
        os.replace(replacement, self.source)
        worker.run()
        self.assertEqual(done[0][:2], (0, 1))
        self.assertEqual(worker.results[0]['status'], '失败')
        self.assertFalse(os.path.exists(self.target))
        self.assertTrue(os.path.exists(self.source))

    def test_empty_snapshot_mapping_fails_closed_but_none_keeps_direct_api(self):
        strict, done = self.worker()
        strict.source_snapshots = {}
        strict.run()
        self.assertEqual(done[0][:2], (0, 1))
        legacy, legacy_done = self.worker(snapshots=False)
        legacy.run()
        self.assertEqual(legacy_done[0][:2], (1, 0))
        self.assertTrue(legacy.results[0]['target_snapshot'])

    def test_success_records_identity_before_commit_and_undo_restores_original(self):
        worker, done = self.worker()
        original = dict(worker.source_snapshots[self.source])
        worker.run()
        self.assertEqual(done[0][:2], (1, 0))
        self.assertEqual(worker.results[0]['source_snapshot'], original)
        expected = {key: value for key, value in original.items() if key != 'ctime_ns'}
        self.assertEqual(worker.results[0]['target_snapshot'], expected)
        window = self.finish_window(worker, done)
        self.undo(window)
        self.assertEqual(window.rename_history, [])
        self.assertTrue(os.path.isfile(self.source))
        self.assertFalse(os.path.exists(self.target))

    def test_undo_refuses_replacement_and_keeps_failed_history(self):
        worker, done = self.worker()
        worker.run()
        window = self.finish_window(worker, done)
        before = os.stat(self.target)
        replacement = os.path.join(self.root, 'replacement.bin')
        self.write(replacement, b'changed!')
        os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.replace(replacement, self.target)
        self.undo(window)
        self.assertFalse(os.path.exists(self.source))
        self.assertEqual(window.rename_history, [(self.source, self.target)])
        self.assertEqual(window.last_operation_results[0]['status'], '失败')
        with open(self.target, 'rb') as output:
            self.assertEqual(output.read(), b'changed!')

    def test_post_commit_replacement_is_never_adopted_as_undo_identity(self):
        worker, done = self.worker()
        original_rename = os.rename
        original_id = worker.source_snapshots[self.source]['ino']
        def replace_after_commit(source, target):
            original_rename(source, target)
            info = os.stat(target)
            replacement = os.path.join(self.root, 'after-commit.tmp')
            self.write(replacement, b'changed!')
            os.utime(replacement, ns=(info.st_atime_ns, info.st_mtime_ns))
            os.replace(replacement, target)
        with patch('rename.os.rename', side_effect=replace_after_commit):
            worker.run()
        self.assertEqual(worker.results[0]['target_snapshot']['ino'], original_id)
        self.assertNotEqual(original_id, os.stat(self.target).st_ino)
        window = self.finish_window(worker, done)
        self.undo(window)
        self.assertFalse(os.path.exists(self.source))
        self.assertEqual(window.rename_history, [(self.source, self.target)])

    def test_undo_preserves_a_new_file_occupying_the_original_name(self):
        worker, done = self.worker()
        worker.run()
        window = self.finish_window(worker, done)
        self.write(self.source, b'new user file')
        self.undo(window)
        self.assertEqual(window.last_operation_results[0]['status'], '失败')
        self.assertTrue(os.path.exists(self.target))
        with open(self.source, 'rb') as output:
            self.assertEqual(output.read(), b'new user file')

    def test_reservation_failure_reports_every_file_once_and_emits_completion(self):
        other = os.path.join(self.root, 'other.txt')
        self.write(other, b'other')
        worker, done = self.worker([(self.source, self.target), (other, other + '.new')])
        with patch('task_guard.reserve_paths', side_effect=PermissionError('failed to resolve volume')):
            worker.run()
        self.assertEqual(done[0][:2], (0, 2))
        self.assertEqual(len(worker.results), 2)
        self.assertTrue(all(row['status'] == '失败' for row in worker.results))

    def test_cancelled_worker_reports_every_unprocessed_file_with_original_snapshot(self):
        worker, done = self.worker()
        worker.cancel()
        worker.run()
        self.assertEqual(done[0][:2], (0, 0))
        self.assertEqual(worker.results[0]['status'], '未处理')
        self.assertEqual(worker.results[0]['source_snapshot'], worker.source_snapshots[self.source])

    def test_history_failure_cannot_duplicate_success_or_lose_terminal_signal(self):
        worker, done = self.worker()
        with patch('rename.record_operation', side_effect=OSError('history disk full')):
            worker.run()
        self.assertEqual(done[0][:2], (1, 0))
        self.assertEqual(len(done), 1)
        self.assertEqual(len(worker.results), 1)
        self.assertIn('history disk full', worker.history_error)

    def test_undo_conflict_preserves_history_and_persists_failure_records(self):
        worker, done = self.worker()
        worker.run()
        window = self.finish_window(worker, done)
        with reserve_paths(read_paths=[self.root], operation='other reader'):
            self.undo(window)
        self.assertEqual(window.rename_history, [(self.source, self.target)])
        self.assertEqual(window.last_operation_results[0]['status'], '失败')
        self.assertIn('other reader', window.last_operation_results[0]['reason'])

    def test_closed_during_preview_never_stages_new_operation(self):
        self.window = RenameWindow()
        self.window.rename_files = [(self.source, 8, os.path.getmtime(self.source))]
        self.window.pattern_edit.setText('{name}_new{ext}')
        def close_in_dialog():
            self.window._closing = True
            return QDialog.DialogCode.Accepted
        with patch('rename.RenamePreviewDialog') as dialog:
            dialog.return_value.exec.side_effect = close_in_dialog
            self.window._open_preview()
        self.assertEqual(self.window.rename_pending, [])

    def test_closed_during_undo_confirmation_never_renames(self):
        worker, done = self.worker()
        worker.run()
        window = self.finish_window(worker, done)
        def close_in_dialog(*args, **kwargs):
            window._closing = True
            return QMessageBox.StandardButton.Yes
        with patch.object(QMessageBox, 'question', side_effect=close_in_dialog):
            window._undo_rename()
        self.assertTrue(os.path.exists(self.target))
        self.assertFalse(os.path.exists(self.source))

    def test_history_retry_without_snapshot_is_rejected(self):
        self.window = RenameWindow()
        with patch.object(QMessageBox, 'warning'), patch.object(self.window, '_start_rename') as start:
            self.window._retry_rename_results([dict(path=self.source, target=self.target, status='失败')])
        start.assert_not_called()

    def test_history_retry_retains_original_identity_and_failed_subset(self):
        self.window = RenameWindow()
        snapshot = snapshot_file(self.source)
        failed = dict(path=self.source, target=self.target, status='失败', source_snapshot=snapshot)
        with patch.object(self.window, '_start_rename') as start:
            self.window._retry_rename_results([failed, dict(failed, status='成功')])
        start.assert_called_once()
        self.assertEqual(self.window.rename_pending, [(self.source, self.target)])
        self.assertEqual(self.window._next_source_snapshots, {self.source: snapshot})

    def test_cancel_during_target_check_does_not_commit_rename(self):
        worker, done = self.worker()
        original_exists = os.path.exists
        def cancel_in_check(path):
            if path == self.target:
                worker.cancel()
            return original_exists(path)
        with patch('rename.os.path.exists', side_effect=cancel_in_check):
            worker.run()
        self.assertEqual(done[0][:2], (0, 0))
        self.assertEqual(worker.results[0]['status'], '未处理')
        self.assertTrue(os.path.isfile(self.source))
        self.assertFalse(os.path.exists(self.target))

    def test_friendly_file_info_labels_keep_original_template_syntax(self):
        self.window = RenameWindow()
        self.assertEqual(self.window.dir_btn.text(), '选择文件夹')
        self.assertEqual(self.window.help_btn.text(), '规则示例')
        self.window.pattern_edit.clear()
        self.window.btn_parent.click()
        self.assertEqual(self.window.pattern_edit.text(), '{parent}')
        self.window.pattern_edit.clear()
        camera = self.window.exif_menu.actions()[0].menu()
        self.assertEqual(camera.actions()[0].text(), '相机品牌')
        camera.actions()[0].trigger()
        self.assertEqual(self.window.pattern_edit.text(), '{exif:Make}')
        self.window.pattern_edit.clear()
        duration = self.window.video_menu.actions()[0].menu()
        self.assertEqual(duration.title(), '视频时长')
        duration.actions()[0].trigger()
        self.assertEqual(self.window.pattern_edit.text(), '{video:Duration}')

    def test_rule_examples_explain_extension_sequence_and_preview(self):
        self.window = RenameWindow()
        with patch.object(QMessageBox, 'information') as info:
            self.window._show_help()
        title, message = info.call_args.args[1:3]
        self.assertEqual(title, '重命名规则与示例')
        self.assertIn('旅行_{idx}{ext}', message)
        self.assertIn('{num:1,1,4}', message)
        self.assertIn('建议保留在规则末尾', message)
        self.assertIn('确认后再点击「执行重命名」', message)


if __name__ == '__main__':
    unittest.main()
