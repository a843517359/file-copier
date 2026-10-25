"""Shared FileFlow presentation components, independent of file operations."""
import os
from PyQt6.QtCore import Qt, QEvent, QTranslator
from PyQt6.QtGui import QFont, QIcon, QPixmap, QPainter, QColor, QPalette, QFontDatabase
from PyQt6.QtSvg import QSvgRenderer
from PyQt6.QtWidgets import QWidget, QFrame, QLabel, QVBoxLayout, QAbstractItemView

_PATHS = {
    'folder': '<path d="M3 7a2 2 0 0 1 2-2h5l2 2h7a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z"/><path d="M3 10h18"/>',
    'copy': '<rect x="8" y="8" width="12" height="13" rx="2"/><path d="M16 8V5a2 2 0 0 0-2-2H5a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h3"/>',
    'layers': '<path d="m12 3 10 5-10 5L2 8Z"/><path d="m2 12 10 5 10-5M2 16l10 5 10-5"/>',
    'rename': '<path d="m15 5 4 4M4 20l4-1 12-12a2.8 2.8 0 0 0-4-4L4 15Z"/><path d="M12 20h9"/>',
    'diff': '<path d="M8 3v12a4 4 0 0 0 4 4h7M16 3v8a4 4 0 0 1-4 4H8m8 1 3 3-3 3"/><circle cx="8" cy="3" r="1.5"/><circle cx="16" cy="3" r="1.5"/>',
    'search': '<circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 5 5"/>',
    'plus': '<path d="M12 5v14M5 12h14"/>',
    'close': '<path d="m6 6 12 12M18 6 6 18"/>',
    'trash': '<path d="M3 6h18M9 6V3h6v3M5 6l1 15h12l1-15M10 10v7M14 10v7"/>',
    'arrow_right': '<path d="M4 12h16m-6-6 6 6-6 6"/>',
    'check': '<path d="m5 12 4 4L19 6"/>',
    'shield': '<path d="m12 3 8 3v5c0 5-4 8-8 10-4-2-8-5-8-10V6Z"/><path d="m8 12 3 3 5-6"/>',
    'fullscreen': '<path d="M8 3H3v5m13-5h5v5M3 16v5h5m13-5v5h-5"/>',
    'undo': '<path d="M3 10h11a7 7 0 0 1 7 7v3M3 10l5-5m-5 5 5 5"/>',
    'files': '<path d="M13 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V10ZM13 3v7h7M8 14h8M8 17h5"/>',
    'chevron': '<path d="m8 5 7 7-7 7"/>',
    'pause': '<path d="M8 5v14M16 5v14"/>',
    'play': '<path d="m8 4 12 8-12 8Z"/>',
    'history': '<path d="M3 11a9 9 0 1 1 2.6 7.3M3 4v7h7M12 7v5l3 2"/>',
    'folder_fill': '<path d="M3 7a2 2 0 0 1 2-2h5l2 2h7a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2ZM8 14h8m-3-3 3 3-3 3"/>',
}

def icon(name, color='#526579', size=20):
    from PyQt6.QtWidgets import QApplication
    app = QApplication.instance()
    ratio = app.devicePixelRatio() if app else 1.0
    source = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" '
              'fill="none" stroke="%s" stroke-width="1.7" stroke-linecap="round" '
              'stroke-linejoin="round">%s</svg>') % (color, _PATHS.get(name, _PATHS['files']))
    pixmap = QPixmap(round(size * ratio), round(size * ratio))
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    QSvgRenderer(source.encode('utf-8')).render(painter)
    painter.end()
    pixmap.setDevicePixelRatio(ratio)
    return QIcon(pixmap)

def make_header(kicker, title, subtitle, parent=None):
    header = QWidget(parent)
    layout = QVBoxLayout(header)
    layout.setContentsMargins(0, 0, 0, 2)
    layout.setSpacing(4)
    for text, name in [(kicker, 'eyebrow'), (title, 'pageTitle'), (subtitle, 'muted')]:
        label = QLabel(text)
        label.setObjectName(name)
        if name == 'muted':
            label.setWordWrap(True)
        layout.addWidget(label)
    return header

