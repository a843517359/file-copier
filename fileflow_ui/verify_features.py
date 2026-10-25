"""Isolated end-to-end QA for drag, merged comparison/fill and history."""
import os
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(os.path.abspath(__file__)).parent
QA = ROOT / '.qa_runtime'
QA.mkdir(exist_ok=True)
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
os.environ['FILE_COPY_TOOL_DATA_DIR'] = str(QA / 'features-data')
os.environ['FILE_COPY_TOOL_SETTINGS_PATH'] = str(QA / 'features-settings.ini')

from PyQt6.QtCore import QMimeData, QPoint, QPointF, QUrl, Qt
from PyQt6.QtGui import QDragEnterEvent, QDropEvent
from PyQt6.QtWidgets import QApplication, QDialog, QLabel

from main import FileCopierWindow
from fill import FillPlanDialog
from diff import STATUS_ONLY_IN_A, STATUS_ONLY_IN_B, STATUS_CONTENT_DIFF
from operation_history import HistoryStore
from theme import apply_app_theme

PREVIEWS = ROOT / 'previews'


def wait_for(app, predicate):
    deadline = time.monotonic() + 15
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.005)
    app.processEvents()
    assert predicate(), 'Background task timed out'


def drop_directory(app, surface, directory):
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(directory))])
    enter = QDragEnterEvent(QPoint(12, 12), Qt.DropAction.CopyAction, mime,
                           Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(surface, enter)
    assert enter.isAccepted()
    drop = QDropEvent(QPointF(12, 12), Qt.DropAction.CopyAction, mime,
                      Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(surface, drop)
    app.processEvents()
    assert drop.isAccepted()


def main():
    app = QApplication.instance() or QApplication([])
    app.setStyle('Fusion')
    apply_app_theme(app)
    PREVIEWS.mkdir(exist_ok=True)
    qa_root = ROOT / '.qa_runtime' / 'features-ui'
    qa_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='workflow-', dir=str(qa_root)) as temp:
        fixture = Path(temp)
        source, target = fixture / '项目资料', fixture / '资料备份'
        source.mkdir()
        target.mkdir()
        for relative, content in [('新增/设计方案.pdf', b'pdf new content' * 2048),
                                  ('新增/封面.png', b'png new content' * 1024),
                                  ('新增/settings.ini', b'include configuration files'),
                                  ('说明/交付说明.txt', b'existing source content'),
                                  ('一致.txt', b'same content'),
                                  ('素材/图标.png', b'blocked-by-directory')]:
            file = source / relative
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(content)
        preserved = target / '说明' / '交付说明.txt'
        preserved.parent.mkdir()
        preserved.write_bytes(b'keep this different target content')
        (target / '素材' / '图标.png').mkdir(parents=True)
        (target / '补回').mkdir()
        (target / '补回' / '现场记录.txt').write_bytes(b'only in B')
        (target / '一致.txt').write_bytes(b'same content')
        window = FileCopierWindow()
        window.show()
        app.processEvents()
        drop_directory(app, window.src_list.viewport(), source)
        drop_directory(app, window.dest_edit, target)
        assert window._get_source_dirs() == [str(source)]
        assert window.dest_edit.text() == str(target)
        assert not window.scan_results
        window.grab().save(str(PREVIEWS / '16-drag-directories.png'))
        window._open_diff_window()
        merged = window._diff_window
        assert not merged.isWindow()
        assert not hasattr(window, 'fill_btn')
        merged._set_directory('A', str(source))
        merged._set_directory('B', str(target))
        merged._start_compare()
        wait_for(app, lambda: merged.scan_thread is None and merged.compare_thread is None)
        assert sum(row['status'] == STATUS_ONLY_IN_A for row in merged.diff_entries) == 4
        assert sum(row['status'] == STATUS_ONLY_IN_B for row in merged.diff_entries) == 1
        assert sum(row['status'] == STATUS_CONTENT_DIFF for row in merged.diff_entries) == 1
        window.grab().save(str(PREVIEWS / '17-compare-fill-workspace.png'))
        window.resize(1120, 760)
        app.processEvents()
        assert window.width() == 1120 and window.height() == 760
        window.grab().save(str(PREVIEWS / '18-compare-fill-minimum.png'))
        merged.name_filter_edit.setText('新增')

        direction = ['B']
        def accept_preflight(dialog):
            assert dialog.confirm_button.isEnabled()
            source_label = 'A' if direction[0] == 'B' else 'B'
            assert dialog.findChild(QLabel, 'pageTitle').text() == f'从 {source_label} 补到 {direction[0]}'
            dialog.show()
            app.processEvents()
            name = '19-fill-preflight.png' if direction[0] == 'B' else '24-fill-reverse-preflight.png'
            dialog.grab().save(str(PREVIEWS / name))
            dialog.hide()
            return QDialog.DialogCode.Accepted

        with patch.object(FillPlanDialog, 'exec', accept_preflight):
            merged._start_fill('A')
            wait_for(app, lambda: merged.fill_thread is None)
        assert len(merged._last_fill_results) == 3
        assert all(row['status'] == '成功' for row in merged._last_fill_results)
        assert preserved.read_bytes() == b'keep this different target content'
        assert (target / '素材' / '图标.png').is_dir()
        for relative in ['新增/设计方案.pdf', '新增/封面.png', '新增/settings.ini']:
            assert (target / relative).read_bytes() == (source / relative).read_bytes()
        assert not list(target.rglob('*.part'))
        first_id = merged._fill_history_id
        first_task = HistoryStore().get_task(first_id)
        assert first_task['counts']['成功'] == 3
        assert first_task['target_dir'] == str(target)
        merged.name_filter_edit.clear()
        merged._set_filter(STATUS_ONLY_IN_B)
        direction[0] = 'A'
        with patch.object(FillPlanDialog, 'exec', accept_preflight):
            merged._start_fill('B')
            wait_for(app, lambda: merged.fill_thread is None)
        assert len(merged._last_fill_results) == 1
        assert merged._last_fill_results[0]['status'] == '成功'
        assert (source / '补回' / '现场记录.txt').read_bytes() == b'only in B'
        assert (target / '补回' / '现场记录.txt').read_bytes() == b'only in B'
        assert HistoryStore().get_task(first_id) == first_task
        task_id = merged._fill_history_id
        assert task_id != first_id
        assert HistoryStore().get_task(task_id)['counts']['成功'] == 1
        assert HistoryStore().get_task(task_id)['target_dir'] == str(source)
        window.resize(1320, 900)
        merged.fill_history_btn.click()
        app.processEvents()
        assert window.workspace_stack.currentWidget() is window._history_window
        assert window._history_window._current_task['id'] == task_id
        window.grab().save(str(PREVIEWS / '20-history-detail.png'))
        window._history_window.show_list()
        app.processEvents()
        window.grab().save(str(PREVIEWS / '21-history-list.png'))
        window.resize(1120, 760)
        app.processEvents()
        window.grab().save(str(PREVIEWS / '22-history-workspace-minimum.png'))
        window.close()
        # A new store and a new app window must still see the completed task.
        reopened = FileCopierWindow()
        reopened._open_history_window(task_id)
        assert reopened._history_window._current_task['id'] == task_id
        reopened.close()
    print('PASS: actual drag events, embedded compare/fill navigation, one scan and both fill directions,')
    print('      filtered scope, exact contents, retained targets/sources, immutable history and minimum layouts.')


if __name__ == '__main__':
    main()
