"""A comparison fill must preserve existing files and the scanned source identity."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtWidgets import QApplication

from diff_fill import build_diff_fill_records
from fill import FillCopyThread, FillSafetyError, _snapshot, EXISTS


class DiffFillAdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.a, self.b = self.base / 'A', self.base / 'B'
        self.a.mkdir()
        self.b.mkdir()

    def write(self, root, relative, value=b'payload'):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value)
        return path

    def entry(self, relative, side='A', status=None):
        pa, pb = self.a / relative, self.b / relative
        result = dict(rel_path=str(Path(relative)), status=status or '仅' + side,
                      path_a='', size_a=0, path_b='', size_b=0)
        for current, path in [('A', pa), ('B', pb)]:
            if path.is_file():
                info = os.lstat(path)
                result['path_' + current.lower()] = str(path)
                result['size_' + current.lower()] = info.st_size
                result['source_snapshot_' + current.lower()] = _snapshot(info)
        return result

    def copy(self, rows, source, target):
        worker = FillCopyThread(str(source), str(target), rows)
        worker.run()
        return worker.results

    def test_both_directions_select_only_corresponding_exclusive_files(self):
        self.write(self.a, 'from-a.txt', b'A')
        self.write(self.b, 'from-b.txt', b'B')
        self.write(self.a, 'different.txt', b'A version')
        self.write(self.b, 'different.txt', b'B version must stay')
        entries = [self.entry('from-a.txt'), self.entry('from-b.txt', 'B'),
                   self.entry('different.txt', status='不同')]
        to_b = build_diff_fill_records(entries, str(self.a), str(self.b), 'A')
        to_a = build_diff_fill_records(entries, str(self.b), str(self.a), 'B')
        self.assertEqual([r['relative_path'] for r in to_b], ['from-a.txt'])
        self.assertEqual([r['relative_path'] for r in to_a], ['from-b.txt'])
        self.assertEqual(self.copy(to_b, self.a, self.b)[0]['status'], '成功')
        self.assertEqual(self.copy(to_a, self.b, self.a)[0]['status'], '成功')
        self.assertEqual((self.b / 'from-a.txt').read_bytes(), b'A')
        self.assertEqual((self.a / 'from-b.txt').read_bytes(), b'B')
        self.assertEqual((self.a / 'different.txt').read_bytes(), b'A version')
        self.assertEqual((self.b / 'different.txt').read_bytes(), b'B version must stay')

    def test_explicit_scope_does_not_expand_to_hidden_or_other_selected_files(self):
        entries = []
        for name in ['visible.txt', 'hidden.txt', 'also-selected.txt']:
            self.write(self.a, name)
            entries.append(self.entry(name))
        rows = build_diff_fill_records(entries, str(self.a), str(self.b), 'A', indexes=[0, 0, 2])
        self.assertEqual([r['diff_index'] for r in rows], [0, 2])
        self.copy(rows, self.a, self.b)
        self.assertTrue((self.b / 'visible.txt').exists())
        self.assertTrue((self.b / 'also-selected.txt').exists())
        self.assertFalse((self.b / 'hidden.txt').exists())
        self.assertEqual(build_diff_fill_records(entries, str(self.a), str(self.b), 'A', indexes=[]), [])

    def test_existing_different_unverified_and_other_side_are_never_selected(self):
        self.write(self.a, 'existing.txt', b'new')
        self.write(self.b, 'existing.txt', b'precious target')
        self.write(self.a, 'unverified.txt')
        self.write(self.b, 'other-side.txt')
        entries = [self.entry('existing.txt', status='不同'),
                   self.entry('unverified.txt', status='未能验证'), self.entry('other-side.txt', 'B')]
        self.assertEqual(build_diff_fill_records(entries, str(self.a), str(self.b), 'A'), [])
        self.assertEqual((self.b / 'existing.txt').read_bytes(), b'precious target')

    def test_current_existing_target_is_preserved_even_if_absent_from_old_inventory(self):
        self.write(self.a, 'filtered-or-new.txt', b'source')
        entry = self.entry('filtered-or-new.txt')
        self.write(self.b, 'filtered-or-new.txt', b'already exists or was filtered out')
        rows = build_diff_fill_records([entry], str(self.a), str(self.b), 'A')
        self.assertEqual(rows[0]['classification'], EXISTS)
        results = self.copy(rows, self.a, self.b)
        self.assertEqual(results[0]['status'], '跳过')
        self.assertEqual((self.b / 'filtered-or-new.txt').read_bytes(), b'already exists or was filtered out')

    def test_nested_paths_are_preserved_without_an_extra_source_directory_layer(self):
        self.write(self.a, 'photos/2026/picture.jpg', b'photo')
        entry = self.entry('photos/2026/picture.jpg')
        entry['target'] = str(self.base / 'untrusted-target.jpg')
        rows = build_diff_fill_records([entry], str(self.a), str(self.b), 'A')
        self.assertEqual(rows[0]['target'], str(self.b / 'photos/2026/picture.jpg'))
        self.assertEqual(self.copy(rows, self.a, self.b)[0]['status'], '成功')
        self.assertEqual((self.b / 'photos/2026/picture.jpg').read_bytes(), b'photo')
        self.assertFalse((self.b / 'A').exists())
        self.assertFalse((self.base / 'untrusted-target.jpg').exists())

    def test_changed_source_is_not_rebased_at_fill_click(self):
        source = self.write(self.a, 'changed.txt', b'old')
        entry = self.entry('changed.txt')
        source.write_bytes(b'changed since comparison scan')
        with self.assertRaisesRegex(FillSafetyError, '已更改'):
            build_diff_fill_records([entry], str(self.a), str(self.b), 'A')
        self.assertFalse(list(self.b.iterdir()))

    def test_source_identity_is_rechecked_again_by_copy_worker(self):
        source = self.write(self.a, 'changed-after-review.txt', b'old')
        rows = build_diff_fill_records([self.entry('changed-after-review.txt')], str(self.a), str(self.b), 'A')
        source.write_bytes(b'changed after adapter review')
        result = self.copy(rows, self.a, self.b)[0]
        self.assertEqual(result['status'], '失败')
        self.assertIn('已更改', result['reason'])
        self.assertFalse((self.b / 'changed-after-review.txt').exists())

    def test_same_size_and_timestamp_replacement_still_fails_source_identity(self):
        source = self.write(self.a, 'replaced.txt', b'old')
        entry = self.entry('replaced.txt')
        before = os.lstat(source)
        replacement = self.write(self.a, 'replacement.tmp', b'new')
        os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.replace(replacement, source)
        self.assertEqual(source.stat().st_size, before.st_size)
        self.assertEqual(source.stat().st_mtime_ns, before.st_mtime_ns)
        with self.assertRaisesRegex(FillSafetyError, '已更改'):
            build_diff_fill_records([entry], str(self.a), str(self.b), 'A')
        self.assertFalse((self.b / 'replaced.txt').exists())

    def test_missing_or_partial_snapshot_requires_new_comparison(self):
        self.write(self.a, 'unsafe.txt')
        for snapshot in [None, {}, {'size': 7}, {'size': 7, 'mtime_ns': 1, 'ino': 2, 'dev': True}]:
            entry = self.entry('unsafe.txt')
            entry['source_snapshot_a'] = snapshot
            with self.subTest(snapshot=snapshot):
                with self.assertRaisesRegex(FillSafetyError, '无法确认.*上次扫描时相同'):
                    build_diff_fill_records([entry], str(self.a), str(self.b), 'A')

    def test_source_path_must_match_root_and_relative_path(self):
        self.write(self.a, 'safe.txt')
        outside = self.write(self.base, 'outside.txt')
        entry = self.entry('safe.txt')
        entry['path_a'] = str(outside)
        with self.assertRaisesRegex(FillSafetyError, '位置与比较结果不一致'):
            build_diff_fill_records([entry], str(self.a), str(self.b), 'A')
        entry = self.entry('safe.txt')
        entry['rel_path'] = '../outside.txt'
        with self.assertRaises(FillSafetyError):
            build_diff_fill_records([entry], str(self.a), str(self.b), 'A')
        self.assertFalse(list(self.b.iterdir()))

    def test_same_or_nested_roots_are_rejected(self):
        nested = self.a / 'nested'
        nested.mkdir()
        for source, target in [(self.a, self.a), (self.a, nested), (nested, self.a)]:
            with self.subTest(source=source, target=target):
                with self.assertRaises(FillSafetyError):
                    build_diff_fill_records([], str(source), str(target), 'A')

    def test_invalid_scope_and_side_are_rejected(self):
        self.write(self.a, 'safe.txt')
        entry = self.entry('safe.txt')
        for indexes in [[-1], [1], [True], ['0'], 0]:
            with self.subTest(indexes=indexes):
                with self.assertRaises(FillSafetyError):
                    build_diff_fill_records([entry], str(self.a), str(self.b), 'A', indexes)
        with self.assertRaises(FillSafetyError):
            build_diff_fill_records([entry], str(self.a), str(self.b), 'C')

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
        def cleanup():
            if os.path.lexists(path):
                if os.name == 'nt' and not path.is_symlink():
                    os.rmdir(path)
                else:
                    path.unlink()
        self.addCleanup(cleanup)

    def test_source_linked_parent_cannot_import_files_from_outside(self):
        outside = self.base / 'outside'
        outside.mkdir()
        real_file = self.write(outside, 'private.txt')
        self.make_directory_link(self.a / 'escape', outside)
        entry = dict(rel_path=os.path.join('escape', 'private.txt'), status='仅A',
                     path_a=str(self.a / 'escape/private.txt'), path_b='', size_a=real_file.stat().st_size,
                     source_snapshot_a=_snapshot(os.lstat(real_file)))
        with self.assertRaises(FillSafetyError):
            build_diff_fill_records([entry], str(self.a), str(self.b), 'A')
        self.assertFalse((self.b / 'escape/private.txt').exists())

    def test_target_linked_parent_cannot_write_outside(self):
        self.write(self.a, 'escape/new.txt')
        entry = self.entry('escape/new.txt')
        outside = self.base / 'outside'
        outside.mkdir()
        self.make_directory_link(self.b / 'escape', outside)
        with self.assertRaises(FillSafetyError):
            build_diff_fill_records([entry], str(self.a), str(self.b), 'A')
        self.assertFalse((outside / 'new.txt').exists())

    def test_target_leaf_link_is_preserved_as_an_existing_entry(self):
        self.write(self.a, 'existing-link')
        entry = self.entry('existing-link')
        outside = self.base / 'outside'
        outside.mkdir()
        self.make_directory_link(self.b / 'existing-link', outside)
        rows = build_diff_fill_records([entry], str(self.a), str(self.b), 'A')
        self.assertEqual(rows[0]['classification'], EXISTS)
        self.assertEqual(self.copy(rows, self.a, self.b)[0]['status'], '跳过')
        self.assertTrue(os.path.lexists(self.b / 'existing-link'))
        self.assertFalse(list(outside.iterdir()))


if __name__ == '__main__':
    unittest.main()
