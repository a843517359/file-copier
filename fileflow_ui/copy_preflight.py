"""Read-only copy planning and the review shown before any destination write."""
import os
import shutil
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QTableWidget,
    QTableWidgetItem, QHeaderView, QAbstractItemView,
)
from utils import format_size
from operation_results import describe_file_error
from theme import make_header, style_table


def available_space(destination):
    probe = os.path.abspath(destination)
    while not os.path.exists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            raise FileNotFoundError('目标磁盘或设备不可用：' + destination)
        probe = parent
    if not os.path.isdir(probe):
        raise NotADirectoryError('目标位置不是文件夹：' + probe)
    return shutil.disk_usage(probe).free


def build_copy_plan(files, destination, resolver, skipped_count=0,
                    handle_conflicts=True, hidden_selected=0):
    plan = dict(files=list(files), destination=destination, count=len(files),
                total_bytes=0, required_bytes=0, existing_count=0,
                skipped_count=skipped_count, hidden_selected=hidden_selected,
                handle_conflicts=handle_conflicts,
                examples=[], errors=[], free_bytes=None)
    for entry in files:
        source, target, size, _ = resolver(entry, destination)
        try:
            size = os.path.getsize(source)
        except OSError as error:
            plan['errors'].append(source + '\n' + describe_file_error(error))
        plan['total_bytes'] += size
        exists = os.path.exists(target)
        if exists:
            plan['existing_count'] += 1
        if not exists or not handle_conflicts:
            plan['required_bytes'] += size
        if os.path.isdir(target):
            plan['errors'].append('目标文件路径已被同名文件夹占用：' + target)
        if len(plan['examples']) < 20:
            plan['examples'].append((source, target))
    try:
        plan['free_bytes'] = available_space(destination)
    except OSError as error:
        plan['errors'].append(describe_file_error(error))
    plan['enough_space'] = (plan['free_bytes'] is not None
                            and plan['required_bytes'] <= plan['free_bytes'])
    return plan


class CopyPlanDialog(QDialog):
    def __init__(self, plan, parent=None):
        super().__init__(parent)
        self.plan = plan
        self.setWindowTitle('FileFlow · 确认复制')
        self.setMinimumSize(820, 540)
        self.resize(1000, 680)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(12)
        layout.addWidget(make_header('复制前确认', '确认要复制的文件',
                                    '检查文件数量、保存位置和剩余空间。确认后才会开始复制。'))
        free = format_size(plan['free_bytes']) if plan['free_bytes'] is not None else '无法读取'
        space_label = ('新增文件需要空间' if plan['existing_count'] and plan['handle_conflicts']
                       else '本次复制需要空间')
        summary = QLabel(
            f"本次复制 {plan['count']} 个文件 · {format_size(plan['total_bytes'])}"
            f"　｜　按当前设置跳过重复文件 {plan['skipped_count']} 个\n"
            f"{space_label} {format_size(plan['required_bytes'])}　｜　保存位置可用空间 {free}")
        if plan.get('verify_duplicates'):
            summary.setText(
                f"待检查 {plan['count']} 个文件 · {format_size(plan['total_bytes'])}\n"
                f"按全部勾选文件预估所需空间 {format_size(plan['required_bytes'])}　｜　可用空间 {free}\n"
                '执行时会重新检查内容。确认已有副本成功保存后，才跳过相同内容的文件。')
        summary.setWordWrap(True)
        summary.setStyleSheet('background: #EAF4F0; padding: 14px; border-radius: 8px; color: #245C4E;')
        layout.addWidget(summary)
        if plan['existing_count']:
            message = (f"保存位置已有 {plan['existing_count']} 个同名文件。先复制没有重名的文件，"
                       '再询问同名文件要跳过、覆盖还是另存一份。选择后会再次检查所需空间。'
                       if plan['handle_conflicts'] else
                       f"本次包含 {plan['existing_count']} 个已确认处理方式的同名文件，上方所需空间已包含这些文件。")
            note = QLabel(message)
            note.setWordWrap(True)
            layout.addWidget(note)
        if plan['hidden_selected']:
            note = QLabel(f"其中 {plan['hidden_selected']} 个已勾选文件被当前筛选隐藏，仍会复制。"
                          '筛选不会取消勾选。如不需要，请返回调整。')
            note.setWordWrap(True)
            layout.addWidget(note)
        path_note = QLabel('复制后保存在哪里' + ('（展示前 20 个文件）' if plan['count'] > 20 else ''))
        path_note.setObjectName('sectionTitle')
        layout.addWidget(path_note)
        table = QTableWidget(len(plan['examples']), 2)
        table.setHorizontalHeaderLabels(['从这里复制', '复制后保存在这里'])
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        table.setWordWrap(False)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        style_table(table)
        for row, paths in enumerate(plan['examples']):
            for column, path in enumerate(paths):
                item = QTableWidgetItem(path)
                item.setToolTip(path)
                table.setItem(row, column, item)
        layout.addWidget(table, 1)
        problems = list(plan['errors'])
        if not plan['enough_space'] and plan['free_bytes'] is not None:
            problems.insert(0, '空间不足，暂时无法开始。请清理磁盘或选择其他保存文件夹。')
        if problems:
            issue = QLabel('\n'.join(problems[:5]) +
                           (f"\n另有 {len(problems) - 5} 项问题" if len(problems) > 5 else ''))
            issue.setStyleSheet('color: #B65349;')
            issue.setWordWrap(True)
            layout.addWidget(issue)
        footer = QHBoxLayout()
        footer.addStretch()
        cancel = QPushButton('返回修改')
        cancel.clicked.connect(self.reject)
        footer.addWidget(cancel)
        self.confirm_button = QPushButton('开始复制')
        self.confirm_button.setProperty('role', 'primary')
        self.confirm_button.setEnabled(bool(plan['count']) and plan['enough_space'] and not plan['errors'])
        self.confirm_button.clicked.connect(self.accept)
        footer.addWidget(self.confirm_button)
        layout.addLayout(footer)
