"""Reproducible offscreen UI captures and a real, isolated copy smoke check.

Run from this directory: py -3.9 verify_ui.py
Only generated temporary files are used for copy operations.
"""
import os
import sys
from pathlib import Path
import tempfile
import time
from unittest.mock import patch

ROOT = Path(os.path.abspath(__file__)).parent
QA = ROOT / '.qa_runtime'
QA.mkdir(exist_ok=True)
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
os.environ['FILE_COPY_TOOL_DATA_DIR'] = str(QA / 'data')
os.environ['FILE_COPY_TOOL_SETTINGS_PATH'] = str(QA / 'settings.ini')

from PyQt6.QtWidgets import QApplication, QMessageBox, QDialog
from PyQt6.QtCore import Qt, QCoreApplication, QEvent
from main import FileCopierWindow, ConflictDialog, CopyThread
from dedup import MultiDirDedupWindow, DuplicateDialog
from diff import DiffWindow
from rename import RenameWindow, RenamePreviewDialog
from theme import apply_app_theme
from copy_preflight import build_copy_plan, CopyPlanDialog
from operation_results import OperationResultsDialog
from recent_dirs import create_directory_dialog, remember_directory
sys.excepthook = sys.__excepthook__


def wait_until(app, condition, seconds=15):
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() >= deadline:
            raise AssertionError('Background operation timed out')
        app.processEvents()
        time.sleep(0.005)
    app.processEvents()


