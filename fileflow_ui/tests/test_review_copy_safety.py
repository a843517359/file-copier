"""Regression coverage for post-preview collisions and stale duplicate groups."""
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PyQt6.QtWidgets import QApplication, QDialog
from main import CopyThread, ConflictDialog, FileCopierWindow
from dedup import HashThread
from disk_utils import StorageAwareHashExecutor

QA = Path(__file__).resolve().parents[1] / '.qa_runtime' / 'copy-safety-tests'
QA.mkdir(parents=True, exist_ok=True)


class ReviewCopySafetyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=str(QA))
        self.root = Path(self.temp.name)
        self.source, self.destination = self.root / 'source', self.root / 'output'
        self.source.mkdir()
        self.destination.mkdir()
        self.env = patch.dict(os.environ, {
            'FILE_COPY_TOOL_DATA_DIR': str(self.root / 'data'),
            'FILE_COPY_TOOL_SETTINGS_PATH': str(self.root / 'settings.ini')})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def files(self):
        rows = []
        for name in ('a.bin', 'b.bin'):
            path = self.source / name
            path.write_bytes(b'SAME DATA')
            rows.append((str(path), path.stat().st_size, str(self.source)))
        return rows

    def worker(self, files):
        return CopyThread(files, str(self.destination),
                          duplicate_groups=[[row[0] for row in files]])

    def test_keep_both_never_overwrites_file_appearing_after_preview(self):
        incoming = self.source / 'file.bin'
        incoming.write_bytes(b'incoming')
        original = self.destination / 'file.bin'
        original.write_bytes(b'original')
        dialog = ConflictDialog([(str(incoming), str(original), 8, False)], '', str(self.destination))
        try:
            jobs = dialog.get_files_to_copy()
            new_target = Path(jobs[0][1])
            self.assertFalse(new_target.exists())
            new_target.write_bytes(b'unrelated file created during confirmation')
            worker = CopyThread(jobs, str(self.destination), handle_conflicts=False,
                                overwrite_targets=set())
            worker.run()
            self.assertEqual(new_target.read_bytes(), b'unrelated file created during confirmation')
            self.assertEqual(original.read_bytes(), b'original')
            self.assertEqual(worker.results[0]['status'], '失败')
            self.assertFalse(list(self.destination.glob('*.part')))
        finally:
            dialog.close()

    def test_new_file_at_atomic_commit_is_reported_as_conflict(self):
        files = self.files()[:1]
        worker = CopyThread(files, str(self.destination))
        commit = worker._commit_without_overwrite
        def race(temporary, target):
            Path(target).write_bytes(b'external file at final commit')
            commit(temporary, target)
        with patch.object(worker, '_commit_without_overwrite', side_effect=race):
            worker.run()
        target = Path(worker.results[0]['target'])
        self.assertEqual(target.read_bytes(), b'external file at final commit')
        self.assertEqual(worker.results[0]['status'], '待确认')
        self.assertEqual(len(worker.conflicts), 1)
        self.assertFalse(list(target.parent.glob('*.part')))

    def test_explicit_overwrite_permission_is_per_target(self):
        rows = self.files()
        targets = [self.destination / name for name in ('replace.bin', 'keep-both.bin')]
        for target in targets:
            target.write_bytes(b'existing')
        jobs = [(row[0], str(target), row[1]) for row, target in zip(rows, targets)]
        worker = CopyThread(jobs, str(self.destination), handle_conflicts=False,
                            overwrite_targets={str(targets[0])})
        worker.run()
        self.assertEqual(targets[0].read_bytes(), b'SAME DATA')
        self.assertEqual(targets[1].read_bytes(), b'existing')
        self.assertEqual({r['status'] for r in worker.results}, {'成功', '失败'})

    def test_unchanged_duplicates_skip_only_after_a_successful_copy(self):
        rows = self.files()
        worker = self.worker(rows)
        worker.run()
        self.assertEqual([r['status'] for r in worker.results], ['成功', '跳过'])
        self.assertEqual(Path(worker.results[0]['target']).read_bytes(), b'SAME DATA')
        self.assertFalse(Path(worker.results[1]['target']).exists())

    def test_changed_duplicate_is_copied_even_when_old_hash_was_cached(self):
        rows = self.files()
        hasher = HashThread([(p, size) for p, size, _ in rows], '')
        hasher.run()
        changed = Path(rows[1][0])
        original = changed.stat()
        with changed.open('r+b') as stream:
            stream.write(b'NEW VALUE')
        os.utime(changed, ns=(original.st_atime_ns, original.st_mtime_ns))
        worker = self.worker(rows)
        worker.run()
        self.assertEqual([r['status'] for r in worker.results], ['成功', '成功'])
        self.assertEqual((self.destination / 'source' / 'b.bin').read_bytes(), b'NEW VALUE')

    def test_failed_first_copy_cannot_justify_skipping_the_second(self):
        rows = self.files()
        worker = self.worker(rows)
        commit = worker._commit_without_overwrite
        def fail_first(temporary, target):
            if Path(target).name == 'a.bin':
                raise PermissionError('isolated failure')
            commit(temporary, target)
        with patch.object(worker, '_commit_without_overwrite', side_effect=fail_first):
            worker.run()
        self.assertEqual([r['status'] for r in worker.results], ['失败', '成功'])
        self.assertEqual((self.destination / 'source' / 'b.bin').read_bytes(), b'SAME DATA')

    def test_changed_witness_with_preserved_metadata_is_not_trusted(self):
        rows = self.files()
        worker = self.worker(rows)
        fresh_hash = worker._fresh_hash
        witness = self.destination / 'source' / 'a.bin'
        def mutate_before_duplicate(path):
            if path == rows[1][0]:
                info = witness.stat()
                with witness.open('r+b') as stream:
                    stream.write(b'CORRUPTED')
                os.utime(witness, ns=(info.st_atime_ns, info.st_mtime_ns))
            return fresh_hash(path)
        with patch.object(worker, '_fresh_hash', side_effect=mutate_before_duplicate):
            worker.run()
        self.assertEqual([r['status'] for r in worker.results], ['成功', '成功'])
        self.assertEqual((self.destination / 'source' / 'b.bin').read_bytes(), b'SAME DATA')

    def test_cancel_during_content_verification_accounts_for_all_files(self):
        rows = self.files()
        worker = self.worker(rows)
        fresh_hash = worker._fresh_hash
        def cancel(path):
            worker.cancel()
            return fresh_hash(path)
        with patch.object(worker, '_fresh_hash', side_effect=cancel):
            worker.run()
        self.assertTrue(worker.cancelled)
        self.assertEqual(len(worker.results), 2)
        self.assertEqual([r['status'] for r in worker.results], ['成功', '未处理'])
        self.assertEqual((self.destination / 'source' / 'a.bin').read_bytes(), b'SAME DATA')
        self.assertFalse((self.destination / 'source' / 'b.bin').exists())

    def test_real_ui_copy_includes_file_changed_after_comparison(self):
        rows = self.files()
        hash_results = []
        hasher = HashThread([(p, size) for p, size, _ in rows], '')
        hasher.finished.connect(lambda *args: hash_results.append(args))
        hasher.run()
        self.assertEqual(len(hash_results[0][1]), 1)
        window = FileCopierWindow()
        try:
            window._on_scan_finished(rows)
            window._set_dest_dir(str(self.destination))
            with patch.object(window, '_open_dup_dialog'):
                window._on_hash_finished(*hash_results[0])
            window.dedup_mode.setCurrentIndex(1)
            Path(rows[1][0]).write_bytes(b'NEW VALUE')
            with patch.object(window, '_confirm_copy_plan', return_value=True):
                window._start_copy()
            deadline = time.monotonic() + 10
            while window.copy_thread is not None and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(.003)
            self.assertIsNone(window.copy_thread)
            self.assertEqual({r['status'] for r in window._last_copy_report}, {'成功'})
            self.assertEqual((self.destination / 'source' / 'b.bin').read_bytes(), b'NEW VALUE')
        finally:
            window.close()

    def test_cancel_queued_verification_does_not_wait_for_another_task(self):
        rows = self.files()
        worker = self.worker(rows)
        entered, release, queued = threading.Event(), threading.Event(), threading.Event()
        def block():
            entered.set()
            release.wait(5)
        class ObservedExecutor(StorageAwareHashExecutor):
            def submit(self, *args, **kwargs):
                future = super().submit(*args, **kwargs)
                queued.set()
                return future
        with patch('disk_utils.GLOBAL_HASH_WORKERS', 1):
            blocker = StorageAwareHashExecutor([rows[0][0]])
            held = blocker.submit(rows[0][0], block)
            self.assertTrue(entered.wait(2))
            thread = threading.Thread(target=worker.run)
            try:
                with patch('main.StorageAwareHashExecutor', ObservedExecutor), \
                        patch('main.compute_file_hash') as hashing:
                    thread.start()
                    self.assertTrue(queued.wait(2))
                    worker.cancel()
                    thread.join(2)
                    self.assertFalse(thread.is_alive(), 'Must cancel its own queue without waiting for the blocker')
                    self.assertFalse(held.done())
                    hashing.assert_not_called()
            finally:
                release.set()
                worker.cancel()
                blocker.shutdown(wait=True)
                thread.join(4)
        self.assertTrue(worker.cancelled)
        self.assertEqual(len(worker.results), 2)

    def test_real_ui_passes_distinct_overwrite_and_keep_both_permissions(self):
        rows = self.files()
        output = self.destination / 'source'
        output.mkdir()
        for name in ('a.bin', 'b.bin'):
            (output / name).write_bytes(b'original target')
        window = FileCopierWindow()
        try:
            window._on_scan_finished(rows)
            window._set_dest_dir(str(self.destination))
            def choose(dialog):
                for conflict, combo in zip(dialog.conflicts, dialog._combos):
                    combo.setCurrentIndex(dialog.ACTION_REPLACE if Path(conflict[0]).name == 'a.bin'
                                          else dialog.ACTION_RENAME)
                return QDialog.DialogCode.Accepted
            def confirm(files, destination, skipped=0, handle_conflicts=True):
                if not handle_conflicts:
                    new_target = next(Path(row[1]) for row in files if Path(row[0]).name == 'b.bin')
                    new_target.write_bytes(b'unrelated new file')
                return True
            with patch('main.ConflictDialog.exec', choose), \
                    patch.object(window, '_confirm_copy_plan', side_effect=confirm):
                window._start_copy()
                deadline = time.monotonic() + 10
                while window.copy_thread is not None and time.monotonic() < deadline:
                    self.app.processEvents()
                    time.sleep(.003)
            self.assertIsNone(window.copy_thread)
            self.assertEqual((output / 'a.bin').read_bytes(), b'SAME DATA')
            self.assertEqual((output / 'b.bin').read_bytes(), b'original target')
            self.assertEqual((output / 'b_1.bin').read_bytes(), b'unrelated new file')
            self.assertEqual({r['status'] for r in window._last_copy_report}, {'成功', '失败'})
        finally:
            window.close()

    def test_closing_during_preflight_cannot_launch_a_copy(self):
        rows = self.files()
        window = FileCopierWindow()
        try:
            window._on_scan_finished(rows)
            window._set_dest_dir(str(self.destination))
            def close_in_review(dialog):
                window.close()
                return QDialog.DialogCode.Accepted
            with patch('main.CopyPlanDialog.exec', close_in_review), \
                    patch.object(window, '_begin_copy') as begin:
                window._start_copy()
            begin.assert_not_called()
            self.assertFalse(list(self.destination.rglob('*.bin')))
        finally:
            window.close()

    def test_closing_during_conflict_cannot_launch_a_second_phase(self):
        rows = self.files()[:1]
        output = self.destination / 'source'
        output.mkdir()
        target = output / 'a.bin'
        target.write_bytes(b'preserve me')
        worker = CopyThread(rows, str(self.destination))
        worker.run()
        window = FileCopierWindow()
        try:
            window._on_scan_finished(rows)
            window._last_copy_dest = str(self.destination)
            window._copy_path_to_row = {rows[0][0]: 0}
            def close_in_conflict(dialog):
                dialog._combos[0].setCurrentIndex(dialog.ACTION_REPLACE)
                window.close()
                return QDialog.DialogCode.Accepted
            with patch('main.ConflictDialog.exec', close_in_conflict), \
                    patch.object(window, '_begin_copy') as begin:
                window._on_copy_finished(0, 0, worker.conflicts, worker)
            begin.assert_not_called()
            self.assertEqual(target.read_bytes(), b'preserve me')
            self.assertEqual(window._last_copy_report[0]['status'], '未处理')
        finally:
            window.close()
