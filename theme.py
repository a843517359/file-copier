"""Application-wide visual theme."""

from PyQt6.QtGui import QFont


APP_STYLESHEET = r"""
QWidget {
    color: #1F2937;
    background-color: #F5F7FB;
}
QMainWindow, QDialog {
    background-color: #F5F7FB;
}
QGroupBox {
    background-color: #FFFFFF;
    border: 1px solid #DDE3EC;
    border-radius: 9px;
    margin-top: 13px;
    padding: 12px 10px 10px 10px;
    font-weight: 600;
    color: #334155;
}
QGroupBox::title {
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 12px;
    padding: 0 6px;
    background-color: #F5F7FB;
}
QLabel {
    background: transparent;
}
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {
    background-color: #FFFFFF;
    border: 1px solid #CBD5E1;
    border-radius: 6px;
    padding: 5px 8px;
    min-height: 22px;
    selection-background-color: #2563EB;
}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {
    border: 1px solid #3B82F6;
}
QLineEdit:read-only {
    background-color: #F8FAFC;
    color: #475569;
}
QComboBox::drop-down {
    border: none;
    width: 24px;
}
QComboBox QAbstractItemView {
    background-color: #FFFFFF;
    border: 1px solid #CBD5E1;
    selection-background-color: #DBEAFE;
    selection-color: #1E3A8A;
    outline: none;
}
QPushButton {
    background-color: #FFFFFF;
    border: 1px solid #C7D0DD;
    border-radius: 6px;
    padding: 5px 12px;
    min-height: 22px;
}
QPushButton:hover {
    background-color: #EFF6FF;
    border-color: #60A5FA;
    color: #1D4ED8;
}
QPushButton:pressed {
    background-color: #DBEAFE;
}
QPushButton:disabled {
    background-color: #F1F5F9;
    border-color: #E2E8F0;
    color: #94A3B8;
}
QPushButton[role="primary"] {
    background-color: #2563EB;
    border-color: #2563EB;
    color: #FFFFFF;
    font-weight: 600;
}
QPushButton[role="primary"]:hover {
    background-color: #1D4ED8;
    border-color: #1D4ED8;
    color: #FFFFFF;
}
QPushButton[role="danger"] {
    background-color: #FEF2F2;
    border-color: #FCA5A5;
    color: #B91C1C;
    font-weight: 600;
}
QPushButton[role="danger"]:hover {
    background-color: #FEE2E2;
    border-color: #EF4444;
    color: #991B1B;
}
QListWidget, QTableWidget, QTreeView, QListView {
    background-color: #FFFFFF;
    alternate-background-color: #F8FAFC;
    border: 1px solid #DDE3EC;
    border-radius: 7px;
    outline: none;
    gridline-color: #E8EDF4;
    selection-background-color: #DBEAFE;
    selection-color: #1E3A8A;
}
QTableWidget::item, QListWidget::item {
    padding: 4px;
}
QHeaderView::section {
    background-color: #EEF2F7;
    color: #475569;
    border: none;
    border-right: 1px solid #DDE3EC;
    border-bottom: 1px solid #DDE3EC;
    padding: 7px 6px;
    font-weight: 600;
}
QProgressBar {
    background-color: #E8EDF4;
    border: none;
    border-radius: 6px;
    min-height: 12px;
    text-align: center;
    color: #334155;
}
QProgressBar::chunk {
    background-color: #3B82F6;
    border-radius: 6px;
}
QCheckBox {
    spacing: 6px;
    background: transparent;
}
QCheckBox::indicator {
    width: 16px;
    height: 16px;
}
QStatusBar {
    background-color: #FFFFFF;
    border-top: 1px solid #E2E8F0;
    color: #64748B;
}
QScrollArea, QScrollArea > QWidget > QWidget {
    background-color: transparent;
    border: none;
}
QScrollBar:vertical {
    background: transparent;
    width: 10px;
    margin: 2px;
}
QScrollBar::handle:vertical {
    background: #CBD5E1;
    border-radius: 4px;
    min-height: 28px;
}
QScrollBar::handle:vertical:hover {
    background: #94A3B8;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
    height: 0;
    background: transparent;
}
QMenu {
    background-color: #FFFFFF;
    border: 1px solid #DDE3EC;
    padding: 5px;
}
QMenu::item {
    padding: 6px 24px 6px 10px;
    border-radius: 4px;
}
QMenu::item:selected {
    background-color: #DBEAFE;
    color: #1E3A8A;
}
QToolTip {
    background-color: #1E293B;
    color: #FFFFFF;
    border: none;
    padding: 5px;
}
"""


def apply_app_theme(app) -> None:
    app.setFont(QFont("Microsoft YaHei UI", 9))
    app.setStyleSheet(APP_STYLESHEET)
