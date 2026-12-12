"""Exercise interruption, the persisted history actions and real file results."""

import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtWidgets import QApplication, QDialog

from file_identity import snapshot_file
from fill import FillCopyThread, _snapshot
from history_window import HistoryWindow
from main import CopyThread, FileCopierWindow
from operation_history import HistoryStore
from transfer_journal import TransferJournal, recover_interrupted


class ResumeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.source, self.target = self.base / 'source', self.base / 'backup'
        self.source.mkdir()
        self.target.mkdir()
        environment = patch.dict(os.environ, {
            'FILE_COPY_TOOL_DATA_DIR': str(self.base / 'data'),
            'FILE_COPY_TOOL_SETTINGS_PATH': str(self.base / 'test.ini'),
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.store = HistoryStore()
        self.rows = []
        for name in ('one.jpg', 'two.jpg', 'three.jpg'):
            path = self.source / name
            path.write_bytes(name.encode('ascii'))
            self.rows.append(dict(path=str(path), target=str(self.target / name),
                                  size=path.stat().st_size, relative_path=name,
                                  source_snapshot=snapshot_file(path), status='未处理'))

    def window(self):
        window = FileCopierWindow()
        self.addCleanup(window.close)
        return window

    def wait_until(self, done):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            self.app.processEvents()
            if done():
                return
            time.sleep(.002)
        self.fail('Transfer did not finish')

    def journal(self):
        journal = TransferJournal('文件拷贝', source_dirs=[str(self.source)],
                                  target_dir=str(self.target))
        journal.begin(self.rows)
        self.addCleanup(journal.close, True)
        return journal

    def task(self, rows, kind='文件拷贝'):
        task_id = self.store.add_task(kind, rows, source_dirs=[str(self.source)],
                                      target_dir=str(self.target), cancelled=True)
        return self.store.get_task(task_id)

    def test_running_manifest_excluded_torn_last_event_and_repeated_import(self):
        journal = self.journal()
        journal.record(dict(self.rows[0], status='成功'))
        recover_interrupted(self.store)
        self.assertEqual(self.store.count_tasks(), 0)
        journal.close(False)
        with journal._path.open('ab') as output:
            output.write(b'{"path":')
        recover_interrupted(self.store)
        recover_interrupted(self.store)
        self.assertEqual(self.store.count_tasks(), 1)
        self.assertEqual(self.store.get_task(journal.id)['counts'], {'未处理': 2, '成功': 1})
        self.assertEqual(list(self.target.iterdir()), [])

    def test_recovery_after_sqlite_commit_does_not_duplicate_or_rewrite_task(self):
        journal = self.journal()
        complete = [dict(row, status='成功') for row in self.rows]
        self.store.add_task('文件拷贝', complete, transfer_id=journal.id)
        journal.close(False)
        recover_interrupted(self.store)
        self.assertEqual(self.store.count_tasks(), 1)
        self.assertEqual(self.store.get_task(journal.id)['counts'], {'成功': 3})
        self.assertFalse(journal._path.exists())

    def test_process_crash_recovers_only_unfinished_and_still_needs_review(self):
        # No orderly window close, destructors or atexit handlers. Exercise
        # actual QLockFile stale owner detection and the CopyThread journal.
        code = """
import os, sys
from pathlib import Path
from PyQt6.QtCore import QCoreApplication
from file_identity import snapshot_file
from main import CopyThread
from transfer_journal import TransferJournal, TRANSFER_KINDS
app = QCoreApplication([])
src, dst = sys.argv[1:]
entries = [(str(p), p.stat().st_size, src) for p in sorted(Path(src).iterdir())]
worker = CopyThread(entries, dst, source_snapshots={p: snapshot_file(p) for p, _, _ in entries})
worker.MAX_WORKERS = 1
journal = TransferJournal(TRANSFER_KINDS[0], source_dirs=[src], target_dir=dst)
worker.journal = journal
record = journal.record
def interrupt(row):
    record(row)
    os._exit(17)
journal.record = interrupt
worker.run()
"""
        run = subprocess.run([sys.executable, '-c', code, str(self.source), str(self.target)],
                             cwd=Path(__file__).resolve().parents[1],
                             capture_output=True, timeout=20)
        self.assertEqual(run.returncode, 17, run.stderr)
        main = self.window()
        main._open_history_window()
        history = main._history_window
        self.assertEqual(len(history.tasks), 1)
        task = history.tasks[0]
        self.assertEqual(task['counts'], {'成功': 1, '未处理': 2})
        history.open_task(task['id'])
        saved = self.target / 'source' / 'one.jpg'
        saved.write_bytes(b'edited by user')
        self.assertTrue(history.resume_button.isEnabled())
        history.record_status.setCurrentText('成功')
        with patch('main.CopyPlanDialog.exec', return_value=QDialog.DialogCode.Rejected):
            history.resume_button.click()
        self.assertEqual([p.name for p in saved.parent.iterdir()], ['one.jpg'])
        self.assertEqual(self.store.count_tasks(), 1)
        with patch('main.CopyPlanDialog.exec', return_value=QDialog.DialogCode.Accepted):
            history.resume_button.click()
            child = main._history_retry_windows[-1]
            self.wait_until(lambda: child.copy_thread is None)
        result = self.store.get_task(child._last_copy_history_id)
        self.assertEqual(result['counts'], {'成功': 2})
        self.assertEqual(result['parent_id'], task['id'])
        self.assertEqual(self.store.get_task(task['id'])['counts'], task['counts'])
        self.assertEqual(saved.read_bytes(), b'edited by user')
        self.assertEqual((saved.parent / 'three.jpg').read_bytes(), b'three.jpg')

    def test_cancel_then_resume_original_target_without_overwriting_new_content(self):
        main = self.window()
        main._add_source_path(str(self.source))
        main._set_dest_dir(str(self.target))
        main._on_scan_finished([(r['path'], r['size'], str(self.source)) for r in self.rows])
        start = CopyThread._copy_file

        def interrupt(worker, entry):
            result = start(worker, entry)
            worker.cancel()
            return result

        with patch('main.CopyPlanDialog.exec', return_value=QDialog.DialogCode.Accepted), \
                patch.object(CopyThread, 'MAX_WORKERS', 1), patch.object(CopyThread, '_copy_file', interrupt):
            main._start_copy()
            self.wait_until(lambda: main.copy_thread is None)
        task = self.store.get_task(main._last_copy_history_id)
        self.assertEqual(task['counts'], {'成功': 1, '未处理': 2})
        existing = self.target / 'source' / 'two.jpg'
        existing.write_bytes(b'new content')
        main._open_history_window(task['id'])
        with patch('main.CopyPlanDialog.exec', return_value=QDialog.DialogCode.Accepted), \
                patch('main.ConflictDialog.exec', return_value=QDialog.DialogCode.Rejected):
            main._history_window.resume_button.click()
            child = main._history_retry_windows[-1]
            self.wait_until(lambda: child.copy_thread is None)
        self.assertEqual(existing.read_bytes(), b'new content')
        self.assertEqual((existing.parent / 'three.jpg').read_bytes(), b'three.jpg')
        self.assertEqual(self.store.get_task(child._last_copy_history_id)['counts'], {'成功': 1, '跳过': 1})
        self.assertEqual(self.store.count_tasks(), 2)

    def test_same_size_replacement_is_rejected_by_new_preflight(self):
        task = self.task(self.rows)
        row = self.rows[0]
        path = Path(row['path'])
        path.write_bytes(b'changed')
        newer = row['source_snapshot']['mtime_ns'] + 5000000000
        os.utime(path, ns=(newer, newer))
        errors = []

        def review(dialog):
            errors.extend(dialog.plan['errors'])
            return QDialog.DialogCode.Accepted

        main = self.window()
        with patch('main.CopyPlanDialog.exec', review), patch.object(main, '_begin_copy') as begin:
            main._prepare_history_copy(dict(task, resume_pending=True), task['records'])
        begin.assert_not_called()
        self.assertTrue(any(row['path'] in error for error in errors))
        self.assertEqual(list(self.target.iterdir()), [])

    def test_summary_links_to_unprocessed_attempt_after_retry_even_if_saved_later(self):
        def mixed(worker, entry):
            status = '失败' if entry[0] == self.rows[0]['path'] else '未处理'
            worker._record(entry, status)

        for delayed in (False, True):
            with self.subTest(delayed=delayed):
                target = self.target / ('delayed' if delayed else 'normal')
                target.mkdir()
                main = self.window()
                main._add_source_path(str(self.source))
                main._set_dest_dir(str(target))
                main._on_scan_finished([(r['path'], r['size'], str(self.source)) for r in self.rows[:2]])
                history = patch('main.record_operation', return_value=None) if delayed else nullcontext()
                with patch('main.CopyPlanDialog.exec', return_value=QDialog.DialogCode.Accepted):
                    with history, patch.object(CopyThread, '_copy_file', mixed):
                        main._start_copy()
                        self.wait_until(lambda: main.copy_thread is None)
                    initial_id = (main._pending_copy_histories[0]['transfer_id'] if delayed
                                  else main._last_copy_history_id)
                    main._retry_failed_copy()
                    self.wait_until(lambda: main.copy_thread is None)
                child_id = main._last_copy_history_id
                self.assertEqual(self.store.get_task(child_id)['counts'], {'成功': 1})
                if delayed:
                    self.assertTrue(main.remaining_btn.isHidden())
                    main._retry_copy_histories()
                self.assertEqual(main._last_copy_history_id, child_id)
                self.assertFalse(main.remaining_btn.isHidden())
                main.remaining_btn.click()
                self.assertEqual(main._history_window._current_task['id'], initial_id)
                self.assertEqual(main._history_window.resume_button.text(), '继续剩余 1 项')
                self.assertFalse((target / self.source.name / 'two.jpg').exists())

    def test_twice_interrupted_duplicate_must_recheck_previous_copy(self):
        first, second = self.rows[:2]
        Path(first['target']).write_bytes(Path(second['path']).read_bytes())
        original = self.task([dict(first, status='成功', copy_group=5), dict(second, copy_group=5)])
        run = CopyThread._run_reserved

        def stop(worker):
            worker.cancel()
            run(worker)

        def resume(task):
            main = self.window()
            with patch('main.CopyPlanDialog.exec', return_value=QDialog.DialogCode.Accepted):
                main._prepare_history_copy(dict(task, resume_pending=True), task['records'])
                self.wait_until(lambda: main.copy_thread is None)
            return self.store.get_task(main._last_copy_history_id)

        with patch.object(CopyThread, '_run_reserved', stop):
            interrupted = resume(original)
        self.assertEqual(interrupted['counts'], {'未处理': 1})
        self.assertEqual(interrupted['records'][0]['previous_copy'], first['target'])
        verified = resume(interrupted)
        self.assertEqual(verified['counts'], {'跳过': 1})
        self.assertFalse(Path(second['target']).exists())
        Path(first['target']).write_bytes(b'changed')
        fallback = resume(interrupted)
        self.assertEqual(fallback['counts'], {'成功': 1})
        self.assertEqual(Path(second['target']).read_bytes(), b'two.jpg')

    def test_resuming_never_writes_through_replaced_directory(self):
        outside = self.base / 'external'
        outside.mkdir()
        link = self.target / 'album'
        try:
            os.symlink(outside, link, target_is_directory=True)
        except OSError:
            if os.name != 'nt':
                raise
            result = subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(outside)],
                                    capture_output=True)
            if result.returncode:
                self.skipTest('Cannot create a directory link here')
        self.addCleanup(lambda: os.rmdir(link) if os.name == 'nt' and not link.is_symlink()
                        else link.unlink())
        row = dict(self.rows[0], target=str(link / 'photo.jpg'))
        task = self.task([row])
        main = self.window()
        with patch('main.CopyPlanDialog.exec', return_value=QDialog.DialogCode.Accepted):
            main._prepare_history_copy(dict(task, resume_pending=True), task['records'])
            self.wait_until(lambda: main.copy_thread is None)
        self.assertEqual(self.store.get_task(main._last_copy_history_id)['counts'], {'失败': 1})
        self.assertEqual(list(outside.iterdir()), [])

    def test_no_unknown_identity_or_outside_target_on_resume(self):
        task = dict(self.task(self.rows), resume_pending=True)
        for row in [dict(self.rows[0], source_snapshot=None),
                    dict(self.rows[0], target=str(self.base / 'outside.jpg'))]:
            main = self.window()
            with patch('main.QMessageBox.warning') as warning, patch.object(main, '_confirm_copy_plan') as review:
                main._prepare_history_copy(task, [row])
            review.assert_not_called()
            warning.assert_called_once()

    def test_reversed_fill_cancel_resume_only_missing_original_pairs(self):
        rows = [dict(row, source_snapshot=_snapshot(os.lstat(row['path']))) for row in self.rows]
        worker = FillCopyThread(str(self.source), str(self.target), rows, history_context={'source_side': 'B'})
        worker.file_result.connect(lambda _row: worker.cancel())
        worker.run()
        task = self.store.get_task(worker.operation_id)
        self.assertEqual(task['counts'], {'成功': 1, '未处理': 2})
        (self.target / 'one.jpg').write_bytes(b'keep first')
        (self.target / 'two.jpg').write_bytes(b'keep second')
        main = self.window()
        main._open_history_window(task['id'])
        with patch('diff.FillPlanDialog.exec', return_value=QDialog.DialogCode.Accepted):
            main._history_window.resume_button.click()
            diff = main._diff_window
            self.wait_until(lambda: not diff._is_busy())
        child = self.store.get_task(diff._fill_history_id)
        self.assertEqual(child['parent_id'], task['id'])
        self.assertEqual(child['counts'], {'成功': 1, '跳过': 1})
        self.assertEqual(child['options']['source_side'], 'B')
        self.assertEqual((self.target / 'one.jpg').read_bytes(), b'keep first')
        self.assertEqual((self.target / 'two.jpg').read_bytes(), b'keep second')
        self.assertEqual((self.target / 'three.jpg').read_bytes(), b'three.jpg')

    def test_resume_separate_from_retry_and_excluded_for_cleanup(self):
        history = HistoryWindow()
        self.addCleanup(history.close)
        seen = []
        history.set_retry_handler(lambda task, rows: seen.append((task, rows)))
        records = [dict(r, status=s) for r, s in zip(self.rows, ['失败', '未处理', '跳过'])]
        for kind in ['删除', '移动', '批量重命名']:
            history.open_task(self.task(records, kind)['id'])
            history._resume()
            self.assertTrue(history.resume_button.isHidden())
        self.assertFalse(seen)
        history.open_task(self.task(records)['id'])
        history.resume_button.click()
        history.retry_button.click()
        self.assertTrue(seen[0][0]['resume_pending'])
        self.assertEqual([r['status'] for r in seen[0][1]], ['未处理'])
        self.assertNotIn('resume_pending', seen[1][0])
        self.assertEqual([r['status'] for r in seen[1][1]], ['失败'])


if __name__ == '__main__':
    unittest.main()
