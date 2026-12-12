"""Main workspace, navigation and copy controls. File operations live in main.py."""
import os
from PyQt6 import sip
from PyQt6.QtCore import Qt, QSize, QEvent, QRect
from PyQt6.QtGui import QIcon, QColor, QFontMetrics
from PyQt6.QtWidgets import (
    QWidget, QFrame, QLabel, QPushButton, QVBoxLayout, QHBoxLayout,
    QAbstractItemView, QLineEdit, QComboBox, QHeaderView, QProgressBar,
    QStatusBar, QSizePolicy, QStackedWidget,
)
from theme import icon, artwork, card, make_header, style_table, attach_empty_state
from directory_widgets import DirectoryListWidget, DirectoryLineEdit
from utils import SIZE_UNITS
from copy_list import CopyList
from photo_preview import attach_photo_previews
from operation_results import open_destination


def _button(text, glyph=None, role=None):
    button = QPushButton(text)
    if glyph:
        color = {'primary': '#FFFFFF', 'tint': '#087F72'}.get(role, '#546D84')
        button.setIcon(icon(glyph, color, 16))
        button.setIconSize(QSize(16, 16))
    if role:
        button.setProperty('role', role)
    return button


def _label(text, name='muted'):
    widget = QLabel(text)
    widget.setObjectName(name)
    return widget


def _mark(glyph, color='#087F72', size=18):
    mark = QLabel()
    mark.setPixmap(icon(glyph, color, size).pixmap(size, size))
    return mark


def _line(vertical=False):
    line = QFrame()
    line.setObjectName('hairline')
    if vertical:
        line.setFixedSize(1, 20)
    else:
        line.setFixedHeight(1)
    return line


class _DropPrompt(QWidget):
    """Present the empty folder picker without consuming native drag/drop events."""
    def __init__(self, surface, kind, title, hint, button):
        super().__init__(surface)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.button = button
        self.surface = surface
        self.setObjectName('dropPrompt')
        row = QHBoxLayout(self)
        row.setContentsMargins(6, 0, 6, 0)
        row.setSpacing(12)
        row.addStretch()
        art = QLabel()
        art.setPixmap(artwork(kind, 51, 48))
        row.addWidget(art)
        lines = QVBoxLayout()
        lines.setSpacing(3)
        lines.addStretch()
        title_label = QLabel(title)
        title_label.setStyleSheet('font-size: 14px; font-weight: 600; color: #28415B;')
        lines.addWidget(title_label)
        lines.addWidget(_label(hint))
        lines.addStretch()
        row.addLayout(lines)
        row.addStretch()
        surface.installEventFilter(self)
        self.setGeometry(surface.rect().adjusted(2, 2, -2, -2))

    def toggle(self, empty):
        self.setVisible(empty)
        if empty:
            self.surface.setCursor(Qt.CursorShape.PointingHandCursor)
        else:
            self.surface.unsetCursor()

    def eventFilter(self, surface, event):
        if event.type() == QEvent.Type.Resize:
            self.setGeometry(surface.rect().adjusted(2, 2, -2, -2))
        elif (event.type() == QEvent.Type.MouseButtonRelease and self.isVisible()
              and event.button() == Qt.MouseButton.LeftButton and self.button.isEnabled()
              and surface.rect().contains(event.pos())):
            self.button.click()
            return True
        return super().eventFilter(surface, event)


class _Destination(DirectoryLineEdit):
    """Keep the full path selectable. Show its folder and drive at a glance when idle."""
    def __init__(self):
        super().__init__()
        self.drive = artwork('drive', 44, 42)

    def _draw_path(self, painter, option):
        path = self.text()
        center = self.height() // 2
        painter.drawPixmap(14, center - 21, self.drive)
        title = self.font()
        title.setBold(True)
        width = max(1, self.width() - 83)
        for name, top, font, color in (
                (os.path.basename(path) or path, center - 22, title, '#224975'),
                (path, center + 1, self.font(), '#516D8D')):
            painter.setFont(font)
            painter.setPen(QColor(color))
            text = QFontMetrics(font).elidedText(name, Qt.TextElideMode.ElideMiddle, width)
            painter.drawText(QRect(69, top, width, 21), Qt.AlignmentFlag.AlignVCenter, text)


