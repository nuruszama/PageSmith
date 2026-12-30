import os
import pymupdf
from PySide6.QtCore import Qt
from PySide6.QtGui import QAction, QColor, QKeySequence, QPixmap, QIcon
from PySide6.QtWidgets import (
    QColorDialog, QDoubleSpinBox, QFileDialog, QLabel, QMenu, QMessageBox,
    QSpinBox, QToolBar, QToolButton, QWidget
)

# (tool id, label, tooltip)
TOOLS = [
    ("text", "T Text", "Click on the page, then type text (editable FreeText comment)"),
    ("highlight", "▮ Highlight", "Drag over text to highlight it"),
    ("rect", "▭ Box", "Drag to draw a rectangle"),
    ("line", "╱ Line", "Drag to draw a line"),
    ("arrow", "➜ Arrow", "Drag to draw an arrow"),
    ("ink", "✎ Draw", "Freehand drawing"),
    ("image", "✍ Sign/Image", "Click to stamp a signature or image (.png/.jpg)"),
    ("erase", "⌫ Erase", "Click an annotation to remove it"),
]


class PdfEditorPlugin:
    def __init__(self, ctx):
        self.ctx = ctx
        win = ctx.window
        ctx.add_welcome_action("Edit PDF", self.open_pdf_to_edit, primary=False)

        # ---- main toolbar: Edit toggle + File/Pages menu
        ctx.toolbar.addSeparator()
        self.act_edit = QAction("✎ Edit", win)
        self.act_edit.setCheckable(True)
        self.act_edit.setToolTip("Show annotation & editing tools")
        self.act_edit.toggled.connect(self._toggle_edit_bar)
        ctx.toolbar.addAction(self.act_edit)

        self.act_save = QAction("Save", win)
        self.act_save.setShortcut(QKeySequence.Save)
        self.act_save.setToolTip("Save changes into this PDF (Ctrl+S)")
        self.act_save.triggered.connect(self.save)
        win.addAction(self.act_save)
        ctx.toolbar.addAction(self.act_save)

        btn = QToolButton(win)
        btn.setText("File & Pages ▾")
        btn.setPopupMode(QToolButton.InstantPopup)
        menu = QMenu(btn)
        self._add(menu, "Save As...", self.save_as, QKeySequence.SaveAs)
        self._add(menu, "Save a Copy...", self.save_copy)
        menu.addSeparator()
        self._add(menu, "Create New Blank PDF...", self.create_blank_pdf)
        self._add(menu, "Append / Merge Another PDF...", self.merge_pdf)
        self._add(menu, "Insert Blank Page After Current", self.insert_blank_page)
        self._add(menu, "Rotate Current Page 90° CW (Permanent)", self.rotate_current_page)
        self._add(menu, "Delete Current Page", self.delete_current_page)
        btn.setMenu(menu)
        ctx.toolbar.addWidget(btn)

        # ---- second toolbar with the drawing tools
        self.edit_bar = QToolBar("Edit Tools")
        self.edit_bar.setMovable(False)
        self.edit_bar.setToolButtonStyle(Qt.ToolButtonTextOnly)
        win.addToolBarBreak()
        win.addToolBar(self.edit_bar)
        self.tool_actions: dict[str, QAction] = {}
        for tid, label, tip in TOOLS:
            a = QAction(label, win)
            a.setCheckable(True)
            a.setToolTip(tip)
            a.triggered.connect(lambda checked, t=tid: self.set_tool(t if checked else "pan"))
            self.edit_bar.addAction(a)
            self.tool_actions[tid] = a
        win.tool_changed.connect(self._on_tool_changed)

        self.edit_bar.addSeparator()
        self.color_btn = QToolButton()
        self.color_btn.setToolTip("Pick colour for text / shapes / drawing")
        self.color_btn.clicked.connect(self.pick_color)
        self.edit_bar.addWidget(self.color_btn)
        self._color = QColor(217, 26, 26)
        self._paint_color_button()

        self.edit_bar.addWidget(QLabel("  Text size "))
        self.size_spin = QSpinBox()
        self.size_spin.setRange(6, 200)
        self.size_spin.setValue(14)
        self.size_spin.valueChanged.connect(lambda v: self._style("size", v))
        self.edit_bar.addWidget(self.size_spin)

        self.edit_bar.addWidget(QLabel("  Line "))
        self.width_spin = QDoubleSpinBox()
        self.width_spin.setRange(0.5, 30)
        self.width_spin.setSingleStep(0.5)
        self.width_spin.setValue(2.0)
        self.width_spin.valueChanged.connect(lambda v: self._style("width", v))
        self.edit_bar.addWidget(self.width_spin)

        self.act_undo = QAction("↶ Undo", win)
        self.act_undo.setShortcut(QKeySequence.Undo)
        self.act_undo.setToolTip("Undo last unsaved edit (Ctrl+Z)")
        self.act_undo.triggered.connect(self.undo)
        win.addAction(self.act_undo)
        self.edit_bar.addSeparator()
        self.edit_bar.addAction(self.act_undo)

        esc = QAction(win)
        esc.setShortcut(Qt.Key_Escape)
        esc.triggered.connect(lambda: win.set_tool("pan"))
        win.addAction(esc)

        self.edit_bar.setVisible(False)
        win.tab_changed.connect(self._on_tab_changed)

    # ------------------------------------------------------------ helpers
    def _add(self, menu, label, slot, shortcut=None):
        a = QAction(label, self.ctx.window)
        if shortcut:
            a.setShortcut(shortcut)
            self.ctx.window.addAction(a)
        a.triggered.connect(slot)
        menu.addAction(a)

    def _tab(self, warn=True):
        tab = self.ctx.current_tab()
        if not tab and warn:
            QMessageBox.information(self.ctx.window, "No PDF Open", "Open a PDF document first.")
        return tab

    def _paint_color_button(self):
        pm = QPixmap(16, 16)
        pm.fill(self._color)
        self.color_btn.setIcon(QIcon(pm))
        self.color_btn.setText(" Colour")
        self.color_btn.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)

    def _style(self, key, value):
        for i in range(self.ctx.tabs.count()):
            tab = self.ctx.tabs.widget(i)
            if hasattr(tab, "canvas"):
                tab.canvas.style[key] = value

    def _apply_style_to_all(self):
        rgb = (self._color.redF(), self._color.greenF(), self._color.blueF())
        self._style("color", rgb)
        self._style("size", self.size_spin.value())
        self._style("width", self.width_spin.value())

    def pick_color(self):
        c = QColorDialog.getColor(self._color, self.ctx.window, "Annotation colour")
        if c.isValid():
            self._color = c
            self._paint_color_button()
            self._apply_style_to_all()

    def _toggle_edit_bar(self, on: bool):
        self.edit_bar.setVisible(on and self.ctx.current_tab() is not None)
        if not on and self.ctx.window.active_tool in self.tool_actions:
            self.ctx.window.set_tool("pan")

    def _on_tab_changed(self, tab):
        self.edit_bar.setVisible(self.act_edit.isChecked() and tab is not None)
        if tab:
            self._apply_style_to_all()

    def _on_tool_changed(self, tool: str):
        for tid, a in self.tool_actions.items():
            a.blockSignals(True)
            a.setChecked(tid == tool)
            a.blockSignals(False)

    def set_tool(self, tool: str):
        win = self.ctx.window
        if tool == "image" and self.ctx.current_tab():
            path, _ = QFileDialog.getOpenFileName(
                win, "Select Signature / Image", "", "Images (*.png *.jpg *.jpeg)")
            if not path:
                return win.set_tool("pan")
            self._style("image", path)
            self.ctx.status_bar.showMessage("Click on the page where the image should go.")
        elif tool == "text":
            self.ctx.status_bar.showMessage("Click on the page where the text should go.")
        win.set_tool(tool)

    # ------------------------------------------------------------ file actions
    def _guard(self, fn, what: str):
        try:
            fn()
            return True
        except Exception as exc:
            QMessageBox.critical(
                self.ctx.window, f"{what} failed",
                f"{exc}\n\nIf the file is open in another program or is read-only, "
                f"close it there or use File & Pages ▸ Save As.")
            return False

    def save(self):
        tab = self._tab()
        if tab and self._guard(tab.save, "Save"):
            self.ctx.status_bar.showMessage(f"Saved {os.path.basename(tab.file_path)}")

    def save_as(self):
        tab = self._tab()
        if not tab:
            return
        out, _ = QFileDialog.getSaveFileName(self.ctx.window, "Save PDF As", tab.file_path, "PDF Files (*.pdf)")
        if out:
            if not out.lower().endswith(".pdf"):
                out += ".pdf"
            if self._guard(lambda: tab.save_as(out), "Save As"):
                self.ctx.tabs.setTabText(self.ctx.tabs.indexOf(tab), os.path.basename(out))
                self.ctx.status_bar.showMessage(f"Saved as {os.path.basename(out)}")

    def save_copy(self):
        tab = self._tab()
        if not tab:
            return
        out, _ = QFileDialog.getSaveFileName(self.ctx.window, "Save a Copy", tab.file_path, "PDF Files (*.pdf)")
        if out and self._guard(lambda: tab.save_copy(out), "Save copy"):
            self.ctx.status_bar.showMessage(f"Saved copy to {os.path.basename(out)}")

    def undo(self):
        tab = self._tab(warn=False)
        if tab and tab.canvas.undo_pending():
            self.ctx.status_bar.showMessage("Undid last edit.")
        else:
            self.ctx.status_bar.showMessage("Nothing to undo (edits already baked into the document can't be undone).")

    def open_pdf_to_edit(self):
        path, _ = QFileDialog.getOpenFileName(self.ctx.window, "Select PDF to Edit", "", "PDF Files (*.pdf)")
        if path:
            self.ctx.open_file(path)
            self.act_edit.setChecked(True)

    def create_blank_pdf(self):
        out, _ = QFileDialog.getSaveFileName(self.ctx.window, "Create New PDF", "Untitled.pdf", "PDF Files (*.pdf)")
        if not out:
            return
        if not out.lower().endswith(".pdf"):
            out += ".pdf"
        doc = pymupdf.open()
        doc.new_page(width=595, height=842)
        doc.save(out)
        doc.close()
        self.ctx.open_file(out)
        self.act_edit.setChecked(True)

    # ------------------------------------------------------------ page operations
    def merge_pdf(self):
        tab = self._tab()
        if not tab:
            return
        other, _ = QFileDialog.getOpenFileName(self.ctx.window, "Select PDF to Append", "", "PDF Files (*.pdf)")
        if not other:
            return
        tab.flush_pending()
        src = pymupdf.open(other)
        n = len(src)
        with tab.doc_lock:
            tab.doc.insert_pdf(src)
        src.close()
        tab.structure_changed()
        self.ctx.status_bar.showMessage(f"Appended {n} page(s) from {os.path.basename(other)} (unsaved).")

    def insert_blank_page(self):
        tab = self._tab()
        if not tab:
            return
        tab.flush_pending()
        idx = tab.canvas.page_index
        r = tab.canvas.page_rect(idx)
        with tab.doc_lock:
            tab.doc.new_page(pno=idx + 1, width=r.width, height=r.height)
        tab.structure_changed(goto_page=idx + 1)

    def rotate_current_page(self):
        tab = self._tab()
        if not tab:
            return
        tab.flush_pending()
        idx = tab.canvas.page_index
        with tab.doc_lock:
            page = tab.doc[idx]
            page.set_rotation((page.rotation + 90) % 360)
        tab.canvas.refresh_page_rects()
        tab.canvas.invalidate_page(idx)
        tab._thumbs_done.discard(idx)
        tab.mark_modified(invalidate_render=False, structural=False)
        tab.canvas.render_page_sync()
        tab._thumb_timer.start()
        self.ctx.status_bar.showMessage(f"Rotated Page {idx + 1} permanently (press Ctrl+S to save).")

    def delete_current_page(self):
        tab = self._tab()
        if not tab:
            return
        if len(tab.canvas._page_rects) <= 1:
            QMessageBox.warning(self.ctx.window, "Cannot Delete", "A PDF must contain at least 1 page.")
            return
        idx = tab.canvas.page_index
        if QMessageBox.question(self.ctx.window, "Delete Page", f"Delete Page {idx + 1}?") != QMessageBox.Yes:
            return
        tab.flush_pending()
        with tab.doc_lock:
            tab.doc.delete_page(idx)
        tab.structure_changed(goto_page=min(idx, len(tab.canvas._page_rects) - 2))


def register(ctx):
    return PdfEditorPlugin(ctx)
