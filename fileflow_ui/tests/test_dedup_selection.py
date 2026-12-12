"""Selections and cleanup plans across confirmed and suspected duplicates."""
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtWidgets import QApplication, QPushButton
from dedup import MultiDirDedupWindow, MultiDirHashThread, MoveThread
from file_identity import snapshot_file


class DuplicateSelectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.a, self.b, self.c = [str(root / name) for name in ('A', 'B', 'C')]
        self.window = window = MultiDirDedupWindow()
        self.addCleanup(window.close)
        with patch('dedup.remember_directory'):
            for folder in (self.a, self.b, self.c):
                Path(folder).mkdir()
                window._add_source_path(folder)
        # A/A/B and B/C are verified groups. A/C is only a size match.
        members = [(self.a, b'aaa'), (self.a, b'aaa'), (self.b, b'aaa'),
                   (self.b, b'bbbb'), (self.c, b'bbbb'),
                   (self.a, b'12345'), (self.c, b'54321')]
        self.rows = []
        for i, (folder, data) in enumerate(members):
            path = Path(folder) / f'{i}.bin'
            path.write_bytes(data)
            self.rows.append((str(path), len(data), folder))
        window.scan_results = list(self.rows)
        window._scan_snapshots = {row[0]: snapshot_file(row[0]) for row in self.rows}
        worker = MultiDirHashThread(self.rows, mode=1, size_only_threshold_bytes=4,
                                    file_snapshots=window._scan_snapshots)
        groups = []
        worker.finished.connect(groups.extend)
        worker.run()
        self.assertEqual(len(groups), 3)
        window._on_hash_finished(groups)
        self.boxes = dict(window._checkboxes)

    def assert_selection(self, *indices):
        self.assertEqual(self.window._get_selected_files(), [self.rows[i] for i in indices])

    def test_preferred_source_keeps_all_its_files_and_excludes_groups_without_it(self):
        window = self.window
        window.select_all_btn.click()
        self.boxes[6].setChecked(True)
        preferred = next(button for button in window.dir_actions_widget.findChildren(QPushButton)
                         if button.text() == 'A' and '保留此文件夹' in button.toolTip())
        preferred.click()
        self.assert_selection(2)
        self.assertIn('1 组没有来自所选文件夹', window.status_bar.currentMessage())
        self.assertIn('1 组疑似重复', window.status_bar.currentMessage())
        self.assertEqual(len(window._cleanup_plan(window._get_selected_files(), False, None)), 1)
        window._keep_only_from(self.b)
        self.assert_selection(0, 1, 4)
        window._keep_only_from(self.c)
        self.assert_selection(3)

    def test_suspected_group_has_no_shortcuts_and_is_skipped_by_bulk_selection(self):
        window = self.window
        self.assertIn('已确认重复 2 组', window.summary_label.text())
        self.assertIn('疑似重复 1 组', window.summary_label.text())
        group = window.dup_groups[-1]
        widget = window._group_widgets[id(group)]
        self.assertIn('疑似重复', widget._title_label.text())
        self.assertFalse(any(button.text().startswith('保留') for button in widget.findChildren(QPushButton)))
        self.boxes[5].setChecked(True)
        window.keep_first_all_btn.click()
        self.assert_selection(1, 2, 4)
        window.keep_last_all_btn.click()
        self.assert_selection(0, 1, 3)
        window.invert_select_btn.click()
        self.assert_selection(2, 4)
        window.select_all_btn.click()
        self.assert_selection(0, 1, 2, 3, 4)
        self.boxes[6].setChecked(True)
        window.deselect_all_btn.click()
        self.assert_selection()

    def test_manual_suspect_selection_alerts_in_both_reviews(self):
        window = self.window
        self.boxes[6].click()
        self.assert_selection(6)
        self.assertIn('1 个待核对', window.selection_label.text())
        window.move_dest_edit.setText(self.b)
        with patch.object(window, '_confirm_file_operation', return_value=False) as review:
            window._start_delete()
            window._start_move()
        self.assertEqual(review.call_count, 2)
        for call in review.call_args_list:
            self.assertIn('1 个文件仅大小相同', call.args[1])
            self.assertIn('核对完整内容', call.args[1])

    def test_mixed_move_leaves_different_files_and_moves_confirmed_copies(self):
        window = self.window
        window._keep_only_from(self.a)
        self.boxes[6].click()
        files = window._get_selected_files()
        self.assert_selection(2, 6)
        target = Path(self.a).parent / 'moved'
        worker = MoveThread(files, str(target))
        worker.source_snapshots = window._scan_snapshots
        worker.retained_candidates = window._cleanup_plan(files, False, None)
        with patch('dedup.record_operation', return_value='test-history'):
            worker.run()
        self.assertEqual([row['status'] for row in worker.results], ['成功', '跳过'])
        self.assertEqual((target / 'B' / '2.bin').read_bytes(), b'aaa')
        self.assertEqual(Path(self.rows[6][0]).read_bytes(), b'54321')
        self.assertEqual(Path(self.rows[5][0]).read_bytes(), b'12345')
        self.assertFalse((target / 'C').exists())
        window._adopt_operation_report('移动', worker)
        self.assert_selection()
        self.assertIn('已保留', window._row_widgets[6]._meaning_label.text())

    def test_reconciling_a_batch_clears_mismatches_but_keeps_failed_selection(self):
        window = self.window
        for row in (0, 2, 4, 6):
            self.boxes[row].click()
        records = [dict(path=self.rows[i][0], status=status)
                   for i, status in [(0, '成功'), (2, '成功'), (4, '失败'), (6, '跳过')]]
        window._operation_busy = True
        with patch.object(window, '_update_selection_label', wraps=window._update_selection_label) as refresh:
            for result in records:
                window._on_operation_file_result(result['path'], '', result['status'], '')
            refresh.assert_not_called()
            window._adopt_operation_report('删除', SimpleNamespace(results=records))
            refresh.assert_called_once()
        self.assert_selection(4)
        self.assertNotIn(0, window._row_file_map)
        self.assertIn(6, window._row_file_map)
        self.assertIn('1 组重复', window.summary_label.text())
        self.assertIn('疑似重复 1 组', window.summary_label.text())
        window.select_all_btn.click()
        self.assert_selection(3, 4)


if __name__ == '__main__':
    unittest.main()
