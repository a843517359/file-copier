"""Bind file actions to the ordinary file observed by the original scan."""
import os
import stat


class FileChangedError(ValueError):
    pass


def snapshot_from_stat(info):
    return dict(size=info.st_size, mtime_ns=info.st_mtime_ns,
                ino=info.st_ino, dev=info.st_dev,
                ctime_ns=info.st_ctime_ns)


def snapshot_file(path):
    info = os.lstat(path)
    if (not stat.S_ISREG(info.st_mode)
            or getattr(info, 'st_file_attributes', 0) & 0x400):
        raise FileChangedError('此位置不是普通文件，或指向了其他位置。本项未执行，请在原文件所在文件夹重新扫描。')
    return snapshot_from_stat(info)


def same_snapshot(expected, actual):
    keys = ('size', 'mtime_ns', 'ino', 'dev')
    if not isinstance(expected, dict) or not all(key in expected for key in keys):
        return False
    return all(expected[key] == actual.get(key) for key in keys) and (
        'ctime_ns' not in expected or expected['ctime_ns'] == actual.get('ctime_ns'))


def require_snapshot(path, expected):
    if not isinstance(expected, dict):
        raise FileChangedError('无法确认文件是否与上次扫描时相同，请重新扫描后再操作。')
    try:
        actual = snapshot_file(path)
    except OSError as error:
        raise FileChangedError('无法读取原文件，本项未执行。请确认文件仍在原位置，并重新扫描：' + str(error)) from error
    if not same_snapshot(expected, actual):
        raise FileChangedError('文件已更改，请重新扫描后再操作。本项未执行。')
    return actual


def lookup_snapshot(snapshots, path):
    if snapshots is None:
        return None
    expected = snapshots.get(path)
    if expected is not None:
        return expected
    key = os.path.normcase(os.path.abspath(path))
    return snapshots.get(key)
