"""Ruled-paper line fitting measured on real ink (QA4 M2).

Two fixes for "an inline fraction pushes the next line down a whole ruled line":

* :func:`ink_boxes` - the collision test of :mod:`layout.engine` used whole-atom
  bounding boxes (font ascent of every hanzi, full depth of a formula across its
  whole width).  For prose lines it now gets per-column ink boxes in the same
  ``(x0, x1, ascent, descent)`` format, so only columns that really carry ink
  near each other count.
* :func:`fit_line` - TeX sets inline math in text style; on ruled paper a
  student also writes an inline fraction small enough to stay inside its own
  line band.  An inline math atom whose ink reaches deeper than
  ``pitch - hanzi ink height - min gap`` below the baseline is scaled about its
  baseline (the next line is not known yet); if the line would skip a ruled line
  because of the line above (known exactly), the formulas rising above the hanzi
  shrink step by step until it fits, never below :data:`MIN_SCALE`.  Only
  fractions, radicals and big operators shrink (:data:`SHRINKABLE`).  Anything that still does not fit falls back to
  the old behaviour (the line moves to the following ruled line): ink never collides.

Baselines stay on the ruled lines: nothing here moves a line off the grid.
"""
from __future__ import annotations

import math
import re
from dataclasses import replace

from ..fonts.glyph import BASELINE, UPM
from .boxes import HBox, Kern, Scaled

COL = 1.0  # mm: width of one ink column
MIN_SCALE = 0.75  # never shrink an inline formula below this (TeX script style is 0.7)
HANZI_TOP = 0.72  # em: ink top of a hanzi above the baseline when a line has none to measure
# only fractions, radicals and big operators shrink (what TeX text style makes smaller); inline
# chemical structures (\\struct), arrows, matrices ... keep their size and take the fallback instead
SHRINKABLE = re.compile(r"\\(?:[dtc]?frac|over|sqrt|sum|prod|int|oint|binom)(?![a-zA-Z])")


class _InkCols:
    """Sink recording, per ``COL`` column, the highest and lowest ink (y grows down)."""

    def __init__(self):
        self.cols: dict[int, list[float]] = {}
        self.x0, self.x1 = math.inf, -math.inf

    def _seg(self, x0: float, y0: float, x1: float, y1: float) -> None:
        n = max(1, int(abs(x1 - x0) / (COL / 2)) + 1)
        for i in range(n + 1):
            t = i / n
            x, y = x0 + (x1 - x0) * t, y0 + (y1 - y0) * t
            self.x0, self.x1 = min(self.x0, x), max(self.x1, x)
            c = self.cols.setdefault(math.floor(x / COL), [y, y])
            c[0], c[1] = min(c[0], y), max(c[1], y)

    def _line(self, pts) -> None:
        pts = list(pts)
        if len(pts) == 1:
            self._seg(*pts[0], *pts[0])
        for (xa, ya), (xb, yb) in zip(pts, pts[1:]):
            self._seg(xa, ya, xb, yb)

    def add_glyph(self, node, x: float, y: float) -> None:
        k = node.em / UPM
        for st in node.glyph.strokes:
            self._line((x + u * k, y + (v - BASELINE) * k) for u, v in st)

    def add_strokes(self, strokes, role: str) -> None:
        for st in strokes:
            self._line((float(px), float(py)) for px, py in st)


def _ink(node, x: float = 0.0) -> _InkCols:
    rec = _InkCols()
    node.emit(x, 0.0, rec)
    return rec


def ink_boxes(ln, x_start: float) -> list[tuple[float, float, float, float]]:
    """Per-column ``(x0, x1, ascent, descent)`` of the line's ink, baseline-relative."""
    rec = _InkCols()
    x = x_start
    for atom in ln.atoms:
        atom.node.emit(x, 0.0, rec)
        x += atom.width
    return [(c * COL, (c + 1) * COL, -top, bot) for c, (top, bot) in sorted(rec.cols.items())]


def _top_bottom(node) -> tuple[float, float] | None:
    cols = _ink(node).cols.values()
    if not cols:
        return None
    return -min(c[0] for c in cols), max(c[1] for c in cols)


def _shrunk(node, k: float):
    """``node`` scaled by ``k`` about its baseline, the space between its ink and its neighbours kept.

    The spacing pass already set the gap from a formula's ink to the next 。 or
    hanzi; only the ink shrinks, so the side bearings get their lost width back."""
    rec = _ink(node)
    if rec.x0 > rec.x1:
        return Scaled(node, k)
    left, right = max(0.0, rec.x0), max(0.0, node.width - rec.x1)
    return HBox([Kern((1 - k) * left), Scaled(node, k), Kern((1 - k) * right)])


def _scaled(ln, scales):
    return replace(ln, atoms=[replace(a, node=_shrunk(a.node, k)) if k < 0.999 else a
                              for a, k in zip(ln.atoms, scales)])


def fit_line(ln, sp, min_gap: float, x_start: float, need_of, slots):
    """(line, ink boxes) of a prose line, its inline formulas shrunk where needed.

    ``need_of(boxes)`` is the engine's lowest collision-free baseline for those
    boxes; ``slots`` are the ruled baselines.  New objects are returned, so a
    re-run of the layout (pagination passes) never shrinks a formula twice."""
    maths = [i for i, a in enumerate(ln.atoms) if a.kind == "math" and SHRINKABLE.search(a.char or "")]
    if not maths:
        return ln, ink_boxes(ln, x_start)
    tb = {i: _top_bottom(ln.atoms[i].node) for i in maths}
    tops = [t[0] for t in (_top_bottom(a.node) for a in [a for a in ln.atoms if a.kind == "cjk"][:8]) if t]
    hanzi_top = max(tops) if tops else HANZI_TOP * sp.em
    max_desc = sp.line_pitch - hanzi_top - min_gap  # a full hanzi line still fits on the next ruled line
    band = [1.0] * len(ln.atoms)
    for i in maths:  # the next line is not known yet: assume hanzi all along it
        if tb[i] is not None and tb[i][1] > max_desc > 0:
            band[i] = max(MIN_SCALE, max_desc / tb[i][1])
    cur = _scaled(ln, band)
    boxes = ink_boxes(cur, x_start)
    ideal = next((y for y in slots if y >= need_of([]) - 1e-6), None)  # the next ruled line
    if ideal is None or ln.blank_before or need_of(boxes) <= ideal + 1e-6:
        return cur, boxes
    # it would skip a ruled line: shrink the formulas that rise above the hanzi (they meet the line above)
    tall = [i for i in maths if tb[i] is not None and tb[i][0] > hanzi_top + 0.05 * sp.em]
    last = band
    for f in (0.94, 0.88, 0.82, 0.76, 0.7):
        scales = list(band)
        for i in tall:
            scales[i] = max(MIN_SCALE, band[i] * f)
        if scales == last:
            break
        last = scales
        cand = _scaled(ln, scales)
        cb = ink_boxes(cand, x_start)
        if need_of(cb) <= ideal + 1e-6:
            return cand, cb
    return cur, boxes  # still too tall: the old fallback, the next ruled line down (ink never collides)
