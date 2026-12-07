"""
Turns the "pending edits" drawn on the canvas into real, Acrobat-compatible PDF annotations.

Every edit is a plain dict. Points are stored in *displayed page space* (what you see on
screen, in PDF points, after page rotation). They are converted with page.derotation_matrix
when written, so edits land in the right place on rotated pages too.
"""
import pymupdf

HIGHLIGHT_RGB = (1.0, 0.92, 0.0)


def estimate_text_rect(text: str, size: float, origin) -> pymupdf.Rect:
    lines = text.split("\n")
    width = max(len(line) for line in lines) * size * 0.58 + 10
    height = len(lines) * size * 1.35 + 8
    return pymupdf.Rect(origin[0], origin[1], origin[0] + width, origin[1] + height)


def apply_edits(doc: pymupdf.Document, edits: list[dict]) -> int:
    """Write all edits into the in-memory document. Returns how many were applied."""
    done = 0
    for ed in edits:
        page = doc[ed["page"]]
        dm = page.derotation_matrix
        color = tuple(ed["color"])
        kind = ed["kind"]
        pts = [pymupdf.Point(x, y) * dm for x, y in ed["pts"]]

        if kind == "text":
            rect = estimate_text_rect(ed["text"], ed["size"], ed["pts"][0]) * dm
            rect.normalize()
            annot = page.add_freetext_annot(
                rect, ed["text"], fontsize=ed["size"], fontname="helv",
                text_color=color, fill_color=None, rotate=page.rotation,
            )
            annot.update()

        elif kind == "highlight":
            quads = []
            for r in ed["rects"]:
                rr = pymupdf.Rect(*r) * dm
                rr.normalize()
                quads.append(rr.quad)
            annot = page.add_highlight_annot(quads=quads)
            annot.set_colors(stroke=HIGHLIGHT_RGB)
            annot.update()

        elif kind == "area_highlight":
            rr = pymupdf.Rect(pts[0], pts[1])
            rr.normalize()
            annot = page.add_rect_annot(rr)
            annot.set_colors(stroke=HIGHLIGHT_RGB, fill=HIGHLIGHT_RGB)
            annot.set_border(width=0)
            annot.set_opacity(0.35)
            annot.update()

        elif kind == "rect":
            rr = pymupdf.Rect(pts[0], pts[1])
            rr.normalize()
            annot = page.add_rect_annot(rr)
            annot.set_colors(stroke=color)
            annot.set_border(width=ed["width"])
            annot.update()

        elif kind in ("line", "arrow"):
            annot = page.add_line_annot(pts[0], pts[1])
            annot.set_colors(stroke=color)
            annot.set_border(width=ed["width"])
            if kind == "arrow":
                annot.set_line_ends(pymupdf.PDF_ANNOT_LE_NONE, pymupdf.PDF_ANNOT_LE_CLOSED_ARROW)
            annot.update()

        elif kind == "ink":
            annot = page.add_ink_annot([[(p.x, p.y) for p in pts]])
            annot.set_colors(stroke=color)
            annot.set_border(width=ed["width"])
            annot.update()

        elif kind == "image":
            rr = pymupdf.Rect(pts[0], pts[1])
            rr.normalize()
            page.insert_image(rr, filename=ed["image_path"], keep_proportion=True, overlay=True)

        else:
            continue
        done += 1
    return done
