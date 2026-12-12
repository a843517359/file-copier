"""
File Copy Tool — 文件重命名模块
支持自定义规则批量重命名，图片 EXIF / 视频元数据提取
"""
import os
import re
import struct
import subprocess
import time
from datetime import datetime, timezone
from typing import Optional

from PyQt6 import sip
from PyQt6.QtWidgets import (
    QMainWindow, QDialog, QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
    QPushButton, QLabel, QTableWidget, QTableWidgetItem, QHeaderView,
    QLineEdit, QMessageBox, QAbstractItemView,
    QComboBox, QMenu, QFileDialog, QProgressBar, QStatusBar,
    QGroupBox, QFrame, QInputDialog, QScrollArea, QButtonGroup, QSizePolicy,
)
from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtGui import QBrush, QColor, QFont

from utils import format_size, format_count
from recent_dirs import select_directory, remember_directory
from app_runtime import cancel_and_wait_for_threads
from theme import make_header, icon, style_table, attach_empty_state, card
from directory_widgets import PathLineEdit
from photo_preview import PHOTO_EXTENSIONS as _IMAGE_EXTENSIONS, attach_photo_previews
from operation_results import (OperationResultsDialog, describe_file_error,
                               summarize_results)
from operation_history import record_operation
from file_identity import (FileChangedError, snapshot_file, require_snapshot,
                           lookup_snapshot)

# ── EXIF 支持 ─────────────────────────────────────────
# 支持的 EXIF 标签：展示名 → Pillow tag_id
_EXIF_TAG_IDS = {
    'Make': 0x010F,
    'Model': 0x0110,
    'DateTimeOriginal': 0x9003,
    'ISOSpeedRatings': 0x8827,
    'FNumber': 0x829D,
    'FocalLength': 0x920A,
    'ExposureTime': 0x829A,
}


# ── 视频元数据 ─────────────────────────────────────────
_VIDEO_EXTENSIONS = {'.mp4', '.mov', '.m4v', '.3gp', '.3g2'}

_MP4_CREATION_TIME = 0
_MP4_DURATION = 1
_MP4_WIDTH = 2
_MP4_HEIGHT = 3
_MP4_CODEC = 4


def _parse_mp4_atoms(filepath: str) -> dict:
    """解析 MP4/MOV 文件的关键原子，返回元数据字典。
    支持 moov 在文件头部或尾部的情况。
    返回: {'creation_time': datetime|None, 'duration_sec': float|None,
            'width': int|None, 'height': int|None, 'codec': str|None}
    """
    result = {'creation_time': None, 'duration_sec': None,
              'width': None, 'height': None, 'codec': None}

    with open(filepath, 'rb') as f:
        f.seek(0, 2)
        file_size = f.tell()

        def read_atom():
            h = f.read(8)
            if len(h) < 8:
                return 0, b'', 0
            size = struct.unpack('>I', h[:4])[0]
            atype = h[4:8]
            if size == 1:
                size = struct.unpack('>Q', f.read(8))[0]
                return size, atype, 16
            return (size if size >= 8 else file_size - f.tell() + 8), atype, 8

        def find_moov():
            # 先尝试从文件头找
            f.seek(0)
            while f.tell() < min(file_size, 1024 * 1024):
                pos = f.tell()
                size, atype, hdr_len = read_atom()
                if size == 0:
                    break
                if atype == b'moov':
                    return pos, size
                if atype == b'mdat':
                    # moov 在 mdat 之后 — 跳到 mdat 末尾继续
                    f.seek(pos + size)
                    continue
                if size < 8:
                    break
                f.seek(pos + size)
            # moov 不在头部 — 从文件尾找
            f.seek(max(0, file_size - 16384))
            tail = f.read()
            idx = tail.rfind(b'moov')
            if idx >= 0:
                size = struct.unpack('>I', tail[idx - 4:idx])[0]
                return file_size - len(tail) + idx - 4, size
            return None, None

        moov_pos, moov_size = find_moov()
        if moov_pos is None:
            return result

        f.seek(moov_pos + 8)
        moov_end = moov_pos + moov_size

        # 解析 mvhd
        while f.tell() < moov_end - 8:
            pos = f.tell()
            size, atype, hdr_len = read_atom()
            if size < 8:
                break
            if atype == b'mvhd':
                ver = struct.unpack('>B', f.read(1))[0]
                f.read(3)
                if ver == 1:
                    f.read(16)
                    timescale = struct.unpack('>I', f.read(4))[0]
                    duration = struct.unpack('>Q', f.read(8))[0]
                else:
                    ctime = struct.unpack('>I', f.read(4))[0]
                    f.read(4)  # mtime
                    timescale = struct.unpack('>I', f.read(4))[0]
                    duration = struct.unpack('>I', f.read(4))[0]
                    if ctime > 2082844800:  # Mac epoch adjustment
                        result['creation_time'] = datetime.fromtimestamp(
                            ctime - 2082844800, tz=timezone.utc)
                if timescale:
                    result['duration_sec'] = duration / timescale
                break
            f.seek(pos + size)

        # 解析第一个视频 trak
        f.seek(moov_pos + 8)
        while f.tell() < moov_end - 8:
            pos = f.tell()
            size, atype, hdr_len = read_atom()
            if size < 8:
                break
            if atype == b'trak':
                trak_data = f.read(size - hdr_len)
                # 查找 tkhd
                tp = 0
                while tp < len(trak_data) - 8:
                    tsize = struct.unpack('>I', trak_data[tp:tp + 4])[0]
                    ttype = trak_data[tp + 4:tp + 8]
                    if ttype == b'tkhd':
                        ver = trak_data[tp + 8]
                        w_off = tp + 8 + (84 if ver == 1 else 76)
                        if w_off + 8 <= len(trak_data):
                            result['width'] = struct.unpack(
                                '>I', trak_data[w_off:w_off + 4])[0] >> 16
                            result['height'] = struct.unpack(
                                '>I', trak_data[w_off + 4:w_off + 8])[0] >> 16
                        break
                    tp += (tsize if tsize >= 8 else len(trak_data) - tp)

                # 查找 stsd → codec
                for target in [b'mdia', b'minf', b'stbl', b'stsd']:
                    tp = 0
                    found = False
                    while tp < len(trak_data) - 8:
                        tsize = struct.unpack('>I', trak_data[tp:tp + 4])[0]
                        ttype = trak_data[tp + 4:tp + 8]
                        if ttype == target:
                            trak_data = trak_data[tp + 8:tp + tsize] if tsize >= 8 else trak_data[tp:]
                            found = True
                            break
                        tp += (tsize if tsize >= 8 else len(trak_data) - tp)
                    if not found:
                        break
                if found:
                    tp = 1 + 3 + 4  # ver+flags+entry_count
                    if tp + 8 <= len(trak_data):
                        esize = struct.unpack('>I', trak_data[tp:tp + 4])[0]
                        codec = trak_data[tp + 4:tp + 8]
                        result['codec'] = codec.decode('ascii', errors='replace').strip()
                if result['width'] and result['height']:
                    break  # 已找到视频轨
            f.seek(pos + size)

    return result


