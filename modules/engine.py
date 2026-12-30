"""
High-performance rendering & background task engine for PageSmith.

Provides:
  * PdfEngineWorker  - One persistent QThread per open tab holding a single open
                       pymupdf.Document (guarded by an RLock) with a bounded
                       DisplayList LRU cache and prioritized latest-wins queue:
                       base preview -> visible HD tiles -> text -> thumbnails -> search.
  * TileCache        - Byte-bounded LRU cache for rendered tile QPixmaps.
  * WordSpatialIndex - Y-band bucket index for O(1) hover/click word hit-testing.
  * Pure geometry helpers for seamless fixed-grid HD tiling.
"""
from __future__ import annotations

import math
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

import pymupdf
from PySide6.QtCore import QThread, Signal
from PySide6.QtGui import QImage, QPixmap

from modules.selection import dist2_to_rect, extract_page_text

# Rendering budgets tuned for large A0/A1 engineering drawings
BASE_MAX_PIXELS = 4_000_000          # ~4 MP crisp preview base (vs 24 MP before)
TILE_SIZE = 512                      # fixed square tile size in device pixels
MAX_TILE_PIXELS = 4_000_000          # hard safety cap for any single tile render
MAX_DISPLAY_LISTS = 3                # LRU cap for cached DisplayLists (active + neighbors)
TILE_CACHE_BYTES = 160 * 1024 * 1024 # 160 MB LRU cap for cached tile QPixmaps
BASE_CACHE_LIMIT = 8                 # keep last 8 low-res page previews in RAM

# Job priorities (lower runs first)
PRIO_BASE = 0
PRIO_TILE = 1
PRIO_TEXT = 2
PRIO_THUMB = 3
PRIO_SEARCH = 4


def pixmap_to_qimage(pix: pymupdf.Pixmap, copy: bool = True) -> QImage:
    """Convert a PyMuPDF Pixmap to QImage, handling colorspace & optional zero-copy."""
    if pix.colorspace is None or pix.colorspace.n not in (1, 3):
        pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
    if pix.colorspace.n == 1:
        pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
    fmt = QImage.Format_RGBA8888 if pix.alpha else QImage.Format_RGB888
    img = QImage(pix.samples, pix.width, pix.height, pix.stride, fmt)
    return img.copy() if copy else img


def compute_page_layout(page_sizes: list[tuple[float, float]],
                        gap: float = 20.0) -> tuple[list[tuple[float, float]], float, float]:
    """Compute centered vertical-stack origins (x, y) in PDF points for continuous scrolling."""
    if not page_sizes:
        return ([], 0.0, 0.0)
    max_w = max(w for w, _ in page_sizes)
    origins: list[tuple[float, float]] = []
    y = gap
    for w, h in page_sizes:
        x = (max_w - w) * 0.5 + gap
        origins.append((x, y))
        y += h + gap
    return (origins, max_w + gap * 2.0, y)


def visible_page_range(origins: list[tuple[float, float]],
                       page_sizes: list[tuple[float, float]],
                       vy0: float, vy1: float) -> tuple[int, int]:
    """Return inclusive (first, last) page indices overlapping vertical range [vy0, vy1]."""
    n = len(origins)
    if n == 0 or vy1 < vy0:
        return (-1, -1)
    lo, hi = 0, n - 1
    first = n
    while lo <= hi:
        mid = (lo + hi) // 2
        if origins[mid][1] + page_sizes[mid][1] >= vy0:
            first = mid
            hi = mid - 1
        else:
            lo = mid + 1
    if first >= n or origins[first][1] > vy1:
        return (-1, -1)
    lo, hi = first, n - 1
    last = first
    while lo <= hi:
        mid = (lo + hi) // 2
        if origins[mid][1] <= vy1:
            last = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return (first, last)


def page_at_y(origins: list[tuple[float, float]],
              page_sizes: list[tuple[float, float]],
              cy: float) -> int:
    """Return index of page containing scene y coordinate cy (or closest page across a gap)."""
    n = len(origins)
    if n == 0:
        return 0
    lo, hi = 0, n - 1
    idx = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if origins[mid][1] <= cy:
            idx = mid
            lo = mid + 1
        else:
            hi = mid - 1
    if idx + 1 < n:
        bottom = origins[idx][1] + page_sizes[idx][1]
        if cy > bottom:
            if origins[idx + 1][1] - cy < cy - bottom:
                return idx + 1
    return idx


