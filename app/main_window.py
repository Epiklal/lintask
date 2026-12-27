"""Main window: top tab bar + pages, styled to resemble the real Windows 10 Task Manager
(tabs across the top, status bar with process/thread counts, switchable light/dark theme)."""
from __future__ import annotations

import gc
import os
import re
from pathlib import Path
from string import Template

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAction, QActionGroup, QColor
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenuBar,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

from app.history import HistoryService
from app.i18n import set_language, tr
from app.live_history import LiveHistory
from app.remote_server import new_access_code
from app.settings import Settings
from app.share_server import ShareServer
from app import login_autostart, tray, window_on_top
from pages.autostart_page import AutostartPage
from pages.benchmarks_page import BenchmarksPage
from pages.docker_page import DockerPage
from pages.vms_page import VmsPage
from pages.history_page import HistoryPage
from pages.memory_page import MemoryPage
from pages.performance_page import PerformancePage
from pages.processes_page import ProcessesPage
from pages.sensors_page import SensorsPage
from pages.services_page import ServicesPage
from pages.settings_page import SettingsPage
from app.themes import (
    SCHEMES,
    base_palette,
    get_scheme,
    widget_colors,
    win10_color_map,
    win11_palette,
)
from widgets.nav_tab_bar import NavTabWidget

# Windows 10 Task Manager look, layered on top of the base palette: white window,
# classic tabs, Segoe UI 9pt, grey Win32 buttons, light-blue selection. The dark
# theme and the extra colour schemes swap every colour via app.themes.win10_color_map.
_WIN10_QSS = """
QMainWindow, QWidget {
    font-family: "Segoe UI", "Noto Sans", "Cantarell", sans-serif;
    font-size: 12px;
}
QMenuBar {
    background-color: #ffffff;
    padding: 1px 0;
}
QMenuBar::item {
    background: transparent;
    padding: 3px 8px;
    border: 1px solid transparent;
}
QMenuBar::item:selected {
    background-color: #e5f3ff;
    border-color: #cce8ff;
}
QMenuBar::item:pressed {
    background-color: #cce8ff;
    border-color: #99d1ff;
}
QMenu {
    background-color: #f2f2f2;
    border: 1px solid #cccccc;
    padding: 2px;
}
QMenu::item {
    padding: 4px 24px 4px 28px;
    background: transparent;
}
QMenu::item:selected {
    background-color: #91c9f7;
}
QMenu::separator {
    height: 1px;
    background: #d7d7d7;
    margin: 3px 4px 3px 28px;
}
QTabWidget::pane {
    border: none;
    border-top: 1px solid #d9d9d9;
}
QTabBar::tab {
    background: transparent;
    color: #000000;
    padding: 4px 10px 5px 10px;
    margin-top: 2px;
    border: 1px solid transparent;
    border-bottom: none;
    font-weight: normal;
}
QTabBar::tab:first {
    margin-left: 2px;
}
QTabBar::tab:selected {
    background-color: #ffffff;
    color: #000000;
    border: 1px solid #d9d9d9;
    border-bottom: 1px solid #ffffff;
    font-weight: normal;
}
QTabBar::tab:hover:!selected {
    background-color: #e5f3ff;
    border-color: #cce8ff;
}
QStatusBar {
    background-color: #ffffff;
    border-top: 1px solid #e5e5e5;
    color: #000000;
}
QStatusBar::item {
    border: none;
}
QTableView, QTableWidget {
    border: none;
    outline: 0;
    selection-background-color: #cce8ff;
    selection-color: #000000;
}
QTableView::item:hover {
    background-color: #e5f3ff;
}
QTableView::item:selected, QTableView::item:selected:hover {
    background-color: #cce8ff;
    color: #000000;
}
QToolTip {
    background-color: #ffffff;
    color: #575757;
    border: 1px solid #767676;
    padding: 2px 4px;
}
QCheckBox, QRadioButton {
    spacing: 6px;
}
QCheckBox::indicator, QRadioButton::indicator {
    width: 13px;
    height: 13px;
    background-color: #ffffff;
    border: 1px solid #333333;
    border-radius: 0;
}
QRadioButton::indicator {
    border-radius: 7px;
}
QCheckBox::indicator:hover, QRadioButton::indicator:hover {
    border-color: #0078d7;
}
QCheckBox::indicator:pressed, QRadioButton::indicator:pressed {
    background-color: #cce4f7;
    border-color: #005499;
}
QCheckBox::indicator:checked {
    image: url("@CHECK@");
}
QRadioButton::indicator:checked {
    background-color: qradialgradient(cx: 0.5, cy: 0.5, radius: 0.5, fx: 0.5, fy: 0.5,
        stop: 0 #333333, stop: 0.48 #333333, stop: 0.56 #ffffff, stop: 1 #ffffff);
}
QRadioButton::indicator:checked:hover {
    background-color: qradialgradient(cx: 0.5, cy: 0.5, radius: 0.5, fx: 0.5, fy: 0.5,
        stop: 0 #0078d7, stop: 0.48 #0078d7, stop: 0.56 #ffffff, stop: 1 #ffffff);
}
QCheckBox::indicator:disabled, QRadioButton::indicator:disabled {
    border-color: #cccccc;
}
QHeaderView::section {
    background-color: #ffffff;
    color: #4d4d4d;
    padding: 4px 6px;
    border: none;
    border-right: 1px solid #e5e5e5;
    border-bottom: 1px solid #e5e5e5;
}
QHeaderView::section:hover {
    background-color: #d9ebf9;
}
QLineEdit, QSpinBox, QComboBox {
    border: 1px solid #7a7a7a;
    border-radius: 0;
    padding: 3px 5px;
}
QLineEdit:focus, QSpinBox:focus, QComboBox:focus {
    border-color: #0078d7;
}
QComboBox::drop-down {
    border-left: none;
}
QSpinBox::up-button, QSpinBox::down-button {
    subcontrol-origin: padding;
    width: 17px;
    background-color: #f0f0f0;
    border: none;
    border-left: 1px solid #cccccc;
}
QSpinBox::up-button {
    subcontrol-position: top right;
    border-bottom: 1px solid #cccccc;
}
QSpinBox::down-button {
    subcontrol-position: bottom right;
}
QSpinBox::up-button:hover, QSpinBox::down-button:hover {
    background-color: #e5f1fb;
}
QSpinBox::up-button:pressed, QSpinBox::down-button:pressed {
    background-color: #cce4f7;
}
QSpinBox::up-arrow {
    image: url("@UP@");
    width: 9px;
    height: 9px;
}
QSpinBox::down-arrow {
    image: url("@DOWN@");
    width: 9px;
    height: 9px;
}
QPushButton {
    background-color: #e1e1e1;
    border: 1px solid #adadad;
    border-radius: 0;
    padding: 4px 14px;
    min-width: 60px;
    color: #000000;
}
QPushButton:hover {
    background-color: #e5f1fb;
    border-color: #0078d7;
}
QPushButton:pressed, QPushButton:checked {
    background-color: #cce4f7;
    border-color: #005499;
}
QPushButton:disabled {
    background-color: #cccccc;
    border-color: #bfbfbf;
    color: #838383;
}
QScrollBar:vertical {
    background-color: #f0f0f0;
    width: 17px;
}
QScrollBar::handle:vertical {
    background-color: #cdcdcd;
    min-height: 28px;
    margin: 0 2px;
}
QScrollBar::handle:vertical:hover {
    background-color: #a6a6a6;
}
QScrollBar:horizontal {
    background-color: #f0f0f0;
    height: 17px;
}
QScrollBar::handle:horizontal {
    background-color: #cdcdcd;
    min-width: 28px;
    margin: 2px 0;
}
QScrollBar::handle:horizontal:hover {
    background-color: #a6a6a6;
}
QWidget#perfSidebar {
    border-right: 1px solid #e5e5e5;
}
QWidget#resourceTile {
    background-color: #ffffff;
    border: none;
}
QWidget#resourceTile:hover {
    background-color: #e5f3ff;
}
QWidget#resourceTile[selected="true"] {
    background-color: #cce8ff;
}
QWidget#resourceTile QLabel {
    background: transparent;
}
QLabel#tileTitle {
    font-size: 14px;
    font-weight: normal;
    color: #000000;
}
QLabel#tileValue {
    font-size: 12px;
    color: #4c4c4c;
}
QLabel#detailTitle {
    font-size: 26px;
    font-weight: 300;
}
QLabel#detailSubtitle {
    font-size: 15px;
}
QLabel#chartAxis, QLabel#statLabel, QLabel#statKey {
    color: #707070;
    font-size: 12px;
}
QLabel#statValue {
    font-size: 20px;
}
QLabel#statKeyValue {
    color: #000000;
}
"""