def main():
    app = QApplication([])
    apply_app_theme(app)
    previews = ROOT / 'previews'
    previews.mkdir(exist_ok=True)

    def capture(widget, name):
        widget.show()
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
        assert widget.grab().save(str(previews / (name + '.png')))

    windows = []
    with tempfile.TemporaryDirectory(prefix='ui-smoke-', dir=str(QA)) as temporary:
        workspace = Path(temporary)
        source = workspace / '项目资料'
        source_b = workspace / '相机素材'
        destination = workspace / '归档输出'
        for directory in (source, source_b, destination):
            directory.mkdir()
        samples = [('项目说明.txt', b'FileFlow copy verification\n' * 512),
                   ('设计方案.pdf', b'example document\n' * 2048),
                   ('素材/封面.png', b'example image\n' * 1024),
                   ('素材/备份.png', b'example image\n' * 1024)]
        for name, data in samples:
            target = source / name
            target.parent.mkdir(exist_ok=True)
            target.write_bytes(data)
        (source_b / '拍摄记录.txt').write_bytes(b'camera notes\n' * 256)

        window = FileCopierWindow()
        windows.append(window)
        capture(window, '01-copy-empty')
        window.resize(1120, 760)
        capture(window, '01-copy-minimum')
        window.resize(1320, 900)
        window._add_source_path(str(source))
        window._add_source_path(str(source_b))
        window._set_dest_dir(str(destination))
        window.scan_btn.click()
        wait_until(app, lambda: window.scan_thread is None)
        assert len(window.scan_results) == 5
        assert not window.table._fileflow_empty_state.isVisible()
        window.deselect_all_btn.click()
        assert not window.copy_btn.isEnabled()
        window.filter_edit.setText('.png')
        window.filter_select_btn.click()
        assert len(window._get_current_checked()) == 2
        window.filter_clear_btn.click()
        window.select_all_btn.click()
        assert len(window._get_current_checked()) == 5

        # Drive the real button and background thread; suppress only the final
        # informational message, as no destructive operation is involved.
        review = CopyPlanDialog(build_copy_plan(window._get_files_for_copy(), str(destination),
                                                CopyThread.resolve_file_entry), window)
        capture(review, '11-copy-preflight')
        review.close()
        duplicate_plan = build_copy_plan(window._get_files_for_copy(), str(destination),
                                         CopyThread.resolve_file_entry)
        duplicate_plan['verify_duplicates'] = True
        verified_review = CopyPlanDialog(duplicate_plan, window)
        capture(verified_review, '27-copy-verified-preflight')
        verified_review.close()
        with patch.object(QMessageBox, 'information', return_value=QMessageBox.StandardButton.Ok), \
                patch('main.CopyPlanDialog.exec', return_value=QDialog.DialogCode.Accepted):
            window.copy_btn.click()
            wait_until(app, lambda: window.copy_thread is None)
        for path, size, source_dir in window.scan_results:
            expected = destination / Path(source_dir).name / Path(path).relative_to(source_dir)
            assert expected.read_bytes() == Path(path).read_bytes()
        assert all(window.table.item(row, 4).text() == '已复制'
                   for row in range(window.table.rowCount()))
        assert window.scan_btn.isEnabled() and window.copy_btn.isEnabled()
        capture(window, '02-copy-complete')
        report = OperationResultsDialog('上次复制结果', window._last_copy_report, window)
        capture(report, '12-copy-results')
        report.close()

        # Exercise standalone tool navigation and the embedded comparison page.
        for button in (window.multi_dir_btn, window.rename_btn, window.diff_btn):
            button.click()
            app.processEvents()
        children = [child for child in app.topLevelWidgets() if child is not window]
        for child in children:
            child.close()

        multi = MultiDirDedupWindow()
        windows.append(multi)
        capture(multi, '03-dedup-empty')
        multi._add_source_path(str(source))
        multi._add_source_path(str(source_b))
        multi.scan_btn.click()
        wait_until(app, lambda: multi.scan_thread is None and multi.hash_thread is None)
        assert len(multi.dup_groups) == 1
        multi._keep_first_all()
        assert len(multi._get_selected_files()) == 1
        capture(multi, '04-dedup-results')
        multi.resize(1060, 780)
        capture(multi, '04-dedup-minimum')

        files = [(str(source / name), len(data), (source / name).stat().st_mtime)
                 for name, data in samples]
        rename = RenameWindow()
        windows.append(rename)
        rename.target_dir = str(source)
        rename.dir_edit.setText(str(source))
        rename._on_scan_finished(files)
        rename.pattern_edit.setText('{parent}_{idx}{ext}')
        capture(rename, '05-rename')
        rename.resize(1060, 760)
        capture(rename, '05-rename-minimum')
        preview = RenamePreviewDialog(files, '{parent}_{idx}{ext}', str(source))
        windows.append(preview)
        capture(preview, '06-rename-preview')

        diff = DiffWindow()
        windows.append(diff)
        capture(diff, '07-diff')
        diff.resize(1060, 760)
        capture(diff, '07-diff-minimum')

        duplicate = DuplicateDialog(
            [{'hash': 'sample-content-hash', 'files': [(0, '素材/封面.png', 14336),
                                                     (1, '素材/备份.png', 14336)]}],
            str(source), 4, {0, 1})
        windows.append(duplicate)
        capture(duplicate, '08-duplicate-dialog')
        conflicts = [(str(source / '项目说明.txt'), str(destination / '项目说明.txt'), 1024, True),
                     (str(source / '设计方案.pdf'), str(destination / '设计方案.pdf'), 2048, False)]
        conflict = ConflictDialog(conflicts, str(source), str(destination))
        windows.append(conflict)
        assert conflict._combos[0].currentIndex() == ConflictDialog.ACTION_SKIP
        assert conflict._combos[1].currentIndex() == ConflictDialog.ACTION_RENAME
        capture(conflict, '09-conflict-dialog')
        conflict.resize(880, 560)
        capture(conflict, '09-conflict-minimum')

        remember_directory(str(source))
        remember_directory(str(source_b))
        picker = create_directory_dialog(window, '选择来源文件夹（可多选）', True,
                                         str(workspace))
        windows.append(picker)
        picker.resize(900, 600)
        assert picker.labelText(picker.DialogLabel.Accept) == '选择文件夹'
        assert getattr(app, '_fileflow_translator', None) is not None
        capture(picker, '26-folder-picker')

        for widget in windows:
            widget.close()
        app.processEvents()
    print('PASS: multi-source scan, selection/filter buttons, real copy, contents/status,')
    print('      tool navigation, duplicate selection, dialogs and default conflict actions.')
    print('Screenshots:', previews)


if __name__ == '__main__':
    main()