def compute_base_zoom(width: float, height: float, dpr: float = 1.0,
                      max_pixels: int = BASE_MAX_PIXELS) -> float:
    """Choose a fast preview zoom capped by max_pixels."""
    area = max(1.0, width * height)
    cap = (max_pixels / area) ** 0.5
    return max(0.15, min(2.0 * max(1.0, dpr), cap))


def snap_tile_zoom(zoom: float) -> float:
    """Round zoom to ~4% steps (log grid) so tiny jitters reuse cached tiles."""
    z = max(0.05, min(24.0, zoom))
    step = round(math.log(z) / math.log(1.05))
    return round(1.05 ** step, 4)


def compute_visible_tiles(visible_rect: tuple[float, float, float, float],
                          page_rect: tuple[float, float, float, float],
                          render_zoom: float,
                          tile_px: int = TILE_SIZE) -> list[tuple[int, int, tuple[float, float, float, float]]]:
    """Return (tx, ty, (x0, y0, x1, y1)) tiles covering visible_rect, ordered center-out."""
    vx0, vy0, vx1, vy1 = visible_rect
    px0, py0, px1, py1 = page_rect
    cx0, cy0 = max(vx0, px0), max(vy0, py0)
    cx1, cy1 = min(vx1, px1), min(vy1, py1)
    if cx1 - cx0 < 1.0 or cy1 - cy0 < 1.0 or render_zoom <= 0:
        return []

    tile_pts = max(8.0, tile_px / render_zoom)
    tx0 = max(0, int(math.floor((cx0 - px0) / tile_pts)))
    ty0 = max(0, int(math.floor((cy0 - py0) / tile_pts)))
    tx1 = max(tx0, int(math.floor((cx1 - px0 - 1e-6) / tile_pts)))
    ty1 = max(ty0, int(math.floor((cy1 - py0 - 1e-6) / tile_pts)))

    vcx, vcy = (cx0 + cx1) * 0.5, (cy0 + cy1) * 0.5
    tiles = []
    for ty in range(ty0, ty1 + 1):
        ry0 = py0 + ty * tile_pts
        ry1 = min(py1, ry0 + tile_pts)
        if ry1 - ry0 < 0.5:
            continue
        for tx in range(tx0, tx1 + 1):
            rx0 = px0 + tx * tile_pts
            rx1 = min(px1, rx0 + tile_pts)
            if rx1 - rx0 < 0.5:
                continue
            dx = (rx0 + rx1) * 0.5 - vcx
            dy = (ry0 + ry1) * 0.5 - vcy
            tiles.append((dx * dx + dy * dy, tx, ty, (rx0, ry0, rx1, ry1)))
    tiles.sort(key=lambda t: t[0])
    return [(tx, ty, rect) for _, tx, ty, rect in tiles]


class WordSpatialIndex:
    """Y-band spatial index for O(1) word hit-testing on dense CAD/schedule sheets."""

    def __init__(self, words: list[tuple], band_height: float = 16.0):
        self.words = words
        self.band_h = max(4.0, band_height)
        self._buckets: dict[int, list[int]] = {}
        self._min_b = 0
        self._max_b = -1
        if not words:
            return
        min_b = 10**9
        max_b = -10**9
        bh = self.band_h
        buckets = self._buckets
        for i, w in enumerate(words):
            b0 = int(math.floor(w[1] / bh))
            b1 = int(math.floor(w[3] / bh))
            if b0 < min_b:
                min_b = b0
            if b1 > max_b:
                max_b = b1
            for b in range(b0, b1 + 1):
                lst = buckets.get(b)
                if lst is None:
                    buckets[b] = [i]
                else:
                    lst.append(i)
        self._min_b = min_b
        self._max_b = max_b

    def word_at(self, x: float, y: float) -> int | None:
        if not self._buckets:
            return None
        b = int(math.floor(y / self.band_h))
        cand = self._buckets.get(b)
        if not cand:
            return None
        words = self.words
        for i in cand:
            w = words[i]
            if w[0] <= x <= w[2] and w[1] <= y <= w[3]:
                return i
        return None

    def nearest_word(self, x: float, y: float) -> int | None:
        words = self.words
        if not words:
            return None
        bh = self.band_h
        center_b = int(math.floor(y / bh))
        best_i: int | None = None
        best_d2 = float("inf")
        checked: set[int] = set()
        max_ring = max(abs(center_b - self._min_b), abs(self._max_b - center_b))
        ring = 0
        while ring <= max_ring:
            # Stop once the vertical distance to the next band exceeds our best match
            if best_i is not None and (max(0, ring - 1) * bh) ** 2 > best_d2:
                break
            bands = (center_b,) if ring == 0 else (center_b - ring, center_b + ring)
            for b in bands:
                cand = self._buckets.get(b)
                if not cand:
                    continue
                for i in cand:
                    if i in checked:
                        continue
                    checked.add(i)
                    d2 = dist2_to_rect(x, y, words[i])
                    if d2 < best_d2:
                        best_d2 = d2
                        best_i = i
                        if d2 == 0:
                            return i
            ring += 1
        return best_i


