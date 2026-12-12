"""Relative-path directory fill: copy missing files without replacing any target."""
import ctypes
import ntpath
import os
import stat
import tempfile
import threading
import time
from contextlib import contextmanager, ExitStack

from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QLineEdit, QTableWidget, QTableWidgetItem, QHeaderView, QAbstractItemView,
    QComboBox, QProgressBar, QMessageBox, QDialog,
)

from copy_preflight import CopyPlanDialog, available_space
from operation_results import describe_file_error, summarize_results, OperationResultsDialog
from recent_dirs import select_directory
from theme import make_header, card, icon, style_table, attach_empty_state
from utils import format_size
from task_guard import reserve_paths, TaskConflictError
from transfer_journal import TransferJournal

MISSING = '缺失'
EXISTS = '已存在'
CONFLICT = '路径冲突'
EXCLUDED = '已排除'
_CLASSIFICATION_TEXT = {MISSING: '待补齐', EXISTS: '已存在', CONFLICT: '位置被占用', EXCLUDED: '不参与处理'}


class FillSafetyError(ValueError):
    pass


def _is_reparse(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & 0x400)


def _components(path):
    """Absolute ancestors, starting at the filesystem root."""
    path = os.path.abspath(path)
    chain = [path]
    while True:
        parent = os.path.dirname(path)
        if parent == path:
            break
        chain.append(parent)
        path = parent
    return list(reversed(chain))


def _check_chain(path, allow_missing=False, final_directory=True):
    for component in _components(path):
        try:
            info = os.lstat(component)
        except FileNotFoundError:
            if allow_missing:
                return
            raise
        if _is_reparse(info):
            raise FillSafetyError('这个位置指向其他文件或文件夹，不参与处理。请直接选择原文件夹：' + component)
        if component != os.path.abspath(path) or final_directory:
            if not stat.S_ISDIR(info.st_mode):
                raise FillSafetyError('需要创建文件夹的位置已有同名文件，无法补齐：' + component)


def validate_roots(source, target):
    if not str(source).strip() or not str(target).strip():
        raise FillSafetyError('请先选择文件夹 A 和 B。将从 A 复制缺少的文件到 B。')
    for value in (source, target):
        if str(value).replace('/', '\\').startswith(('\\\\?\\', '\\\\.\\')):
            raise FillSafetyError('无法使用这个地址，请从文件夹选择窗口重新选择磁盘或共享文件夹。')
    source, target = os.path.abspath(source), os.path.abspath(target)
    _check_chain(source)
    _check_chain(target, allow_missing=True)
    left, right = os.path.normcase(os.path.realpath(source)), os.path.normcase(os.path.realpath(target))
    try:
        common = os.path.commonpath([left, right])
    except ValueError:
        common = None
    if common in (left, right):
        raise FillSafetyError('A、B 不能是同一个文件夹，也不能一个放在另一个里面。请重新选择。')
    return source, target


def validated_relative(relative):
    value = str(relative)
    # Reject Windows drive/UNC syntax even while tests run on another platform.
    if (not value or '\x00' in value or os.path.isabs(value) or ntpath.isabs(value)
            or ntpath.splitdrive(value)[0]):
        raise FillSafetyError('文件在所选文件夹中的位置不正确，请重新扫描：' + value)
    parts = value.replace('\\', '/').split('/')
    if any(part in ('', '.', '..') or ':' in part for part in parts):
        raise FillSafetyError('文件位置为空或指向了所选文件夹之外，请重新扫描：' + value)
    return os.path.join(*parts)


def _joined(root, relative):
    relative = validated_relative(relative)
    result = os.path.abspath(os.path.join(root, relative))
    if os.path.commonpath([os.path.normcase(root), os.path.normcase(result)]) != os.path.normcase(root):
        raise FillSafetyError('文件不在所选文件夹内，请重新扫描。')
    return result


def _snapshot(info):
    return dict(size=info.st_size, mtime_ns=info.st_mtime_ns,
                ino=info.st_ino, dev=info.st_dev)


def _same_snapshot(expected, info):
    return expected and all(expected.get(key) == value for key, value in _snapshot(info).items())


def _source_info(source, path, expected=None):
    _check_chain(os.path.dirname(path))
    if os.path.commonpath([os.path.normcase(os.path.realpath(path)),
                           os.path.normcase(os.path.realpath(source))]) != os.path.normcase(os.path.realpath(source)):
        raise FillSafetyError('要复制的文件已移出所选文件夹，请重新扫描。')
    info = os.lstat(path)
    if _is_reparse(info) or not stat.S_ISREG(info.st_mode):
        raise FillSafetyError('要复制的位置不是普通文件，或指向了其他位置，未复制。请直接选择原文件所在文件夹。')
    if expected and not _same_snapshot(expected, info):
        raise FillSafetyError('要复制的文件已更改，请重新扫描后再补齐。')
    return info