# Windows 11 (22H2+) Task Manager: Mica-grey navigation pane, lighter content area,
# rounded controls, accent colour, Segoe UI Variable.
_WIN11_QSS = Template("""
QMainWindow, QWidget {
    font-family: "Segoe UI Variable Text", "Segoe UI", "Noto Sans", "Cantarell", sans-serif;
    font-size: 13px;
    background-color: $content;
    color: $text;
}
QMainWindow, QTabWidget#mainTabs {
    background-color: $nav;
}
QTabWidget#mainTabs::pane {
    border: none;
    border-left: 1px solid $border;
    background-color: $content;
}
QWidget#pageHeader {
    background-color: $content;
}
QLabel#pageTitle {
    font-size: 20px;
    font-weight: 600;
}
QMenu {
    background-color: $card;
    border: 1px solid $border_strong;
    border-radius: 8px;
    padding: 4px;
}
QMenu::item {
    padding: 6px 24px 6px 28px;
    border-radius: 4px;
    margin: 1px 2px;
    background: transparent;
}
QMenu::item:selected {
    background-color: $hover;
}
QMenu::separator {
    height: 1px;
    background: $border_strong;
    margin: 4px 8px;
}
QTableView, QTableWidget {
    background-color: $content;
    alternate-background-color: $content;
    border: none;
    gridline-color: $border;
    selection-background-color: $selection;
    selection-color: $text;
    outline: 0;
}
QTableView::item:hover {
    background-color: $hover;
}
QTableView::item:selected, QTableView::item:selected:hover {
    background-color: $selection;
    color: $text;
}
QToolTip {
    background-color: $card;
    color: $text;
    border: 1px solid $border_strong;
    border-radius: 4px;
    padding: 4px 8px;
}
QTabBar::tab:selected {
    font-weight: normal;
}
QHeaderView::section {
    background-color: $content;
    color: $sub;
    padding: 6px 8px;
    border: none;
    border-bottom: 1px solid $border_strong;
}
QHeaderView::section:hover {
    background-color: $hover;
}
QLineEdit, QSpinBox, QComboBox, QPlainTextEdit {
    background-color: $card;
    border: 1px solid $border_strong;
    border-radius: 4px;
    padding: 5px 8px;
    color: $text;
}
QLineEdit:focus, QSpinBox:focus, QComboBox:focus, QPlainTextEdit:focus {
    border-bottom: 2px solid $accent;
}
QComboBox::drop-down {
    border: none;
    width: 26px;
}
QComboBox::down-arrow {
    image: url("$chevron");
    width: 12px;
    height: 12px;
}
QSpinBox::up-button, QSpinBox::down-button {
    width: 0;
    border: none;
}
QComboBox QAbstractItemView {
    background-color: $card;
    border: 1px solid $border_strong;
    border-radius: 6px;
    selection-background-color: $hover;
    selection-color: $text;
}
QPushButton {
    background-color: $card;
    border: 1px solid $border_strong;
    border-radius: 4px;
    padding: 6px 14px;
    color: $text;
}
QPushButton:hover {
    background-color: $hover;
}
QPushButton:pressed {
    background-color: $pressed;
    color: $sub;
}
QPushButton:checked, QPushButton#accentButton {
    background-color: $accent;
    border-color: $accent;
    color: $on_accent;
}
QPushButton:disabled {
    color: $disabled;
    background-color: $content;
    border-color: $border;
}
QCheckBox::indicator, QRadioButton::indicator {
    width: 16px;
    height: 16px;
    border-radius: 4px;
}
QRadioButton::indicator {
    border-radius: 8px;
}
QCheckBox::indicator:unchecked, QRadioButton::indicator:unchecked {
    background-color: $card;
    border: 1px solid $scroll;
}
QCheckBox::indicator:unchecked:hover, QRadioButton::indicator:unchecked:hover {
    background-color: $hover;
}
QCheckBox::indicator:checked {
    background-color: $accent;
    border: 1px solid $accent;
    image: url("$check");
}
QRadioButton::indicator:checked {
    border: 1px solid $accent;
    background-color: qradialgradient(cx:0.5, cy:0.5, radius:0.5, fx:0.5, fy:0.5,
        stop:0 $on_accent, stop:0.42 $on_accent, stop:0.5 $accent, stop:1 $accent);
}
QCheckBox::indicator:disabled, QRadioButton::indicator:disabled {
    border-color: $disabled;
}
QCheckBox, QRadioButton {
    spacing: 8px;
}
QGroupBox {
    background-color: $card;
    border: 1px solid $border;
    border-radius: 8px;
    margin-top: 26px;
    padding: 12px 10px 10px 10px;
    font-weight: 600;
}
QGroupBox::title {
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 4px;
    padding: 0 0 6px 0;
    background: transparent;
}
QGroupBox QLabel, QGroupBox QCheckBox, QGroupBox QRadioButton {
    background: transparent;
    font-weight: normal;
}
QScrollBar:vertical {
    background: transparent;
    width: 10px;
    margin: 2px;
}
QScrollBar::handle:vertical {
    background-color: $scroll;
    border-radius: 3px;
    min-height: 30px;
    margin: 0 2px;
}
QScrollBar::handle:vertical:hover, QScrollBar::handle:horizontal:hover {
    background-color: $sub;
}
QScrollBar:horizontal {
    background: transparent;
    height: 10px;
    margin: 2px;
}
QScrollBar::handle:horizontal {
    background-color: $scroll;
    border-radius: 3px;
    min-width: 30px;
    margin: 2px 0;
}
QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page {
    background: none;
    border: none;
    width: 0;
    height: 0;
}
QWidget#perfSidebar {
    background-color: $content;
    border-right: 1px solid $border;
}
QWidget#resourceTile {
    background-color: transparent;
    border: none;
    border-radius: 6px;
}
QWidget#resourceTile:hover {
    background-color: $hover;
}
QWidget#resourceTile[selected="true"] {
    background-color: $tile_selected;
}
QWidget#resourceTile QLabel {
    background: transparent;
}
QLabel#tileTitle {
    font-size: 14px;
    font-weight: normal;
    color: $text;
}
QLabel#tileValue {
    font-size: 12px;
    color: $sub;
}
QLabel#detailTitle {
    font-size: 28px;
    font-weight: 600;
}
QLabel#detailSubtitle {
    font-size: 14px;
    color: $sub;
}
QLabel#chartAxis, QLabel#statLabel, QLabel#statKey {
    color: $sub;
    font-size: 12px;
}
QLabel#statValue {
    font-size: 20px;
    font-weight: 600;
}
QLabel#statKeyValue {
    color: $text;
}
""")


