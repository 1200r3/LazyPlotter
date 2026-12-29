"""Pure-Python animated GIF89a writer + "handwriting being written" animation.

Only what a README demo needs: a tiny global palette, LZW compression,
per-frame sub-rectangles (only the pixels that changed are stored), frame
delays and infinite looping.  No Pillow required.
"""
from __future__ import annotations

import struct

from .raster import Canvas

PAPER_PALETTE = [(251, 250, 245), (186, 199, 216), (96, 104, 118), (27, 36, 51)]


def quantize(v: int) -> int:
    """Grayscale (0 ink .. 255 paper) -> palette index 0..3."""
    if v >= 240:
        return 0
    if v >= 170:
        return 1
    if v >= 95:
        return 2
    return 3


def lzw_encode(indices: bytes, min_code_size: int) -> bytes:
    clear = 1 << min_code_size
    eoi = clear + 1
    code_size = min_code_size + 1
    next_code = eoi + 1
    table: dict[int, int] = {}
    out = bytearray()
    acc = 0
    nbits = 0

    def emit(code: int) -> None:
        nonlocal acc, nbits
        acc |= code << nbits
        nbits += code_size
        while nbits >= 8:
            out.append(acc & 0xFF)
            acc >>= 8
            nbits -= 8

    emit(clear)
    if not indices:
        emit(eoi)
        if nbits:
            out.append(acc & 0xFF)
        return bytes(out)
    prefix = indices[0]
    for px in indices[1:]:
        key = (prefix << 8) | px
        code = table.get(key)
        if code is not None:
            prefix = code
            continue
        emit(prefix)
        table[key] = next_code
        next_code += 1
        if next_code > (1 << code_size) and code_size < 12:
            code_size += 1
        if next_code >= 4095:
            emit(clear)
            table.clear()
            code_size = min_code_size + 1
            next_code = eoi + 1
        prefix = px
    emit(prefix)
    emit(eoi)
    if nbits:
        out.append(acc & 0xFF)
    return bytes(out)


def _sub_blocks(data: bytes) -> bytes:
    out = bytearray()
    for i in range(0, len(data), 255):
        chunk = data[i:i + 255]
        out.append(len(chunk))
        out += chunk
    out.append(0)
    return bytes(out)


class GifWriter:
    def __init__(self, width: int, height: int, palette=PAPER_PALETTE, loop: int = 0):
        self.w, self.h = width, height
        n = 1
        while (1 << n) < len(palette):
            n += 1
        self.bits = max(1, n)
        pal = list(palette) + [(0, 0, 0)] * ((1 << self.bits) - len(palette))
        self.buf = bytearray(b"GIF89a")
        self.buf += struct.pack("<HHBBB", width, height, 0x80 | ((self.bits - 1) << 4) | (self.bits - 1), 0, 0)
        for r, g, b in pal:
            self.buf += bytes((r, g, b))
        self.buf += b"\x21\xff\x0bNETSCAPE2.0\x03\x01" + struct.pack("<H", loop) + b"\x00"
        self.frames = 0

    def add_frame(self, indices: bytes, x: int, y: int, w: int, h: int, delay_cs: int) -> None:
        self.buf += b"\x21\xf9\x04" + bytes((0x04,)) + struct.pack("<H", max(0, delay_cs)) + b"\x00\x00"
        self.buf += b"\x2c" + struct.pack("<HHHHB", x, y, w, h, 0)
        mcs = max(2, self.bits)
        self.buf.append(mcs)
        self.buf += _sub_blocks(lzw_encode(indices, mcs))
        self.frames += 1

    def finish(self) -> bytes:
        return bytes(self.buf) + b"\x3b"


def lines_region(page, n_lines: int, pad: float = 2.5, side: float = 4.0):
    """``(view, region)`` for the first ``n_lines`` layout lines of ``page`` (title included).

    The crop is the ink bounding box of those lines plus ``pad`` mm above and
    below (left/right: at least the text block plus ``side`` mm), so no line is
    cut in half whatever the headings and display formulas do to the line
    spacing; ``view`` holds only their ink plus the page's ruling, so no
    fragment of the next line shows at the bottom edge."""
    from types import SimpleNamespace

    def line_of(s):
        return page.glyphs[s.glyph].line if s.glyph >= 0 else s.line

    ink = [s for s in page.strokes if s.kind == "ink" and s.points and line_of(s) >= 0]
    keep = set(sorted({line_of(s) for s in ink})[:max(1, n_lines)])
    ink = [s for s in ink if line_of(s) in keep]
    if not ink:
        return page, (0.0, 0.0, page.width, page.height)
    xs = [x for s in ink for x, _ in s.points]
    ys = [y for s in ink for _, y in s.points]
    m = page.background.get("margins", [20.0, 22.0, 18.0, 18.0])
    region = (max(0.0, min(m[0] - side, min(xs) - pad)), max(0.0, min(ys) - pad),
              min(page.width, max(page.width - m[2] + side, max(xs) + pad)), min(page.height, max(ys) + pad))
    view = SimpleNamespace(strokes=[s for s in page.strokes if s.kind != "ink"] + ink,
                           width=page.width, height=page.height)
    return view, region


def animate_page_region(page, region, px_per_mm: float = 3.5, strokes_per_frame: int = 4, delay_cs: int = 6,
                        hold_cs: int = 250, pen_mm: float = 0.45, max_frames: int = 400) -> bytes:
    """Animated GIF of a page region being handwritten (gel-pen look, writing order)."""
    from .svg_renderer import pen_outline

    x0, y0, x1, y1 = region
    W, H = int((x1 - x0) * px_per_mm), int((y1 - y0) * px_per_mm)
    canvas = Canvas(W, H, 255)

    def tp(pts):
        return [((x - x0) * px_per_mm, (y - y0) * px_per_mm) for x, y in pts]

    def inside(s):
        b = s.bbox()
        return b[2] >= x0 and b[0] <= x1 and b[3] >= y0 and b[1] <= y1

    for s in page.strokes:
        if s.kind != "ink" and inside(s):
            canvas.polyline(tp(s.points), 1.0, 200)
    ink = [s for s in page.strokes if s.kind == "ink" and inside(s)]
    step = max(strokes_per_frame, (len(ink) + max_frames - 1) // max_frames)
    gif = GifWriter(W, H)
    prev = bytes(quantize(v) for v in canvas.px)
    gif.add_frame(prev, 0, 0, W, H, delay_cs * 4)
    for i in range(0, len(ink), step):
        for s in ink[i:i + step]:
            canvas.fill_polygons([pen_outline(tp(s.points), max(1.0, pen_mm * px_per_mm * s.weight))], ink=30,
                                 supersample=2)
        cur = bytes(quantize(v) for v in canvas.px)
        xs, ys = [], []
        for yy in range(H):
            row = yy * W
            if cur[row:row + W] != prev[row:row + W]:
                ys.append(yy)
                seg_a, seg_b = cur[row:row + W], prev[row:row + W]
                xs.extend(k for k in range(W) if seg_a[k] != seg_b[k])
        last = i + step >= len(ink)
        if ys:
            bx0, bx1, by0, by1 = min(xs), max(xs), min(ys), max(ys)
            sub = b"".join(cur[yy * W + bx0:yy * W + bx1 + 1] for yy in range(by0, by1 + 1))
            gif.add_frame(sub, bx0, by0, bx1 - bx0 + 1, by1 - by0 + 1, hold_cs if last else delay_cs)
        prev = cur
    return gif.finish()
