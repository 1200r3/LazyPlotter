"""Four corner fiducials -> page homography (pure Python, optional OpenCV ArUco).

Marker format (pure-Python path): a 6x6 cell square - black outer ring plus a
4x4 inner bit pattern.  The four codes below were chosen by a deterministic
search so that every code differs from every rotation of every code (itself
included) in >= 6 bits, which makes the ID *and* the orientation unambiguous.

If ``cv2.aruco`` is importable, :func:`detect_markers_cv2` uses real ArUco
``DICT_4X4_50`` markers 0..3 instead (print them with OpenCV); the homography
maths below is shared by both paths.
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field

from ..raster import Canvas
from .homography import Mat, apply, find_homography, inv3, reprojection_errors, rms

CODES = {
    0: "0100111000010101",
    1: "0001101001111111",
    2: "0110010101001110",
    3: "0110001110010000",
}


def _bits(code: str) -> tuple[int, ...]:
    return tuple(int(c) for c in code)


def _rot(bits):
    g = [bits[i * 4:(i + 1) * 4] for i in range(4)]
    return tuple(g[3 - j][i] for i in range(4) for j in range(4))


@dataclass
class PageLayout:
    """Where the four markers are printed (page mm, y down)."""

    width: float = 210.0
    height: float = 297.0
    size: float = 18.0  # marker edge length (mm)
    inset: float = 8.0  # distance from the page edge to the marker's outer edge

    def marker_origin(self, mid: int) -> tuple[float, float]:
        s, i = self.size, self.inset
        return {0: (i, i), 1: (self.width - i - s, i), 2: (self.width - i - s, self.height - i - s),
                3: (i, self.height - i - s)}[mid]

    def marker_corners(self, mid: int) -> list[tuple[float, float]]:
        x, y = self.marker_origin(mid)
        s = self.size
        return [(x, y), (x + s, y), (x + s, y + s), (x, y + s)]  # TL TR BR BL


@dataclass
class Marker:
    id: int
    corners: list[tuple[float, float]]  # image px, canonical TL TR BR BL
    bit_errors: int = 0


@dataclass
class PageFit:
    H: Mat  # image px -> page mm
    markers: list[Marker]
    rms_mm: float
    max_mm: float
    residuals_mm: list[float] = field(default_factory=list)

    def to_page(self, p):
        return apply(self.H, p)


# ------------------------------------------------------------------ drawing
def draw_marker(c: Canvas, mid: int, x_px: float, y_px: float, size_px: float) -> None:
    cell = size_px / 6.0
    bits = _bits(CODES[mid])
    for r in range(6):
        for col in range(6):
            black = r in (0, 5) or col in (0, 5) or bits[(r - 1) * 4 + (col - 1)] == 1
            if black:
                x0, y0 = x_px + col * cell, y_px + r * cell
                c.fill_polygons([[(x0, y0), (x0 + cell, y0), (x0 + cell, y0 + cell), (x0, y0 + cell)]], ink=0)


def draw_page_markers(c: Canvas, layout: PageLayout, px_per_mm: float) -> None:
    for mid in CODES:
        x, y = layout.marker_origin(mid)
        draw_marker(c, mid, x * px_per_mm, y * px_per_mm, layout.size * px_per_mm)


def marker_sheet_svg(layout: PageLayout | None = None) -> str:
    """Printable A4 SVG with the four corner markers (print at 100 % scale)."""
    layout = layout or PageLayout()
    out = [f"<svg xmlns='http://www.w3.org/2000/svg' width='{layout.width}mm' height='{layout.height}mm' "
           f"viewBox='0 0 {layout.width} {layout.height}'><rect width='100%' height='100%' fill='#fff'/>"]
    cell = layout.size / 6
    for mid in CODES:
        x, y = layout.marker_origin(mid)
        bits = _bits(CODES[mid])
        for r in range(6):
            for col in range(6):
                if r in (0, 5) or col in (0, 5) or bits[(r - 1) * 4 + (col - 1)]:
                    out.append(f"<rect x='{x + col * cell:.3f}' y='{y + r * cell:.3f}' width='{cell:.3f}' "
                               f"height='{cell:.3f}' fill='#000'/>")
    out.append(f"<text x='{layout.width / 2}' y='{layout.inset + 6}' text-anchor='middle' font-size='3.5' "
               f"font-family='sans-serif'>sciscribe calibration sheet - print at 100% - markers {layout.size} mm</text>")
    out.append("</svg>")
    return "\n".join(out)


# ---------------------------------------------------------------- detection
def otsu(c: Canvas) -> int:
    hist = [0] * 256
    for v in c.px:
        hist[v] += 1
    total = len(c.px)
    sum_all = sum(i * h for i, h in enumerate(hist))
    best, thr = -1.0, 128
    wb = sb = 0
    for t in range(256):
        wb += hist[t]
        if wb == 0:
            continue
        wf = total - wb
        if wf == 0:
            break
        sb += t * hist[t]
        mb, mf = sb / wb, (sum_all - sb) / wf
        var = wb * wf * (mb - mf) ** 2
        if var > best:
            best, thr = var, t
    return thr


def _components(c: Canvas, thr: int, min_area: int, max_area: int) -> list[list[int]]:
    W, H = c.width, c.height
    dark = bytearray(1 if v <= thr else 0 for v in c.px)
    seen = bytearray(W * H)
    comps = []
    for start in range(W * H):
        if not dark[start] or seen[start]:
            continue
        q = deque([start])
        seen[start] = 1
        comp = []
        while q:
            i = q.popleft()
            comp.append(i)
            x, y = i % W, i // W
            for j in (i - 1 if x > 0 else -1, i + 1 if x < W - 1 else -1, i - W if y > 0 else -1,
                      i + W if y < H - 1 else -1):
                if j >= 0 and dark[j] and not seen[j]:
                    seen[j] = 1
                    q.append(j)
        if min_area <= len(comp) <= max_area:
            comps.append(comp)
    return comps


def _hull(points):
    pts = sorted(set(points))
    if len(pts) <= 2:
        return pts

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower, upper = [], []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def _quad_from_hull(hull):
    """Four corners: farthest pair = one diagonal, farthest from it on each side = the other."""
    best = (0.0, None, None)
    for i in range(len(hull)):
        for j in range(i + 1, len(hull)):
            d = (hull[i][0] - hull[j][0]) ** 2 + (hull[i][1] - hull[j][1]) ** 2
            if d > best[0]:
                best = (d, hull[i], hull[j])
    _, a, b = best
    if a is None:
        return None

    def side(p):
        return (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0])

    pos = max(hull, key=side)
    neg = min(hull, key=side)
    if side(pos) <= 0 or side(neg) >= 0:
        return None
    quad = [a, pos, b, neg]
    # order clockwise on screen starting from the top-left-most
    cx = sum(p[0] for p in quad) / 4
    cy = sum(p[1] for p in quad) / 4
    quad.sort(key=lambda p: math.atan2(p[1] - cy, p[0] - cx))
    return quad


def _fit_line(pts):
    n = len(pts)
    mx = sum(p[0] for p in pts) / n
    my = sum(p[1] for p in pts) / n
    sxx = sum((p[0] - mx) ** 2 for p in pts)
    syy = sum((p[1] - my) ** 2 for p in pts)
    sxy = sum((p[0] - mx) * (p[1] - my) for p in pts)
    ang = 0.5 * math.atan2(2 * sxy, sxx - syy)
    return (mx, my), (math.cos(ang), math.sin(ang))


def _intersect(l1, l2):
    (p, d), (q, e) = l1, l2
    den = d[0] * e[1] - d[1] * e[0]
    if abs(den) < 1e-12:
        return None
    t = ((q[0] - p[0]) * e[1] - (q[1] - p[1]) * e[0]) / den
    return (p[0] + t * d[0], p[1] + t * d[1])


def _refine(quad, boundary):
    """Sub-pixel corners: least-squares line per edge through boundary pixel centres."""
    lines = []
    for k in range(4):
        a, b = quad[k], quad[(k + 1) % 4]
        L = math.hypot(b[0] - a[0], b[1] - a[1]) or 1.0
        nx, ny = -(b[1] - a[1]) / L, (b[0] - a[0]) / L
        sel = []
        for p in boundary:
            t = ((p[0] - a[0]) * (b[0] - a[0]) + (p[1] - a[1]) * (b[1] - a[1])) / (L * L)
            if 0.12 < t < 0.88 and abs((p[0] - a[0]) * nx + (p[1] - a[1]) * ny) < 2.0:
                sel.append(p)
        if len(sel) < 4:
            return quad
        lines.append(_fit_line(sel))
    # the dark boundary pixels' centres lie ~half a pixel inside the true edge: push each line outwards
    cx = sum(p[0] for p in quad) / 4
    cy = sum(p[1] for p in quad) / 4
    shifted = []
    for (px, py), (dx, dy) in lines:
        nx, ny = -dy, dx
        if (px - cx) * nx + (py - cy) * ny < 0:
            nx, ny = -nx, -ny
        shifted.append(((px + 0.5 * nx, py + 0.5 * ny), (dx, dy)))
    out = []
    for k in range(4):
        x = _intersect(shifted[k - 1], shifted[k])
        if x is None:
            return quad
        out.append(x)
    return out


def _decode(c: Canvas, quad, thr: int):
    """Return (id, rotation, bit_errors) or None."""
    unit = [(0, 0), (6, 0), (6, 6), (0, 6)]
    Hc = find_homography(unit, quad, refine=False)
    samples = []
    for r in range(6):
        row = []
        for col in range(6):
            x, y = apply(Hc, (col + 0.5, r + 0.5))
            row.append(1 if c.sample_bilinear(x - 0.5, y - 0.5) <= thr else 0)
        samples.append(row)
    border = [samples[0][i] for i in range(6)] + [samples[5][i] for i in range(6)] + \
             [samples[i][0] for i in range(6)] + [samples[i][5] for i in range(6)]
    if sum(border) < len(border) - 2:
        return None
    bits = tuple(samples[r][col] for r in range(1, 5) for col in range(1, 5))
    best = None
    for mid, code in CODES.items():
        ref = _bits(code)
        for rot in range(4):
            err = sum(a != b for a, b in zip(bits, ref))
            if best is None or err < best[2]:
                best = (mid, rot, err)
            ref = _rot(ref)
    if best and best[2] <= 2:
        return best
    return None


def detect_markers(c: Canvas, min_area: int = 120, max_frac: float = 0.05) -> list[Marker]:
    thr = otsu(c)
    W = c.width
    found: dict[int, Marker] = {}
    for comp in _components(c, thr, min_area, int(max_frac * c.width * c.height)):
        sset = set(comp)
        pts = [(i % W, i // W) for i in comp]
        boundary = [(x + 0.5, y + 0.5) for (x, y), i in zip(pts, comp)
                    if (i - 1) not in sset or (i + 1) not in sset or (i - W) not in sset or (i + W) not in sset]
        hull = _hull([(x + 0.5, y + 0.5) for x, y in pts])
        quad = _quad_from_hull(hull)
        if quad is None:
            continue
        sides = [math.hypot(quad[k][0] - quad[(k + 1) % 4][0], quad[k][1] - quad[(k + 1) % 4][1]) for k in range(4)]
        if min(sides) < 8 or max(sides) / max(min(sides), 1e-6) > 2.5:
            continue
        quad = _refine(quad, boundary)
        dec = _decode(c, quad, thr)
        if dec is None:
            continue
        mid, rot, err = dec
        # rotate so that corners follow the marker's own TL TR BR BL
        ordered = quad[rot:] + quad[:rot] if rot else quad
        m = Marker(mid, [(float(x), float(y)) for x, y in ordered], err)
        if mid not in found or err < found[mid].bit_errors:
            found[mid] = m
    return [found[k] for k in sorted(found)]


def detect_markers_cv2(gray_array):  # pragma: no cover - only with OpenCV installed
    """OpenCV ArUco path (DICT_4X4_50 ids 0..3). Returns the same Marker objects."""
    import cv2  # type: ignore

    dic = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50)
    if hasattr(cv2.aruco, "ArucoDetector"):
        corners, ids, _ = cv2.aruco.ArucoDetector(dic, cv2.aruco.DetectorParameters()).detectMarkers(gray_array)
    else:
        corners, ids, _ = cv2.aruco.detectMarkers(gray_array, dic)
    out = []
    if ids is not None:
        for cs, mid in zip(corners, ids.flatten()):
            if int(mid) in CODES:
                out.append(Marker(int(mid), [(float(x), float(y)) for x, y in cs.reshape(4, 2)], 0))
    return sorted(out, key=lambda m: m.id)


def fit_page(markers: list[Marker], layout: PageLayout | None = None) -> PageFit:
    layout = layout or PageLayout()
    if len(markers) < 2:
        raise ValueError(f"need at least 2 markers (found {len(markers)}); 4 recommended")
    src, dst = [], []
    for m in markers:
        src.extend(m.corners)
        dst.extend(layout.marker_corners(m.id))
    H = find_homography(src, dst)
    res = reprojection_errors(H, src, dst)
    return PageFit(H, markers, rms(res), max(res), res)


def rectify(c: Canvas, fit: PageFit, layout: PageLayout | None = None, px_per_mm: float = 3.0) -> Canvas:
    """Top-down image of the page (page mm -> image px through the inverse homography)."""
    layout = layout or PageLayout()
    Hinv = inv3(fit.H)
    out = Canvas(int(layout.width * px_per_mm), int(layout.height * px_per_mm))
    k = 1.0 / px_per_mm
    for y in range(out.height):
        for x in range(out.width):
            sx, sy = apply(Hinv, ((x + 0.5) * k, (y + 0.5) * k))
            out.px[y * out.width + x] = int(c.sample_bilinear(sx - 0.5, sy - 0.5))
    return out
