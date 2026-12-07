"""
Page organizer (inspired by the workflow of PDF Arranger, re-implemented natively for PageSmith
with PyMuPDF + Qt; no code is shared with that GPL project).

Pages ▾ menu:  Organize Pages…  /  Split Document…  /  Document Properties…
The Organize dialog works on a lightweight model of page entries and only touches the
document when you press Apply, so you can experiment freely (with Undo / Redo).
"""
import os
import pymupdf
from PySide6.QtCore import Qt, QSize, QTimer
from PySide6.QtGui import QAction, QIcon, QKeySequence, QPixmap, QTransform, QImage
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QListWidget, QListWidgetItem, QPushButton, QLabel,
    QFileDialog, QMessageBox, QMenu, QToolButton, QAbstractItemView, QFormLayout, QLineEdit,
    QDialogButtonBox, QInputDialog
)

THUMB = QSize(120, 160)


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

        self._populate([{"kind": "doc", "n": i, "rot": 0} for i in range(len(self.doc))])
        self._last = self._snapshot()
        self._refresh_buttons()

    # ---------------------------------------------------------------- model <-> list
    def _snapshot(self) -> list[dict]:
        return [dict(self.view.item(i).data(Qt.UserRole)) for i in range(self.view.count())]

    def _populate(self, entries: list[dict]):
        self._gen += 1
        gen = self._gen
        self.view.blockSignals(True)
        self.view.clear()
        for e in entries:
            item = QListWidgetItem("")
            item.setData(Qt.UserRole, e)
            item.setTextAlignment(Qt.AlignCenter)
            item.setFlags(item.flags() | Qt.ItemIsDragEnabled)
            self.view.addItem(item)
        self.view.blockSignals(False)
        self._renumber()

        def fill(start: int):
            if gen != self._gen:
                return
            for i in range(start, min(start + 6, self.view.count())):
                self._paint(self.view.item(i))
            if start + 6 < self.view.count():
                QTimer.singleShot(5, lambda: fill(start + 6))
        QTimer.singleShot(0, lambda: fill(0))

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
            page = self._source_page(e)
            if page is not None:
                z = min(THUMB.width() / page.rect.width, THUMB.height() / page.rect.height)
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
        try:
            tmp = self._build_doc([self.view.item(r).data(Qt.UserRole) for r in rows])
            base = os.path.splitext(os.path.basename(self.tab.file_path))[0]
            for i, r in enumerate(rows):
                tmp[i].get_pixmap(dpi=dpi, alpha=False).save(os.path.join(folder, f"{base}_p{r + 1:03d}.png"))
            tmp.close()
            QMessageBox.information(self, "Export images", f"Wrote {len(rows)} PNG file(s) to\n{folder}")
        except Exception as exc:
            QMessageBox.critical(self, "Export failed", str(exc))

    # ---------------------------------------------------------------- apply
    def result_entries(self) -> list[dict]:
        return self._snapshot()

    def apply_to_document(self):
        """Rewrites the open document in memory: append new/imported pages, select(order), rotate."""
        entries = self.result_entries()
        order, rotations = [], []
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
        md = dict(tab.doc.metadata or {})
        dlg = QDialog(self.ctx.window)
        dlg.setWindowTitle("Document Properties")
        form = QFormLayout(dlg)
        fields = {}
        for key in ("title", "author", "subject", "keywords"):
            fields[key] = QLineEdit(md.get(key) or "")
            fields[key].setMinimumWidth(380)
            form.addRow(key.capitalize(), fields[key])
        form.addRow("Pages", QLabel(str(len(tab.doc))))
        form.addRow("Producer", QLabel(md.get("producer") or "—"))
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        form.addRow(bb)
        if dlg.exec() == QDialog.Accepted:
            md.update({k: f.text() for k, f in fields.items()})
            tab.doc.set_metadata(md)
            tab.mark_modified()
            self.ctx.status_bar.showMessage("Properties updated — press Ctrl+S to save.")


def register(ctx):
    return OrganizerPlugin(ctx)
