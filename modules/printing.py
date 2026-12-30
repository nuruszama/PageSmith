"""
Printing (Ctrl+P).

Pages are rendered with PyMuPDF in horizontal bands, so even huge drawing sheets print without
needing gigabytes of RAM. Two modes:
  * Fit to paper     – each page is scaled to the printable area (auto-rotates landscape/portrait)
  * Actual size      – 100 % scale; pages larger than the paper are tiled across several sheets
"""
import math
import os

import pymupdf
from PySide6.QtCore import Qt, QRectF
from PySide6.QtGui import QAction, QImage, QKeySequence, QPainter
from PySide6.QtPrintSupport import QAbstractPrintDialog, QPrintDialog, QPrinter
from PySide6.QtWidgets import QMenu, QMessageBox, QProgressDialog, QToolButton, QApplication

MAX_PRINT_DPI = 300           # rendering resolution cap (printer may be higher; it's upsampled)
BAND_PIXELS = 8_000_000       # max pixels rendered in one go


def _qimage(pix: pymupdf.Pixmap) -> QImage:
    return QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format_RGB888).copy()


def paint_region(painter: QPainter, page: pymupdf.Page, clip: pymupdf.Rect,
                 ox: float, oy: float, dev_per_pt: float, cancelled=lambda: False) -> bool:
    """Draw `clip` (page points, display space) with its top-left at (ox, oy) device pixels."""
    z = max(0.2, min(dev_per_pt, MAX_PRINT_DPI / 72.0))      # render scale (px per pt)
    band_h = max(20.0, BAND_PIXELS / max(1.0, clip.width * z * z))
    y = clip.y0
    while y < clip.y1 - 1e-6:
        if cancelled():
            return False
        band = pymupdf.Rect(clip.x0, y, clip.x1, min(y + band_h, clip.y1))
        pix = page.get_pixmap(matrix=pymupdf.Matrix(z, z), clip=band, alpha=False)
        painter.drawImage(
            QRectF(ox, oy + (band.y0 - clip.y0) * dev_per_pt,
                   band.width * dev_per_pt, band.height * dev_per_pt),
            _qimage(pix))
        QApplication.processEvents()
        y = band.y1
    return True


def plan_sheets(doc: pymupdf.Document, pages: list[int], printable_pts: tuple[float, float], mode: str):
    """List of (page_index, tile_clip or None) — one entry per physical sheet."""
    sheets = []
    for pno in pages:
        r = doc[pno].rect
        if mode == "actual":
            tw, th = printable_pts
            # a page only ~6 % bigger than the printable area (A4 on A4 margins) is clipped, not tiled
            nx, ny = max(1, math.ceil(r.width / tw - 0.06)), max(1, math.ceil(r.height / th - 0.06))
            for ty in range(ny):
                for tx in range(nx):
                    sheets.append((pno, pymupdf.Rect(tx * tw, ty * th,
                                                     min((tx + 1) * tw, r.width), min((ty + 1) * th, r.height))))
        else:
            sheets.append((pno, None))
    return sheets


def print_pages(printer: QPrinter, doc: pymupdf.Document, pages: list[int], mode: str = "fit",
                progress=None) -> bool:
    """Renders `pages` onto `printer`. Returns False if cancelled."""
    painter = QPainter()
    if not painter.begin(printer):
        raise RuntimeError("Could not start the print job (is the printer available?).")
    try:
        res = printer.resolution()
        ppp = res / 72.0                                          # device pixels per point at 100 %
        area = printer.pageLayout().paintRectPixels(res)
        W, H = float(area.width()), float(area.height())
        sheets = plan_sheets(doc, pages, (W / ppp, H / ppp), mode)
        cancelled = (lambda: progress.wasCanceled()) if progress else (lambda: False)
        if progress:
            progress.setMaximum(len(sheets))

        for i, (pno, tile) in enumerate(sheets):
            if i:
                printer.newPage()
            if progress:
                progress.setValue(i)
                progress.setLabelText(f"Printing sheet {i + 1} of {len(sheets)} (page {pno + 1})…")
            if cancelled():
                return False
            page = doc[pno]
            pw, ph = page.rect.width, page.rect.height
            painter.save()
            painter.setClipRect(QRectF(0, 0, W, H))
            if mode == "actual":
                ok = paint_region(painter, page, tile, 0, 0, ppp, cancelled)
            else:
                # choose upright or rotated 90° — whichever prints larger
                s_up = min(W / pw, H / ph)
                s_rot = min(W / ph, H / pw)
                if s_rot > s_up * 1.02:
                    d = s_rot
                    painter.translate((W - ph * d) / 2 + ph * d, (H - pw * d) / 2)
                    painter.rotate(90)
                else:
                    d = s_up
                    painter.translate((W - pw * d) / 2, (H - ph * d) / 2)
                ok = paint_region(painter, page, page.rect, 0, 0, d, cancelled)
            painter.restore()
            if not ok:
                return False
        if progress:
            progress.setValue(len(sheets))
        return True
    finally:
        painter.end()


