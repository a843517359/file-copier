"""Real SQLite persistence, safe failures, paging, and history UI actions."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtWidgets import QApplication

from history_window import HistoryWindow
from operation_history import HistoryStore, record_operation


class OperationHistoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.runtime_root = Path(os.path.abspath(__file__)).parent.parent / '.qa_runtime' / 'history-tests'
        cls.runtime_root.mkdir(parents=True, exist_ok=True)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=str(self.runtime_root))
        self.root = Path(self.temp.name)
        self.environment = patch.dict(os.environ, {'FILE_COPY_TOOL_DATA_DIR': str(self.root)})
        self.environment.start()

    def tearDown(self):
        self.environment.stop()
        self.temp.cleanup()

    @staticmethod
    def records():
        return [
            {'path': 'C:/资料/ok.txt', 'target': 'D:/备份/ok.txt', 'status': '成功',
             'reason': '', 'size': 17, 'entry': ('C:/资料/ok.txt', 17, 'C:/资料')},
            {'path': 'C:/资料/fail.txt', 'target': 'D:/备份/fail.txt', 'status': '失败',
             'reason': '目标磁盘空间不足', 'size': 23},
        ]

    def test_reopen_preserves_every_record_and_metadata(self):
        task_id = record_operation('文件拷贝', self.records(), source_dirs=['C:/资料'],
                                   target_dir='D:/备份', started_at=1700000000,
                                   options={'conflict': 'skip', 'enabled': True})
        task = HistoryStore().get_task(task_id)
        self.assertEqual(task['kind'], '文件拷贝')
        self.assertEqual(task['source_dirs'], ['C:/资料'])
        self.assertEqual(task['target_dir'], 'D:/备份')
        self.assertEqual(task['records'][0]['entry'], ['C:/资料/ok.txt', 17, 'C:/资料'])
        self.assertEqual(task['options'], {'conflict': 'skip', 'enabled': True})
        self.assertEqual(task['records'][1]['reason'], '目标磁盘空间不足')
        self.assertEqual(task['started_at'], '2023-11-14T22:13:20.000+00:00')
        self.assertEqual(task['state'], '部分完成')
        self.assertTrue(task['records_loaded'])
        self.assertEqual(task['total_records'], 2)
        listing = HistoryStore().list_tasks()
        self.assertEqual(listing[0]['records'], [])
        self.assertFalse(listing[0]['records_loaded'])

    def test_cancelled_state_preserves_success_and_unprocessed(self):
        records = self.records()
        records[1]['status'] = '未处理'
        task_id = record_operation('目录补齐', records, cancelled=True)
        task = HistoryStore().get_task(task_id)
        self.assertTrue(task['cancelled'])
        self.assertEqual(task['state'], '已取消')
        self.assertEqual(task['counts'], {'成功': 1, '未处理': 1})
        self.assertIn('成功 1', task['summary'])

    def test_retry_appends_child_and_cannot_mutate_original_snapshot(self):
        parent_id = record_operation('移动', self.records())
        store = HistoryStore()
        before = store.get_task(parent_id)
        retry_record = dict(before['records'][1], status='成功', reason='')
        child_id = record_operation('移动', [retry_record], parent_id=parent_id,
                                    started_at='2026-10-17T08:00:00+08:00')
        self.assertNotEqual(child_id, parent_id)
        self.assertEqual(store.get_task(child_id)['parent_id'], parent_id)
        self.assertEqual(store.get_task(child_id)['state'], '已完成')
        self.assertEqual(store.get_task(child_id)['started_at'], '2026-10-17T00:00:00.000+00:00')
        self.assertEqual(store.get_task(parent_id), before)
        before['records'][0]['status'] = '失败'
        self.assertEqual(store.get_task(parent_id)['records'][0]['status'], '成功')
        self.assertEqual(store.count_tasks(), 2)

    def test_bad_record_is_visible_as_recording_issue_but_good_records_survive(self):
        with self.assertLogs('FileCopyTool', level='WARNING'):
            task_id = record_operation('删除', [self.records()[0], object(),
                                              {'path': {'invalid': 'path'}}, {'size': float('nan')}])
        task = HistoryStore().get_task(task_id)
        self.assertEqual(task['invalid_records'], 3)
        self.assertEqual(task['total_records'], 1)
        self.assertIn('无法记录 3 项', task['summary'])
        self.assertEqual(task['state'], '部分完成')

    def test_write_failure_is_logged_and_never_raises_into_file_operations(self):
        with patch('operation_history.HistoryStore', side_effect=PermissionError('read only')):
            with self.assertLogs('FileCopyTool', level='ERROR'):
                self.assertIsNone(record_operation('文件拷贝', self.records()))

    def test_corrupt_database_is_not_deleted_or_replaced(self):
        path = self.root / 'operation_history.sqlite3'
        payload = b'not a SQLite file, preserve for diagnostics'
        path.write_bytes(payload)
        with self.assertLogs('FileCopyTool', level='ERROR'):
            self.assertIsNone(record_operation('文件拷贝', self.records()))
        self.assertEqual(path.read_bytes(), payload)
        with self.assertLogs('FileCopyTool', level='ERROR'):
            window = HistoryWindow()
        try:
            self.assertIn('无法读取', window.error_label.text())
            self.assertFalse(window.error_label.isHidden())
            self.assertEqual(path.read_bytes(), payload)
        finally:
            window.close()

    def test_invalid_parent_rolls_back_instead_of_losing_link(self):
        with self.assertLogs('FileCopyTool', level='ERROR'):
            task_id = record_operation('移动', self.records(), parent_id='missing-parent')
        self.assertIsNone(task_id)
        self.assertEqual(HistoryStore().count_tasks(), 0)

    def test_filters_apply_before_pagination_and_treat_search_literals(self):
        store = HistoryStore()
        task_id = store.add_task('文件拷贝', [
            {'path': 'C:/file_%03d.txt' % n, 'target': '', 'status': '失败' if n == 204 else '成功',
             'reason': '目标被占用' if n == 204 else ''} for n in range(205)
        ], target_dir='D:/100%_done', source_dirs=['C:\\资料\\my_folder'])
        self.assertEqual(store.count_tasks(query='100%_done'), 1)
        self.assertEqual(store.count_tasks(query='100ZZdone'), 0)
        self.assertEqual(store.count_tasks(query='C:\\资料\\my_folder'), 1)
        self.assertEqual(store.count_records(task_id), 205)
        self.assertEqual(len(store.list_records(task_id)), 200)
        self.assertEqual(len(store.list_records(task_id, offset=200)), 5)
        failures = store.list_records(task_id, status='失败', query='被占用')
        self.assertEqual(len(failures), 1)
        self.assertIn('204', failures[0]['path'])
        self.assertEqual(len(store.all_records(task_id)), 205)
        self.assertEqual(store.get_task('missing'), None)

    def test_ui_retry_emits_only_failures_and_linkable_immutable_original(self):
        task_id = record_operation('文件拷贝', self.records())
        window = HistoryWindow()
        received = []
        try:
            window.open_task(task_id)
            self.assertFalse(window.retry_button.isEnabled())
            window.set_retry_handler(lambda task, failed: received.append((task, failed)))
            self.assertTrue(window.retry_button.isEnabled())
            window.retry_button.click()
            self.assertEqual(len(received), 1)
            self.assertEqual(received[0][0]['id'], task_id)
            self.assertEqual(received[0][0]['total_records'], 2)
            self.assertEqual(len(received[0][1]), 1)
            self.assertEqual(received[0][1][0]['status'], '失败')
            self.assertEqual(HistoryStore().count_tasks(), 1)
            self.assertIn('原记录保持不变', window.retry_hint.text())
            window.set_retry_handler(None)
            self.assertFalse(window.retry_button.isEnabled())
        finally:
            window.close()

    def test_ui_paged_details_filters_and_full_copy_include_nonvisible_rows(self):
        records = [{'path': 'C:/src/%03d.txt' % n, 'target': 'D:/out/%03d.txt' % n,
                    'status': '失败' if n == 201 else '成功', 'reason': 'locked' if n == 201 else ''}
                   for n in range(205)]
        task_id = record_operation('目录补齐', records)
        window = HistoryWindow()
        try:
            window.open_task(task_id)
            self.assertEqual(window.record_table.rowCount(), 200)
            self.assertIn('每页最多 200', window.record_page_label.text())
            window.record_next.click()
            self.assertEqual(window.record_table.rowCount(), 5)
            window.record_status.setCurrentText('失败')
            self.assertEqual(window.record_table.rowCount(), 1)
            self.assertEqual(window.visible_records[0]['path'], 'C:/src/201.txt')
            window._copy_records()
            text = self.app.clipboard().text()
            self.assertIn('C:/src/000.txt', text)
            self.assertIn('C:/src/204.txt', text)
            self.assertIn('C:/src/201.txt', text)
            self.assertEqual(sum('\tC:/src/' in line for line in text.splitlines()), 205)
        finally:
            window.close()

    def test_visible_window_refreshes_new_task_without_changing_old_record(self):
        first_id = record_operation('删除', self.records(), cancelled=True)
        before = HistoryStore().get_task(first_id)
        window = HistoryWindow()
        try:
            window.show()
            self.app.processEvents()
            second_id = record_operation('移动', [self.records()[0]])
            window._refresh_if_changed()
            self.assertEqual({row['id'] for row in window.tasks}, {first_id, second_id})
            self.assertEqual(HistoryStore().get_task(first_id), before)
        finally:
            window.close()

    def test_open_directory_uses_saved_full_path_and_reports_missing(self):
        source = self.root / 'source'
        source.mkdir()
        task_id = record_operation('文件拷贝', [{'path': str(source / 'file.txt'),
                                              'target': str(self.root / 'missing' / 'file.txt'),
                                              'status': '失败'}])
        window = HistoryWindow()
        try:
            window.open_task(task_id)
            window.record_table.selectRow(0)
            with patch('history_window.QDesktopServices.openUrl', return_value=True) as open_url:
                window._open_directory(False)
                self.assertEqual(open_url.call_args[0][0].toLocalFile(), str(source).replace('\\', '/'))
            window._open_directory(True)
            self.assertIn('找不到', window.record_page_label.text())
        finally:
            window.close()

    def test_friendly_operation_labels_keep_stored_filter_and_retry_keys(self):
        copy_id = record_operation('文件拷贝', self.records(), target_dir='D:/backup')
        record_operation('目录补齐', self.records(), target_dir='D:/fill')
        window = HistoryWindow()
        received = []
        try:
            window.kind_combo.setCurrentText('复制文件')
            self.assertEqual(window.kind_combo.currentData(), '文件拷贝')
            self.assertEqual([task['id'] for task in window.tasks], [copy_id])
            self.assertTrue(window.task_table.item(0, 1).text().startswith('复制文件'))
            window.open_task(copy_id)
            self.assertTrue(window.detail_title.text().startswith('复制文件'))
            self.assertEqual(window._current_task['kind'], '文件拷贝')
            window._copy_records()
            self.assertTrue(self.app.clipboard().text().startswith('复制文件'))
            window.set_retry_handler(lambda task, rows: received.append((task, rows)))
            with patch.object(window._store, 'get_task', wraps=window._store.get_task) as load_task, \
                    patch.object(window._store, 'all_records', wraps=window._store.all_records) as load_rows:
                window.retry_button.click()
                load_task.assert_called_with(copy_id, include_records=False)
                load_rows.assert_called_with(copy_id, status='失败')
            self.assertEqual(received[0][0]['kind'], '文件拷贝')
            self.assertEqual([row['status'] for row in received[0][1]], ['失败'])
            self.assertEqual(HistoryStore().get_task(copy_id)['kind'], '文件拷贝')
        finally:
            window.close()

    def test_retry_and_copy_wording_explain_full_record_scope(self):
        from PyQt6.QtWidgets import QPushButton
        task_id = record_operation('目录补齐', self.records())
        window = HistoryWindow()
        try:
            window.open_task(task_id)
            window.set_retry_handler(lambda *_: None)
            self.assertEqual(window.retry_button.text(), '重试失败文件')
            self.assertIn('其他页', window.retry_button.toolTip())
            self.assertIn('未处理的文件不会重试', window.retry_hint.text())
            buttons = {button.text(): button for button in window.findChildren(QPushButton)}
            copy = buttons['复制全部结果文字']
            self.assertIn('不会复制文件本身', copy.toolTip())
            self.assertIn('其他页', copy.toolTip())
            self.assertIn('筛选隐藏', copy.toolTip())
        finally:
            window.close()


if __name__ == '__main__':
    unittest.main()
