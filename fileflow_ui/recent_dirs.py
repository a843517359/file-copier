"""Persistent recent directories shown in QFileDialog's left sidebar."""

import os

from PyQt6.QtCore import QSettings, QTimer, QUrl
from PyQt6.QtWidgets import QAbstractItemView, QDialog, QFileDialog


MAX_RECENT_DIRECTORIES = 15
_SETTINGS_KEY = "recent/directories"
_SETTINGS_PATH_ENV = "FILE_COPY_TOOL_SETTINGS_PATH"


def _settings() -> QSettings:
    """Return app settings, with an INI override available for isolated tests."""
    settings_path = os.environ.get(_SETTINGS_PATH_ENV, "").strip()
    if settings_path:
        return QSettings(settings_path, QSettings.Format.IniFormat)
    return QSettings("FileCopyTool", "FileCopyTool")


def _normalise_directory(path: str) -> str:
    return os.path.normpath(os.path.abspath(os.path.expanduser(path)))


def _path_key(path: str) -> str:
    return os.path.normcase(_normalise_directory(path))


def _write_directories(paths: list[str]) -> None:
    settings = _settings()
    settings.setValue(_SETTINGS_KEY, paths[:MAX_RECENT_DIRECTORIES])
    settings.sync()


def get_recent_directories() -> list[str]:
    """Return up to fifteen existing directories, most recently used first."""
    value = _settings().value(_SETTINGS_KEY, [])
    if isinstance(value, str):
        stored = [value]
    else:
        stored = list(value or [])

    result = []
    seen = set()
    for path in stored:
        if not isinstance(path, str) or not path.strip():
            continue
        normalised = _normalise_directory(path)
        key = _path_key(normalised)
        if key in seen or not os.path.isdir(normalised):
            continue
        seen.add(key)
        result.append(normalised)
        if len(result) == MAX_RECENT_DIRECTORIES:
            break

    if result != stored:
        _write_directories(result)
    return result


def remember_directory(path: str) -> None:
    """Add an existing directory to the front of the shared recent list."""
    if not isinstance(path, str) or not path.strip():
        return
    normalised = _normalise_directory(path)
    if not os.path.isdir(normalised):
        return

    new_key = _path_key(normalised)
    recent = [
        item for item in get_recent_directories()
        if _path_key(item) != new_key
    ]
    _write_directories([normalised, *recent])


def clear_recent_directories() -> None:
    """Remove all stored recent directories."""
    settings = _settings()
    settings.remove(_SETTINGS_KEY)
    settings.sync()


def add_recent_directories_to_sidebar(dialog: QFileDialog) -> None:
    """Rebuild shortcuts with current MRU first, without Qt's cached old paths."""
    sidebar_urls = []
    seen = set()
    for path in get_recent_directories():
        key = _path_key(path)
        if key in seen:
            continue
        seen.add(key)
        sidebar_urls.append(QUrl.fromLocalFile(path))

    # QFileDialog restores its own sidebar independently of our recent list.
    # Reusing sidebarUrls() would keep those old paths above the fresh MRU and
    # bypass our pruning and count limit. Keep only explicit standard locations.
    sidebar_urls.append(QUrl('file:'))  # Virtual "My Computer" / drive list.
    home = _normalise_directory(os.path.expanduser('~'))
    if os.path.isdir(home) and _path_key(home) not in seen:
        sidebar_urls.append(QUrl.fromLocalFile(home))
    dialog.setSidebarUrls(sidebar_urls)


def create_directory_dialog(parent, title: str, multi_select: bool = False,
                            initial_directory: str = "") -> QFileDialog:
    """Create the shared non-native directory dialog with recent shortcuts."""
    dialog = QFileDialog(parent, title)
    dialog.setOption(QFileDialog.Option.DontUseNativeDialog, True)
    dialog.setOption(QFileDialog.Option.ShowDirsOnly, True)
    dialog.setFileMode(QFileDialog.FileMode.Directory)
    for label, text in ((QFileDialog.DialogLabel.LookIn, '当前位置：'),
                        (QFileDialog.DialogLabel.FileName, '文件夹：'),
                        (QFileDialog.DialogLabel.FileType, '文件类型：'),
                        (QFileDialog.DialogLabel.Accept, '选择文件夹'),
                        (QFileDialog.DialogLabel.Reject, '取消')):
        dialog.setLabelText(label, text)
    if initial_directory and os.path.isdir(initial_directory):
        dialog.setDirectory(initial_directory)
    add_recent_directories_to_sidebar(dialog)
    sidebar = dialog.findChild(QAbstractItemView, "sidebar")
    if sidebar is not None:
        sidebar.setToolTip('最近选择的文件夹，最新使用的排在最上方，最多显示 15 个。')
        sidebar.setMouseTracking(True)
        sidebar.scrollToTop()
        QTimer.singleShot(0, sidebar.scrollToTop)
    if multi_select:
        for view in dialog.findChildren(QAbstractItemView):
            if view.objectName() != "sidebar":
                view.setSelectionMode(
                    QAbstractItemView.SelectionMode.ExtendedSelection)
    return dialog


def select_directories(parent, title: str,
                       initial_directory: str = "") -> list[str]:
    """Show a multi-directory picker and remember accepted directories."""
    dialog = create_directory_dialog(
        parent, title, multi_select=True,
        initial_directory=initial_directory,
    )
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return []
    paths = [
        _normalise_directory(path)
        for path in dialog.selectedFiles()
        if os.path.isdir(path)
    ]
    for path in paths:
        remember_directory(path)
    return paths


def select_directory(parent, title: str,
                     initial_directory: str = "") -> str:
    """Show a single-directory picker and remember the accepted directory."""
    dialog = create_directory_dialog(
        parent, title, initial_directory=initial_directory)
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return ""
    paths = dialog.selectedFiles()
    if not paths or not os.path.isdir(paths[0]):
        return ""
    path = _normalise_directory(paths[0])
    remember_directory(path)
    return path