class _Steps(QWidget):
    """Noninteractive orientation for the three stages in the copy workflow."""
    def __init__(self):
        super().__init__()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(7)
        self.stages = []
        self.current = -1
        for n, text in enumerate(('选择来源', '扫描文件', '确认复制')):
            if n:
                bar = _line()
                bar.setFixedWidth(26)
                bar.setStyleSheet('background: #C7D5E2;')
                layout.addWidget(bar)
            badge = QLabel()
            badge.setFixedSize(22, 22)
            badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
            layout.addWidget(badge)
            caption = QLabel(text)
            layout.addWidget(caption)
            self.stages.append((badge, caption))
        self.set_stage(0)

    def set_stage(self, index):
        if self.current == index:
            return
        self.current = index
        for n, (badge, caption) in enumerate(self.stages):
            bg, fg = (('#087F72', '#FFFFFF') if n == index else
                      ('#D3EDE8', '#087569') if n < index else ('#DFE8F1', '#586F85'))
            badge.setStyleSheet(f'background:{bg};color:{fg};font-size:12px;font-weight:600;border-radius:11px;')
            if n < index:
                badge.setPixmap(icon('check', fg, 15).pixmap(15, 15))
            else:
                badge.setText(str(n+1))
            caption.setStyleSheet('color:#096D63;font-size:12px;font-weight:600;' if n <= index
                                  else 'color:#60758A;font-size:12px;')


def _sidebar(w):
    sidebar = QFrame()
    sidebar.setObjectName('appSidebar')
    sidebar.setFixedWidth(194)
    root = QVBoxLayout(sidebar)
    root.setContentsMargins(0, 0, 0, 0)
    root.setSpacing(0)
    side = QVBoxLayout()
    side.setContentsMargins(14, 24, 14, 0)
    side.setSpacing(6)
    branding = QHBoxLayout()
    branding.setContentsMargins(9, 0, 0, 0)
    branding.setSpacing(10)
    mark = QLabel()
    mark.setPixmap(QIcon(os.path.join(os.path.dirname(__file__), 'assets', 'fileflow.svg')).pixmap(36, 36))
    branding.addWidget(mark)
    branding.addWidget(_label('FileFlow', 'brand'))
    branding.addStretch()
    side.addLayout(branding)
    side.addSpacing(26)
    tools = _label('文件工具', 'sideSection')
    tools.setContentsMargins(12, 0, 0, 4)
    side.addWidget(tools)
    for key, text, glyph, hint in (
            ('copy_nav', '复制文件', 'copy', '选择要复制的文件和保存位置'),
            ('multi_dir', '查找重复文件', 'layers', '在独立窗口中比对多个文件夹'),
            ('rename', '批量重命名', 'rename', '在独立窗口中预览并修改文件名'),
            ('diff', '比较与补齐', 'diff', '比较两个文件夹，补齐缺少的文件'),
            ('tasks', '任务中心', 'tasks', '查看所有窗口的实时进度，暂停或取消单个任务'),
            ('history', '操作历史', 'history', '查看任务结果，重试失败或继续未完成的任务')):
        if key == 'tasks':
            side.addSpacing(12)
            rule = _line()
            rule.setObjectName('sideLine')
            side.addWidget(rule)
            jobs = _label('任务管理', 'sideSection')
            jobs.setContentsMargins(12, 13, 0, 4)
            side.addWidget(jobs)
        button = _button('  ' + text)
        button.setProperty('active', key == 'copy_nav')
        button.setIcon(icon(glyph, '#D2FFF8' if key == 'copy_nav' else '#B7CDDE', 18))
        button.setIconSize(QSize(18, 18))
        button.setToolTip(hint)
        if key in ('multi_dir', 'rename'):
            mark = _mark('external', '#8EADC3', 14)
            mark.setParent(button)
            mark.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            mark.move(139, 15)
        setattr(w, key + '_btn', button)
        side.addWidget(button)
    root.addLayout(side)
    root.addStretch()
    scene = QLabel()
    scene.setPixmap(artwork('landscape', 194, 144))
    root.addWidget(scene)
    note = QVBoxLayout()
    note.setContentsMargins(22, 0, 10, 23)
    note.setSpacing(6)
    privacy = QHBoxLayout()
    privacy.setSpacing(7)
    privacy.addWidget(_mark('shield', '#6AD5C3', 18))
    privacy.addWidget(_label('仅在本机处理', 'sideFoot'))
    privacy.addStretch()
    note.addLayout(privacy)
    note.addWidget(_label('文件不会上传到云端', 'sideNote'))
    root.addLayout(note)
    return sidebar


