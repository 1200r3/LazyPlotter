"""Pure-Python grayscale raster canvas with PNG I/O.

Used for quick PNG previews of pages (no Cairo/Pillow needed), for the
synthetic photos in the vision tests and for font-outline rasterisation in
the TTF -> centre-line converter.  Values: 0 = black ink, 255 = white paper.
"""
from __future__ import annotations

import math
import struct
import zlib
from typing import Iterable, Sequence

Point = tuple[float, float]


class Canvas:
    def __init__(self, width: int, height: int, fill: int = 255):
        self.width = int(width)
        self.height = int(height)
        self.px = bytearray([fill]) * (self.width * self.height)

    # -------------------------------------------------------------- access
    def get(self, x: int, y: int) -> int:
        if 0 <= x < self.width and 0 <= y < self.height:
            return self.px[y * self.width + x]
        return 255

    def set(self, x: int, y: int, v: int) -> None:
        if 0 <= x < self.width and 0 <= y < self.height:
            self.px[y * self.width + x] = v

    def darken(self, x: int, y: int, coverage: float, ink: int = 0) -> None:
        if coverage <= 0 or not (0 <= x < self.width and 0 <= y < self.height):
            return
        i = y * self.width + x
        old = self.px[i]
        new = old + (ink - old) * min(1.0, coverage)
        self.px[i] = int(round(min(old, new) if ink < old else new))

    def sample_bilinear(self, x: float, y: float) -> float:
        x0, y0 = int(math.floor(x)), int(math.floor(y))
        fx, fy = x - x0, y - y0
        a = self.get(x0, y0)
        b = self.get(x0 + 1, y0)
        c = self.get(x0, y0 + 1)
        d = self.get(x0 + 1, y0 + 1)
        return (a * (1 - fx) + b * fx) * (1 - fy) + (c * (1 - fx) + d * fx) * fy

    # ------------------------------------------------------------- drawing
    def line(self, p: Point, q: Point, width: float = 1.0, ink: int = 0) -> None:
        """Anti-aliased thick segment with round caps."""
        r = max(0.5, width / 2.0)
        x0 = int(math.floor(min(p[0], q[0]) - r - 1))
        x1 = int(math.ceil(max(p[0], q[0]) + r + 1))
        y0 = int(math.floor(min(p[1], q[1]) - r - 1))
        y1 = int(math.ceil(max(p[1], q[1]) + r + 1))
        x0, y0 = max(0, x0), max(0, y0)
        x1, y1 = min(self.width - 1, x1), min(self.height - 1, y1)
        dx, dy = q[0] - p[0], q[1] - p[1]
        L2 = dx * dx + dy * dy
        W = self.width
        px = self.px
        for y in range(y0, y1 + 1):
            cy = y + 0.5
            row = y * W
            for x in range(x0, x1 + 1):
                cx = x + 0.5
                if L2 == 0:
                    d = math.hypot(cx - p[0], cy - p[1])
                else:
                    t = ((cx - p[0]) * dx + (cy - p[1]) * dy) / L2
                    t = 0.0 if t < 0 else (1.0 if t > 1 else t)
                    d = math.hypot(cx - (p[0] + t * dx), cy - (p[1] + t * dy))
                cov = r + 0.5 - d
                if cov > 0:
                    old = px[row + x]
                    new = old + (ink - old) * (1.0 if cov > 1 else cov)
                    if new < old:
                        px[row + x] = int(new)

    def polyline(self, pts: Sequence[Point], width: float = 1.0, ink: int = 0) -> None:
        if len(pts) == 1:
            self.line(pts[0], pts[0], width, ink)
        for i in range(len(pts) - 1):
            self.line(pts[i], pts[i + 1], width, ink)

    def fill_polygons(self, polys: Iterable[Sequence[Point]], ink: int = 0, rule: str = "nonzero",
                      supersample: int = 1) -> None:
        """Scan-line fill of one or more closed polygons (non-zero or even-odd)."""
        edges = []
        for poly in polys:
            n = len(poly)
            for i in range(n):
                (xa, ya), (xb, yb) = poly[i], poly[(i + 1) % n]
                if ya == yb:
                    continue
                wind = 1 if yb > ya else -1
                if ya > yb:
                    xa, ya, xb, yb = xb, yb, xa, ya
                edges.append((ya, yb, xa, (xb - xa) / (yb - ya), wind))
        if not edges:
            return
        ss = max(1, supersample)
        ymin = max(0, int(math.floor(min(e[0] for e in edges))))
        ymax = min(self.height - 1, int(math.ceil(max(e[1] for e in edges))))
        for y in range(ymin, ymax + 1):
            cover = {}
            for k in range(ss):
                sy = y + (k + 0.5) / ss
                xs = []
                for ya, yb, xa, slope, wind in edges:
                    if ya <= sy < yb:
                        xs.append((xa + (sy - ya) * slope, wind))
                xs.sort()
                w = 0
                for i, (x, wd) in enumerate(xs):
                    prev = w
                    w += wd
                    inside_before = (prev != 0) if rule == "nonzero" else (i % 2 == 1)
                    if i + 1 < len(xs):
                        inside = (w != 0) if rule == "nonzero" else (i % 2 == 0)
                        if inside:
                            xl, xr = x, xs[i + 1][0]
                            for px in range(max(0, int(math.floor(xl))), min(self.width, int(math.ceil(xr)))):
                                a = max(xl, px)
                                b = min(xr, px + 1)
                                if b > a:
                                    cover[px] = cover.get(px, 0.0) + (b - a) / ss
                    del inside_before
            for px, c in cover.items():
                self.darken(px, y, c, ink)

    # ---------------------------------------------------------------- PNG
    def to_png_bytes(self) -> bytes:
        raw = bytearray()
        W = self.width
        for y in range(self.height):
            raw.append(0)
            raw.extend(self.px[y * W:(y + 1) * W])

        def chunk(tag: bytes, data: bytes) -> bytes:
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

        ihdr = struct.pack(">IIBBBBB", self.width, self.height, 8, 0, 0, 0, 0)
        return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw), 6)) + chunk(b"IEND", b"")

    def save_png(self, path) -> None:
        with open(path, "wb") as fh:
            fh.write(self.to_png_bytes())

    @staticmethod
    def load_png(path) -> "Canvas":
        """Load an 8-bit grayscale/RGB/RGBA non-interlaced PNG (enough for our own files)."""
        with open(path, "rb") as fh:  # closed at once: Windows cannot delete a file that is still open
            data = fh.read()
        if data[:8] != b"\x89PNG\r\n\x1a\n":
            raise ValueError("not a PNG")
        pos = 8
        idat = b""
        w = h = ctype = 0
        while pos < len(data):
            n = struct.unpack(">I", data[pos:pos + 4])[0]
            tag = data[pos + 4:pos + 8]
            body = data[pos + 8:pos + 8 + n]
            pos += 12 + n
            if tag == b"IHDR":
                w, h, depth, ctype, _, _, interlace = struct.unpack(">IIBBBBB", body)
                if depth != 8 or interlace:
                    raise ValueError("only 8-bit non-interlaced PNG supported")
            elif tag == b"IDAT":
                idat += body
            elif tag == b"IEND":
                break
        bpp = {0: 1, 2: 3, 4: 2, 6: 4}[ctype]
        raw = zlib.decompress(idat)
        stride = w * bpp
        out = Canvas(w, h)
        prev = bytearray(stride)
        i = 0
        for y in range(h):
            ft = raw[i]
            line = bytearray(raw[i + 1:i + 1 + stride])
            i += 1 + stride
            for x in range(stride):
                a = line[x - bpp] if x >= bpp else 0
                b = prev[x]
                c = prev[x - bpp] if x >= bpp else 0
                if ft == 1:
                    line[x] = (line[x] + a) & 255
                elif ft == 2:
                    line[x] = (line[x] + b) & 255
                elif ft == 3:
                    line[x] = (line[x] + ((a + b) >> 1)) & 255
                elif ft == 4:
                    pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                    pred = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
                    line[x] = (line[x] + pred) & 255
            for x in range(w):
                if bpp >= 3:
                    r, g, b2 = line[x * bpp], line[x * bpp + 1], line[x * bpp + 2]
                    out.px[y * w + x] = int(0.299 * r + 0.587 * g + 0.114 * b2)
                else:
                    out.px[y * w + x] = line[x * bpp]
            prev = line
        return out