def card(title, subtitle=''):
    frame = QFrame()
    frame.setObjectName('card')
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(18, 16, 18, 16)
    layout.setSpacing(10)
    for text, name in [(title, 'sectionTitle'), (subtitle, 'muted')]:
        if text:
            label = QLabel(text)
            label.setObjectName(name)
            label.setWordWrap(True)
            layout.addWidget(label)
    return frame, layout

def style_table(table):
    table.setShowGrid(False)
    table.setAlternatingRowColors(True)
    table.verticalHeader().setVisible(False)
    table.verticalHeader().setDefaultSectionSize(40)
    table.horizontalHeader().setMinimumHeight(38)
    table.setFrameShape(QFrame.Shape.NoFrame)
    table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
    table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)

class _EmptyState(QWidget):
    def __init__(self, view, title, subtitle, icon_name):
        super().__init__(view.viewport())
        self.view = view
        self.setObjectName('emptyState')
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 8, 16, 8)
        layout.setSpacing(8)
        layout.addStretch()
        mark = QLabel()
        self.mark = mark
        mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        mark.setPixmap(icon(icon_name, '#A1B6BD', 38).pixmap(38, 38))
        layout.addWidget(mark)
        heading = QLabel(title)
        self.heading = heading
        heading.setObjectName('emptyTitle')
        heading.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(heading)
        hint = QLabel(subtitle)
        self.hint = hint
        hint.setObjectName('muted')
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        hint.setWordWrap(True)
        layout.addWidget(hint)
        layout.addStretch()
        view.viewport().installEventFilter(self)
        model = view.model()
        for signal in (model.rowsInserted, model.rowsRemoved, model.modelReset, model.layoutChanged):
            signal.connect(self.refresh)
        self.refresh()

    def refresh(self, *args):
        self.setGeometry(self.view.viewport().rect())
        title = self.view.property('emptyStateTitle')
        hint = self.view.property('emptyStateHint')
        if title is not None:
            self.heading.setText(title)
        if hint is not None:
            self.hint.setText(hint)
        self.mark.setVisible(self.height() >= 120)
        self.hint.setVisible(self.height() >= 75)
        self.setVisible(self.view.model().rowCount() == 0
                        or bool(self.view.property('emptyStateForceVisible')))

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.Resize, QEvent.Type.Show):
            self.refresh()
        return False

def attach_empty_state(view, title, subtitle, icon_name='files'):
    state = _EmptyState(view, title, subtitle, icon_name)
    view._fileflow_empty_state = state
    return state

