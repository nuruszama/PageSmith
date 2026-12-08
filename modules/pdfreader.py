import os
import tempfile
import time

import pymupdf
from PySide6.QtCore import Qt, QPointF, QRectF, QSize, QTimer, QThread, Signal
from PySide6.QtGui import (
    QImage, QPixmap, QPainter, QPainterPath, QPen, QColor, QBrush, QIcon, QFont,
    QGuiApplication, QKeySequence, QShortcut
)
from PySide6.QtWidgets import (
    QWidget, QHBoxLayout, QSplitter, QListWidget, QListWidgetItem, QTreeWidget,
    QTreeWidgetItem, QTabWidget, QGraphicsView, QGraphicsScene, QGraphicsPixmapItem,
    QGraphicsRectItem, QGraphicsPathItem, QGraphicsSimpleTextItem, QInputDialog, QMenu
)

from modules.annotations import apply_edits
from modules.selection import (
    TextExtractWorker, extract_page_text, words_to_text, dist2_to_rect,
    render_region, embedded_image
)

MAX_BASE_PIXELS = 24_000_000      # cap for the full-page backing image (huge A0/A1 sheets)
DRAW_TOOLS = ("text", "highlight", "rect", "line", "arrow", "ink", "image", "erase")


def _qimage(pix: pymupdf.Pixmap) -> QImage:
    return QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format_RGB888).copy()


class TileRenderWorker(QThread):
    """Renders ONLY the visible rectangle at the full target zoom, off the UI thread."""
    tile_ready = Signal(int, int, float, object, QImage)   # token, page, zoom, clip, image

    def __init__(self, path, page_index, zoom, rotation, clip, token):
        super().__init__()
        self.path, self.page_index, self.zoom = path, page_index, zoom
        self.rotation, self.clip, self.token = rotation, clip, token

    def run(self):
        try:
            doc = pymupdf.open(self.path)
            try:
                if 0 <= self.page_index < len(doc):
                    page = doc[self.page_index]
                    page.set_rotation(self.rotation)
                    pix = page.get_pixmap(matrix=pymupdf.Matrix(self.zoom, self.zoom),
                                          clip=self.clip, alpha=False)
                    self.tile_ready.emit(self.token, self.page_index, self.zoom, self.clip, _qimage(pix))
            finally:
                doc.close()
        except Exception:
            pass


