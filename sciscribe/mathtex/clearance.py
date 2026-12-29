"""Ink-aware clearances for the math typesetter (MATH-QA).

Kept out of :mod:`sciscribe.mathtex.typeset` so the box-model code stays small;
the typesetter only calls into this module:

* :func:`sup_ink_kern` - ink-aware italic correction: the superscript moves right
  (never left) until its ink is ``SUP_INK_GAP`` em from the base letter's ink, so
  the 2 of ``d^2`` / ``h^2`` / ``(a)^2`` / ``10^2`` no longer touches the stem;
* :func:`needs_accent_lift` - a superscript on an accented letter is lifted above
  the accent only when the accent would sit in the script's middle band
  (``\\bar{x}^2``); on a tall letter (``\\bar{d}^2``, ``\\hat{D}^2``) the accent is
  above a normal-height script, which therefore keeps its usual height - lifting
  it there made the bar read as the script's minus sign (d^{-2});
* :class:`ScriptPivot` - superscript glyphs remember their base letter's
  baseline, so the style engine's Latin slant shears them about it (a slanted
  hand writes x^2 as one slanted unit);
* :func:`den_ink_top` - a denominator's height measured on its ink (an accent
  box's top padding is not ink);
* :func:`scripted_bar`, :func:`is_short_bar`, :func:`short_bar_down` - a one-letter
  bar on top of a denominator (``\\pi\\bar{d}^2 D``) keeps clear of the fraction bar;
* :func:`align_fractions` - sibling fractions of one formula share numerator and
  denominator baselines when their natural positions are close.
"""
from __future__ import annotations

import math

from ..fonts.glyph import BASELINE, UPM
from ..layout.boxes import HBox, Kern, Node, Placed, StrokeNode

SUP_INK_GAP = 0.13  # em, centre line to centre line (the pen is ~0.06 em wide): ascender / bracket / digit vs script
SUP_TOP_BAND = 0.15  # an accent at or above the top 15 % of a normal-height superscript cannot read as its minus
OVERLINE_LONG = 0.6  # an accent bar at least this fraction of the fraction bar's length counts as an overline
ACCENT_FRAC_CLEAR = {"D": 0.22, "T": 0.19}  # em from the fraction bar to a short (one-letter) bar under it
FRAC_ALIGN_TOL = 0.20  # em: sibling fractions whose numerator (denominator) baselines differ by <= this share one
_FRAC_KERN = 0.05  # typeset.frac pads a fraction with Kern(0.05 em) on both sides


# ------------------------------------------------------------------ ink geometry
class _InkLines:
    """Sink that records the emitted ink as polylines (relative to the node origin, y down)."""

    def __init__(self):
        self.lines: list[list[tuple[float, float]]] = []

    def add_glyph(self, node, x: float, y: float) -> None:
        k = node.em / UPM
        for st in node.glyph.strokes:
            self.lines.append([(x + u * k, y + (v - BASELINE) * k) for u, v in st])

    def add_strokes(self, strokes, role: str) -> None:
        self.lines.extend(list(st) for st in strokes)


def ink_lines(node: Node) -> list[list[tuple[float, float]]]:
    rec = _InkLines()
    node.emit(0.0, 0.0, rec)
    return [ln for ln in rec.lines if ln]


def _point_seg(px: float, py: float, a, b) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    n = dx * dx + dy * dy
    t = 0.0 if n <= 1e-18 else max(0.0, min(1.0, ((px - a[0]) * dx + (py - a[1]) * dy) / n))
    return math.hypot(px - a[0] - t * dx, py - a[1] - t * dy)


def _densify(lines, step: float) -> list[tuple[float, float]]:
    pts = []
    for ln in lines:
        for (x0, y0), (x1, y1) in zip(ln, ln[1:]):
            n = max(1, int(math.hypot(x1 - x0, y1 - y0) / step))
            pts += [(x0 + (x1 - x0) * i / n, y0 + (y1 - y0) * i / n) for i in range(n)]
        pts.append(ln[-1])
    return pts