def target_classification(target_root, relative, *, strict_parent=False):
    target = _joined(target_root, relative)
    try:
        _check_chain(os.path.dirname(target), allow_missing=True)
    except (OSError, FillSafetyError) as error:
        if strict_parent:
            raise
        return CONFLICT, str(error)
    if os.path.lexists(target):
        try:
            info = os.lstat(target)
        except OSError as error:
            return CONFLICT, describe_file_error(error)
        if stat.S_ISDIR(info.st_mode) and not _is_reparse(info):
            return CONFLICT, '要保存文件的位置已有同名文件夹，无法补齐。'
        return EXISTS, '要保存的位置已存在，保留原有文件或链接，不再比较内容。'
    return MISSING, '要保存的位置还没有这个文件，可以补齐。'


class FillScanThread(QThread):
    progress = pyqtSignal(str)
    completed = pyqtSignal(list, bool, list)

    def __init__(self, source, target, parent=None):
        super().__init__(parent)
        self.source, self.target = source, target
        self._cancel = threading.Event()
        self.records = []
        self.errors = []

    def cancel(self):
        self._cancel.set()

    def run(self):
        reservation = None
        try:
            source, target = validate_roots(self.source, self.target)
            reservation = reserve_paths(read_paths=[source, target], owner='文件夹补齐', operation='检查缺少的文件')
            pending = [source]
            while pending and not self._cancel.is_set():
                directory = pending.pop()
                try:
                    _check_chain(directory)
                    with os.scandir(directory) as iterator:
                        entries = sorted(iterator, key=lambda entry: entry.name.casefold())
                    for entry in entries:
                        if self._cancel.is_set():
                            break
                        relative = os.path.relpath(entry.path, source)
                        record = dict(path=entry.path, target=_joined(target, relative),
                                      relative_path=relative, size=0, selected=False)
                        try:
                            # Windows DirEntry.stat may omit ino/dev; use the same
                            # identity-bearing stat API as the execution checks.
                            info = os.lstat(entry.path)
                            if _is_reparse(info):
                                record.update(classification=EXCLUDED, reason='这个位置指向其他文件或文件夹，已跳过。请直接选择原文件所在文件夹。')
                            elif stat.S_ISDIR(info.st_mode):
                                pending.append(entry.path)
                                continue
                            elif not stat.S_ISREG(info.st_mode):
                                record.update(classification=EXCLUDED, reason='这不是可复制的普通文件，已跳过。')
                            else:
                                classification, reason = target_classification(target, relative)
                                record.update(size=info.st_size, source_snapshot=_snapshot(info),
                                              classification=classification, reason=reason,
                                              selected=classification == MISSING)
                        except (OSError, FillSafetyError) as error:
                            record.update(classification=EXCLUDED, reason=describe_file_error(error)
                                          if isinstance(error, OSError) else str(error))
                        self.records.append(record)
                    self.progress.emit(f'已检查 {len(self.records):,} 项 · {directory}')
                except (OSError, FillSafetyError) as error:
                    self.errors.append(directory + '：' + str(error))
        except Exception as error:
            self.errors.append(str(error))
        finally:
            if reservation:
                reservation.release()
            self.completed.emit(self.records, self._cancel.is_set(), self.errors)


