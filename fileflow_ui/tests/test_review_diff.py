"""Regressions for real relative-name lookup and large fill completion."""
import os
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtCore import QThread, QTimer
from PyQt6.QtWidgets import QApplication

import diff
from diff import (DiffScanThread, DiffCompareThread, DiffWindow,
                  STATUS_CONTENT_DIFF, STATUS_ONLY_IN_A, STATUS_ONLY_IN_B,
                  STATUS_UNVERIFIED, _RelativePathLookup)
from diff_fill import build_diff_fill_records
from fill import _snapshot


def enable_case_sensitive(directory):
    """Enable Windows' per-directory flag when the host supports it."""
    if os.name != 'nt':
        return True
    import ctypes
    from ctypes import wintypes
    api = ctypes.WinDLL('kernel32', use_last_error=True)
    create = api.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                       wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    handle = create(str(directory), 0x100, 7, None, 3, 0x02000000, None)
    if handle == ctypes.c_void_p(-1).value:
        return False
    try:
        flags = wintypes.ULONG(1)
        setter = api.SetFileInformationByHandle
        setter.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
        setter.restype = wintypes.BOOL
        return bool(setter(handle, 23, ctypes.byref(flags), ctypes.sizeof(flags)))
    finally:
        api.CloseHandle.argtypes = [wintypes.HANDLE]
        api.CloseHandle(handle)


class ReviewDiffTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.a, self.b = Path(self.temp.name) / 'A', Path(self.temp.name) / 'B'
        self.a.mkdir()
        self.b.mkdir()

    def compare(self):
        scan = DiffScanThread(str(self.a), str(self.b), 0, 2**63)
        fa, fb = scan._scan_dir(str(self.a), 'A'), scan._scan_dir(str(self.b), 'B')
        worker = DiffCompareThread(fa, fb, str(self.a), str(self.b),
                                   file_snapshots=scan.file_snapshots)
        worker.run()
        self.assertFalse(worker.failure_message)
        return worker

    def window(self):
        window = DiffWindow()
        self.addCleanup(window.close)
        window._last_fill_roots = (str(self.a), str(self.b))
        window._last_fill_side = 'A'
        return window

    def test_case_distinct_selection_and_success_keep_the_unprocessed_entry(self):
        window = self.window()
        paths = [str(self.a / name) for name in ('RAW.jpg', 'raw.jpg')]
        window.dir_a, window.dir_b = str(self.a), str(self.b)
        window.scan_results_a = [(path, 4) for path in paths]
        window.diff_entries = [DiffCompareThread._entry(os.path.basename(path), path_a=path,
            size_a=4, status=STATUS_ONLY_IN_A) for path in paths]
        window._selected_sides = {0: {'A'}, 1: {'A'}}
        self.assertCountEqual([p for p, _, _ in window._get_selected_files()], paths)
        window._apply_successful_file(paths[0])
        self.assertEqual(window.scan_results_a, [(paths[1], 4)])
        self.assertEqual(window.diff_entries[1]['path_a'], paths[1])

    def prepare(self, window, count):
        records = []
        for index in range(count):
            relative = f'{index:05}.bin'
            source, target = self.a / relative, self.b / relative
            source.write_bytes(b'x')
            target.write_bytes(b'x')
            info = os.lstat(source)
            os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))
            window.scan_results_a.append((str(source), 1))
            window.diff_entries.append(DiffCompareThread._entry(relative,
                path_a=str(source), size_a=1, status=STATUS_ONLY_IN_A))
            records.append(dict(relative_path=relative, path=str(source), target=str(target),
                size=1, source_snapshot=_snapshot(info), target_snapshot=_snapshot(os.lstat(target)),
                status='成功'))
        return records

    def pump_until(self, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while not predicate() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.002)
        self.assertTrue(predicate(), 'GUI operation did not finish')

    def test_native_case_alias_is_equal_without_losing_original_paths(self):
        left, right = self.a / 'Report.txt', self.b / 'report.txt'
        left.write_bytes(b'same bytes')
        right.write_bytes(b'same bytes')
        result = self.compare()
        native_alias = (self.a / 'report.txt').exists() and (self.b / 'Report.txt').exists()
        self.assertEqual(result.equal_count, 1 if native_alias else 0)
        self.assertEqual(len(result._result), 0 if native_alias else 2)
        if native_alias:
            right.write_bytes(b'other data')
            result = self.compare()
            self.assertEqual(len(result._result), 1)
            row = result._result[0]
            self.assertEqual(row['status'], STATUS_CONTENT_DIFF)
            self.assertEqual((row['path_a'], row['path_b']), (str(left), str(right)))
            self.assertEqual(build_diff_fill_records(result._result, str(self.a), str(self.b), 'A'), [])

    def test_nested_directory_and_filename_aliases_use_real_resolution(self):
        (self.a / 'Documents').mkdir()
        (self.b / 'documents').mkdir()
        (self.a / 'Documents' / 'Notes.TXT').write_bytes(b'notes')
        (self.b / 'documents' / 'notes.txt').write_bytes(b'notes')
        result = self.compare()
        aliases = (self.a / 'documents' / 'notes.txt').exists()
        self.assertEqual(result.equal_count, int(aliases))
        self.assertEqual(len(result._result), 0 if aliases else 2)

    def test_separately_named_hardlinks_are_never_name_aliases(self):
        # Separate directory entries remain distinct even if stat reports the
        # same inode. This also exercises the case-sensitive rule on hosts that
        # cannot enable the Windows per-directory flag.
        original = self.a / 'original'
        original.write_bytes(b'x')
        alternate = self.a / 'other-name'
        try:
            os.link(original, alternate)
        except PermissionError:
            # The desktop sandbox can deny hardlink creation independently of
            # the NTFS capability. The directory-name rule must still win even
            # if identity checking would report the same inode.
            alternate.write_bytes(b'x')
        else:
            self.assertEqual(os.lstat(original).st_ino, os.lstat(alternate).st_ino)
        with patch('diff.os.lstat', return_value=os.stat(original)) as identity:
            self.assertFalse(_RelativePathLookup().equivalent(str(self.a), 'original', 'other-name'))
        identity.assert_not_called()

    def test_per_directory_case_sensitivity_keeps_both_files_and_fill_records(self):
        enabled = enable_case_sensitive(self.a)
        (self.a / 'Case.txt').write_bytes(b'upper')
        if enabled:
            (self.a / 'case.txt').write_bytes(b'lower')
            self.assertEqual(len(list(self.a.iterdir())), 2)
            result = self.compare()
            self.assertEqual(sorted(row['rel_path'] for row in result._result), ['Case.txt', 'case.txt'])
            records = build_diff_fill_records(result._result, str(self.a), str(self.b), 'A')
            self.assertEqual(len(records), 2)
        else:
            # No skipped safety coverage on systems lacking this optional flag.
            # An existing separately spelled directory entry must reject aliasing.
            lookup = _RelativePathLookup()
            lookup._names[str(self.a)] = {'Case.txt', 'case.txt'}
            self.assertFalse(lookup.equivalent(str(self.a), 'Case.txt', 'case.txt'))

    def test_one_sensitive_side_does_not_merge_different_spelling(self):
        if enable_case_sensitive(self.a):
            (self.a / 'Report.txt').write_bytes(b'same')
            (self.b / 'report.txt').write_bytes(b'same')
            result = self.compare()
            self.assertEqual(result.equal_count, 0)
            self.assertEqual({row['status'] for row in result._result}, {STATUS_ONLY_IN_A, STATUS_ONLY_IN_B})
        else:
            with patch.object(diff._RelativePathLookup, 'equivalent', side_effect=[True, False]):
                pairs = diff._relative_inventory_pairs([(str(self.a / 'Report.txt'), 1)],
                    [(str(self.b / 'report.txt'), 1)], str(self.a), str(self.b), lambda: False)
            self.assertEqual(len(pairs), 2)

    def test_large_completion_updates_inventory_with_linear_path_work(self):
        window = self.window()
        rows = self.prepare(window, 1000)
        window._selected_sides = {999: {'A'}}
        # Keep an unrelated row and its selected side through index remapping.
        window.diff_entries.append(DiffCompareThread._entry('keep.txt',
            path_a=str(self.a / 'keep.txt'), size_a=1, status=STATUS_ONLY_IN_A))
        window._selected_sides[1000] = {'A'}
        original_abspath = os.path.abspath
        with patch('os.path.abspath', wraps=original_abspath) as abspath:
            window._apply_fill_results(rows)
        self.assertLess(abspath.call_count, 30000)
        self.assertEqual([entry['rel_path'] for entry in window.diff_entries], ['keep.txt'])
        self.assertEqual(window._selected_sides, {0: {'A'}})
        self.assertEqual(len(window.scan_results_b), 1000)
        self.assertEqual(window._compare_scope['equal_count'], 1000)
        window._apply_fill_results(rows)
        self.assertEqual(window._compare_scope['equal_count'], 1000)

    def test_changed_target_stays_unverified_during_large_completion(self):
        window = self.window()
        rows = self.prepare(window, 130)
        changed = self.b / rows[64]['relative_path']
        changed.write_bytes(b'replaced after copy')
        window._set_del_ui(True)
        window._on_fill_complete(rows, False)
        self.pump_until(lambda: not window._is_busy())
        self.assertEqual(len(window.diff_entries), 1)
        self.assertEqual(window.diff_entries[0]['status'], STATUS_UNVERIFIED)
        self.assertEqual(changed.read_bytes(), b'replaced after copy')
        self.assertEqual(len(window.scan_results_b), 130)

    def test_gui_heartbeat_continues_while_background_result_check_is_slow(self):
        window = self.window()
        rows = self.prepare(window, 130)
        release, entered = threading.Event(), threading.Event()
        original = diff._inspect_fill_result
        def slow(roots, result):
            entered.set()
            release.wait(3)
            return original(roots, result)
        ticks = []
        heartbeat = QTimer()
        heartbeat.setInterval(1)
        heartbeat.timeout.connect(lambda: ticks.append(1))
        heartbeat.start()
        try:
            with patch('diff._inspect_fill_result', side_effect=slow):
                window._set_del_ui(True)
                window._on_fill_complete(rows, False)
                self.pump_until(lambda: entered.is_set() and len(ticks) >= 5)
                self.assertTrue(window._is_busy())
                window._cancel_operation()
                release.set()
                self.pump_until(lambda: not window._is_busy())
            self.assertTrue(window._last_fill_results)
            self.assertTrue(all(entry['status'] == STATUS_UNVERIFIED for entry in window.diff_entries))
            self.assertIn('结果检查已取消', window.status_label.text())
        finally:
            release.set()
            heartbeat.stop()

    def test_close_cancels_and_waits_for_background_result_check(self):
        window = self.window()
        rows = self.prepare(window, 130)
        window._set_del_ui(True)
        window._on_fill_complete(rows, False)
        checker = window.fill_check_thread
        self.assertIsNotNone(checker)
        window.close()
        self.assertFalse(checker.isRunning())
        self.assertTrue(window._closing)

    def test_result_check_waits_for_copy_write_reservation_to_release(self):
        from task_guard import reserve_paths
        window = self.window()
        rows = self.prepare(window, 130)
        release, entered = threading.Event(), threading.Event()
        class FinishingCopy(QThread):
            def run(copy):
                with reserve_paths(write_paths=[str(self.b)]):
                    entered.set()
                    release.wait(3)
        copy = FinishingCopy()
        try:
            copy.start()
            self.assertTrue(entered.wait(2))
            window.fill_thread = copy
            window._set_del_ui(True)
            window._on_fill_complete(rows, False)
            checker = window.fill_check_thread
            self.app.processEvents()
            self.assertTrue(window._is_busy())
            release.set()
            self.pump_until(lambda: not window._is_busy())
            self.assertEqual(checker.failure_message, '')
            self.assertEqual(window.diff_entries, [])
        finally:
            release.set()
            copy.wait()


if __name__ == '__main__':
    unittest.main()
