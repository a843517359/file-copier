"""
File Copy Tool — 文件重命名模块
支持自定义规则批量重命名，图片 EXIF / 视频元数据提取
"""
import os
import re
import struct
import subprocess
from datetime import datetime, timezone
from typing import Optional

from PyQt6.QtWidgets import (
    QMainWindow, QDialog, QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
    QPushButton, QLabel, QTableWidget, QTableWidgetItem, QHeaderView,
    QCheckBox, QLineEdit, QMessageBox, QAbstractItemView,
    QComboBox, QMenu, QFileDialog, QProgressBar, QStatusBar,
    QGroupBox, QFrame, QInputDialog, QScrollArea,
)
from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtGui import QBrush, QColor, QFont

from utils import format_size, format_count
from recent_dirs import select_directory, remember_directory
from app_runtime import cancel_and_wait_for_threads

# ── EXIF 支持 ─────────────────────────────────────────
_IMAGE_EXTENSIONS = {
    '.jpg', '.jpeg', '.tiff', '.tif', '.png', '.dng',
    '.cr2', '.nef', '.arw', '.rw2', '.heic', '.webp',
}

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
        img = Image.open(filepath)
        exif = img.getexif()

        # 优先查主 IFD
        val = exif.get(tag_id)
        if val is None:
            # 再查 Exif 子 IFD（相机参数大多在此）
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
            if tag_id == 0x829D:  # FNumber → f/1.7
                return f"f/{num_val:.1f}"
            elif tag_id == 0x920A:  # FocalLength → 10mm
                return f"{num_val:.0f}mm"
            elif tag_id == 0x829A:  # ExposureTime → 1/30
                if num_val < 1:
                    denom = round(1 / num_val)
                    return f"1/{denom}"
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

_PLACEHOLDER_RE = re.compile(r'\{(\w+)(?::([^}]+))?\}')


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
        parts = params.split(',')
        start = int(parts[0]) if len(parts) > 0 else 0
        step = int(parts[1]) if len(parts) > 1 else 1
        pad = int(parts[2]) if len(parts) > 2 else 1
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
            return _resolve_date(params)
        elif key == 'exif':
            return _resolve_exif(params)
        elif key == 'video':
            # {video:Tag} 或 {video:Tag:format}
            parts = params.strip().split(':', 1)
            tag = parts[0]
            vfmt = parts[1] if len(parts) > 1 else ''
            return extract_video_meta(filepath, tag, vfmt)
        else:
            return m.group(0)  # 不认识的原样保留

    return _PLACEHOLDER_RE.sub(replacer, pattern)


def preview_renames(files: list[tuple], pattern: str) -> list[tuple[str, str, str]]:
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
        new_name = generate_rename_filename(pattern, path, idx, mtime)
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

    def cancel(self):
        self._cancelled = True

    def run(self):
        results = []
        try:
            for root, dirs, files in os.walk(self.target_dir):
                if self._cancelled:
                    return
                for f in files:
                    if self._cancelled:
                        return
                    full_path = os.path.join(root, f)
                    try:
                        stat = os.stat(full_path)
                        size = stat.st_size
                        mtime = stat.st_mtime
                    except OSError:
                        continue
                    results.append((full_path, size, mtime))
            results.sort(key=lambda x: os.path.basename(x[0]).lower())
            self.finished.emit(results)
        except PermissionError:
            self.error.emit(f"没有权限访问目录:\n{self.target_dir}")
        except Exception as e:
            self.error.emit(f"扫描出错:\n{str(e)}")