@contextmanager
def _pinned_directories(paths):
    """On Windows, deny directory deletion while validating and writing.

    Each handle opens the reparse point itself and checks its attributes. This
    closes the common junction-swap window between checking and opening a file.
    POSIX uses O_NOFOLLOW directory handles for component validation.
    """
    handles = []
    seen = set()
    try:
        for path in paths:
            for component in _components(path):
                key = os.path.normcase(component)
                if key in seen:
                    continue
                seen.add(key)
                _check_chain(component)
                if os.name == 'nt':
                    from ctypes import wintypes
                    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
                    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                                   ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                                   wintypes.HANDLE]
                    kernel.CreateFileW.restype = wintypes.HANDLE
                    handle = kernel.CreateFileW(component, 0x80, 3, None, 3, 0x02200000, None)
                    if handle == ctypes.c_void_p(-1).value:
                        raise ctypes.WinError(ctypes.get_last_error())
                    handles.append(('win', handle))
                    class AttributeInfo(ctypes.Structure):
                        _fields_ = [('attributes', wintypes.DWORD), ('tag', wintypes.DWORD)]
                    info = AttributeInfo()
                    kernel.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                                   ctypes.c_void_p, wintypes.DWORD]
                    if not kernel.GetFileInformationByHandleEx(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
                        raise ctypes.WinError(ctypes.get_last_error())
                    if info.attributes & 0x400:
                        raise FillSafetyError('文件夹现在指向了其他位置，已停止。请重新选择原文件夹：' + component)
                else:
                    descriptor = os.open(component, os.O_RDONLY | os.O_DIRECTORY | getattr(os, 'O_NOFOLLOW', 0))
                    handles.append(('fd', descriptor))
                _check_chain(component)
        yield
    finally:
        for kind, handle in reversed(handles):
            if kind == 'win':
                from ctypes import wintypes
                kernel.CloseHandle.argtypes = [wintypes.HANDLE]
                kernel.CloseHandle(handle)
            else:
                os.close(handle)


@contextmanager
def _create_parents(target_root, parent):
    # Create one level at a time, checking each existing component before use.
    with ExitStack() as stack:
        for component in _components(parent):
            if not os.path.lexists(component):
                try:
                    os.mkdir(component)
                except FileExistsError:
                    pass
            _check_chain(component)
            stack.enter_context(_pinned_directories([component]))
        yield


def _commit_missing(temporary, target):
    """Both supported commits fail if *any* target entry already exists."""
    if os.name == 'nt':
        os.rename(temporary, target)
    else:
        os.link(temporary, target, follow_symlinks=False)


def copy_missing_file(source_root, target_root, record, cancelled=lambda: False, *, on_commit=None):
    relative = validated_relative(record.get('relative_path', ''))
    source = _joined(source_root, relative)
    target = _joined(target_root, relative)
    if cancelled():
        return '未处理', '操作已取消。'
    validate_roots(source_root, target_root)
    info = _source_info(source_root, source, record.get('source_snapshot'))
    classification, reason = target_classification(target_root, relative)
    if classification == EXISTS:
        return '跳过', reason
    if classification == CONFLICT:
        raise FillSafetyError(reason)
    parent = os.path.dirname(target)
    # Pin existing ancestors before creating missing destination directories.
    nearest = parent
    while not os.path.lexists(nearest):
        nearest = os.path.dirname(nearest)
    temporary = None
    committed = False
    with _pinned_directories([os.path.dirname(source), nearest]):
        with _create_parents(target_root, parent):
            try:
                descriptor, temporary = tempfile.mkstemp(prefix='.fileflow-fill-', suffix='.part', dir=parent)
                flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0)
                with os.fdopen(descriptor, 'wb') as output:
                    with os.fdopen(os.open(source, flags), 'rb') as input_file:
                        if not _same_snapshot(_snapshot(info), os.fstat(input_file.fileno())):
                            raise FillSafetyError('打开时发现要复制的文件已更改，请重新扫描。')
                        while True:
                            if cancelled():
                                return '未处理', '操作已取消，这个文件没有复制到目标位置，复制时的临时文件已清理。'
                            chunk = input_file.read(1024 * 1024)
                            if not chunk:
                                break
                            output.write(chunk)
                        output.flush()
                        os.fsync(output.fileno())
                        if not _same_snapshot(_snapshot(info), os.fstat(input_file.fileno())):
                            raise FillSafetyError('文件在复制时发生更改，未保存到目标位置。请重新扫描后再补齐。')
                _source_info(source_root, source, _snapshot(info))
                _check_chain(parent)
                if cancelled():
                    return '未处理', '操作已取消，这个文件没有复制到目标位置，复制时的临时文件已清理。'
                os.utime(temporary, ns=(info.st_atime_ns, info.st_mtime_ns))
                committed_snapshot = _snapshot(os.lstat(temporary)) if on_commit is not None else None
                try:
                    _commit_missing(temporary, target)
                    committed = True
                    # POSIX link commits first; cleanup failures must not turn a
                    # successfully committed file into a misleading skipped row.
                    if os.name == 'nt':
                        temporary = None
                except OSError as error:
                    if os.path.lexists(target):
                        return '跳过', '复制时发现目标位置已有文件或文件夹，已保留原有内容。'
                    raise error
                if on_commit is not None:
                    on_commit(committed_snapshot)
                return '成功', '已按原文件夹结构补齐，已有文件均已保留。'
            finally:
                if temporary is not None:
                    try:
                        os.unlink(temporary)
                    except FileNotFoundError:
                        pass
                    except OSError as error:
                        if committed:
                            return '成功', '文件已补齐；临时副本清理失败：' + describe_file_error(error)
                        raise