def render_page_png(page, path, px_per_mm: float = 4.0, pen_mm: float = 0.35, guides: bool = True,
                    realistic: bool = False) -> Canvas:
    """Rasterise one PageIR to a PNG preview (``realistic`` fills tapered gel-pen outlines)."""
    c = Canvas(int(page.width * px_per_mm), int(page.height * px_per_mm))
    if realistic:
        from .svg_renderer import pen_outline
    for s in page.strokes:
        pts = [(x * px_per_mm, y * px_per_mm) for x, y in s.points]
        if s.kind == "ink":
            if realistic:
                c.fill_polygons([pen_outline(pts, max(1.0, pen_mm * px_per_mm))], ink=30, supersample=3)
            else:
                c.polyline(pts, max(1.0, pen_mm * px_per_mm), 0)
        elif guides:
            c.polyline(pts, 1.0, 200)
    if path:
        c.save_png(path)
    return c


def render_region_png(page, path, region: tuple[float, float, float, float], px_per_mm: float = 12.0,
                      pen_mm: float = 0.35, realistic: bool = False) -> Canvas:
    """Zoomed preview of a page region (x0, y0, x1, y1) in mm."""
    x0, y0, x1, y1 = region
    c = Canvas(int((x1 - x0) * px_per_mm), int((y1 - y0) * px_per_mm))
    if realistic:
        from .svg_renderer import pen_outline
    for s in page.strokes:
        b = s.bbox()
        if b[2] < x0 or b[0] > x1 or b[3] < y0 or b[1] > y1:
            continue
        pts = [((x - x0) * px_per_mm, (y - y0) * px_per_mm) for x, y in s.points]
        if s.kind == "ink" and realistic:
            c.fill_polygons([pen_outline(pts, max(1.0, pen_mm * px_per_mm))], ink=30, supersample=3)
        elif s.kind == "ink":
            c.polyline(pts, max(1.0, pen_mm * px_per_mm), 0)
        else:
            c.polyline(pts, 1.0, 205)
    if path:
        c.save_png(path)
    return c
