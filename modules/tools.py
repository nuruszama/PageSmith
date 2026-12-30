from PySide6.QtCore import Qt
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import (
    QComboBox, QLabel, QLineEdit, QSizePolicy, QSpinBox, QWidget
)


ZOOM_PRESETS = ["Fit Width", "Fit Page", "50%", "75%", "100%", "125%", "150%", "200%", "300%", "400%"]


def _zoom_percent(scale: float) -> int:
    """Acrobat-style percentage: 100% means 96 dpi (scale 1.333 in PDF points)."""
    return int(round(scale * 72 / 96 * 100))


class ReaderToolsPlugin:
    """Clean, single-row reader toolbar for navigation, zoom, tools, and search."""
    def __init__(self, ctx):
        self.ctx = ctx
        win = ctx.window
        tb = ctx.toolbar

        tb.setMovable(False)
        tb.setFloatable(False)
        tb.setToolButtonStyle(Qt.ToolButtonTextOnly)

        # Sidebar toggle + Open
        act_sidebar = QAction("☰", win)
        act_sidebar.setToolTip("Toggle Pages & Bookmarks Sidebar (Ctrl+B)")
        act_sidebar.setShortcut(QKeySequence("Ctrl+B"))
        act_sidebar.triggered.connect(self.toggle_sidebar)
        win.addAction(act_sidebar)
        tb.addAction(act_sidebar)

        act_open = QAction("Open", win)
        act_open.setToolTip("Open PDF (Ctrl+O)")
        act_open.setShortcut(QKeySequence.Open)
        act_open.triggered.connect(win.open_pdf_dialog)
        win.addAction(act_open)
        tb.addAction(act_open)

        tb.addSeparator()

        # Page Navigation
        act_prev = QAction("‹", win)
        act_prev.setToolTip("Previous Page (Page Up)")
        act_prev.setShortcut(Qt.Key_PageUp)
        act_prev.triggered.connect(lambda: self.step_page(-1))
        tb.addAction(act_prev)

        self.page_spin = QSpinBox()
        self.page_spin.setMinimum(1)
        self.page_spin.setMaximum(1)
        self.page_spin.setButtonSymbols(QSpinBox.NoButtons)
        self.page_spin.setAlignment(Qt.AlignCenter)
        self.page_spin.setFixedWidth(46)
        self.page_spin.setToolTip("Current page (type a page number and press Enter)")
        self.page_spin.valueChanged.connect(self._on_spin_page)
        tb.addWidget(self.page_spin)

        self.lbl_total_pages = QLabel("/ 0")
        self.lbl_total_pages.setObjectName("mutedLabel")
        self.lbl_total_pages.setStyleSheet("padding: 0 3px;")
        tb.addWidget(self.lbl_total_pages)

        act_next = QAction("›", win)
        act_next.setToolTip("Next Page (Page Down)")
        act_next.setShortcut(Qt.Key_PageDown)
        act_next.triggered.connect(lambda: self.step_page(1))
        tb.addAction(act_next)

        tb.addSeparator()

        # Zoom controls with inline percentage selector & fit presets
        act_zout = QAction("−", win)
        act_zout.setToolTip("Zoom Out (Ctrl+-)")
        act_zout.setShortcut(QKeySequence.ZoomOut)
        act_zout.triggered.connect(lambda: self.adjust_zoom(0.8))
        tb.addAction(act_zout)

        self.zoom_combo = QComboBox()
        self.zoom_combo.setEditable(True)
        self.zoom_combo.setInsertPolicy(QComboBox.NoInsert)
        self.zoom_combo.setFixedWidth(90)
        self.zoom_combo.addItems(ZOOM_PRESETS)
        self.zoom_combo.setCurrentText("100%")
        self.zoom_combo.setToolTip("Zoom level or fit mode (type any % and press Enter)")
        self.zoom_combo.lineEdit().setAlignment(Qt.AlignCenter)
        self.zoom_combo.activated.connect(self._on_zoom_preset)
        self.zoom_combo.lineEdit().returnPressed.connect(self._on_zoom_typed)
        tb.addWidget(self.zoom_combo)

        act_zin = QAction("+", win)
        act_zin.setToolTip("Zoom In (Ctrl++)")
        act_zin.setShortcut(QKeySequence.ZoomIn)
        act_zin.triggered.connect(lambda: self.adjust_zoom(1.25))
        tb.addAction(act_zin)

        act_fitw = QAction("Fit W", win)
        act_fitw.setToolTip("Fit Page Width")
        act_fitw.triggered.connect(self.fit_width)
        tb.addAction(act_fitw)

        act_fitp = QAction("Fit P", win)
        act_fitp.setToolTip("Fit Full Page")
        act_fitp.triggered.connect(self.fit_page)
        tb.addAction(act_fitp)

        act_rot = QAction("Rotate", win)
        act_rot.setToolTip("Rotate view 90° clockwise (instant, does not modify file)")
        act_rot.triggered.connect(self.rotate_view)
        tb.addAction(act_rot)

        tb.addSeparator()

        # Core reading tools
        self.tool_actions = {}
        for tid, label, tip in [
            ("pan", "Hand", "Hand tool: drag to pan, drag over text to select (middle-drag always pans)"),
            ("select", "Select", "Select tool: drag a box for text or click an image (Ctrl+C copies)"),
            ("snapshot", "Snapshot", "Snapshot tool: drag a box to copy any area as an image"),
        ]:
            a = QAction(label, win)
            a.setCheckable(True)
            a.setToolTip(tip)
            a.triggered.connect(lambda checked, t=tid: win.set_tool(t if checked else "pan"))
            tb.addAction(a)
            self.tool_actions[tid] = a
        self.tool_actions["pan"].setChecked(True)
        win.tool_changed.connect(self._on_tool_changed)

        tb.addSeparator()

        # Search input (press Enter to find next)
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Find… (Ctrl+F)")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.setFixedWidth(175)
        self.search_input.returnPressed.connect(self.find_next)
        tb.addWidget(self.search_input)

        act_focus_search = QAction("Find", win)
        act_focus_search.setShortcut(QKeySequence.Find)
        act_focus_search.triggered.connect(self._focus_search)
        win.addAction(act_focus_search)

        act_find_next = QAction("Next", win)
        act_find_next.setToolTip("Find next match (Enter)")
        act_find_next.triggered.connect(self.find_next)
        tb.addAction(act_find_next)

        # Push right-hand primary actions (Markup, Save, Print, More) to the right
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        tb.addWidget(spacer)

        # Keep page & zoom controls synced whenever tabs, zoom, or pages change
        win.tab_changed.connect(self.sync_controls)
        win._tools_sync_hook = self.sync_controls
        win._zoom_sync_hook = self.sync_zoom

    def _focus_search(self):
        self.search_input.setFocus()
        self.search_input.selectAll()

    def _on_tool_changed(self, tool: str):
        for tid, a in self.tool_actions.items():
            a.blockSignals(True)
            a.setChecked(tid == tool)
            a.blockSignals(False)

    def sync_zoom(self, scale: float):
        if not self.zoom_combo.lineEdit().hasFocus():
            self.zoom_combo.blockSignals(True)
            self.zoom_combo.setCurrentText(f"{_zoom_percent(scale)}%")
            self.zoom_combo.blockSignals(False)

    def _on_zoom_preset(self, idx: int):
        text = self.zoom_combo.itemText(idx)
        if text == "Fit Width":
            self.fit_width()
        elif text == "Fit Page":
            self.fit_page()
        else:
            self._apply_zoom_text(text)

    def _on_zoom_typed(self):
        self._apply_zoom_text(self.zoom_combo.currentText())
        tab = self.ctx.current_tab()
        if tab:
            tab.canvas.setFocus()

    def _apply_zoom_text(self, text: str):
        tab = self.ctx.current_tab()
        if not tab:
            return
        cleaned = text.strip().rstrip("%").strip()
        try:
            pct = float(cleaned)
        except ValueError:
            self.sync_zoom(tab.canvas.target_zoom)
            return
        pct = max(5.0, min(900.0, pct))
        tab.canvas.set_zoom_smooth(pct / 100.0 * 96.0 / 72.0)

    def sync_controls(self, tab=None):
        tab = tab or self.ctx.current_tab()
        self.page_spin.blockSignals(True)
        if tab:
            total = len(tab.canvas._page_rects)
            self.page_spin.setMaximum(max(1, total))
            self.page_spin.setValue(tab.canvas.page_index + 1)
            self.lbl_total_pages.setText(f"/ {total}")
            self.sync_zoom(tab.canvas.target_zoom)
        else:
            self.page_spin.setMaximum(1)
            self.page_spin.setValue(1)
            self.lbl_total_pages.setText("/ 0")
        self.page_spin.blockSignals(False)
        if hasattr(self.ctx.window, "_update_page_size_label"):
            self.ctx.window._update_page_size_label(tab)

    def toggle_sidebar(self):
        tab = self.ctx.current_tab()
        if tab:
            tab.toggle_sidebar()

    def _on_spin_page(self, val: int):
        tab = self.ctx.current_tab()
        if tab:
            tab.go_to_page(val - 1, animate=True)
            if hasattr(self.ctx.window, "_update_page_size_label"):
                self.ctx.window._update_page_size_label(tab)

    def step_page(self, delta: int):
        tab = self.ctx.current_tab()
        if tab:
            target = tab.canvas.page_index + delta
            if 0 <= target < len(tab.canvas._page_rects):
                tab.go_to_page(target, animate=True)
                self.sync_controls(tab)

    def adjust_zoom(self, factor: float):
        tab = self.ctx.current_tab()
        if tab:
            tab.canvas.set_zoom_smooth(tab.canvas.target_zoom * factor)

    def fit_width(self):
        tab = self.ctx.current_tab()
        if tab:
            tab.canvas.fit_width()

    def fit_page(self):
        tab = self.ctx.current_tab()
        if tab:
            tab.canvas.fit_page()

    def rotate_view(self):
        tab = self.ctx.current_tab()
        if tab:
            tab.canvas.rotate_view(90)
            if hasattr(self.ctx.window, "_update_page_size_label"):
                self.ctx.window._update_page_size_label(tab)
            self.ctx.status_bar.showMessage("Rotated view 90° (use More ▸ Rotate Page Permanently to save).")

    def find_next(self):
        tab = self.ctx.current_tab()
        query = self.search_input.text().strip()
        if not tab or not query:
            return
        tab.start_search(query)


def register(ctx):
    return ReaderToolsPlugin(ctx)