class FillCopyThread(QThread):
    progress = pyqtSignal(int, int)
    file_result = pyqtSignal(dict)
    completed = pyqtSignal(list, bool)

    def __init__(self, source, target, records, parent=None, history_context=None):
        super().__init__(parent)
        self.source, self.target = source, target
        self.records = [dict(row) for row in records]
        self.results = []
        self._cancel = threading.Event()
        self.history_context = history_context
        self.operation_id = ''
        self.history_error = ''
        self.journal = None
        if history_context is not None:
            options = {'source_dir': self.source, 'target_dir': self.target}
            if history_context.get('source_side') in ('A', 'B'):
                options['source_side'] = history_context['source_side']
            self.journal = TransferJournal('目录补齐', source_dirs=[source], target_dir=target,
                started_at=history_context.get('started_at'), parent_id=history_context.get('parent_id'),
                options=options)

    def cancel(self):
        self._cancel.set()

    def run(self):
        try:
            with reserve_paths(read_paths=[self.source], write_paths=[self.target], owner='文件夹比较与补齐', operation='补齐文件'):
                if self.journal:
                    self.journal.begin(self.records)
                self._run_reserved()
        except Exception as error:
            for entry in self.records:
                result = dict(entry, status='未处理' if self._cancel.is_set() else '失败', reason=str(error))
                self.results.append(result)
                self.file_result.emit(result)
            self._persist_history()
            self.completed.emit(self.results, self._cancel.is_set())

    def _run_reserved(self):
        handled = 0
        for index, entry in enumerate(self.records):
            result = dict(entry)
            try:
                relative = validated_relative(entry.get('relative_path', ''))
                result.update(path=_joined(self.source, relative), target=_joined(self.target, relative))
                status, reason = copy_missing_file(self.source, self.target, entry, self._cancel.is_set,
                    on_commit=lambda snapshot: result.update(target_snapshot=snapshot))
                result.update(status=status, reason=reason)
            except Exception as error:
                result.update(status='未处理' if self._cancel.is_set() else '失败',
                              reason='操作已取消。' if self._cancel.is_set() else
                              (describe_file_error(error) if isinstance(error, OSError) else str(error)))
            self.results.append(result)
            if self.journal:
                self.journal.record(result)
            self.file_result.emit(result)
            if result['status'] != '未处理':
                handled += 1
            self.progress.emit(handled, len(self.records))
        self._persist_history()
        self.completed.emit(self.results, self._cancel.is_set())

    def _persist_history(self):
        if self.history_context is not None:
            # Persist before completion, even if the GUI closes before its
            # queued completed signal is delivered.
            try:
                from operation_history import record_operation
                self.operation_id = record_operation('目录补齐', self.results,
                    source_dirs=[self.source], target_dir=self.target,
                    cancelled=self._cancel.is_set(),
                    parent_id=self.history_context.get('parent_id'),
                    started_at=self.history_context.get('started_at'),
                    options=self.journal.metadata['options'], transfer_id=self.journal.id) or ''
                if not self.operation_id:
                    self.history_error = '文件处理结果已生成，但操作历史未能保存。请检查软件数据文件夹是否允许写入。'
            except Exception as error:
                self.history_error = '文件处理结果已生成，但操作记录未能保存。请检查软件数据文件夹是否允许写入。\n系统提示：' + str(error)
            finally:
                self.journal.close(saved=bool(self.operation_id))


def build_fill_plan(source, target, records, *, cancelled=lambda: False):
    source, target = validate_roots(source, target)
    checked = []
    for row in records:
        if cancelled():
            raise InterruptedError('已取消补齐检查。')
        result = dict(row)
        try:
            relative = validated_relative(row.get('relative_path', ''))
            origin, destination = _joined(source, relative), _joined(target, relative)
            info = _source_info(source, origin, row.get('source_snapshot'))
            classification, reason = target_classification(target, relative)
            result.update(path=origin, target=destination, size=info.st_size,
                          classification=classification, reason=reason)
        except (OSError, FillSafetyError) as error:
            result.update(classification=CONFLICT, reason=str(error))
        checked.append(result)
    return summarize_fill_plan(target, checked)


def summarize_fill_plan(target, records):
    """Use the observations from this preflight. Copy still validates each file."""
    required = sum(row['size'] for row in records if row['classification'] == MISSING)
    plan = dict(files=records, destination=target, count=len(records),
                required_bytes=required, total_bytes=required, existing_count=0,
                skipped_count=sum(row['classification'] == EXISTS for row in records),
                hidden_selected=0, handle_conflicts=False,
                examples=[(row.get('path', ''), row.get('target', '')) for row in records[:20]],
                errors=[], free_bytes=None,
                invalid_records=[row['reason'] for row in records if row['classification'] == CONFLICT])
    try:
        plan['free_bytes'] = available_space(target)
    except OSError as error:
        plan['errors'].append(describe_file_error(error))
    plan['enough_space'] = plan['free_bytes'] is not None and plan['required_bytes'] <= plan['free_bytes']
    return plan


def style_fill_button(button, source_label):
    """Match the source folder's color in both the list and confirmation."""
    button.setProperty('role', 'primary')
    normal, hover, disabled, ink = (
        ('#087F72', '#05695E', '#DEF0EC', '#547A74') if source_label == 'A' else
        ('#3468C5', '#2858AC', '#E4ECFA', '#587098'))
    button.setStyleSheet(
        f'QPushButton[role="primary"] {{ background:{normal}; border-color:{normal}; color:white; }}'
        f'QPushButton[role="primary"]:hover {{ background:{hover}; border-color:{hover}; }}'
        f'QPushButton[role="primary"]:disabled {{ background:{disabled}; border-color:{disabled}; color:{ink}; }}')