APP_STYLESHEET = r'''
QWidget { color: #243846; font-size: 12px; }
QMainWindow, QDialog, QWidget#workspace { background: #F4F6F8; }
QLabel { background: transparent; }
QLabel#pageTitle { font-size: 25px; font-weight: 700; color: #172B3A; }
QLabel#eyebrow { font-size: 10px; font-weight: 600; color: #718590; letter-spacing: 2px; }
QLabel#muted, QLabel[role="muted"] { color: #7B8B96; font-size: 11px; }
QLabel#sectionTitle { font-size: 13px; font-weight: 600; color: #243846; }
QLabel#emptyTitle { color: #526874; font-size: 14px; font-weight: 600; }
QLabel#badge { border: 1px solid #CEE4DE; background: #EDF6F3; color: #39786C; border-radius: 13px; padding: 5px 12px; font-size: 11px; }
QFrame#card, QWidget#card { background: #FFFFFF; border: 1px solid #E1E7EC; border-radius: 11px; }
QFrame#softCard { background: #F7FAF9; border: 1px solid #DCE8E3; border-radius: 9px; }
QFrame#appSidebar { background: #142D3B; border: none; }
QFrame#appSidebar QLabel { color: #9BB0BD; }
QFrame#appSidebar QLabel#brand { color: #FFFFFF; font-size: 22px; font-weight: 700; }
QFrame#appSidebar QLabel#sideSection { color: #718F9F; font-size: 10px; letter-spacing: 2px; }
QFrame#appSidebar QPushButton { background: transparent; color: #AFC2CE; border: none; border-radius: 7px; padding: 10px 14px; text-align: left; min-height: 23px; }
QFrame#appSidebar QPushButton:hover { background: #203F4E; color: #FFFFFF; }
QFrame#appSidebar QPushButton[active="true"] { background: #25544F; color: #B5F1DF; font-weight: 600; }
QFrame#appSidebar QFrame#sideInfo { background: #1B3746; border: 1px solid #294555; border-radius: 9px; }
QFileDialog QListView#sidebar { background: #F0F5F8; color: #243846; border: 1px solid #DCE5EB; border-radius: 7px; selection-background-color: #D4EAE2; selection-color: #155A4D; }
QFileDialog QListView#sidebar::item { background: transparent; color: #243846; border: 1px solid transparent; border-radius: 4px; padding: 6px 8px; }
QFileDialog QListView#sidebar::item:hover { background: #E1EBF0; color: #1C3D4C; }
QFileDialog QListView#sidebar::item:selected, QFileDialog QListView#sidebar::item:selected:!active { background: #D4EAE2; color: #155A4D; border-color: #ACD1C4; }
QFileDialog QListView#sidebar::item:selected:hover { background: #C5E2D7; color: #104F43; }
QGroupBox { background: #FFFFFF; border: 1px solid #E1E7EC; border-radius: 10px; margin-top: 12px; padding: 17px 14px 13px; font-weight: 600; color: #2B4553; }
QGroupBox::title { subcontrol-origin: margin; subcontrol-position: top left; left: 15px; padding: 0 6px; color: #3A5664; }
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox { background: #FFFFFF; color: #354D5B; border: 1px solid #DCE4EA; border-radius: 6px; padding: 6px 10px; min-height: 20px; selection-background-color: #D4EDE6; selection-color: #174D43; }
QLineEdit:hover, QComboBox:hover { border-color: #ADBCBF; }
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus { border-color: #399B89; background: #FCFFFE; }
QLineEdit:read-only { background: #F8FAFB; color: #5D7380; }
QLineEdit:disabled, QComboBox:disabled { background: #F3F5F7; color: #9AA9B2; }
QComboBox { padding-right: 22px; }
QComboBox::drop-down { border: none; width: 22px; }
QComboBox::down-arrow { image: url(__CHEVRON__); width: 12px; height: 12px; }
QSpinBox::up-button, QDoubleSpinBox::up-button { subcontrol-origin: border; subcontrol-position: top right; width: 19px; border: none; background: transparent; }
QSpinBox::down-button, QDoubleSpinBox::down-button { subcontrol-origin: border; subcontrol-position: bottom right; width: 19px; border: none; background: transparent; }
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow { image: url(__UP__); width: 10px; height: 10px; }
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow { image: url(__CHEVRON__); width: 10px; height: 10px; }
QComboBox QAbstractItemView { background: #FFFFFF; border: 1px solid #DCE4EA; selection-background-color: #E4F2ED; selection-color: #155B4E; outline: none; padding: 4px; }
QPushButton { background: #FFFFFF; border: 1px solid #DCE4EA; border-radius: 6px; padding: 6px 12px; min-height: 20px; color: #47616F; }
QPushButton:hover { background: #F0F7F4; border-color: #9CC7BA; color: #156857; }
QPushButton:pressed { background: #DFEDE7; }
QPushButton:checked { background: #E5F3ED; color: #147D70; border-color: #95C9B9; }
QPushButton:disabled { background: #F2F5F6; border-color: #E4E9ED; color: #A5B2BA; }
QPushButton[role="primary"] { background: #147D70; border-color: #147D70; color: #FFFFFF; font-weight: 600; padding: 7px 18px; }
QPushButton[role="primary"]:hover { background: #106B60; border-color: #106B60; color: #FFFFFF; }
QPushButton[role="primary"]:pressed { background: #0C584F; }
QPushButton[role="primary"]:disabled { background: #D4E5DF; border-color: #D4E5DF; color: #8AA59B; }
QPushButton[role="danger"] { background: #FFF7F5; color: #B65349; border-color: #EFD7D2; }
QPushButton[role="danger"]:hover { background: #FDEBE7; border-color: #D69C94; }
QPushButton[role="danger"]:disabled { background: #F6F4F3; border-color: #E9E3E1; color: #BFAFAC; }
QPushButton[role="ghost"] { border-color: transparent; background: transparent; color: #6F828C; }
QPushButton[role="ghost"]:hover { background: #EEF3F4; color: #147D70; }
QListWidget, QTableWidget, QTreeView, QListView { background: #FFFFFF; alternate-background-color: #F8FAFB; border: 1px solid #E2E8EC; border-radius: 7px; outline: none; gridline-color: #EEF1F4; selection-background-color: #E4F2ED; selection-color: #195D4F; }
QTableWidget::item { border-bottom: 1px solid #EFF2F4; padding: 5px 9px; }
QListWidget::item { padding: 7px 9px; border-radius: 4px; }
QListWidget::item:hover, QTableWidget::item:hover { background: #F1F7F5; }
QHeaderView::section { background: #F5F8FA; color: #7A8D98; border: none; border-bottom: 1px solid #E2E8EC; padding: 10px 9px; font-size: 11px; font-weight: 500; }
QTableCornerButton::section { background: #F5F8FA; border: none; }
QProgressBar { background: #E8F0ED; border: none; border-radius: 4px; min-height: 8px; max-height: 16px; text-align: center; color: #386C60; font-size: 10px; }
QProgressBar::chunk { background: #359E88; border-radius: 4px; }
QCheckBox { spacing: 7px; background: transparent; }
QCheckBox::indicator, QAbstractItemView::indicator { width: 15px; height: 15px; border: 1px solid #C5D2D8; background: #FFFFFF; border-radius: 4px; }
QCheckBox::indicator:checked, QAbstractItemView::indicator:checked { background: #147D70; border-color: #147D70; image: url(__CHECK__); }
QCheckBox::indicator:disabled { background: #F1F4F5; border-color: #E0E5E8; }
QStatusBar { background: #FFFFFF; border-top: 1px solid #E3E9ED; color: #80939E; font-size: 11px; min-height: 27px; }
QStatusBar::item { border: none; }
QScrollArea { background: transparent; border: none; }
QScrollArea > QWidget > QWidget { background: transparent; }
QScrollBar:vertical { background: transparent; width: 9px; margin: 3px 1px; }
QScrollBar::handle:vertical { background: #CBD6DB; min-height: 30px; border-radius: 3px; }
QScrollBar::handle:vertical:hover { background: #A9BAC1; }
QScrollBar:horizontal { background: transparent; height: 9px; margin: 1px 3px; }
QScrollBar::handle:horizontal { background: #CBD6DB; min-width: 30px; border-radius: 3px; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
QMenu { background: #FFFFFF; border: 1px solid #DBE5E9; padding: 6px; }
QMenu::item { padding: 8px 25px 8px 12px; border-radius: 4px; }
QMenu::item:selected { background: #E7F3EE; color: #146552; }
QMenu::separator { background: #E8EDF0; height: 1px; margin: 5px 8px; }
QToolTip { background: #223F4D; color: #FFFFFF; border: none; padding: 7px 10px; }
QWidget#emptyState { background: #FFFFFF; }
'''
_ASSETS = os.path.join(os.path.dirname(__file__), 'assets').replace('\\', '/')
APP_STYLESHEET = (APP_STYLESHEET.replace('__CHECK__', _ASSETS + '/check.svg')
                  .replace('__UP__', _ASSETS + '/up.svg')
                  .replace('__CHEVRON__', _ASSETS + '/chevron.svg'))

