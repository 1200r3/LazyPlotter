"""SVG renderer for :class:`~sciscribe.ir.DocumentIR`.

Two looks from the *same* IR:

* ``engineering`` - uniform hairline single-line paths, optional guides; what
  the plotter will physically draw.
* ``realistic`` - gel-pen simulation: every stroke is drawn as a filled
  outline whose width tapers subtly at the entry/exit (pen pressure), with a
  faint ink tone variation, on ruled paper or a big rectangular frame.

Multi-page documents are stacked vertically in one SVG.
"""
from __future__ import annotations

import math
from typing import Iterable, Sequence

from .geometry import Point, dist
from .ir import INK, DocumentIR, PageIR, Stroke

PAGE_GAP = 8.0


def _fmt(v: float) -> str:
    s = f"{v:.2f}"
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def polyline_d(points: Sequence[Point], ox: float = 0.0, oy: float = 0.0) -> str:
    """Compact path data: absolute move then relative line segments."""
    if not points:
        return ""
    x0, y0 = points[0]
    parts = [f"M{_fmt(x0 + ox)} {_fmt(y0 + oy)}"]
    px, py = round(x0 + ox, 2), round(y0 + oy, 2)
    rel = []
    for x, y in points[1:]:
        nx, ny = round(x + ox, 2), round(y + oy, 2)
        rel.append(f"{_fmt(nx - px)} {_fmt(ny - py)}")
        px, py = nx, ny
    if rel:
        parts.append("l" + " ".join(rel))
    elif len(points) == 1:
        parts.append("l0.01 0")
    return "".join(parts)


# ------------------------------------------------------------------------
# realistic pen outline
# ------------------------------------------------------------------------
def _hash01(*vals: float) -> float:
    h = 0
    for v in vals:
        h = (h * 1_000_003 + int(round(v * 997))) & 0xFFFFFFFF
    h ^= h >> 13
    h = (h * 0x5BD1E995) & 0xFFFFFFFF
    h ^= h >> 15
    return (h & 0xFFFF) / 65535.0


def pen_outline(points: Sequence[Point], width: float, taper: float = 0.35) -> list[Point]:
    """Closed polygon approximating a gel-pen stroke with soft entry/exit.

    Short strokes (no longer than 3 pen widths: dots, the tails of commas and
    semicolons) are not tapered and get round ball-point caps, so a dot is a
    solid blob rather than a sliver as thin as its own length (QA-010).

    Sharp interior corners (turning more than ``_JOIN_MIN_TURN``: the apexes of
    M W N w v) get a real join instead of a single offset along the chord
    normal, which left only ``width * cos(turn / 2)`` of ink there (PKG-010 E1):
    the outer side follows a round arc and the inner side takes the miter
    point, or, when the miter would overshoot a short neighbouring segment or
    exceed ``_MITER_LIMIT`` half-widths, runs through the corner point itself.
    The outline then self-overlaps at the join; all renderers fill with the
    non-zero rule (raster default, SVG default ``fill-rule``, PDF ``f``), under
    which that overlap is ink, never a hole.  Strokes without such corners get
    exactly the same points as before."""
    pts = [points[0]]
    for p in points[1:]:
        if dist(p, pts[-1]) > 1e-4:
            pts.append(p)
    if len(pts) == 1:
        x, y = pts[0]
        r = width * 0.55
        return [(x + r * math.cos(t), y + r * math.sin(t)) for t in [i * math.pi / 5 for i in range(10)]]
    total = sum(dist(pts[i], pts[i + 1]) for i in range(len(pts) - 1))
    short = total <= 3.0 * width
    left: list[Point] = []
    right: list[Point] = []
    frames = []
    acc = 0.0
    seed = _hash01(pts[0][0], pts[0][1], total)
    for i, p in enumerate(pts):
        if i > 0:
            acc += dist(pts[i - 1], p)
        if i == 0:
            dx, dy = pts[1][0] - p[0], pts[1][1] - p[1]
        elif i == len(pts) - 1:
            dx, dy = p[0] - pts[i - 1][0], p[1] - pts[i - 1][1]
        else:
            dx, dy = pts[i + 1][0] - pts[i - 1][0], pts[i + 1][1] - pts[i - 1][1]
        L = math.hypot(dx, dy) or 1.0
        nx, ny = -dy / L, dx / L
        t = acc / total if total > 0 else 0.5
        ramp_in = 1.0 if short else min(1.0, t / 0.12)
        ramp_out = 1.0 if short else min(1.0, (1 - t) / 0.18)
        pressure = (1 - taper) + taper * max(0.0, min(1.0, ramp_in, ramp_out)) ** 0.6
        pressure *= 0.94 + 0.12 * (0.5 + 0.5 * math.sin(6.0 * t + seed * 6.28))
        w = 0.5 * width * pressure
        if 0 < i < len(pts) - 1 and _corner_join(pts[i - 1], p, pts[i + 1], w, left, right):
            frames.append((dx / L, dy / L, nx, ny, w))
            continue
        left.append((p[0] + nx * w, p[1] + ny * w))
        right.append((p[0] - nx * w, p[1] - ny * w))
        frames.append((dx / L, dy / L, nx, ny, w))
    if not short:
        return left + right[::-1]

    def cap(p, fr, sign):
        # sign +1: from p+n*w round the front (p+d*w) to p-n*w; -1: round the back
        ux, uy, nx_, ny_, w_ = fr
        out = []
        for k in range(1, _CAP_STEPS):
            a = math.pi * k / _CAP_STEPS
            c, s_ = math.cos(a), math.sin(a)
            out.append((p[0] + sign * w_ * (nx_ * c + ux * s_), p[1] + sign * w_ * (ny_ * c + uy * s_)))
        return out

    return left + cap(pts[-1], frames[-1], 1.0) + right[::-1] + cap(pts[0], frames[0], -1.0)