class FillPlanDialog(CopyPlanDialog):
    def __init__(self, plan, parent=None):
        # The fill scope distinguishes selected files from all filtered results.
        # Only the former are necessarily checked, unlike a standard copy plan.
        scope = plan.get('scope_description')
        super().__init__(dict(plan, hidden_selected=0) if scope else plan, parent)
        self.plan = plan
        source_label = plan.get('source_label', 'A')
        target_label = plan.get('target_label', 'B')
        self.setWindowTitle('FileFlow · 补齐前确认')
        self.confirm_button.setText(f'从 {source_label} 补到 {target_label}')
        style_fill_button(self.confirm_button, source_label)
        for _ in range(2):
            previous = self.layout().takeAt(0).widget()
            previous.setParent(None)
            previous.deleteLater()
        self.layout().insertWidget(0, make_header('补齐前确认', f'从 {source_label} 补到 {target_label}',
            f'按原文件夹结构复制缺少的文件，{source_label} 中的文件不变。'
            f'{target_label} 中同一位置已有文件或链接时会跳过，即使内容不同也不覆盖。'))
        invalid = len(plan['invalid_records'])
        actual = max(0, plan['count'] - plan['skipped_count'] - invalid)
        free = format_size(plan['free_bytes']) if plan['free_bytes'] is not None else '无法读取'
        metrics = QHBoxLayout()
        metrics.setSpacing(8)
        for name, value, color in [
                ('实际待补齐', f'{actual:,} 个文件', '#087667' if source_label == 'A' else '#315FB8'),
                ('预计写入', format_size(plan['required_bytes']), '#142B43'),
                (f'{target_label} 剩余空间', free, '#142B43' if plan['enough_space'] else '#B04038'),
                ('已存在，跳过', f"{plan['skipped_count']:,} 项", '#586D82'),
                ('无法执行', f'{invalid:,} 项', '#B04038' if invalid else '#586D82')]:
            tile, content = card('')
            content.setContentsMargins(12, 10, 12, 10)
            content.setSpacing(4)
            caption = QLabel(name)
            caption.setObjectName('muted')
            number = QLabel(value)
            number.setStyleSheet(f'color:{color}; font-size:16px; font-weight:600;')
            content.addWidget(caption)
            content.addWidget(number)
            metrics.addWidget(tile, 1)
        self.layout().insertLayout(1, metrics)
        if scope:
            note = QLabel('处理范围：' + scope)
            note.setTextFormat(Qt.TextFormat.PlainText)
            note.setWordWrap(True)
            note.setStyleSheet('color:#455E76;')
            if plan['hidden_selected']:
                note.setStyleSheet('background:#FFF4E0; color:#804B06; padding:10px; border-radius:8px;')
            self.layout().insertWidget(2, note)
        table = self.findChild(QTableWidget)
        table.setHorizontalHeaderLabels([f'{source_label}  ·  来源文件', f'{target_label}  ·  保存位置'])
        if plan['invalid_records']:
            issue = QLabel(f"{len(plan['invalid_records'])} 项当前无法执行，将在结果中记录为失败：\n" +
                           '\n'.join(plan['invalid_records'][:3]))
            issue.setWordWrap(True)
            issue.setTextFormat(Qt.TextFormat.PlainText)
            issue.setStyleSheet('color:#B65349;')
            self.layout().insertWidget(3 if scope else 2, issue)