def apply_app_theme(app):
    app.setStyle('Fusion')
    if not getattr(app, '_fileflow_translator', None):
        translator = QTranslator(app)
        if translator.load(os.path.join(_ASSETS, 'i18n', 'qtbase_zh_CN.qm')):
            app.installTranslator(translator)
            app._fileflow_translator = translator
    # The Qt offscreen backend may not discover Windows fonts automatically.
    if not QFontDatabase.families():
        font_path = os.path.join(os.environ.get('WINDIR', 'C:/Windows'), 'Fonts', 'msyh.ttc')
        if os.path.isfile(font_path):
            QFontDatabase.addApplicationFont(font_path)
    app.setFont(QFont('Microsoft YaHei UI', 9))
    palette = QPalette()
    for role, value in [('Window', '#F4F6F8'), ('WindowText', '#243846'),
                        ('Base', '#FFFFFF'), ('Text', '#243846'),
                        ('Button', '#FFFFFF'), ('ButtonText', '#47616F'),
                        ('Highlight', '#CEE9DE'), ('HighlightedText', '#155E4E')]:
        palette.setColor(getattr(QPalette.ColorRole, role), QColor(value))
    app.setPalette(palette)
    app.setStyleSheet(APP_STYLESHEET)
    app.setWindowIcon(QIcon(os.path.join(_ASSETS, 'fileflow.svg')))
