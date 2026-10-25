"""Regressions covering actual copy attempts and the shared history boundary."""
import errno
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PyQt6.QtWidgets import QApplication, QMessageBox

from main import CopyThread, FileCopierWindow
from operation_history import HistoryStore, record_operation
from dedup import MoveThread
from rename import RenameThread


class FeatureIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.env = patch.dict(os.environ, {'FILE_COPY_TOOL_DATA_DIR': str(self.root / 'data')})
        self.env.start()
        self.windows = []

    def tearDown(self):
        for window in self.windows:
            window.close()
        self.env.stop()
        self.temp.cleanup()

    def window(self):
        window = FileCopierWindow()
        self.windows.append(window)
        return window

    def fixture(self):
        source, target = self.root / 'source', self.root / 'target'
        source.mkdir()
        target.mkdir()
        (source / 'good.txt').write_bytes(b'first-success')
        (source / 'retry.txt').write_bytes(b'retry-content')
        return source, target

    def wait_copy(self, window):
        deadline = time.monotonic() + 10
        while window.copy_thread is not None and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(.002)
        self.app.processEvents()
        self.assertIsNone(window.copy_thread)

    def test_drop_appends_once_and_invalidates_previous_scan(self):
        source, target = self.fixture()
        window = self.window()
        window._set_dest_dir(str(target))
        window.scan_results = [(str(source / 'good.txt'), 13, str(source))]
        window._populate_table(window.scan_results)
        window._drop_source_dirs([str(source), str(source), str(target)])
        self.assertEqual(window._get_source_dirs(), [str(source)])
        self.assertEqual(window.scan_results, [])
        self.assertEqual(window.table.rowCount(), 0)
        window.scan_thread = object()
        window._drop_source_dirs([str(target)])
        self.assertEqual(window._get_source_dirs(), [str(source)])
        window.scan_thread = None

    def test_target_drop_cancel_then_accept_and_clear_old_retry_targets(self):
        source, target = self.fixture()
        other = self.root / 'other'
        other.mkdir()
        window = self.window()
        window._set_dest_dir(str(target))
        window._history_retry_targets = {0: ('old-source', 'old-target', 1)}
        with patch('main.QMessageBox.question', return_value=QMessageBox.StandardButton.No):
            window._drop_dest_dir(str(other))
        self.assertEqual(window.dest_edit.text(), str(target))
        self.assertTrue(window._history_retry_targets)
        with patch('main.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes):
            window._drop_dest_dir(str(other))
        self.assertEqual(window.dest_edit.text(), str(other))
        self.assertEqual(window._history_retry_targets, {})

    def test_new_scan_clears_fixed_history_paths_and_disables_directory_drop(self):
        source, target = self.fixture()
        window = self.window()
        window._add_source_path(str(source))
        window._history_retry_targets = {0: ('old-source', 'old-target', 1)}
        window._start_scan()
        self.assertFalse(window.src_list.isEnabled())
        self.assertFalse(window.dest_edit.isEnabled())
        self.assertEqual(window._history_retry_targets, {})
        deadline = time.monotonic() + 5
        while window.scan_thread is not None and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(.002)
        self.assertTrue(window.src_list.isEnabled())
        self.assertEqual(len(window.scan_results), 2)

    def test_copy_retry_history_contains_only_current_attempt_and_preserves_success(self):
        source, target = self.fixture()
        window = self.window()
        window._add_source_path(str(source))
        window._set_dest_dir(str(target))
        window.scan_results = [(str(path), path.stat().st_size, str(source))
                               for path in sorted(source.iterdir())]
        window._populate_table(window.scan_results)
        commit = CopyThread._commit_without_overwrite

        def fail_one(temp, destination):
            if str(destination).endswith('retry.txt'):
                raise OSError(errno.ENOSPC, 'full')
            return commit(temp, destination)

        with patch.object(window, '_confirm_copy_plan', return_value=True):
            with patch.object(CopyThread, '_commit_without_overwrite', side_effect=fail_one):
                window._start_copy()
                self.wait_copy(window)
            original_id = window._last_copy_history_id
            original_task = HistoryStore().get_task(original_id)
            self.assertEqual(original_task['counts']['成功'], 1)
            self.assertEqual(original_task['counts']['失败'], 1)
            succeeded = target / 'source' / 'good.txt'
            old_mtime = succeeded.stat().st_mtime_ns
            window._retry_failed_copy()
            self.wait_copy(window)
        child = HistoryStore().get_task(window._last_copy_history_id)
        self.assertEqual(child['parent_id'], original_id)
        self.assertEqual(child['total_records'], 1)
        self.assertEqual(child['records'][0]['status'], '成功')
        self.assertEqual(succeeded.stat().st_mtime_ns, old_mtime)
        self.assertEqual((target / 'source' / 'retry.txt').read_bytes(), b'retry-content')
        self.assertEqual(HistoryStore().get_task(original_id)['counts']['失败'], 1)

    def test_historical_copy_uses_exact_target_and_records_link_after_reopen(self):
        source, target = self.fixture()
        path = source / 'retry.txt'
        explicit = target / 'different-layout' / 'kept-name.txt'
        record = dict(path=str(path), target=str(explicit), size=path.stat().st_size,
                      status='失败', reason='previous failure')
        parent_id = record_operation('文件拷贝', [record], source_dirs=[str(source)], target_dir=str(target))
        task = HistoryStore().get_task(parent_id)
        window = self.window()
        with patch.object(window, '_confirm_copy_plan', return_value=True):
            window._prepare_history_copy(task, task['records'])
            self.wait_copy(window)
        self.assertEqual(explicit.read_bytes(), path.read_bytes())
        self.assertFalse((target / 'source' / 'retry.txt').exists())
        child = HistoryStore().get_task(window._last_copy_history_id)
        self.assertEqual(child['parent_id'], parent_id)
        self.assertEqual(child['source_dirs'], [str(source)])
        self.assertEqual(child['records'][0]['target'], str(explicit))

    def test_worker_move_and_rename_save_results_before_finished_signal(self):
        source, target = self.fixture()
        old = source / 'good.txt'
        renamed = source / 'renamed.txt'
        rename = RenameThread([(str(old), str(renamed))])
        ids = []
        rename.finished.connect(lambda *_: ids.append(rename.history_id))
        rename.run()
        self.assertTrue(ids[0])
        self.assertEqual(HistoryStore().get_task(ids[0])['records'][0]['target'], str(renamed))
        move = MoveThread([(str(renamed), renamed.stat().st_size, str(source))], str(target))
        move.history_parent_id = ids[0]
        move.run()
        saved = HistoryStore().get_task(move.history_id)
        self.assertEqual(saved['parent_id'], ids[0])
        self.assertEqual(saved['kind'], '移动')
        self.assertEqual((target / 'source' / 'renamed.txt').read_bytes(), b'first-success')

    def test_history_retry_return_then_direct_target_change_removes_fixed_mapping(self):
        source, target = self.fixture()
        path = source / 'retry.txt'
        record = dict(path=str(path), target=str(target / 'old-layout' / 'retry.txt'),
                      size=path.stat().st_size, status='失败')
        window = self.window()
        task = dict(id='old', source_dirs=[str(source)], target_dir=str(target))
        with patch.object(window, '_confirm_copy_plan', return_value=False):
            window._prepare_history_copy(task, [record])
        self.assertTrue(window._history_retry_targets)
        replacement = self.root / 'new-target'
        window.dest_edit.setText(str(replacement))
        self.assertEqual(window._history_retry_targets, {})
        self.assertEqual(window._get_files_for_copy()[0][1], path.stat().st_size)

    def test_close_persists_completed_copy_even_when_gui_signal_is_still_queued(self):
        source, target = self.fixture()
        window = self.window()
        window._add_source_path(str(source))
        window._set_dest_dir(str(target))
        window.scan_results = [(str(path), path.stat().st_size, str(source)) for path in source.iterdir()]
        window._populate_table(window.scan_results)
        with patch.object(window, '_confirm_copy_plan', return_value=True):
            window._start_copy()
        self.assertTrue(window.copy_thread.wait(10000))
        self.assertIsNotNone(window.copy_thread)
        window.close()
        history = HistoryStore()
        self.assertEqual(len(history.list_tasks()), 1)
        self.assertEqual(history.list_tasks()[0]['counts']['成功'], 2)
        self.app.processEvents()
        self.assertEqual(len(history.list_tasks()), 1)

    def test_new_features_switch_inside_existing_sidebar_and_keep_copy_state(self):
        window = self.window()
        window.filter_edit.setText('keep this filter')
        window._open_fill_window()
        self.assertIs(window.workspace_stack.currentWidget(), window._diff_window)
        self.assertFalse(window._diff_window.isWindow())
        self.assertFalse(hasattr(window, 'fill_btn'))
        shared = window._diff_window
        window._open_diff_window()
        self.assertIs(window._diff_window, shared)
        window._open_history_window()
        self.assertIs(window.workspace_stack.currentWidget(), window._history_window)
        self.assertFalse(window._history_window.isWindow())
        window.copy_nav_btn.click()
        self.assertIs(window.workspace_stack.currentWidget(), window.copy_workspace)
        self.assertEqual(window.filter_edit.text(), 'keep this filter')

    def test_prior_fill_history_uses_the_combined_workspace_for_retry(self):
        source, target = self.fixture()
        window = self.window()
        window._open_diff_window()
        merged = window._diff_window
        task = dict(id='original-fill', kind='目录补齐', source_dirs=[str(source)],
                    target_dir=str(target), options={})
        failed = dict(path=str(source / 'retry.txt'), target=str(target / 'retry.txt'),
                      relative_path='retry.txt', status='失败', size=13)
        with patch.object(merged, 'retry_history') as retry:
            window._retry_history_task(task, [failed])
        retry.assert_called_once_with(task, [failed])
        self.assertIs(window.workspace_stack.currentWidget(), merged)
        self.assertFalse(hasattr(window, '_fill_window'))


if __name__ == '__main__':
    unittest.main()
