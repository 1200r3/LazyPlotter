"""Small, dependency-free 2-D geometry toolkit (polylines, curves, affine maps).

All functions work on plain ``(x, y)`` float tuples so that the whole engine
stays pure-Python and portable (no numpy required).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Sequence

Point = tuple[float, float]


# --------------------------------------------------------------------------
# basic vector helpers
# --------------------------------------------------------------------------
def dist(a: Point, b: Point) -> float:
    return math.hypot(b[0] - a[0], b[1] - a[1])


def lerp(a: Point, b: Point, t: float) -> Point:
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)


def polyline_length(pts: Sequence[Point]) -> float:
    return sum(dist(pts[i], pts[i + 1]) for i in range(len(pts) - 1))


def bbox(points: Iterable[Point]) -> tuple[float, float, float, float]:
    xs: list[float] = []
    ys: list[float] = []
    for x, y in points:
        xs.append(x)
        ys.append(y)
    if not xs:
        return (0.0, 0.0, 0.0, 0.0)
    return (min(xs), min(ys), max(xs), max(ys))


def union_bbox(boxes: Iterable[tuple[float, float, float, float]]):
    boxes = list(boxes)
    if not boxes:
        return (0.0, 0.0, 0.0, 0.0)
    return (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))


# --------------------------------------------------------------------------
# curve flattening
# --------------------------------------------------------------------------
def flatten_quad(p0: Point, p1: Point, p2: Point, tol: float = 2.0) -> list[Point]:
    """Quadratic Bezier -> polyline (excluding p0)."""
    est = dist(p0, p1) + dist(p1, p2)
    n = max(2, min(64, int(math.ceil(math.sqrt(est / max(tol, 1e-9)) * 1.2))))
    out = []
    for i in range(1, n + 1):
        t = i / n
        a = lerp(p0, p1, t)
        b = lerp(p1, p2, t)
        out.append(lerp(a, b, t))
    return out


def flatten_cubic(p0: Point, p1: Point, p2: Point, p3: Point, tol: float = 2.0) -> list[Point]:
    """Cubic Bezier -> polyline (excluding p0)."""
    est = dist(p0, p1) + dist(p1, p2) + dist(p2, p3)
    n = max(3, min(96, int(math.ceil(math.sqrt(est / max(tol, 1e-9)) * 1.5))))
    out = []
    for i in range(1, n + 1):
        t = i / n
        mt = 1 - t
        x = mt ** 3 * p0[0] + 3 * mt * mt * t * p1[0] + 3 * mt * t * t * p2[0] + t ** 3 * p3[0]
        y = mt ** 3 * p0[1] + 3 * mt * mt * t * p1[1] + 3 * mt * t * t * p2[1] + t ** 3 * p3[1]
        out.append((x, y))
    return out


def ellipse_point(cx: float, cy: float, rx: float, ry: float, deg: float, rot_deg: float = 0.0) -> Point:
    a = math.radians(deg)
    x, y = rx * math.cos(a), ry * math.sin(a)
    if rot_deg:
        r = math.radians(rot_deg)
        x, y = x * math.cos(r) - y * math.sin(r), x * math.sin(r) + y * math.cos(r)
    return (cx + x, cy + y)


def flatten_arc(cx: float, cy: float, rx: float, ry: float, a0: float, a1: float,
                tol: float = 2.0, rot_deg: float = 0.0) -> list[Point]:
    """Elliptical arc from angle a0 to a1 (degrees, y-down: +90 = downwards).

    Includes the start point.  Increasing angles run clockwise on screen.
    """
    span = math.radians(abs(a1 - a0))
    r = max(rx, ry, 1e-9)
    step = 2 * math.acos(max(-1.0, min(1.0, 1 - tol / r))) if tol < r else math.pi / 4
    n = max(4, min(256, int(math.ceil(span / max(step, 1e-3)))))
    return [ellipse_point(cx, cy, rx, ry, a0 + (a1 - a0) * i / n, rot_deg) for i in range(n + 1)]


# --------------------------------------------------------------------------
# polyline processing
# --------------------------------------------------------------------------
def rdp(points: Sequence[Point], eps: float) -> list[Point]:
    """Iterative Ramer-Douglas-Peucker simplification (keeps endpoints)."""
    n = len(points)
    if n < 3 or eps <= 0:
        return list(points)
    keep = [False] * n
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        i, j = stack.pop()
        ax, ay = points[i]
        bx, by = points[j]
        dx, dy = bx - ax, by - ay
        seg2 = dx * dx + dy * dy
        best, idx = -1.0, -1
        for k in range(i + 1, j):
            px, py = points[k]
            if seg2 == 0:
                d = math.hypot(px - ax, py - ay)
            else:
                t = ((px - ax) * dx + (py - ay) * dy) / seg2
                t = max(0.0, min(1.0, t))
                d = math.hypot(px - (ax + t * dx), py - (ay + t * dy))
            if d > best:
                best, idx = d, k
        if best > eps and idx > 0:
            keep[idx] = True
            stack.append((i, idx))
            stack.append((idx, j))
    return [p for p, k in zip(points, keep) if k]


def dedupe(points: Sequence[Point], min_step: float = 1e-6) -> list[Point]:
    out: list[Point] = []
    for p in points:
        if not out or dist(out[-1], p) > min_step:
            out.append(p)
    return out


def resample(points: Sequence[Point], step: float) -> list[Point]:
    """Resample a polyline at (approximately) uniform arc-length spacing."""
    if len(points) < 2 or step <= 0:
        return list(points)
    total = polyline_length(points)
    if total <= step:
        return [points[0], points[-1]]
    n = max(2, int(math.ceil(total / step)))
    targets = [total * i / n for i in range(n + 1)]
    out = [points[0]]
    acc = 0.0
    seg = 0
    for t in targets[1:-1]:
        while seg < len(points) - 2 and acc + dist(points[seg], points[seg + 1]) < t:
            acc += dist(points[seg], points[seg + 1])
            seg += 1
        L = dist(points[seg], points[seg + 1])
        u = 0.0 if L == 0 else (t - acc) / L
        out.append(lerp(points[seg], points[seg + 1], max(0.0, min(1.0, u))))
    out.append(points[-1])
    return out


def chaikin(points: Sequence[Point], iterations: int = 1, keep_ends: bool = True) -> list[Point]:
    pts = list(points)
    for _ in range(iterations):
        if len(pts) < 3:
            return pts
        new = [pts[0]] if keep_ends else []
        for i in range(len(pts) - 1):
            a, b = pts[i], pts[i + 1]
            new.append(lerp(a, b, 0.25))
            new.append(lerp(a, b, 0.75))
        if keep_ends:
            new.append(pts[-1])
        pts = new
    return pts


def point_at_length(points: Sequence[Point], s: float) -> Point:
    if s <= 0:
        return points[0]
    acc = 0.0
    for i in range(len(points) - 1):
        L = dist(points[i], points[i + 1])
        if acc + L >= s:
            return lerp(points[i], points[i + 1], 0 if L == 0 else (s - acc) / L)
        acc += L
    return points[-1]


# --------------------------------------------------------------------------
# affine transforms
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Affine:
    """2x3 affine matrix  [a b c; d e f]  mapping (x, y) -> (a x + b y + c, d x + e y + f)."""

    a: float = 1.0
    b: float = 0.0
    c: float = 0.0
    d: float = 0.0
    e: float = 1.0
    f: float = 0.0

    @staticmethod
    def identity() -> "Affine":
        return Affine()

    @staticmethod
    def translate(tx: float, ty: float) -> "Affine":
        return Affine(1, 0, tx, 0, 1, ty)

    @staticmethod
    def scale(sx: float, sy: float | None = None) -> "Affine":
        return Affine(sx, 0, 0, 0, sx if sy is None else sy, 0)

    @staticmethod
    def rotate(deg: float) -> "Affine":
        r = math.radians(deg)
        c, s = math.cos(r), math.sin(r)
        return Affine(c, -s, 0, s, c, 0)

    @staticmethod
    def shear_x(deg: float) -> "Affine":
        """x' = x + tan(deg) * (-y): positive deg leans glyph tops to the right in y-down space."""
        return Affine(1, -math.tan(math.radians(deg)), 0, 0, 1, 0)

    def __matmul__(self, o: "Affine") -> "Affine":
        """self @ o  == apply o first, then self."""
        return Affine(
            self.a * o.a + self.b * o.d,
            self.a * o.b + self.b * o.e,
            self.a * o.c + self.b * o.f + self.c,
            self.d * o.a + self.e * o.d,
            self.d * o.b + self.e * o.e,
            self.d * o.c + self.e * o.f + self.f,
        )

    def about(self, cx: float, cy: float) -> "Affine":
        """Conjugate so that the transform acts around (cx, cy)."""
        return Affine.translate(cx, cy) @ self @ Affine.translate(-cx, -cy)

    def apply(self, p: Point) -> Point:
        x, y = p
        return (self.a * x + self.b * y + self.c, self.d * x + self.e * y + self.f)

    def apply_all(self, pts: Iterable[Point]) -> list[Point]:
        a, b, c, d, e, f = self.a, self.b, self.c, self.d, self.e, self.f
        return [(a * x + b * y + c, d * x + e * y + f) for x, y in pts]


def segments_intersect(p1: Point, p2: Point, p3: Point, p4: Point) -> bool:
    def orient(a, b, c):
        v = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
        return 0 if abs(v) < 1e-12 else (1 if v > 0 else -1)

    o1, o2, o3, o4 = orient(p1, p2, p3), orient(p1, p2, p4), orient(p3, p4, p1), orient(p3, p4, p2)
    return o1 != o2 and o3 != o4