def extract_video_meta(filepath: str, tag_name: str,
                       fmt: str = '') -> str:
    """提取视频文件的元数据字段。非视频文件返回空串。

    支持的标签:
      Duration      — 时长 (默认 "2.1s"，可用 fmt 如 "%M:%S")
      CreationTime  — 创建时间 (默认 "2026-03-13 11:36:58"，支持 strftime)
      Resolution    — 分辨率 "1920x1080"
      Codec         — 视频编码 "avc1"
    """
    ext = os.path.splitext(filepath)[1].lower()
    if ext not in _VIDEO_EXTENSIONS:
        return ''
    try:
        meta = _parse_mp4_atoms(filepath)
    except Exception:
        return ''

    if tag_name == 'Duration':
        dur = meta.get('duration_sec')
        if dur is None:
            return ''
        if fmt:
            # 支持 strftime 风格的时长格式
            total_sec = int(dur)
            h = total_sec // 3600
            m = (total_sec % 3600) // 60
            s = total_sec % 60
            result = fmt.replace('%H', f'{h:02d}').replace(
                '%M', f'{m:02d}').replace('%S', f'{s:02d}')
            result = result.replace('%h', str(h)).replace(
                '%m', str(m)).replace('%s', str(s))
            return result
        if dur >= 3600:
            h = int(dur // 3600)
            m = int((dur % 3600) // 60)
            s = int(dur % 60)
            return f'{h}:{m:02d}:{s:02d}'
        elif dur >= 60:
            m = int(dur // 60)
            s = int(dur % 60)
            return f'{m}:{s:02d}'
        else:
            return f'{dur:.1f}s'

    elif tag_name == 'CreationTime':
        ct = meta.get('creation_time')
        if ct is None:
            return ''
        if fmt:
            return ct.strftime(fmt)
        return ct.strftime('%Y-%m-%d %H:%M:%S')

    elif tag_name == 'Resolution':
        w = meta.get('width')
        h = meta.get('height')
        if not (w and h):
            return ''
        if not fmt:
            return f'{w}x{h}'
        # P 格式：1080P, 2160P …
        if fmt == 'P':
            return f'{h}P'
        # K 格式：2K, 4K, 8K …
        if fmt == 'K':
            k_map = {7680: '8K', 5120: '5K', 3840: '4K',
                     2560: '2K'}
            for threshold in sorted(k_map, reverse=True):
                if w >= threshold:
                    return k_map[threshold]
            return f'{w}x{h}'
        # W：仅宽度
        if fmt == 'W':
            return str(w)
        # H：仅高度
        if fmt == 'H':
            return str(h)
        return f'{w}x{h}'

    elif tag_name == 'Codec':
        return meta.get('codec') or ''

    return ''


def extract_exif(filepath: str, tag_name: str,
                 date_fmt: str = '') -> str:
    """提取图片文件的 EXIF 字段值。非图片/无此字段则返回空串。
    date_fmt: 仅对 DateTimeOriginal 有效，指定 strftime 输出格式。
    """
    ext = os.path.splitext(filepath)[1].lower()
    if ext not in _IMAGE_EXTENSIONS:
        return ''
    tag_id = _EXIF_TAG_IDS.get(tag_name)
    if tag_id is None:
        return ''
    try:
        from PIL import Image
        with Image.open(filepath) as img:
            exif = img.getexif()
            val = exif.get(tag_id)
            if val is None:
                sub_ifd = exif.get_ifd(0x8769)
                val = sub_ifd.get(tag_id) if sub_ifd else None
        if val is None:
            return ''

        # 处理数值类型（Pillow Rational / tuple / float / int）
        def _resolve_rational(v, tag):
            try:
                fv = float(v)
                return fv
            except (ValueError, TypeError):
                pass
            if isinstance(v, tuple) and len(v) == 2 and v[1] != 0:
                return v[0] / v[1]
            return None

        num_val = _resolve_rational(val, tag_id)
        if num_val is not None:
            if tag_id == 0x829D:  # FNumber → f1.7
                return f"f{num_val:.1f}"
            elif tag_id == 0x920A:  # FocalLength → 10mm
                return f"{num_val:.0f}mm"
            elif tag_id == 0x829A:  # ExposureTime → 1-30
                if num_val < 1:
                    denom = round(1 / num_val)
                    return f"1-{denom}"
                return f"{num_val:.1f}s"
            elif tag_id == 0x8827:  # ISOSpeedRatings → 1227
                return f"{num_val:.0f}"
            else:
                return f"{num_val:.1f}".rstrip('0').rstrip('.')

        # DateTimeOriginal → 支持自定义格式
        if tag_id == 0x9003 and isinstance(val, str):
            # 只替换日期部分的冒号：前 10 个字符 "2026:03:22" → "2026-03-22"
            dt_str = val[:10].replace(':', '-') + val[10:19]
            if date_fmt:
                try:
                    dt = datetime.strptime(dt_str, '%Y-%m-%d %H:%M:%S')
                    return dt.strftime(date_fmt)
                except ValueError:
                    pass
            return dt_str
        return str(val).strip()
    except Exception:
        return ''


# ── 重命名规则引擎 ─────────────────────────────────────

_PLACEHOLDER_RE = re.compile(r'\{(\w+)(?::([^{}]*))?\}')
_ILLEGAL_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_DEVICE_NAME = re.compile(r'CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]', re.I)


def _validate_leaf(name):
    if not name or name.endswith((' ', '.')) or _ILLEGAL_NAME.search(name):
        raise ValueError('请输入单个文件名，去掉斜杠、冒号等无效字符，名称末尾不能有空格或点。')
    if _DEVICE_NAME.fullmatch(name.split('.', 1)[0].rstrip(' ')):
        raise ValueError('这个名称由 Windows 保留，请换一个文件名。')
    if len(name.encode('utf-16-le')) > 510:
        raise ValueError('文件名过长，请缩短文字或序号位数。')
    return name


def _rename_target(source, target):
    """Always build the final path in the observed source's own directory."""
    parent = os.path.dirname(source)
    if os.path.abspath(os.path.dirname(target)) != os.path.abspath(parent):
        raise ValueError('改名只能在文件原来的文件夹内进行。请重新预览文件名。')
    return os.path.join(parent, _validate_leaf(os.path.basename(target)))


def _number_parts(params):
    parts = [part.strip() for part in params.split(',')]
    if len(parts) > 3 or any(not re.fullmatch(r'[+-]?[0-9]{1,255}', part) for part in parts):
        raise ValueError('请填好序号的起点、步长和位数，例如 {num:1,1,3}。')
    start = int(parts[0])
    step = int(parts[1]) if len(parts) > 1 else 1
    pad = int(parts[2]) if len(parts) > 2 else 1
    if not 0 <= pad <= 255:
        raise ValueError('序号位数应在 0 至 255 之间。')
    return start, step, pad


def _validate_number_rule(pattern):
    for match in re.finditer(r'\{num(?=[:}]|$)', pattern):
        field = _PLACEHOLDER_RE.match(pattern, match.start())
        if field is None:
            raise ValueError('请补全序号规则，例如 {num:1,1,3}。')
        _number_parts(field.group(2) or '')


def _index_to_letters(n: int) -> str:
    """序号 → Excel 式字母序列：1→A, 26→Z, 27→AA, 52→AZ, 53→BA…"""
    result = ''
    while n > 0:
        n, rem = divmod(n - 1, 26)
        result = chr(ord('A') + rem) + result
    return result


def generate_rename_filename(pattern: str, filepath: str, index: int,
                             mtime: float = None) -> str:
    """根据模式生成新文件名。

    支持占位符：
      {name}      — 原文件名（不含扩展名）
      {ext}       — 扩展名（含点）
      {parent}    — 父目录名
      {letter}    — 字母序号 (A, B, C, …, Z, AA, AB…)
      {idx}       — 3 位零填充序号
      {num:起,步,位} — 自定义序号
      {date:strftime格式}  — 文件修改日期
      {exif:Tag}               — EXIF 字段
      {exif:DateTimeOriginal:strftime格式} — EXIF 日期（可指定格式）
    """
    dir_path = os.path.dirname(filepath)
    parent_name = os.path.basename(dir_path) or dir_path.replace(':', '_')
    base, ext = os.path.splitext(os.path.basename(filepath))
    if mtime is None:
        mtime = os.path.getmtime(filepath)

    def _resolve_num(params: str) -> str:
        start, step, pad = _number_parts(params)
        value = start + (index - 1) * step if index > 0 else start
        return str(value).zfill(pad)

    def _resolve_date(fmt: str) -> str:
        try:
            return datetime.fromtimestamp(mtime).strftime(fmt)
        except Exception:
            return ''

    def _resolve_exif(params: str) -> str:
        # 解析 tag 和可选的 strftime 格式
        parts = params.strip().split(':', 1)
        tag = parts[0]
        date_fmt = parts[1] if len(parts) > 1 else ''
        return extract_exif(filepath, tag, date_fmt)

    def replacer(m: re.Match) -> str:
        key = m.group(1)
        params = m.group(2) or ''

        if key == 'name':
            return base
        elif key == 'ext':
            return ext
        elif key == 'parent':
            return parent_name
        elif key == 'letter':
            return _index_to_letters(index)
        elif key == 'idx':
            return str(index).zfill(3)
        elif key == 'num':
            return _resolve_num(params)
        elif key == 'date':
            return _ILLEGAL_NAME.sub('-', _resolve_date(params))
        elif key == 'exif':
            return _ILLEGAL_NAME.sub('-', _resolve_exif(params))
        elif key == 'video':
            # {video:Tag} 或 {video:Tag:format}
            parts = params.strip().split(':', 1)
            tag = parts[0]
            vfmt = parts[1] if len(parts) > 1 else ''
            return _ILLEGAL_NAME.sub('-', extract_video_meta(filepath, tag, vfmt))
        else:
            return m.group(0)  # 不认识的原样保留

    if '{num' in pattern:
        _validate_number_rule(pattern)
    return _validate_leaf(_PLACEHOLDER_RE.sub(replacer, pattern))


def preview_renames(files: list[tuple], pattern: str, *, errors=None) -> list[tuple[str, str, str]]:
    """批量预览重命名结果。

    Args:
        files: list of (full_path, size, mtime)
        pattern: 重命名模板

    Returns:
        list of (full_path, old_name, new_name)
    """
    results = []
    for idx, (path, _, mtime) in enumerate(files, start=1):
        old_name = os.path.basename(path)
        try:
            new_name = generate_rename_filename(pattern, path, idx, mtime)
        except ValueError as error:
            if errors is None:
                raise
            errors[path] = str(error)
            new_name = ''
        results.append((path, old_name, new_name))
    return results


# ── 后台线程 ──────────────────────────────────────────

class RenameScanThread(QThread):
    """后台扫描线程 — 遍历目标目录收集文件列表"""
    finished = pyqtSignal(list)   # list of (full_path, size, mtime)
    error = pyqtSignal(str)

    def __init__(self, target_dir: str):
        super().__init__()
        self.target_dir = target_dir
        self._cancelled = False
        self.file_snapshots = {}

    def cancel(self):
        self._cancelled = True

    def run(self):
        results = []
        try:
            from task_guard import reserve_paths
            with reserve_paths(read_paths=[self.target_dir], operation='重命名扫描'):
                for root, dirs, files in os.walk(self.target_dir):
                    if self._cancelled:
                        self.finished.emit(results)
                        return
                    dirs[:] = [name for name in dirs if not os.path.islink(os.path.join(root, name))]
                    for f in files:
                        if self._cancelled:
                            self.finished.emit(results)
                            return
                        full_path = os.path.join(root, f)
                        try:
                            observed = snapshot_file(full_path)
                        except (OSError, FileChangedError):
                            continue
                        self.file_snapshots[full_path] = observed
                        results.append((full_path, observed['size'], observed['mtime_ns'] / 1e9))
            results.sort(key=lambda x: os.path.basename(x[0]).lower())
            self.finished.emit(results)
        except PermissionError:
            self.error.emit(f"无法访问这个文件夹，请确认有访问权限后重试：\n{self.target_dir}")
        except Exception as e:
            self.error.emit(f"没有完成文件扫描，请检查文件夹是否可访问后重新扫描：\n{str(e)}")


def _same_rename_path(source: str, target: str) -> bool:
    """Recognize a Windows case-only alias without treating hard links as names."""
    source_path = os.path.abspath(source)
    target_path = os.path.abspath(target)
    if source_path == target_path:
        return True
    if os.name != 'nt' or os.path.normcase(source_path) != os.path.normcase(target_path):
        return False
    try:
        return os.path.samefile(source_path, target_path)
    except OSError:
        return False


class RenameThread(QThread):
    """后台重命名线程 — 执行 os.rename()，处理重名冲突"""
    progress = pyqtSignal(int, int)
    current_file = pyqtSignal(str)
    # success, fail, errors, actual_pairs
    finished = pyqtSignal(int, int, list, list)
    file_result = pyqtSignal(str, str, str, str)

    def __init__(self, rename_pairs: list[tuple[str, str]]):
        """
        rename_pairs: list of (old_full_path, new_full_path)
        """
        super().__init__()
        self.rename_pairs = rename_pairs
        self._cancelled = False
        self.cancelled = False
        self.results = []
        self.history_id = None
        self.history_parent_id = None
        self.history_started_at = time.time()
        self.history_kind = '批量重命名'
        self.source_snapshots = None
        self.history_error = ''

    def cancel(self):
        self._cancelled = True
        self.cancelled = True

    def _record(self, source, target, status, reason, *, source_snapshot=None, target_snapshot=None):
        self.results.append(dict(path=source, target=target, status=status, reason=reason,
            operation_kind=self.history_kind,
            source_snapshot=(source_snapshot if source_snapshot is not None else
                             lookup_snapshot(self.source_snapshots, source)),
            target_snapshot=target_snapshot))
        self.file_result.emit(source, target, status, reason)

    def run(self):
        from task_guard import reserve_paths
        try:
            roots = [os.path.dirname(source) for source, _ in self.rename_pairs]
            with reserve_paths(write_paths=roots, operation=self.history_kind):
                self._run_reserved()
        except Exception as error:
            completed = {row['path'] for row in self.results}
            for source, target in self.rename_pairs:
                if source not in completed:
                    self._record(source, target, '未处理' if self._cancelled else '失败', str(error))
        finally:
            self.cancelled = self._cancelled
            try:
                self.history_id = record_operation(self.history_kind, self.results,
                    source_dirs=list(dict.fromkeys(os.path.dirname(pair[0]) for pair in self.rename_pairs)),
                    cancelled=self.cancelled, parent_id=self.history_parent_id,
                    started_at=self.history_started_at)
                if not self.history_id:
                    self.history_error = '处理结果仍可在本窗口查看，但没有保存到操作历史。'
            except Exception as error:
                self.history_error = '没有保存到操作历史，请确认保存记录的文件夹可写：' + str(error)
            actual_pairs = [(row['path'], row['target']) for row in self.results if row['status'] == '成功']
            errors = [row['path'] + '：' + row['reason'] for row in self.results if row['status'] == '失败']
            self.finished.emit(len(actual_pairs), sum(row['status'] == '失败' for row in self.results),
                               errors, actual_pairs)

    def _run_reserved(self):
        total = len(self.rename_pairs)
        success = 0
        fail = 0
        errors: list[str] = []
        actual_pairs: list[tuple[str, str]] = []

        for i, (old_path, new_path) in enumerate(self.rename_pairs):
            if self._cancelled:
                self.cancelled = True
                self._record(old_path, new_path, '未处理', '已取消，这个文件还没有改名')
                continue
            try:
                new_path = _rename_target(old_path, new_path)
                if self.source_snapshots is not None:
                    observed = require_snapshot(old_path, lookup_snapshot(self.source_snapshots, old_path))
                else:
                    # Legacy direct callers remain compatible; ordinary-file
                    # successes still receive a trustworthy undo identity.
                    try:
                        observed = snapshot_file(old_path)
                    except (OSError, FileChangedError):
                        observed = None
                # 处理目标文件名冲突
                if os.path.exists(new_path) and not _same_rename_path(old_path, new_path):
                    if self.history_kind == '重命名撤销':
                        raise FileExistsError('原文件名已被另一个文件或文件夹使用，本次没有撤销。请先处理同名文件后再试：' + new_path)
                    base, ext = os.path.splitext(new_path)
                    counter = 1
                    while os.path.exists(new_path):
                        new_path = f"{base}_{counter}{ext}"
                        counter += 1

                if self._cancelled:
                    self._record(old_path, new_path, '未处理', '已取消，这个文件还没有改名')
                    continue
                if observed is not None:
                    require_snapshot(old_path, observed)
                _validate_leaf(os.path.basename(new_path))
                committed_identity = ({key: value for key, value in observed.items() if key != 'ctime_ns'}
                                      if observed is not None else None)
                os.rename(old_path, new_path)
                success += 1
                # 记录真正使用的目标路径（包括自动追加的 _1 等）。
                actual_pairs.append((old_path, new_path))
                self._record(old_path, new_path, '成功',
                             '已恢复原名' if self.history_kind == '重命名撤销' else '已重命名',
                             source_snapshot=observed, target_snapshot=committed_identity)
                self.current_file.emit(os.path.basename(new_path))
            except Exception as e:
                fail += 1
                reason = describe_file_error(e)
                self._record(old_path, new_path, '失败', reason)
                errors.append(f"{os.path.basename(old_path)}: {reason}")
            self.progress.emit(i + 1, total)



def _rename_section():
    frame, layout = card('')
    layout.setContentsMargins(16, 12, 16, 12)
    layout.setSpacing(8)
    return frame, layout


def _rename_heading(row, title, glyph):
    mark = QLabel()
    mark.setPixmap(icon(glyph, '#087F72', 18).pixmap(18, 18))
    row.addWidget(mark)
    label = QLabel(title)
    label.setObjectName('sectionTitle')
    label.setMinimumWidth(66)
    row.addWidget(label)


# ── 预览对话框 ────────────────────────────────────────

class RenamePreviewDialog(QDialog):
    """重命名预览对话框 — 展示转换结果，支持排序、筛选、冲突高亮"""

    def __init__(self, files: list[tuple], pattern: str,
                 rename_dir: str, parent=None):
        """
        files: list of (full_path, size, mtime)
        pattern: 用户定义的重命名模板
        rename_dir: 目标目录
        """
        super().__init__(parent)
        self.files = files
        self.pattern = pattern
        self.rename_dir = rename_dir

        self._preview_data: list[tuple[str, str, str]] = []  # (path, old, new)
        self._filter_mode = 'all'
        self._name_errors = {}
        self._selected_paths = set()
        self._visible_paths = set()

        self.setWindowTitle("重命名预览 · FileFlow")
        self.setMinimumSize(940, 620)
        self.resize(1080, 760)

        self._build_ui()
        self._populate_table()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        layout.setContentsMargins(22, 16, 22, 14)
        layout.addWidget(make_header(
            "RENAME PREVIEW", "确认新文件名",
            "勾选要改名的文件。返回上一页点击「执行重命名」后，才会修改文件名。", self))

        rule_card, rule_layout = _rename_section()
        rule_row = QHBoxLayout()
        rule_row.setSpacing(8)
        _rename_heading(rule_row, "命名规则", "rename")
        self.pattern_label = QLineEdit(self.pattern)
        self.pattern_label.setReadOnly(True)
        self.pattern_label.setCursorPosition(0)
        self.pattern_label.setToolTip(self.pattern)
        self.pattern_label.setStyleSheet(
            "font-family: Consolas, 'Microsoft YaHei UI'; font-size: 14px;"
            "font-weight: 600; color: #086F64; background: #F2FAF8; border-color: #D2EBE6;")
        rule_row.addWidget(self.pattern_label, 1)
        rule_layout.addLayout(rule_row)
        layout.addWidget(rule_card)

        table_card, table_layout = _rename_section()
        top = QHBoxLayout()
        top.setSpacing(8)
        _rename_heading(top, "改名清单", "files")
        self.summary_label = QLabel("")
        self.summary_label.setWordWrap(True)
        self.summary_label.setObjectName("muted")
        top.addWidget(self.summary_label, 1)
        self.filter_all_btn = QPushButton("全部")
        top.addWidget(self.filter_all_btn)
        self.filter_changed_btn = QPushButton("名称会改变")
        self.filter_changed_btn.setToolTip('只看新名称与原名称不同的文件；此时还没有执行改名。')
        top.addWidget(self.filter_changed_btn)
        self.filter_conflict_btn = QPushButton("新名称重复")
        self.filter_conflict_btn.setToolTip('只看清单里新文件名相同的文件。执行时遇到同名文件，会自动加 _1、_2 等序号。')
        top.addWidget(self.filter_conflict_btn)
        for button in (self.filter_all_btn, self.filter_changed_btn,
                       self.filter_conflict_btn):
            button.setMinimumWidth(76)
            button.setCheckable(True)
        self._filter_group = QButtonGroup(self)
        self._filter_group.setExclusive(True)
        for button in (self.filter_all_btn, self.filter_changed_btn,
                       self.filter_conflict_btn):
            self._filter_group.addButton(button)
        self.filter_all_btn.setChecked(True)
        table_layout.addLayout(top)

        # ─── 表格 ───
        self.table = QTableWidget()
        self.table.setColumnCount(5)
        self.table.setHorizontalHeaderLabels(
            ["", "原文件名", "新文件名", "大小", "修改日期"])
        self.table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setStretchLastSection(False)
        self.table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(0, 44)
        self.table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(
            2, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(
            3, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(3, 100)
        self.table.horizontalHeader().setSectionResizeMode(
            4, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(4, 172)
        style_table(self.table)
        self.table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        attach_photo_previews(self.table, 1, lambda row: self.table.item(row, 1).toolTip())
        self.table.setSortingEnabled(True)
        attach_empty_state(self.table, "没有符合条件的文件",
                           "选择「全部」查看完整的重命名清单。", "rename")
        table_layout.addWidget(self.table, stretch=1)
        layout.addWidget(table_card, stretch=1)

        # ─── 底部 ───
        bottom = QHBoxLayout()
        bottom.setSpacing(8)
        self.select_all_btn = QPushButton("勾选显示项")
        bottom.addWidget(self.select_all_btn)
        self.deselect_all_btn = QPushButton("取消勾选显示项")
        bottom.addWidget(self.deselect_all_btn)
        bottom.addStretch()
        cancel_btn = QPushButton("取消")
        cancel_btn.setMinimumWidth(88)
        bottom.addWidget(cancel_btn)
        self.apply_btn = apply_btn = QPushButton("确认选择")
        apply_btn.setIcon(icon("check", "#FFFFFF"))
        apply_btn.setMinimumWidth(138)
        apply_btn.setProperty("role", "primary")
        bottom.addWidget(apply_btn)
        layout.addLayout(bottom)

        # 信号
        self.filter_all_btn.clicked.connect(
            lambda: self._filter_rows("all"))
        self.filter_changed_btn.clicked.connect(
            lambda: self._filter_rows("changed"))
        self.filter_conflict_btn.clicked.connect(
            lambda: self._filter_rows("conflict"))
        self.select_all_btn.clicked.connect(lambda: self._set_all(True))
        self.deselect_all_btn.clicked.connect(lambda: self._set_all(False))
        cancel_btn.clicked.connect(self.reject)
        apply_btn.clicked.connect(self._on_apply)

    def _populate_table(self):
        self._preview_data = preview_renames(self.files, self.pattern, errors=self._name_errors)
        metadata = {path: (size, mtime) for path, size, mtime in self.files}
        self._selected_paths = set(metadata)
        self._visible_paths = set(metadata)
        self._changed_paths = set()
        targets = {}
        for path, old_name, new_name in self._preview_data:
            if path in self._name_errors:
                continue
            if old_name != new_name:
                self._changed_paths.add(path)
            key = os.path.normcase(os.path.join(os.path.dirname(path), new_name))
            targets.setdefault(key, []).append(path)
        self._conflict_paths = {path for paths in targets.values() if len(paths) > 1 for path in paths}

        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(self._preview_data))
        for row, (path, old_name, new_name) in enumerate(self._preview_data):
            checkbox = QTableWidgetItem()
            checkbox.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            checkbox.setData(Qt.ItemDataRole.UserRole, path)
            checkbox.setCheckState(Qt.CheckState.Checked)
            self.table.setItem(row, 0, checkbox)
            old_item = QTableWidgetItem(old_name)
            old_item.setToolTip(path)
            self.table.setItem(row, 1, old_item)

            problem = self._name_errors.get(path)
            name_item = QTableWidgetItem('名称无效' if problem else new_name)
            if problem or path in self._conflict_paths:
                name_item.setForeground(QBrush(QColor('#A1463A')))
            elif path in self._changed_paths:
                name_item.setForeground(QBrush(QColor('#087468')))
            name_item.setToolTip(problem or os.path.join(os.path.dirname(path), new_name))
            self.table.setItem(row, 2, name_item)
            size, mtime = metadata[path]
            size_item = QTableWidgetItem(format_size(size))
            size_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(row, 3, size_item)
            self.table.setItem(row, 4, QTableWidgetItem(datetime.fromtimestamp(mtime).strftime('%Y-%m-%d %H:%M')))
        self.table.setSortingEnabled(True)
        self.table.itemChanged.connect(self._selection_changed)
        self.table.model().layoutChanged.connect(self._restore_filter_after_sort)
        self._update_summary()

    def _selection_changed(self, item):
        if item.column() == 0:
            path = item.data(Qt.ItemDataRole.UserRole)
            if item.checkState() == Qt.CheckState.Checked:
                self._selected_paths.add(path)
            else:
                self._selected_paths.discard(path)
            self._update_summary()

    def _update_summary(self):
        selected = len(self._selected_paths)
        hidden = len(self._selected_paths - self._visible_paths)
        invalid = len(self._selected_paths.intersection(self._name_errors))
        message = f'显示 {len(self._visible_paths)} / {len(self._preview_data)} 个文件 · 已勾选 {selected} 个'
        if hidden:
            message += f'（含隐藏的 {hidden} 个）'
        if invalid:
            message += f' · {invalid} 个名称无效，请修改规则或取消勾选'
        self.summary_label.setText(message)
        self.apply_btn.setEnabled(selected > 0 and not invalid)

    def _restore_filter_after_sort(self, *_):
        if self._filter_mode != 'all':
            self._filter_rows(self._filter_mode)

    def _filter_rows(self, mode: str):
        self._filter_mode = mode
        self._visible_paths = {'all': {p for p, _, _ in self._preview_data},
                               'changed': self._changed_paths, 'conflict': self._conflict_paths}[mode]
        for row in range(self.table.rowCount()):
            path = self.table.item(row, 0).data(Qt.ItemDataRole.UserRole)
            self.table.setRowHidden(row, path not in self._visible_paths)
        self._update_summary()

    def _set_all(self, checked: bool):
        self.table.blockSignals(True)
        try:
            for row in range(self.table.rowCount()):
                if not self.table.isRowHidden(row):
                    self.table.item(row, 0).setCheckState(
                        Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
        finally:
            self.table.blockSignals(False)
        if checked:
            self._selected_paths.update(self._visible_paths)
        else:
            self._selected_paths.difference_update(self._visible_paths)
        self._update_summary()

    def _on_apply(self):
        """Preview sort determines display order; filters only affect visibility."""
        conflict_count = 0
        checked_pairs = []
        if self._selected_paths.intersection(self._name_errors):
            QMessageBox.warning(self, '请检查新文件名', '已勾选的文件中有无效名称。请返回修改规则，或取消勾选这些文件。')
            return
        for row in range(self.table.rowCount()):
            path = self.table.item(row, 0).data(Qt.ItemDataRole.UserRole)
            if path in self._selected_paths:
                name = self.table.item(row, 2).text()
                checked_pairs.append((path, os.path.join(os.path.dirname(path), name)))

        if not checked_pairs:
            QMessageBox.warning(self, "请先选择文件", "请勾选需要改名的文件，再点击「确认选择」。")
            return

        # 检测冲突
        new_names = [os.path.normcase(new) for _, new in checked_pairs]
        new_name_set = set()
        for n in new_names:
            if n in new_name_set:
                conflict_count += 1
            new_name_set.add(n)

        selection = f'已选 {len(checked_pairs)} 个文件'
        hidden = len(self._selected_paths - self._visible_paths)
        if hidden:
            selection += f'，其中 {hidden} 个被当前筛选隐藏'
        if conflict_count > 0:
            reply = QMessageBox.question(
                self, "确认这份清单",
                f"清单里有 {conflict_count} 处新名称重复。执行时遇到同名文件，会自动加 _1、_2 等序号。\n\n"
                f"{selection}。确认后返回重命名窗口，还需点击「执行重命名」才会改名。\n\n"
                f"使用这份清单吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
        else:
            reply = QMessageBox.question(
                self, "确认这份清单",
                f"{selection}。\n\n"
                f"确认后返回重命名窗口，还需点击「执行重命名」才会改名。\n\n"
                f"使用这份清单吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return

        self._result_pairs = checked_pairs
        self.accept()

    def get_rename_pairs(self) -> list[tuple[str, str]]:
        """返回用户确认的重命名对 (old_path, new_path)"""
        return getattr(self, '_result_pairs', [])


# ═══════════════════════════════════════════════════════
#  文件重命名 — 独立窗口
# ═══════════════════════════════════════════════════════

# 自然排序辅助
def _natural_key(s: str):
    """自然排序键：'file2' < 'file10'"""
    import re as _re
    return [int(c) if c.isdigit() else c.lower()
            for c in _re.split(r'(\d+)', s)]


class RenameWindow(QMainWindow):
    """文件重命名独立窗口 — 占位符选择、多模式排序、批量重命名"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("批量重命名 · FileFlow")
        from task_center import track
        track(self, '批量重命名')
        self.setMinimumSize(1060, 760)
        self.resize(1180, 860)

        # 状态
        self.target_dir: str = ''
        self.rename_files: list[tuple[str, int, float]] = []
        self.rename_pending: list[tuple[str, str]] = []
        self.rename_history: list[tuple[str, str]] = []
        self.scan_thread: Optional[RenameScanThread] = None
        self.rename_thread: Optional[RenameThread] = None
        self.last_operation_results = []
        self._retrying_rename = False
        self._deferred_rename_pending = []
        self._pending_operation_kind = '批量重命名'
        self._deferred_operation_kind = '批量重命名'
        self._plan_revision = 0
        self._confirmed_plan_context = None
        self._scan_snapshots = {}
        self._undo_snapshots = {}
        self._next_source_snapshots = None
        self._scanning = False
        self._renaming = False
        self._retired_threads = []

        self._build_ui()
        self._connect_signals()

    # ── UI 构建 ──────────────────────────────────

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setSpacing(10)
        main_layout.setContentsMargins(22, 16, 22, 14)

        main_layout.addWidget(make_header(
            "FILEFLOW / RENAME", "批量重命名",
            "扫描文件夹，设置命名规则，再预览并勾选要改名的文件。", self))

        # ─── 目录选择 ───
        dir_group, dir_layout = _rename_section()
        dir_row = QHBoxLayout()
        dir_row.setSpacing(8)
        _rename_heading(dir_row, "文件夹", "folder")
        self.dir_edit = PathLineEdit()
        self.dir_edit.setPlaceholderText("选择要重命名的文件夹…")
        self.dir_edit.setReadOnly(True)
        dir_row.addWidget(self.dir_edit, stretch=1)
        self.dir_btn = QPushButton("选择文件夹")
        self.dir_btn.setIcon(icon("folder"))
        self.dir_btn.setMinimumWidth(122)
        dir_row.addWidget(self.dir_btn)
        self.scan_btn = QPushButton("扫描文件")
        self.scan_btn.setIcon(icon("search", "#FFFFFF"))
        self.scan_btn.setMinimumWidth(132)
        self.scan_btn.setProperty("role", "primary")
        dir_row.addWidget(self.scan_btn)
        dir_layout.addLayout(dir_row)
        main_layout.addWidget(dir_group)

        # ─── 重命名规则 ───
        rule_group, rule_layout = _rename_section()

        # 格式行
        fmt_row = QHBoxLayout()
        fmt_row.setSpacing(8)
        _rename_heading(fmt_row, "命名规则", "rename")
        self.pattern_edit = QLineEdit()
        self.pattern_edit.setPlaceholderText(
            "如 旅行_{idx}{ext} → 旅行_001.jpg")
        self.pattern_edit.setStyleSheet(
            "QLineEdit {font-family: Consolas, 'Microsoft YaHei UI'; font-size: 14px;}"
            "QLineEdit:enabled {color: #086F64; background: #F6FCFA;}"
            "QLineEdit:focus {background: #FFFFFF;}")
        fmt_row.addWidget(self.pattern_edit, stretch=1)
        self.help_btn = QPushButton("规则示例")
        self.help_btn.setMinimumWidth(112)
        self.help_btn.setToolTip("查看如何组合固定文字、序号和文件信息，以及改名后的示例。")
        fmt_row.addWidget(self.help_btn)
        rule_layout.addLayout(fmt_row)

        # 占位符按钮栏
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        insert_label = QLabel("插入信息")
        insert_label.setObjectName("muted")
        insert_label.setMinimumWidth(92)
        btn_row.addWidget(insert_label)

        self.btn_name = QPushButton("文件名")
        self.btn_name.setToolTip("加入 {name}，保留原文件名，不含 .jpg 等扩展名。")
        btn_row.addWidget(self.btn_name)

        self.btn_ext = QPushButton("扩展名")
        self.btn_ext.setToolTip("加入 {ext}，保留 .jpg、.mp4 等扩展名。通常建议放在规则末尾。")
        btn_row.addWidget(self.btn_ext)

        self.btn_parent = QPushButton("文件夹名")
        self.btn_parent.setToolTip("加入 {parent}，使用文件所在文件夹的名称。")
        btn_row.addWidget(self.btn_parent)

        # 序号下拉
        self.btn_index = QPushButton("序号")
        self.btn_index.setToolTip("为文件加入递增序号，如 001、002。序号按下方文件排序生成。")
        self.index_menu = QMenu(self)
        self.index_menu.addAction("数字序号：001、002…").triggered.connect(
            lambda: self._insert_at_cursor("{idx}"))
        self.index_menu.addAction("字母序号：A、B…AA…").triggered.connect(
            lambda: self._insert_at_cursor("{letter}"))
        self.index_menu.addAction("自定义序号…").triggered.connect(
            self._insert_custom_num)
        self.btn_index.setMenu(self.index_menu)
        btn_row.addWidget(self.btn_index)

        # 日期下拉
        self.btn_date = QPushButton("修改日期")
        self.btn_date.setToolTip("把文件的最后修改日期加入新名称，可选择日期显示方式。")
        self.date_menu = QMenu(self)
        date_formats = [
            ("年-月-日，如 2026-10-22", "%Y-%m-%d"),
            ("年月日，如 20261022", "%Y%m%d"),
            ("日期和时间，如 2026-10-22 14-30-05", "%Y-%m-%d %H-%M-%S"),
            ("年月日时分秒，如 20261022143005", "%Y%m%d%H%M%S"),
            ("月-日，如 10-22", "%m-%d"),
            ("时-分-秒，如 14-30-05", "%H-%M-%S"),
        ]
        for label, fmt in date_formats:
            placeholder = f"{{date:{fmt}}}"
            action = self.date_menu.addAction(label)
            action.triggered.connect(
                lambda checked, p=placeholder: self._insert_at_cursor(p))
        self.btn_date.setMenu(self.date_menu)
        btn_row.addWidget(self.btn_date)

        # EXIF 级联下拉
        self.btn_exif = QPushButton("图片信息")
        self.btn_exif.setToolTip("加入图片里保存的拍摄时间、相机品牌等信息。图片没有对应信息时，该部分可能为空，请先预览。")
        self.exif_menu = QMenu(self)
        self._build_exif_menu()
        self.btn_exif.setMenu(self.exif_menu)
        btn_row.addWidget(self.btn_exif)

        # 视频信息下拉
        self.btn_video = QPushButton("视频信息")
        self.btn_video.setToolTip("加入视频时长、创建时间或分辨率。文件没有对应信息时，该部分可能为空，请先预览。")
        self.video_menu = QMenu(self)
        self._build_video_menu()
        self.btn_video.setMenu(self.video_menu)
        btn_row.addWidget(self.btn_video)

        for button in (self.btn_name, self.btn_ext, self.btn_parent,
                       self.btn_index, self.btn_date, self.btn_exif,
                       self.btn_video):
            button.setStyleSheet(
                "QPushButton:enabled {color: #335A8B; background: #F2F6FC; border-color: #DFE8F5;}"
                "QPushButton:hover, QPushButton:focus {background: #E7EFFA; border-color: #9DB9E1;}"
                "QPushButton:pressed {background: #DAE8FA;}"
                "QPushButton::menu-indicator {subcontrol-origin: padding;"
                "subcontrol-position: center right; right: 6px;}"
                + ("QPushButton {padding-right: 22px;}" if button.menu() else ""))
        btn_row.addStretch()
        rule_layout.addLayout(btn_row)

        # 文本插入单独成行，避免占位符菜单与输入框互相挤压。
        text_row = QHBoxLayout()
        text_row.setSpacing(8)
        text_label = QLabel("固定文字")
        text_label.setObjectName("muted")
        text_label.setMinimumWidth(92)
        text_row.addWidget(text_label)
        self.text_input = QLineEdit()
        self.text_input.setPlaceholderText("如 旅行_ 或 备份_，插入到命名规则的光标位置")
        text_row.addWidget(self.text_input, 1)
        self.btn_text_insert = QPushButton("插入文本")
        self.btn_text_insert.setIcon(icon("plus"))
        self.btn_text_insert.setMinimumWidth(112)
        self.btn_text_insert.clicked.connect(self._insert_custom_text)
        text_row.addWidget(self.btn_text_insert)
        rule_layout.addLayout(text_row)
        main_layout.addWidget(rule_group)

        # ─── 文件清单与排序 ───
        table_card, table_layout = _rename_section()
        sort_row = QHBoxLayout()
        sort_row.setSpacing(8)
        _rename_heading(sort_row, "文件清单", "files")
        self.summary_label = QLabel("尚未扫描")
        self.summary_label.setObjectName("muted")
        self.summary_label.setWordWrap(True)
        self.summary_label.setMinimumWidth(68)
        sort_row.addWidget(self.summary_label)
        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        self.status_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setStyleSheet("color: #147D70; font-size: 12px;")
        sort_row.addWidget(self.status_label, 1)
        sort_row.addWidget(QLabel("文件排序"))
        self.sort_combo = QComboBox()
        self.sort_combo.addItems([
            "按名称排序（2 在 10 前）",
            "字母序 (A→Z)",
            "字母序 (Z→A)",
            "修改日期 (新→旧)",
            "修改日期 (旧→新)",
            "文件大小 (大→小)",
            "文件大小 (小→大)",
        ])
        self.sort_combo.setToolTip("序号按这里的文件顺序生成。请先调整顺序，再点击「预览重命名」。")
        self.sort_combo.setMinimumWidth(210)
        sort_row.addWidget(self.sort_combo)
        table_layout.addLayout(sort_row)

        # ─── 进度 ───
        progress_row = QHBoxLayout()
        progress_row.setSpacing(10)
        self.progress_bar = QProgressBar()
        self.progress_bar.setVisible(False)
        progress_row.addWidget(self.progress_bar, stretch=1)
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.setIcon(icon("close"))
        self.cancel_btn.setVisible(False)
        self.cancel_btn.setMinimumWidth(92)
        progress_row.addWidget(self.cancel_btn)
        table_layout.addLayout(progress_row)

        # ─── 结果表格 ───
        self.table = QTableWidget()
        self.table.setColumnCount(5)
        self.table.setHorizontalHeaderLabels(
            ["原文件名", "新名称预览", "大小", "修改日期", "所在文件夹"])
        self.table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(0, 230)
        self.table.setColumnWidth(1, 250)
        self.table.setColumnWidth(2, 100)
        self.table.setColumnWidth(3, 172)
        self.table.horizontalHeader().setMinimumSectionSize(90)
        style_table(self.table)
        self.table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        attach_photo_previews(self.table, 0, lambda row: self.table.item(row, 0).toolTip())
        self.table.setSortingEnabled(False)  # 自己管理排序
        self.table.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(
            self._on_table_context_menu)
        self.table.doubleClicked.connect(self._on_table_double_click)
        attach_empty_state(self.table, "等待扫描文件",
                           "扫描后，可以在这里对照原名和新名称。", "rename")
        table_layout.addWidget(self.table, stretch=1)
        main_layout.addWidget(table_card, stretch=1)

        # ─── 底部操作 ───
        bottom = QHBoxLayout()
        bottom.setSpacing(10)
        self.undo_btn = QPushButton("撤销重命名")
        self.undo_btn.setIcon(icon("undo"))
        self.undo_btn.setEnabled(False)
        bottom.addWidget(self.undo_btn)
        self.results_btn = QPushButton('查看上次结果')
        self.results_btn.setProperty('role', 'ghost')
        self.results_btn.setEnabled(False)
        self.results_btn.clicked.connect(self._show_rename_results)
        bottom.addWidget(self.results_btn)
        bottom.addStretch()
        self.preview_btn = QPushButton("预览重命名")
        self.preview_btn.setIcon(icon("search", "#087F72"))
        self.preview_btn.setProperty("role", "tint")
        self.preview_btn.setMinimumWidth(144)
        self.preview_btn.setEnabled(False)
        bottom.addWidget(self.preview_btn)
        self.apply_btn = QPushButton("执行重命名")
        self.apply_btn.setToolTip("按已确认的清单修改文件名；取消后尚未改名的文件可以继续处理。")
        self.apply_btn.setIcon(icon("check", "#FFFFFF"))
        self.apply_btn.setMinimumWidth(156)
        self.apply_btn.setProperty("role", "primary")
        self.apply_btn.setEnabled(False)
        bottom.addWidget(self.apply_btn)
        main_layout.addLayout(bottom)

        # 状态栏
        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage("请选择文件夹，再扫描要改名的文件。")

    def _build_exif_menu(self):
        """构建 EXIF 级联菜单"""
        self.exif_menu.clear()

        # 相机信息
        cam_menu = self.exif_menu.addMenu("相机信息")
        for tag in ['Make', 'Model']:
            action = cam_menu.addAction({'Make': '相机品牌', 'Model': '相机型号'}[tag])
            action.triggered.connect(
                lambda checked, t=tag: self._insert_at_cursor(
                    f"{{exif:{t}}}"))

        # 拍摄参数
        shoot_menu = self.exif_menu.addMenu("拍摄参数")

        # DateTimeOriginal 带日期格式级联
        date_menu = shoot_menu.addMenu("拍摄时间")
        date_formats = [
            ("默认 (2026-03-22 17-02-51)", "{exif:DateTimeOriginal}"),
            ("年月日 (20260322)", "{exif:DateTimeOriginal:%Y%m%d}"),
            ("年-月-日 (2026-03-22)", "{exif:DateTimeOriginal:%Y-%m-%d}"),
            ("年月日时分秒 (20260322170251)", "{exif:DateTimeOriginal:%Y%m%d%H%M%S}"),
            ("年-月-日 时-分-秒", "{exif:DateTimeOriginal:%Y-%m-%d %H-%M-%S}"),
            ("年-月-日 时-分", "{exif:DateTimeOriginal:%Y-%m-%d %H-%M}"),
            ("月-日 时-分", "{exif:DateTimeOriginal:%m-%d %H-%M}"),
            ("时-分-秒", "{exif:DateTimeOriginal:%H-%M-%S}"),
        ]
        for label, placeholder in date_formats:
            action = date_menu.addAction(label)
            action.triggered.connect(
                lambda checked, p=placeholder: self._insert_at_cursor(p))

        for tag in ['ISOSpeedRatings', 'FNumber',
                     'ExposureTime', 'FocalLength']:
            label = {'ISOSpeedRatings': '感光度（ISO）',
                     'FNumber': '光圈',
                     'ExposureTime': '曝光时间',
                     'FocalLength': '焦距'}.get(tag, tag)
            action = shoot_menu.addAction(label)
            action.triggered.connect(
                lambda checked, t=tag: self._insert_at_cursor(
                    f"{{exif:{t}}}"))

    def _build_video_menu(self):
        """构建视频元数据级联菜单"""
        self.video_menu.clear()

        # 时长
        dur_menu = self.video_menu.addMenu("视频时长")
        dur_formats = [
            ("默认 (2.1s 或 1-30)", "{video:Duration}"),
            ("时-分-秒 (1-30-00)", "{video:Duration:%H-%M-%S}"),
            ("分-秒 (30-00)", "{video:Duration:%M-%S}"),
            ("秒数 (5400s)", "{video:Duration:%s}"),
        ]
        for label, placeholder in dur_formats:
            action = dur_menu.addAction(label)
            action.triggered.connect(
                lambda checked, p=placeholder: self._insert_at_cursor(p))

        # 创建时间
        time_menu = self.video_menu.addMenu("视频创建时间")
        time_formats = [
            ("默认 (2026-03-13 11-36-58)", "{video:CreationTime}"),
            ("年月日 (20260313)", "{video:CreationTime:%Y%m%d}"),
            ("年-月-日 (2026-03-13)", "{video:CreationTime:%Y-%m-%d}"),
            ("年-月-日 时-分-秒", "{video:CreationTime:%Y-%m-%d %H-%M-%S}"),
        ]
        for label, placeholder in time_formats:
            action = time_menu.addAction(label)
            action.triggered.connect(
                lambda checked, p=placeholder: self._insert_at_cursor(p))

        # 分辨率（带格式级联）
        res_menu = self.video_menu.addMenu("画面分辨率")
        res_formats = [
            ("默认 (1920x1080)", "{video:Resolution}"),
            ("1080P / 2160P 格式", "{video:Resolution:P}"),
            ("4K / 2K / 8K 格式", "{video:Resolution:K}"),
            ("仅宽度 (1920)", "{video:Resolution:W}"),
            ("仅高度 (1080)", "{video:Resolution:H}"),
        ]
        for label, placeholder in res_formats:
            action = res_menu.addAction(label)
            action.triggered.connect(
                lambda checked, p=placeholder: self._insert_at_cursor(p))

        # 编码
        action = self.video_menu.addAction("视频编码")
        action.triggered.connect(
            lambda: self._insert_at_cursor("{video:Codec}"))

    def _insert_at_cursor(self, text: str):
        """在格式编辑框的光标位置插入文本"""
        cursor = self.pattern_edit.cursorPosition()
        current = self.pattern_edit.text()
        new_text = current[:cursor] + text + current[cursor:]
        self.pattern_edit.setText(new_text)
        self.pattern_edit.setFocus()
        self.pattern_edit.setCursorPosition(cursor + len(text))

    def _insert_custom_num(self):
        """弹出对话框输入自定义序号参数"""
        params, ok = QInputDialog.getText(
            self, "自定义序号",
            "依次输入：从几开始，每次增加多少，至少显示几位；用英文逗号分隔。\n"
            "例如 1,1,4 → 0001、0002、0003…\n"
            "例如 0,2,3 → 000、002、004…\n"
            "不够位数时，前面会补 0。序号按文件排序生成。",
            text="1,1,4")
        if ok and params.strip():
            self._insert_at_cursor(f"{{num:{params.strip()}}}")

    def _insert_custom_text(self):
        """插入用户在文本框中输入的自定义文本"""
        text = self.text_input.text()
        if text:
            self._insert_at_cursor(text)

    # ── 信号连接 ─────────────────────────────────

    def _connect_signals(self):
        self.dir_btn.clicked.connect(self._browse_dir)
        self.dir_edit.textChanged.connect(self._on_directory_changed)
        self.scan_btn.clicked.connect(self._start_scan)
        self.cancel_btn.clicked.connect(self._cancel_operation)
        self.sort_combo.currentIndexChanged.connect(self._on_sort_changed)
        self.pattern_edit.textChanged.connect(self._on_pattern_changed)
        self.preview_btn.clicked.connect(self._open_preview)
        self.apply_btn.clicked.connect(self._start_rename)
        self.undo_btn.clicked.connect(self._undo_rename)
        self.help_btn.clicked.connect(self._show_help)
        # 占位符按钮
        self.btn_name.clicked.connect(
            lambda: self._insert_at_cursor("{name}"))
        self.btn_ext.clicked.connect(
            lambda: self._insert_at_cursor("{ext}"))
        self.btn_parent.clicked.connect(
            lambda: self._insert_at_cursor("{parent}"))

    # ── 目录 & 扫描 ──────────────────────────────

    def _plan_context(self):
        return (os.path.normcase(os.path.abspath(self.dir_edit.text().strip())),
                self.pattern_edit.text(), self.sort_combo.currentIndex(),
                self._plan_revision)

    def _invalidate_rename_plan(self, message='设置已改变，请重新预览并确认要改名的文件。'):
        had_plan = bool(self.rename_pending or self._deferred_rename_pending)
        self._plan_revision += 1
        self._confirmed_plan_context = None
        self.rename_pending = []
        self._deferred_rename_pending = []
        self._pending_operation_kind = '批量重命名'
        self._deferred_operation_kind = '批量重命名'
        if not self._task_is_busy():
            self._retrying_rename = False
        self._next_source_snapshots = None
        self._next_history_parent_id = None
        self.apply_btn.setText('执行重命名')
        self.apply_btn.setEnabled(False)
        if had_plan:
            self.summary_label.setText(message)
            self.status_bar.showMessage(message)

    def _on_directory_changed(self, _path):
        self._invalidate_rename_plan('文件夹已改变，请先扫描，再预览并确认要改名的文件。')
        self.rename_files = []
        self._scan_snapshots = {}
        self.target_dir = ''
        self.table.setRowCount(0)
        self.preview_btn.setEnabled(False)
        self.status_label.setText('请扫描当前文件夹')

    def _browse_dir(self):
        path = select_directory(
            self, "选择要重命名的文件夹", self.dir_edit.text().strip())
        if path:
            self._set_target_dir(path)

    def _set_target_dir(self, path: str):
        if self._task_is_busy() or getattr(self, '_closing', False):
            return
        if not os.path.isdir(path):
            return
        path = os.path.normpath(os.path.abspath(path))
        remember_directory(path)
        self.dir_edit.setText(path)

    def _start_scan(self):
        if self._task_is_busy() or getattr(self, '_closing', False):
            return
        target = self.dir_edit.text().strip()
        if not target:
            QMessageBox.warning(self, "请选择文件夹", "先选择要重命名的文件夹，再点击「扫描文件」。")
            return
        if not os.path.isdir(target):
            QMessageBox.warning(self, "找不到文件夹", f"请重新选择文件夹，或连接移动硬盘、网络共享后重试：\n{target}")
            return

        self.target_dir = target
        self._invalidate_rename_plan()
        self.rename_files = []
        self.rename_history = []
        self._scan_snapshots = {}
        self._undo_snapshots = {}
        self.preview_btn.setEnabled(False)
        self.apply_btn.setEnabled(False)
        self.undo_btn.setEnabled(False)

        self._set_ui_state(True)
        self.scan_btn.setText("扫描中…")
        self.status_bar.showMessage("正在扫描文件…")
        self.status_label.setText("")

        self.scan_thread = RenameScanThread(target)
        self.scan_thread.finished.connect(self._on_scan_finished)
        self.scan_thread.error.connect(self._on_scan_error)
        self.scan_thread.start()

    def _on_scan_finished(self, results: list):
        thread = self.scan_thread
        cancelled = bool(thread and thread._cancelled)
        self._scan_snapshots = dict(getattr(thread, 'file_snapshots', {}) or {})
        self._retire_thread(thread)
        self.scan_thread = None
        self.rename_files = results
        if getattr(self, '_closing', False):
            self._scanning = False
            return
        self._set_ui_state(False)
        self.scan_btn.setText("扫描文件")
        self.preview_btn.setEnabled(len(results) > 0)

        # 应用当前排序
        self._apply_sort()
        self._populate_table()
        self.summary_label.setText(
            f"{format_count(len(results), '个文件', '个文件')}")
        self.status_bar.showMessage(
            f"扫描完成 — {format_count(len(results), '个文件', '个文件')}")
        if cancelled:
            self.summary_label.setText(f'已停止扫描 · 目前找到 {len(results)} 个文件，可能还有文件没有显示')
            self.status_bar.showMessage(self.summary_label.text())

    def _on_scan_error(self, msg: str):
        self._retire_thread(self.scan_thread)
        self.scan_thread = None
        self._set_ui_state(False)
        self.scan_btn.setText("扫描文件")
        if not getattr(self, '_closing', False):
            QMessageBox.critical(self, "扫描错误", msg)

    # ── 排序 ─────────────────────────────────────

    SORT_MODES = [
        'natural', 'alpha_asc', 'alpha_desc',
        'mtime_desc', 'mtime_asc', 'size_desc', 'size_asc',
    ]

    def _apply_sort(self):
        """对 self.rename_files 应用当前排序模式"""
        if not self.rename_files:
            return
        mode = self.SORT_MODES[self.sort_combo.currentIndex()]
        if mode == 'natural':
            self.rename_files.sort(
                key=lambda x: _natural_key(os.path.basename(x[0])))
        elif mode == 'alpha_asc':
            self.rename_files.sort(
                key=lambda x: os.path.basename(x[0]).lower())
        elif mode == 'alpha_desc':
            self.rename_files.sort(
                key=lambda x: os.path.basename(x[0]).lower(), reverse=True)
        elif mode == 'mtime_desc':
            self.rename_files.sort(key=lambda x: x[2], reverse=True)
        elif mode == 'mtime_asc':
            self.rename_files.sort(key=lambda x: x[2])
        elif mode == 'size_desc':
            self.rename_files.sort(key=lambda x: x[1], reverse=True)
        elif mode == 'size_asc':
            self.rename_files.sort(key=lambda x: x[1])

    def _on_sort_changed(self, _index: int):
        self._invalidate_rename_plan()
        if self.rename_files:
            self._apply_sort()
            self._populate_table()

    # ── 表格 ─────────────────────────────────────

    _PREVIEW_LIMIT = 50  # 预览最多计算前 N 个文件

    def _populate_table(self):
        """用当前 self.rename_files 填充表格"""
        self.table.setRowCount(len(self.rename_files))
        for row, (path, size, mtime) in enumerate(self.rename_files):
            name_item = QTableWidgetItem(os.path.basename(path))
            name_item.setToolTip(path)
            self.table.setItem(row, 0, name_item)

            # 预览列（初始为空，由 _on_pattern_changed 填充）
            preview_item = QTableWidgetItem("")
            self.table.setItem(row, 1, preview_item)

            size_item = QTableWidgetItem(format_size(size))
            size_item.setTextAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(row, 2, size_item)

            date_str = datetime.fromtimestamp(mtime).strftime(
                '%Y-%m-%d %H:%M')
            date_item = QTableWidgetItem(date_str)
            self.table.setItem(row, 3, date_item)

            dir_item = QTableWidgetItem(os.path.dirname(path))
            dir_item.setToolTip(path)
            self.table.setItem(row, 4, dir_item)

        # 刷新预览列
        self._refresh_preview_column()

    def _on_pattern_changed(self, _text: str):
        """格式编辑框内容变化时实时刷新预览列"""
        self._invalidate_rename_plan()
        self._refresh_preview_column()

    def _refresh_preview_column(self):
        """根据当前格式刷新预览列（最多前 PREVIEW_LIMIT 个文件）"""
        pattern = self.pattern_edit.text()
        limit = min(len(self.rename_files), self._PREVIEW_LIMIT)
        truncated = len(self.rename_files) > self._PREVIEW_LIMIT

        try:
            _validate_number_rule(pattern)
            rule_error = ''
        except ValueError as error:
            rule_error = str(error)
        self.preview_btn.setEnabled(bool(limit and pattern.strip() and not rule_error)
                                    and not self._task_is_busy())
        if not pattern.strip() or rule_error:
            # 清空预览列
            for row in range(limit):
                item = self.table.item(row, 1)
                if item:
                    item.setText("")
                    item.setToolTip("")
            self.status_label.setText(rule_error)
            self.status_label.setStyleSheet('color: #A1463A; font-size: 12px;')
            self.status_label.setToolTip(rule_error)
            return

        invalid_count = 0
        for i in range(limit):
            path, size, mtime = self.rename_files[i]
            if i < self.table.rowCount():
                item = self.table.item(i, 1)
                if item:
                    try:
                        new_name = generate_rename_filename(pattern, path, i + 1, mtime)
                    except ValueError as error:
                        invalid_count += 1
                        item.setText('名称无效')
                        item.setToolTip(str(error))
                        item.setForeground(QBrush(QColor('#A1463A')))
                        continue
                    item.setText(new_name)
                    item.setToolTip(new_name)

                    # 高亮变更
                    old_name = os.path.basename(path)
                    if new_name != old_name:
                        item.setForeground(QBrush(QColor("#147D70")))
                    else:
                        item.setForeground(QBrush(QColor("#708392")))

        msg = f"预览前 {limit} 个新名称" if truncated else "新名称预览"
        if not limit:
            msg = ''
        if invalid_count:
            msg += f' · {invalid_count} 个名称无效，请查看对应行'
        self.status_label.setStyleSheet('color: %s; font-size: 12px;' %
                                       ('#A1463A' if invalid_count else '#147D70'))
        self.status_label.setText(msg)
        self.status_label.setToolTip('这里只预览前 %d 个新名称。点击「预览重命名」可检查全部文件；此处不会修改文件名。' % limit
                                     if truncated else '这里只显示改名后的样子，尚未修改文件名。')

    # ── 右键菜单 & 双击 ───────────────────────────

    def _on_table_context_menu(self, pos):
        row = self.table.rowAt(pos.y())
        if row < 0 or row >= len(self.rename_files):
            return
        self.table.selectRow(row)
        path = self.rename_files[row][0]
        if not os.path.exists(path):
            return

        menu = QMenu(self)
        open_action = menu.addAction(icon("files"), "打开文件")
        folder_action = menu.addAction(icon("folder"), "打开所在文件夹")
        action = menu.exec(self.table.viewport().mapToGlobal(pos))
        if action == open_action:
            try:
                os.startfile(path)
            except Exception as e:
                QMessageBox.warning(self, "打开失败",
                                    f"{path}\n\n{str(e)}")
        elif action == folder_action:
            try:
                subprocess.Popen(
                    ['explorer', '/select,', os.path.normpath(path)])
            except Exception as e:
                QMessageBox.warning(self, "打开失败", str(e))

    def _on_table_double_click(self, index):
        row = index.row()
        if 0 <= row < len(self.rename_files):
            path = self.rename_files[row][0]
            if os.path.exists(path):
                try:
                    os.startfile(path)
                except Exception as e:
                    QMessageBox.warning(self, "打开失败",
                                        f"{path}\n\n{str(e)}")

    # ── 预览 & 执行 ──────────────────────────────

    def _open_preview(self):
        if not self.rename_files or self._task_is_busy() or getattr(self, '_closing', False):
            return
        pattern = self.pattern_edit.text()
        if not pattern.strip():
            QMessageBox.warning(self, "请先设置规则", "请输入重命名规则，或点击文件信息按钮组合新名称，再查看预览。")
            return

        context = self._plan_context()
        dialog = RenamePreviewDialog(
            self.rename_files, pattern, self.target_dir, self)
        result = dialog.exec()
        if getattr(self, '_closing', False) or sip.isdeleted(dialog):
            return
        pairs = dialog.get_rename_pairs() if result == QDialog.DialogCode.Accepted else []
        dialog.deleteLater()
        if result == QDialog.DialogCode.Accepted:
            if self._task_is_busy() or getattr(self, '_closing', False):
                return
            if context != self._plan_context():
                self._invalidate_rename_plan()
                QMessageBox.warning(self, '请重新预览', '文件夹、排序或规则已经改变，请重新检查预览后再执行。')
                return
            self.rename_pending = pairs
            self._confirmed_plan_context = context
            self._pending_operation_kind = '批量重命名'
            self._retrying_rename = False
            self._deferred_rename_pending = []
            self.apply_btn.setText('执行重命名')
            self.apply_btn.setEnabled(bool(self.rename_pending))
            self.undo_btn.setEnabled(False)
            self.summary_label.setText(
                f"{format_count(len(self.rename_files), '个文件', '个文件')}"
                f" — 待重命名: {len(self.rename_pending)} 个")
            self.status_bar.showMessage(
                f"已确认 {len(self.rename_pending)} 个重命名操作")

    def _start_rename(self):
        if self._task_is_busy() or getattr(self, '_closing', False):
            return
        if (self._confirmed_plan_context is not None
                and self._confirmed_plan_context != self._plan_context()):
            self._invalidate_rename_plan()
        history_parent = getattr(self, '_next_history_parent_id', None)
        self._next_history_parent_id = None
        if not self.rename_pending:
            QMessageBox.warning(self, "请先确认文件清单", "点击「预览重命名」，勾选文件并确认选择后，再执行重命名。")
            return
        if self.apply_btn.text() == '继续未处理文件':
            self._retrying_rename = True
            history_parent = history_parent or getattr(self, '_last_history_id', None)

        self._set_rename_ui_state(True)
        self.status_bar.showMessage("正在重命名文件…")

        self.rename_thread = RenameThread(self.rename_pending)
        self.rename_thread.history_kind = self._pending_operation_kind
        self.rename_thread.plan_context = self._plan_context()
        snapshots = self._next_source_snapshots
        self._next_source_snapshots = None
        if snapshots is None:
            snapshots = self._scan_snapshots
        self.rename_thread.source_snapshots = {
            path: lookup_snapshot(snapshots, path) for path, _ in self.rename_pending}
        self.rename_thread.history_parent_id = history_parent
        self.rename_thread.progress.connect(self._on_rename_progress)
        self.rename_thread.current_file.connect(self._show_renamed_file)
        self.rename_thread.finished.connect(self._on_rename_finished)
        self.rename_thread.start()

    def _show_renamed_file(self, name):
        label = self.status_label
        label.setToolTip(name)
        label.setText(label.fontMetrics().elidedText(
            f"已重命名  {name}", Qt.TextElideMode.ElideMiddle, max(40, label.width() - 4)))

    def _show_rename_results(self):
        if self.last_operation_results:
            OperationResultsDialog('重命名结果', self.last_operation_results, self,
                                   retry_callback=self._retry_rename_results, cancelled=getattr(self, '_last_operation_cancelled', False)).exec()

    def _retry_rename_results(self, records, *, operation_kind=None):
        if self._task_is_busy() or getattr(self, '_closing', False):
            return
        records = [row for row in records if row.get('status') == '失败']
        if not records:
            return
        if any(not row.get('source_snapshot') for row in records):
            QMessageBox.warning(self, '请重新扫描后再试', '这条记录缺少上次选择文件时的检查信息，无法确认现在的文件是否相同。请重新扫描文件夹，核对新文件名后再执行。')
            return
        if operation_kind is None:
            operation_kind = ('重命名撤销' if all(
                (row.get('operation_kind') == '重命名撤销' if row.get('operation_kind')
                 else (row['target'], row['path']) in self.rename_history)
                for row in records) else '批量重命名')
        self._next_source_snapshots = {row['path']: dict(row['source_snapshot']) for row in records}
        if not getattr(self, '_next_history_parent_id', None):
            self._next_history_parent_id = getattr(self, '_last_history_id', None)
        self._deferred_rename_pending = list(self.rename_pending)
        self._deferred_operation_kind = self._pending_operation_kind
        self.rename_pending = [(row['path'], row['target']) for row in records]
        self._pending_operation_kind = operation_kind
        self._confirmed_plan_context = self._plan_context()
        if operation_kind == '重命名撤销':
            # These pairs describe work still needed to restore original names.
            # A successful retry consumes them instead of becoming a new undo.
            for row in records:
                original_pair = (row['target'], row['path'])
                if original_pair not in self.rename_history:
                    self.rename_history.append(original_pair)
                self._undo_snapshots[row['path']] = dict(row['source_snapshot'])
        self._retrying_rename = True
        self._start_rename()

    def _on_rename_progress(self, done: int, total: int):
        self.progress_bar.setValue(int(done / total * 100))
        self.status_bar.showMessage(f"重命名中: {done}/{total}")

    def _on_rename_finished(self, success: int, fail: int,
                            errors: list = None,
                            actual_pairs: list = None):
        thread = self.rename_thread
        self._last_history_id = getattr(thread, 'history_id', None)
        self.last_operation_results = list(thread.results) if thread else []
        cancelled = bool(thread and thread.cancelled)
        self._last_operation_cancelled = cancelled
        self._retire_thread(thread)
        self.rename_thread = None
        self._set_rename_ui_state(False)
        operation_kind = getattr(thread, 'history_kind', self._pending_operation_kind)
        settings_changed = getattr(thread, 'plan_context', self._plan_context()) != self._plan_context()

        # 撤销只能包含确实执行成功的实际路径。
        # 失败或取消后未执行的任务绝不能进入历史。
        if operation_kind == '重命名撤销':
            restored = {(target, source) for source, target in (actual_pairs or [])}
            self.rename_history = [pair for pair in self.rename_history if pair not in restored]
        elif self._retrying_rename:
            self.rename_history.extend(actual_pairs or [])
        else:
            self.rename_history = list(actual_pairs or [])
            self._undo_snapshots = {}
        for row in self.last_operation_results:
            if row['status'] == '成功':
                self._scan_snapshots.pop(row['path'], None)
                if operation_kind == '重命名撤销':
                    self._undo_snapshots.pop(row['path'], None)
                snapshot = row.get('target_snapshot')
                if snapshot:
                    if operation_kind != '重命名撤销':
                        self._undo_snapshots[row['target']] = dict(snapshot)
                    self._scan_snapshots[row['target']] = dict(snapshot)
        self._retrying_rename = False
        self.rename_pending = list(self._deferred_rename_pending)
        if operation_kind != '重命名撤销':
            self.rename_pending += [(row['path'], row['target']) for row in self.last_operation_results
                                    if row['status'] == '未处理']
        if settings_changed:
            self.rename_pending = []
        # Cancelled undo retries remain in rename_history for the undo button;
        # do not mix them with a deferred forward rename plan.
        self._pending_operation_kind = self._deferred_operation_kind
        self._deferred_rename_pending = []
        self._deferred_operation_kind = '批量重命名'
        self._confirmed_plan_context = self._plan_context() if self.rename_pending else None
        changed = dict(actual_pairs or [])
        self.rename_files = [(changed.get(path, path), size, mtime)
                             for path, size, mtime in self.rename_files]
        self._populate_table()
        self.apply_btn.setEnabled(bool(self.rename_pending))
        self.apply_btn.setText('继续未处理文件' if self.rename_pending else '执行重命名')
        self.results_btn.setEnabled(bool(self.last_operation_results))
        self.undo_btn.setEnabled(bool(self.rename_history))
        summary = summarize_results(self.last_operation_results, cancelled)
        from task_center import remember_result
        remember_result(getattr(thread, 'history_kind', '批量重命名'), self._last_history_id,
                        summary, self.target_dir)
        if getattr(thread, 'history_error', ''):
            summary += '；没有保存到操作历史，原因见提示。'
            self.summary_label.setToolTip(thread.history_error)
        self.summary_label.setText(summary)
        self.status_bar.showMessage(summary)
        if not getattr(self, '_closing', False):
            QMessageBox.information(self, '重命名结果', summary +
                                    '\n\n已改名的文件已更新到列表。点击「查看上次结果」可了解失败原因，并只重试失败文件。')

    def _undo_rename(self):
        if self._task_is_busy() or getattr(self, '_closing', False):
            return
        if not self.rename_history:
            QMessageBox.warning(self, "没有可撤销的改名", "本窗口还没有成功改名的文件，或上一次改名已经撤销。")
            return

        reply = QMessageBox.question(
            self, "确认撤销",
            f"将把 {len(self.rename_history)} 个文件恢复为改名前的名称。\n\n"
            f"如果文件已改变，或原名称已被占用，该文件会保留当前名称，并说明原因。\n\n要恢复原名吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if reply != QMessageBox.StandardButton.Yes:
            return
        if self._task_is_busy() or getattr(self, '_closing', False):
            return

        from task_guard import reserve_paths, TaskConflictError
        try:
            roots = [os.path.dirname(path) for pair in self.rename_history for path in pair]
            with reserve_paths(write_paths=roots, operation='撤销重命名'):
                self._undo_rename_reserved()
        except Exception as error:
            records = [dict(path=new, target=old, status='失败', reason=str(error),
                            operation_kind='重命名撤销',
                            source_snapshot=self._undo_snapshots.get(new))
                       for old, new in reversed(self.rename_history)]
            self.last_operation_results = records
            self.results_btn.setEnabled(bool(records))
            self._save_undo_history(records)
            QMessageBox.warning(self, '无法撤销', str(error))

    def _undo_rename_reserved(self):
        success = 0
        fail = 0
        restored_paths = {}
        remaining_history = []
        records = []
        for old_path, new_path in reversed(self.rename_history):
            try:
                old_path = _rename_target(new_path, old_path)
                observed = require_snapshot(new_path, self._undo_snapshots.get(new_path))
                if os.path.lexists(old_path) and not _same_rename_path(new_path, old_path):
                    raise FileExistsError('原文件名已被另一个文件或文件夹使用，本次没有撤销。请先处理同名文件后再试：' + old_path)
                committed_identity = {key: value for key, value in observed.items() if key != 'ctime_ns'}
                os.rename(new_path, old_path)
                success += 1
                restored_paths[new_path] = old_path
                self._undo_snapshots.pop(new_path, None)
                self._scan_snapshots.pop(new_path, None)
                self._scan_snapshots[old_path] = dict(committed_identity)
                records.append(dict(path=new_path, target=old_path, status='成功', reason='已恢复原名',
                    source_snapshot=observed, target_snapshot=committed_identity))
            except Exception as exc:
                fail += 1
                remaining_history.append((old_path, new_path))
                records.append(dict(path=new_path, target=old_path, status='失败',
                                    reason=describe_file_error(exc),
                                    source_snapshot=self._undo_snapshots.get(new_path)))

        self.rename_history = list(reversed(remaining_history))
        self.last_operation_results = records
        self.results_btn.setEnabled(bool(records))
        self._save_undo_history(records)
        self.rename_files = [(restored_paths.get(path, path), size, mtime)
                             for path, size, mtime in self.rename_files]
        self._populate_table()
        self.undo_btn.setEnabled(bool(self.rename_history))
        self.summary_label.setText(
            f"撤销完成 — 成功 {success}, 失败 {fail}")
        self.status_bar.showMessage(
            f"撤销完成 — 成功 {success}, 失败 {fail}")
        if fail > 0:
            QMessageBox.warning(
                self, "撤销完成",
                f"成功恢复: {success} 个\n失败: {fail} 个\n\n"
                f"失败的文件还没有恢复原名。请按下方原因处理后，再次点击「撤销重命名」。\n\n" +
                '\n'.join(row['reason'] for row in records if row['status'] == '失败')[:1200])
        else:
            QMessageBox.information(
                self, "撤销完成",
                f"成功恢复 {success} 个文件到原名。")

    def _save_undo_history(self, records):
        for row in records:
            row['operation_kind'] = '重命名撤销'
        try:
            history_id = record_operation('重命名撤销', records,
                source_dirs=[self.target_dir] if self.target_dir else [],
                parent_id=getattr(self, '_last_history_id', None))
            if history_id:
                self._last_history_id = history_id
            else:
                self.status_bar.setToolTip('本次撤销的结果仍可在本窗口查看，但没有保存到操作历史。')
        except Exception as error:
            self.status_bar.setToolTip('没有保存到操作历史，请确认保存记录的文件夹可写：' + str(error))

    def _task_is_busy(self):
        return self._scanning or self._renaming or any(
            thread is not None and thread.isRunning() for thread in (self.scan_thread, self.rename_thread))

    def _retire_thread(self, thread):
        self._retired_threads = [old for old in self._retired_threads if old.isRunning()]
        if thread is not None:
            self._retired_threads.append(thread)

    def _show_help(self):
        QMessageBox.information(
            self, "重命名规则与示例",
            "在规则中直接输入固定文字，或用下面的 {…} 加入文件信息。\n"
            "例如：旅行_{idx}{ext} → 旅行_001.jpg、旅行_002.jpg。\n\n"
            "常用文件信息\n"
            "{name}  原文件名，不含扩展名\n"
            "{ext}  扩展名，如 .jpg；建议保留在规则末尾\n"
            "{parent}  文件所在的文件夹名\n"
            "{date:%Y%m%d}  最后修改日期，如 20261022\n"
            "{date:%Y-%m-%d}  最后修改日期，如 2026-10-22\n\n"
            "递增序号（按窗口中的文件排序生成）\n"
            "{idx}  001、002、003…\n"
            "{letter}  A、B…Z、AA…\n"
            "{num:起,步,位}  依次设置起始数、每次增加多少、至少几位\n"
            "例如 {num:1,1,4} → 0001、0002…；{num:0,2,3} → 000、002…\n\n"
            "图片信息\n"
            "{exif:Make}  相机品牌；{exif:Model}  相机型号\n"
            "{exif:DateTimeOriginal:%Y%m%d}  拍摄日期\n"
            "其他可选信息：ISOSpeedRatings（感光度）、FNumber（光圈）、\n"
            "FocalLength（焦距）、ExposureTime（曝光时间）。可从「图片信息」按钮选择。\n\n"
            "视频信息\n"
            "{video:Duration}  时长；{video:Resolution}  分辨率\n"
            "{video:CreationTime:%Y%m%d}  创建日期；{video:Codec}  视频编码\n"
            "例如 {video:CreationTime:%Y%m%d}_{video:Resolution}{ext}\n"
            "→ 20261022_1920x1080.mp4\n\n"
            "图片或视频没有对应信息时，该部分可能为空。\n"
            "文件名不能包含冒号、斜杠等不支持的字符；日期建议使用上面的年月日示例。\n"
            "请先检查完整预览，确认后再点击「执行重命名」。")

    # ── UI 状态管理 ──────────────────────────────

    def _set_ui_state(self, busy: bool):
        self._scanning = busy
        self.dir_btn.setEnabled(not busy)
        self.dir_edit.setEnabled(not busy)
        self.scan_btn.setEnabled(not busy)
        self.pattern_edit.setEnabled(not busy)
        self.sort_combo.setEnabled(not busy)
        self.help_btn.setEnabled(not busy)
        self.btn_name.setEnabled(not busy)
        self.btn_ext.setEnabled(not busy)
        self.btn_parent.setEnabled(not busy)
        self.btn_index.setEnabled(not busy)
        self.btn_date.setEnabled(not busy)
        self.btn_exif.setEnabled(not busy)
        self.btn_video.setEnabled(not busy)
        self.text_input.setEnabled(not busy)
        self.btn_text_insert.setEnabled(not busy)
        self.preview_btn.setEnabled(
            not busy and len(self.rename_files) > 0)
        self.progress_bar.setVisible(busy)
        self.cancel_btn.setVisible(busy)
        if busy:
            self.progress_bar.setValue(0)

    def _set_rename_ui_state(self, renaming: bool):
        self._renaming = renaming
        self.results_btn.setEnabled(not renaming and bool(self.last_operation_results))
        self.dir_btn.setEnabled(not renaming)
        self.dir_edit.setEnabled(not renaming)
        self.scan_btn.setEnabled(not renaming)
        self.preview_btn.setEnabled(not renaming)
        self.apply_btn.setEnabled(not renaming)
        self.undo_btn.setEnabled(not renaming)
        self.pattern_edit.setEnabled(not renaming)
        self.sort_combo.setEnabled(not renaming)
        for control in (self.btn_name, self.btn_ext, self.btn_parent, self.btn_index,
                        self.btn_date, self.btn_exif, self.btn_video,
                        self.text_input, self.btn_text_insert):
            control.setEnabled(not renaming)
        self.table.setEnabled(not renaming)
        self.progress_bar.setVisible(renaming)
        self.cancel_btn.setVisible(renaming)
        if renaming:
            self.progress_bar.setValue(0)

    # ── 取消 & 关闭 ──────────────────────────────

    def _cancel_operation(self):
        if self.scan_thread and self.scan_thread.isRunning():
            self.scan_thread.cancel()
            self.status_bar.showMessage("正在取消扫描…")
        if self.rename_thread and self.rename_thread.isRunning():
            self.rename_thread.cancel()
            self.status_bar.showMessage("正在取消重命名…")

    def closeEvent(self, event):
        self._closing = True
        cancel_and_wait_for_threads(
            [self.scan_thread, self.rename_thread, *self._retired_threads],
            self.status_bar.showMessage,
        )
        event.accept()

