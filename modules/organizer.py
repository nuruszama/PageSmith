"""
Page organizer (inspired by the workflow of PDF Arranger, re-implemented natively for PageSmith
with PyMuPDF + Qt; no code is shared with that GPL project).

Pages ▾ menu:  Organize Pages…  /  Split Document…  /  Document Properties…
The Organize dialog works on a lightweight model of page entries and only touches the
document when you press Apply, so you can experiment freely (with Undo / Redo).
"""
import os
import pymupdf
from PySide6.QtCore import Qt, QSize, QTimer, QPoint
from PySide6.QtGui import QAction, QColor, QIcon, QKeySequence, QPixmap, QTransform, QImage
from PySide6.QtWidgets import (
    QApplication, QDialog, QVBoxLayout, QHBoxLayout, QListWidget, QListWidgetItem, QPushButton, QLabel,
    QFileDialog, QMessageBox, QMenu, QToolButton, QAbstractItemView, QFormLayout, QLineEdit,
    QDialogButtonBox, QInputDialog, QProgressDialog
)

THUMB = QSize(120, 160)
MAX_EXPORT_PIXELS = 40_000_000


def _pix_to_qpixmap(pix: pymupdf.Pixmap) -> QPixmap:
    img = QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format_RGB888).copy()
    return QPixmap.fromImage(img)