_ICON_DIR = Path(__file__).resolve().parent.parent / "widgets" / "icons"


def build_qss(theme: str, style: str = "win10") -> str:
    scheme = get_scheme(theme)
    base = _build_base_qss(base_palette(scheme))
    if style == "win11":
        icon = "dark" if scheme.dark else "light"
        chevron = (_ICON_DIR / f"chevron_down_{icon}.svg").as_posix()
        palette = win11_palette(scheme)
        # The check mark sits on the accent fill, so it follows the on-accent colour.
        check = _check_icon(_is_dark(palette["on_accent"]))
        return f"{base}\n{_WIN11_QSS.substitute(palette, chevron=chevron, check=check)}"
    color_map = win10_color_map(scheme)
    win10 = re.sub(r"#[0-9a-fA-F]{6}",
                   lambda m: color_map.get(m.group(0).lower(), m.group(0)), _WIN10_QSS)
    win10 = win10.replace("@CHECK@", _check_icon(not scheme.dark))
    icon = "dark" if scheme.dark else "light"
    for key, name in (("@UP@", "chevron_up"), ("@DOWN@", "chevron_down")):
        win10 = win10.replace(key, (_ICON_DIR / f"{name}_{icon}.svg").as_posix())
    return f"{base}\n{win10}"


def _check_icon(dark_mark: bool) -> str:
    return (_ICON_DIR / f"check_{'light' if dark_mark else 'dark'}.svg").as_posix()


def _is_dark(color: str) -> bool:
    c = QColor(color)
    return 0.299 * c.red() + 0.587 * c.green() + 0.114 * c.blue() < 128


# (icon, page title) per main tab, used by the Windows 11 navigation pane.
_NAV_ICONS = ["processes", "performance", "history", "sensors", "services", "docker",
              "vms", "autostart", "benchmarks", "settings"]