class PdfReaderCanvas(QGraphicsView):
    zoom_changed = Signal(float)
    pending_changed = Signal()        # unsaved overlay edits added / removed
    doc_changed = Signal()            # an existing annotation was deleted in the document
    page_step_requested = Signal(int)
    message = Signal(str)

    def __init__(self, file_path: str, doc: pymupdf.Document, page_index: int = 0):
        super().__init__()
        self.file_path = file_path        # file used by the tile worker (may be a temp view copy)
        self.doc = doc
        self.page_index = page_index
        self.target_zoom = 1.5
        self.base_zoom = 1.5
        self.search_rects: list[pymupdf.Rect] = []

        self.tool = "pan"
        self.style = {"color": (0.85, 0.1, 0.1), "size": 14, "width": 2.0, "image": ""}
        self.pending: list[dict] = []

        self._token = 0
        self._workers: set[TileRenderWorker] = set()
        self._press: QPointF | None = None
        self._ink: list[QPointF] = []
        self._preview = None
        self._last_page_flip = 0.0

        # text / image selection state
        self._text: dict | None = None        # {"words": [...], "images": [...]} for the current page
        self._text_token = 0
        self.sel_words: list[tuple] = []
        self.sel_images: list[dict] = []
        self._sel_items: list = []
        self._sel_mode: str | None = None     # None | "pending" | "flow"
        self._sel_anchor = 0
        self._sel_press = QPointF()
        self._midpan: QPointF | None = None
        self._closed = False

        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)
        QShortcut(QKeySequence.Copy, self, activated=self.copy_selection,
                  context=Qt.WidgetWithChildrenShortcut)
        QShortcut(QKeySequence.SelectAll, self, activated=self.select_all_text,
                  context=Qt.WidgetWithChildrenShortcut)

        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self.setFrameShape(QGraphicsView.NoFrame)
        self.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        self.setDragMode(QGraphicsView.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.AnchorViewCenter)
        self.setBackgroundBrush(QBrush(QColor("#181b20")))

        self.base_pixmap_item: QGraphicsPixmapItem | None = None
        self.hd_tile_item: QGraphicsPixmapItem | None = None
        self._search_items: list = []

        self._sharpen_timer = QTimer(self)
        self._sharpen_timer.setSingleShot(True)
        self._sharpen_timer.setInterval(150)
        self._sharpen_timer.timeout.connect(self.request_hd_viewport_tile)
        self.horizontalScrollBar().valueChanged.connect(self._on_viewport_moved)
        self.verticalScrollBar().valueChanged.connect(self._on_viewport_moved)

        self.render_page_sync()

    # ------------------------------------------------------------------ rendering
    def _on_viewport_moved(self):
        if self.target_zoom > self.base_zoom * 1.05:
            self._sharpen_timer.start()

    def render_page_sync(self, keep_view: bool = False):
        if len(self.doc) == 0:
            return
        self.page_index = max(0, min(self.page_index, len(self.doc) - 1))
        self._token += 1
        self.resetTransform()
        self._scene.clear()
        self.base_pixmap_item = self.hd_tile_item = self._preview = None
        self._search_items = []
        self._sel_items = []
        self.sel_words, self.sel_images, self._sel_mode = [], [], None
        self._text = None
        self._text_token += 1

        page = self.doc[self.page_index]
        r = page.rect
        self.base_zoom = max(0.25, min(2.0, (MAX_BASE_PIXELS / max(1.0, r.width * r.height)) ** 0.5))
        pix = page.get_pixmap(matrix=pymupdf.Matrix(self.base_zoom, self.base_zoom), alpha=False)
        qpix = QPixmap.fromImage(_qimage(pix))

        self.base_pixmap_item = QGraphicsPixmapItem(qpix)
        self.base_pixmap_item.setZValue(0)
        self._scene.addItem(self.base_pixmap_item)
        self._scene.setSceneRect(0, 0, qpix.width(), qpix.height())

        ratio = self.target_zoom / self.base_zoom
        self.scale(ratio, ratio)
        self._redraw_overlays()
        self.zoom_changed.emit(self.target_zoom)
        self._sharpen_timer.start()
        QTimer.singleShot(150, lambda t=self._text_token: self._start_text_extract(t))

    def set_zoom_smooth(self, new_zoom: float):
        new_zoom = max(0.05, min(12.0, new_zoom))
        if abs(new_zoom - self.target_zoom) < 1e-4:
            return
        factor = new_zoom / self.target_zoom
        self.target_zoom = new_zoom
        self.scale(factor, factor)
        self.zoom_changed.emit(self.target_zoom)
        self._sharpen_timer.start()

    def request_hd_viewport_tile(self):
        if len(self.doc) == 0 or not self.base_pixmap_item:
            return
        visible = self.mapToScene(self.viewport().rect()).boundingRect()
        inv = 1.0 / self.base_zoom
        page = self.doc[self.page_index]
        pr = page.rect
        px, py = visible.width() * inv * 0.15, visible.height() * inv * 0.15
        clip = pymupdf.Rect(
            max(pr.x0, visible.left() * inv - px), max(pr.y0, visible.top() * inv - py),
            min(pr.x1, visible.right() * inv + px), min(pr.y1, visible.bottom() * inv + py),
        )
        if clip.is_empty or clip.width < 2 or clip.height < 2:
            return
        self._token += 1          # older in-flight tiles become stale and are ignored
        w = TileRenderWorker(self.file_path, self.page_index, self.target_zoom,
                             page.rotation, clip, self._token)
        w.tile_ready.connect(self._on_hd_tile_ready)
        w.finished.connect(lambda w=w: (self._workers.discard(w), w.deleteLater()))
        self._workers.add(w)
        w.start()

    def _on_hd_tile_ready(self, token, page_idx, rendered_z, clip, img):
        if token != self._token or page_idx != self.page_index or not self.base_pixmap_item:
            return
        if self.hd_tile_item:
            self._scene.removeItem(self.hd_tile_item)
        item = QGraphicsPixmapItem(QPixmap.fromImage(img))
        item.setZValue(1)
        item.setPos(clip.x0 * self.base_zoom, clip.y0 * self.base_zoom)
        item.setScale(self.base_zoom / rendered_z)
        self._scene.addItem(item)
        self.hd_tile_item = item

    def shutdown(self):
        self._closed = True
        self._sharpen_timer.stop()
        for w in list(self._workers):
            w.wait(3000)

    # ------------------------------------------------------------------ overlays
    def _redraw_overlays(self):
        for it in self._search_items:
            if it.scene():
                self._scene.removeItem(it)
        self._search_items = []
        bz = self.base_zoom
        for r in self.search_rects:
            hl = QGraphicsRectItem(QRectF(r.x0 * bz, r.y0 * bz, r.width * bz, r.height * bz))
            hl.setPen(QPen(QColor(255, 165, 0), 2))
            hl.setBrush(QBrush(QColor(255, 230, 0, 100)))
            hl.setZValue(10)
            self._scene.addItem(hl)
            self._search_items.append(hl)
        for ed in self.pending:
            if ed["page"] == self.page_index:
                self._add_edit_item(ed)

    def _add_edit_item(self, ed: dict):
        bz = self.base_zoom
        col = QColor.fromRgbF(*ed["color"])
        P = [QPointF(x * bz, y * bz) for x, y in ed["pts"]]
        pen = QPen(col, ed.get("width", 2) * bz, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        kind = ed["kind"]
        if kind == "text":
            item = QGraphicsSimpleTextItem(ed["text"])
            f = QFont("Helvetica")
            f.setPixelSize(max(4, int(ed["size"] * bz)))
            item.setFont(f)
            item.setBrush(col)
            item.setPos(P[0] + QPointF(2 * bz, 2 * bz))
        elif kind == "highlight":
            path = QPainterPath()
            for x0, y0, x1, y1 in ed["rects"]:
                path.addRect(QRectF(x0 * bz, y0 * bz, (x1 - x0) * bz, (y1 - y0) * bz))
            item = QGraphicsPathItem(path)
            item.setPen(Qt.NoPen)
            item.setBrush(QColor(255, 235, 0, 110))
        elif kind in ("area_highlight", "rect", "image"):
            r = QRectF(P[0], P[1]).normalized()
            if kind == "image":
                item = QGraphicsPixmapItem(QPixmap(ed["image_path"]).scaled(
                    int(r.width()), int(r.height()), Qt.KeepAspectRatio, Qt.SmoothTransformation))
                item.setPos(r.topLeft())
            else:
                item = QGraphicsRectItem(r)
                if kind == "area_highlight":
                    item.setPen(Qt.NoPen)
                    item.setBrush(QColor(255, 235, 0, 90))
                else:
                    item.setPen(pen)
        elif kind in ("line", "arrow"):
            path = QPainterPath(P[0])
            path.lineTo(P[1])
            if kind == "arrow":
                d = P[0] - P[1]
                n = (d.x() ** 2 + d.y() ** 2) ** 0.5 or 1.0
                ux, uy = d.x() / n, d.y() / n
                head = max(8 * bz, ed["width"] * 4 * bz)
                for sgn in (1, -1):
                    path.moveTo(P[1])
                    path.lineTo(P[1] + QPointF((ux * 0.866 - sgn * uy * 0.5) * head,
                                               (uy * 0.866 + sgn * ux * 0.5) * head))
            item = QGraphicsPathItem(path)
            item.setPen(pen)
        elif kind == "ink":
            path = QPainterPath(P[0])
            for p in P[1:]:
                path.lineTo(p)
            item = QGraphicsPathItem(path)
            item.setPen(pen)
        else:
            return
        item.setZValue(20)
        self._scene.addItem(item)
        ed["_item"] = item

    def add_edit(self, ed: dict):
        self.pending.append(ed)
        self._add_edit_item(ed)
        self.pending_changed.emit()

    def undo_pending(self) -> bool:
        if not self.pending:
            return False
        ed = self.pending.pop()
        it = ed.get("_item")
        if it is not None and it.scene():
            self._scene.removeItem(it)
        if ed["page"] != self.page_index:
            self.page_index = ed["page"]
            self.render_page_sync()
        self.pending_changed.emit()
        return True

    def clear_pending(self):
        self.pending.clear()
        self.pending_changed.emit()

    # ------------------------------------------------------------------ tools
    def set_tool(self, tool: str):
        self.tool = tool
        self._sel_mode = None
        self._press = None
        if tool == "pan":
            self.setDragMode(QGraphicsView.ScrollHandDrag)
            self.viewport().setCursor(Qt.OpenHandCursor)
        else:
            self.setDragMode(QGraphicsView.NoDrag)
            self.viewport().setCursor(Qt.IBeamCursor if tool == "select" else Qt.CrossCursor)
            if tool not in ("select",):
                self.clear_selection()

    def _to_page(self, scene_pt: QPointF) -> tuple[float, float]:
        r = self.doc[self.page_index].rect
        x = min(max(scene_pt.x() / self.base_zoom, r.x0), r.x1)
        y = min(max(scene_pt.y() / self.base_zoom, r.y0), r.y1)
        return (x, y)

    def _edit(self, kind, pts, **extra) -> dict:
        ed = {"kind": kind, "page": self.page_index, "pts": pts,
              "color": tuple(self.style["color"]), "size": self.style["size"],
              "width": self.style["width"]}
        ed.update(extra)
        return ed

    # ------------------------------------------------------------------ text / image selection
    def _start_text_extract(self, token: int):
        if self._closed or self.doc.is_closed or token != self._text_token \
                or self._text is not None or len(self.doc) == 0:
            return
        rot = self.doc[self.page_index].rotation
        w = TextExtractWorker(self.file_path, self.page_index, rot, token)
        w.ready.connect(self._on_text_ready)
        w.finished.connect(lambda w=w: (self._workers.discard(w), w.deleteLater()))
        self._workers.add(w)
        w.start()

    def _on_text_ready(self, token: int, page_idx: int, result: dict):
        if token == self._text_token and page_idx == self.page_index and self._text is None:
            self._text = result

    def _ensure_text(self) -> dict:
        """Text layer of the current page (computes synchronously if the background read isn't done)."""
        if self._text is None:
            self._text = extract_page_text(self.doc[self.page_index])
        return self._text

    def _page_pt(self, scene_pt: QPointF) -> tuple[float, float]:
        return scene_pt.x() / self.base_zoom, scene_pt.y() / self.base_zoom

    def _word_at(self, scene_pt: QPointF) -> int | None:
        if self._text is None:
            return None
        x, y = self._page_pt(scene_pt)
        for i, w in enumerate(self._text["words"]):
            if w[0] <= x <= w[2] and w[1] <= y <= w[3]:
                return i
        return None

    def _nearest_word(self, scene_pt: QPointF) -> int | None:
        words = self._ensure_text()["words"]
        if not words:
            return None
        x, y = self._page_pt(scene_pt)
        return min(range(len(words)), key=lambda i: dist2_to_rect(x, y, words[i]))

    def _set_selection(self, words=None, images=None):
        self.sel_words = words or []
        self.sel_images = images or []
        self._draw_selection()

    def _set_flow_selection(self, a: int, b: int):
        lo, hi = min(a, b), max(a, b)
        self._set_selection(words=self._text["words"][lo:hi + 1])

    def clear_selection(self):
        if self.sel_words or self.sel_images:
            self._set_selection()

    def _draw_selection(self):
        for it in self._sel_items:
            if it.scene():
                self._scene.removeItem(it)
        self._sel_items = []
        bz = self.base_zoom
        if self.sel_words:
            path = QPainterPath()
            for w in self.sel_words:
                path.addRect(QRectF(w[0] * bz, w[1] * bz, (w[2] - w[0]) * bz, (w[3] - w[1]) * bz))
            item = QGraphicsPathItem(path)
            item.setPen(Qt.NoPen)
            item.setBrush(QColor(60, 140, 255, 95))
            item.setZValue(15)
            self._scene.addItem(item)
            self._sel_items.append(item)
        for im in self.sel_images:
            x0, y0, x1, y1 = im["bbox"]
            item = QGraphicsRectItem(QRectF(x0 * bz, y0 * bz, (x1 - x0) * bz, (y1 - y0) * bz))
            item.setPen(QPen(QColor(60, 140, 255), 2, Qt.DashLine))
            item.setBrush(QColor(60, 140, 255, 40))
            item.setZValue(15)
            self._scene.addItem(item)
            self._sel_items.append(item)

    def select_all_text(self):
        if self.tool not in ("pan", "select"):
            return
        words = self._ensure_text()["words"]
        if not words:
            self.message.emit("This page has no selectable text (it may be a scanned image).")
            return
        self._set_selection(words=list(words))
        self.message.emit(f"Selected {len(words)} words — press Ctrl+C to copy.")

    def copy_selection(self):
        cb = QGuiApplication.clipboard()
        if self.sel_words:
            text = words_to_text(self.sel_words)
            cb.setText(text)
            self.message.emit(f"Copied {len(self.sel_words)} word(s) to the clipboard.")
        elif self.sel_images:
            page = self.doc[self.page_index]
            im = self.sel_images[0]
            img = embedded_image(self.doc, page, im["xref"], im["bbox"])
            cb.setImage(img)
            self.message.emit(f"Copied image ({img.width()}×{img.height()} px) to the clipboard.")
        else:
            self.message.emit("Nothing selected. Drag over text (or use the Select tool for images).")

    def copy_region_image(self, rect: pymupdf.Rect, dpi: int = 300):
        img = render_region(self.doc[self.page_index], rect, dpi)
        QGuiApplication.clipboard().setImage(img)
        self.message.emit(f"Copied region as image ({img.width()}×{img.height()} px) to the clipboard.")

    def _images_at(self, a, b) -> list[dict]:
        r = pymupdf.Rect(a, b).normalize()
        if r.width < 3 and r.height < 3:               # click: topmost image under the point
            hit = [im for im in self._ensure_text()["images"]
                   if im["bbox"][0] <= a[0] <= im["bbox"][2] and im["bbox"][1] <= a[1] <= im["bbox"][3]]
            return hit[-1:]
        return [im for im in self._ensure_text()["images"] if r.intersects(pymupdf.Rect(im["bbox"]))]

    def contextMenuEvent(self, e):
        if self.tool not in ("pan", "select"):
            return
        menu = QMenu(self)
        a_copy = menu.addAction("Copy")
        a_copy.setEnabled(bool(self.sel_words or self.sel_images))
        a_all = menu.addAction("Select All Text on Page")
        a_page = menu.addAction("Copy Page as Image")
        a_none = menu.addAction("Deselect")
        chosen = menu.exec(e.globalPos())
        if chosen is a_copy:
            self.copy_selection()
        elif chosen is a_all:
            self.select_all_text()
        elif chosen is a_page:
            self.copy_region_image(self.doc[self.page_index].rect, 200)
        elif chosen is a_none:
            self.clear_selection()

    # ------------------------------------------------------------------ mouse
    def mousePressEvent(self, e):
        self.setFocus()
        if e.button() == Qt.MiddleButton:                    # middle-drag pans in every tool
            self._midpan = e.position()
            self.viewport().setCursor(Qt.ClosedHandCursor)
            e.accept()
            return
        if e.button() != Qt.LeftButton:
            return super().mousePressEvent(e)
        pos = self.mapToScene(e.position().toPoint())
        if self.tool == "pan":
            if self._word_at(pos) is not None:               # drag on text = select it; elsewhere = pan
                self._sel_mode, self._sel_anchor, self._sel_press = "pending", self._word_at(pos), pos
                e.accept()
                return
            self.clear_selection()
            return super().mousePressEvent(e)
        self._press = pos
        self._ink = [pos]
        if self.tool == "select":
            self.clear_selection()
            self._ensure_text()
        e.accept()

    def mouseDoubleClickEvent(self, e):
        if e.button() == Qt.LeftButton and self.tool in ("pan", "select"):
            pos = self.mapToScene(e.position().toPoint())
            if self.tool == "select":
                self._ensure_text()
            idx = self._word_at(pos)
            if idx is not None:
                self._sel_mode = None
                self._press = None
                self._set_selection(words=[self._text["words"][idx]])
                e.accept()
                return
        super().mouseDoubleClickEvent(e)

    def mouseMoveEvent(self, e):
        if self._midpan is not None:
            d = e.position() - self._midpan
            self._midpan = e.position()
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() - int(d.x()))
            self.verticalScrollBar().setValue(self.verticalScrollBar().value() - int(d.y()))
            e.accept()
            return
        if self._sel_mode in ("pending", "flow"):
            cur = self.mapToScene(e.position().toPoint())
            if self._sel_mode == "pending":
                if abs(cur.x() - self._sel_press.x()) + abs(cur.y() - self._sel_press.y()) < 4:
                    return
                self._sel_mode = "flow"
            idx = self._nearest_word(cur)
            if idx is not None:
                self._set_flow_selection(self._sel_anchor, idx)
            e.accept()
            return
        if self.tool == "pan" or self._press is None:
            if self.tool == "pan" and not (e.buttons() & Qt.LeftButton) and self._text is not None \
                    and len(self._text["words"]) < 30000:
                over = self._word_at(self.mapToScene(e.position().toPoint())) is not None
                self.viewport().setCursor(Qt.IBeamCursor if over else Qt.OpenHandCursor)
            return super().mouseMoveEvent(e)
        cur = self.mapToScene(e.position().toPoint())
        if self.tool == "ink":
            self._ink.append(cur)
        if self.tool in ("highlight", "rect", "line", "arrow", "ink", "select", "snapshot"):
            self._update_preview(cur)
        e.accept()

    def _update_preview(self, cur: QPointF):
        if self._preview is not None:
            self._scene.removeItem(self._preview)
            self._preview = None
        bz = self.base_zoom
        pen = QPen(QColor.fromRgbF(*self.style["color"]), self.style["width"] * bz)
        if self.tool in ("highlight", "rect", "select", "snapshot"):
            item = QGraphicsRectItem(QRectF(self._press, cur).normalized())
            if self.tool == "highlight":
                item.setPen(QPen(QColor(230, 160, 0), 1, Qt.DashLine))
                item.setBrush(QColor(255, 235, 0, 70))
            elif self.tool in ("select", "snapshot"):
                item.setPen(QPen(QColor(60, 140, 255), 1, Qt.DashLine))
                item.setBrush(QColor(60, 140, 255, 40))
            else:
                item.setPen(pen)
        else:
            path = QPainterPath(self._ink[0] if self.tool == "ink" else self._press)
            if self.tool == "ink":
                for p in self._ink[1:]:
                    path.lineTo(p)
            else:
                path.lineTo(cur)
            item = QGraphicsPathItem(path)
            item.setPen(pen)
        item.setZValue(30)
        self._scene.addItem(item)
        self._preview = item

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.MiddleButton and self._midpan is not None:
            self._midpan = None
            self.set_tool(self.tool)                         # restore the tool's cursor
            e.accept()
            return
        if self._sel_mode is not None:
            was_flow = self._sel_mode == "flow"
            self._sel_mode = None
            if was_flow and self.sel_words:
                cb = QGuiApplication.clipboard()
                if cb.supportsSelection():                   # X11/Wayland middle-click paste
                    cb.setText(words_to_text(self.sel_words), cb.Mode.Selection)
                self.message.emit(f"{len(self.sel_words)} word(s) selected — Ctrl+C to copy.")
            e.accept()
            return
        if self.tool == "pan" or self._press is None:
            return super().mouseReleaseEvent(e)
        start, end = self._press, self.mapToScene(e.position().toPoint())
        self._press = None
        if self._preview is not None:
            self._scene.removeItem(self._preview)
            self._preview = None
        e.accept()
        a, b = self._to_page(start), self._to_page(end)
        moved = abs(b[0] - a[0]) + abs(b[1] - a[1]) > 3

        t = self.tool
        if t == "select":
            self._finish_marquee(a, b, moved)
        elif t == "snapshot":
            if moved:
                self.copy_region_image(pymupdf.Rect(a, b).normalize())
        elif t == "text":
            self._place_text(a)
        elif t == "image":
            self._place_image(a)
        elif t == "erase":
            self._erase_at(a)
        elif t == "highlight" and moved:
            self._make_highlight(a, b)
        elif t in ("rect", "line", "arrow") and moved:
            self.add_edit(self._edit(t, [a, b]))
        elif t == "ink" and len(self._ink) > 1:
            self.add_edit(self._edit("ink", [self._to_page(p) for p in self._ink]))
        self._ink = []

    def _finish_marquee(self, a, b, moved: bool):
        words = self._ensure_text()["words"]
        if moved:
            r = pymupdf.Rect(a, b).normalize()
            picked = [w for w in words
                      if r.x0 <= (w[0] + w[2]) / 2 <= r.x1 and r.y0 <= (w[1] + w[3]) / 2 <= r.y1]
            if picked:
                self._set_selection(words=picked)
                self.message.emit(f"{len(picked)} word(s) selected — Ctrl+C to copy.")
                return
        imgs = self._images_at(a, b)
        if imgs:
            self._set_selection(images=imgs)
            self.message.emit("Image selected — Ctrl+C to copy it.")
        else:
            self.clear_selection()
            self.message.emit("Nothing selectable there. Use the Snapshot tool to copy any area as an image.")

    def _place_text(self, pt):
        text, ok = QInputDialog.getMultiLineText(self, "Add Text", "Text to place at this spot:")
        if ok and text.strip():
            self.add_edit(self._edit("text", [pt], text=text.rstrip()))

    def _place_image(self, pt):
        path = self.style.get("image")
        if not path or not os.path.isfile(path):
            self.message.emit("Pick an image first (toolbar: Sign/Image).")
            return
        img = QImage(path)
        if img.isNull():
            return
        w = 160.0
        h = w * img.height() / max(1, img.width())
        self.add_edit(self._edit("image", [pt, (pt[0] + w, pt[1] + h)], image_path=path))

    def _make_highlight(self, a, b):
        drag = pymupdf.Rect(a, b)
        drag.normalize()
        page = self.doc[self.page_index]
        rot = page.rotation_matrix
        rects = []
        for w in page.get_text("words"):
            wr = pymupdf.Rect(w[:4]) * rot          # text coords -> displayed coords
            wr.normalize()
            c = pymupdf.Point((wr.x0 + wr.x1) / 2, (wr.y0 + wr.y1) / 2)
            if drag.contains(c):
                rects.append(tuple(wr))
        if rects:
            self.add_edit(self._edit("highlight", [a], rects=rects))
        else:
            self.message.emit("No selectable text there — highlighted the area instead.")
            self.add_edit(self._edit("area_highlight", [a, b]))

    def _erase_at(self, pt):
        pos = QPointF(pt[0] * self.base_zoom, pt[1] * self.base_zoom)
        for ed in reversed(self.pending):
            it = ed.get("_item")
            if ed["page"] == self.page_index and it is not None and \
                    it.sceneBoundingRect().adjusted(-6, -6, 6, 6).contains(pos):
                self.pending.remove(ed)
                self._scene.removeItem(it)
                self.pending_changed.emit()
                return
        page = self.doc[self.page_index]
        p = pymupdf.Point(*pt) * page.derotation_matrix
        for annot in page.annots() or []:
            if annot.rect.contains(p):
                page.delete_annot(annot)
                self.doc_changed.emit()
                self.render_page_sync()
                return
        self.message.emit("Nothing to erase here.")

    # ------------------------------------------------------------------ view helpers
    def fit_width(self):
        if self.base_pixmap_item:
            w = self.doc[self.page_index].rect.width
            if w > 0:
                self.set_zoom_smooth(max(200, self.viewport().width() - 30) / w)

    def fit_page(self):
        if self.base_pixmap_item:
            r = self.doc[self.page_index].rect
            if r.width > 0 and r.height > 0:
                self.set_zoom_smooth(min(max(200, self.viewport().width() - 30) / r.width,
                                         max(200, self.viewport().height() - 30) / r.height))

    def wheelEvent(self, event):
        if event.modifiers() & Qt.ControlModifier:
            angle = event.angleDelta().y()
            if angle:
                self.set_zoom_smooth(self.target_zoom * 1.0015 ** angle)
            event.accept()
            return
        # Wheel past the top/bottom edge flips to the previous/next page
        bar = self.verticalScrollBar()
        d = event.angleDelta().y()
        now = time.monotonic()
        if d < 0 and bar.value() >= bar.maximum() and now - self._last_page_flip > 0.3:
            self._last_page_flip = now
            self.page_step_requested.emit(1)
            event.accept()
            return
        if d > 0 and bar.value() <= bar.minimum() and now - self._last_page_flip > 0.3:
            self._last_page_flip = now
            self.page_step_requested.emit(-1)
            event.accept()
            return
        super().wheelEvent(event)


