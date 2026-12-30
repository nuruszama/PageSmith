import getpass
import json
import re
import sys
import os
from PySide6.QtCore import Qt, QEvent, QSettings, Signal
from PySide6.QtGui import QAction, QIcon, QKeySequence, QDragEnterEvent, QDropEvent
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QToolBar, QToolButton, QMenu,
    QFileDialog, QTabWidget, QStackedWidget, QPushButton, QLabel, QStatusBar,
    QMessageBox
)

import modules
from modules.pdfreader import DocumentTab, PdfReaderCanvas

APP_VERSION = "v0.4.3"
GITHUB_REPO = "nuruszama/PageSmith"
MAX_RECENT_FILES = 8


def single_instance_name() -> str:
    """Per-user IPC pipe/socket name so PDFs always open as tabs in the existing window."""
    try:
        user = getpass.getuser()
    except Exception:
        user = "default"
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", user)
    return f"PageSmith_SingleInstance_{safe}"


def _try_forward_to_existing(server_name: str, pdf_paths: list[str]) -> bool:
    """If another PageSmith window is already running, forward file paths to it."""
    sock = QLocalSocket()
    sock.connectToServer(server_name)
    if not sock.waitForConnected(250):
        return False
    payload = (json.dumps([os.path.abspath(p) for p in pdf_paths]) + "\n").encode("utf-8")
    sock.write(payload)
    sock.flush()
    sock.waitForBytesWritten(500)
    sock.disconnectFromServer()
    return True

# Standard paper sizes in mm (short edge, long edge)
_PAPER_SIZES_MM = [
    ("A0", 841, 1189),
    ("A1", 594, 841),
    ("A2", 420, 594),
    ("A3", 297, 420),
    ("A4", 210, 297),
    ("A5", 148, 210),
    ("Letter", 215.9, 279.4),
    ("Legal", 215.9, 355.6),
    ("Tabloid", 279.4, 431.8),
]


def format_page_size(width_pt: float, height_pt: float) -> str:
    """Human-readable sheet size for engineers (e.g. 'A0 Landscape • 1189 × 841 mm')."""
    w_mm = width_pt * 25.4 / 72.0
    h_mm = height_pt * 25.4 / 72.0
    short_mm, long_mm = min(w_mm, h_mm), max(w_mm, h_mm)
    label = ""
    for name, s, l in _PAPER_SIZES_MM:
        if abs(short_mm - s) <= 5 and abs(long_mm - l) <= 5:
            orient = "Landscape" if w_mm > h_mm + 2 else ("Portrait" if h_mm > w_mm + 2 else "Square")
            label = f"{name} {orient}"
            break
    dims = f"{round(w_mm)} × {round(h_mm)} mm"
    return f"{label}  •  {dims}" if label else dims


_THEME_PALETTES = {
    "dark": {
        "bg": "#20242b", "surface": "#181c22", "canvas": "#15181d", "input": "#13161b",
        "border": "#2d333b", "border_hi": "#3d444d", "text": "#e6edf3", "text_sub": "#c9d1d9",
        "muted": "#9da7b3", "faint": "#6e7681", "hover": "#282e37", "btn_hover": "#343b46",
        "accent": "#e67e22", "accent_hi": "#f39c12", "accent_text": "#ffb36b",
        "accent_tint": "rgba(230, 126, 34, 0.22)", "sb_handle": "#30363d", "sb_hover": "#484f58",
    },
    "light": {
        "bg": "#f3f5f8", "surface": "#ffffff", "canvas": "#dfe3e8", "input": "#ffffff",
        "border": "#d0d7de", "border_hi": "#afb8c1", "text": "#1f2328", "text_sub": "#24292f",
        "muted": "#57606a", "faint": "#6e7781", "hover": "#eaeef2", "btn_hover": "#e1e6ec",
        "accent": "#d97316", "accent_hi": "#e67e22", "accent_text": "#b85500",
        "accent_tint": "rgba(230, 126, 34, 0.16)", "sb_handle": "#c3cbd4", "sb_hover": "#9aa4b2",
    },
}


