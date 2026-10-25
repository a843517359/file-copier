"""Real filesystem checks for missing-path fill and its review workflow."""
import errno
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QDialog

import fill


class DirectoryFillTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.source = self.base / 'source'
        self.target = self.base / 'target'
        self.source.mkdir()
        self.target.mkdir()

    def scan(self):
        worker = fill.FillScanThread(str(self.source), str(self.target))
        worker.run()
        self.assertFalse(worker.errors)
        return worker.records

    def write(self, root, relative, data=b'payload'):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def execute(self, rows):
        worker = fill.FillCopyThread(str(self.source), str(self.target), rows)
        worker.run()
        return worker.results

    def assert_no_parts(self):
        self.assertFalse(list(self.target.rglob('.fileflow-fill-*.part')))

    def test_copies_only_relative_missing_and_keeps_different_existing_contents(self):
        self.write(self.source, 'nested/new.txt', b'new')
        self.write(self.source, 'existing.txt', b'source version')
        self.write(self.target, 'existing.txt', b'precious target')
        self.write(self.target, 'only-in-target.txt', b'keep')
        rows = self.scan()
        classes = {row['relative_path']: row['classification'] for row in rows}
        self.assertEqual(classes[os.path.join('nested', 'new.txt')], fill.MISSING)
        self.assertEqual(classes['existing.txt'], fill.EXISTS)
        results = self.execute([row for row in rows if row['selected']])
        self.assertEqual([r['status'] for r in results], ['成功'])
        self.assertEqual((self.target / 'nested/new.txt').read_bytes(), b'new')
        self.assertEqual((self.target / 'existing.txt').read_bytes(), b'precious target')
        self.assertEqual((self.target / 'only-in-target.txt').read_bytes(), b'keep')
        self.assert_no_parts()

    def test_existing_parent_directory_is_merged_and_file_directory_collisions_excluded(self):
        self.write(self.source, 'merge/new.bin')
        (self.target / 'merge').mkdir()
        self.write(self.source, 'blocked/child.bin')
        self.write(self.target, 'blocked', b'not a directory')
        self.write(self.source, 'same-name.bin')
        (self.target / 'same-name.bin').mkdir()
        rows = {row['relative_path']: row for row in self.scan()}
        self.assertEqual(rows[os.path.join('merge', 'new.bin')]['classification'], fill.MISSING)
        self.assertEqual(rows[os.path.join('blocked', 'child.bin')]['classification'], fill.CONFLICT)
        self.assertEqual(rows['same-name.bin']['classification'], fill.CONFLICT)
        self.assertFalse(rows['same-name.bin']['selected'])

    def test_same_or_nested_roots_are_rejected(self):
        nested = self.source / 'child'
        nested.mkdir()
        for left, right in [(self.source, self.source), (self.source, nested), (nested, self.source)]:
            with self.subTest(left=left, right=right):
                with self.assertRaises(fill.FillSafetyError):
                    fill.validate_roots(str(left), str(right))

    def test_device_and_extended_root_aliases_are_rejected(self):
        for prefix in ['\\\\?\\', '\\\\.\\', '//?/']:
            with self.subTest(prefix=prefix):
                with self.assertRaises(fill.FillSafetyError):
                    fill.validate_roots(prefix + str(self.source), str(self.source))

    def test_target_can_be_created_but_preflight_never_creates_it(self):
        self.write(self.source, 'a/nested.txt', b'123456')
        self.target = self.base / 'future' / 'destination'
        row = self.scan()[0]
        plan = fill.build_fill_plan(str(self.source), str(self.target), [row])
        self.assertEqual(plan['required_bytes'], 6)
        self.assertTrue(plan['enough_space'])
        self.assertFalse(self.target.exists())
        self.assertEqual(self.execute([row])[0]['status'], '成功')
        self.assertEqual((self.target / 'a/nested.txt').read_bytes(), b'123456')

    def test_target_race_is_skipped_without_overwriting_and_temp_is_removed(self):
        self.write(self.source, 'race.txt', b'source')
        row = self.scan()[0]
        original = fill._commit_missing
        def competing_commit(temporary, target):
            Path(target).write_bytes(b'arrived during copy')
            return original(temporary, target)
        with patch.object(fill, '_commit_missing', side_effect=competing_commit):
            result = self.execute([row])[0]
        self.assertEqual(result['status'], '跳过')
        self.assertEqual((self.target / 'race.txt').read_bytes(), b'arrived during copy')
        self.assert_no_parts()

    def test_cancellation_gives_every_requested_file_terminal_status(self):
        self.write(self.source, 'one.txt')
        self.write(self.source, 'two.txt')
        worker = fill.FillCopyThread(str(self.source), str(self.target), self.scan())
        progress = []
        worker.progress.connect(lambda current, total: progress.append((current, total)))
        worker.cancel()
        worker.run()
        self.assertEqual(len(worker.results), 2)
        self.assertTrue(all(row['status'] == '未处理' for row in worker.results))
        self.assertFalse(list(self.target.iterdir()))
        self.assertEqual(progress[-1], (0, 2))

    def test_committed_identity_survives_target_replacement_before_copy_returns(self):
        source = self.write(self.source, 'race.txt', b'AAAA')
        row = self.scan()[0]
        original = fill.copy_missing_file
        target = self.target / 'race.txt'

        def replace_after_commit(*args, **kwargs):
            status, reason = original(*args, **kwargs)
            replacement = self.target / 'replacement.tmp'
            replacement.write_bytes(b'BBBB')
            info = source.stat()
            os.utime(replacement, ns=(info.st_atime_ns, info.st_mtime_ns))
            os.replace(replacement, target)
            return status, reason

        with patch.object(fill, 'copy_missing_file', side_effect=replace_after_commit):
            result = self.execute([row])[0]
        self.assertEqual(result['status'], '成功')
        self.assertEqual(target.read_bytes(), b'BBBB')
        self.assertEqual(result['target_snapshot']['size'], target.stat().st_size)
        self.assertEqual(result['target_snapshot']['mtime_ns'], target.stat().st_mtime_ns)
        self.assertNotEqual(result['target_snapshot']['ino'], target.stat().st_ino)
        self.assert_no_parts()

    def test_cancel_during_copy_does_not_commit_or_leave_part_file(self):
        self.write(self.source, 'big.bin', b'x' * (3 * 1024 * 1024))
        row = self.scan()[0]
        checks = [False, False, True]
        def cancelled():
            return checks.pop(0) if checks else True
        status, reason = fill.copy_missing_file(str(self.source), str(self.target), row, cancelled)
        self.assertEqual(status, '未处理')
        self.assertFalse((self.target / 'big.bin').exists())
        self.assert_no_parts()

    def test_disk_full_failure_records_reason_and_retains_source(self):
        source = self.write(self.source, 'full.bin')
        row = self.scan()[0]
        with patch.object(fill, '_commit_missing', side_effect=OSError(errno.ENOSPC, 'disk full')):
            result = self.execute([row])[0]
        self.assertEqual(result['status'], '失败')
        self.assertIn('空间不足', result['reason'])
        self.assertTrue(source.exists())
        self.assertFalse((self.target / 'full.bin').exists())
        self.assert_no_parts()

    def test_changed_source_snapshot_fails_without_destination_write(self):
        origin = self.write(self.source, 'changing.txt', b'before')
        row = self.scan()[0]
        origin.write_bytes(b'changed since scan')
        result = self.execute([row])[0]
        self.assertEqual(result['status'], '失败')
        self.assertIn('已更改', result['reason'])
        self.assertFalse((self.target / 'changing.txt').exists())

    def test_file_modified_while_copying_never_commits(self):
        origin = self.write(self.source, 'changing.txt', b'original')
        row = self.scan()[0]
        original_fsync = os.fsync
        def changed_during_copy(descriptor):
            origin.write_bytes(b'replaced during copy')
            original_fsync(descriptor)
        with patch.object(fill.os, 'fsync', side_effect=changed_during_copy):
            result = self.execute([row])[0]
        self.assertEqual(result['status'], '失败')
        self.assertFalse((self.target / 'changing.txt').exists())
        self.assert_no_parts()

    def test_path_traversal_absolute_and_drive_paths_are_rejected(self):
        for relative in ['../escape.txt', 'a/../../escape.txt', '/escape.txt', r'C:\escape.txt',
                         r'\\server\share\file', r'a\..\escape.txt', 'a:file', '']:
            with self.subTest(relative=relative):
                with self.assertRaises(fill.FillSafetyError):
                    fill.validated_relative(relative)

    def test_record_target_is_recomputed_from_relative_path(self):
        self.write(self.source, 'safe.txt', b'correct')
        row = self.scan()[0]
        outside = self.base / 'outside.txt'
        row.update(path=str(self.base / 'wrong-source'), target=str(outside))
        result = self.execute([row])[0]
        self.assertEqual(result['status'], '成功')
        self.assertFalse(outside.exists())
        self.assertEqual((self.target / 'safe.txt').read_bytes(), b'correct')

    def make_directory_link(self, path, destination):
        try:
            path.symlink_to(destination, target_is_directory=True)
        except OSError:
            if os.name != 'nt':
                raise
            result = subprocess.run(['cmd', '/c', 'mklink', '/J', str(path), str(destination)],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if result.returncode:
                self.skipTest('Creating a directory link is unavailable in this environment')
        self.addCleanup(lambda: os.rmdir(path) if os.name == 'nt' and not path.is_symlink()
                        else path.unlink() if os.path.lexists(path) else None)

    def test_source_directory_link_is_excluded_without_scanning_outside(self):
        outside = self.base / 'outside'
        outside.mkdir()
        self.write(outside, 'private.txt')
        self.make_directory_link(self.source / 'escape', outside)
        records = self.scan()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['classification'], fill.EXCLUDED)
        self.assertFalse(records[0]['selected'])

    def test_destination_directory_link_blocks_write_outside(self):
        outside = self.base / 'outside'
        outside.mkdir()
        self.write(self.source, 'escape/file.txt')
        row = self.scan()[0]
        self.make_directory_link(self.target / 'escape', outside)
        result = self.execute([row])[0]
        self.assertEqual(result['status'], '失败')
        self.assertFalse((outside / 'file.txt').exists())

    def test_link_root_is_rejected(self):
        alias = self.base / 'alias'
        self.make_directory_link(alias, self.target)
        with self.assertRaises(fill.FillSafetyError):
            fill.validate_roots(str(self.source), str(alias))

    def test_preflight_blocks_when_free_space_insufficient(self):
        self.write(self.source, 'large.bin', b'12345')
        with patch.object(fill, 'available_space', return_value=3):
            plan = fill.build_fill_plan(str(self.source), str(self.target), self.scan())
        self.assertFalse(plan['enough_space'])
        dialog = fill.FillPlanDialog(plan)
        self.addCleanup(dialog.close)
        self.assertFalse(dialog.confirm_button.isEnabled())
        self.assertFalse(list(self.target.iterdir()))

    def test_directory_changes_clear_old_scan_and_checkboxes(self):
        self.write(self.source, 'one.txt')
        window = fill.FillWindow()
        self.addCleanup(window.close)
        window.source_edit.setText(str(self.source))
        window.target_edit.setText(str(self.target))
        window.records = self.scan()
        window._scan_roots = (str(self.source), str(self.target))
        window._populate()
        self.assertEqual(window.table.rowCount(), 1)
        self.assertEqual(window.table.item(0, 0).checkState(), Qt.CheckState.Checked)
        window.source_edit.setText(str(self.base / 'new-source'))
        self.assertEqual(window.table.rowCount(), 0)
        self.assertFalse(window.fill_button.isEnabled())
        self.assertIsNone(window._scan_roots)

    def test_history_retry_uses_only_failed_rows_and_revalidates_snapshot(self):
        origin = self.write(self.source, 'retry.txt', b'old')
        failed = dict(self.scan()[0], status='失败', target=str(self.base / 'malicious'))
        successful = dict(failed, status='成功')
        origin.write_bytes(b'now changed')
        task = dict(id='old-task', source_dirs=[str(self.source)], target_dir=str(self.target), options={})
        window = fill.FillWindow()
        self.addCleanup(window.close)
        captured = []
        def review(records, roots, parent_id):
            captured.extend(records)
            self.assertEqual(parent_id, 'old-task')
        with patch.object(window, '_begin_copy', side_effect=review):
            window.retry_history(task, [failed, successful])
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]['target'], str(self.target / 'retry.txt'))
        result = self.execute(captured)[0]
        self.assertEqual(result['status'], '失败')
        self.assertIn('已更改', result['reason'])
        self.assertFalse((self.base / 'malicious').exists())

    def test_failed_retry_restores_visible_original_direction_before_review(self):
        self.write(self.source, 'retry.txt')
        failed = dict(self.scan()[0], status='失败')
        other = self.base / 'other-target'
        other.mkdir()
        window = fill.FillWindow()
        self.addCleanup(window.close)
        window.source_edit.setText(str(self.source))
        window.target_edit.setText(str(other))
        window.results = [failed]
        window._last_roots = (str(self.source), str(self.target))
        window._last_task_id = 'original-task'
        with patch.object(window, '_begin_copy') as begin:
            window._retry_failed()
        self.assertEqual(window.target_edit.text(), str(self.target))
        self.assertEqual(window.source_edit.text(), str(self.source))
        self.assertEqual(begin.call_args.args[1], (str(self.source), str(self.target)))
        self.assertEqual(begin.call_args.args[2], 'original-task')

    def test_history_is_persisted_before_gui_completion_is_pumped(self):
        self.write(self.source, 'saved-before-close.txt')
        worker = fill.FillCopyThread(str(self.source), str(self.target), self.scan(),
                                    history_context={'started_at': 1700000000})
        from operation_history import HistoryStore
        store = HistoryStore(str(self.base / 'history.sqlite3'))
        with patch('operation_history.record_operation', side_effect=store.add_task):
            worker.start()
            self.assertTrue(worker.wait(5000))
        # No app.processEvents(): the GUI completed slot could still be queued.
        self.assertTrue(worker.operation_id, worker.history_error)
        task = store.get_task(worker.operation_id)
        self.assertEqual(task['kind'], '目录补齐')
        self.assertEqual(task['records'][0]['status'], '成功')
        self.assertIn('source_snapshot', task['records'][0])


if __name__ == '__main__':
    unittest.main()