def _folders(w, body):
    panel, layout = card('')
    layout.setContentsMargins(18, 12, 18, 13)
    layout.setSpacing(11)
    pair = QHBoxLayout()
    pair.setSpacing(10)
    source = QVBoxLayout()
    source.setSpacing(8)
    head = QHBoxLayout()
    head.setSpacing(6)
    head.addWidget(_label('来源文件夹', 'sectionTitle'))
    count = _label('')
    head.addWidget(count)
    head.addStretch()
    w.remove_dir_btn = _button('移出', role='ghost')
    w.remove_dir_btn.setToolTip('从列表移出选中的文件夹，保留原文件')
    w.clear_dirs_btn = _button('清空', role='ghost')
    w.clear_dirs_btn.setToolTip('清空来源列表，保留原文件')
    for button in (w.remove_dir_btn, w.clear_dirs_btn):
        button.setStyleSheet('padding:3px 5px; font-size:12px;')
        head.addWidget(button)
    w.add_dir_btn = _button('添加文件夹', 'plus', 'tint')
    w.add_dir_btn.setToolTip('可同时添加多个文件夹，拖动列表项可排序')
    head.addWidget(w.add_dir_btn)
    source.addLayout(head)
    w.src_list = DirectoryListWidget()
    w.src_list.setFixedHeight(78)
    w.src_list.setAccessibleName('来源文件夹')
    w.src_list.setToolTip('可添加多个文件夹，拖动列表项可排序')
    w.src_list.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
    w.src_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    w.src_list.setTextElideMode(Qt.TextElideMode.ElideMiddle)
    w.src_list.setIconSize(QSize(18, 18))
    w.source_prompt = _DropPrompt(w.src_list.viewport(), 'source', '拖入或点击添加文件夹',
                                  '支持多选，可拖动排序', w.add_dir_btn)
    source.addWidget(w.src_list)
    pair.addLayout(source, 1)
    connector = _mark('arrow_right', '#61819E', 22)
    connector.setContentsMargins(0, 42, 0, 0)
    pair.addWidget(connector)
    target = QVBoxLayout()
    target.setSpacing(8)
    head = QHBoxLayout()
    head.addWidget(_label('保存位置', 'sectionTitle'))
    head.addStretch()
    w.dest_btn = _button('选择文件夹', 'folder')
    w.dest_btn.setIcon(icon('folder', '#3869B2', 16))
    head.addWidget(w.dest_btn)
    target.addLayout(head)
    w.dest_edit = _Destination()
    w.dest_edit.setReadOnly(True)
    w.dest_edit.setAccessibleName('保存位置')
    w.dest_edit.setFixedHeight(78)
    w.dest_edit.setMinimumWidth(100)
    w.target_prompt = _DropPrompt(w.dest_edit, 'drive', '拖入或点击选择保存位置',
                                  '保留来源文件夹和内部结构', w.dest_btn)
    target.addWidget(w.dest_edit)
    pair.addLayout(target, 1)
    layout.addLayout(pair)

    def update_source(*_):
        # QListWidget's internal model can reset while its owner is being destroyed.
        if sip.isdeleted(w) or sip.isdeleted(w.src_list):
            return
        n = w.src_list.count()
        count.setText(f'({n})' if n else '')
        w.steps.set_stage(1 if n else 0)
        if w.src_list.property('hasFolders') == bool(n):
            return
        w.src_list.setProperty('hasFolders', bool(n))
        w.source_prompt.toggle(not n)
        w.remove_dir_btn.setVisible(bool(n))
        w.clear_dirs_btn.setVisible(bool(n))
        w.src_list.setStyleSheet(
            'QListWidget {background:#F4FBF9;border:1px dashed #85CABD;border-radius:9px;}'
            'QListWidget:hover {background:#EDFAF6;border-color:#29A08E;}' if not n else
            'QListWidget {padding:4px;background:#F5FAFB;border:1px solid #D2E7E5;border-radius:9px;}'
            'QListWidget::item {padding:6px 8px;}')

    def update_target(path):
        w.target_prompt.toggle(not path)
        w.dest_edit.setToolTip(path or '拖入或点击选择保存位置')
        w.dest_edit.setStyleSheet(
            'QLineEdit {background:#F5F9FF;border:1px dashed #A0BFE4;border-radius:9px;}'
            'QLineEdit:hover {background:#EDF4FF;border-color:#447DC7;}' if not path else
            'QLineEdit {background:#F5F9FF;color:#244D79;border:1px solid #C9DDF4;border-radius:9px;}')
        w.dest_btn.setText('更换位置' if path else '选择文件夹')

    for signal in (w.src_list.model().rowsInserted, w.src_list.model().rowsRemoved,
                   w.src_list.model().modelReset):
        signal.connect(update_source)
    w.dest_edit.textChanged.connect(update_target)
    update_source()
    update_target('')
    layout.addWidget(_line())
    limits = QHBoxLayout()
    limits.setSpacing(8)
    limits.addWidget(_mark('sliders', '#59758C', 17))
    limits.addWidget(_label('文件大小', 'rangeLabel'))
    limits.addSpacing(6)
    w.min_spin, w.max_spin = QLineEdit(), QLineEdit()
    w.min_unit, w.max_unit = QComboBox(), QComboBox()
    for entry, unit, placeholder, initial, hint in (
            (w.min_spin, w.min_unit, '最小', 'MB', '最小文件大小，留空或填 0 表示不设下限'),
            (w.max_spin, w.max_unit, '最大', 'GB', '最大文件大小，留空表示不设上限')):
        if entry is w.max_spin:
            limits.addWidget(_label('至'))
        entry.setPlaceholderText(placeholder)
        entry.setToolTip(hint)
        entry.setAccessibleName(placeholder + '文件大小')
        unit.setAccessibleName(placeholder + '文件大小单位')
        entry.setFixedWidth(76)
        unit.addItems(SIZE_UNITS)
        unit.setCurrentText(initial)
        unit.setFixedWidth(78)
        limits.addWidget(entry)
        limits.addWidget(unit)
    limits.addSpacing(3)
    limits.addWidget(_label('留空则不限大小'))
    limits.addStretch()
    w.scan_btn = _button('扫描文件', 'scan', 'primary')
    w.scan_btn.setMinimumWidth(128)
    w.scan_btn.setToolTip('扫描只生成列表，不会复制或删除文件')
    limits.addWidget(w.scan_btn)
    layout.addLayout(limits)
    body.addWidget(panel)