_CAP_STEPS = 7
_JOIN_MIN_TURN = math.radians(25.0)  # gentler bends keep the plain chord-normal offset
_MITER_LIMIT = 4.0  # inner miter at most 4 half-widths from the corner (SVG's default limit)
_JOIN_ARC_STEP = math.pi / 8  # outer round join: one point per 22.5 degrees of turn


def _corner_join(a: Point, p: Point, b: Point, w: float, left: list[Point], right: list[Point]) -> bool:
    """Append a round-outside / miter-inside join at corner ``p`` (half-width ``w``).

    Returns False (and appends nothing) when the turn a->p->b is gentler than
    ``_JOIN_MIN_TURN``, so the caller keeps the old chord-normal offset."""
    l0, l1 = dist(a, p), dist(p, b)
    if l0 <= 1e-9 or l1 <= 1e-9:
        return False
    ux0, uy0 = (p[0] - a[0]) / l0, (p[1] - a[1]) / l0
    ux1, uy1 = (b[0] - p[0]) / l1, (b[1] - p[1]) / l1
    cross = ux0 * uy1 - uy0 * ux1
    turn = math.atan2(abs(cross), ux0 * ux1 + uy0 * uy1)
    if turn <= _JOIN_MIN_TURN:
        return False
    nx0, ny0, nx1, ny1 = -uy0, ux0, -uy1, ux1
    # turning towards +n (cross > 0) puts the inside of the corner on the left list
    sgn = 1.0 if cross > 0 else -1.0
    inner, outer = (left, right) if sgn > 0 else (right, left)
    # inner side: miter point where both offset edges meet, unless it is too far out
    # or would overshoot a neighbouring segment; then go through the corner point
    # itself (exact union of the two segment quads under the non-zero rule)
    half = turn / 2
    mx, my = nx0 + nx1, ny0 + ny1
    ml = math.hypot(mx, my)
    r = w / math.cos(half)
    if ml > 1e-9 and r <= _MITER_LIMIT * w and w * math.tan(half) <= 0.5 * min(l0, l1):
        inner.append((p[0] + sgn * mx / ml * r, p[1] + sgn * my / ml * r))
    else:
        inner.append((p[0] + sgn * nx0 * w, p[1] + sgn * ny0 * w))
        inner.append(p)
        inner.append((p[0] + sgn * nx1 * w, p[1] + sgn * ny1 * w))
    # outer side: round arc from the incoming edge's offset to the outgoing one's
    vx, vy = -sgn * nx0 * w, -sgn * ny0 * w
    steps = max(2, math.ceil(turn / _JOIN_ARC_STEP))
    for k in range(steps + 1):
        a_ = sgn * turn * k / steps
        c, s_ = math.cos(a_), math.sin(a_)
        outer.append((p[0] + vx * c - vy * s_, p[1] + vx * s_ + vy * c))
    return True