def build_stylesheet(theme: str = "dark") -> str:
    p = _THEME_PALETTES["light" if theme == "light" else "dark"]
    return f"""
QMainWindow, QWidget {{
    background-color: {p['bg']};
    color: {p['text']};
    font-family: "Segoe UI", "Inter", sans-serif;
    font-size: 12px;
}}
QLabel#mutedLabel {{
    color: {p['muted']};
    background: transparent;
}}
QLabel#accentLabel {{
    color: {p['accent_text']};
    background: transparent;
}}
QGroupBox {{
    border: 1px solid {p['border']};
    border-radius: 6px;
    margin-top: 8px;
    padding: 10px 8px 8px 8px;
    font-weight: 600;
    color: {p['accent_text']};
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 4px;
}}
QCheckBox, QRadioButton {{
    color: {p['text']};
    background: transparent;
    spacing: 6px;
}}
QPushButton#primaryButton {{
    background-color: {p['accent']};
    color: #ffffff;
    border: none;
    border-radius: 5px;
    padding: 6px 16px;
    font-weight: 600;
}}
QPushButton#primaryButton:hover {{
    background-color: {p['accent_hi']};
}}
QPushButton#modeTabButton {{
    background-color: {p['surface']};
    color: {p['text_sub']};
    border: 1px solid {p['border']};
    border-radius: 5px;
    padding: 5px 12px;
}}
QPushButton#modeTabButton:hover {{
    background-color: {p['hover']};
    color: {p['text']};
}}
QPushButton#modeTabButton:checked {{
    background-color: {p['accent_tint']};
    border-color: {p['accent']};
    color: {p['accent_text']};
    font-weight: 600;
}}
QHeaderView::section {{
    background-color: {p['surface']};
    color: {p['text_sub']};
    border: none;
    border-right: 1px solid {p['border']};
    border-bottom: 1px solid {p['border']};
    padding: 5px 8px;
    font-weight: 600;
}}
QPlainTextEdit, QTextEdit {{
    background-color: {p['input']};
    color: {p['text']};
    border: 1px solid {p['border']};
    border-radius: 5px;
    padding: 4px;
}}
QLineEdit:read-only, QPlainTextEdit:read-only {{
    background-color: {p['hover']};
    color: {p['accent_text']};
}}
QScrollArea {{
    border: none;
    background: transparent;
}}
QToolBar {{
    background-color: {p['surface']};
    border-bottom: 1px solid {p['border']};
    spacing: 3px;
    padding: 4px 8px;
}}
QToolBar::separator {{
    background-color: {p['border']};
    width: 1px;
    margin: 5px 5px;
}}
QToolButton {{
    background-color: transparent;
    color: {p['text_sub']};
    border: 1px solid transparent;
    border-radius: 5px;
    padding: 4px 8px;
    font-weight: 500;
}}
QToolButton:hover {{
    background-color: {p['hover']};
    border-color: {p['border_hi']};
    color: {p['text']};
}}
QToolButton:pressed {{
    background-color: {p['input']};
}}
QToolButton:checked {{
    background-color: {p['accent_tint']};
    border: 1px solid {p['accent']};
    color: {p['accent_text']};
}}
QToolButton#saveDirtyButton {{
    background-color: {p['accent']};
    border: 1px solid {p['accent_hi']};
    color: #ffffff;
    font-weight: 600;
}}
QToolButton#saveDirtyButton:hover {{
    background-color: {p['accent_hi']};
}}
QToolButton::menu-indicator {{
    image: none;
}}
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {{
    background-color: {p['input']};
    color: {p['text']};
    border: 1px solid {p['border']};
    border-radius: 5px;
    padding: 3px 6px;
    selection-background-color: {p['accent']};
    selection-color: #ffffff;
}}
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {{
    border-color: {p['accent']};
}}
QComboBox::drop-down {{
    border: none;
    width: 16px;
}}
QComboBox QAbstractItemView {{
    background-color: {p['surface']};
    color: {p['text']};
    border: 1px solid {p['border_hi']};
    selection-background-color: {p['accent']};
    selection-color: #ffffff;
    outline: none;
}}
QPushButton {{
    background-color: {p['hover']};
    color: {p['text']};
    border: 1px solid {p['border_hi']};
    border-radius: 5px;
    padding: 4px 10px;
}}
QPushButton:hover {{
    background-color: {p['btn_hover']};
    border-color: {p['muted']};
}}
QTabWidget::pane {{
    border: none;
    background-color: {p['canvas']};
}}
QTabBar::tab {{
    background-color: {p['surface']};
    color: {p['muted']};
    border-right: 1px solid {p['border']};
    border-bottom: 1px solid {p['border']};
    padding: 6px 14px;
    font-size: 12px;
}}
QTabBar::tab:selected {{
    background-color: {p['bg']};
    color: {p['text']};
    border-bottom: 2px solid {p['accent']};
}}
QTabBar::tab:hover:!selected {{
    background-color: {p['hover']};
    color: {p['text']};
}}
QSplitter::handle {{
    background-color: {p['border']};
}}
QSplitter::handle:hover {{
    background-color: {p['accent']};
}}
QListWidget, QTreeWidget {{
    background-color: {p['surface']};
    color: {p['text_sub']};
    border: none;
    outline: none;
}}
QListWidget::item {{
    padding: 4px;
    border-radius: 5px;
}}
QListWidget::item:selected, QTreeWidget::item:selected {{
    background-color: {p['hover']};
    color: {p['accent_text']};
}}
QScrollBar:vertical {{
    background: {p['canvas']};
    width: 10px;
    margin: 0;
}}
QScrollBar::handle:vertical {{
    background: {p['sb_handle']};
    min-height: 28px;
    border-radius: 5px;
    margin: 2px;
}}
QScrollBar::handle:vertical:hover {{
    background: {p['sb_hover']};
}}
QScrollBar:horizontal {{
    background: {p['canvas']};
    height: 10px;
    margin: 0;
}}
QScrollBar::handle:horizontal {{
    background: {p['sb_handle']};
    min-width: 28px;
    border-radius: 5px;
    margin: 2px;
}}
QScrollBar::handle:horizontal:hover {{
    background: {p['sb_hover']};
}}
QScrollBar::add-line, QScrollBar::sub-line,
QScrollBar::add-page, QScrollBar::sub-page {{
    background: none;
    border: none;
    height: 0;
    width: 0;
}}
QStatusBar {{
    background-color: {p['surface']};
    color: {p['muted']};
    border-top: 1px solid {p['border']};
    font-size: 11px;
    padding: 0 6px;
}}
QStatusBar::item {{
    border: none;
}}
QTabBar::close-button {{
    margin: 2px;
}}
QMenu {{
    background-color: {p['surface']};
    color: {p['text']};
    border: 1px solid {p['border_hi']};
    border-radius: 6px;
    padding: 4px;
}}
QMenu::item {{
    padding: 6px 20px 6px 12px;
    border-radius: 4px;
}}
QMenu::item:selected {{
    background-color: {p['accent']};
    color: #ffffff;
}}
QMenu::separator {{
    height: 1px;
    background: {p['border']};
    margin: 4px 8px;
}}
QToolTip {{
    background-color: {p['input']};
    color: {p['text']};
    border: 1px solid {p['border_hi']};
    padding: 4px 6px;
    font-size: 11px;
}}
"""


