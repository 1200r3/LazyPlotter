"""Zero-dependency multi-page *vector* PDF writer for :class:`DocumentIR`.

Each PageIR becomes one PDF page of the same physical size.  Content streams
are Flate-compressed; coordinates stay in millimetres through a single
``cm`` transform (y flipped), so the PDF is a faithful, infinitely zoomable
copy of the IR - the same strokes the plotter draws.
"""
from __future__ import annotations

import time
import zlib

from .ir import INK, DocumentIR
from .svg_renderer import _hash01, pen_outline

MM = 72.0 / 25.4


def _n(v: float) -> str:
    s = f"{v:.3f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def _rgb(hexcol: str) -> str:
    h = hexcol.lstrip("#")
    r, g, b = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
    return f"{_n(r)} {_n(g)} {_n(b)}"


def _page_content(page, mode: str, show_guides: bool, stroke_width: float | None, ink_color: str | None) -> bytes:
    out: list[str] = []
    # mm, y-down -> PDF points, y-up
    out.append(f"{_n(MM)} 0 0 {_n(-MM)} 0 {_n(page.height * MM)} cm")
    out.append("1 J 1 j")
    if mode == "realistic":
        out.append(f"{_rgb('#fbfaf5')} rg 0 0 {_n(page.width)} {_n(page.height)} re f")
    if show_guides:
        guides = [s for s in page.strokes if s.kind != INK]
        if guides:
            out.append(f"{_rgb('#9fb8d8' if mode == 'realistic' else '#b8d4e8')} RG "
                       f"{_n(0.18 if mode == 'realistic' else 0.12)} w")
            for s in guides:
                pts = s.points
                out.append(f"{_n(pts[0][0])} {_n(pts[0][1])} m " + " ".join(f"{_n(x)} {_n(y)} l" for x, y in pts[1:]) + " S")
    ink = [s for s in page.strokes if s.kind == INK and s.points]
    if mode == "engineering":
        out.append(f"{_rgb(ink_color or '#111111')} RG {_n(stroke_width or 0.3)} w")
        for s in ink:
            pts = s.points
            if len(pts) == 1:
                pts = [pts[0], (pts[0][0] + 0.01, pts[0][1])]
            out.append(f"{_n(pts[0][0])} {_n(pts[0][1])} m " + " ".join(f"{_n(x)} {_n(y)} l" for x, y in pts[1:]) + " S")
    else:
        base = ink_color or "#1b2433"
        sw = stroke_width or 0.42
        out.append(f"{_rgb(base)} rg")
        for s in ink:
            poly = pen_outline(s.points, sw * s.weight)
            tone = 0.86 + 0.14 * _hash01(s.points[0][0], s.points[-1][1])
            # emulate per-stroke ink density by mixing towards the paper colour
            r, g, b = (int(base.lstrip("#")[i:i + 2], 16) / 255 for i in (0, 2, 4))
            pr, pg, pb = 0.984, 0.980, 0.961
            col = (r * tone + pr * (1 - tone), g * tone + pg * (1 - tone), b * tone + pb * (1 - tone))
            out.append(f"{_n(col[0])} {_n(col[1])} {_n(col[2])} rg")
            out.append(f"{_n(poly[0][0])} {_n(poly[0][1])} m " + " ".join(f"{_n(x)} {_n(y)} l" for x, y in poly[1:]) + " h f")
    return "\n".join(out).encode("ascii")


def _pdf_string(s: str) -> str:
    try:
        s.encode("latin-1")
        esc = s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        return f"({esc})"
    except UnicodeEncodeError:
        data = b"\xfe\xff" + s.encode("utf-16-be")
        return "<" + data.hex().upper() + ">"


def render_pdf(doc: DocumentIR, mode: str = "engineering", show_guides: bool = True, title: str = "sciscribe",
               stroke_width: float | None = None, ink_color: str | None = None, compress: bool = True) -> bytes:
    if mode not in ("engineering", "realistic"):
        raise ValueError(f"unknown PDF mode {mode!r}")
    objects: list[bytes] = []

    def add(obj: bytes) -> int:
        objects.append(obj)
        return len(objects)

    catalog_id = add(b"")  # placeholder 1
    pages_id = add(b"")  # placeholder 2
    page_ids = []
    for page in doc.pages:
        content = _page_content(page, mode, show_guides, stroke_width, ink_color)
        if compress:
            data = zlib.compress(content, 9)
            stream = f"<< /Length {len(data)} /Filter /FlateDecode >>\nstream\n".encode() + data + b"\nendstream"
        else:
            stream = f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"\nendstream"
        content_id = add(stream)
        page_ids.append(add(
            f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 {_n(page.width * MM)} {_n(page.height * MM)}] "
            f"/Contents {content_id} 0 R /Resources << >> >>".encode()))
    objects[pages_id - 1] = f"<< /Type /Pages /Kids [{' '.join(f'{i} 0 R' for i in page_ids)}] /Count {len(page_ids)} >>".encode()
    objects[catalog_id - 1] = f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode()
    stamp = time.strftime("D:%Y%m%d%H%M%S")
    info_id = add(f"<< /Title {_pdf_string(title)} /Producer (sciscribe) /Creator (sciscribe {mode}) "
                  f"/CreationDate ({stamp}) >>".encode())
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R /Info {info_id} 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def write_pdf(doc: DocumentIR, path, **kw) -> bytes:
    data = render_pdf(doc, **kw)
    with open(path, "wb") as fh:
        fh.write(data)
    return data


def read_pdf_summary(data: bytes) -> dict:
    """Tiny structural reader used by the tests (page count, media boxes, stream sanity)."""
    import re

    pages = re.findall(rb"/Type /Page /Parent", data)
    boxes = re.findall(rb"/MediaBox \[0 0 ([\d.]+) ([\d.]+)\]", data)
    xref_pos = int(re.search(rb"startxref\n(\d+)", data).group(1))
    streams = []
    for m in re.finditer(rb"<< /Length (\d+)( /Filter /FlateDecode)? >>\nstream\n", data):
        n = int(m.group(1))
        raw = data[m.end():m.end() + n]
        streams.append(zlib.decompress(raw) if m.group(2) else raw)
    return {"pages": len(pages), "media_boxes": [(float(a), float(b)) for a, b in boxes],
            "xref_ok": data[xref_pos:xref_pos + 4] == b"xref", "streams": streams}
