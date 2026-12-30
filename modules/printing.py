"""
Acrobat-style Print Studio (Ctrl+P).

Provides a dedicated print dialog with live sheet preview, native printer driver
properties access, flexible page ranges & subsets, sizing modes (Fit, Actual Size,
Shrink Oversized, Custom Scale %), Poster tiling with overlap & cut marks,
Multiple (N-up) sheets, Color / Grayscale / Black & White (CAD), duplex, DPI quality,
annotations toggle, and Save-to-PDF export.

Pages are rendered with PyMuPDF in horizontal bands so even huge A0/A1 drawing sheets
print with low memory usage.
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass, field

import pymupdf
from PySide6.QtCore import QMarginsF, QPointF, QRectF, QSizeF, Qt
from PySide6.QtGui import (
    QAction, QColor, QFont, QImage, QKeySequence, QPageLayout, QPageSize,
    QPainter, QPen, QPixmap, qRgb,
)
from PySide6.QtPrintSupport import (
    QAbstractPrintDialog, QPrintDialog, QPrinter, QPrinterInfo,
)
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QCheckBox, QComboBox, QDialog, QDoubleSpinBox,
    QFileDialog, QFormLayout, QFrame, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QMenu, QMessageBox, QProgressDialog, QPushButton, QRadioButton, QScrollArea,
    QSizePolicy, QSpinBox, QStackedWidget, QToolButton, QVBoxLayout, QWidget,
)

BAND_PIXELS = 8_000_000        # max pixels rendered in a single band
SAVE_TO_PDF_LABEL = "Save as PDF file…"
MM_TO_PT = 72.0 / 25.4
PT_TO_MM = 25.4 / 72.0

# Prebuilt 256-entry B&W CAD lookup table (keeps thin gray CAD lines crisp black)
_BW_TABLE = [qRgb(0, 0, 0) if i < 218 else qRgb(255, 255, 255) for i in range(256)]

STANDARD_PAPERS_MM: list[tuple[str, float, float]] = [
    ("A4 (210 × 297 mm)", 210.0, 297.0),
    ("A3 (297 × 420 mm)", 297.0, 420.0),
    ("A2 (420 × 594 mm)", 420.0, 594.0),
    ("A1 (594 × 841 mm)", 594.0, 841.0),
    ("A0 (841 × 1189 mm)", 841.0, 1189.0),
    ("Letter (216 × 279 mm)", 215.9, 279.4),
    ("Legal (216 × 356 mm)", 215.9, 355.6),
    ("Tabloid (279 × 432 mm)", 279.4, 431.8),
    ("Arch D (24 × 36 in)", 609.6, 914.4),
    ("Arch E (36 × 48 in)", 914.4, 1219.2),
]

NUP_PRESETS: dict[str, tuple[int, int]] = {
    "2 per sheet (2×1)": (2, 1),
    "4 per sheet (2×2)": (2, 2),
    "6 per sheet (3×2)": (3, 2),
    "9 per sheet (3×3)": (3, 3),
    "16 per sheet (4×4)": (4, 4),
}


# ---------------------------------------------------------------------------
# Pure-Python planning helpers (unit-testable without Qt/PyMuPDF)
# ---------------------------------------------------------------------------
def parse_page_range(text: str, total: int) -> list[int]:
    """Parse Acrobat-style 1-based page ranges like '1-5, 8, 11-13' into 0-based indices."""
    if total <= 0:
        return []
    cleaned = text.strip()
    if not cleaned:
        raise ValueError("Enter a page range such as 1-5, 8.")
    out: list[int] = []
    seen: set[int] = set()
    for part in cleaned.split(","):
        tok = part.strip()
        if not tok:
            continue
        if "-" in tok:
            pieces = tok.split("-")
            if len(pieces) != 2:
                raise ValueError(f"Invalid range '{tok}'.")
            s_lo, s_hi = pieces[0].strip(), pieces[1].strip()
            lo = 1 if not s_lo else int(s_lo)
            hi = total if not s_hi else int(s_hi)
            if lo < 1 or hi < 1:
                raise ValueError(f"Page numbers must be ≥ 1 ('{tok}').")
            step = 1 if lo <= hi else -1
            for p in range(lo, hi + step, step):
                if 1 <= p <= total and (p - 1) not in seen:
                    seen.add(p - 1)
                    out.append(p - 1)
        else:
            p = int(tok)
            if p < 1 or p > total:
                raise ValueError(f"Page {p} is out of range (1–{total}).")
            if (p - 1) not in seen:
                seen.add(p - 1)
                out.append(p - 1)
    if not out:
        raise ValueError("No valid pages in range.")
    return out


def resolve_pages(range_mode: str, range_text: str, current_page: int, total: int,
                  subset: str = "all", reverse: bool = False) -> list[int]:
    """Compute final ordered list of 0-based page indices from user print options."""
    if total <= 0:
        return []
    if range_mode == "current":
        pages = [max(0, min(current_page, total - 1))]
    elif range_mode == "range":
        pages = parse_page_range(range_text, total)
    else:
        pages = list(range(total))

    if subset == "odd":
        pages = [p for p in pages if (p + 1) % 2 == 1]
    elif subset == "even":
        pages = [p for p in pages if (p + 1) % 2 == 0]
    if reverse:
        pages.reverse()
    return pages


@dataclass
class PrintOptions:
    mode: str = "fit"               # fit | actual | shrink | custom | poster | nup
    scale_pct: float = 100.0
    auto_rotate: bool = True
    # Poster options
    poster_scale_pct: float = 100.0
    overlap_mm: float = 5.0
    cut_marks: bool = True
    tile_labels: bool = True
    tile_only_large: bool = False
    # Multiple (N-up) options
    nup_cols: int = 2
    nup_rows: int = 2
    nup_order: str = "horiz"        # horiz | horiz_rev | vert | vert_rev
    page_border: bool = True
    # Appearance / output
    color_mode: str = "color"       # color | gray | bw
    max_dpi: int = 300
    include_annots: bool = True
    copies: int = 1
    collate: bool = True
    duplex: str = "none"            # none | long | short


@dataclass
class PrintSheet:
    """One physical sheet produced by plan_advanced_sheets()."""
    kind: str                       # single | poster | nup
    page_index: int = 0
    scale: float = 1.0
    rotate90: bool = False
    clip: tuple[float, float, float, float] | None = None
    tile_x: int = 0
    tile_y: int = 0
    nx: int = 1
    ny: int = 1
    overlap_pts: float = 0.0
    # N-up cells: (page_index, (cell_x, cell_y, cell_w, cell_h)) in printable points
    cells: list[tuple[int, tuple[float, float, float, float]]] = field(default_factory=list)


def _fit_scale(pw: float, ph: float, aw: float, ah: float, auto_rotate: bool) -> tuple[float, bool]:
    s_up = min(aw / max(1e-6, pw), ah / max(1e-6, ph))
    if not auto_rotate:
        return s_up, False
    s_rot = min(aw / max(1e-6, ph), ah / max(1e-6, pw))
    if s_rot > s_up * 1.02:
        return s_rot, True
    return s_up, False


def plan_advanced_sheets(page_sizes_pts: list[tuple[float, float]], pages: list[int],
                         area_w_pt: float, area_h_pt: float, opts: PrintOptions) -> list[PrintSheet]:
    """Single layout planner shared by BOTH the live preview and the real printer."""
    aw, ah = max(10.0, area_w_pt), max(10.0, area_h_pt)
    sheets: list[PrintSheet] = []
    mode = opts.mode

    if mode == "nup":
        cols = max(1, int(opts.nup_cols))
        rows = max(1, int(opts.nup_rows))
        per_sheet = cols * rows
        gap = 6.0 if opts.page_border else 4.0
        cw = max(8.0, (aw - gap * (cols - 1)) / cols)
        ch = max(8.0, (ah - gap * (rows - 1)) / rows)

        # Build slot order inside each sheet
        slots: list[tuple[int, int]] = []
        if opts.nup_order == "horiz":
            slots = [(c, r) for r in range(rows) for c in range(cols)]
        elif opts.nup_order == "horiz_rev":
            slots = [(c, r) for r in range(rows) for c in range(cols - 1, -1, -1)]
        elif opts.nup_order == "vert":
            slots = [(c, r) for c in range(cols) for r in range(rows)]
        else:  # vert_rev
            slots = [(c, r) for c in range(cols - 1, -1, -1) for r in range(rows)]

        for start in range(0, len(pages), per_sheet):
            chunk = pages[start:start + per_sheet]
            cells = []
            for idx, pno in enumerate(chunk):
                c, r = slots[idx]
                cells.append((pno, (c * (cw + gap), r * (ch + gap), cw, ch)))
            sheets.append(PrintSheet(kind="nup", page_index=chunk[0], cells=cells))
        return sheets

    for pno in pages:
        pw, ph = page_sizes_pts[pno]
        if mode == "fit":
            s, rot = _fit_scale(pw, ph, aw, ah, opts.auto_rotate)
            sheets.append(PrintSheet(kind="single", page_index=pno, scale=s, rotate90=rot))
        elif mode == "shrink":
            s, rot = _fit_scale(pw, ph, aw, ah, opts.auto_rotate)
            sheets.append(PrintSheet(kind="single", page_index=pno, scale=min(1.0, s), rotate90=rot))
        elif mode == "actual":
            rot = False
            if opts.auto_rotate and ((pw > ph and ah > aw) or (ph > pw and aw > ah)):
                rot = True
            sheets.append(PrintSheet(kind="single", page_index=pno, scale=1.0, rotate90=rot))
        elif mode == "custom":
            s = max(0.05, opts.scale_pct / 100.0)
            rot = False
            if opts.auto_rotate:
                _, rot = _fit_scale(pw, ph, aw, ah, True)
            sheets.append(PrintSheet(kind="single", page_index=pno, scale=s, rotate90=rot))
        elif mode == "poster":
            s = max(0.05, opts.poster_scale_pct / 100.0)
            scaled_w, scaled_h = pw * s, ph * s
            # If requested, leave pages that already fit (with 6% margin slack) untiled
            if opts.tile_only_large and scaled_w <= aw * 1.06 and scaled_h <= ah * 1.06:
                sheets.append(PrintSheet(kind="single", page_index=pno, scale=s, rotate90=False))
                continue
            ov_pt = max(0.0, opts.overlap_mm * MM_TO_PT)
            tile_w_pt = aw / s
            tile_h_pt = ah / s
            ov_page = min(ov_pt / s, tile_w_pt * 0.4, tile_h_pt * 0.4)
            step_x = max(12.0, tile_w_pt - ov_page)
            step_y = max(12.0, tile_h_pt - ov_page)
            nx = 1 if pw <= tile_w_pt * 1.06 else max(1, math.ceil((pw - ov_page) / step_x))
            ny = 1 if ph <= tile_h_pt * 1.06 else max(1, math.ceil((ph - ov_page) / step_y))
            for ty in range(ny):
                for tx in range(nx):
                    x0 = min(tx * step_x, max(0.0, pw - tile_w_pt)) if tx == nx - 1 and nx > 1 else tx * step_x
                    y0 = min(ty * step_y, max(0.0, ph - tile_h_pt)) if ty == ny - 1 and ny > 1 else ty * step_y
                    x1 = min(pw, x0 + tile_w_pt)
                    y1 = min(ph, y0 + tile_h_pt)
                    sheets.append(PrintSheet(
                        kind="poster", page_index=pno, scale=s,
                        clip=(x0, y0, x1, y1), tile_x=tx, tile_y=ty,
                        nx=nx, ny=ny, overlap_pts=ov_pt,
                    ))
        else:
            s, rot = _fit_scale(pw, ph, aw, ah, opts.auto_rotate)
            sheets.append(PrintSheet(kind="single", page_index=pno, scale=s, rotate90=rot))
    return sheets


# ---------------------------------------------------------------------------
# Rendering helpers
# ---------------------------------------------------------------------------
def _pix_to_qimage(pix: pymupdf.Pixmap, color_mode: str) -> QImage:
    if color_mode in ("gray", "bw"):
        if pix.colorspace is None or pix.colorspace.n != 1:
            pix = pymupdf.Pixmap(pymupdf.csGRAY, pix)
        if color_mode == "bw":
            img = QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format_Indexed8).copy()
            img.setColorTable(_BW_TABLE)
            return img
        return QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format_Grayscale8).copy()
    if pix.colorspace is None or pix.colorspace.n != 3:
        pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
    return QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format_RGB888).copy()


def _paint_band_region(painter: QPainter, page: pymupdf.Page, clip: pymupdf.Rect,
                       ox: float, oy: float, dev_per_pt: float, opts: PrintOptions,
                       cancelled=lambda: False) -> bool:
    z = max(0.2, min(dev_per_pt, opts.max_dpi / 72.0))
    cs = pymupdf.csGRAY if opts.color_mode in ("gray", "bw") else pymupdf.csRGB
    band_h = max(20.0, BAND_PIXELS / max(1.0, clip.width * z * z))
    y = clip.y0
    while y < clip.y1 - 1e-6:
        if cancelled():
            return False
        band = pymupdf.Rect(clip.x0, y, clip.x1, min(y + band_h, clip.y1))
        pix = page.get_pixmap(
            matrix=pymupdf.Matrix(z, z), clip=band, colorspace=cs,
            alpha=False, annots=opts.include_annots,
        )
        painter.drawImage(
            QRectF(ox, oy + (band.y0 - clip.y0) * dev_per_pt,
                   band.width * dev_per_pt, band.height * dev_per_pt),
            _pix_to_qimage(pix, opts.color_mode),
        )
        QApplication.processEvents()
        y = band.y1
    return True


def _draw_poster_marks(painter: QPainter, W: float, H: float, sheet: PrintSheet, ppp: float):
    """Draw hairline crop/overlap guides and small tile label on poster sheets."""
    pen = QPen(QColor(90, 90, 90), max(0.6, 0.35 * ppp))
    if sheet.overlap_pts > 0.5:
        ov = sheet.overlap_pts * ppp
        dash = QPen(QColor(150, 150, 150), max(0.5, 0.25 * ppp), Qt.DashLine)
        painter.setPen(dash)
        if sheet.tile_x > 0:
            painter.drawLine(QPointF(ov, 0), QPointF(ov, H))
        if sheet.tile_y > 0:
            painter.drawLine(QPointF(0, ov), QPointF(W, ov))

    painter.setPen(pen)
    m = max(6.0, 5.0 * ppp)
    # Corner crop L-marks
    for cx, cy, sx, sy in ((0, 0, 1, 1), (W, 0, -1, 1), (0, H, 1, -1), (W, H, -1, -1)):
        painter.drawLine(QPointF(cx, cy), QPointF(cx + sx * m, cy))
        painter.drawLine(QPointF(cx, cy), QPointF(cx, cy + sy * m))

    if sheet.nx > 1 or sheet.ny > 1:
        # Small unobtrusive registration label in top-left corner
        font = QFont("Helvetica")
        font.setPixelSize(max(8, int(6.5 * ppp)))
        painter.setFont(font)
        label = f"P.{sheet.page_index + 1}  [{sheet.tile_x + 1},{sheet.tile_y + 1} / {sheet.nx}×{sheet.ny}]"
        painter.fillRect(QRectF(2 * ppp, 2 * ppp, len(label) * 4.2 * ppp, 9 * ppp), QColor(255, 255, 255, 220))
        painter.setPen(QColor(40, 40, 40))
        painter.drawText(QRectF(3 * ppp, 2 * ppp, W, 10 * ppp), Qt.AlignLeft | Qt.AlignVCenter, label)


def print_advanced(printer: QPrinter, doc: pymupdf.Document, sheets: list[PrintSheet],
                   opts: PrintOptions, progress=None) -> bool:
    """Render planned PrintSheets onto `printer` using low-memory horizontal bands."""
    if not sheets:
        return True
    # Expand copies & collation
    if printer.supportsMultipleCopies() and printer.outputFormat() != QPrinter.PdfFormat:
        job_sheets = list(sheets)
    elif opts.collate:
        job_sheets = sheets * max(1, opts.copies)
    else:
        job_sheets = [s for s in sheets for _ in range(max(1, opts.copies))]

    painter = QPainter()
    if not painter.begin(printer):
        raise RuntimeError("Could not start the print job (is the printer available?).")
    try:
        res = printer.resolution()
        ppp = res / 72.0
        area = printer.pageLayout().paintRectPixels(res)
        W, H = float(area.width()), float(area.height())
        cancelled = (lambda: progress.wasCanceled()) if progress else (lambda: False)
        if progress:
            progress.setMaximum(len(job_sheets))

        for i, sh in enumerate(job_sheets):
            if i:
                printer.newPage()
            if progress:
                progress.setValue(i)
                progress.setLabelText(f"Printing sheet {i + 1} of {len(job_sheets)} (page {sh.page_index + 1})…")
            if cancelled():
                return False

            painter.save()
            painter.setClipRect(QRectF(0, 0, W, H))

            if sh.kind == "nup":
                for pno, (cx, cy, cw, ch) in sh.cells:
                    page = doc[pno]
                    pw, ph = page.rect.width, page.rect.height
                    cell_x, cell_y, cell_w, cell_h = cx * ppp, cy * ppp, cw * ppp, ch * ppp
                    s, rot = _fit_scale(pw, ph, cell_w, cell_h, opts.auto_rotate)
                    painter.save()
                    painter.setClipRect(QRectF(cell_x, cell_y, cell_w, cell_h))
                    if rot:
                        painter.translate(cell_x + (cell_w - ph * s) / 2 + ph * s,
                                          cell_y + (cell_h - pw * s) / 2)
                        painter.rotate(90)
                    else:
                        painter.translate(cell_x + (cell_w - pw * s) / 2,
                                          cell_y + (cell_h - ph * s) / 2)
                    ok = _paint_band_region(painter, page, page.rect, 0, 0, s, opts, cancelled)
                    painter.restore()
                    if not ok:
                        painter.restore()
                        return False
                    if opts.page_border:
                        painter.setPen(QPen(QColor(120, 120, 120), max(0.5, 0.35 * ppp)))
                        painter.setBrush(Qt.NoBrush)
                        painter.drawRect(QRectF(cell_x, cell_y, cell_w, cell_h))

            elif sh.kind == "poster" and sh.clip is not None:
                page = doc[sh.page_index]
                clip = pymupdf.Rect(*sh.clip)
                ok = _paint_band_region(painter, page, clip, 0, 0, sh.scale * ppp, opts, cancelled)
                if not ok:
                    painter.restore()
                    return False
                if opts.cut_marks:
                    _draw_poster_marks(painter, W, H, sh, ppp)

            else:  # single
                page = doc[sh.page_index]
                pw, ph = page.rect.width, page.rect.height
                d = sh.scale * ppp
                if sh.rotate90:
                    painter.translate((W - ph * d) / 2 + ph * d, (H - pw * d) / 2)
                    painter.rotate(90)
                else:
                    painter.translate((W - pw * d) / 2, (H - ph * d) / 2)
                ok = _paint_band_region(painter, page, page.rect, 0, 0, d, opts, cancelled)
                if not ok:
                    painter.restore()
                    return False

            painter.restore()
        if progress:
            progress.setValue(len(job_sheets))
        return True
    finally:
        painter.end()


# ---------------------------------------------------------------------------
# Live Preview Widget
# ---------------------------------------------------------------------------
class PrintPreviewWidget(QWidget):
    """Fast scaled live preview of the target paper sheet and planned layout."""

    def __init__(self, tab, parent=None):
        super().__init__(parent)
        self.tab = tab
        self.setMinimumSize(360, 360)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self._paper_mm = (210.0, 297.0)
        self._margins_mm = (6.0, 6.0, 6.0, 6.0)   # left, top, right, bottom
        self._sheet: PrintSheet | None = None
        self._opts = PrintOptions()
        self._img_cache: dict[tuple[int, str, bool], QPixmap] = {}

    def invalidate_cache(self):
        self._img_cache.clear()

    def set_state(self, paper_mm: tuple[float, float], margins_mm: tuple[float, float, float, float],
                  sheet: PrintSheet | None, opts: PrintOptions):
        self._paper_mm = paper_mm
        self._margins_mm = margins_mm
        self._sheet = sheet
        self._opts = opts
        self.update()

    def _preview_pixmap(self, page_index: int) -> QPixmap:
        key = (page_index, self._opts.color_mode, self._opts.include_annots)
        pm = self._img_cache.get(key)
        if pm is not None:
            return pm
        with self.tab.doc_lock:
            page = self.tab.doc[page_index]
            z = min(1.5, 900.0 / max(1.0, max(page.rect.width, page.rect.height)))
            cs = pymupdf.csGRAY if self._opts.color_mode in ("gray", "bw") else pymupdf.csRGB
            pix = page.get_pixmap(
                matrix=pymupdf.Matrix(z, z), colorspace=cs,
                alpha=False, annots=self._opts.include_annots,
            )
            pm = QPixmap.fromImage(_pix_to_qimage(pix, self._opts.color_mode))
        if len(self._img_cache) > 24:
            self._img_cache.clear()
        self._img_cache[key] = pm
        return pm

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        p.fillRect(self.rect(), QColor("#15181d"))

        pw_mm, ph_mm = max(10.0, self._paper_mm[0]), max(10.0, self._paper_mm[1])
        pad = 24.0
        avail_w = max(20.0, self.width() - pad * 2)
        avail_h = max(20.0, self.height() - pad * 2)
        px_per_mm = min(avail_w / pw_mm, avail_h / ph_mm)
        sw, sh_px = pw_mm * px_per_mm, ph_mm * px_per_mm
        sx, sy = (self.width() - sw) * 0.5, (self.height() - sh_px) * 0.5

        # Drop shadow + white sheet
        p.fillRect(QRectF(sx + 5, sy + 6, sw, sh_px), QColor(0, 0, 0, 120))
        p.fillRect(QRectF(sx, sy, sw, sh_px), QColor(255, 255, 255))
        p.setPen(QPen(QColor("#3d444d"), 1))
        p.drawRect(QRectF(sx, sy, sw, sh_px))

        ml, mt, mr, mb = self._margins_mm
        ax = sx + ml * px_per_mm
        ay = sy + mt * px_per_mm
        aw = max(1.0, (pw_mm - ml - mr) * px_per_mm)
        ah = max(1.0, (ph_mm - mt - mb) * px_per_mm)
        px_per_pt = px_per_mm * PT_TO_MM

        # Subtle printable margin guide
        p.setPen(QPen(QColor(210, 215, 222), 1, Qt.DashLine))
        p.drawRect(QRectF(ax, ay, aw, ah))

        sheet = self._sheet
        if sheet is None:
            p.setPen(QColor("#6e7681"))
            p.drawText(QRectF(sx, sy, sw, sh_px), Qt.AlignCenter, "No pages selected")
            return

        p.save()
        p.setClipRect(QRectF(ax, ay, aw, ah))

        if sheet.kind == "nup":
            for pno, (cx, cy, cw, ch) in sheet.cells:
                r = self.tab.canvas.page_rect(pno)
                pm = self._preview_pixmap(pno)
                cell_r = QRectF(ax + cx * px_per_pt, ay + cy * px_per_pt,
                                cw * px_per_pt, ch * px_per_pt)
                s, rot = _fit_scale(r.width, r.height, cell_r.width(), cell_r.height(), self._opts.auto_rotate)
                p.save()
                p.setClipRect(cell_r)
                if rot:
                    p.translate(cell_r.x() + (cell_r.width() - r.height * s) / 2 + r.height * s,
                                cell_r.y() + (cell_r.height() - r.width * s) / 2)
                    p.rotate(90)
                else:
                    p.translate(cell_r.x() + (cell_r.width() - r.width * s) / 2,
                                cell_r.y() + (cell_r.height() - r.height * s) / 2)
                p.drawPixmap(QRectF(0, 0, r.width * s, r.height * s), pm, QRectF(pm.rect()))
                p.restore()
                if self._opts.page_border:
                    p.setPen(QPen(QColor(110, 110, 110), 1))
                    p.drawRect(cell_r)

        elif sheet.kind == "poster" and sheet.clip is not None:
            r = self.tab.canvas.page_rect(sheet.page_index)
            pm = self._preview_pixmap(sheet.page_index)
            x0, y0, x1, y1 = sheet.clip
            sx_img = pm.width() / max(1.0, r.width)
            sy_img = pm.height() / max(1.0, r.height)
            src = QRectF(x0 * sx_img, y0 * sy_img, (x1 - x0) * sx_img, (y1 - y0) * sy_img)
            d = sheet.scale * px_per_pt
            dst = QRectF(ax, ay, (x1 - x0) * d, (y1 - y0) * d)
            p.drawPixmap(dst, pm, src)
            if self._opts.cut_marks:
                if sheet.overlap_pts > 0.5:
                    ov = sheet.overlap_pts * px_per_pt
                    p.setPen(QPen(QColor(230, 126, 34, 180), 1, Qt.DashLine))
                    if sheet.tile_x > 0:
                        p.drawLine(QPointF(ax + ov, ay), QPointF(ax + ov, ay + ah))
                    if sheet.tile_y > 0:
                        p.drawLine(QPointF(ax, ay + ov), QPointF(ax + aw, ay + ov))
                if sheet.nx > 1 or sheet.ny > 1:
                    lbl = f"P.{sheet.page_index + 1} [{sheet.tile_x + 1},{sheet.tile_y + 1}]"
                    p.fillRect(QRectF(ax + 4, ay + 4, 86, 18), QColor(24, 28, 34, 210))
                    p.setPen(QColor("#ffb36b"))
                    p.drawText(QRectF(ax + 8, ay + 4, 80, 18), Qt.AlignLeft | Qt.AlignVCenter, lbl)

        else:  # single
            r = self.tab.canvas.page_rect(sheet.page_index)
            pm = self._preview_pixmap(sheet.page_index)
            d = sheet.scale * px_per_pt
            if sheet.rotate90:
                p.translate(ax + (aw - r.height * d) / 2 + r.height * d,
                            ay + (ah - r.width * d) / 2)
                p.rotate(90)
            else:
                p.translate(ax + (aw - r.width * d) / 2,
                            ay + (ah - r.height * d) / 2)
            p.drawPixmap(QRectF(0, 0, r.width * d, r.height * d), pm, QRectF(pm.rect()))

        p.restore()


# ---------------------------------------------------------------------------
# Acrobat-Style Print Dialog
# ---------------------------------------------------------------------------
class PrintStudioDialog(QDialog):
    def __init__(self, tab, initial_mode: str = "fit", to_pdf: bool = False, parent=None):
        super().__init__(parent)
        self.tab = tab
        self.total_pages = len(tab.canvas._page_rects)
        self.setWindowTitle(f"Print — {os.path.basename(tab.file_path)}")
        self.resize(1020, 700)
        self._sheets: list[PrintSheet] = []
        self._sheet_idx = 0
        self._driver_printer: QPrinter | None = None
        self._driver_paper_mm: tuple[float, float] | None = None
        self._driver_margins_mm: tuple[float, float, float, float] | None = None

        root = QHBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(14)

        # ---- Left scrollable controls pane
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setFixedWidth(445)
        controls = QWidget()
        left = QVBoxLayout(controls)
        left.setContentsMargins(0, 0, 8, 0)
        left.setSpacing(10)

        left.addWidget(self._build_printer_group(to_pdf))
        left.addWidget(self._build_pages_group())
        left.addWidget(self._build_sizing_group(initial_mode))
        left.addWidget(self._build_layout_group())
        left.addStretch(1)
        scroll.setWidget(controls)
        root.addWidget(scroll)

        # ---- Right live preview pane
        right = QVBoxLayout()
        right.setSpacing(8)

        self.preview = PrintPreviewWidget(tab)
        right.addWidget(self.preview, 1)

        nav = QHBoxLayout()
        self.btn_prev = QPushButton("‹")
        self.btn_prev.setFixedWidth(34)
        self.btn_prev.clicked.connect(lambda: self._step_preview(-1))
        self.lbl_sheet = QLabel("Sheet 0 / 0")
        self.lbl_sheet.setAlignment(Qt.AlignCenter)
        self.btn_next = QPushButton("›")
        self.btn_next.setFixedWidth(34)
        self.btn_next.clicked.connect(lambda: self._step_preview(1))
        self.lbl_summary = QLabel("")
        self.lbl_summary.setStyleSheet("color: #9da7b3;")
        nav.addWidget(self.btn_prev)
        nav.addWidget(self.lbl_sheet)
        nav.addWidget(self.btn_next)
        nav.addSpacing(12)
        nav.addWidget(self.lbl_summary, 1)
        right.addLayout(nav)

        # Footer buttons
        footer = QHBoxLayout()
        footer.addStretch(1)
        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_print = QPushButton("Print")
        self.btn_print.setDefault(True)
        self.btn_print.setStyleSheet(
            "QPushButton { background-color: #e67e22; color: #ffffff; font-weight: bold; "
            "padding: 7px 26px; border-radius: 5px; border: none; }"
            "QPushButton:hover { background-color: #f39c12; }"
            "QPushButton:pressed { background-color: #d35400; }"
        )
        self.btn_print.clicked.connect(self._on_accept)
        footer.addWidget(self.btn_cancel)
        footer.addWidget(self.btn_print)
        right.addLayout(footer)

        root.addLayout(right, 1)

        self._on_printer_changed()
        self._refresh_preview()

    # ------------------------------------------------------------------ groups
    def _group_box(self, title: str) -> QGroupBox:
        gb = QGroupBox(title)
        gb.setStyleSheet(
            "QGroupBox { border: 1px solid #2d333b; border-radius: 6px; margin-top: 8px; padding-top: 8px; font-weight: 600; color: #ffb36b; }"
            "QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; }"
        )
        return gb

    def _build_printer_group(self, to_pdf: bool) -> QGroupBox:
        gb = self._group_box("Printer")
        lay = QVBoxLayout(gb)
        lay.setSpacing(6)

        row = QHBoxLayout()
        self.cmb_printer = QComboBox()
        names = list(QPrinterInfo.availablePrinterNames())
        default_name = QPrinterInfo.defaultPrinterName()
        for n in names:
            self.cmb_printer.addItem(n)
        self.cmb_printer.addItem(SAVE_TO_PDF_LABEL)
        if to_pdf:
            self.cmb_printer.setCurrentText(SAVE_TO_PDF_LABEL)
        elif default_name in names:
            self.cmb_printer.setCurrentText(default_name)
        self.cmb_printer.currentIndexChanged.connect(self._on_printer_changed)
        row.addWidget(self.cmb_printer, 1)

        self.btn_props = QPushButton("Properties…")
        self.btn_props.setToolTip(
            "Open the OS printer dialog / driver Preferences (trays, plotter rolls, stapling, quality).\n"
            "Click Print inside that dialog to apply driver settings to this job preview."
        )
        self.btn_props.clicked.connect(self._open_driver_properties)
        row.addWidget(self.btn_props)
        lay.addLayout(row)

        cp = QHBoxLayout()
        cp.addWidget(QLabel("Copies"))
        self.spn_copies = QSpinBox()
        self.spn_copies.setRange(1, 999)
        self.spn_copies.setValue(1)
        self.spn_copies.setFixedWidth(64)
        self.spn_copies.valueChanged.connect(self._refresh_preview)
        cp.addWidget(self.spn_copies)
        self.chk_collate = QCheckBox("Collate")
        self.chk_collate.setChecked(True)
        cp.addWidget(self.chk_collate)
        cp.addStretch(1)
        self.cmb_duplex = QComboBox()
        self.cmb_duplex.addItems(["Single-sided", "Double-sided (long edge)", "Double-sided (short edge)"])
        cp.addWidget(self.cmb_duplex)
        lay.addLayout(cp)
        return gb

    def _build_pages_group(self) -> QGroupBox:
        gb = self._group_box("Pages to Print")
        lay = QVBoxLayout(gb)
        lay.setSpacing(6)

        self.rb_all = QRadioButton(f"All ({self.total_pages} pages)")
        self.rb_current = QRadioButton(f"Current page (Page {self.tab.canvas.page_index + 1})")
        self.rb_range = QRadioButton("Pages:")
        self.rb_all.setChecked(True)

        range_row = QHBoxLayout()
        range_row.addWidget(self.rb_range)
        self.edt_range = QLineEdit()
        self.edt_range.setPlaceholderText(f"e.g. 1-3, 5, {self.total_pages}")
        self.edt_range.textChanged.connect(lambda _t: (self.rb_range.setChecked(True), self._refresh_preview()))
        range_row.addWidget(self.edt_range, 1)

        lay.addWidget(self.rb_all)
        lay.addWidget(self.rb_current)
        lay.addLayout(range_row)

        sub = QHBoxLayout()
        sub.addWidget(QLabel("Subset"))
        self.cmb_subset = QComboBox()
        self.cmb_subset.addItems(["All pages in range", "Odd pages only", "Even pages only"])
        self.cmb_subset.currentIndexChanged.connect(self._refresh_preview)
        sub.addWidget(self.cmb_subset, 1)
        self.chk_reverse = QCheckBox("Reverse")
        self.chk_reverse.toggled.connect(self._refresh_preview)
        sub.addWidget(self.chk_reverse)
        lay.addLayout(sub)

        for rb in (self.rb_all, self.rb_current, self.rb_range):
            rb.toggled.connect(self._refresh_preview)
        return gb

    def _build_sizing_group(self, initial_mode: str) -> QGroupBox:
        gb = self._group_box("Page Sizing & Handling")
        lay = QVBoxLayout(gb)
        lay.setSpacing(8)

        # Mode selector buttons (Size / Poster / Multiple)
        tabs = QHBoxLayout()
        tabs.setSpacing(4)
        self.mode_grp = QButtonGroup(self)
        self.mode_btns = {}
        for idx, (mid, label) in enumerate([("size", "Size"), ("poster", "Poster"), ("nup", "Multiple")]):
            b = QPushButton(label)
            b.setCheckable(True)
            b.setStyleSheet(
                "QPushButton { background: #181c22; border: 1px solid #30363d; border-radius: 5px; padding: 5px 12px; }"
                "QPushButton:checked { background: rgba(230,126,34,0.22); border-color: #e67e22; color: #ffb36b; font-weight: 600; }"
            )
            self.mode_grp.addButton(b, idx)
            tabs.addWidget(b)
            self.mode_btns[mid] = b
        lay.addLayout(tabs)

        self.stack = QStackedWidget()

        # Page 0: Size
        p_size = QWidget()
        sl = QVBoxLayout(p_size)
        sl.setContentsMargins(0, 4, 0, 0)
        sl.setSpacing(4)
        self.rb_fit = QRadioButton("Fit to printable area")
        self.rb_actual = QRadioButton("Actual size (100%)")
        self.rb_shrink = QRadioButton("Shrink oversized pages")
        self.rb_custom = QRadioButton("Custom scale:")
        self.rb_fit.setChecked(True)
        sc_row = QHBoxLayout()
        sc_row.addWidget(self.rb_custom)
        self.spn_scale = QDoubleSpinBox()
        self.spn_scale.setRange(5.0, 800.0)
        self.spn_scale.setValue(100.0)
        self.spn_scale.setSuffix(" %")
        self.spn_scale.setSingleStep(5.0)
        self.spn_scale.valueChanged.connect(lambda _v: (self.rb_custom.setChecked(True), self._refresh_preview()))
        sc_row.addWidget(self.spn_scale)
        sc_row.addStretch(1)
        self.chk_autorot = QCheckBox("Auto-rotate pages to match paper")
        self.chk_autorot.setChecked(True)
        self.chk_autorot.toggled.connect(self._refresh_preview)
        sl.addWidget(self.rb_fit)
        sl.addWidget(self.rb_actual)
        sl.addWidget(self.rb_shrink)
        sl.addLayout(sc_row)
        sl.addWidget(self.chk_autorot)
        for rb in (self.rb_fit, self.rb_actual, self.rb_shrink, self.rb_custom):
            rb.toggled.connect(self._refresh_preview)
        self.stack.addWidget(p_size)

        # Page 1: Poster (tiling large drawings)
        p_poster = QWidget()
        pl = QFormLayout(p_poster)
        pl.setContentsMargins(0, 4, 0, 0)
        self.spn_poster_scale = QDoubleSpinBox()
        self.spn_poster_scale.setRange(10.0, 400.0)
        self.spn_poster_scale.setValue(100.0)
        self.spn_poster_scale.setSuffix(" %")
        self.spn_poster_scale.valueChanged.connect(self._refresh_preview)
        pl.addRow("Tile scale", self.spn_poster_scale)

        self.spn_overlap = QDoubleSpinBox()
        self.spn_overlap.setRange(0.0, 30.0)
        self.spn_overlap.setValue(5.0)
        self.spn_overlap.setSuffix(" mm")
        self.spn_overlap.valueChanged.connect(self._refresh_preview)
        pl.addRow("Overlap", self.spn_overlap)

        self.chk_cutmarks = QCheckBox("Print cut marks & tile labels")
        self.chk_cutmarks.setChecked(True)
        self.chk_cutmarks.toggled.connect(self._refresh_preview)
        pl.addRow(self.chk_cutmarks)

        self.chk_tile_large = QCheckBox("Tile only large pages")
        self.chk_tile_large.toggled.connect(self._refresh_preview)
        pl.addRow(self.chk_tile_large)
        self.stack.addWidget(p_poster)

        # Page 2: Multiple (N-up)
        p_nup = QWidget()
        nl = QFormLayout(p_nup)
        nl.setContentsMargins(0, 4, 0, 0)
        self.cmb_nup = QComboBox()
        for label in NUP_PRESETS:
            self.cmb_nup.addItem(label)
        self.cmb_nup.addItem("Custom…")
        self.cmb_nup.setCurrentText("4 per sheet (2×2)")
        self.cmb_nup.currentIndexChanged.connect(self._on_nup_preset)
        nl.addRow("Pages / sheet", self.cmb_nup)

        cr_row = QHBoxLayout()
        self.spn_cols = QSpinBox()
        self.spn_cols.setRange(1, 8)
        self.spn_cols.setValue(2)
        self.spn_rows = QSpinBox()
        self.spn_rows.setRange(1, 8)
        self.spn_rows.setValue(2)
        self.spn_cols.valueChanged.connect(self._refresh_preview)
        self.spn_rows.valueChanged.connect(self._refresh_preview)
        cr_row.addWidget(self.spn_cols)
        cr_row.addWidget(QLabel("×"))
        cr_row.addWidget(self.spn_rows)
        cr_row.addStretch(1)
        self.nup_custom_widget = QWidget()
        self.nup_custom_widget.setLayout(cr_row)
        self.nup_custom_widget.setVisible(False)
        nl.addRow("Grid (C × R)", self.nup_custom_widget)

        self.cmb_order = QComboBox()
        self.cmb_order.addItems(["Horizontal", "Horizontal reversed", "Vertical", "Vertical reversed"])
        self.cmb_order.currentIndexChanged.connect(self._refresh_preview)
        nl.addRow("Page order", self.cmb_order)

        self.chk_border = QCheckBox("Print page border")
        self.chk_border.setChecked(True)
        self.chk_border.toggled.connect(self._refresh_preview)
        nl.addRow(self.chk_border)
        self.stack.addWidget(p_nup)

        lay.addWidget(self.stack)
        self.mode_grp.idClicked.connect(lambda i: (self.stack.setCurrentIndex(i), self._refresh_preview()))

        # Apply initial mode
        if initial_mode == "poster":
            self.mode_btns["poster"].setChecked(True)
            self.stack.setCurrentIndex(1)
        elif initial_mode == "nup":
            self.mode_btns["nup"].setChecked(True)
            self.stack.setCurrentIndex(2)
        else:
            self.mode_btns["size"].setChecked(True)
            self.stack.setCurrentIndex(0)
            if initial_mode == "actual":
                self.rb_actual.setChecked(True)
            elif initial_mode == "shrink":
                self.rb_shrink.setChecked(True)
        return gb

    def _build_layout_group(self) -> QGroupBox:
        gb = self._group_box("Paper & Output")
        form = QFormLayout(gb)
        form.setSpacing(6)

        self.cmb_paper = QComboBox()
        self.cmb_paper.addItem("Printer default")
        self.cmb_paper.addItem("Match PDF page size")
        for label, _, _ in STANDARD_PAPERS_MM:
            self.cmb_paper.addItem(label)
        self.cmb_paper.currentIndexChanged.connect(self._refresh_preview)
        form.addRow("Paper size", self.cmb_paper)

        self.cmb_orient = QComboBox()
        self.cmb_orient.addItems(["Auto", "Portrait", "Landscape"])
        self.cmb_orient.currentIndexChanged.connect(self._refresh_preview)
        form.addRow("Orientation", self.cmb_orient)

        m_row = QHBoxLayout()
        self.cmb_margins = QComboBox()
        self.cmb_margins.addItems(["Printer default", "None (0 mm)", "Narrow (5 mm)", "Normal (12 mm)", "Custom"])
        self.cmb_margins.currentIndexChanged.connect(self._on_margins_changed)
        m_row.addWidget(self.cmb_margins, 1)
        self.spn_margin = QDoubleSpinBox()
        self.spn_margin.setRange(0.0, 50.0)
        self.spn_margin.setValue(6.0)
        self.spn_margin.setSuffix(" mm")
        self.spn_margin.setVisible(False)
        self.spn_margin.valueChanged.connect(self._refresh_preview)
        m_row.addWidget(self.spn_margin)
        form.addRow("Margins", m_row)

        self.cmb_color = QComboBox()
        self.cmb_color.addItems(["Color", "Grayscale", "Black & White (CAD)"])
        self.cmb_color.currentIndexChanged.connect(self._refresh_preview)
        form.addRow("Color", self.cmb_color)

        self.cmb_quality = QComboBox()
        self.cmb_quality.addItems(["Draft (150 DPI)", "Normal (300 DPI)", "High (600 DPI)"])
        self.cmb_quality.setCurrentIndex(1)
        form.addRow("Quality", self.cmb_quality)

        self.cmb_content = QComboBox()
        self.cmb_content.addItems(["Document and markups", "Document only"])
        self.cmb_content.currentIndexChanged.connect(self._refresh_preview)
        form.addRow("Content", self.cmb_content)
        return gb

    # ------------------------------------------------------------------ state & events
    def _is_pdf_output(self) -> bool:
        return self.cmb_printer.currentText() == SAVE_TO_PDF_LABEL

    def _on_printer_changed(self):
        is_pdf = self._is_pdf_output()
        self.btn_props.setEnabled(not is_pdf)
        self.btn_print.setText("Save PDF…" if is_pdf else "Print")
        self._driver_printer = None
        self._driver_paper_mm = None
        self._driver_margins_mm = None
        if not is_pdf:
            name = self.cmb_printer.currentText()
            if name:
                p = QPrinter(QPrinterInfo.printerInfo(name), QPrinter.HighResolution)
                self._capture_driver_metrics(p)
        self._refresh_preview()

    def _capture_driver_metrics(self, printer: QPrinter):
        layout = printer.pageLayout()
        full_sz = layout.fullRect(QPageLayout.Unit.Millimeter)
        margins = layout.margins(QPageLayout.Unit.Millimeter)
        self._driver_paper_mm = (max(10.0, full_sz.width()), max(10.0, full_sz.height()))
        self._driver_margins_mm = (
            max(0.0, margins.left()), max(0.0, margins.top()),
            max(0.0, margins.right()), max(0.0, margins.bottom()),
        )

    def _open_driver_properties(self):
        """Open native OS printer dialog so driver Preferences (trays/rolls/duplex/staple) apply."""
        name = self.cmb_printer.currentText()
        if not name or name == SAVE_TO_PDF_LABEL:
            return
        if self._driver_printer is None:
            self._driver_printer = QPrinter(QPrinterInfo.printerInfo(name), QPrinter.HighResolution)
        self._driver_printer.setDocName(os.path.basename(self.tab.file_path))
        dlg = QPrintDialog(self._driver_printer, self)
        dlg.setWindowTitle(f"Printer Driver Settings — {name} (click Print to apply)")
        dlg.setOption(QAbstractPrintDialog.PrintCurrentPage, False)
        dlg.setOption(QAbstractPrintDialog.PrintPageRange, False)
        dlg.setOption(QAbstractPrintDialog.PrintCollateCopies, True)
        if dlg.exec() == QPrintDialog.Accepted:
            self._capture_driver_metrics(self._driver_printer)
            self.cmb_paper.setCurrentIndex(0)  # respect driver's chosen paper
            self.cmb_margins.setCurrentIndex(0)
            self._refresh_preview()

    def _on_nup_preset(self):
        txt = self.cmb_nup.currentText()
        if txt in NUP_PRESETS:
            c, r = NUP_PRESETS[txt]
            self.spn_cols.blockSignals(True)
            self.spn_rows.blockSignals(True)
            self.spn_cols.setValue(c)
            self.spn_rows.setValue(r)
            self.spn_cols.blockSignals(False)
            self.spn_rows.blockSignals(False)
            self.nup_custom_widget.setVisible(False)
        else:
            self.nup_custom_widget.setVisible(True)
        self._refresh_preview()

    def _on_margins_changed(self):
        self.spn_margin.setVisible(self.cmb_margins.currentText() == "Custom")
        self._refresh_preview()

    def _collect_options(self) -> PrintOptions:
        idx = self.stack.currentIndex()
        if idx == 1:
            mode = "poster"
        elif idx == 2:
            mode = "nup"
        elif self.rb_actual.isChecked():
            mode = "actual"
        elif self.rb_shrink.isChecked():
            mode = "shrink"
        elif self.rb_custom.isChecked():
            mode = "custom"
        else:
            mode = "fit"

        order_map = ["horiz", "horiz_rev", "vert", "vert_rev"]
        color_map = ["color", "gray", "bw"]
        dpi_map = [150, 300, 600]
        duplex_map = ["none", "long", "short"]

        return PrintOptions(
            mode=mode,
            scale_pct=self.spn_scale.value(),
            auto_rotate=self.chk_autorot.isChecked(),
            poster_scale_pct=self.spn_poster_scale.value(),
            overlap_mm=self.spn_overlap.value(),
            cut_marks=self.chk_cutmarks.isChecked(),
            tile_labels=self.chk_cutmarks.isChecked(),
            tile_only_large=self.chk_tile_large.isChecked(),
            nup_cols=self.spn_cols.value(),
            nup_rows=self.spn_rows.value(),
            nup_order=order_map[self.cmb_order.currentIndex()],
            page_border=self.chk_border.isChecked(),
            color_mode=color_map[self.cmb_color.currentIndex()],
            max_dpi=dpi_map[self.cmb_quality.currentIndex()],
            include_annots=(self.cmb_content.currentIndex() == 0),
            copies=self.spn_copies.value(),
            collate=self.chk_collate.isChecked(),
            duplex=duplex_map[self.cmb_duplex.currentIndex()],
        )

    def _selected_pages(self) -> list[int]:
        mode = "current" if self.rb_current.isChecked() else ("range" if self.rb_range.isChecked() else "all")
        subset = ["all", "odd", "even"][self.cmb_subset.currentIndex()]
        return resolve_pages(
            mode, self.edt_range.text(), self.tab.canvas.page_index,
            self.total_pages, subset=subset, reverse=self.chk_reverse.isChecked(),
        )

    def _effective_paper_mm(self, ref_page_idx: int) -> tuple[float, float]:
        choice = self.cmb_paper.currentText()
        if choice == "Match PDF page size":
            r = self.tab.canvas.page_rect(ref_page_idx)
            w, h = r.width * PT_TO_MM, r.height * PT_TO_MM
        elif choice == "Printer default" and self._driver_paper_mm is not None:
            w, h = self._driver_paper_mm
        else:
            w, h = (210.0, 297.0)
            for label, pw, ph in STANDARD_PAPERS_MM:
                if label == choice:
                    w, h = pw, ph
                    break

        orient = self.cmb_orient.currentText()
        if orient == "Portrait" and w > h:
            w, h = h, w
        elif orient == "Landscape" and h > w:
            w, h = h, w
        elif orient == "Auto":
            r = self.tab.canvas.page_rect(ref_page_idx)
            if r.width > r.height and h > w:
                w, h = h, w
            elif r.height > r.width and w > h:
                w, h = h, w
        return (w, h)

    def _effective_margins_mm(self) -> tuple[float, float, float, float]:
        choice = self.cmb_margins.currentText()
        if choice == "None (0 mm)":
            return (0.0, 0.0, 0.0, 0.0)
        if choice == "Narrow (5 mm)":
            return (5.0, 5.0, 5.0, 5.0)
        if choice == "Normal (12 mm)":
            return (12.0, 12.0, 12.0, 12.0)
        if choice == "Custom":
            m = self.spn_margin.value()
            return (m, m, m, m)
        if self._driver_margins_mm is not None and not self._is_pdf_output():
            return self._driver_margins_mm
        return (6.0, 6.0, 6.0, 6.0)

    def _refresh_preview(self):
        opts = self._collect_options()
        try:
            pages = self._selected_pages()
        except ValueError as exc:
            self._sheets = []
            self.lbl_sheet.setText("—")
            self.lbl_summary.setText(str(exc))
            self.preview.set_state((210.0, 297.0), (6.0, 6.0, 6.0, 6.0), None, opts)
            return

        ref_p = pages[0] if pages else self.tab.canvas.page_index
        paper_mm = self._effective_paper_mm(ref_p)
        margins_mm = self._effective_margins_mm()
        aw_pt = max(10.0, (paper_mm[0] - margins_mm[0] - margins_mm[2]) * MM_TO_PT)
        ah_pt = max(10.0, (paper_mm[1] - margins_mm[1] - margins_mm[3]) * MM_TO_PT)
        page_sizes = [(r.width, r.height) for r in self.tab.canvas._page_rects]

        self._sheets = plan_advanced_sheets(page_sizes, pages, aw_pt, ah_pt, opts)
        self._sheet_idx = max(0, min(self._sheet_idx, max(0, len(self._sheets) - 1)))
        self._update_preview_display(paper_mm, margins_mm, opts)

    def _step_preview(self, delta: int):
        if not self._sheets:
            return
        self._sheet_idx = max(0, min(self._sheet_idx + delta, len(self._sheets) - 1))
        opts = self._collect_options()
        ref_p = self._sheets[self._sheet_idx].page_index
        self._update_preview_display(self._effective_paper_mm(ref_p), self._effective_margins_mm(), opts)

    def _update_preview_display(self, paper_mm: tuple[float, float],
                                margins_mm: tuple[float, float, float, float], opts: PrintOptions):
        n = len(self._sheets)
        self.btn_prev.setEnabled(self._sheet_idx > 0)
        self.btn_next.setEnabled(self._sheet_idx < n - 1)
        if n == 0:
            self.lbl_sheet.setText("0 / 0")
            self.lbl_summary.setText("No pages to print")
            self.preview.set_state(paper_mm, margins_mm, None, opts)
            return

        sh = self._sheets[self._sheet_idx]
        self.lbl_sheet.setText(f"Sheet {self._sheet_idx + 1} / {n}")
        scale_txt = f"  •  Scale {sh.scale * 100:.1f}%" if sh.kind != "nup" else f"  •  {opts.nup_cols}×{opts.nup_rows} grid"
        self.lbl_summary.setText(f"{round(paper_mm[0])} × {round(paper_mm[1])} mm{scale_txt}")
        self.preview.set_state(paper_mm, margins_mm, sh, opts)

    def _on_accept(self):
        try:
            pages = self._selected_pages()
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid page range", str(exc))
            return
        if not pages:
            QMessageBox.information(self, "Nothing to print", "No pages match the current range and subset.")
            return
        self.accept()

    def build_printer(self, pdf_out_path: str | None = None) -> tuple[QPrinter, list[PrintSheet], PrintOptions]:
        opts = self._collect_options()
        pages = self._selected_pages()
        ref_p = pages[0]
        paper_mm = self._effective_paper_mm(ref_p)
        margins_mm = self._effective_margins_mm()

        if pdf_out_path:
            printer = QPrinter(QPrinter.HighResolution)
            printer.setOutputFormat(QPrinter.PdfFormat)
            printer.setOutputFileName(pdf_out_path)
            printer.setResolution(opts.max_dpi)
        elif self._driver_printer is not None:
            printer = self._driver_printer
        else:
            name = self.cmb_printer.currentText()
            printer = QPrinter(QPrinterInfo.printerInfo(name), QPrinter.HighResolution)

        printer.setDocName(os.path.basename(self.tab.file_path))
        printer.setCopyCount(opts.copies)
        printer.setCollateCopies(opts.collate)
        printer.setColorMode(
            QPrinter.ColorMode.GrayScale if opts.color_mode in ("gray", "bw") else QPrinter.ColorMode.Color
        )
        duplex_lookup = {
            "none": QPrinter.DuplexMode.DuplexNone,
            "long": QPrinter.DuplexMode.DuplexLongSide,
            "short": QPrinter.DuplexMode.DuplexShortSide,
        }
        printer.setDuplex(duplex_lookup[opts.duplex])

        # Only override driver QPageLayout when user picked explicit paper/margin/orientation or PDF
        override_layout = (
            bool(pdf_out_path)
            or self.cmb_paper.currentText() != "Printer default"
            or self.cmb_margins.currentText() != "Printer default"
            or self.cmb_orient.currentText() != "Auto"
        )
        if override_layout:
            pw, ph = paper_mm
            orient = QPageLayout.Orientation.Landscape if pw > ph else QPageLayout.Orientation.Portrait
            short_mm, long_mm = min(pw, ph), max(pw, ph)
            page_size = QPageSize(QSizeF(short_mm, long_mm), QPageSize.Unit.Millimeter)
            ml, mt, mr, mb = margins_mm
            layout = QPageLayout(
                page_size, orient,
                QMarginsF(ml, mt, mr, mb), QPageLayout.Unit.Millimeter,
            )
            printer.setPageLayout(layout)
        elif self._driver_printer is not None:
            pw, ph = paper_mm
            orient = QPageLayout.Orientation.Landscape if pw > ph else QPageLayout.Orientation.Portrait
            printer.setPageOrientation(orient)

        res = printer.resolution()
        area = printer.pageLayout().paintRectPixels(res)
        ppp = res / 72.0
        aw_pt = max(10.0, area.width() / ppp)
        ah_pt = max(10.0, area.height() / ppp)
        page_sizes = [(r.width, r.height) for r in self.tab.canvas._page_rects]
        sheets = plan_advanced_sheets(page_sizes, pages, aw_pt, ah_pt, opts)
        return printer, sheets, opts


# ---------------------------------------------------------------------------
# Plugin entry point
# ---------------------------------------------------------------------------
class PrintPlugin:
    def __init__(self, ctx):
        self.ctx = ctx
        win = ctx.window
        self.act_print = QAction("Print", win)
        self.act_print.setShortcut(QKeySequence.Print)
        self.act_print.setToolTip("Open Print Studio (Ctrl+P)")
        self.act_print.triggered.connect(lambda: self.print_current("fit"))
        win.addAction(self.act_print)

        btn = QToolButton(win)
        btn.setDefaultAction(self.act_print)
        btn.setPopupMode(QToolButton.MenuButtonPopup)
        menu = QMenu(btn)

        a_std = QAction("Print… (Ctrl+P)", win)
        a_std.triggered.connect(lambda: self.print_current("fit"))
        menu.addAction(a_std)

        a_poster = QAction("Poster / Tile Large Sheet…", win)
        a_poster.triggered.connect(lambda: self.print_current("poster"))
        menu.addAction(a_poster)

        a_nup = QAction("Multiple Pages per Sheet…", win)
        a_nup.triggered.connect(lambda: self.print_current("nup"))
        menu.addAction(a_nup)

        menu.addSeparator()
        a_pdf = QAction("Save as PDF (Scaled / Tiled)…", win)
        a_pdf.triggered.connect(lambda: self.print_current("fit", to_pdf=True))
        menu.addAction(a_pdf)

        btn.setMenu(menu)
        ctx.toolbar.addWidget(btn)

    def print_current(self, initial_mode: str = "fit", to_pdf: bool = False):
        tab = self.ctx.current_tab()
        if not tab:
            QMessageBox.information(self.ctx.window, "No PDF Open", "Open a PDF document first.")
            return

        dlg = PrintStudioDialog(tab, initial_mode=initial_mode, to_pdf=to_pdf, parent=self.ctx.window)
        if dlg.exec() != QDialog.Accepted:
            return

        pdf_out_path = None
        if dlg._is_pdf_output():
            base = os.path.splitext(tab.file_path)[0] + "_print.pdf"
            pdf_out_path, _ = QFileDialog.getSaveFileName(
                self.ctx.window, "Save Print Output as PDF", base, "PDF Files (*.pdf)"
            )
            if not pdf_out_path:
                return
            if not pdf_out_path.lower().endswith(".pdf"):
                pdf_out_path += ".pdf"

        printer, sheets, opts = dlg.build_printer(pdf_out_path)

        # Only bake pending unsaved edits when confirmed & printing markups (cancel keeps Undo intact)
        if opts.include_annots and tab.canvas.pending:
            tab.flush_pending()

        prog = QProgressDialog("Preparing print job…", "Cancel", 0, max(1, len(sheets)), self.ctx.window)
        prog.setWindowTitle("Printing")
        prog.setWindowModality(Qt.WindowModal)
        prog.setMinimumDuration(0)
        prog.setAutoClose(False)
        prog.setAutoReset(False)
        try:
            with tab.doc_lock:
                done = print_advanced(printer, tab.doc, sheets, opts, prog)
            prog.close()
            if done:
                msg = f"Saved PDF to {os.path.basename(pdf_out_path)}" if pdf_out_path else f"Sent {len(sheets)} sheet(s) to printer."
            else:
                msg = "Printing cancelled."
            self.ctx.status_bar.showMessage(msg)
        except Exception as exc:
            prog.close()
            QMessageBox.critical(self.ctx.window, "Print failed", str(exc))


def register(ctx):
    return PrintPlugin(ctx)
