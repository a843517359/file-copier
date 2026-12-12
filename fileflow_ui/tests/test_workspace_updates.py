"""Exercise the copy list, scope controls, finish cards and the live task center."""
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PyQt6.QtCore import Qt, QTimer, QThread
from PyQt6.QtWidgets import QApplication, QDialog
from PyQt6.QtTest import QTest
from main import FileCopierWindow, CopyThread, HashThread
from diff import DiffCompareThread, DiffWindow, STATUS_ONLY_IN_A, STATUS_ONLY_IN_B
from operation_results import OperationResultsDialog, completion_text
from task_center import _recent


class WorkspaceUpdates(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.root = Path(sandbox.name)
        self.album = self.root / 'album'
        self.dest = self.root / 'backup'
        self.album.mkdir()
        self.dest.mkdir()
        env = patch.dict(os.environ, FILE_COPY_TOOL_DATA_DIR=str(self.root / 'data'),
                         FILE_COPY_TOOL_SETTINGS_PATH=str(self.root / 'temporary.ini'))
        env.start()
        self.addCleanup(env.stop)
        _recent.clear()
        self.addCleanup(_recent.clear)
        self.window = FileCopierWindow()
        self.addCleanup(self.window.close)

    def files(self):
        data = []
        for name in ('Camera.NEF', 'Movie.mov', 'a.jpg', 'a.xmp'):
            path = self.album / name
            path.write_bytes(b'test photo')
            data.append((str(path), 10, str(self.album)))
        return data

    def wait(self, predicate):
        timeout = time.monotonic() + 6
        while not predicate():
            self.app.processEvents()
            time.sleep(.002)
            self.assertLess(time.monotonic(), timeout)

    def test_copy_ui_transition_has_no_per_row_filter_work(self):
        w = self.window
        w._on_scan_finished([(str(self.album / f'{i}.jpg'), i, str(self.album))
                             for i in range(20000)])
        with patch.object(w, '_filter_view', wraps=w._filter_view) as refresh:
            w._set_copy_ui_state(True)
            self.assertFalse(w.copy_btn.isEnabled())
            w.table.item(0, 0).setCheckState(Qt.CheckState.Unchecked)
            self.assertIn(0, w._get_current_checked())
            w._set_copy_ui_state(False)
            self.assertLessEqual(refresh.call_count, 1)
        self.assertEqual(w.table.rowCount(), 20000)
        self.assertEqual(w.table.item(15841, 1).text(), '15841.jpg')
        self.assertTrue(w.copy_btn.isEnabled())

    def test_copy_checkboxes_and_replace_append_keep_only_selected(self):
        w = self.window
        w._on_scan_finished(self.files())
        w.show()
        self.app.processEvents()
        idx = w.table.model().index(0, 0)
        w.table.setCurrentIndex(idx)
        QTest.keyClick(w.table, Qt.Key.Key_Space)
        self.assertNotIn(0, w._get_current_checked())
        w.type_filter_combo.setCurrentIndex(1)
        self.assertIn('隐藏', w.filter_summary_label.text())
        w.filter_only_btn.click()
        self.assertEqual(w._get_current_checked(), {0, 2})
        self.assertIn('2', w.copy_btn.text())
        w.type_filter_combo.setCurrentIndex(2)
        w.filter_select_btn.click()
        self.assertEqual(w._get_current_checked(), {0, 1, 2})
        w.filter_exclude_btn.click()
        self.assertEqual(w._get_current_checked(), {0, 2})
        self.assertEqual(len(w._get_files_for_copy()), 2)

    def test_fill_selection_never_silently_expands_to_entire_folder(self):
        view = DiffWindow()
        self.addCleanup(view.close)
        view.diff_entries = [
            DiffCompareThread._entry('a.jpg', path_a='a.jpg', size_a=1, status=STATUS_ONLY_IN_A),
            DiffCompareThread._entry('b.jpg', path_a='b.jpg', size_a=2, status=STATUS_ONLY_IN_A),
            DiffCompareThread._entry('c.jpg', path_b='c.jpg', size_b=3, status=STATUS_ONLY_IN_B)]
        view._results_valid = True
        view._set_action_enabled(True)
        view._apply_filters()
        self.assertEqual(view._fill_candidate_indexes('A'), [0, 1])
        with patch.object(view, '_populate_table', wraps=view._populate_table) as rebuild:
            view.table.item(1, 0).setCheckState(Qt.CheckState.Checked)
            self.assertEqual(view.fill_scope_combo.currentIndex(), 1)
            self.assertEqual(view._fill_candidate_indexes('A'), [1])
            self.assertEqual(view._fill_candidate_indexes('B'), [])
            view.table.item(1, 0).setCheckState(Qt.CheckState.Unchecked)
            self.assertFalse(view._fill_candidate_indexes('A'))
            self.assertFalse(view.fill_a_to_b_btn.isEnabled())
            rebuild.assert_not_called()
        view.fill_scope_combo.setCurrentIndex(0)
        self.assertEqual(view._fill_candidate_indexes('B'), [2])
        view.name_filter_edit.setText('a.jpg')
        view.select_all_btn.click()
        view.name_filter_edit.setText('c.jpg')
        view.select_only_btn.click()
        self.assertEqual(view._get_checked_indices(), [2])

    def test_cancellable_preflight_does_not_block_timer_or_begin_transfer(self):
        w = self.window
        w._on_scan_finished(self.files())
        w._set_dest_dir(str(self.dest))
        observed = []
        def slow(*args, cancelled):
            observed.append(QThread.currentThread() is not self.app.thread())
            deadline = time.monotonic() + 2
            while not cancelled() and time.monotonic() < deadline:
                time.sleep(.002)
            return 'cancelled' if cancelled() else 'timeout'
        def stop_review():
            observed.append(bool(w.prepare_thread))
            w.prepare_thread.cancel()
        with patch.object(w, '_validate_copy_plan', side_effect=slow), \
                patch('main.CopyPlanDialog.exec') as review, patch('copy_preflight.QMessageBox.critical'):
            QTimer.singleShot(75, stop_review)
            w._start_copy()
        self.assertEqual(observed, [True, True])
        self.assertIsNone(w.copy_thread)
        self.assertIsNone(w.prepare_thread)
        self.assertFalse(list(self.dest.iterdir()))
        review.assert_not_called()

    def test_real_parallel_tasks_independent_pause_cancel_and_stale_button(self):
        first = self.window
        second = FileCopierWindow()
        self.addCleanup(second.close)
        files = self.files()
        release = threading.Event()
        self.addCleanup(release.set)
        original = CopyThread._run_reserved
        def held(worker):
            release.wait(4)
            return original(worker)
        with patch.object(CopyThread, '_run_reserved', held), \
                patch('main.CopyPlanDialog.exec', return_value=QDialog.DialogCode.Accepted):
            for i, w in enumerate((first, second)):
                w._on_scan_finished(files)
                (self.dest / str(i)).mkdir()
                w._set_dest_dir(str(self.dest / str(i)))
                w._start_copy()
            first.tasks_btn.click()
            center = first.task_center
            center.refresh()
            self.assertEqual(len(center.rows), 2)
            a = center.rows[id(first.copy_thread)]
            b = center.rows[id(second.copy_thread)]
            a.pause.click()
            self.assertTrue(first.copy_thread.is_paused())
            self.assertFalse(second.copy_thread.is_paused())
            a.view.click()
            self.assertIs(first.workspace_stack.currentWidget(), first.copy_workspace)
            first.tasks_btn.click()
            a.cancel.click()
            self.assertTrue(first.copy_thread.cancelled)
            self.assertFalse(second.copy_thread.cancelled)
            release.set()
            self.wait(lambda: not first.copy_thread and not second.copy_thread)
            center.refresh()
            a.stop()
            self.assertEqual(center.rows, {})
            self.assertIsNone(b.current()[0])
            self.assertIn('已取消', first.result_summary_label.text())
            self.assertFalse(first.remaining_btn.isHidden())
            self.assertFalse(second.open_dest_btn.isHidden())
            self.assertEqual(len(list((self.dest / '1').rglob('*.*'))), 4)
            self.assertEqual(len(_recent), 2)

    def test_cancelled_hash_never_becomes_a_verified_empty_result(self):
        w = self.window
        w._on_scan_finished(self.files())
        w.hash_thread = HashThread([], '')
        w.hash_thread.finished.connect(w._on_hash_finished)
        w.hash_thread.cancel()
        w.hash_thread.finished.emit(set(), [])
        w._poll_cancelled_background()
        self.assertFalse(w._dedup_verified)
        self.assertIn('已取消', w.dup_summary_label.text())
        self.assertTrue(w.cancel_btn.isHidden())
        self.assertIsNone(w.hash_thread)

    def test_metrics_and_folder_shortcut(self):
        rows = [dict(status=status, size=1024, path=str(self.album / f'{i}.jpg'),
                     target=str(self.dest / f'{i}.jpg'))
                for i, status in enumerate(['成功', '失败', '未处理', '跳过', '未能验证'])]
        report = OperationResultsDialog('结果', rows, destination=str(self.dest))
        self.addCleanup(report.close)
        self.assertIn('1.0 KB', report.metrics['成功'].text())
        self.assertIn('部分完成', completion_text(rows))
        for status in report.metrics:
            report.metrics[status].click()
            self.assertEqual([r['status'] for r in report.visible_records], [status])
        report.filter_combo.setCurrentIndex(0)
        self.assertEqual(len(report.visible_records), 5)
        self.window._last_copy_dest = str(self.dest)
        self.window._last_copy_report = rows
        self.window._display_copy_summary()
        with patch('operation_results.QDesktopServices.openUrl', return_value=True) as launch:
            self.window.open_dest_btn.click()
        self.assertEqual(Path(launch.call_args.args[0].toLocalFile()), self.dest)