def polygon_d(poly: Sequence[Point], ox: float, oy: float) -> str:
    return polyline_d(poly, ox, oy) + "Z"


# ------------------------------------------------------------------------
# document rendering
# ------------------------------------------------------------------------
def _paper_defs() -> str:
    return (
        "<defs>"
        "<filter id='paper' x='0' y='0' width='100%' height='100%'>"
        "<feTurbulence type='fractalNoise' baseFrequency='0.9' numOctaves='2' seed='7' result='n'/>"
        "<feColorMatrix type='matrix' values='0 0 0 0 0.96  0 0 0 0 0.955  0 0 0 0 0.93  0 0 0 -0.9 1'/>"
        "</filter>"
        "</defs>"
    )


def render_svg(doc: DocumentIR, mode: str = "engineering", show_guides: bool = True,
               stroke_width: float | None = None, ink_color: str | None = None,
               title: str | None = None) -> str:
    if mode not in ("engineering", "realistic"):
        raise ValueError(f"unknown SVG mode {mode!r}")
    pages = doc.pages or [PageIR(210, 297)]
    width = max(p.width for p in pages)
    height = sum(p.height for p in pages) + PAGE_GAP * (len(pages) - 1)
    out: list[str] = [
        "<?xml version='1.0' encoding='UTF-8'?>",
        f"<svg xmlns='http://www.w3.org/2000/svg' width='{_fmt(width)}mm' height='{_fmt(height)}mm' "
        f"viewBox='0 0 {_fmt(width)} {_fmt(height)}' data-generator='sciscribe' data-mode='{mode}'>",
    ]
    if title:
        out.append(f"<title>{_escape(title)}</title>")
    if mode == "realistic":
        out.append(_paper_defs())
    oy = 0.0
    for page in pages:
        out.append(f"<g id='page-{page.number}' data-page='{page.number}'>")
        if mode == "realistic":
            out.append(f"<rect x='0' y='{_fmt(oy)}' width='{_fmt(page.width)}' height='{_fmt(page.height)}' fill='#fbfaf5'/>")
            out.append(f"<rect x='0' y='{_fmt(oy)}' width='{_fmt(page.width)}' height='{_fmt(page.height)}' "
                       f"filter='url(#paper)' opacity='0.55'/>")
        else:
            out.append(f"<rect x='0' y='{_fmt(oy)}' width='{_fmt(page.width)}' height='{_fmt(page.height)}' "
                       f"fill='#ffffff' stroke='#d0d0d0' stroke-width='0.2'/>")
        if show_guides:
            guides = [s for s in page.strokes if s.kind != INK]
            if guides:
                color = "#9fb8d8" if mode == "realistic" else "#b8d4e8"
                gw = 0.18 if mode == "realistic" else 0.12
                out.append(f"<g class='guides' fill='none' stroke='{color}' stroke-width='{gw}'>")
                for s in guides:
                    out.append(f"<path d='{polyline_d(s.points, 0, oy)}'/>")
                out.append("</g>")
        ink = [s for s in page.strokes if s.kind == INK]
        if mode == "engineering":
            sw = stroke_width or 0.3
            col = ink_color or "#111111"
            out.append(f"<g class='ink' fill='none' stroke='{col}' stroke-width='{_fmt(sw)}' "
                       f"stroke-linecap='round' stroke-linejoin='round'>")
            for s in ink:
                out.append(f"<path d='{polyline_d(s.points, 0, oy)}'/>")
            out.append("</g>")
        else:
            sw = stroke_width or 0.42
            col = ink_color or "#1b2433"
            out.append(f"<g class='ink' fill='{col}' stroke='{col}' stroke-width='0.04' stroke-linejoin='round'>")
            for s in ink:
                poly = pen_outline(s.points, sw * s.weight)
                tone = 0.86 + 0.14 * _hash01(s.points[0][0], s.points[-1][1])
                out.append(f"<path opacity='{tone:.2f}' d='{polygon_d(poly, 0, oy)}'/>")
            out.append("</g>")
        out.append("</g>")
        oy += page.height + PAGE_GAP
    out.append("</svg>")
    return "\n".join(out) + "\n"


def _escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def write_svg(doc: DocumentIR, path, **kw) -> str:
    text = render_svg(doc, **kw)
    # newline="\n": byte-identical files on every OS (text mode would write CRLF on Windows)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    return text