class DocumentTab(QWidget):
    """One PDF: sidebar (thumbnails / bookmarks) + canvas, plus save / dirty tracking."""
    modified_changed = Signal()

    def __init__(self, file_path: str):
        super().__init__()
        self.file_path = file_path
        self.doc = pymupdf.open(file_path)
        self.modified = False
        self._view_copy: str | None = None
        self._thumb_gen = 0

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.splitter = QSplitter(Qt.Horizontal)
        self.splitter.setHandleWidth(1)

        self.nav_tabs = QTabWidget()
        self.nav_tabs.setMaximumWidth(185)
        self.nav_tabs.setMinimumWidth(140)
        self.nav_tabs.setDocumentMode(True)

        self.thumb_list = QListWidget()
        self.thumb_list.setViewMode(QListWidget.IconMode)
        self.thumb_list.setFlow(QListWidget.TopToBottom)
        self.thumb_list.setWrapping(False)
        self.thumb_list.setResizeMode(QListWidget.Adjust)
        self.thumb_list.setIconSize(QSize(110, 145))
        self.thumb_list.setSpacing(6)
        self.thumb_list.currentRowChanged.connect(self.go_to_page)
        self.nav_tabs.addTab(self.thumb_list, "Pages")

        self.toc_tree = QTreeWidget()
        self.toc_tree.setHeaderHidden(True)
        self.toc_tree.itemClicked.connect(self._on_toc_clicked)
        self.nav_tabs.addTab(self.toc_tree, "Bookmarks")

        self.canvas = PdfReaderCanvas(file_path, self.doc, 0)
        self.canvas.pending_changed.connect(self.modified_changed)
        self.canvas.doc_changed.connect(self.mark_modified)
        self.canvas.page_step_requested.connect(self._step_from_wheel)

        self.splitter.addWidget(self.nav_tabs)
        self.splitter.addWidget(self.canvas)
        self.splitter.setStretchFactor(1, 1)
        layout.addWidget(self.splitter)

        self.populate_thumbnails()
        self.populate_toc()

    # ---------------------------------------------------------------- state
    @property
    def has_unsaved(self) -> bool:
        return self.modified or bool(self.canvas.pending)

    def mark_modified(self):
        """Document changed in memory: refresh the render copy so HD tiles show the change."""
        self.modified = True
        self._sync_view_copy()
        self.modified_changed.emit()

    def flush_pending(self):
        """Bake overlay edits into the in-memory document (not yet written to disk)."""
        if not self.canvas.pending:
            return
        apply_edits(self.doc, self.canvas.pending)
        self.canvas.pending.clear()
        self.mark_modified()
        self.canvas.render_page_sync()

    def _sync_view_copy(self):
        fd, path = tempfile.mkstemp(prefix="pagesmith_view_", suffix=".pdf")
        os.close(fd)
        self.doc.save(path, garbage=0, deflate=False)
        old = self._view_copy
        self._view_copy = path
        self.canvas.file_path = path
        self._remove(old)

    @staticmethod
    def _remove(path):
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass

    def _reopen(self, path: str):
        page, zoom = self.canvas.page_index, self.canvas.target_zoom
        self.canvas.shutdown()
        self.doc.close()
        self.file_path = path
        self.doc = pymupdf.open(path)
        self.canvas.doc = self.doc
        self.canvas.file_path = path
        self.canvas.page_index = page
        self.canvas.target_zoom = zoom
        self._remove(self._view_copy)
        self._view_copy = None
        self.modified = False
        self.canvas.render_page_sync()
        self.populate_thumbnails()
        self.populate_toc()
        self.modified_changed.emit()

    def save(self):
        """Ctrl+S: write to a temp file next to the PDF, then swap it in (never leaves a half-written file)."""
        self.flush_pending()
        if not self.modified:
            return
        tmp = self.file_path + ".saving.pdf"
        try:
            self.doc.save(tmp, garbage=1, deflate=True)
            self.canvas.shutdown()          # background tile readers must release the file (Windows)
            self.doc.close()
            os.replace(tmp, self.file_path)
        except Exception:
            self._remove(tmp)
            if self.doc.is_closed:          # failed after closing: get the document back
                self.doc = pymupdf.open(self.file_path)
                self.canvas.doc = self.doc
            raise
        self.doc = pymupdf.open(self.file_path)   # _reopen() swaps this in and refreshes the views
        self._reopen(self.file_path)

    def save_as(self, out_path: str):
        self.flush_pending()
        if os.path.abspath(out_path) == os.path.abspath(self.file_path):
            return self.save()
        self.doc.save(out_path, garbage=2, deflate=True)
        self._reopen(out_path)

    def save_copy(self, out_path: str):
        self.flush_pending()
        self.doc.save(out_path, garbage=2, deflate=True)

    def dispose(self):
        self.canvas.shutdown()
        self.doc.close()
        self._remove(self._view_copy)

    # ---------------------------------------------------------------- structure edits
    def structure_changed(self, goto_page: int | None = None):
        if goto_page is not None:
            self.canvas.page_index = goto_page
        self.mark_modified()
        self.canvas.render_page_sync()
        self.populate_thumbnails()
        self.populate_toc()

    # ---------------------------------------------------------------- navigation
    def toggle_sidebar(self):
        self.nav_tabs.setVisible(not self.nav_tabs.isVisible())

    def populate_thumbnails(self):
        """Fills the strip in small batches so opening a 300-sheet set never freezes the UI."""
        self._thumb_gen += 1
        gen = self._thumb_gen
        blank = QIcon(QPixmap(110, 145))
        self.thumb_list.blockSignals(True)
        self.thumb_list.clear()
        total = len(self.doc)
        for i in range(total):
            item = QListWidgetItem(blank, f"{i + 1}")
            item.setTextAlignment(Qt.AlignCenter)
            self.thumb_list.addItem(item)
        self.thumb_list.setCurrentRow(self.canvas.page_index)
        self.thumb_list.blockSignals(False)

        def fill(start: int):
            if gen != self._thumb_gen:
                return
            for i in range(start, min(start + 6, total)):
                try:
                    pix = self.doc[i].get_pixmap(matrix=pymupdf.Matrix(0.18, 0.18), alpha=False)
                    self.thumb_list.item(i).setIcon(QIcon(QPixmap.fromImage(_qimage(pix))))
                except Exception:
                    pass
            if start + 6 < total:
                QTimer.singleShot(5, lambda: fill(start + 6))

        QTimer.singleShot(0, lambda: fill(0))

    def populate_toc(self):
        self.toc_tree.clear()
        toc = self.doc.get_toc()
        if not toc:
            ph = QTreeWidgetItem(["No bookmarks"])
            ph.setDisabled(True)
            self.toc_tree.addTopLevelItem(ph)
            return
        stack: list[tuple[int, QTreeWidgetItem]] = []
        for lvl, title, page_num in toc:
            node = QTreeWidgetItem([title])
            node.setData(0, Qt.UserRole, max(0, page_num - 1))
            while stack and stack[-1][0] >= lvl:
                stack.pop()
            (stack[-1][1].addChild(node) if stack else self.toc_tree.addTopLevelItem(node))
            stack.append((lvl, node))
        self.toc_tree.expandAll()

    def _on_toc_clicked(self, item, _col):
        target = item.data(0, Qt.UserRole)
        if isinstance(target, int):
            self.go_to_page(target)

    def go_to_page(self, index: int):
        if 0 <= index < len(self.doc):
            self.canvas.page_index = index
            self.canvas.search_rects = []
            self.canvas.render_page_sync()
            self.thumb_list.blockSignals(True)
            self.thumb_list.setCurrentRow(index)
            self.thumb_list.blockSignals(False)

    def _step_from_wheel(self, delta: int):
        target = self.canvas.page_index + delta
        if 0 <= target < len(self.doc):
            self.go_to_page(target)
            bar = self.canvas.verticalScrollBar()
            bar.setValue(bar.minimum() if delta > 0 else bar.maximum())
            self.modified_changed.emit()   # lets the toolbar page box resync
