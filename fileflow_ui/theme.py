"""Shared FileFlow presentation components, independent of file operations."""
import os
from PyQt6.QtCore import Qt, QEvent, QTranslator
from PyQt6.QtGui import QFont, QIcon, QPixmap, QPainter, QColor, QPalette, QFontDatabase
from PyQt6.QtSvg import QSvgRenderer
from PyQt6.QtWidgets import QWidget, QFrame, QLabel, QVBoxLayout, QAbstractItemView

_PATHS = {
    'scan': '<path d="M8 3H5a2 2 0 0 0-2 2v3m13-5h3a2 2 0 0 1 2 2v3M3 16v3a2 2 0 0 0 2 2h3m8 0h3a2 2 0 0 0 2-2v-3M3 12h18"/>',
    'drive': '<rect x="3" y="12" width="18" height="8" rx="2"/><path d="m3 14 3-9a2 2 0 0 1 2-1h8a2 2 0 0 1 2 1l3 9M7 16h.2m3.8 0h.2"/>',
    'external': '<path d="M6 18 18 6M7 6h11v11"/>',
    'sliders': '<path d="M3 6h4m4 0h10M3 18h10m4 0h4M3 12h9m4 0h5"/><circle cx="9" cy="6" r="2"/><circle cx="14" cy="12" r="2"/><circle cx="15" cy="18" r="2"/>',
    'list': '<path d="M9 5h12M9 12h12M9 19h12M3 5h1M3 12h1M3 19h1"/>',
    'reset': '<path d="M3 5v6h6M3 11a9 9 0 1 1 2 7"/>',
    'tick': '<rect x="3" y="3" width="18" height="18" rx="4"/><path d="m7 12 3.5 3.5 6.5-7"/>',
    'lock': '<rect x="5" y="10" width="14" height="11" rx="3"/><path d="M8 10V7a4 4 0 0 1 8 0v3m-4 5v2"/>',
    'tasks': '<rect x="3" y="3" width="18" height="18" rx="4"/><path d="m7 8 1.5 1.5L11 7M14 8h3M7 15h3m4 0h3"/>',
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

def artwork(name, width, height):
    """Render bundled, resolution-independent spot illustrations for Qt views."""
    from PyQt6.QtWidgets import QApplication
    ratio = max(1, QApplication.instance().devicePixelRatio())
    asset = os.path.join(_ASSETS, 'flow-' + name + '.svg')
    renderer = QSvgRenderer(asset)
    result = QPixmap(round(width * ratio), round(height * ratio))
    result.setDevicePixelRatio(ratio)
    result.fill(Qt.GlobalColor.transparent)
    painter = QPainter(result)
    renderer.render(painter)
    painter.end()
    return result


def make_header(kicker, title, subtitle, parent=None):
    header = QWidget(parent)
    header.setAccessibleName(kicker + ' ' + title)
    layout = QVBoxLayout(header)
    layout.setContentsMargins(0, 0, 0, 2)
    layout.setSpacing(4)
    for text, name in [(title, 'pageTitle'), (subtitle, 'muted')]:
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
    table.verticalHeader().setDefaultSectionSize(42)
    table.setWordWrap(False)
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
        self.large = icon_name in ('files', 'diff', 'history') and view.inherits('QTableView')
        if self.large:
            mark.setPixmap(artwork('files' if icon_name == 'files' else 'tasks', 108, 72))
        else:
            mark.setPixmap(icon(icon_name, '#5F8C9B', 32).pixmap(32, 32))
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
        self.mark.setVisible(self.height() >= (148 if self.large else 108))
        self.hint.setVisible(self.height() >= 66)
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
QWidget { color: #2C4057; font-size: 13px; }
QMainWindow, QDialog, QWidget#workspace { background: #F1F5F9; }
QLabel { background: transparent; }
QLabel#pageTitle { font-size: 24px; font-weight: 700; color: #142B43; }
QLabel#muted, QLabel[role="muted"] { color: #586D82; font-size: 12px; }
QLabel#sectionTitle { font-size: 15px; font-weight: 600; color: #142B43; }
QLabel#emptyTitle { color: #3F5871; font-size: 14px; font-weight: 600; }
QLabel#badge { border: 1px solid #BFE6DE; background: #E9F8F4; color: #116E64; border-radius: 13px; padding: 5px 12px; font-size: 12px; }
QFrame#card, QWidget#card { background: #FFFFFF; border: 1px solid #DCE5EE; border-radius: 12px; }
QFrame#softCard { background: #F5FAFA; border: 1px solid #DAE9E9; border-radius: 9px; }
QFrame#appSidebar { background: qlineargradient(x1:0,y1:0,x2:0,y2:1,stop:0 #102338,stop:0.65 #152D44,stop:1 #123649); border: none; }
QFrame#appSidebar QLabel { color: #B0C6D7; }
QFrame#appSidebar QLabel#brand { color: #FFFFFF; font-size: 23px; font-weight: 700; }
QFrame#appSidebar QLabel#sideSection { color: #94ADC3; font-size: 12px; font-weight: 600; }
QFrame#appSidebar QPushButton { background: transparent; color: #C3D3E3; font-size: 14px; border: 1px solid transparent; border-radius: 9px; padding: 10px 12px; text-align: left; min-height: 22px; }
QFrame#appSidebar QPushButton:hover { background: #213F58; color: #FFFFFF; }
QFrame#appSidebar QPushButton:focus { border-color: #76BFB7; }
QFrame#appSidebar QPushButton[active="true"] { background: #116E6C; color: #FFFFFF; border-color: #1C8078; font-weight: 600; }
QFrame#appSidebar QPushButton:disabled { color: #8297AA; }
QFrame#appSidebar QFrame#sideLine { background: #29445D; border: none; }
QFrame#appSidebar QLabel#sideFoot { color: #D7F6EF; font-size: 13px; font-weight:600; }
QFrame#appSidebar QLabel#sideNote { color: #A9C7D7; font-size: 12px; }
QFileDialog QListView#sidebar { background: #F0F5F8; color: #243846; border: 1px solid #DCE5EB; border-radius: 7px; selection-background-color: #D4EAE2; selection-color: #155A4D; }
QFileDialog QListView#sidebar::item { background: transparent; color: #243846; border: 1px solid transparent; border-radius: 4px; padding: 6px 8px; }
QFileDialog QListView#sidebar::item:hover { background: #E1EBF0; color: #1C3D4C; }
QFileDialog QListView#sidebar::item:selected, QFileDialog QListView#sidebar::item:selected:!active { background: #D4EAE2; color: #155A4D; border-color: #ACD1C4; }
QFileDialog QListView#sidebar::item:selected:hover { background: #C5E2D7; color: #104F43; }
QGroupBox { background: #FFFFFF; border: 1px solid #DCE5EE; border-radius: 11px; margin-top: 12px; padding: 17px 14px 13px; font-weight: 600; color: #243D54; }
QGroupBox::title { subcontrol-origin: margin; subcontrol-position: top left; left: 15px; padding: 0 6px; color: #2B4862; }
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox { background: #FFFFFF; color: #2C4057; border: 1px solid #D2DEEA; border-radius: 7px; padding: 6px 10px; min-height: 20px; selection-background-color: #B5EBE1; selection-color: #184D49; }
QLineEdit:hover, QComboBox:hover { border-color: #9DB4C9; }
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus { border-color: #0A9485; background: #FCFFFE; }
QLineEdit:read-only { background: #F7FAFD; color: #37536D; }
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled { background: #F4F7FA; color: #8395A7; }
QComboBox { padding-right: 22px; }
QComboBox::drop-down { border: none; width: 22px; }
QComboBox::down-arrow { image: url(__CHEVRON__); width: 12px; height: 12px; }
QSpinBox::up-button, QDoubleSpinBox::up-button { subcontrol-origin: border; subcontrol-position: top right; width: 19px; border: none; background: transparent; }
QSpinBox::down-button, QDoubleSpinBox::down-button { subcontrol-origin: border; subcontrol-position: bottom right; width: 19px; border: none; background: transparent; }
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow { image: url(__UP__); width: 10px; height: 10px; }
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow { image: url(__CHEVRON__); width: 10px; height: 10px; }
QComboBox QAbstractItemView { background: #FFFFFF; border: 1px solid #DCE4EA; selection-background-color: #E4F2ED; selection-color: #155B4E; outline: none; padding: 4px; }
QPushButton { background: #FFFFFF; border: 1px solid #D2DEEA; border-radius: 7px; padding: 6px 11px; min-height: 20px; color: #354F69; }
QPushButton:hover { background: #F0FAF8; border-color: #89C9BE; color: #086B60; }
QPushButton:focus { border-color: #239586; }
QPushButton:pressed { background: #D5F1EC; }
QPushButton:checked, QPushButton[role="tint"] { background: #E8F7F4; color: #086F64; border-color: #B8E2DB; font-weight:600; }
QPushButton[role="primary"] { background: #087F72; color: #FFFFFF; border-color: #087F72; font-weight: 600; padding: 6px 16px; }
QPushButton[role="primary"]:hover { background: #066D64; border-color: #066D64; color: #FFFFFF; }
QPushButton[role="primary"]:focus { border-color: #07443F; }
QPushButton[role="primary"]:pressed { background: #06584F; }
QPushButton[role="danger"] { background: #FFF6F5; color: #AD443B; border-color: #F2D2CE; }
QPushButton[role="danger"]:hover { background: #FDEAE7; border-color: #DE978F; }
QPushButton[role="ghost"] { border-color: transparent; background: transparent; color: #506A83; }
QPushButton[role="ghost"]:hover { background: #EBF5F5; color: #087F72; }
QPushButton[role="ghost"]:focus { border-color: #73B9B2; }
QPushButton:disabled, QPushButton[role="danger"]:disabled, QPushButton[role="tint"]:disabled { background: #F5F7FA; color: #8799AB; border-color:#E2E9F0; }
QPushButton[role="ghost"]:disabled { background: transparent; border-color:transparent; color: #94A5B6; }
QPushButton[role="primary"]:disabled { background: #D4E7E4; border-color: #D4E7E4; color: #628983; }
QListWidget, QTableView, QTreeView, QListView { background: #FFFFFF; alternate-background-color: #F9FBFD; border: 1px solid #DDE6EF; border-radius: 8px; outline: none; gridline-color: #E7EDF4; selection-background-color: #DDF3EF; selection-color: #105951; }
QTableView::item { border-bottom: 1px solid #ECF1F5; padding: 4px 8px; }
QListWidget::item { padding: 6px 9px; border-radius: 5px; }
QListWidget::item:hover, QTableView::item:hover { background: #EDF8F6; }
QListWidget::item:selected, QTableView::item:selected { background: #DCF3EF; color: #135C53; }
QHeaderView::section { background: #F2F6FA; color: #486179; border: none; border-bottom: 1px solid #DDE6EF; padding: 9px 6px; font-size: 12px; font-weight: 600; }
QTableCornerButton::section { background: #F2F6FA; border: none; }
QProgressBar { background: #E5F1F0; border: none; border-radius: 5px; min-height: 10px; max-height: 18px; text-align: center; color: #173D3C; font-size: 11px; }
QProgressBar::chunk { background: #68C9B9; border-radius: 5px; }
QCheckBox { spacing: 7px; background: transparent; }
QCheckBox::indicator, QAbstractItemView::indicator { width: 15px; height: 15px; border: 1px solid #C5D2D8; background: #FFFFFF; border-radius: 4px; }
QCheckBox::indicator:checked, QAbstractItemView::indicator:checked { background: #147D70; border-color: #147D70; image: url(__CHECK__); }
QCheckBox::indicator:disabled { background: #F1F4F5; border-color: #E0E5E8; }
QStatusBar { background: #FFFFFF; border-top: 1px solid #DCE5EE; color: #566E85; font-size: 12px; min-height: 27px; padding-left: 9px; }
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
QWidget#emptyState { background: transparent; }
QFrame#hairline { background: #E3EAF2; border: none; }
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
    app.setFont(QFont('Microsoft YaHei UI', 10))
    palette = QPalette()
    for role, value in [('Window', '#F1F5F9'), ('WindowText', '#2C4057'),
                        ('Base', '#FFFFFF'), ('Text', '#2C4057'), ('PlaceholderText', '#72889E'),
                        ('Button', '#FFFFFF'), ('ButtonText', '#354F69'),
                        ('Highlight', '#C6EFE7'), ('HighlightedText', '#105951')]:
        palette.setColor(getattr(QPalette.ColorRole, role), QColor(value))
    app.setPalette(palette)
    app.setStyleSheet(APP_STYLESHEET)
    app.setWindowIcon(QIcon(os.path.join(_ASSETS, 'fileflow.svg')))