class FillWindow(QMainWindow):
    history_requested = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle('FileFlow · 文件夹补齐')
        self.setMinimumSize(1000, 730)
        self.resize(1200, 870)
        self.records = []
        self.results = []
        self._scan_roots = None
        self._worker = None
        self._parent_id = None
        self._history_id = ''
        self._last_cancelled = False
        self._pending_close = False
        workspace = QWidget()
        workspace.setObjectName('workspace')
        self.setCentralWidget(workspace)
        layout = QVBoxLayout(workspace)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)
        layout.addWidget(make_header('文件整理', '文件夹补齐',
                                    '从 A 补到 B，保留原文件夹结构。A 中的文件不变，B 已有内容全部保留。'))
        folder_card, folder_layout = card('1  选择文件夹', '可直接拖入文件夹。更换文件夹或交换 A、B 后，需要重新扫描。')
        self.source_edit = self._directory_edit('文件夹 A：从这里复制文件')
        self.target_edit = self._directory_edit('文件夹 B：把缺少的文件补到这里')
        self.source_edit.setProperty('directoryDropLabel', '来源文件夹 A')
        self.target_edit.setProperty('directoryDropLabel', '目标文件夹 B')
        self.directory_buttons = []
        for label, edit in [('A 来源', self.source_edit), ('B 目标', self.target_edit)]:
            line = QHBoxLayout()
            tag = QLabel(label)
            tag.setFixedWidth(56)
            line.addWidget(tag)
            line.addWidget(edit, 1)
            button = QPushButton('选择文件夹')
            button.setIcon(icon('folder'))
            button.clicked.connect(lambda checked=False, field=edit: self._browse(field))
            line.addWidget(button)
            self.directory_buttons.append(button)
            folder_layout.addLayout(line)
        direction = QHBoxLayout()
        self.scope_label = QLabel('从 A 补到 B，只复制 B 中缺少的文件')
        self.scope_label.setToolTip('B 中同一位置已有文件、文件夹或链接时不会覆盖。指向其他位置的文件链接或文件夹联接不参与处理；普通 .lnk 快捷方式文件不属于这类链接。')
        self.scope_label.setObjectName('muted')
        direction.addWidget(self.scope_label, 1)
        self.swap_button = QPushButton('交换 A / B')
        self.swap_button.clicked.connect(self._swap)
        direction.addWidget(self.swap_button)
        self.scan_button = QPushButton('查找缺少的文件')
        self.scan_button.clicked.connect(self._scan)
        direction.addWidget(self.scan_button)
        folder_layout.addLayout(direction)
        layout.addWidget(folder_card)
        self.summary_label = QLabel('2  扫描后会自动勾选 B 中缺少的文件')
        self.summary_label.setObjectName('sectionTitle')
        layout.addWidget(self.summary_label)
        filters = QHBoxLayout()
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText('搜索文件名或所在文件夹')
        self.search_edit.textChanged.connect(self._filter)
        filters.addWidget(self.search_edit, 1)
        self.filter_combo = QComboBox()
        self.filter_combo.addItem('全部', '全部')
        for key in (MISSING, EXISTS, CONFLICT, EXCLUDED):
            self.filter_combo.addItem(_CLASSIFICATION_TEXT[key], key)
        self.filter_combo.addItem('仅看已勾选', '仅已勾选')
        self.filter_combo.currentTextChanged.connect(self._filter)
        filters.addWidget(self.filter_combo)
        self.select_button = QPushButton('勾选全部待补齐')
        self.select_button.clicked.connect(lambda: self._select_missing(True))
        filters.addWidget(self.select_button)
        self.clear_button = QPushButton('取消全部勾选')
        self.clear_button.clicked.connect(lambda: self._select_missing(False))
        filters.addWidget(self.clear_button)
        layout.addLayout(filters)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(['补齐', '文件在原文件夹中的位置', '大小', '扫描结果', '说明'])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setColumnWidth(0, 55)
        self.table.setColumnWidth(1, 280)
        self.table.setColumnWidth(2, 90)
        self.table.setColumnWidth(3, 100)
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        style_table(self.table)
        attach_empty_state(self.table, '先查找缺少的文件', '选择 A 和 B 后开始扫描。扫描不会修改任何文件。', 'diff')
        self.table.itemChanged.connect(self._selection_changed)
        layout.addWidget(self.table, 1)
        self.selection_label = QLabel('已勾选 0 项 · 0 B')
        layout.addWidget(self.selection_label)
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        layout.addWidget(self.progress)
        self.status_label = QLabel('选择两个文件夹后开始扫描。A、B 不能相同，也不能一个放在另一个里面。')
        self.status_label.setWordWrap(True)
        self.status_label.setObjectName('muted')
        layout.addWidget(self.status_label)
        actions = QHBoxLayout()
        self.results_button = QPushButton('查看结果')
        self.results_button.clicked.connect(self._show_results)
        self.results_button.setEnabled(False)
        actions.addWidget(self.results_button)
        self.history_button = QPushButton('操作历史')
        self.history_button.clicked.connect(lambda: self.history_requested.emit(self._history_id))
        actions.addWidget(self.history_button)
        self.retry_button = QPushButton('仅重试失败项')
        self.retry_button.setEnabled(False)
        self.retry_button.clicked.connect(self._retry_failed)
        actions.addWidget(self.retry_button)
        actions.addStretch()
        self.cancel_button = QPushButton('取消')
        self.cancel_button.clicked.connect(self._cancel)
        self.cancel_button.setVisible(False)
        actions.addWidget(self.cancel_button)
        self.fill_button = QPushButton('检查并从 A 补到 B')
        self.fill_button.setProperty('role', 'primary')
        self.fill_button.clicked.connect(self._fill)
        self.fill_button.setEnabled(False)
        actions.addWidget(self.fill_button)
        layout.addLayout(actions)
        self.source_edit.textChanged.connect(self._directory_changed)
        self.target_edit.textChanged.connect(self._directory_changed)

    def _directory_edit(self, placeholder):
        try:
            from directory_widgets import DirectoryLineEdit
            edit = DirectoryLineEdit()
            edit.directory_dropped.connect(edit.setText)
            edit.drop_rejected.connect(lambda text: self.status_label.setText(text))
        except ImportError:
            edit = QLineEdit()
        edit.setPlaceholderText(placeholder)
        return edit

    def _browse(self, field):
        value = select_directory(self, '选择文件夹 A：从这里复制' if field is self.source_edit else '选择文件夹 B：补到这里', field.text())
        if value:
            field.setText(value)

    def _swap(self):
        source, target = self.source_edit.text(), self.target_edit.text()
        self.source_edit.setText(target)
        self.target_edit.setText(source)

    def _directory_changed(self):
        self.records = []
        self._scan_roots = None
        self._parent_id = None
        self.table.setRowCount(0)
        self.summary_label.setText('文件夹已更改，请重新扫描。之前的结果和勾选已清空。')
        self.fill_button.setEnabled(False)
        self._update_selection()

    def _busy(self, busy):
        for widget in [self.source_edit, self.target_edit, self.swap_button,
                       self.scan_button, self.select_button, self.clear_button,
                       self.table, self.retry_button] + self.directory_buttons:
            widget.setEnabled(not busy)
        self.retry_button.setEnabled(not busy and any(r.get('status') == '失败' for r in self.results))
        self.results_button.setEnabled(not busy and bool(self.results))
        self.fill_button.setEnabled(not busy and self._scan_roots is not None and any(
            row.get('selected') and row.get('classification') == MISSING for row in self.records))
        self.cancel_button.setVisible(busy)
        self.progress.setVisible(busy)

    def _scan(self):
        try:
            roots = validate_roots(self.source_edit.text(), self.target_edit.text())
        except (OSError, FillSafetyError) as error:
            QMessageBox.warning(self, '无法扫描', str(error))
            return
        self.records = []
        self.table.setRowCount(0)
        self._scan_roots = roots
        self._parent_id = None
        self._busy(True)
        self.progress.setRange(0, 0)
        self.status_label.setText('正在查找 B 中缺少的文件，已有内容会保留…')
        self._worker = FillScanThread(*roots, self)
        self._worker.progress.connect(self.status_label.setText)
        self._worker.completed.connect(self._scan_complete)
        self._worker.finished.connect(self._worker_finished)
        self._worker.start()

    def _scan_complete(self, records, cancelled, errors):
        self.records = records
        if cancelled:
            self._scan_roots = None
            for row in self.records:
                row['selected'] = False
        self._populate()
        counts = {key: sum(row.get('classification') == key for row in records)
                  for key in [MISSING, EXISTS, CONFLICT, EXCLUDED]}
        self.summary_label.setText('  ·  '.join(f'{_CLASSIFICATION_TEXT[key]} {counts[key]:,}' for key in counts))
        note = '扫描已取消，请重新扫描。' if cancelled else f'扫描完成，共检查 {len(records):,} 项。'
        if errors:
            note += f' 有 {len(errors)} 处文件夹无法完成扫描：' + '；'.join(errors[:3])
        self.status_label.setText(note)
        self.status_label.setToolTip('\n'.join(errors))
        self._busy(False)
        self._finish_close()

    def _populate(self):
        self.table.blockSignals(True)
        self.table.setRowCount(len(self.records))
        for index, record in enumerate(self.records):
            check = QTableWidgetItem()
            if record.get('classification') == MISSING:
                check.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsUserCheckable)
                check.setCheckState(Qt.CheckState.Checked if record.get('selected') else Qt.CheckState.Unchecked)
            else:
                check.setFlags(Qt.ItemFlag.ItemIsSelectable)
            self.table.setItem(index, 0, check)
            values = [record['relative_path'], format_size(record.get('size', 0)),
                      _CLASSIFICATION_TEXT.get(record.get('classification'), ''), record.get('reason', '')]
            for column, text in enumerate(values, 1):
                item = QTableWidgetItem(text)
                item.setToolTip(record.get('target', '') if column == 1 else text)
                self.table.setItem(index, column, item)
        self.table.blockSignals(False)
        self.summary_label.setText('  ·  '.join(
            f'{_CLASSIFICATION_TEXT[key]} {sum(row.get("classification") == key for row in self.records):,}'
            for key in [MISSING, EXISTS, CONFLICT, EXCLUDED]))
        self._filter()
        self._update_selection()

    def _selection_changed(self, item):
        if item.column() == 0 and item.row() < len(self.records):
            self.records[item.row()]['selected'] = item.checkState() == Qt.CheckState.Checked
            self._update_selection()
            self._filter()

    def _update_selection(self):
        selected = [r for r in self.records if r.get('selected') and r.get('classification') == MISSING]
        self.selection_label.setText(f'已勾选 {len(selected):,} 项 · {format_size(sum(r.get("size", 0) for r in selected))}'
                                     '　｜　勾选的文件将从 A 补到 B，已有内容不能勾选')
        self.fill_button.setEnabled(bool(selected) and self._scan_roots is not None
                                    and not (self._worker and self._worker.isRunning()))

    def _filter(self, *_):
        query = self.search_edit.text().casefold().strip()
        wanted = self.filter_combo.currentData()
        for index, record in enumerate(self.records):
            visible = (not query or query in record['relative_path'].casefold()) and (
                wanted == '全部' or wanted == record.get('classification') or
                wanted == '仅已勾选' and record.get('selected'))
            self.table.setRowHidden(index, not visible)

    def _select_missing(self, selected):
        for row in self.records:
            row['selected'] = selected and row.get('classification') == MISSING
        self._populate()

    def _fill(self):
        if self._scan_roots:
            self._begin_copy([r for r in self.records if r.get('selected') and r.get('classification') == MISSING],
                             self._scan_roots, self._parent_id)

    def _begin_copy(self, records, roots, parent_id=None):
        if not records or self._worker and self._worker.isRunning():
            return
        try:
            plan = build_fill_plan(*roots, records)
        except (OSError, FillSafetyError) as error:
            QMessageBox.warning(self, '无法补齐', str(error))
            return
        if FillPlanDialog(plan, self).exec() != QDialog.DialogCode.Accepted:
            return
        self._operation_roots = roots
        self._parent_id = parent_id
        self._started_at = time.time()
        self._busy(True)
        self.progress.setRange(0, len(records))
        self.progress.setValue(0)
        self.status_label.setText('正在从 A 补到 B，已有内容会跳过并保留…')
        self._worker = FillCopyThread(*roots, records, self,
            history_context={'parent_id': parent_id, 'started_at': self._started_at})
        self._worker.progress.connect(lambda current, total: self.progress.setValue(current))
        self._worker.file_result.connect(self._file_result)
        self._worker.completed.connect(self._copy_complete)
        self._worker.finished.connect(self._worker_finished)
        self._worker.start()

    def _file_result(self, result):
        for row in self.records:
            if row.get('relative_path') == result.get('relative_path'):
                row.update(status=result['status'], reason=result['reason'])
                if result['status'] in ('成功', '跳过'):
                    row.update(classification=EXISTS, selected=False)
                break

    def _copy_complete(self, records, cancelled):
        self.results = records
        self._last_cancelled = cancelled
        self._last_roots = self._operation_roots
        self._history_id = self._worker.operation_id
        self.status_label.setToolTip(self._worker.history_error)
        self._last_task_id = self._history_id or self._parent_id
        self.status_label.setText(summarize_results(records, cancelled) +
            ('　｜　历史未保存，请查看提示。' if self._worker.history_error else ''))
        self.results_button.setEnabled(True)
        self._populate()
        self._busy(False)
        self._finish_close()

    def _show_results(self):
        if self.results:
            OperationResultsDialog('补齐结果', self.results, self,
                                   retry_callback=lambda failed: self._retry_failed(),
                                   cancelled=self._last_cancelled).exec()

    def _retry_failed(self):
        if self._worker and self._worker.isRunning():
            return
        failed = [dict(row) for row in self.results if row.get('status') == '失败']
        if not failed:
            return
        # A retry always belongs to its original task. Restore the visible
        # direction before review so a changed B field cannot mislead the user.
        self.source_edit.setText(self._last_roots[0])
        self.target_edit.setText(self._last_roots[1])
        self._scan_roots = self._last_roots
        self.records = [dict(row, classification=MISSING, selected=True) for row in failed]
        self._populate()
        self.status_label.setText('已恢复原任务的 A 和 B。请在确认窗口核对文件将保存到哪里。')
        self._begin_copy(failed, self._last_roots, self._last_task_id)

    def retry_history(self, task, records):
        """Review failed rows against roots from the task, ignoring stored target paths."""
        if self._worker and self._worker.isRunning():
            QMessageBox.information(self, '任务正在运行', '请等待当前扫描或补齐结束，再重试历史任务。')
            return
        options = task.get('options') or {}
        sources = task.get('source_dirs') or []
        source = options.get('source_dir') or (sources[0] if sources else '')
        target = options.get('target_dir') or task.get('target_dir') or ''
        failed = [dict(row) for row in records if row.get('status') == '失败']
        if not failed:
            QMessageBox.information(self, '没有失败项', '此任务没有可重试的失败文件。')
            return
        try:
            roots = validate_roots(source, target)
            for row in failed:
                relative = validated_relative(row.get('relative_path', ''))
                row.update(path=_joined(roots[0], relative), target=_joined(roots[1], relative))
                if not row.get('source_snapshot'):
                    # Never silently bless a historical row whose original source identity is unknown.
                    raise FillSafetyError('无法确认历史中的文件是否仍与原来相同，请重新扫描后补齐。')
        except (OSError, FillSafetyError) as error:
            QMessageBox.warning(self, '无法重试此历史任务', str(error))
            return
        self.source_edit.setText(roots[0])
        self.target_edit.setText(roots[1])
        self._scan_roots = roots
        self.records = [dict(row, classification=MISSING, selected=True) for row in failed]
        self._populate()
        self._begin_copy(failed, roots, task.get('id') or task.get('task_id'))

    def _cancel(self):
        if self._worker and self._worker.isRunning():
            self._worker.cancel()
            self.cancel_button.setEnabled(False)
            self.status_label.setText('正在取消，正在清理尚未复制完成的文件…')

    def _finish_close(self):
        self.cancel_button.setEnabled(True)
        if self._pending_close and not (self._worker and self._worker.isRunning()):
            self.close()

    def _worker_finished(self):
        self._update_selection()
        self._finish_close()

    def closeEvent(self, event):
        if self._worker and self._worker.isRunning():
            self._pending_close = True
            self._cancel()
            event.ignore()
        else:
            event.accept()
