"""Regression tests for incomplete backups, omitted scan entries and closed tools."""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QEvent
from PyQt6.QtWidgets import QApplication, QDialog
from copy_preflight import build_copy_plan
from dedup import MultiDirDedupWindow
from file_identity import snapshot_file
from main import CopyThread, FileCopierWindow, ScanThread
from operation_history import HistoryStore
from rename import RenameWindow


class AuditBackupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.source = root / 'camera'
        self.target = root / 'backup'
        self.source.mkdir()
        self.target.mkdir()
        env = patch.dict(os.environ, dict(FILE_COPY_TOOL_DATA_DIR=str(root / 'data'),
                                          FILE_COPY_TOOL_SETTINGS_PATH=str(root / 'settings.ini')))
        env.start()
        self.addCleanup(env.stop)

    def file(self, name='photo.raw', content=b'complete photo'):
        path = self.source / name
        path.write_bytes(content)
        return str(path), len(content), str(self.source)

    def window(self):
        window = FileCopierWindow()
        self.addCleanup(window.close)
        return window

    def wait_copy(self, window):
        end = time.monotonic() + 5
        while window.copy_thread and time.monotonic() < end:
            self.app.processEvents()
            time.sleep(.003)
        self.assertIsNone(window.copy_thread)

    def test_length_change_during_copy_never_replaces_existing_target(self):
        for new_size in (64 * 1024, 256 * 1024):
            with self.subTest(new_size=new_size):
                src, size, _ = self.file(content=b'x' * (192 * 1024))
                target = self.target / 'target'
                target.write_bytes(b'original')
                worker = CopyThread([(src, str(target), size)], str(self.target), False)
                worker.BUFFER_SIZE = 64 * 1024
                update = worker._add_bytes
                def change_on_first_block(count):
                    update(count)
                    if worker._bytes_written == worker.BUFFER_SIZE:
                        with open(src, 'r+b') as stream:
                            stream.truncate(new_size)
                with patch.object(worker, '_add_bytes', side_effect=change_on_first_block):
                    worker.run()
                self.assertEqual(worker.results[0]['status'], '失败')
                self.assertEqual(target.read_bytes(), b'original')
                self.assertEqual(list(self.target.glob('*.part')), [])

    def test_replacement_of_the_same_size_invalidates_scan_and_confirmed_copy(self):
        row = self.file()
        scan = ScanThread([str(self.source)], 0, 100)
        scan.run()
        plan = build_copy_plan([row], str(self.target), CopyThread.resolve_file_entry,
                               source_snapshots=scan.snapshots)
        self.assertFalse(plan['errors'])
        alternate = self.source / 'other.bin'
        alternate.write_bytes(b'y' * row[1])
        os.replace(alternate, row[0])
        worker = CopyThread([row], str(self.target), source_snapshots=plan['snapshots'])
        worker.run()
        self.assertEqual(worker.results[0]['status'], '失败')
        self.assertFalse(Path(worker.results[0]['target']).exists())
        second = build_copy_plan([row], str(self.target), CopyThread.resolve_file_entry,
                                 source_snapshots=scan.snapshots)
        self.assertTrue(second['errors'])

    def test_scandir_error_and_unreadable_file_reach_plan_results_and_history(self):
        good = self.file()
        bad = self.file('unavailable.bin')
        private = self.source / 'offline'
        private.mkdir()
        (private / 'other.jpg').write_bytes(b'x')
        scan = ScanThread([str(self.source)], 0, 100)
        rows = []
        scan.finished.connect(rows.extend)
        scandir = os.scandir
        def read_dir(path):
            if path == str(private):
                raise PermissionError(13, 'access denied', path)
            return scandir(path)
        def observe(path):
            if path == bad[0]:
                raise FileNotFoundError(path)
            return snapshot_file(path)
        with patch('main.os.scandir', side_effect=read_dir), patch('main.snapshot_file', side_effect=observe):
            scan.run()
        self.assertEqual(rows, [good])
        self.assertEqual({r['path'] for r in scan.failures}, {str(private), bad[0]})
        window = self.window()
        window._set_dest_dir(str(self.target))
        window.scan_thread = scan
        window._on_scan_finished(rows)
        self.assertIn('2 项未能扫描', window.result_label.text())
        self.assertFalse(window.scan_issues_btn.isHidden())
        def confirm(dialog):
            self.assertEqual(dialog.plan['scan_failure_count'], 2)
            return QDialog.DialogCode.Accepted
        with patch('main.CopyPlanDialog.exec', confirm):
            window._start_copy()
            self.wait_copy(window)
        self.assertIn('部分完成', window.result_summary_label.text())
        task = HistoryStore().get_task(window._last_copy_history_id)
        self.assertEqual(task['counts'], {'成功': 1, '未能验证': 2})
        self.assertEqual({r['path'] for r in task['records'] if r['status'] == '未能验证'},
                         {str(private), bad[0]})
        window._invalidate_source_scan()
        self.assertTrue(window.scan_issues_btn.isHidden())
        self.assertFalse(window._scan_snapshots)

    def test_history_can_be_saved_later_without_copying_or_duplicate_rows(self):
        row = self.file()
        window = self.window()
        window._on_scan_finished([row])
        window._set_dest_dir(str(self.target))
        with patch('main.CopyPlanDialog.exec', return_value=QDialog.DialogCode.Accepted), \
                patch('main.record_operation', return_value=None):
            window._start_copy()
            self.wait_copy(window)
        self.assertFalse(window._copy_history_saved)
        self.assertIn('历史未保存', window.result_summary_label.text())
        copied = self.target / self.source.name / Path(row[0]).name
        copied.write_bytes(b'edited after backup')
        window._retry_copy_histories()
        window._retry_copy_histories()
        self.assertEqual(copied.read_bytes(), b'edited after backup')
        self.assertTrue(window.retry_history_btn.isHidden())
        self.assertTrue(window._copy_history_saved)
        self.assertEqual(HistoryStore().count_tasks(), 1)
        self.assertEqual(HistoryStore().get_task(window._last_copy_history_id)['counts'], {'成功': 1})

    def test_main_hash_keeps_each_rows_source_root(self):
        window = self.window()
        window.scan_results = [(r'Q:\camera\a.jpg', 7, r'Q:\camera'),
                               (r'R:\album\b.jpg', 7, r'R:\album')]
        with patch('main.HashThread.start'):
            window._start_dedup()
        worker = window.hash_thread
        self.assertEqual(worker.source_roots, [row[2] for row in window.scan_results])
        groups, _ = worker._build_groups_from_full({'content': [0, 1]})
        self.assertEqual(len(groups[0]['files']), 2)

    def test_closed_tools_and_retry_windows_release_all_references(self):
        window = self.window()
        for _ in range(4):
            window._open_multi_dir_dedup()
            window._open_rename_window()
            retry = FileCopierWindow()
            window._retain_history_retry_window(retry)
            for child in (window._rename_window, window._multi_dedup_window, retry):
                child.close()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            self.assertTrue(sip.isdeleted(retry))
            self.assertIsNone(window._rename_window)
            self.assertIsNone(window._multi_dedup_window)
            self.assertFalse(window._history_retry_windows)
            self.assertFalse(window.findChildren(MultiDirDedupWindow))
            self.assertFalse(window.findChildren(RenameWindow))