class OrganizeDialog(QDialog):
    """Entry kinds: ("doc", n) existing page · ("blank", w, h) new page · ("ext", path, n) imported page."""

    def __init__(self, tab, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Organize Pages — {os.path.basename(tab.file_path)}")
        self.resize(980, 680)
        self.tab = tab
        self.doc = tab.doc
        self._ext_docs: dict[str, pymupdf.Document] = {}
        self._undo: list[list[dict]] = []
        self._redo: list[list[dict]] = []
        self._gen = 0

        lay = QVBoxLayout(self)
        hint = QLabel("Drag pages to reorder · Ctrl/Shift-click to select several · changes apply when you press Apply")
        hint.setStyleSheet("color:#9da7b3;")
        lay.addWidget(hint)

        self.view = QListWidget()
        self.view.setViewMode(QListWidget.IconMode)
        self.view.setIconSize(THUMB)
        self.view.setGridSize(QSize(THUMB.width() + 24, THUMB.height() + 40))
        self.view.setResizeMode(QListWidget.Adjust)
        self.view.setMovement(QListWidget.Snap)
        self.view.setDragDropMode(QAbstractItemView.InternalMove)
        self.view.setDefaultDropAction(Qt.MoveAction)
        self.view.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.view.setSpacing(4)
        # Drag & drop reordering changes the model without going through our buttons, so watch it
        self._watch = QTimer(self)
        self._watch.setSingleShot(True)
        self._watch.timeout.connect(self._check_changed)
        for sig in (self.view.model().rowsMoved, self.view.model().rowsInserted, self.view.model().rowsRemoved):
            sig.connect(lambda *_: self._watch.start(0))
        lay.addWidget(self.view, 1)

        bar = QHBoxLayout()
        for label, slot in [
            ("↺ Left", lambda: self._rotate(-90)), ("↻ Right", lambda: self._rotate(90)),
            ("Delete", self._delete), ("Duplicate", self._duplicate),
            ("Blank page", self._blank), ("Reverse", self._reverse),
            ("Import PDF…", self._import),
            ("Extract…", self._extract), ("Export images…", self._export_images),
        ]:
            b = QPushButton(label)
            b.clicked.connect(slot)
            bar.addWidget(b)
        bar.addStretch(1)
        lay.addLayout(bar)

        bottom = QHBoxLayout()
        self.btn_undo = QPushButton("Undo")
        self.btn_undo.clicked.connect(self._do_undo)
        self.btn_redo = QPushButton("Redo")
        self.btn_redo.clicked.connect(self._do_redo)
        self.lbl = QLabel("")
        bottom.addWidget(self.btn_undo)
        bottom.addWidget(self.btn_redo)
        bottom.addWidget(self.lbl)
        bottom.addStretch(1)
        ok = QPushButton("Apply")
        ok.setStyleSheet("background:#e67e22;color:white;font-weight:bold;padding:5px 18px;")
        ok.clicked.connect(self.accept)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        bottom.addWidget(cancel)
        bottom.addWidget(ok)
        lay.addLayout(bottom)

        # Lazy thumbnail rendering for visible rows only
        self._paint_timer = QTimer(self)
        self._paint_timer.setSingleShot(True)
        self._paint_timer.setInterval(25)
        self._paint_timer.timeout.connect(self._paint_visible)
        self.view.verticalScrollBar().valueChanged.connect(lambda _: self._paint_timer.start())

        self._blank_pm = QPixmap(THUMB)
        self._blank_pm.fill(QColor("#2d333b"))
        self._blank_icon = QIcon(self._blank_pm)

        with self.tab.doc_lock:
            n_pages = len(self.doc)
        self._populate([{"kind": "doc", "n": i, "rot": 0} for i in range(n_pages)])
        self._last = self._snapshot()
        self._refresh_buttons()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._paint_timer.start()

    # ---------------------------------------------------------------- model <-> list
    def _snapshot(self) -> list[dict]:
        return [dict(self.view.item(i).data(Qt.UserRole)) for i in range(self.view.count())]

    def _populate(self, entries: list[dict]):
        self._gen += 1
        self.view.blockSignals(True)
        self.view.clear()
        for e in entries:
            item = QListWidgetItem(self._blank_icon, "")
            item.setData(Qt.UserRole, e)
            item.setTextAlignment(Qt.AlignCenter)
            item.setFlags(item.flags() | Qt.ItemIsDragEnabled)
            self.view.addItem(item)
        self.view.blockSignals(False)
        self._renumber()
        self._paint_timer.start()

    def _paint_visible(self):
        total = self.view.count()
        if total == 0:
            return
        vp = self.view.viewport().rect()
        top_row = self.view.indexAt(QPoint(vp.left() + 8, vp.top() + 8)).row()
        bot_row = self.view.indexAt(QPoint(vp.right() - 8, vp.bottom() - 8)).row()
        if top_row < 0:
            top_row = 0
        if bot_row < 0:
            bot_row = min(total - 1, top_row + 30)
        lo, hi = max(0, top_row - 6), min(total - 1, bot_row + 12)
        gen = self._gen
        batch = 0
        for i in range(lo, hi + 1):
            it = self.view.item(i)
            e = it.data(Qt.UserRole)
            if e.get("_pm") is None:
                self._paint(it)
                batch += 1
                if batch >= 8:
                    QTimer.singleShot(5, lambda g=gen: g == self._gen and self._paint_visible())
                    return

    def _source_page(self, e):
        if e["kind"] == "doc":
            return self.doc[e["n"]]
        if e["kind"] == "ext":
            return self._ext_docs[e["path"]][e["n"]]
        return None

    def _paint(self, item: QListWidgetItem):
        e = item.data(Qt.UserRole)
        pm = e.get("_pm")
        if pm is None:
            if e["kind"] == "doc":
                with self.tab.doc_lock:
                    page = self._source_page(e)
                    z = min(THUMB.width() / max(1.0, page.rect.width),
                            THUMB.height() / max(1.0, page.rect.height))
                    pm = _pix_to_qpixmap(page.get_pixmap(matrix=pymupdf.Matrix(z, z), alpha=False))
            else:
                page = self._source_page(e)
                if page is not None:
                    z = min(THUMB.width() / max(1.0, page.rect.width),
                            THUMB.height() / max(1.0, page.rect.height))
                    pm = _pix_to_qpixmap(page.get_pixmap(matrix=pymupdf.Matrix(z, z), alpha=False))
                else:
                    pm = QPixmap(THUMB)
                    pm.fill(Qt.white)
            e["_pm"] = pm
        if e["rot"] % 360:
            pm = pm.transformed(QTransform().rotate(e["rot"] % 360), Qt.SmoothTransformation)
        item.setIcon(QIcon(pm))

    def _renumber(self):
        for i in range(self.view.count()):
            e = self.view.item(i).data(Qt.UserRole)
            tag = {"doc": "", "blank": " (new)", "ext": " (imported)"}[e["kind"]]
            self.view.item(i).setText(f"{i + 1}{tag}")
        self.lbl.setText(f"{self.view.count()} page(s)")

    @staticmethod
    def _sig(entries):
        return [tuple((k, v) for k, v in sorted(e.items()) if k != "_pm") for e in entries]

    def _check_changed(self):
        if self._sig(self._snapshot()) != self._sig(self._last):
            self._commit()

    def _commit(self):
        """Call after every change: records the previous state for Undo."""
        self._undo.append(self._last)
        self._redo.clear()
        self._last = self._snapshot()
        self._renumber()
        self._refresh_buttons()

    def _refresh_buttons(self):
        self.btn_undo.setEnabled(bool(self._undo))
        self.btn_redo.setEnabled(bool(self._redo))

    def _do_undo(self):
        if self._undo:
            self._redo.append(self._snapshot())
            self._last = self._undo.pop()
            self._populate([dict(e) for e in self._last])
            self._refresh_buttons()

    def _do_redo(self):
        if self._redo:
            self._undo.append(self._snapshot())
            self._last = self._redo.pop()
            self._populate([dict(e) for e in self._last])
            self._refresh_buttons()

    # ---------------------------------------------------------------- operations
    def _selected_rows(self) -> list[int]:
        return sorted(self.view.row(i) for i in self.view.selectedItems())

    def _rotate(self, deg: int):
        for r in self._selected_rows():
            it = self.view.item(r)
            e = it.data(Qt.UserRole)
            e["rot"] = (e["rot"] + deg) % 360
            it.setData(Qt.UserRole, e)
            self._paint(it)
        if self._selected_rows():
            self._commit()

    def _delete(self):
        rows = self._selected_rows()
        if not rows:
            return
        if len(rows) >= self.view.count():
            QMessageBox.warning(self, "Delete", "A PDF must keep at least one page.")
            return
        for r in reversed(rows):
            self.view.takeItem(r)
        self._commit()

    def _duplicate(self):
        for r in reversed(self._selected_rows()):
            e = dict(self.view.item(r).data(Qt.UserRole))
            it = QListWidgetItem("")
            it.setData(Qt.UserRole, e)
            self.view.insertItem(r + 1, it)
            self._paint(it)
        if self._selected_rows():
            self._commit()

    def _insert_position(self) -> int:
        rows = self._selected_rows()
        return (rows[-1] + 1) if rows else self.view.count()

    def _blank(self):
        pos = self._insert_position()
        with self.tab.doc_lock:
            ref = self.doc[0].rect
            if self._selected_rows():
                e = self.view.item(self._selected_rows()[-1]).data(Qt.UserRole)
                pg = self._source_page(e)
                if pg is not None:
                    ref = pg.rect
        it = QListWidgetItem("")
        it.setData(Qt.UserRole, {"kind": "blank", "w": ref.width, "h": ref.height, "rot": 0})
        self.view.insertItem(pos, it)
        self._paint(it)
        self._commit()

    def _reverse(self):
        rows = self._selected_rows() or list(range(self.view.count()))
        if len(rows) < 2:
            return
        items = [self.view.takeItem(r) for r in reversed(rows)]   # remove bottom-up
        for r, it in zip(rows, reversed(items)):
            self.view.insertItem(r, it)
        self._commit()

    def _import(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "Import PDF pages", "", "PDF Files (*.pdf)")
        pos = self._insert_position()
        for path in paths:
            try:
                if path not in self._ext_docs:
                    self._ext_docs[path] = pymupdf.open(path)
            except Exception as exc:
                QMessageBox.warning(self, "Import failed", f"{os.path.basename(path)}\n{exc}")
                continue
            for n in range(len(self._ext_docs[path])):
                it = QListWidgetItem("")
                it.setData(Qt.UserRole, {"kind": "ext", "path": path, "n": n, "rot": 0})
                self.view.insertItem(pos, it)
                self._paint(it)
                pos += 1
        if paths:
            self._commit()

    def _build_doc(self, entries: list[dict]) -> pymupdf.Document:
        """Standalone new document containing the given entries (used by Extract)."""
        out = pymupdf.open()
        for e in entries:
            if e["kind"] == "blank":
                out.new_page(width=e["w"], height=e["h"])
            else:
                src = self.doc if e["kind"] == "doc" else self._ext_docs[e["path"]]
                out.insert_pdf(src, from_page=e["n"], to_page=e["n"])
            p = out[-1]
            p.set_rotation((p.rotation + e["rot"]) % 360)
        return out

    def _extract(self):
        rows = self._selected_rows()
        if not rows:
            QMessageBox.information(self, "Extract", "Select the pages to extract first.")
            return
        path, _ = QFileDialog.getSaveFileName(self, "Extract selected pages to…", "Extracted.pdf", "PDF Files (*.pdf)")
        if not path:
            return
        if not path.lower().endswith(".pdf"):
            path += ".pdf"
        try:
            with self.tab.doc_lock:
                out = self._build_doc([self.view.item(r).data(Qt.UserRole) for r in rows])
            out.save(path, garbage=1, deflate=True)
            out.close()
            QMessageBox.information(self, "Extract", f"Saved {len(rows)} page(s) to\n{path}")
        except Exception as exc:
            QMessageBox.critical(self, "Extract failed", str(exc))

    def _export_images(self):
        rows = self._selected_rows() or list(range(self.view.count()))
        folder = QFileDialog.getExistingDirectory(self, "Export pages as PNG images into…")
        if not folder:
            return
        dpi, ok = QInputDialog.getInt(self, "Export images", "Resolution (DPI):", 150, 36, 600)
        if not ok:
            return
        prog = QProgressDialog("Exporting pages…", "Cancel", 0, len(rows), self)
        prog.setWindowTitle("Export images")
        prog.setWindowModality(Qt.WindowModal)
        prog.setMinimumDuration(0)
        try:
            with self.tab.doc_lock:
                tmp = self._build_doc([self.view.item(r).data(Qt.UserRole) for r in rows])
            base = os.path.splitext(os.path.basename(self.tab.file_path))[0]
            exported = 0
            clamped = 0
            for i, r in enumerate(rows):
                if prog.wasCanceled():
                    break
                prog.setValue(i)
                prog.setLabelText(f"Exporting page {i + 1} of {len(rows)}…")
                page = tmp[i]
                z = dpi / 72.0
                px = page.rect.width * page.rect.height * z * z
                if px > MAX_EXPORT_PIXELS:
                    z *= (MAX_EXPORT_PIXELS / px) ** 0.5
                    clamped += 1
                page.get_pixmap(matrix=pymupdf.Matrix(z, z), alpha=False).save(
                    os.path.join(folder, f"{base}_p{r + 1:03d}.png"))
                exported += 1
                QApplication.processEvents()
            prog.setValue(len(rows))
            tmp.close()
            note = f" ({clamped} oversized sheet(s) capped to 40 MP)" if clamped else ""
            QMessageBox.information(self, "Export images", f"Wrote {exported} PNG file(s) to\n{folder}{note}")
        except Exception as exc:
            prog.close()
            QMessageBox.critical(self, "Export failed", str(exc))

    # ---------------------------------------------------------------- apply
    def result_entries(self) -> list[dict]:
        return self._snapshot()

    def apply_to_document(self):
        """Rewrites the open document in memory: append new/imported pages, select(order), rotate."""
        entries = self.result_entries()
        order, rotations = [], []
        with self.tab.doc_lock:
            for e in entries:
                if e["kind"] == "doc":
                    order.append(e["n"])
                elif e["kind"] == "blank":
                    self.doc.new_page(width=e["w"], height=e["h"])
                    order.append(len(self.doc) - 1)
                else:
                    start = len(self.doc)
                    self.doc.insert_pdf(self._ext_docs[e["path"]], from_page=e["n"], to_page=e["n"])
                    order.append(start)
                rotations.append(e["rot"])
            self.doc.select(order)
            for i, rot in enumerate(rotations):
                if rot:
                    p = self.doc[i]
                    p.set_rotation((p.rotation + rot) % 360)

    def done(self, r):
        self._paint_timer.stop()
        for d in self._ext_docs.values():
            d.close()
        super().done(r)


class OrganizerPlugin:
    def __init__(self, ctx):
        self.ctx = ctx
        btn = QToolButton(ctx.window)
        btn.setText("Pages ▾")
        btn.setPopupMode(QToolButton.InstantPopup)
        menu = QMenu(btn)
        act = QAction("Organize Pages…", ctx.window)
        act.setShortcut(QKeySequence("Ctrl+Shift+O"))
        act.triggered.connect(self.organize)
        ctx.window.addAction(act)
        menu.addAction(act)
        a2 = QAction("Split Document…", ctx.window)
        a2.triggered.connect(self.split)
        menu.addAction(a2)
        a3 = QAction("Document Properties…", ctx.window)
        a3.triggered.connect(self.properties)
        menu.addAction(a3)
        btn.setMenu(menu)
        # place before the right-aligned spacer's neighbours: just add to the toolbar
        ctx.toolbar.addWidget(btn)

    def _tab(self):
        tab = self.ctx.current_tab()
        if not tab:
            QMessageBox.information(self.ctx.window, "No PDF Open", "Open a PDF document first.")
        return tab

    def organize(self):
        tab = self._tab()
        if not tab:
            return
        tab.flush_pending()
        dlg = OrganizeDialog(tab, self.ctx.window)
        if dlg.exec() == QDialog.Accepted:
            clean = lambda L: [{k: v for k, v in e.items() if k != "_pm"} for e in L]
            changed = clean(dlg.result_entries()) != [{"kind": "doc", "n": i, "rot": 0} for i in range(len(tab.doc))]
            if not changed:
                return
            dlg.apply_to_document()
            tab.structure_changed(goto_page=min(tab.canvas.page_index, len(tab.doc) - 1))
            self.ctx.status_bar.showMessage("Pages rearranged — press Ctrl+S to save.")

    def split(self):
        tab = self._tab()
        if not tab:
            return
        tab.flush_pending()
        total = len(tab.doc)
        n, ok = QInputDialog.getInt(self.ctx.window, "Split Document",
                                    f"Pages per part (document has {total} pages):", min(10, total), 1, max(1, total))
        if not ok:
            return
        folder = QFileDialog.getExistingDirectory(self.ctx.window, "Save the parts into…",
                                                  os.path.dirname(tab.file_path))
        if not folder:
            return
        base = os.path.splitext(os.path.basename(tab.file_path))[0]
        try:
            parts = 0
            with tab.doc_lock:
                for start in range(0, total, n):
                    out = pymupdf.open()
                    out.insert_pdf(tab.doc, from_page=start, to_page=min(start + n, total) - 1)
                    parts += 1
                    out.save(os.path.join(folder, f"{base}_part{parts:02d}.pdf"), garbage=1, deflate=True)
                    out.close()
            self.ctx.status_bar.showMessage(f"Split into {parts} file(s) in {folder}")
        except Exception as exc:
            QMessageBox.critical(self.ctx.window, "Split failed", str(exc))

    def properties(self):
        tab = self._tab()
        if not tab:
            return
        with tab.doc_lock:
            md = dict(tab.doc.metadata or {})
            page_count = len(tab.doc)
        dlg = QDialog(self.ctx.window)
        dlg.setWindowTitle("Document Properties")
        form = QFormLayout(dlg)
        fields = {}
        for key in ("title", "author", "subject", "keywords"):
            fields[key] = QLineEdit(md.get(key) or "")
            fields[key].setMinimumWidth(380)
            form.addRow(key.capitalize(), fields[key])
        form.addRow("Pages", QLabel(str(page_count)))
        form.addRow("Producer", QLabel(md.get("producer") or "—"))
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        form.addRow(bb)
        if dlg.exec() == QDialog.Accepted:
            md.update({k: f.text() for k, f in fields.items()})
            with tab.doc_lock:
                tab.doc.set_metadata(md)
            tab.mark_modified(invalidate_render=False, structural=False)
            self.ctx.status_bar.showMessage("Properties updated — press Ctrl+S to save.")


def register(ctx):
    return OrganizerPlugin(ctx)
