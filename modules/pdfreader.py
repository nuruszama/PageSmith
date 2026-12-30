from __future__ import annotations

from collections import OrderedDict
import os
import threading
import time

import pymupdf
from PySide6.QtCore import Qt, QPointF, QRectF, QSize, QTimer, Signal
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
from modules.engine import (
    BASE_CACHE_LIMIT, TILE_SIZE, PdfEngineWorker, TileCache, WordSpatialIndex,
    compute_base_zoom, compute_visible_tiles, snap_tile_zoom
)
from modules.selection import (
    extract_page_text, words_to_text, render_region, embedded_image
)

DRAW_TOOLS = ("text", "highlight", "rect", "line", "arrow", "ink", "image", "erase")
THUMB_W, THUMB_H = 110, 145


class PdfReaderCanvas(QGraphicsView):
    zoom_changed = Signal(float)
    pending_changed = Signal()        # unsaved overlay edits added / removed
    doc_changed = Signal()            # an existing annotation was deleted in the document
    page_step_requested = Signal(int)
    message = Signal(str)

    def __init__(self, file_path: str, doc: pymupdf.Document, page_index: int = 0,
                 doc_lock=None,
                 engine: PdfEngineWorker | None = None):
        super().__init__()
        self.file_path = file_path
        self.doc = doc
        self.doc_lock = doc_lock if doc_lock is not None else threading.RLock()
        self._owns_engine = engine is None
        self.engine = engine if engine is not None else PdfEngineWorker(doc, self.doc_lock)
        if self._owns_engine:
            self.engine.start()

        self.page_index = page_index
        self.target_zoom = 1.5
        self.base_zoom = 1.5
        self._view_rot = 0            # instant temporary view rotation (0/90/180/270)
        self.search_rects: list[pymupdf.Rect] = []
        self._page_rects: list[pymupdf.Rect] = []
        self.refresh_page_rects()

        self.tool = "pan"
        self.style = {"color": (0.85, 0.1, 0.1), "size": 14, "width": 2.0, "image": ""}
        self.pending: list[dict] = []

        self._base_gen = 0
        self._tile_gen = 0
        self._text_gen = 0
        self._tile_cache = TileCache()
        self._base_cache: OrderedDict[tuple[int, float], QPixmap] = OrderedDict()
        self._tile_items: dict[tuple, QGraphicsPixmapItem] = {}
        self._tile_active_zoom: float = 0.0
        self._tiles_missing: set[tuple] = set()
        self._placeholder_item: QGraphicsRectItem | None = None

        self._press: QPointF | None = None
        self._ink: list[QPointF] = []
        self._preview = None
        self._last_page_flip = 0.0

        # text / image selection state
        self._text: dict | None = None        # {"words": [...], "images": [...]} for the current page
        self._word_index: WordSpatialIndex | None = None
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
        self.setOptimizationFlags(QGraphicsView.DontAdjustForAntialiasing)
        self.setDragMode(QGraphicsView.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.AnchorViewCenter)
        self.setBackgroundBrush(QBrush(QColor("#181b20")))

        self.base_pixmap_item: QGraphicsPixmapItem | None = None
        self._search_items: list = []

        self._sharpen_timer = QTimer(self)
        self._sharpen_timer.setSingleShot(True)
        self._sharpen_timer.setInterval(60)
        self._sharpen_timer.timeout.connect(self.request_hd_viewport_tiles)

        self._smooth_timer = QTimer(self)
        self._smooth_timer.setSingleShot(True)
        self._smooth_timer.setInterval(120)
        self._smooth_timer.timeout.connect(self._restore_smooth_render)

        self.horizontalScrollBar().valueChanged.connect(self._on_viewport_moved)
        self.verticalScrollBar().valueChanged.connect(self._on_viewport_moved)

        self.engine.base_ready.connect(self._on_base_ready)
        self.engine.tile_ready.connect(self._on_tile_ready)
        self.engine.text_ready.connect(self._on_text_ready)

        self.render_page_sync()

    # ------------------------------------------------------------------ metadata helpers
    def refresh_page_rects(self):
        with self.doc_lock:
            if self.doc is None or self.doc.is_closed:
                self._page_rects = []
                return
            self._page_rects = [pymupdf.Rect(self.doc[i].rect) for i in range(len(self.doc))]

    def page_rect(self, index: int | None = None) -> pymupdf.Rect:
        idx = self.page_index if index is None else index
        if 0 <= idx < len(self._page_rects):
            return self._page_rects[idx]
        return pymupdf.Rect(0, 0, 595, 842)

    def _dpr(self) -> float:
        try:
            return max(1.0, float(self.devicePixelRatioF()))
        except Exception:
            return 1.0

    def _needs_hd_tiles(self) -> bool:
        return min(12.0, self.target_zoom) * self._dpr() > self.base_zoom * 1.05

    def _restore_smooth_render(self):
        self.setRenderHint(QPainter.SmoothPixmapTransform, True)
        self.viewport().update()

    # ------------------------------------------------------------------ cache invalidation
    def invalidate_page(self, page_index: int):
        self.engine.invalidate_page(page_index)
        self._tile_cache.invalidate_page(page_index)
        for k in [k for k in self._base_cache if k[0] == page_index]:
            self._base_cache.pop(k, None)
        if page_index == self.page_index:
            self._text = None
            self._word_index = None

    def invalidate_all(self):
        self.engine.invalidate_all()
        self._tile_cache.clear()
        self._base_cache.clear()
        self._text = None
        self._word_index = None

    # ------------------------------------------------------------------ rendering
    def _on_viewport_moved(self):
        if self._needs_hd_tiles():
            self._sharpen_timer.start()

    def _clear_tile_items(self):
        for it in self._tile_items.values():
            if it.scene():
                self._scene.removeItem(it)
        self._tile_items.clear()
        self._tiles_missing.clear()
        self._tile_active_zoom = 0.0

    def _apply_view_transform(self):
        ratio = self.target_zoom / max(1e-6, self.base_zoom)
        self.resetTransform()
        self.scale(ratio, ratio)
        if self._view_rot:
            self.rotate(self._view_rot)

    def _capture_view_center(self) -> tuple[float, float] | None:
        sr = self._scene.sceneRect()
        if sr.width() <= 0 or sr.height() <= 0:
            return None
        center = self.mapToScene(self.viewport().rect().center())
        return (center.x() / sr.width(), center.y() / sr.height())

    def render_page_sync(self, keep_view: bool = False):
        if not self._page_rects:
            return
        self.page_index = max(0, min(self.page_index, len(self._page_rects) - 1))
        prev_center = self._capture_view_center() if keep_view else None

        self._base_gen += 1
        self._tile_gen += 1
        self._text_gen += 1
        self.engine.cancel_tiles(self._tile_gen)

        # Detach cached QGraphicsItem pointers BEFORE scene.clear() destroys them in C++
        for ed in self.pending:
            ed.pop("_item", None)

        self._scene.clear()
        self.base_pixmap_item = None
        self._placeholder_item = None
        self._preview = None
        self._tile_items = {}
        self._tiles_missing = set()
        self._tile_active_zoom = 0.0
        self._search_items = []
        self._sel_items = []
        if not keep_view:
            self.sel_words, self.sel_images, self._sel_mode = [], [], None
            self._text = None
            self._word_index = None

        r = self.page_rect(self.page_index)
        self.base_zoom = compute_base_zoom(r.width, r.height, self._dpr())
        w_scene, h_scene = r.width * self.base_zoom, r.height * self.base_zoom
        self._scene.setSceneRect(0, 0, w_scene, h_scene)

        cache_key = (self.page_index, round(self.base_zoom, 4))
        cached_pm = self._base_cache.get(cache_key)
        if cached_pm is not None:
            self._base_cache.move_to_end(cache_key)
            item = QGraphicsPixmapItem(cached_pm)
            item.setZValue(0)
            self._scene.addItem(item)
            self.base_pixmap_item = item
        else:
            ph = QGraphicsRectItem(0, 0, w_scene, h_scene)
            ph.setPen(Qt.NoPen)
            ph.setBrush(QBrush(QColor("#ffffff")))
            ph.setZValue(-1)
            self._scene.addItem(ph)
            self._placeholder_item = ph
            self.engine.request_base(self._base_gen, self.page_index, self.base_zoom)

        self._apply_view_transform()
        if prev_center is not None:
            self.centerOn(prev_center[0] * w_scene, prev_center[1] * h_scene)

        self._redraw_overlays()
        if keep_view and (self.sel_words or self.sel_images):
            self._draw_selection()
        self.zoom_changed.emit(self.target_zoom)

        if self._needs_hd_tiles():
            self._sharpen_timer.start()
        if self._text is None:
            QTimer.singleShot(120, lambda t=self._text_gen: self._start_text_extract(t))

    def _on_base_ready(self, gen: int, page_idx: int, bz: float, img: QImage):
        if self._closed or gen != self._base_gen or page_idx != self.page_index:
            return
        pm = QPixmap.fromImage(img)
        cache_key = (page_idx, round(bz, 4))
        self._base_cache[cache_key] = pm
        self._base_cache.move_to_end(cache_key)
        while len(self._base_cache) > BASE_CACHE_LIMIT:
            self._base_cache.popitem(last=False)

        if self.base_pixmap_item is not None and self.base_pixmap_item.scene():
            self._scene.removeItem(self.base_pixmap_item)
        item = QGraphicsPixmapItem(pm)
        item.setZValue(0)
        self._scene.addItem(item)
        self.base_pixmap_item = item
        if self._placeholder_item is not None and self._placeholder_item.scene():
            self._scene.removeItem(self._placeholder_item)
            self._placeholder_item = None

        if self._needs_hd_tiles():
            self._sharpen_timer.start()

    def set_zoom_smooth(self, new_zoom: float):
        new_zoom = max(0.05, min(12.0, new_zoom))
        if abs(new_zoom - self.target_zoom) < 1e-4:
            return
        factor = new_zoom / self.target_zoom
        self.target_zoom = new_zoom
        self.setRenderHint(QPainter.SmoothPixmapTransform, False)
        self.scale(factor, factor)
        self._smooth_timer.start()
        self.zoom_changed.emit(self.target_zoom)
        if self._needs_hd_tiles():
            self._sharpen_timer.start()
        else:
            self._tile_gen += 1
            self.engine.cancel_tiles(self._tile_gen)
            self._clear_tile_items()

    def rotate_view(self, delta: int = 90):
        """Rotate view instantly in memory without mutating the PDF file."""
        self._view_rot = (self._view_rot + delta) % 360
        center = self._capture_view_center()
        self._apply_view_transform()
        if center is not None:
            sr = self._scene.sceneRect()
            self.centerOn(center[0] * sr.width(), center[1] * sr.height())
        if self._needs_hd_tiles():
            self._sharpen_timer.start()

    def scroll_to_rect(self, rect: pymupdf.Rect):
        bz = self.base_zoom
        self.centerOn(((rect.x0 + rect.x1) * 0.5) * bz, ((rect.y0 + rect.y1) * 0.5) * bz)

    def _mount_tile(self, key: tuple, pm: QPixmap, render_z: float, clip: pymupdf.Rect, z_val: float = 1.0):
        existing = self._tile_items.get(key)
        if existing is not None:
            existing.setZValue(z_val)
            return
        item = QGraphicsPixmapItem(pm)
        item.setZValue(z_val)
        item.setPos(clip.x0 * self.base_zoom, clip.y0 * self.base_zoom)
        item.setScale(self.base_zoom / render_z)
        self._scene.addItem(item)
        self._tile_items[key] = item

    def request_hd_viewport_tiles(self):
        if self._closed or not self._page_rects:
            return
        if not self._needs_hd_tiles():
            self._clear_tile_items()
            return

        render_z = snap_tile_zoom(min(12.0, self.target_zoom) * self._dpr())
        visible = self.mapToScene(self.viewport().rect()).boundingRect()
        inv = 1.0 / max(1e-6, self.base_zoom)
        pr = self.page_rect(self.page_index)
        tiles = compute_visible_tiles(
            (visible.left() * inv, visible.top() * inv, visible.right() * inv, visible.bottom() * inv),
            (pr.x0, pr.y0, pr.x1, pr.y1),
            render_z,
            TILE_SIZE,
        )
        if not tiles:
            return

        self._tile_gen += 1
        self._tile_active_zoom = render_z
        needed_keys = set()
        missing = []
        self._tiles_missing = set()

        for tx, ty, rect in tiles:
            key = (self.page_index, render_z, tx, ty)
            needed_keys.add(key)
            if key in self._tile_items:
                self._tile_items[key].setZValue(1.0)
                continue
            cached = self._tile_cache.get(key)
            if cached is not None:
                pm, rz, clip = cached
                self._mount_tile(key, pm, rz, clip, z_val=1.0)
            else:
                self._tiles_missing.add(key)
                missing.append((tx, ty, rect))

        # Drop offscreen tiles at the current zoom; demote older zoom tiles as interim backdrop
        for k in list(self._tile_items.keys()):
            if k in needed_keys:
                continue
            if k[1] == render_z or not missing:
                it = self._tile_items.pop(k)
                if it.scene():
                    self._scene.removeItem(it)
            else:
                self._tile_items[k].setZValue(0.5)

        if missing:
            self.engine.request_tiles(self._tile_gen, self.page_index, render_z, missing)
        else:
            self.engine.cancel_tiles(self._tile_gen)

    def _on_tile_ready(self, gen: int, page_idx: int, zoom_key: float,
                       render_z: float, tx: int, ty: int, clip: pymupdf.Rect, img: QImage):
        if self._closed or gen != self._tile_gen or page_idx != self.page_index:
            return
        pm = QPixmap.fromImage(img)
        key = (page_idx, zoom_key, tx, ty)
        self._tile_cache.put(key, (pm, render_z, clip))
        self._mount_tile(key, pm, render_z, clip, z_val=1.0)
        self._tiles_missing.discard(key)

        if not self._tiles_missing:
            # Remove older-zoom backdrop tiles now that the current view is crisp
            for k in list(self._tile_items.keys()):
                if k[1] != self._tile_active_zoom:
                    it = self._tile_items.pop(k)
                    if it.scene():
                        self._scene.removeItem(it)

    def shutdown(self):
        self._closed = True
        self._sharpen_timer.stop()
        self._smooth_timer.stop()
        if self._owns_engine:
            self.engine.stop()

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
                    max(1, int(r.width())), max(1, int(r.height())),
                    Qt.KeepAspectRatio, Qt.SmoothTransformation))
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
        it = ed.pop("_item", None)
        if it is not None:
            try:
                if it.scene():
                    self._scene.removeItem(it)
            except RuntimeError:
                pass
        if ed["page"] != self.page_index:
            self.page_index = ed["page"]
            self.render_page_sync()
        self.pending_changed.emit()
        return True

    def clear_pending(self):
        for ed in self.pending:
            ed.pop("_item", None)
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
        r = self.page_rect(self.page_index)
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
    def _set_text_data(self, result: dict):
        self._text = result
        self._word_index = WordSpatialIndex(result["words"])

    def _start_text_extract(self, gen: int):
        if self._closed or gen != self._text_gen or self._text is not None or not self._page_rects:
            return
        self.engine.request_text(gen, self.page_index)

    def _on_text_ready(self, gen: int, page_idx: int, result: dict):
        if gen == self._text_gen and page_idx == self.page_index and self._text is None:
            self._set_text_data(result)

    def _ensure_text(self) -> dict:
        """Text layer of the current page (computes synchronously if the background read isn't done)."""
        if self._text is None:
            with self.doc_lock:
                self._set_text_data(extract_page_text(self.doc[self.page_index]))
        return self._text

    def _page_pt(self, scene_pt: QPointF) -> tuple[float, float]:
        return scene_pt.x() / self.base_zoom, scene_pt.y() / self.base_zoom

    def _word_at(self, scene_pt: QPointF) -> int | None:
        if self._word_index is None:
            return None
        x, y = self._page_pt(scene_pt)
        return self._word_index.word_at(x, y)

    def _nearest_word(self, scene_pt: QPointF) -> int | None:
        self._ensure_text()
        if self._word_index is None:
            return None
        x, y = self._page_pt(scene_pt)
        return self._word_index.nearest_word(x, y)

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
            im = self.sel_images[0]
            with self.doc_lock:
                page = self.doc[self.page_index]
                img = embedded_image(self.doc, page, im["xref"], im["bbox"])
            cb.setImage(img)
            self.message.emit(f"Copied image ({img.width()}×{img.height()} px) to the clipboard.")
        else:
            self.message.emit("Nothing selected. Drag over text (or use the Select tool for images).")

    def copy_region_image(self, rect: pymupdf.Rect, dpi: int = 300):
        with self.doc_lock:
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
            self.copy_region_image(self.page_rect(self.page_index), 200)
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
            idx = self._word_at(pos)
            if idx is not None:                              # drag on text = select it; elsewhere = pan
                self._sel_mode, self._sel_anchor, self._sel_press = "pending", idx, pos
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
            if self.tool == "pan" and not (e.buttons() & Qt.LeftButton) and self._word_index is not None:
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
        # Reuse cached text layer instead of re-parsing the PDF on the UI thread
        words = self._ensure_text()["words"]
        rects = []
        for w in words:
            cx, cy = (w[0] + w[2]) * 0.5, (w[1] + w[3]) * 0.5
            if drag.x0 <= cx <= drag.x1 and drag.y0 <= cy <= drag.y1:
                rects.append((w[0], w[1], w[2], w[3]))
        if rects:
            self.add_edit(self._edit("highlight", [a], rects=rects))
        else:
            self.message.emit("No selectable text there — highlighted the area instead.")
            self.add_edit(self._edit("area_highlight", [a, b]))

    def _erase_at(self, pt):
        pos = QPointF(pt[0] * self.base_zoom, pt[1] * self.base_zoom)
        for ed in reversed(self.pending):
            it = ed.get("_item")
            if ed["page"] == self.page_index and it is not None:
                try:
                    hit = it.sceneBoundingRect().adjusted(-6, -6, 6, 6).contains(pos)
                except RuntimeError:
                    hit = False
                if hit:
                    self.pending.remove(ed)
                    if it.scene():
                        self._scene.removeItem(it)
                    self.pending_changed.emit()
                    return
        deleted = False
        with self.doc_lock:
            page = self.doc[self.page_index]
            p = pymupdf.Point(*pt) * page.derotation_matrix
            for annot in page.annots() or []:
                if annot.rect.contains(p):
                    page.delete_annot(annot)
                    deleted = True
                    break
        if deleted:
            self.invalidate_page(self.page_index)
            self.doc_changed.emit()
            self.render_page_sync(keep_view=True)
            return
        self.message.emit("Nothing to erase here.")

    # ------------------------------------------------------------------ view helpers
    def fit_width(self):
        if self._page_rects:
            r = self.page_rect(self.page_index)
            w = r.height if (self._view_rot % 180 == 90) else r.width
            if w > 0:
                self.set_zoom_smooth(max(200, self.viewport().width() - 30) / w)

    def fit_page(self):
        if self._page_rects:
            r = self.page_rect(self.page_index)
            w, h = (r.height, r.width) if (self._view_rot % 180 == 90) else (r.width, r.height)
            if w > 0 and h > 0:
                self.set_zoom_smooth(min(max(200, self.viewport().width() - 30) / w,
                                         max(200, self.viewport().height() - 30) / h))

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
        self.doc_lock = threading.RLock()
        self.engine = PdfEngineWorker(self.doc, self.doc_lock)
        self.modified = False
        self._needs_full_save = False
        self._thumb_gen = 0
        self._thumbs_done: set[int] = set()
        self._search_gen = 0
        self._search_query = ""
        self._search_last_page: int | None = None

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.splitter = QSplitter(Qt.Horizontal)
        self.splitter.setHandleWidth(1)

        self.nav_tabs = QTabWidget()
        self.nav_tabs.setMaximumWidth(420)
        self.nav_tabs.setMinimumWidth(140)
        self.nav_tabs.setDocumentMode(True)

        self.thumb_list = QListWidget()
        self.thumb_list.setViewMode(QListWidget.IconMode)
        self.thumb_list.setFlow(QListWidget.TopToBottom)
        self.thumb_list.setWrapping(False)
        self.thumb_list.setResizeMode(QListWidget.Adjust)
        self.thumb_list.setIconSize(QSize(THUMB_W, THUMB_H))
        self.thumb_list.setSpacing(6)
        self.thumb_list.currentRowChanged.connect(self.go_to_page)
        self.nav_tabs.addTab(self.thumb_list, "Pages")

        self.toc_tree = QTreeWidget()
        self.toc_tree.setHeaderHidden(True)
        self.toc_tree.itemClicked.connect(self._on_toc_clicked)
        self.nav_tabs.addTab(self.toc_tree, "Bookmarks")

        self._thumb_timer = QTimer(self)
        self._thumb_timer.setSingleShot(True)
        self._thumb_timer.setInterval(40)
        self._thumb_timer.timeout.connect(self._request_visible_thumbs)
        self.thumb_list.verticalScrollBar().valueChanged.connect(lambda _: self._thumb_timer.start())

        self.engine.thumb_ready.connect(self._on_thumb_ready)
        self.engine.search_match.connect(self._on_search_match)
        self.engine.search_done.connect(self._on_search_done)
        self.engine.start()

        self.canvas = PdfReaderCanvas(file_path, self.doc, 0, doc_lock=self.doc_lock, engine=self.engine)
        self.canvas.pending_changed.connect(self.modified_changed)
        self.canvas.doc_changed.connect(self._on_canvas_doc_changed)
        self.canvas.page_step_requested.connect(self._step_from_wheel)

        self.splitter.addWidget(self.nav_tabs)
        self.splitter.addWidget(self.canvas)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([180, 1200])
        layout.addWidget(self.splitter)

        self.populate_thumbnails()
        self.populate_toc()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.nav_tabs.isVisible():
            self._thumb_timer.start()

    # ---------------------------------------------------------------- state
    @property
    def has_unsaved(self) -> bool:
        return self.modified or bool(self.canvas.pending)

    def _on_canvas_doc_changed(self):
        self._thumbs_done.discard(self.canvas.page_index)
        self.mark_modified(invalidate_render=False, structural=False)
        self._thumb_timer.start()

    def mark_modified(self, invalidate_render: bool = True, structural: bool = False):
        """Mark document modified in memory without writing multi-hundred-MB temp files."""
        self.modified = True
        if structural:
            self._needs_full_save = True
        if invalidate_render:
            self.canvas.invalidate_all()
        self.modified_changed.emit()

    def flush_pending(self) -> bool:
        """Bake overlay edits into the in-memory document. Returns True if edits were flushed."""
        if not self.canvas.pending:
            return False
        touched_pages = {ed["page"] for ed in self.canvas.pending}
        with self.doc_lock:
            apply_edits(self.doc, self.canvas.pending)
        for pno in touched_pages:
            self.canvas.invalidate_page(pno)
            self._thumbs_done.discard(pno)
        self.canvas.clear_pending()
        self.modified = True
        self.modified_changed.emit()
        self.canvas.render_page_sync(keep_view=True)
        self._thumb_timer.start()
        return True

    @staticmethod
    def _remove(path):
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass

    def _reopen(self, path: str, already_open: pymupdf.Document | None = None):
        page, zoom = self.canvas.page_index, self.canvas.target_zoom
        with self.doc_lock:
            self.doc.close()
            self.file_path = path
            self.doc = already_open if already_open is not None else pymupdf.open(path)
            self.engine.set_document(self.doc)
            self.canvas.doc = self.doc
            self.canvas.file_path = path
            self.canvas.page_index = min(page, max(0, len(self.doc) - 1))
            self.canvas.target_zoom = zoom
            self.canvas.refresh_page_rects()
        self.canvas.invalidate_all()
        self.modified = False
        self._needs_full_save = False
        self._search_last_page = None
        self.canvas.render_page_sync()
        self.populate_thumbnails()
        self.populate_toc()
        self.modified_changed.emit()

    def save(self):
        """Ctrl+S: fast incremental save when possible; atomic temp-swap full rewrite otherwise."""
        self.flush_pending()
        if not self.modified:
            return
        with self.doc_lock:
            can_incr = (not self._needs_full_save) and self.doc.can_save_incrementally()
            if can_incr:
                try:
                    self.doc.saveIncr()
                    self.modified = False
                    self.modified_changed.emit()
                    return
                except Exception:
                    pass

            tmp = self.file_path + ".saving.pdf"
            try:
                self.doc.save(tmp, garbage=1, deflate=True)
                self.doc.close()
                os.replace(tmp, self.file_path)
            except Exception:
                self._remove(tmp)
                if self.doc.is_closed:
                    self.doc = pymupdf.open(self.file_path)
                    self.engine.set_document(self.doc)
                    self.canvas.doc = self.doc
                raise
            # Keep doc_lock held across _reopen so worker never sees a closed doc
            self._reopen(self.file_path)

    def save_as(self, out_path: str):
        self.flush_pending()
        if os.path.abspath(out_path) == os.path.abspath(self.file_path):
            return self.save()
        with self.doc_lock:
            self.doc.save(out_path, garbage=2, deflate=True)
            self._reopen(out_path)

    def save_copy(self, out_path: str):
        self.flush_pending()
        with self.doc_lock:
            self.doc.save(out_path, garbage=2, deflate=True)

    def dispose(self):
        self._thumb_timer.stop()
        self.canvas.shutdown()
        self.engine.stop()
        with self.doc_lock:
            if not self.doc.is_closed:
                self.doc.close()

    # ---------------------------------------------------------------- structure edits
    def structure_changed(self, goto_page: int | None = None):
        if goto_page is not None:
            self.canvas.page_index = goto_page
        self.canvas.refresh_page_rects()
        self._search_last_page = None
        self.mark_modified(invalidate_render=True, structural=True)
        self.canvas.render_page_sync()
        self.populate_thumbnails()
        self.populate_toc()

    # ---------------------------------------------------------------- navigation
    def toggle_sidebar(self):
        show = not self.nav_tabs.isVisible()
        self.nav_tabs.setVisible(show)
        if show:
            self._thumb_timer.start()

    def _blank_thumb_icon(self) -> QIcon:
        pm = QPixmap(THUMB_W, THUMB_H)
        pm.fill(QColor("#2d333b"))
        return QIcon(pm)

    def populate_thumbnails(self):
        """Create placeholders immediately and lazily render only visible thumbnails off-thread."""
        self._thumb_gen += 1
        self._thumbs_done.clear()
        blank = self._blank_thumb_icon()
        self.thumb_list.blockSignals(True)
        self.thumb_list.clear()
        total = len(self.canvas._page_rects)
        for i in range(total):
            item = QListWidgetItem(blank, f"{i + 1}")
            item.setTextAlignment(Qt.AlignCenter)
            self.thumb_list.addItem(item)
        if total:
            self.thumb_list.setCurrentRow(self.canvas.page_index)
        self.thumb_list.blockSignals(False)
        self._thumb_timer.start()

    def _request_visible_thumbs(self):
        total = self.thumb_list.count()
        if total == 0 or not self.nav_tabs.isVisible():
            return
        vp = self.thumb_list.viewport().rect()
        top_idx = self.thumb_list.indexAt(QPointF(vp.center().x(), vp.top() + 2).toPoint()).row()
        bot_idx = self.thumb_list.indexAt(QPointF(vp.center().x(), vp.bottom() - 2).toPoint()).row()
        if top_idx < 0:
            top_idx = max(0, self.canvas.page_index - 2)
        if bot_idx < 0:
            bot_idx = min(total - 1, top_idx + 10)
        lo = max(0, top_idx - 3)
        hi = min(total - 1, bot_idx + 5)

        dpr = self.canvas._dpr()
        specs = []
        for i in range(lo, hi + 1):
            if i in self._thumbs_done:
                continue
            r = self.canvas.page_rect(i)
            z = min((THUMB_W * dpr) / max(1.0, r.width), (THUMB_H * dpr) / max(1.0, r.height))
            specs.append((i, max(0.02, z)))
        if specs:
            self.engine.request_thumbs(self._thumb_gen, specs)

    def _on_thumb_ready(self, gen: int, page_idx: int, img: QImage):
        if gen != self._thumb_gen or page_idx >= self.thumb_list.count():
            return
        item = self.thumb_list.item(page_idx)
        if item is not None:
            item.setIcon(QIcon(QPixmap.fromImage(img)))
            self._thumbs_done.add(page_idx)

    def populate_toc(self):
        self.toc_tree.clear()
        with self.doc_lock:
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
        if 0 <= index < len(self.canvas._page_rects):
            self.canvas.page_index = index
            self.canvas.search_rects = []
            self.canvas.render_page_sync()
            self.thumb_list.blockSignals(True)
            self.thumb_list.setCurrentRow(index)
            self.thumb_list.blockSignals(False)
            item = self.thumb_list.item(index)
            if item is not None:
                self.thumb_list.scrollToItem(item)
            self._thumb_timer.start()
            self.modified_changed.emit()   # keep toolbar page box & sheet size synced

    def _step_from_wheel(self, delta: int):
        target = self.canvas.page_index + delta
        if 0 <= target < len(self.canvas._page_rects):
            self.go_to_page(target)
            bar = self.canvas.verticalScrollBar()
            bar.setValue(bar.minimum() if delta > 0 else bar.maximum())
            self.modified_changed.emit()   # lets the toolbar page box resync

    # ---------------------------------------------------------------- background search
    def start_search(self, query: str):
        query = query.strip()
        if not query:
            return
        self._search_gen += 1
        same_query = (query == self._search_query and self._search_last_page is not None)
        start_page = self._search_last_page if same_query else self.canvas.page_index
        inclusive = not same_query
        self._search_query = query
        self.canvas.message.emit(f"Searching for '{query}'...")
        self.engine.request_search(self._search_gen, query, start_page, inclusive=inclusive)

    def _on_search_match(self, gen: int, p_idx: int, rects: list[pymupdf.Rect]):
        if gen != self._search_gen:
            return
        self._search_last_page = p_idx
        self.go_to_page(p_idx)
        self.canvas.search_rects = rects
        self.canvas._redraw_overlays()
        if rects:
            self.canvas.scroll_to_rect(rects[0])
        self.modified_changed.emit()   # sync toolbar page counter
        self.canvas.message.emit(f"Found {len(rects)} match(es) on Page {p_idx + 1}")

    def _on_search_done(self, gen: int, query: str, found: bool):
        if gen != self._search_gen:
            return
        if not found:
            self._search_last_page = None
            self.canvas.message.emit(f"No matches found for '{query}'")