# ------------------------------------------------------------------ superscripts
def sup_ink_kern(base: Node, sup: Node, x_sup: float, u: float, em: float) -> float:
    """x of a superscript raised by ``u`` so its ink is >= ``SUP_INK_GAP`` em from the base's ink (accent
    included); the script only ever moves right of ``x_sup``."""
    target = SUP_INK_GAP * em
    b_lines, s_lines = ink_lines(base), ink_lines(sup)
    if not b_lines or not s_lines:
        return x_sup
    pts = _densify(s_lines, 0.02 * em)
    sy0, sy1 = min(y for _, y in pts) - u, max(y for _, y in pts) - u  # script ink band in base coordinates
    segs = [(a, b) for ln in b_lines for a, b in (zip(ln, ln[1:]) if len(ln) > 1 else [(ln[0], ln[0])])
            if min(a[1], b[1]) <= sy1 + target and max(a[1], b[1]) >= sy0 - target]
    if not segs:
        return x_sup
    by0, by1 = min(min(a[1], b[1]) for a, b in segs), max(max(a[1], b[1]) for a, b in segs)
    pts = [(x, y - u) for x, y in pts if by0 - target <= y - u <= by1 + target]
    for _ in range(5):
        d = min(_point_seg(x_sup + x, y, a, b) for x, y in pts for a, b in segs) if pts else target
        if d >= target - 1e-4 * em:
            break
        x_sup += target - d
    return x_sup


def needs_accent_lift(base: Node, sup: Node, u: float) -> bool:
    """True when a superscript at height ``u`` must be lifted above the accent of ``base`` (QA-010).

    Only a single accented letter (typeset.AccentedGlyph: ``gnode`` + accent ``strokes``) can keep its
    script at the normal height, and only when the accent's lowest ink is at or above the top band of
    the script's ink - then the bar sits over the letter, above the script, and cannot read as d^{-2}."""
    strokes = getattr(base, "strokes", None)
    if getattr(base, "gnode", None) is None or not strokes:
        return True
    ys = [y for ln in ink_lines(sup) for _, y in ln]
    if not ys:
        return True
    top_h, foot_h = -min(ys), -max(ys)
    acc_low = -max(py for st in strokes for _, py in st)
    return acc_low < u + top_h - SUP_TOP_BAND * (top_h - foot_h)


class ScriptPivot(Node):
    """A superscript whose glyphs remember the baseline of their base letter.

    The style engine shears Latin glyphs (``latin_slant_deg``) about their own baseline; for a raised
    superscript that kept the script in place while the base's ascender leaned into it (the 2 of a
    slanted d^2 touched the stem).  The glyphs emitted through this wrapper get
    ``GlyphInstance.slant_pivot_y`` (page mm, not one of the IR's serialised fields); the deformer
    shears them about it.  Nested scripts take the outermost base."""

    kind = "script"

    def __init__(self, node: Node, rise: float):
        self.node, self.rise = node, rise
        self.width, self.ascent, self.descent = node.width, node.ascent, node.descent

    def emit(self, x: float, y: float, sink) -> None:
        page = getattr(sink, "page", None)
        n0 = len(page.glyphs) if page is not None else 0
        self.node.emit(x, y, sink)
        if page is None:
            return
        yb, s = y + self.rise, sink
        while hasattr(type(s), "_t"):  # through Scaled() sinks to page coordinates
            yb, s = s._t(0.0, yb)[1], s.sink
        for g in page.glyphs[n0:]:
            g.slant_pivot_y = yb


# ------------------------------------------------------------------ fractions
def den_ink_top(den: Node, em: float) -> float:
    """Height of a denominator for the fraction gap: its ink top (+ a pen allowance), never more than its
    box ascent - the top padding of an accent box (\\bar{d}) no longer pushes the denominator down."""
    ys = [y for ln in ink_lines(den) for _, y in ln]
    return den.ascent if not ys else min(den.ascent, -min(ys) + 0.03 * em)


