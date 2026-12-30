"""
Text / image extraction helpers for the Select and Snapshot tools.

PyMuPDF reports word and image boxes in *unrotated* page space; the canvas shows the page after
rotation, so everything here is converted with page.rotation_matrix into DISPLAY space.
"""
import pymupdf
from PySide6.QtCore import QThread, Signal
from PySide6.QtGui import QImage

# word tuple layout used everywhere: (x0, y0, x1, y1, text, block, line, word_no)


def extract_page_text(page: pymupdf.Page) -> dict:
    rot = page.rotation_matrix
    words = []
    for w in page.get_text("words"):
        r = (pymupdf.Rect(w[:4]) * rot).normalize()
        words.append((r.x0, r.y0, r.x1, r.y1, w[4], w[5], w[6], w[7]))
    images = []
    try:
        for info in page.get_image_info(xrefs=True):
            if info.get("xref"):
                r = (pymupdf.Rect(info["bbox"]) * rot).normalize()
                images.append({"xref": info["xref"], "bbox": (r.x0, r.y0, r.x1, r.y1)})
    except Exception:
        pass
    return {"words": words, "images": images}


class TextExtractWorker(QThread):
    """Reads a page's text layer in the background so heavy drawings never freeze the UI."""
    ready = Signal(int, int, object)          # token, page_index, result dict

    def __init__(self, path: str, page_index: int, rotation: int, token: int):
        super().__init__()
        self.path, self.page_index, self.rotation, self.token = path, page_index, rotation, token

    def run(self):
        try:
            doc = pymupdf.open(self.path)
            try:
                if 0 <= self.page_index < len(doc):
                    page = doc[self.page_index]
                    page.set_rotation(self.rotation)
                    self.ready.emit(self.token, self.page_index, extract_page_text(page))
            finally:
                doc.close()
        except Exception:
            pass


def words_to_text(words: list[tuple]) -> str:
    """Joins words in reading order: spaces within a line, newlines between lines/blocks."""
    out, prev = [], None
    for w in words:
        key = (w[5], w[6])
        if prev is not None:
            out.append(" " if key == prev else "\n")
        out.append(w[4])
        prev = key
    return "".join(out)


def dist2_to_rect(px: float, py: float, w: tuple) -> float:
    dx = max(w[0] - px, 0, px - w[2])
    dy = max(w[1] - py, 0, py - w[3])
    return dx * dx + dy * dy


def pixmap_to_qimage(pix: pymupdf.Pixmap, copy: bool = True) -> QImage:
    if pix.colorspace is None or pix.colorspace.n not in (1, 3):
        pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
    if pix.colorspace.n == 1:
        pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
    fmt = QImage.Format_RGBA8888 if pix.alpha else QImage.Format_RGB888
    img = QImage(pix.samples, pix.width, pix.height, pix.stride, fmt)
    return img.copy() if copy else img


def render_region(page: pymupdf.Page, rect: pymupdf.Rect, dpi: int = 300, max_pixels: int = 40_000_000) -> QImage:
    """Renders a rectangle (display space) at the requested DPI — what 'Snapshot' copies."""
    rect = rect & page.rect
    z = dpi / 72.0
    px = rect.width * rect.height * z * z
    if px > max_pixels:
        z *= (max_pixels / px) ** 0.5
    pix = page.get_pixmap(matrix=pymupdf.Matrix(z, z), clip=rect, alpha=False)
    return pixmap_to_qimage(pix)


def embedded_image(doc: pymupdf.Document, page: pymupdf.Page, xref: int, bbox: tuple) -> QImage:
    """The original embedded picture (with transparency) or, failing that, a render of its area."""
    try:
        pix = pymupdf.Pixmap(doc, xref)
        info = doc.extract_image(xref)
        smask = info.get("smask") if info else 0
        if smask:
            pix = pymupdf.Pixmap(pix, pymupdf.Pixmap(doc, smask))
        return pixmap_to_qimage(pix)
    except Exception:
        return render_region(page, pymupdf.Rect(bbox), 200)