_DEFAULT_WIDTH, _DEFAULT_HEIGHT = 1000, 700
_MIN_WIDTH, _MIN_HEIGHT = 480, 320


class PageFrame(QWidget):
    """Wraps a page with the Windows 11 page header: a title and command buttons.
    In the Windows 10 style the header is hidden and the page looks unchanged."""

    def __init__(self, title: str, page: QWidget, actions: list[QWidget] | None = None,
                 parent=None):
        super().__init__(parent)
        self.page = page
        self.header = QWidget()
        self.header.setObjectName("pageHeader")
        self.header_layout = header_layout = QHBoxLayout(self.header)
        header_layout.setContentsMargins(20, 14, 16, 10)
        header_layout.setSpacing(8)
        title_label = QLabel(title)
        title_label.setObjectName("pageTitle")
        header_layout.addWidget(title_label)
        header_layout.addStretch(1)
        for action in actions or []:
            header_layout.addWidget(action)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.header)
        # A page larger than the window scrolls instead of forcing the whole window
        # to its size; otherwise the window could not be made smaller than the
        # largest page (the settings page alone is ~1000 px high).
        self.scroll = QScrollArea()
        self.scroll.setObjectName("pageScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QScrollArea.NoFrame)
        self.scroll.setWidget(page)
        layout.addWidget(self.scroll, 1)
        self.header.setVisible(False)


def _build_base_qss(p: dict) -> str:
    return f"""
QMainWindow, QWidget {{
    background-color: {p['bg']};
    color: {p['text']};
    font-family: "Segoe UI", "Cantarell", sans-serif;
    font-size: 13px;
}}
QTabWidget::pane {{
    border: none;
    border-top: 1px solid {p['border']};
    background-color: {p['bg']};
}}
QTabBar {{
    background-color: {p['bg']};
}}
QTabBar::tab {{
    background-color: {p['bg']};
    color: {p['tab_text']};
    padding: 9px 16px;
    border: none;
    border-bottom: 2px solid transparent;
}}
QTabBar::tab:selected {{
    color: {p['tab_selected']};
    border-bottom: 2px solid #0078d4;
}}
QTabBar::tab:hover:!selected {{
    background-color: {p['hover']};
}}
QStatusBar {{
    background-color: {p['bg']};
    border-top: 1px solid {p['border']};
    color: {p['status_text']};
}}
QTableView, QTableWidget {{
    background-color: {p['table_bg']};
    alternate-background-color: {p['alt_row']};
    gridline-color: {p['border']};
    selection-background-color: {p['sel_bg']};
    selection-color: {p['sel_fg']};
    border: none;
    outline: 0;
}}
QHeaderView::section {{
    background-color: {p['header_bg']};
    color: {p['header_text']};
    padding: 6px;
    border: none;
    border-right: 1px solid {p['border']};
    border-bottom: 1px solid {p['border']};
}}
QLineEdit, QSpinBox, QComboBox {{
    background-color: {p['input_bg']};
    border: 1px solid {p['input_border']};
    border-radius: 2px;
    padding: 5px;
    color: {p['text']};
}}
QComboBox::drop-down {{
    width: 24px;
    border: none;
    border-left: 1px solid {p['input_border']};
}}
QComboBox QAbstractItemView {{
    background-color: {p['input_bg']};
    color: {p['text']};
    selection-background-color: {p['sel_bg']};
    selection-color: {p['sel_fg']};
    border: 1px solid {p['input_border']};
}}
QCheckBox::indicator, QRadioButton::indicator {{
    width: 14px;
    height: 14px;
}}
QPushButton {{
    background-color: {p['input_bg']};
    border: 1px solid {p['input_border']};
    border-radius: 2px;
    padding: 6px 16px;
}}
QPushButton:hover {{
    background-color: {p['button_hover']};
    border-color: #0078d4;
}}
QPushButton:disabled {{
    color: {p['disabled']};
}}
QScrollBar:vertical {{
    background-color: {p['bg']};
    width: 12px;
    margin: 0;
}}
QScrollBar::handle:vertical {{
    background-color: {p['border']};
    min-height: 28px;
}}
QScrollBar::handle:vertical:hover {{
    background-color: {p['tile_value']};
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical,
QScrollBar:horizontal, QScrollBar::add-line:horizontal,
QScrollBar::sub-line:horizontal, QScrollBar::add-page:horizontal,
QScrollBar::sub-page:horizontal {{
    background: none;
    border: none;
}}
QGroupBox {{
    border: 1px solid {p['border']};
    border-radius: 2px;
    margin-top: 10px;
    padding-top: 8px;
    font-weight: 600;
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    left: 8px;
    padding: 0 4px;
}}
QLabel#tileTitle {{
    font-weight: 600;
    color: {p['tile_title']};
}}
QLabel#tileValue {{
    color: {p['tile_value']};
    font-size: 11px;
}}
QLabel#detailTitle {{
    font-size: 22px;
    font-weight: 500;
}}
QLabel#detailInfo {{
    color: {p['detail_info']};
}}
QLabel#detailSubtitle {{
    font-size: 15px;
}}
QLabel#chartAxis, QLabel#statLabel, QLabel#statKey {{
    color: {p['tile_value']};
    font-size: 11px;
}}
QLabel#statValue {{
    font-size: 19px;
}}
QLabel#statKeyValue {{
    color: {p['detail_info']};
}}
QWidget#resourceTile {{
    background-color: {p['tile_bg']};
    border: none;
}}
QWidget#resourceTile[selected="true"] {{
    background-color: {p['sel_bg']};
}}
QPushButton:checked {{
    background-color: {p['sel_bg']};
}}
"""


# Everything _build_ui creates that holds data; dropped while Lintask sits in the panel.
_UI_ATTRIBUTES = (
    "tabs", "processes_page", "memory_page", "performance_page", "history_page",
    "sensors_page", "services_page", "docker_page", "vms_page", "autostart_page", "benchmarks_page",
    "settings_page", "page_frames", "status_label",
)


class MainWindow(QMainWindow):
    def __init__(self, start_in_tray: bool = False):
        QApplication.setStyle("Fusion")
        super().__init__()
        self.setMinimumSize(_MIN_WIDTH, _MIN_HEIGHT)

        self.settings = Settings()
        set_language(self.settings.language)
        # Outside _build_ui: recording goes on while a language change rebuilds the pages
        # and while Lintask sits in the panel without any page.
        self.history = HistoryService(recording=self.settings.history_enabled)
        # The live graphs' last minute: kept, and in the panel sampled, while no page exists.
        self.live_history = LiveHistory()
        self._live_timer = QTimer(self)
        self._live_timer.timeout.connect(self._sample_live_history)
        # Also outside _build_ui: sharing goes on in the panel and across a language change.
        self.share_server = ShareServer(self)
        self.share_server.stateChanged.connect(self._show_share_state)
        if self.settings.share_enabled:
            self._start_sharing()
        self._tray: tray.TrayIcon | None = None
        self._ui_built = False
        self._quitting = False
        self._shut_down = False
        self._page_before_tray = self.settings.default_page
        # A logout ends the event loop without a closeEvent while the window is hidden.
        QApplication.instance().aboutToQuit.connect(self._final_shutdown)

        self.started_in_tray = start_in_tray and tray.tray_available()
        if self.started_in_tray:
            self._restore_size()
            self._tray_icon().start()
            self._start_panel_sampling()
            return
        self._build_ui()
        self._ui_built = True
        self._restore_size()
        self.tabs.setCurrentWidget(self._frame_for(self.settings.default_page))
        if self.settings.always_on_top:
            window_on_top.set_always_on_top(self, True)
        if self.settings.close_to_tray and tray.tray_available():
            self._tray_icon().start()

    def _build_ui(self) -> None:
        """Creates everything that shows text; runs again when the language changes."""
        self.setWindowTitle("Lintask")

        self.tabs = NavTabWidget()

        self.processes_page = ProcessesPage(self.settings)
        # Shown inside the performance page, when its memory tile is selected.
        self.memory_page = MemoryPage(self.settings, live_history=self.live_history)
        self.performance_page = PerformancePage(
            self.settings.smart_sudo_enabled, memory_view=self.memory_page,
            settings=self.settings, live_history=self.live_history, history=self.history,
        )
        self.processes_page.set_local_ram_speed(self.performance_page.ram_speed_mhz)
        self.history_page = HistoryPage(self.settings, self.history)
        self.sensors_page = SensorsPage()
        self.services_page = ServicesPage()
        self.docker_page = DockerPage(self.settings)
        self.vms_page = VmsPage(self.settings)
        self.autostart_page = AutostartPage(self.settings)
        self.benchmarks_page = BenchmarksPage()
        self.settings_page = SettingsPage(self.settings)

        # Windows 11 shows these commands in the page header instead of menu/footer.
        processes_new_task = QPushButton(tr("Run new task"))
        processes_new_task.clicked.connect(self.processes_page.run_new_task)
        performance_new_task = QPushButton(tr("Run new task"))
        performance_new_task.clicked.connect(self.processes_page.run_new_task)
        pages = [
            ("processes", self.processes_page, tr("Processes"),
             [processes_new_task, self.processes_page.header_end_task_btn]),
            ("performance", self.performance_page, tr("Performance"), [performance_new_task]),
            ("history", self.history_page, tr("History"), None),
            ("sensors", self.sensors_page, tr("Sensors"), None),
            ("services", self.services_page, tr("Services"), None),
            ("docker", self.docker_page, "Docker", None),
            ("vms", self.vms_page, tr("VMs"), None),
            ("autostart", self.autostart_page, tr("Autostart"), None),
            ("benchmarks", self.benchmarks_page, tr("Benchmarks"), None),
            ("settings", self.settings_page, tr("Settings"), None),
        ]
        self.page_frames: list[PageFrame] = []
        self._page_titles: dict[str, str] = {}
        for key, page, title, actions in pages:
            frame = PageFrame(title, page, actions)
            frame.page_key = key
            self.page_frames.append(frame)
            self._page_titles[key] = title
            self.tabs.addTab(frame, title)
        self.settings_page.set_start_pages(list(self._page_titles.items()))
        self.tabs.nav_bar.icon_kinds = _NAV_ICONS
        # Only on a Proxmox host, or while the remote server is one.
        self._show_vms_tab(self.vms_page.available)
        self.vms_page.availabilityChanged.connect(self._show_vms_tab)

        self.setCentralWidget(self.tabs)

        self.status_label = QLabel()
        # Windows' size grip, bottom right: an easy target for resizing.
        self.statusBar().setSizeGripEnabled(True)
        self.statusBar().addWidget(self.status_label, stretch=1)
        # Windows 10 keeps "End task" in the footer, bottom right.
        self.statusBar().addPermanentWidget(self.processes_page.end_task_btn)
        self.statusBar().setContentsMargins(8, 4, 10, 6)
        self.processes_page.statsChanged.connect(self._update_status)
        self.tabs.currentChanged.connect(self._on_tab_changed)
        self._build_menu()

        self.settings_page.themeChanged.connect(self.apply_theme)
        self.settings_page.themeChanged.connect(self._sync_theme_actions)
        self.settings_page.styleChanged.connect(self._on_style_changed)
        self.settings_page.languageChanged.connect(self._on_language_changed)
        self.settings_page.processIntervalChanged.connect(
            lambda ms: self.processes_page.set_refresh_interval(ms / 1000)
        )
        self.settings_page.performanceIntervalChanged.connect(
            self.performance_page.set_refresh_interval
        )
        self.settings_page.smartSudoEnabled.connect(
            self.performance_page.set_smart_sudo_enabled
        )
        self.settings_page.customQssChanged.connect(self._apply_custom_qss)
        self.settings_page.alwaysOnTopChanged.connect(self._set_always_on_top)
        self.settings_page.closeToTrayChanged.connect(self._set_close_to_tray)
        self.settings_page.loginAutostartChanged.connect(self._set_login_autostart)
        self.settings_page.defaultPageChanged.connect(self._sync_default_page_actions)
        self.settings_page.remoteConnectionChanged.connect(
            self.performance_page.set_remote_connection
        )
        self.settings_page.remoteConnectionChanged.connect(
            self.benchmarks_page.set_remote_connection
        )
        self.settings_page.remoteConnectionChanged.connect(
            self.history_page.set_remote_connection
        )
        self.performance_page.remoteSnapshotReady.connect(self._apply_remote_snapshot)
        self.settings_page.shareChanged.connect(self._set_sharing)
        self.settings_page.shareCodeRenewRequested.connect(self._renew_share_code)
        self._show_share_state()

        self.processes_page.set_refresh_interval(self.settings.process_interval_ms / 1000)
        self.performance_page.set_refresh_interval(self.settings.performance_interval_ms)
        if self.settings.remote_enabled:
            self.performance_page.set_remote_connection(
                True,
                self.settings.remote_host,
                self.settings.remote_port,
                self.settings.remote_token,
            )
            self.benchmarks_page.set_remote_connection(
                True, self.settings.remote_host, self.settings.remote_port,
                self.settings.remote_token,
            )
            self.history_page.set_remote_connection(
                True, self.settings.remote_host, self.settings.remote_port,
                self.settings.remote_token,
            )
        self.apply_theme(self.settings.theme)

    def _on_language_changed(self, language: str) -> None:
        # Deferred: the signal comes from a combo box inside the page being replaced.
        QTimer.singleShot(0, lambda: self._switch_language(language))

    def _switch_language(self, language: str) -> None:
        """Rebuilds all pages, menus and the status bar in the new language."""
        set_language(language)
        self._tear_down_ui()
        self._build_ui()
        self._ui_built = True
        self.tabs.setCurrentWidget(self.page_frames[-1])
        if self._tray is not None:
            self._tray.retranslate()

    def _tear_down_ui(self) -> None:
        """Stops every page and drops everything _build_ui created."""
        self.tabs.currentChanged.disconnect(self._on_tab_changed)
        self._shut_down_pages()
        self.setCentralWidget(QWidget())
        self.setMenuBar(QMenuBar())
        self.setStatusBar(QStatusBar())
        self._ui_built = False

    # --- Share this PC ---

    def _start_sharing(self) -> None:
        if not self.settings.share_code:
            self.settings.share_code = new_access_code()
        self.share_server.start(self.settings.share_port, self.settings.share_code)

    def _set_sharing(self, enabled: bool) -> None:
        self.settings.share_enabled = enabled
        if enabled:
            self._start_sharing()
            # Closing the window must not end the sharing without notice.
            if not self.settings.close_to_tray and tray.tray_available():
                self._set_close_to_tray(True)
        else:
            self.share_server.stop()
        self._show_share_state()

    def _renew_share_code(self) -> None:
        self.settings.share_code = new_access_code()
        if self.settings.share_enabled:
            self._start_sharing()
        self._show_share_state()

    def _show_share_state(self) -> None:
        # No page while Lintask sits in the panel or before the first _build_ui.
        page = getattr(self, "settings_page", None)
        if page is None:
            return
        server = self.share_server
        page.show_share_state(server.state, server.error, server.address, server.port)

    # --- Panel (system tray) ---

    def _tray_icon(self) -> tray.TrayIcon:
        if self._tray is None:
            # The hidden window must not count as the last one closed.
            QApplication.setQuitOnLastWindowClosed(False)
            self._tray = tray.TrayIcon(self.history, self)
            self._tray.openRequested.connect(self._toggle_from_tray)
            self._tray.quitRequested.connect(self.quit_app)
        return self._tray

    def _toggle_from_tray(self) -> None:
        if self._ui_built and self.isVisible():
            self.hide_to_tray()
        else:
            self.show_from_tray()

    def hide_to_tray(self) -> None:
        """Hides the window and frees every page; only the history recorder keeps running."""
        if not self._ui_built or not tray.tray_available():
            return
        self.settings.window_geometry = self.saveGeometry()
        self._page_before_tray = getattr(self.tabs.currentWidget(), "page_key",
                                         self.settings.default_page)
        self._tray_icon().start()
        self.hide()
        window_on_top.release()
        # Deferred: this can run from an action of the menu bar that is being replaced.
        QTimer.singleShot(0, self._free_hidden_ui)

    def _free_hidden_ui(self) -> None:
        if not self._ui_built or self.isVisible():
            return
        self._tear_down_ui()
        for name in _UI_ATTRIBUTES:
            setattr(self, name, None)
        gc.collect()
        self._start_panel_sampling()

    def _start_panel_sampling(self) -> None:
        """Keeps the cheap live graphs going without the pages, so that they don't start
        empty when the window comes back."""
        if self.settings.remote_enabled:
            # The graphs show the server; this PC's values must not run into them.
            self.live_history.reset()
            return
        self.live_history.reset_unsampled()
        self._live_timer.start(self.settings.performance_interval_ms)

    def _sample_live_history(self) -> None:
        self.live_history.sample(self._live_timer.interval() / 1000)

    def show_from_tray(self) -> None:
        if not self._ui_built:
            self._live_timer.stop()
            self._build_ui()
            self._ui_built = True
            self.tabs.setCurrentWidget(self._frame_for(self._page_before_tray))
            self._restore_size()
        self.showNormal()
        self.raise_()
        self.activateWindow()
        if self.settings.always_on_top:
            window_on_top.set_always_on_top(self, True)
        if self._tray is not None and not self.settings.close_to_tray:
            self._tray.stop()

    def show_from_second_start(self, activation_token: str = "") -> None:
        """Lintask was started again: show this window instead of a second Lintask."""
        if activation_token:
            # Qt hands it to the compositor on the next activation (Wayland), so that
            # the window may come to the front.
            os.environ["XDG_ACTIVATION_TOKEN"] = activation_token
        if self.isMinimized():
            self.showNormal()
        self.show_from_tray()

    def quit_app(self) -> None:
        """Ends Lintask, also when closing would only hide it in the panel."""
        self._quitting = True
        if self.isVisible():
            # Deferred like hide_to_tray: the menu bar goes away while closing.
            QTimer.singleShot(0, self.close)
        else:
            self._final_shutdown()
            QApplication.quit()

    def _build_menu(self) -> None:
        """File / Options / View, like the Windows 10 Task Manager."""
        menu_bar = self.menuBar()

        file_menu = menu_bar.addMenu(tr("&File"))
        file_menu.addAction(tr("&Run new task"), self.processes_page.run_new_task)
        file_menu.addAction(tr("&Start file…"), self.processes_page.choose_and_start_file)
        file_menu.addSeparator()
        hide_action = file_menu.addAction(tr("&Hide in panel"), self.hide_to_tray)
        hide_action.setEnabled(tray.tray_available())
        file_menu.addAction(tr("E&xit"), self.quit_app)

        options_menu = menu_bar.addMenu(tr("&Options"))
        self._on_top_action = options_menu.addAction(tr("&Always on top"))
        self._on_top_action.setCheckable(True)
        self._on_top_action.setChecked(self.settings.always_on_top)
        self._on_top_action.toggled.connect(self._set_always_on_top)
        self._close_to_tray_action = options_menu.addAction(tr("Keep running in the &panel"))
        self._close_to_tray_action.setCheckable(True)
        self._close_to_tray_action.setChecked(self.settings.close_to_tray)
        self._close_to_tray_action.setEnabled(tray.tray_available())
        self._close_to_tray_action.toggled.connect(self._set_close_to_tray)
        self._login_autostart_action = options_menu.addAction(tr("Start in the panel at &login"))
        self._login_autostart_action.setCheckable(True)
        self._login_autostart_action.setChecked(login_autostart.is_enabled())
        self._login_autostart_action.setEnabled(tray.tray_available())
        self._login_autostart_action.toggled.connect(self._set_login_autostart)
        options_menu.addSeparator()
        default_menu = options_menu.addMenu(tr("Set &default tab"))
        self._default_page_actions: dict[str, QAction] = {}
        default_group = QActionGroup(default_menu)
        for key, title in self._page_titles.items():
            action = default_menu.addAction(title)
            action.setCheckable(True)
            action.setChecked(self.settings.default_page == key)
            action.triggered.connect(lambda _checked=False, k=key: self._choose_default_page(k))
            default_group.addAction(action)
            self._default_page_actions[key] = action

        view_menu = menu_bar.addMenu(tr("&View"))
        style_menu = view_menu.addMenu(tr("&Style"))
        style_group = QActionGroup(style_menu)
        for key, label in (("win10", "Windows &10"), ("win11", "Windows &11")):
            action = style_menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(self.settings.style == key)
            action.triggered.connect(lambda _checked=False, k=key: self._choose_style(k))
            style_group.addAction(action)
        theme_menu = view_menu.addMenu(tr("&Color scheme"))
        self._theme_actions: dict[str, QAction] = {}
        group = QActionGroup(theme_menu)
        for key, scheme in SCHEMES.items():
            action = theme_menu.addAction(tr(scheme.name))
            action.setCheckable(True)
            action.setChecked(self.settings.theme == key)
            action.triggered.connect(lambda _checked=False, k=key: self._choose_theme(k))
            group.addAction(action)
            self._theme_actions[key] = action

    def _choose_style(self, style: str) -> None:
        combo = self.settings_page.style_combo
        combo.setCurrentIndex(combo.findData(style))

    def _on_style_changed(self, _style: str) -> None:
        self.apply_theme(self.settings.theme)

    def _choose_theme(self, theme: str) -> None:
        combo = self.settings_page.theme_combo
        combo.setCurrentIndex(combo.findData(theme))

    def _sync_theme_actions(self, theme: str) -> None:
        action = self._theme_actions.get(theme)
        if action is not None:
            action.setChecked(True)

    def _set_always_on_top(self, enabled: bool) -> None:
        """Shared by the Options menu and the settings page; keeps both in step."""
        self.settings.always_on_top = enabled
        for widget in (self._on_top_action, self.settings_page.always_on_top_check):
            widget.blockSignals(True)
            widget.setChecked(enabled)
            widget.blockSignals(False)
        window_on_top.set_always_on_top(self, enabled)

    def _set_close_to_tray(self, enabled: bool) -> None:
        """Shared by the Options menu and the settings page; keeps both in step."""
        self.settings.close_to_tray = enabled
        for widget in (self._close_to_tray_action, self.settings_page.close_to_tray_check):
            widget.blockSignals(True)
            widget.setChecked(enabled)
            widget.blockSignals(False)
        if enabled and tray.tray_available():
            self._tray_icon().start()
        elif not enabled and self._tray is not None:
            self._tray.stop()

    def _set_login_autostart(self, enabled: bool) -> None:
        """Shared by the Options menu and the settings page; the autostart file is the state."""
        ok, error = login_autostart.set_enabled(enabled)
        if not ok:
            QMessageBox.warning(self, tr("Start in the panel at login"),
                                tr("Could not change the autostart entry: {error}", error=tr(error)))
        enabled = login_autostart.is_enabled()
        for widget in (self._login_autostart_action, self.settings_page.login_autostart_check):
            widget.blockSignals(True)
            widget.setChecked(enabled)
            widget.blockSignals(False)
        if ok and enabled and not self.settings.close_to_tray:
            # Started in the panel, Lintask should go back there when its window is closed.
            self._set_close_to_tray(True)

    def _choose_default_page(self, key: str) -> None:
        combo = self.settings_page.default_page_combo
        combo.setCurrentIndex(combo.findData(key))

    def _sync_default_page_actions(self, key: str) -> None:
        action = self._default_page_actions.get(key)
        if action is not None:
            action.setChecked(True)

    def _frame_for(self, key: str) -> "PageFrame":
        for frame in self.page_frames:
            if frame.page_key == key:
                return frame
        return self.page_frames[0]

    def _show_vms_tab(self, visible: bool) -> None:
        index = self.tabs.indexOf(self._frame_for("vms"))
        if not visible and self.tabs.currentIndex() == index:
            self.tabs.setCurrentIndex(0)
        self.tabs.setTabVisible(index, visible)

    def _on_tab_changed(self, index: int) -> None:
        self.processes_page.end_task_btn.setVisible(index == 0)

    def apply_theme(self, theme: str) -> None:
        style = self.settings.style
        win11 = style == "win11"
        colors = widget_colors(get_scheme(theme), style)
        self.setStyleSheet(f"{build_qss(theme, style)}\n{self.settings.custom_qss}")
        self.tabs.set_win11(win11, colors)
        # Windows 11 has neither menu bar nor status bar; its commands live in page headers.
        self.menuBar().setVisible(not win11)
        self.statusBar().setVisible(not win11)
        for frame in self.page_frames:
            frame.header.setVisible(win11)
        # Win11 puts the search box into the header, Win10 above the list.
        self.processes_page.place_search_box(
            self.page_frames[0].header_layout if win11 else None)
        self.performance_page.set_theme(colors["dark"], colors["chart_bg"], colors["charts"])
        self.memory_page.set_theme(colors["dark"], colors["chart_bg"], colors["charts"])
        self.history_page.set_theme(colors["dark"], colors["chart_bg"], colors["charts"])
        self.processes_page.set_theme(colors, win11)

    def _apply_custom_qss(self, qss: str) -> None:
        self.settings.custom_qss = qss
        self.apply_theme(self.settings.theme)

    def _apply_remote_snapshot(self, payload: dict) -> None:
        if payload.get("remote_disabled"):
            self.processes_page.set_remote_rows(None)
            self.memory_page.set_remote_data(None)
            self.sensors_page.set_remote_sensors(None)
            self.services_page.set_remote_services(None)
            self.autostart_page.set_remote_autostart(None)
            self.docker_page.set_remote_docker(None)
            self.vms_page.set_remote_vms(None, remote=False)
            return
        self.processes_page.set_remote_rows(payload.get("processes"),
                                            payload.get("process_extras"),
                                            payload.get("ram_speed_mhz"),
                                            (payload.get("system") or {}).get("cpu_cores_logical"))
        self.memory_page.set_remote_data(payload)
        self.sensors_page.set_remote_sensors(payload.get("sensors"))
        self.services_page.set_remote_services(payload.get("services"))
        self.autostart_page.set_remote_autostart(payload.get("autostart"))
        self.docker_page.set_remote_docker(
            payload.get("docker"), payload.get("docker_error", "")
        )
        self.vms_page.set_remote_vms(payload.get("vms"), payload.get("vms_error", ""))

    def _update_status(self, process_count: int, thread_count: int) -> None:
        self.status_label.setText(
            tr("Processes: {processes}     Threads: {threads}",
               processes=process_count, threads=thread_count)
        )

    def _restore_size(self) -> None:
        """Last size from the previous run, otherwise 1000x700 (the Windows default)
        shrunk to fit the screen. Both are in scaled units, so they cover the same
        share of a 720p as of an 8K screen."""
        geometry = self.settings.window_geometry
        if geometry is not None and self.restoreGeometry(geometry):
            return
        width, height = _DEFAULT_WIDTH, _DEFAULT_HEIGHT
        screen = self.screen() or QApplication.primaryScreen()
        if screen is not None:
            available = screen.availableGeometry()
            width = min(width, int(available.width() * 0.9))
            height = min(height, int(available.height() * 0.9))
        self.resize(max(width, _MIN_WIDTH), max(height, _MIN_HEIGHT))

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt override)
        if not self._quitting and self.settings.close_to_tray and tray.tray_available():
            event.ignore()
            self.hide_to_tray()
            return
        self._final_shutdown()
        super().closeEvent(event)
        if self._tray is not None:
            # Quitting on the last closed window is off while the panel icon exists.
            QApplication.quit()

    def _final_shutdown(self) -> None:
        if self._shut_down:
            return
        self._shut_down = True
        self._live_timer.stop()
        if self._ui_built:
            self.settings.window_geometry = self.saveGeometry()
            self._shut_down_pages()
        if self._tray is not None:
            self._tray.stop()
        window_on_top.release()
        # Before the history: the server reads the history file.
        self.share_server.stop()
        self.history.shutdown()

    def _shut_down_pages(self) -> None:
        self.settings_page.shutdown()
        self.processes_page.shutdown()
        self.performance_page.shutdown()
        self.memory_page.shutdown()
        self.history_page.shutdown()
        self.sensors_page.shutdown()
        self.services_page.shutdown()
        self.docker_page.shutdown()
        self.vms_page.shutdown()
        self.autostart_page.shutdown()
        self.benchmarks_page.shutdown()