def build_main(w):
    central = QWidget()
    w.setCentralWidget(central)
    root = QHBoxLayout(central)
    root.setContentsMargins(0, 0, 0, 0)
    root.setSpacing(0)
    root.addWidget(_sidebar(w))
    workspace = QWidget()
    workspace.setObjectName('workspace')
    w.copy_workspace = workspace
    w.workspace_stack = QStackedWidget()
    w.workspace_stack.addWidget(workspace)
    body = QVBoxLayout(workspace)
    body.setContentsMargins(24, 18, 24, 16)
    body.setSpacing(14)
    root.addWidget(w.workspace_stack, 1)
    head = QHBoxLayout()
    head.addWidget(make_header('文件管理', '复制文件', '从一个或多个文件夹中选择文件，按原目录结构复制。'), 1)
    w.steps = _Steps()
    head.addWidget(w.steps)
    body.addLayout(head)
    _folders(w, body)

    results, rl = card('')
    rl.setContentsMargins(16, 12, 16, 14)
    rl.setSpacing(10)
    rh = QHBoxLayout()
    rh.setSpacing(6)
    rh.addWidget(_mark('list'))
    w.result_label = _label('文件列表', 'sectionTitle')
    rh.addWidget(w.result_label)
    w.scan_issues_btn = _button('查看漏扫项', role='ghost')
    w.scan_issues_btn.hide()
    rh.addWidget(w.scan_issues_btn)
    rh.addStretch()
    w.select_all_btn = _button('全选', role='ghost')
    w.select_all_btn.setToolTip('勾选全部文件，包含当前隐藏项')
    w.deselect_all_btn = _button('取消全选', role='ghost')
    w.deselect_all_btn.setToolTip('取消勾选全部文件，包含当前隐藏项')
    for button in (w.select_all_btn, w.deselect_all_btn):
        button.setStyleSheet('QPushButton {padding:3px 6px;} QPushButton:enabled {color:#186D75;}')
        rh.addWidget(button)
    rh.addWidget(_line(vertical=True))
    w.dedup_btn = _button('查找重复', 'layers')
    w.dedup_btn.setToolTip('检查列表中文件的内容，选择哪些重复文件需要保留')
    w.manage_dup_btn = _button('管理重复文件', 'layers', 'tint')
    w.manage_dup_btn.setEnabled(False)
    w.manage_dup_btn.hide()
    rh.addWidget(w.dedup_btn)
    rh.addWidget(w.manage_dup_btn)
    rl.addLayout(rh)
    fr = QHBoxLayout()
    fr.setSpacing(8)
    w.filter_edit = QLineEdit()
    w.filter_edit.setPlaceholderText('搜索文件名')
    w.filter_edit.setClearButtonEnabled(True)
    w.filter_edit.addAction(icon('search', '#71879E', 16), QLineEdit.ActionPosition.LeadingPosition)
    fr.addWidget(w.filter_edit, 1)
    w.filter_edit.setMinimumWidth(124)
    w.type_filter_combo = QComboBox()
    w.type_filter_combo.addItems(['全部类型', '图片', '视频', '音频', '文档', '其他'])
    w.type_filter_combo.setFixedWidth(106)
    w.type_filter_combo.setToolTip('筛选文件类型，不改变勾选状态')
    fr.addWidget(w.type_filter_combo)
    w.view_filter_combo = QComboBox()
    w.view_filter_combo.addItems(['全部文件', '只看已勾选', '只看重复', '只看失败'])
    w.view_filter_combo.setFixedWidth(114)
    w.view_filter_combo.setToolTip('按选择、重复或失败状态显示文件')
    fr.addWidget(w.view_filter_combo)
    w.filter_clear_btn = _button('重置', 'reset', 'ghost')
    w.filter_clear_btn.setToolTip('清空搜索内容，重置所有筛选条件')
    fr.addWidget(w.filter_clear_btn)
    fr.addWidget(_line(vertical=True))
    w.filter_only_btn = _button('仅选当前结果')
    w.filter_only_btn.setEnabled(False)
    w.filter_only_btn.setToolTip('只保留当前显示的文件，取消所有隐藏文件的勾选')
    w.filter_select_btn = _button('追加勾选')
    w.filter_select_btn.setToolTip('勾选当前显示的文件，保留其他文件的勾选状态')
    w.filter_exclude_btn = _button('取消当前勾选')
    w.filter_exclude_btn.setToolTip('取消勾选当前筛选后显示的文件')
    for button in (w.filter_only_btn, w.filter_select_btn, w.filter_exclude_btn):
        button.setStyleSheet('padding: 6px 9px;')
        fr.addWidget(button)
    rl.addLayout(fr)
    feedback = QHBoxLayout()
    w.filter_summary_label = _label('')
    w.filter_summary_label.hide()
    feedback.addWidget(w.filter_summary_label)
    feedback.addStretch()
    w.dup_summary_label = _label('')
    w.dup_summary_label.setStyleSheet('color: #155F55;')
    w.dup_summary_label.hide()
    feedback.addWidget(w.dup_summary_label)
    rl.addLayout(feedback)
    w.table = CopyList()
    w.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    w.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    header = w.table.horizontalHeader()
    for col, width in [(0, 58), (1, 200), (2, 92), (4, 88), (5, 125)]:
        header.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive if col in (1, 5) else QHeaderView.ResizeMode.Fixed)
        w.table.setColumnWidth(col, width)
    header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
    w.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
    w.table.customContextMenuRequested.connect(w._on_table_context_menu)
    w.table.doubleClicked.connect(w._on_table_double_click)
    style_table(w.table)
    attach_photo_previews(w.table, 1, lambda row: w.scan_results[row][0])
    w.table_empty_state = attach_empty_state(w.table, '还没有文件', '添加来源文件夹后，点击「扫描文件」查看文件列表。')
    rl.addWidget(w.table, 1)
    body.addWidget(results, 1)

    transfer, bl = card('')
    bl.setContentsMargins(18, 14, 18, 14)
    bl.setSpacing(7)
    br = QHBoxLayout()
    br.setSpacing(10)
    summary = QVBoxLayout()
    summary.setSpacing(4)
    selected = QHBoxLayout()
    selected.setSpacing(7)
    selected.addWidget(_mark('tick'))
    w.selection_label = _label('已选 0 个文件  ·  0 B', 'sectionTitle')
    selected.addWidget(w.selection_label)
    selected.addStretch()
    summary.addLayout(selected)
    w.copy_plan_label = _label('')
    w.copy_plan_label.setWordWrap(True)
    w.copy_plan_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    w.copy_plan_label.hide()
    summary.addWidget(w.copy_plan_label)
    w.copy_path_label = _label('确认前会检查保存路径和可用空间')
    w.copy_path_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    w.copy_path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    summary.addWidget(w.copy_path_label)
    br.addLayout(summary, 1)
    br.addWidget(_label('复制方式'))
    w.dedup_mode = QComboBox()
    w.dedup_mode.addItems(['复制全部勾选文件', '已识别重复只复制一份'])
    w.dedup_mode.setMinimumWidth(190)
    w.dedup_mode.setToolTip('先点击「查找重复」，再选择只复制一份。未查找重复时，仍会复制全部勾选文件。')
    br.addWidget(w.dedup_mode)
    br.addSpacing(4)
    w.copy_btn = _button('确认复制', 'arrow_right', 'primary')
    w.copy_btn.setMinimumWidth(146)
    w.copy_btn.setMinimumHeight(26)
    w.copy_btn.setEnabled(False)
    br.addWidget(w.copy_btn)
    bl.addLayout(br)
    w.last_result_strip = QWidget()
    w.last_result_strip.hide()
    last_result = QHBoxLayout(w.last_result_strip)
    last_result.setContentsMargins(0, 0, 0, 0)
    last_result.setSpacing(7)
    w.result_summary_label = QLabel('上次任务：尚无结果')
    w.result_summary_label.setObjectName('muted')
    w.result_summary_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    last_result.addWidget(w.result_summary_label, 1)
    w.open_dest_btn = _button('打开保存位置', 'folder', 'ghost')
    w.open_dest_btn.clicked.connect(lambda: open_destination(w, w._last_copy_dest))
    w.open_dest_btn.hide()
    w.remaining_btn = _button('查看未处理', 'history')
    w.remaining_btn.clicked.connect(lambda: w._open_history_window(w._remaining_history_id))
    w.remaining_btn.hide()
    w.results_btn = _button('查看明细', 'files', 'ghost')
    w.results_btn.setEnabled(False)
    w.results_btn.setToolTip('查看本次运行中最近一次任务的成功、失败和未处理文件')
    w.retry_failed_btn = _button('重试失败文件', 'undo')
    w.retry_failed_btn.setEnabled(False)
    w.retry_failed_btn.hide()
    w.retry_history_btn = _button('重新保存历史', 'undo')
    w.retry_history_btn.hide()
    for button in (w.open_dest_btn, w.results_btn, w.remaining_btn, w.retry_failed_btn, w.retry_history_btn):
        button.setStyleSheet('padding: 3px 8px; min-height: 18px; font-size: 12px;')
        last_result.addWidget(button)
    bl.addWidget(w.last_result_strip)
    pr = QHBoxLayout()
    w.progress_bar = QProgressBar()
    w.progress_bar.setVisible(False)
    pr.addWidget(w.progress_bar, 1)
    w.pause_btn = _button('暂停', 'pause')
    w.pause_btn.setVisible(False)
    pr.addWidget(w.pause_btn)
    w.cancel_btn = _button('取消任务', role='danger')
    w.cancel_btn.setVisible(False)
    pr.addWidget(w.cancel_btn)
    bl.addLayout(pr)
    w.speed_label = QLabel('')
    w.speed_label.setVisible(False)
    w.speed_label.setStyleSheet('color: #147D70; font-size: 11px;')
    bl.addWidget(w.speed_label)
    body.addWidget(transfer)

    w.status_bar = QStatusBar()
    w.status_bar.setSizeGripEnabled(False)
    w.setStatusBar(w.status_bar)
    w.status_bar.showMessage('先添加来源文件夹，再点击「扫描文件」。')
    footer = _label('FileFlow   ·   文件管理工作台    ')
    w.status_bar.addPermanentWidget(footer)