GLOBAL_STYLESHEET = build_stylesheet("dark")


def zoom_percent(scale: float) -> int:
    """Acrobat-style percentage: 100% means 96 dpi (scale 1.333 in PDF points)."""
    return int(round(scale * 72 / 96 * 100))


def resource_path(relative_path: str) -> str:
    """Resolve bundled asset paths inside PyInstaller --onefile or source runs."""
    base_path = getattr(sys, "_MEIPASS", os.path.abspath("."))
    return os.path.join(base_path, relative_path)


class PageSmithContext:
    """Clean API bridge passed to every plugin inside modules/."""
    def __init__(self, main_window: "MainWindow"):
        self.window = main_window
        self.app_version = APP_VERSION
        self.github_repo = GITHUB_REPO

    @property
    def toolbar(self) -> QToolBar:
        return self.window.main_toolbar

    @property
    def tabs(self) -> QTabWidget:
        return self.window.tabs

    @property
    def status_bar(self) -> QStatusBar:
        return self.window.status

    @property
    def welcome_slot(self) -> QWidget:
        return self.window.welcome_slot

    def resource_path(self, relative_path: str) -> str:
        return resource_path(relative_path)

    def current_tab(self) -> DocumentTab | None:
        return self.window.current_tab()

    def current_canvas(self) -> PdfReaderCanvas | None:
        tab = self.window.current_tab()
        return tab.canvas if tab else None

    def open_file(self, path: str):
        self.window.open_file(path)

    def recent_files(self) -> list[str]:
        return self.window.get_recent_files()

    def clear_recent_files(self):
        self.window.clear_recent_files()

    def add_more_action(self, label: str, callback, shortcut=None) -> QAction:
        return self.window.add_more_action(label, callback, shortcut)

    def add_more_separator(self):
        self.window.more_menu.addSeparator()

    def add_welcome_action(self, label: str, callback, primary: bool = False) -> QPushButton | None:
        if hasattr(self.window, "_welcome_button_handler") and self.window._welcome_button_handler:
            return self.window._welcome_button_handler(label, callback, primary)
        return None

    def add_welcome_footer_action(self, label: str, callback) -> QPushButton | None:
        if hasattr(self.window, "_welcome_footer_handler") and self.window._welcome_footer_handler:
            return self.window._welcome_footer_handler(label, callback)
        return None