class PrintPlugin:
    def __init__(self, ctx):
        self.ctx = ctx
        win = ctx.window
        self.act_print = QAction("Print", win)
        self.act_print.setShortcut(QKeySequence.Print)
        self.act_print.setToolTip("Print (Ctrl+P) — fit to paper (click arrow for Actual Size tiled)")
        self.act_print.triggered.connect(lambda: self.print_current("fit"))
        win.addAction(self.act_print)

        act_actual = QAction("Print at Actual Size (tile large pages)…", win)
        act_actual.triggered.connect(lambda: self.print_current("actual"))
        act_fit = QAction("Print — Fit to Paper…", win)
        act_fit.triggered.connect(lambda: self.print_current("fit"))

        btn = QToolButton(win)
        btn.setDefaultAction(self.act_print)
        btn.setPopupMode(QToolButton.MenuButtonPopup)
        menu = QMenu(btn)
        menu.addAction(act_fit)
        menu.addAction(act_actual)
        btn.setMenu(menu)
        # sits right after the Save button on the toolbar
        ctx.toolbar.addWidget(btn)

    def print_current(self, mode: str):
        tab = self.ctx.current_tab()
        if not tab:
            QMessageBox.information(self.ctx.window, "No PDF Open", "Open a PDF document first.")
            return
        total = len(tab.canvas._page_rects)
        printer = QPrinter(QPrinter.HighResolution)
        printer.setDocName(os.path.basename(tab.file_path))
        printer.setFromTo(1, total)
        dlg = QPrintDialog(printer, self.ctx.window)
        dlg.setWindowTitle("Print — " + ("actual size" if mode == "actual" else "fit to paper"))
        dlg.setOption(QAbstractPrintDialog.PrintCurrentPage, True)
        dlg.setOption(QAbstractPrintDialog.PrintPageRange, True)
        dlg.setMinMax(1, total)
        if dlg.exec() != QPrintDialog.Accepted:
            return

        # Only bake pending edits once the user confirms printing (cancelling keeps Undo intact)
        tab.flush_pending()

        rng = printer.printRange()
        if rng == QAbstractPrintDialog.PrintRange.CurrentPage:
            pages = [tab.canvas.page_index]
        elif rng == QAbstractPrintDialog.PrintRange.PageRange:
            lo, hi = max(1, printer.fromPage()), min(total, printer.toPage() or total)
            pages = list(range(lo - 1, hi))
        else:
            pages = list(range(total))
        if printer.pageOrder() == QPrinter.LastPageFirst:
            pages.reverse()
        copies = 1 if printer.supportsMultipleCopies() else max(1, printer.copyCount())
        pages = pages * copies

        prog = QProgressDialog("Preparing…", "Cancel", 0, 1, self.ctx.window)
        prog.setWindowTitle("Printing")
        prog.setWindowModality(Qt.WindowModal)
        prog.setMinimumDuration(0)
        prog.setAutoClose(False)
        prog.setAutoReset(False)
        try:
            with tab.doc_lock:
                done = print_pages(printer, tab.doc, pages, mode, prog)
            prog.close()
            self.ctx.status_bar.showMessage(
                "Sent to printer." if done else "Printing cancelled.")
        except Exception as exc:
            prog.close()
            QMessageBox.critical(self.ctx.window, "Print failed", str(exc))


def register(ctx):
    return PrintPlugin(ctx)
