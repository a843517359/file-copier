"""Real Qt multi-window workflow using only disposable project fixtures."""
import os
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(os.path.abspath(__file__)).parent
QA = ROOT / '.qa_runtime' / 'parallel-ui'
QA.mkdir(parents=True, exist_ok=True)
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
os.environ['FILE_COPY_TOOL_DATA_DIR'] = str(QA / 'data')
os.environ['FILE_COPY_TOOL_SETTINGS_PATH'] = str(QA / 'settings.ini')

from PyQt6 import sip
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication, QMessageBox
import dedup
from file_identity import snapshot_file
from main import FileCopierWindow
from task_guard import active_tasks
from theme import apply_app_theme


def drain(app, predicate, seconds=15):
    deadline = time.monotonic() + seconds
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.003)
    app.processEvents()
    assert predicate(), 'Parallel Qt workflow timed out'


def main():
    app = QApplication.instance() or QApplication([])
    apply_app_theme(app)
    parent = FileCopierWindow()
    windows = []
    release_reads = threading.Event()
    entered_read = threading.Event()
    real_partial_hash = dedup.compute_partial_hash
    dialogs = []

    def held_read(*args, **kwargs):
        entered_read.set()
        if not release_reads.wait(10):
            raise AssertionError('Read fixture was not released')
        return real_partial_hash(*args, **kwargs)

    def record_dialog(*args, **kwargs):
        dialogs.append(args[2] if len(args) > 2 else str(args))
        return QMessageBox.StandardButton.Ok

    try:
        with tempfile.TemporaryDirectory(prefix='real-windows-', dir=str(QA)) as temp:
            fixture = Path(temp)
            source_a, source_b = fixture / '相册 A', fixture / '相册 B'
            source_a.mkdir()
            source_b.mkdir()
            content = b'parallel verification contents' * 32768
            first, second = source_a / '照片备份.bin', source_b / '照片副本.bin'
            first.write_bytes(content)
            second.write_bytes(content)

            def open_window():
                parent._open_multi_dir_dedup()
                window = parent._multi_dedup_window
                windows.append(window)
                window._add_source_path(str(source_a))
                window._add_source_path(str(source_b))
                return window

            one, two = open_window(), open_window()
            assert one is not two and one in parent.findChildren(dedup.MultiDirDedupWindow)
            with patch('dedup.compute_partial_hash', side_effect=held_read), \
                    patch.object(QMessageBox, 'critical', side_effect=record_dialog), \
                    patch.object(QMessageBox, 'information', side_effect=record_dialog):
                one._start_scan()
                two._start_scan()
                drain(app, lambda: entered_read.is_set() and all(
                    window.hash_thread is not None and window.hash_thread.isRunning()
                    for window in (one, two)))
                # Both windows have real read leases, even if one is waiting
                # for the shared disk budget rather than actively reading.
                assert len(active_tasks()) == 2
                cleanup = dedup.DeleteThread([(str(first), len(content), str(source_a))])
                cleanup.source_snapshots = {str(first): snapshot_file(first)}
                cleanup.run()
                assert cleanup.results[0]['status'] == '失败'
                assert '需要读取以下位置' in cleanup.results[0]['reason']
                assert first.read_bytes() == content

                # Close while actual hashing is pending. The safe wait pumps
                # Qt events, allowing the other window and this timer to run.
                QTimer.singleShot(60, release_reads.set)
                one.close()
                assert one._closing
                assert two._closing is False
                drain(app, lambda: not two._task_is_busy())
                assert len(two.dup_groups) == 1
                assert len(two.dup_groups[0]['files']) == 2
                assert not two._hash_failures
                assert first.read_bytes() == second.read_bytes() == content
                assert not active_tasks()

                three = open_window()
                three._start_scan()
                scanner = three.scan_thread
                assert scanner.wait(5000), 'Scan fixture did not finish'
                # No queued Qt completion has been delivered since start.
                three._cancel_operation()
                drain(app, lambda: not three._task_is_busy())
                assert three.hash_thread is None
                assert '取消' in three.summary_label.text()
                three._start_scan()
                drain(app, lambda: not three._task_is_busy())
                assert len(three.dup_groups) == 1
                assert not dialogs, dialogs
                # Both completed windows now hold the same original evidence,
                # but choose opposite files to retain. The second cleanup must
                # reject its stale keeper after the first cleanup succeeds.
                two._keep_first_all()
                three._keep_last_all()
                assert {row[0] for row in two._get_selected_files()} != {
                    row[0] for row in three._get_selected_files()}
                warnings = []
                with patch.object(two, '_confirm_file_operation', return_value=True), \
                        patch.object(three, '_confirm_file_operation', return_value=True) as second_review, \
                        patch.object(QMessageBox, 'warning', side_effect=lambda *args: warnings.append(args[2])), \
                        patch('dedup.send2trash.send2trash',
                              side_effect=lambda path: os.rename(path, fixture / 'recycled.bin')):
                    two._start_delete()
                    drain(app, lambda: not two._task_is_busy())
                    assert two.last_operation_results[0]['status'] == '成功'
                    assert two.last_operation_results[0]['duplicate_cleanup'] is True
                    assert len(two.last_operation_results[0]['retained_candidates']) == 1
                    three._start_delete()
                    second_review.assert_not_called()
                    assert warnings and '保留' in warnings[-1]
                    assert sum(path.exists() for path in (first, second)) == 1
                    assert (first if first.exists() else second).read_bytes() == content
                assert not active_tasks()
            assert not active_tasks()
    finally:
        release_reads.set()
        for window in windows:
            if not sip.isdeleted(window):
                window.close()
        parent.close()
        app.processEvents()
    print('PASS: two real Qt windows concurrently compare overlapping roots; conflicting cleanup is blocked;')
    print('      closing one leaves the other successful; queued cancellation/restart and stale cross-cleanup are safe.')


if __name__ == '__main__':
    main()