class MainWindow(QMainWindow):
    tab_changed = Signal(object)
    tool_changed = Signal(str)        # active mouse tool: pan | select | snapshot | text | highlight | ...
    recent_changed = Signal()
    theme_changed = Signal(str)       # "dark" | "light"

    def __init__(self):
        super().__init__()
        self.setWindowTitle("PageSmith")
        self.resize(1380, 880)
        self.setAcceptDrops(True)
        self.loaded_plugins: list = []
        self._welcome_button_handler = None
        self._welcome_footer_handler = None
        self._tools_sync_hook = None
        self._zoom_sync_hook = None
        self._save_state_hook = None
        self._ipc_server: QLocalServer | None = None
        self._settings = QSettings("PageSmith", "PageSmith")
        self.theme = str(self._settings.value("theme", "dark") or "dark")
        if self.theme not in ("dark", "light"):
            self.theme = "dark"
        self.active_tool = "pan"

        icon_file = resource_path("assets/icon.png")
        if os.path.exists(icon_file):
            self.setWindowIcon(QIcon(icon_file))

        # Central stack: index 0 = Welcome Screen, index 1 = Active Document Tabs
        self.central_stack = QStackedWidget()
        self.welcome_slot = QWidget()
        self.central_stack.addWidget(self.welcome_slot)

        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.setTabsClosable(True)
        self.tabs.setMovable(True)
        self.tabs.tabCloseRequested.connect(self.close_tab)
        self.tabs.currentChanged.connect(self._sync_workspace_state)
        self.tabs.tabBar().installEventFilter(self)
        self.central_stack.addWidget(self.tabs)

        self.setCentralWidget(self.central_stack)

        # Compact Status Bar with engineering sheet-size readout
        self.status = QStatusBar()
        self.status.setSizeGripEnabled(False)
        self.lbl_page_size = QLabel("")
        self.lbl_page_size.setStyleSheet("color: #9da7b3; padding: 0 8px;")
        self.lbl_version = QLabel(f" {APP_VERSION} ")
        self.lbl_version.setStyleSheet("color: #6e7681; padding: 0 4px;")
        self.status.addPermanentWidget(self.lbl_page_size)
        self.status.addPermanentWidget(self.lbl_version)
        self.setStatusBar(self.status)
        self.status.showMessage("Ready — Open or drag & drop a PDF")

        # Single Toolbar populated by plugins; unified More menu lives at the far right
        self.main_toolbar = QToolBar("Main Toolbar")
        self.addToolBar(self.main_toolbar)
        self.more_menu = QMenu(self)

        self._load_modules()

        # Theme toggle (Day / Night mode) inside More menu & welcome footer
        self.more_menu.addSeparator()
        self.act_theme = self.add_more_action(
            self._theme_menu_label(), self.toggle_theme, QKeySequence("Ctrl+Shift+T")
        )
        self._welcome_theme_btn = None
        if self._welcome_footer_handler:
            self._welcome_theme_btn = self._welcome_footer_handler(
                self._theme_short_label(), self.toggle_theme
            )

        # Append the single unified More ▾ button at the right end of the toolbar
        self.more_btn = QToolButton(self)
        self.more_btn.setText("More ▾")
        self.more_btn.setToolTip("File, forms, page organizer, theme & updates")
        self.more_btn.setPopupMode(QToolButton.InstantPopup)
        self.more_btn.setMenu(self.more_menu)
        self.main_toolbar.addWidget(self.more_btn)

        self.apply_theme(self.theme)
        self.main_toolbar.setVisible(False)

    # ------------------------------------------------------------------ theme (Day / Night)
    def _theme_menu_label(self) -> str:
        return "Switch to Day Mode (Light)" if self.theme == "dark" else "Switch to Night Mode (Dark)"

    def _theme_short_label(self) -> str:
        return "Day Mode" if self.theme == "dark" else "Night Mode"

    def toggle_theme(self):
        self.set_theme("light" if self.theme == "dark" else "dark")

    def set_theme(self, theme: str):
        theme = "light" if theme == "light" else "dark"
        self.theme = theme
        self._settings.setValue("theme", theme)
        self.apply_theme(theme)

    def apply_theme(self, theme: str):
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(build_stylesheet(theme))
        p = _THEME_PALETTES[theme]
        self.lbl_page_size.setStyleSheet(f"color: {p['muted']}; padding: 0 8px;")
        self.lbl_version.setStyleSheet(f"color: {p['faint']}; padding: 0 4px;")
        if hasattr(self, "act_theme"):
            self.act_theme.setText(self._theme_menu_label())
        if getattr(self, "_welcome_theme_btn", None) is not None:
            self._welcome_theme_btn.setText(self._theme_short_label())
        for i in range(self.tabs.count()):
            tab = self.tabs.widget(i)
            if isinstance(tab, DocumentTab):
                tab.set_theme(theme)
        self.theme_changed.emit(theme)

    # ------------------------------------------------------------------ single-instance IPC
    def attach_ipc_server(self, server: QLocalServer):
        self._ipc_server = server
        server.newConnection.connect(self._on_ipc_connection)

    def _on_ipc_connection(self):
        if self._ipc_server is None:
            return
        while self._ipc_server.hasPendingConnections():
            sock = self._ipc_server.nextPendingConnection()
            if sock is None:
                continue
            sock.readyRead.connect(lambda s=sock: self._read_ipc_socket(s))
            if sock.bytesAvailable():
                self._read_ipc_socket(sock)

    def _read_ipc_socket(self, sock: QLocalSocket):
        data = bytes(sock.readAll()).decode("utf-8", errors="ignore").strip()
        if not data:
            return
        for line in data.splitlines():
            try:
                paths = json.loads(line)
            except Exception:
                continue
            if isinstance(paths, list):
                for p in paths:
                    if isinstance(p, str) and p.lower().endswith(".pdf"):
                        self.open_file(p)
        # Bring existing window to the foreground cleanly
        if self.isMinimized():
            self.showNormal()
        self.raise_()
        self.activateWindow()
        sock.disconnectFromServer()

    def eventFilter(self, obj, event):
        # Middle-click any tab to close it quickly
        if obj is self.tabs.tabBar() and event.type() == QEvent.MouseButtonRelease \
                and event.button() == Qt.MiddleButton:
            idx = self.tabs.tabBar().tabAt(event.position().toPoint())
            if idx >= 0:
                self.close_tab(idx)
                return True
        return super().eventFilter(obj, event)

    def add_more_action(self, label: str, callback, shortcut=None) -> QAction:
        act = QAction(label, self)
        if shortcut:
            act.setShortcut(shortcut)
            self.addAction(act)
        act.triggered.connect(callback)
        self.more_menu.addAction(act)
        return act

    def _load_modules(self):
        ctx = PageSmithContext(self)
        self.loaded_plugins = modules.register_all(ctx)

    # ------------------------------------------------------------------ recent files
    def get_recent_files(self) -> list[str]:
        raw = self._settings.value("recent_files", []) or []
        if isinstance(raw, str):
            raw = [raw]
        return [p for p in raw if isinstance(p, str) and os.path.isfile(p)][:MAX_RECENT_FILES]

    def _record_recent_file(self, path: str):
        abs_p = os.path.abspath(path)
        items = [abs_p] + [p for p in self.get_recent_files() if os.path.abspath(p) != abs_p]
        self._settings.setValue("recent_files", items[:MAX_RECENT_FILES])
        self.recent_changed.emit()

    def clear_recent_files(self):
        self._settings.setValue("recent_files", [])
        self.recent_changed.emit()

    # ------------------------------------------------------------------ tools / tabs
    def set_tool(self, tool: str):
        """Single place that switches the mouse tool; toolbars listen to tool_changed to update."""
        self.active_tool = tool
        tab = self.current_tab()
        if tab:
            tab.canvas.set_tool(tool)
        self.tool_changed.emit(tool)

    def current_tab(self) -> DocumentTab | None:
        w = self.tabs.currentWidget()
        return w if isinstance(w, DocumentTab) else None

    def open_file(self, path: str):
        if not os.path.isfile(path):
            return
        for i in range(self.tabs.count()):            # already open? just switch to it
            w = self.tabs.widget(i)
            if isinstance(w, DocumentTab) and os.path.abspath(w.file_path) == os.path.abspath(path):
                self.tabs.setCurrentIndex(i)
                return
        try:
            tab = DocumentTab(path)
        except Exception as exc:
            QMessageBox.critical(self, "Cannot open PDF", f"{os.path.basename(path)}\n\n{exc}")
            return
        tab.set_theme(self.theme)
        tab.canvas.zoom_changed.connect(
            lambda z, t=tab: self._zoom_sync_hook(z) if (self._zoom_sync_hook and t is self.current_tab()) else None
        )
        tab.modified_changed.connect(lambda t=tab: self._on_tab_modified(t))
        tab.page_changed.connect(lambda _p, t=tab: self._on_tab_page_changed(t))
        tab.canvas.message.connect(self.status.showMessage)
        name = os.path.basename(path)
        idx = self.tabs.addTab(tab, name)
        self.tabs.setTabToolTip(idx, os.path.abspath(path))
        self.tabs.setCurrentIndex(idx)
        self.central_stack.setCurrentWidget(self.tabs)
        self._record_recent_file(path)
        self._sync_workspace_state()
        self.status.showMessage(f"Opened {name} ({len(tab.canvas._page_rects)} pages)")

    def open_pdf_dialog(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Open PDF Document(s)", "", "PDF Files (*.pdf)"
        )
        for p in paths:
            self.open_file(p)

    def _update_page_size_label(self, tab: DocumentTab | None):
        if not tab or not tab.canvas._page_rects:
            self.lbl_page_size.setText("")
            return
        r = tab.canvas.page_rect(tab.canvas.page_index)
        w, h = (r.height, r.width) if (tab.canvas._view_rot % 180 == 90) else (r.width, r.height)
        self.lbl_page_size.setText(format_page_size(w, h))

    def _sync_workspace_state(self):
        tab = self.current_tab()
        if tab:
            self.main_toolbar.setVisible(True)
            self.central_stack.setCurrentWidget(self.tabs)
            if self._zoom_sync_hook:
                self._zoom_sync_hook(tab.canvas.target_zoom)
            pdf_name = os.path.basename(tab.file_path)
            self.setWindowTitle(f"{pdf_name} — PageSmith")
            tab.canvas.set_tool(self.active_tool)
        else:
            self.main_toolbar.setVisible(False)
            self.central_stack.setCurrentWidget(self.welcome_slot)
            self.setWindowTitle(f"PageSmith ({APP_VERSION})")
            self.recent_changed.emit()

        self._update_page_size_label(tab)
        if self._tools_sync_hook:
            self._tools_sync_hook(tab)
        if self._save_state_hook:
            self._save_state_hook(bool(tab and tab.has_unsaved))
        self.tab_changed.emit(tab)

    def _on_tab_page_changed(self, tab: DocumentTab):
        if tab is self.current_tab():
            self._update_page_size_label(tab)
            if self._tools_sync_hook:
                self._tools_sync_hook(tab)

    def _on_tab_modified(self, tab: DocumentTab):
        idx = self.tabs.indexOf(tab)
        if idx >= 0:
            name = os.path.basename(tab.file_path)
            self.tabs.setTabText(idx, ("● " if tab.has_unsaved else "") + name)
        if tab is self.current_tab():
            self._update_page_size_label(tab)
            if self._tools_sync_hook:
                self._tools_sync_hook(tab)
            if self._save_state_hook:
                self._save_state_hook(tab.has_unsaved)

    def _ask_save(self, tab: DocumentTab) -> bool:
        """True = OK to close this tab (saved or discarded); False = user cancelled."""
        if not tab.has_unsaved:
            return True
        box = QMessageBox.question(
            self, "Unsaved changes",
            f"Save changes to {os.path.basename(tab.file_path)}?",
            QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel, QMessageBox.Save)
        if box == QMessageBox.Cancel:
            return False
        if box == QMessageBox.Save:
            try:
                tab.save()
            except Exception as exc:
                QMessageBox.critical(self, "Save failed", str(exc))
                return False
        return True

    def confirm_close_all(self) -> bool:
        for i in range(self.tabs.count()):
            tab = self.tabs.widget(i)
            if isinstance(tab, DocumentTab) and not self._ask_save(tab):
                return False
        return True

    def close_tab(self, index: int):
        tab = self.tabs.widget(index)
        if isinstance(tab, DocumentTab):
            if not self._ask_save(tab):
                return
            tab.dispose()
        self.tabs.removeTab(index)
        if isinstance(tab, DocumentTab):
            tab.deleteLater()
        self._sync_workspace_state()

    def closeEvent(self, event):
        if not self.confirm_close_all():
            event.ignore()
            return
        if self._ipc_server is not None:
            self._ipc_server.close()
        for i in range(self.tabs.count()):
            tab = self.tabs.widget(i)
            if isinstance(tab, DocumentTab):
                tab.dispose()
        event.accept()

    def dragEnterEvent(self, event: QDragEnterEvent):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent):
        for url in event.mimeData().urls():
            local_path = url.toLocalFile()
            if local_path.lower().endswith(".pdf"):
                self.open_file(local_path)


if __name__ == "__main__":
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("nuruszama.PageSmith.Desktop.1")

    app = QApplication(sys.argv)
    app.setApplicationName("PageSmith")
    app.setStyle("Fusion")

    pdf_args = [a for a in sys.argv[1:] if a.lower().endswith(".pdf")]
    ipc_name = single_instance_name()
    if _try_forward_to_existing(ipc_name, pdf_args):
        sys.exit(0)

    QLocalServer.removeServer(ipc_name)
    ipc_server = QLocalServer()
    ipc_server.listen(ipc_name)

    icon_file = resource_path("assets/icon.png")
    if os.path.exists(icon_file):
        app.setWindowIcon(QIcon(icon_file))

    window = MainWindow()
    window.attach_ipc_server(ipc_server)
    window.show()

    for arg in pdf_args:
        window.open_file(arg)

    sys.exit(app.exec())