class TileCache:
    """Byte-bounded LRU cache for rendered QPixmap tiles (GUI thread only)."""

    def __init__(self, max_bytes: int = TILE_CACHE_BYTES):
        self.max_bytes = max_bytes
        self._items: OrderedDict[tuple, tuple[QPixmap, int]] = OrderedDict()
        self._bytes = 0

    @staticmethod
    def _estimate_bytes(val) -> int:
        pm = val[0] if isinstance(val, tuple) else val
        return max(1, pm.width() * pm.height() * max(4, pm.depth() // 8))

    def get(self, key: tuple):
        entry = self._items.get(key)
        if entry is None:
            return None
        self._items.move_to_end(key)
        return entry[0]

    def put(self, key: tuple, val):
        size = self._estimate_bytes(val)
        if key in self._items:
            _, old_size = self._items.pop(key)
            self._bytes -= old_size
        self._items[key] = (val, size)
        self._bytes += size
        while self._bytes > self.max_bytes and len(self._items) > 1:
            _, (_, evicted) = self._items.popitem(last=False)
            self._bytes -= evicted

    def invalidate_page(self, page_index: int):
        keys = [k for k in self._items if k[0] == page_index]
        for k in keys:
            _, sz = self._items.pop(k)
            self._bytes -= sz

    def clear(self):
        self._items.clear()
        self._bytes = 0


@dataclass(order=True)
class _Job:
    prio: int
    seq: int
    kind: str = field(compare=False)
    payload: Any = field(compare=False)


class PdfEngineWorker(QThread):
    """Persistent background worker owning DisplayList cache & sharing doc via RLock."""
    base_ready = Signal(int, int, float, QImage)
    tile_ready = Signal(int, int, float, float, int, int, object, QImage)  # gen, page, zoom_key, render_z, tx, ty, clip, img
    text_ready = Signal(int, int, object)
    thumb_ready = Signal(int, int, QImage)
    search_match = Signal(int, int, object)
    search_done = Signal(int, str, bool)

    def __init__(self, doc: pymupdf.Document, doc_lock: threading.RLock):
        super().__init__()
        self.doc = doc
        self.doc_lock = doc_lock
        self._cond = threading.Condition()
        self._queue: list[_Job] = []
        self._seq = 0
        self._stop = False
        self._tile_gen = 0
        self._base_gen = 0
        self._text_gen = 0
        self._thumb_gen = 0
        self._search_gen = 0
        self._dlists: OrderedDict[int, tuple[pymupdf.DisplayList, pymupdf.Rect]] = OrderedDict()

    # ------------------------------------------------------------------ lifecycle
    def set_document(self, doc: pymupdf.Document):
        with self.doc_lock:
            self.doc = doc
            self._dlists.clear()
        with self._cond:
            self._tile_gen += 1
            self._base_gen += 1
            self._text_gen += 1
            self._thumb_gen += 1
            self._search_gen += 1
            self._queue.clear()

    def invalidate_page(self, page_index: int):
        with self.doc_lock:
            self._dlists.pop(page_index, None)

    def invalidate_all(self):
        with self.doc_lock:
            self._dlists.clear()

    def stop(self):
        with self._cond:
            self._stop = True
            self._tile_gen += 1
            self._base_gen += 1
            self._text_gen += 1
            self._thumb_gen += 1
            self._search_gen += 1
            self._queue.clear()
            self._cond.notify_all()
        if self.isRunning():
            self.wait(1500)

    # ------------------------------------------------------------------ enqueue API
    def _push(self, prio: int, kind: str, payload: Any, replace_kind: bool = False):
        with self._cond:
            if self._stop:
                return
            if replace_kind:
                self._queue = [j for j in self._queue if j.kind != kind]
            self._seq += 1
            self._queue.append(_Job(prio, self._seq, kind, payload))
            self._queue.sort()
            self._cond.notify()

    def request_base(self, gen: int, page_index: int, zoom: float):
        self.request_bases(gen, [(page_index, zoom)])

    def request_bases(self, gen: int, specs: list[tuple[int, float]]):
        """Queue low-res preview renders for visible pages + neighbors (in priority order)."""
        with self._cond:
            if self._stop:
                return
            self._base_gen = gen
            self._queue = [j for j in self._queue if j.kind != "base"]
            for page_index, zoom in specs:
                self._seq += 1
                self._queue.append(_Job(PRIO_BASE, self._seq, "base", (gen, page_index, zoom)))
            self._queue.sort()
            self._cond.notify()

    def cancel_tiles(self, gen: int):
        with self._cond:
            self._tile_gen = gen
            self._queue = [j for j in self._queue if j.kind != "tile"]

    def request_tiles(self, gen: int, page_index: int, zoom: float,
                      tiles: list[tuple[int, int, tuple[float, float, float, float]]]):
        specs = [(page_index, zoom, tx, ty, rect) for tx, ty, rect in tiles]
        self.request_tile_batch(gen, specs)

    def request_tile_batch(self, gen: int,
                           specs: list[tuple[int, float, int, int, tuple[float, float, float, float]]]):
        """Queue HD tiles across one or more visible pages in a single latest-wins batch."""
        with self._cond:
            if self._stop:
                return
            self._tile_gen = gen
            self._queue = [j for j in self._queue if j.kind != "tile"]
            for page_index, zoom, tx, ty, rect in specs:
                self._seq += 1
                self._queue.append(_Job(PRIO_TILE, self._seq, "tile",
                                        (gen, page_index, zoom, tx, ty, rect)))
            self._queue.sort()
            self._cond.notify()

    def request_text(self, gen: int, page_index: int):
        with self._cond:
            self._text_gen = gen
        self._push(PRIO_TEXT, "text", (gen, page_index), replace_kind=True)

    def request_thumbs(self, gen: int, specs: list[tuple[int, float]]):
        with self._cond:
            if self._stop:
                return
            self._thumb_gen = gen
            self._queue = [j for j in self._queue if j.kind != "thumb"]
            for page_index, zoom in specs:
                self._seq += 1
                self._queue.append(_Job(PRIO_THUMB, self._seq, "thumb", (gen, page_index, zoom)))
            self._queue.sort()
            self._cond.notify()

    def request_search(self, gen: int, query: str, start_page: int,
                       inclusive: bool = True, remaining: int | None = None):
        with self._cond:
            self._search_gen = gen
        self._push(PRIO_SEARCH, "search", (gen, query, start_page, inclusive, remaining), replace_kind=True)

    def cancel_search(self):
        with self._cond:
            self._search_gen += 1
            self._queue = [j for j in self._queue if j.kind != "search"]

    # ------------------------------------------------------------------ rendering helpers
    def _get_displaylist(self, page_index: int) -> tuple[pymupdf.DisplayList | None, pymupdf.Page]:
        page = self.doc[page_index]
        cached = self._dlists.get(page_index)
        if cached is not None:
            dl, rect = cached
            if abs(rect.width - page.rect.width) < 0.5 and abs(rect.height - page.rect.height) < 0.5:
                self._dlists.move_to_end(page_index)
                return dl, page
            self._dlists.pop(page_index, None)
        try:
            dl = page.get_displaylist(annots=True)
            self._dlists[page_index] = (dl, pymupdf.Rect(page.rect))
            self._dlists.move_to_end(page_index)
            while len(self._dlists) > MAX_DISPLAY_LISTS:
                self._dlists.popitem(last=False)
            return dl, page
        except Exception:
            return None, page

    def _render_clip(self, page_index: int, zoom: float,
                     clip: pymupdf.Rect | None) -> QImage | None:
        with self.doc_lock:
            if self.doc is None or self.doc.is_closed or not (0 <= page_index < len(self.doc)):
                return None
            dl, page = self._get_displaylist(page_index)
            mat = pymupdf.Matrix(zoom, zoom)
            # Only use cached DisplayList when its coordinate space matches page.rect
            if dl is not None and abs(dl.rect.width - page.rect.width) < 1.0 \
                    and abs(dl.rect.height - page.rect.height) < 1.0:
                pix = dl.get_pixmap(matrix=mat, clip=clip, alpha=False)
            else:
                pix = page.get_pixmap(matrix=mat, clip=clip, alpha=False)
            return pixmap_to_qimage(pix, copy=True)

    # ------------------------------------------------------------------ thread loop
    def run(self):
        while True:
            with self._cond:
                while not self._queue and not self._stop:
                    self._cond.wait()
                if self._stop:
                    return
                job = self._queue.pop(0)

            try:
                if job.kind == "base":
                    self._run_base(*job.payload)
                elif job.kind == "tile":
                    self._run_tile(*job.payload)
                elif job.kind == "text":
                    self._run_text(*job.payload)
                elif job.kind == "thumb":
                    self._run_thumb(*job.payload)
                elif job.kind == "search":
                    self._run_search(*job.payload)
            except Exception:
                pass

    def _run_base(self, gen: int, page_index: int, zoom: float):
        if gen != self._base_gen or self._stop:
            return
        img = self._render_clip(page_index, zoom, None)
        if img is not None and gen == self._base_gen and not self._stop:
            self.base_ready.emit(gen, page_index, zoom, img)

    def _run_tile(self, gen: int, page_index: int, zoom: float,
                  tx: int, ty: int, rect_tuple: tuple[float, float, float, float]):
        if gen != self._tile_gen or self._stop:
            return
        clip = pymupdf.Rect(*rect_tuple)
        if clip.is_empty or clip.width < 0.5 or clip.height < 0.5:
            return
        # Cap single-tile pixel allocation for extreme zoom/edge safety
        render_z = zoom
        px = clip.width * clip.height * render_z * render_z
        if px > MAX_TILE_PIXELS:
            render_z *= (MAX_TILE_PIXELS / px) ** 0.5
        img = self._render_clip(page_index, render_z, clip)
        if img is not None and gen == self._tile_gen and not self._stop:
            self.tile_ready.emit(gen, page_index, zoom, render_z, tx, ty, clip, img)

    def _run_text(self, gen: int, page_index: int):
        if gen != self._text_gen or self._stop:
            return
        with self.doc_lock:
            if self.doc is None or self.doc.is_closed or not (0 <= page_index < len(self.doc)):
                return
            result = extract_page_text(self.doc[page_index])
        if gen == self._text_gen and not self._stop:
            self.text_ready.emit(gen, page_index, result)

    def _run_thumb(self, gen: int, page_index: int, zoom: float):
        if gen != self._thumb_gen or self._stop:
            return
        with self.doc_lock:
            if self.doc is None or self.doc.is_closed or not (0 <= page_index < len(self.doc)):
                return
            page = self.doc[page_index]
            pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
            img = pixmap_to_qimage(pix, copy=True)
        if gen == self._thumb_gen and not self._stop:
            self.thumb_ready.emit(gen, page_index, img)

    def _run_search(self, gen: int, query: str, start_page: int,
                    inclusive: bool, remaining: int | None):
        with self.doc_lock:
            if self.doc is None or self.doc.is_closed:
                return
            total = len(self.doc)
        if total == 0:
            self.search_done.emit(gen, query, False)
            return
        start_offset = 0 if inclusive else 1
        count = total if remaining is None else min(total, max(0, remaining))
        for step in range(count):
            offset = start_offset + step
            if gen != self._search_gen or self._stop:
                return
            # Yield cleanly if higher-priority interactive work (pan/zoom/flip) arrived
            with self._cond:
                if self._queue and self._queue[0].prio < PRIO_SEARCH:
                    self._seq += 1
                    next_start = (start_page + offset) % total
                    self._queue.append(_Job(PRIO_SEARCH, self._seq, "search",
                                            (gen, query, next_start, True, count - step)))
                    self._queue.sort()
                    return
            p_idx = (start_page + offset) % total
            with self.doc_lock:
                if self.doc is None or self.doc.is_closed or not (0 <= p_idx < len(self.doc)):
                    return
                page = self.doc[p_idx]
                rects = page.search_for(query)
                if rects:
                    rot = page.rotation_matrix
                    rects = [pymupdf.Rect(r * rot).normalize() for r in rects]
            if rects:
                if gen == self._search_gen and not self._stop:
                    self.search_match.emit(gen, p_idx, rects)
                    self.search_done.emit(gen, query, True)
                return
        if gen == self._search_gen and not self._stop:
            self.search_done.emit(gen, query, False)