def scripted_bar(den: Node):
    """(height, x0, x1, body gap) of a bar on a scripted single letter (``\\bar{d}^2``) that is the topmost
    ink of ``den`` - typeset._top_overline only sees bars on the denominator's direct children."""
    kids = den.children if isinstance(den, HBox) else [den]
    ys = [y for ln in ink_lines(den) for _, y in ln]
    if not ys:
        return None
    top = -min(ys)
    best, x = None, 0.0
    for c in kids:
        if isinstance(c, Placed) and c.items:
            dx, dy, b = c.items[0]
            if (getattr(b, "gnode", None) is not None and getattr(b, "accent_kind", None) in ("bar", "overline")
                    and getattr(b, "accent_height", None) is not None):
                h = b.accent_height + dy
                if h >= top - 1e-6 and (best is None or h > best[0]):
                    best = (h, x + dx + b.accent_left, x + dx + b.accent_right, b.accent_gap)
        x += c.width
    return best


def is_short_bar(ov, frac_width: float) -> bool:
    """A bar much shorter than the fraction bar (one letter) cannot read as a double bar ``=``."""
    return ov[2] - ov[1] < OVERLINE_LONG * frac_width


def short_bar_down(ov, level: str, em: float, axis: float) -> float:
    """Denominator shift that keeps a short bar ``ACCENT_FRAC_CLEAR`` em under the fraction bar (it still
    clears it after the style engine's slant, rotation and jitter)."""
    return ACCENT_FRAC_CLEAR.get(level, ACCENT_FRAC_CLEAR["T"]) * em + ov[0] - axis


def _frac_parts(node: Node):
    """(left kern, body, right kern, em) of a fraction with a bar as built by typeset.frac, else None."""
    if not isinstance(node, HBox) or len(node.children) != 3:
        return None
    kl, body, kr = node.children
    if not (isinstance(kl, Kern) and isinstance(kr, Kern) and isinstance(body, Placed) and len(body.items) == 3):
        return None
    rule = body.items[2][2]
    if not (isinstance(rule, StrokeNode) and rule.role == "rule"):
        return None
    return kl, body, kr, kl.width / _FRAC_KERN


def _cluster_max(vals: list[float], tol: float) -> list[float]:
    """Group the sorted values into runs spanning <= tol (from the tightest) and lift each run to its max."""
    order = sorted(range(len(vals)), key=lambda i: vals[i])
    out = list(vals)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and vals[order[j + 1]] - vals[order[i]] <= tol:
            j += 1
        for m in order[i:j + 1]:
            out[m] = vals[order[j]]
        i = j + 1
    return out


def align_fractions(atoms: list) -> None:
    """Sibling fractions of one math list (same size) share numerator and denominator baselines when
    their natural positions differ by at most ``FRAC_ALIGN_TOL`` em - a student writes them on one level.
    A much taller one (nested, overline under the bar) keeps its own.  ``atoms``: (node, class) pairs,
    updated in place; a single fraction is never touched."""
    found = [(k, p) for k, (node, _) in enumerate(atoms) if (p := _frac_parts(node)) is not None]
    if len(found) < 2:
        return
    groups: dict[float, list] = {}
    for k, p in found:
        groups.setdefault(round(p[3], 6), []).append((k, p))
    for em, members in groups.items():
        if len(members) < 2:
            continue
        tol = FRAC_ALIGN_TOL * em
        ups = [p[1].items[0][1] for _, p in members]
        downs = [-p[1].items[1][1] for _, p in members]
        for (k, (kl, body, kr, _)), up, dn, tu, td in zip(members, ups, downs, _cluster_max(ups, tol),
                                                          _cluster_max(downs, tol)):
            if tu > up + 1e-9 or td > dn + 1e-9:
                (xn, _, num), (xd, _, den), rule = body.items
                atoms[k] = (HBox([kl, Placed([(xn, tu, num), (xd, -td, den), rule], width=body.width), kr]),
                            atoms[k][1])