class RenameThread(QThread):
    """后台重命名线程 — 执行 os.rename()，处理重名冲突"""
    progress = pyqtSignal(int, int)
    current_file = pyqtSignal(str)
    # success, fail, errors, actual_pairs
    finished = pyqtSignal(int, int, list, list)

    def __init__(self, rename_pairs: list[tuple[str, str]]):
        """
        rename_pairs: list of (old_full_path, new_full_path)
        """
        super().__init__()
        self.rename_pairs = rename_pairs
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

    def run(self):
        total = len(self.rename_pairs)
        success = 0
        fail = 0
        errors: list[str] = []
        actual_pairs: list[tuple[str, str]] = []

        for i, (old_path, new_path) in enumerate(self.rename_pairs):
            if self._cancelled:
                break
            try:
                # 处理目标文件名冲突
                if os.path.exists(new_path) and old_path != new_path:
                    base, ext = os.path.splitext(new_path)
                    counter = 1
                    while os.path.exists(new_path):
                        new_path = f"{base}_{counter}{ext}"
                        counter += 1

                os.rename(old_path, new_path)
                success += 1
                # 记录真正使用的目标路径（包括自动追加的 _1 等）。
                actual_pairs.append((old_path, new_path))
                self.current_file.emit(os.path.basename(new_path))
            except Exception as e:
                fail += 1
                errors.append(f"{os.path.basename(old_path)}: {e}")
            self.progress.emit(i + 1, total)

        self.finished.emit(success, fail, errors, actual_pairs)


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
        self._checkboxes: list[tuple[int, QCheckBox]] = []

        self.setWindowTitle("文件重命名预览")
        self.setMinimumSize(780, 500)
        self.resize(860, 580)

        self._build_ui()
        self._populate_table()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        layout.setContentsMargins(14, 12, 14, 12)

        # ─── 顶部：格式显示 + 筛选按钮 ───
        top = QHBoxLayout()
        top.addWidget(QLabel("格式:"))
        self.pattern_label = QLabel(self.pattern)
        self.pattern_label.setStyleSheet(
            "font-weight: bold; color: #1976D2;")
        top.addWidget(self.pattern_label)
        top.addStretch()

        self.filter_all_btn = QPushButton("全部")
        self.filter_all_btn.setFixedWidth(50)
        top.addWidget(self.filter_all_btn)
        self.filter_changed_btn = QPushButton("已变更")
        self.filter_changed_btn.setFixedWidth(60)
        top.addWidget(self.filter_changed_btn)
        self.filter_conflict_btn = QPushButton("冲突")
        self.filter_conflict_btn.setFixedWidth(50)
        top.addWidget(self.filter_conflict_btn)
        layout.addLayout(top)

        # ─── 表格 ───
        self.table = QTableWidget()
        self.table.setColumnCount(5)
        self.table.setHorizontalHeaderLabels(
            ["", "原文件名", "新文件名", "大小", "修改日期"])
        self.table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(0, 30)
        self.table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.ResizeMode.Interactive)
        self.table.setColumnWidth(1, 220)
        self.table.horizontalHeader().setSectionResizeMode(
            2, QHeaderView.ResizeMode.Interactive)
        self.table.setColumnWidth(2, 220)
        self.table.horizontalHeader().setSectionResizeMode(
            3, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(3, 90)
        self.table.horizontalHeader().setSectionResizeMode(
            4, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(4, 140)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.table.setSortingEnabled(True)
        layout.addWidget(self.table, stretch=1)

        # ─── 底部 ───
        bottom = QHBoxLayout()
        bottom.setSpacing(10)
        self.summary_label = QLabel("")
        bottom.addWidget(self.summary_label)
        bottom.addStretch()

        self.select_all_btn = QPushButton("全选")
        self.select_all_btn.setFixedWidth(60)
        bottom.addWidget(self.select_all_btn)
        self.deselect_all_btn = QPushButton("取消全选")
        self.deselect_all_btn.setFixedWidth(80)
        bottom.addWidget(self.deselect_all_btn)

        cancel_btn = QPushButton("取消")
        cancel_btn.setFixedWidth(80)
        bottom.addWidget(cancel_btn)
        apply_btn = QPushButton("✓ 应用重命名")
        apply_btn.setFixedWidth(120)
        apply_btn.setStyleSheet("font-weight: bold;")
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
        """生成预览数据并填充表格"""
        self._preview_data = preview_renames(self.files, self.pattern)
        self._refresh_table(self._preview_data)

    def _refresh_table(self, data: list[tuple[str, str, str]]):
        """用指定数据刷新表格"""
        self.table.setSortingEnabled(False)
        self.table.setRowCount(0)
        self.table.setRowCount(len(data))

        # 检测冲突
        new_name_counts: dict[str, int] = {}
        for _, _, new_name in data:
            new_name_counts[new_name] = new_name_counts.get(new_name, 0) + 1

        conflict_color = QBrush(QColor(255, 220, 220))
        changed_count = 0
        conflict_count = 0

        for row, (path, old_name, new_name) in enumerate(data):
            # 勾选
            chk_item = QTableWidgetItem()
            chk_item.setFlags(
                Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            chk_item.setCheckState(Qt.CheckState.Checked)
            # 表格排序后行号会改变，源路径必须跟随单元格移动。
            chk_item.setData(Qt.ItemDataRole.UserRole, path)
            self.table.setItem(row, 0, chk_item)

            # 原名
            old_item = QTableWidgetItem(old_name)
            old_item.setToolTip(path)
            self.table.setItem(row, 1, old_item)

            # 新名
            new_item = QTableWidgetItem(new_name)
            new_item.setToolTip(path)
            self.table.setItem(row, 2, new_item)

            # 检查是否变更
            is_changed = (old_name != new_name)
            if is_changed:
                changed_count += 1

            # 检查冲突
            is_conflict = (new_name_counts.get(new_name, 0) > 1)
            if is_conflict:
                conflict_count += 1
                for col in range(5):
                    cell = self.table.item(row, col)
                    if cell:
                        cell.setBackground(conflict_color)

            # 大小
            size = 0
            for fp, sz, _ in self.files:
                if fp == path:
                    size = sz
                    break
            size_item = QTableWidgetItem(format_size(size))
            size_item.setTextAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(row, 3, size_item)

            # 修改日期
            mtime = 0
            for fp, _, mt in self.files:
                if fp == path:
                    mtime = mt
                    break
            date_str = datetime.fromtimestamp(mtime).strftime(
                '%Y-%m-%d %H:%M')
            date_item = QTableWidgetItem(date_str)
            self.table.setItem(row, 4, date_item)

        self.table.setSortingEnabled(True)
        self.summary_label.setText(
            f"{len(data)} 个文件"
            + (f", {changed_count} 个将变更" if changed_count else "")
            + (f", {conflict_count} 个冲突" if conflict_count else ""))

    def _filter_rows(self, mode: str):
        """筛选表格行"""
        if mode == "all":
            self._refresh_table(self._preview_data)
        elif mode == "changed":
            filtered = [(p, o, n) for p, o, n in self._preview_data if o != n]
            self._refresh_table(filtered)
        elif mode == "conflict":
            names = [n for _, _, n in self._preview_data]
            name_counts = {}
            for n in names:
                name_counts[n] = name_counts.get(n, 0) + 1
            filtered = [(p, o, n) for p, o, n in self._preview_data
                        if name_counts.get(n, 0) > 1]
            self._refresh_table(filtered)

    def _set_all(self, checked: bool):
        for row in range(self.table.rowCount()):
            chk = self.table.item(row, 0)
            if chk:
                chk.setCheckState(
                    Qt.CheckState.Checked if checked
                    else Qt.CheckState.Unchecked)

    def _on_apply(self):
        """检查冲突并确认应用"""
        conflict_count = 0
        checked_pairs = []

        for row in range(self.table.rowCount()):
            chk = self.table.item(row, 0)
            if chk and chk.checkState() == Qt.CheckState.Checked:
                path = chk.data(Qt.ItemDataRole.UserRole)
                new_item = self.table.item(row, 2)
                if path and new_item is not None:
                    new_name = new_item.text()
                    checked_pairs.append((path, os.path.join(
                        os.path.dirname(path), new_name)))

        if not checked_pairs:
            QMessageBox.warning(self, "提示", "没有选中任何文件")
            return

        # 检测冲突
        new_names = [new for _, new in checked_pairs]
        new_name_set = set()
        for n in new_names:
            if n in new_name_set:
                conflict_count += 1
            new_name_set.add(n)

        if conflict_count > 0:
            reply = QMessageBox.question(
                self, "确认重命名",
                f"有 {conflict_count} 个文件名冲突，将自动添加后缀 _1, _2 等。\n\n"
                f"共 {len(checked_pairs)} 个文件将被重命名。\n\n"
                f"确定要继续吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
        else:
            reply = QMessageBox.question(
                self, "确认重命名",
                f"共 {len(checked_pairs)} 个文件将被重命名。\n\n"
                f"确定要继续吗？",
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
        self.setWindowTitle("文件重命名")
        self.setMinimumSize(800, 650)
        self.resize(920, 720)

        # 状态
        self.target_dir: str = ''
        self.rename_files: list[tuple[str, int, float]] = []
        self.rename_pending: list[tuple[str, str]] = []
        self.rename_history: list[tuple[str, str]] = []
        self.scan_thread: Optional[RenameScanThread] = None
        self.rename_thread: Optional[RenameThread] = None

        self._build_ui()
        self._connect_signals()

    # ── UI 构建 ──────────────────────────────────

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setSpacing(10)
        main_layout.setContentsMargins(16, 14, 16, 14)

        # ─── 目录选择 ───
        dir_group = QGroupBox("目录选择")
        dir_layout = QHBoxLayout(dir_group)
        dir_layout.setSpacing(8)
        dir_layout.addWidget(QLabel("目标目录:"))
        self.dir_edit = QLineEdit()
        self.dir_edit.setPlaceholderText("选择要重命名的文件夹…")
        self.dir_edit.setReadOnly(True)
        dir_layout.addWidget(self.dir_edit, stretch=1)
        self.dir_btn = QPushButton("浏览…")
        self.dir_btn.setFixedWidth(80)
        dir_layout.addWidget(self.dir_btn)
        self.scan_btn = QPushButton("🔍 扫描文件")
        self.scan_btn.setFixedHeight(32)
        self.scan_btn.setStyleSheet("font-weight: bold;")
        self.scan_btn.setProperty("role", "primary")
        dir_layout.addWidget(self.scan_btn)
        main_layout.addWidget(dir_group)

        # ─── 重命名规则 ───
        rule_group = QGroupBox("重命名规则")
        rule_layout = QVBoxLayout(rule_group)
        rule_layout.setSpacing(6)

        # 格式行
        fmt_row = QHBoxLayout()
        fmt_row.setSpacing(6)
        fmt_row.addWidget(QLabel("格式:"))
        self.pattern_edit = QLineEdit()
        self.pattern_edit.setPlaceholderText(
            "点击下方按钮插入占位符，或直接输入文本")
        fmt_row.addWidget(self.pattern_edit, stretch=1)
        self.help_btn = QPushButton("?")
        self.help_btn.setFixedWidth(30)
        self.help_btn.setToolTip("查看占位符语法帮助")
        fmt_row.addWidget(self.help_btn)
        rule_layout.addLayout(fmt_row)

        # 占位符按钮栏
        btn_row = QHBoxLayout()
        btn_row.setSpacing(4)

        self.btn_name = QPushButton("文件名")
        self.btn_name.setToolTip("插入 {name} — 原文件名（不含扩展名）")
        btn_row.addWidget(self.btn_name)

        self.btn_ext = QPushButton("扩展名")
        self.btn_ext.setToolTip("插入 {ext} — 扩展名（含点）")
        btn_row.addWidget(self.btn_ext)

        self.btn_parent = QPushButton("父目录")
        self.btn_parent.setToolTip("插入 {parent} — 父目录名")
        btn_row.addWidget(self.btn_parent)

        # 序号下拉
        self.btn_index = QPushButton("序号 ▼")
        self.btn_index.setToolTip("序号占位符")
        self.index_menu = QMenu(self)
        self.index_menu.addAction("3位数字 {idx}").triggered.connect(
            lambda: self._insert_at_cursor("{idx}"))
        self.index_menu.addAction("字母序号 {letter}").triggered.connect(
            lambda: self._insert_at_cursor("{letter}"))
        self.index_menu.addAction("自定义序号…").triggered.connect(
            self._insert_custom_num)
        self.btn_index.setMenu(self.index_menu)
        btn_row.addWidget(self.btn_index)

        # 日期下拉
        self.btn_date = QPushButton("日期 ▼")
        self.btn_date.setToolTip("日期占位符")
        self.date_menu = QMenu(self)
        date_formats = [
            ("年-月-日", "%Y-%m-%d"),
            ("年月日", "%Y%m%d"),
            ("年-月-日 时:分:秒", "%Y-%m-%d %H:%M:%S"),
            ("年月日时分秒", "%Y%m%d%H%M%S"),
            ("月-日", "%m-%d"),
            ("时:分:秒", "%H:%M:%S"),
        ]
        for label, fmt in date_formats:
            placeholder = f"{{date:{fmt}}}"
            action = self.date_menu.addAction(f"{label}  ({fmt})")
            action.triggered.connect(
                lambda checked, p=placeholder: self._insert_at_cursor(p))
        self.btn_date.setMenu(self.date_menu)
        btn_row.addWidget(self.btn_date)

        # EXIF 级联下拉
        self.btn_exif = QPushButton("EXIF ▼")
        self.btn_exif.setToolTip("图片 EXIF 信息占位符")
        self.exif_menu = QMenu(self)
        self._build_exif_menu()
        self.btn_exif.setMenu(self.exif_menu)
        btn_row.addWidget(self.btn_exif)

        # 视频信息下拉
        self.btn_video = QPushButton("视频 ▼")
        self.btn_video.setToolTip("视频元数据占位符")
        self.video_menu = QMenu(self)
        self._build_video_menu()
        self.btn_video.setMenu(self.video_menu)
        btn_row.addWidget(self.btn_video)

        # 文本插入
        self.text_input = QLineEdit()
        self.text_input.setPlaceholderText("自定义文本…")
        self.text_input.setFixedWidth(130)
        btn_row.addWidget(self.text_input)
        self.btn_text_insert = QPushButton("插入")
        self.btn_text_insert.setFixedWidth(50)
        self.btn_text_insert.clicked.connect(self._insert_custom_text)
        btn_row.addWidget(self.btn_text_insert)

        btn_row.addStretch()
        rule_layout.addLayout(btn_row)
        main_layout.addWidget(rule_group)

        # ─── 排序 ───
        sort_row = QHBoxLayout()
        sort_row.setSpacing(8)
        sort_row.addWidget(QLabel("排序:"))
        self.sort_combo = QComboBox()
        self.sort_combo.addItems([
            "自然排序 (字母+数字)",
            "字母序 (A→Z)",
            "字母序 (Z→A)",
            "修改日期 (新→旧)",
            "修改日期 (旧→新)",
            "文件大小 (大→小)",
            "文件大小 (小→大)",
        ])
        self.sort_combo.setFixedWidth(200)
        sort_row.addWidget(self.sort_combo)
        sort_row.addStretch()
        main_layout.addLayout(sort_row)

        # ─── 进度 ───
        progress_row = QHBoxLayout()
        self.progress_bar = QProgressBar()
        self.progress_bar.setVisible(False)
        progress_row.addWidget(self.progress_bar, stretch=1)
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.setVisible(False)
        self.cancel_btn.setFixedWidth(60)
        progress_row.addWidget(self.cancel_btn)
        main_layout.addLayout(progress_row)

        self.status_label = QLabel("")
        self.status_label.setStyleSheet("color: #1976D2;")
        main_layout.addWidget(self.status_label)

        # ─── 结果表格 ───
        self.table = QTableWidget()
        self.table.setColumnCount(5)
        self.table.setHorizontalHeaderLabels(
            ["文件名", "预览新名", "大小", "修改日期", "路径"])
        self.table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(0, 200)
        self.table.setColumnWidth(1, 220)
        self.table.setColumnWidth(2, 90)
        self.table.setColumnWidth(3, 140)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.table.setSortingEnabled(False)  # 自己管理排序
        self.table.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(
            self._on_table_context_menu)
        self.table.doubleClicked.connect(self._on_table_double_click)
        main_layout.addWidget(self.table, stretch=1)

        # ─── 底部操作 ───
        bottom = QHBoxLayout()
        bottom.setSpacing(10)
        self.summary_label = QLabel("尚未扫描")
        bottom.addWidget(self.summary_label)
        bottom.addStretch()
        self.preview_btn = QPushButton("预览重命名")
        self.preview_btn.setFixedHeight(32)
        self.preview_btn.setEnabled(False)
        bottom.addWidget(self.preview_btn)
        self.apply_btn = QPushButton("✓ 执行重命名")
        self.apply_btn.setFixedHeight(32)
        self.apply_btn.setStyleSheet("font-weight: bold;")
        self.apply_btn.setProperty("role", "primary")
        self.apply_btn.setEnabled(False)
        bottom.addWidget(self.apply_btn)
        self.undo_btn = QPushButton("撤销重命名")
        self.undo_btn.setFixedHeight(32)
        self.undo_btn.setEnabled(False)
        self.undo_btn.setStyleSheet("color: #C62828;")
        self.undo_btn.setProperty("role", "danger")
        bottom.addWidget(self.undo_btn)
        close_btn = QPushButton("关闭")
        close_btn.setFixedHeight(32)
        close_btn.setFixedWidth(80)
        close_btn.clicked.connect(self.close)
        bottom.addWidget(close_btn)

        self.fullscreen_btn = QPushButton("🔲 全屏")
        self.fullscreen_btn.setFixedHeight(28)
        self.fullscreen_btn.setFixedWidth(80)
        self.fullscreen_btn.setToolTip("切换全屏以查看完整文件列表")
        bottom.addWidget(self.fullscreen_btn)
        main_layout.addLayout(bottom)

        # 状态栏
        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage("就绪 — 请选择目录开始")

    def _build_exif_menu(self):
        """构建 EXIF 级联菜单"""
        self.exif_menu.clear()

        # 相机信息
        cam_menu = self.exif_menu.addMenu("📷 相机信息")
        for tag in ['Make', 'Model']:
            action = cam_menu.addAction(f"{tag}")
            action.triggered.connect(
                lambda checked, t=tag: self._insert_at_cursor(
                    f"{{exif:{t}}}"))

        # 拍摄参数
        shoot_menu = self.exif_menu.addMenu("⏱ 拍摄参数")

        # DateTimeOriginal 带日期格式级联
        date_menu = shoot_menu.addMenu("拍摄时间 (DateTimeOriginal)")
        date_formats = [
            ("默认 (2026-03-22 17:02:51)", "{exif:DateTimeOriginal}"),
            ("年月日 (20260322)", "{exif:DateTimeOriginal:%Y%m%d}"),
            ("年-月-日 (2026-03-22)", "{exif:DateTimeOriginal:%Y-%m-%d}"),
            ("年月日时分秒 (20260322170251)", "{exif:DateTimeOriginal:%Y%m%d%H%M%S}"),
            ("年-月-日 时:分:秒", "{exif:DateTimeOriginal:%Y-%m-%d %H:%M:%S}"),
            ("年-月-日 时:分", "{exif:DateTimeOriginal:%Y-%m-%d %H:%M}"),
            ("月-日 时:分", "{exif:DateTimeOriginal:%m-%d %H:%M}"),
            ("时:分:秒", "{exif:DateTimeOriginal:%H:%M:%S}"),
        ]
        for label, placeholder in date_formats:
            action = date_menu.addAction(label)
            action.triggered.connect(
                lambda checked, p=placeholder: self._insert_at_cursor(p))

        for tag in ['ISOSpeedRatings', 'FNumber',
                     'ExposureTime', 'FocalLength']:
            label = {'ISOSpeedRatings': 'ISO',
                     'FNumber': '光圈',
                     'ExposureTime': '快门',
                     'FocalLength': '焦距'}.get(tag, tag)
            action = shoot_menu.addAction(f"{label} ({tag})")
            action.triggered.connect(
                lambda checked, t=tag: self._insert_at_cursor(
                    f"{{exif:{t}}}"))

    def _build_video_menu(self):
        """构建视频元数据级联菜单"""
        self.video_menu.clear()

        # 时长
        dur_menu = self.video_menu.addMenu("时长 (Duration)")
        dur_formats = [
            ("默认 (2.1s 或 1:30)", "{video:Duration}"),
            ("时:分:秒 (1:30:00)", "{video:Duration:%H:%M:%S}"),
            ("分:秒 (90:00)", "{video:Duration:%M:%S}"),
            ("秒数 (5400s)", "{video:Duration:%s}"),
        ]
        for label, placeholder in dur_formats:
            action = dur_menu.addAction(label)
            action.triggered.connect(
                lambda checked, p=placeholder: self._insert_at_cursor(p))

        # 创建时间
        time_menu = self.video_menu.addMenu("创建时间 (CreationTime)")
        time_formats = [
            ("默认 (2026-03-13 11:36:58)", "{video:CreationTime}"),
            ("年月日 (20260313)", "{video:CreationTime:%Y%m%d}"),
            ("年-月-日 (2026-03-13)", "{video:CreationTime:%Y-%m-%d}"),
            ("年-月-日 时:分:秒", "{video:CreationTime:%Y-%m-%d %H:%M:%S}"),
        ]
        for label, placeholder in time_formats:
            action = time_menu.addAction(label)
            action.triggered.connect(
                lambda checked, p=placeholder: self._insert_at_cursor(p))

        # 分辨率（带格式级联）
        res_menu = self.video_menu.addMenu("分辨率 (Resolution)")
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
        action = self.video_menu.addAction("编码 (Codec)")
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
            "输入格式: 起始值,步长,填充位数\n"
            "例: 1,1,4  表示从1开始,步长1,4位零填充 → 0001,0002…\n"
            "例: 0,2,3  表示从0开始,步长2,3位零填充 → 000,002…",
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
        self.scan_btn.clicked.connect(self._start_scan)
        self.cancel_btn.clicked.connect(self._cancel_operation)
        self.sort_combo.currentIndexChanged.connect(self._on_sort_changed)
        self.pattern_edit.textChanged.connect(self._on_pattern_changed)
        self.preview_btn.clicked.connect(self._open_preview)
        self.apply_btn.clicked.connect(self._start_rename)
        self.undo_btn.clicked.connect(self._undo_rename)
        self.help_btn.clicked.connect(self._show_help)
        self.fullscreen_btn.clicked.connect(self._toggle_fullscreen)
        # 占位符按钮
        self.btn_name.clicked.connect(
            lambda: self._insert_at_cursor("{name}"))
        self.btn_ext.clicked.connect(
            lambda: self._insert_at_cursor("{ext}"))
        self.btn_parent.clicked.connect(
            lambda: self._insert_at_cursor("{parent}"))

    # ── 目录 & 扫描 ──────────────────────────────

    def _browse_dir(self):
        path = select_directory(
            self, "选择目标目录", self.dir_edit.text().strip())
        if path:
            self._set_target_dir(path)

    def _set_target_dir(self, path: str):
        if not os.path.isdir(path):
            return
        path = os.path.normpath(os.path.abspath(path))
        remember_directory(path)
        self.dir_edit.setText(path)

    def _start_scan(self):
        target = self.dir_edit.text().strip()
        if not target:
            QMessageBox.warning(self, "提示", "请先选择目标目录")
            return
        if not os.path.isdir(target):
            QMessageBox.warning(self, "提示", f"目录不存在:\n{target}")
            return

        self.target_dir = target
        self.rename_files = []
        self.rename_pending = []
        self.rename_history = []
        self.preview_btn.setEnabled(False)
        self.apply_btn.setEnabled(False)
        self.undo_btn.setEnabled(False)

        self._set_ui_state(True)
        self.scan_btn.setText("⏳ 扫描中…")
        self.status_bar.showMessage("正在扫描文件…")
        self.status_label.setText("")

        self.scan_thread = RenameScanThread(target)
        self.scan_thread.finished.connect(self._on_scan_finished)
        self.scan_thread.error.connect(self._on_scan_error)
        self.scan_thread.start()

    def _on_scan_finished(self, results: list):
        self.scan_thread = None
        self.rename_files = results
        self._set_ui_state(False)
        self.scan_btn.setText("🔍 扫描文件")
        self.preview_btn.setEnabled(len(results) > 0)

        # 应用当前排序
        self._apply_sort()
        self._populate_table()
        self.summary_label.setText(
            f"{format_count(len(results), '个文件', '个文件')}")
        self.status_bar.showMessage(
            f"扫描完成 — {format_count(len(results), '个文件', '个文件')}")

    def _on_scan_error(self, msg: str):
        self.scan_thread = None
        self._set_ui_state(False)
        self.scan_btn.setText("🔍 扫描文件")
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
        if self.rename_files:
            self._refresh_preview_column()

    def _refresh_preview_column(self):
        """根据当前格式刷新预览列（最多前 PREVIEW_LIMIT 个文件）"""
        pattern = self.pattern_edit.text().strip()
        limit = min(len(self.rename_files), self._PREVIEW_LIMIT)
        truncated = len(self.rename_files) > self._PREVIEW_LIMIT

        if not pattern:
            # 清空预览列
            for row in range(self.table.rowCount()):
                item = self.table.item(row, 1)
                if item:
                    item.setText("")
            self.status_label.setText("")
            return

        for i in range(limit):
            path, size, mtime = self.rename_files[i]
            if i < self.table.rowCount():
                item = self.table.item(i, 1)
                if item:
                    new_name = generate_rename_filename(
                        pattern, path, i + 1, mtime)
                    item.setText(new_name)

                    # 高亮变更
                    old_name = os.path.basename(path)
                    if new_name != old_name:
                        item.setForeground(QBrush(QColor(0, 120, 0)))
                    else:
                        item.setForeground(QBrush(QColor(128, 128, 128)))

        # 超出部分清空
        for i in range(limit, self.table.rowCount()):
            item = self.table.item(i, 1)
            if item:
                item.setText("")

        msg = f"预览前 {limit} 个文件" if truncated else "实时预览"
        self.status_label.setText(msg)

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
        open_action = menu.addAction("📄 打开文件")
        folder_action = menu.addAction("📁 打开所在文件夹")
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
        if not self.rename_files:
            return
        pattern = self.pattern_edit.text().strip()
        if not pattern:
            QMessageBox.warning(self, "提示", "请输入或选择重命名格式")
            return

        dialog = RenamePreviewDialog(
            self.rename_files, pattern, self.target_dir, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.rename_pending = dialog.get_rename_pairs()
            self.apply_btn.setEnabled(bool(self.rename_pending))
            self.undo_btn.setEnabled(False)
            self.summary_label.setText(
                f"{format_count(len(self.rename_files), '个文件', '个文件')}"
                f" — 待重命名: {len(self.rename_pending)} 个")
            self.status_bar.showMessage(
                f"已确认 {len(self.rename_pending)} 个重命名操作")

    def _start_rename(self):
        if not self.rename_pending:
            QMessageBox.warning(self, "提示", "没有待重命名的文件")
            return

        self._set_rename_ui_state(True)
        self.status_bar.showMessage("正在重命名文件…")

        self.rename_thread = RenameThread(self.rename_pending)
        self.rename_thread.progress.connect(self._on_rename_progress)
        self.rename_thread.current_file.connect(
            lambda name: self.status_label.setText(f"已重命名: {name}"))
        self.rename_thread.finished.connect(self._on_rename_finished)
        self.rename_thread.start()

    def _on_rename_progress(self, done: int, total: int):
        self.progress_bar.setValue(int(done / total * 100))
        self.status_bar.showMessage(f"重命名中: {done}/{total}")

    def _on_rename_finished(self, success: int, fail: int,
                            errors: list = None,
                            actual_pairs: list = None):
        self.rename_thread = None
        self._set_rename_ui_state(False)
        self.progress_bar.setValue(100 if fail == 0 else 0)

        # 撤销只能包含确实执行成功的实际路径。
        # 失败或取消后未执行的任务绝不能进入历史。
        self.rename_history = list(actual_pairs or [])
        self.rename_pending = []
        self.apply_btn.setEnabled(False)

        if fail > 0:
            msg = f"成功: {success} 个\n失败: {fail} 个"
            if errors:
                msg += "\n\n" + "\n".join(errors[:10])
            QMessageBox.warning(self, "重命名完成", msg)
        else:
            QMessageBox.information(
                self, "重命名完成",
                f"成功重命名 {success} 个文件。\n\n"
                f"可点击「撤销重命名」回退。")

        self.undo_btn.setEnabled(success > 0)
        self.summary_label.setText(
            f"完成 — 成功 {success}, 失败 {fail}")
        self.status_bar.showMessage(
            f"重命名完成 — 成功 {success}, 失败 {fail}")

    def _undo_rename(self):
        if not self.rename_history:
            QMessageBox.warning(self, "提示", "没有可撤销的重命名操作")
            return

        reply = QMessageBox.question(
            self, "确认撤销",
            f"将撤销最近一次重命名操作\n"
            f"共 {len(self.rename_history)} 个文件\n\n确定要撤销吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if reply != QMessageBox.StandardButton.Yes:
            return

        success = 0
        fail = 0
        for old_path, new_path in reversed(self.rename_history):
            try:
                if os.path.exists(new_path):
                    os.rename(new_path, old_path)
                    success += 1
                else:
                    fail += 1
            except Exception:
                fail += 1

        self.rename_history = []
        self.undo_btn.setEnabled(False)
        self.summary_label.setText(
            f"撤销完成 — 成功 {success}, 失败 {fail}")
        self.status_bar.showMessage(
            f"撤销完成 — 成功 {success}, 失败 {fail}")
        if fail > 0:
            QMessageBox.warning(
                self, "撤销完成",
                f"成功恢复: {success} 个\n失败: {fail} 个\n\n"
                f"部分文件可能已被移动或删除，无法恢复。")
        else:
            QMessageBox.information(
                self, "撤销完成",
                f"成功恢复 {success} 个文件到原名。")

    def _show_help(self):
        QMessageBox.information(
            self, "重命名占位符语法",
            "{name}        原文件名（不含扩展名）\n"
            "{ext}         扩展名（含点，如 .jpg）\n"
            "{parent}      父目录名\n"
            "{letter}      字母序号（A, B, …, Z, AA…）\n"
            "{idx}         3位零填充数字序号（001, 002…）\n"
            "{num:起,步,位}  自定义数字序号，如 {num:1,1,4} → 0001\n"
            "{date:格式}    修改日期，如 {date:%Y-%m-%d}\n"
            "{exif:标签}    图片 EXIF 信息，支持：\n"
            "              Make, Model, DateTimeOriginal,\n"
            "              ISOSpeedRatings, FNumber,\n"
            "              FocalLength, ExposureTime\n"
            "{exif:DateTimeOriginal:格式}\n"
            "              EXIF 日期支持自定义格式：\n"
            "              {exif:DateTimeOriginal:%Y%m%d}\n"
            "              {exif:DateTimeOriginal:%Y-%m-%d %H:%M:%S}\n"
            "{video:标签}   视频元数据，支持 Duration,\n"
            "              CreationTime, Resolution, Codec\n"
            "{video:Duration:%M:%S}  视频时长（支持格式）\n"
            "{video:CreationTime:%Y%m%d}\n"
            "              视频创建时间（支持 strftime）\n"
            "\n示例：\n"
            "  {video:CreationTime:%Y%m%d}_{video:Resolution}{ext}\n"
            "  → 20260313_1920x1080.mp4")

    # ── UI 状态管理 ──────────────────────────────

    def _set_ui_state(self, busy: bool):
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
        self.dir_btn.setEnabled(not renaming)
        self.scan_btn.setEnabled(not renaming)
        self.preview_btn.setEnabled(not renaming)
        self.apply_btn.setEnabled(not renaming)
        self.undo_btn.setEnabled(not renaming)
        self.pattern_edit.setEnabled(not renaming)
        self.sort_combo.setEnabled(not renaming)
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
        cancel_and_wait_for_threads(
            [self.scan_thread, self.rename_thread],
            self.status_bar.showMessage,
        )
        event.accept()

    def _toggle_fullscreen(self):
        """切换全屏/正常窗口"""
        if self.isMaximized():
            self.showNormal()
            self.fullscreen_btn.setText("🔲 全屏")
        else:
            self.showMaximized()
            self.fullscreen_btn.setText("🔳 还原")

    def keyPressEvent(self, event):
        """ESC 退出全屏"""
        if event.key() == Qt.Key.Key_Escape and self.isMaximized():
            self.showNormal()
            self.fullscreen_btn.setText("🔲 全屏")
        super().keyPressEvent(event)
