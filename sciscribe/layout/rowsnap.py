"""Rows of a multi-row display formula on the ruled lines (QA2).

An ``align`` / ``gather`` display (or a bare ``aligned`` / ``gathered``) is one
layout line whose node is the whole block of rows, vertically centred on the
math axis like TeX's ``\\vcenter``.  The engine snaps a line's *baseline* to a
ruled line, so the block's axis sat on the line and its rows did not: with an
odd number of rows the middle row was roughly on a line and the others off by
the difference between the natural row distance (``desc + 0.32 em + asc``,
9.7-10.4 mm on the benchmarks) and the pitch; with an even number every row was
half a row distance away from the lines, i.e. between two ruled lines
(``benchmarks/equation_numbering.md`` (5)(6), which only *looked* like a page
break issue because that two-row block is the one that opens page 2).

:func:`snap_display_rows` rebuilds such a line so that

* consecutive row baselines are a whole number of line pitches apart: one
  pitch, unless the ink of two rows would come closer than the engine's
  minimum gap (``0.08`` pitch) where they overlap horizontally - then the
  next row skips a ruled line, exactly like a text line under a tall fraction;
* the first row's baseline is the line's baseline,

so when the engine snaps the baseline to a ruled line every row sits on one.
Equation numbers move with their rows.  Nodes are rebuilt, never mutated (the
pagination rules lay the document out more than once).
"""
from __future__ import annotations

import copy
import math
import re
from dataclasses import replace

from .boxes import GlyphNode, HBox, Node, Placed, Scaled

X_CLEAR = 0.6  # mm: boxes closer than this horizontally count as overlapping (as in the engine)
_BARE_ROWS = re.compile(r"^\s*\\begin\{(aligned|gathered)\}.*\\end\{\1\}\s*$", re.S)


class _BoxSink:
    """Ink boxes ``(x0, x1, top, bottom)`` (y down) of whatever a node emits."""

    def __init__(self) -> None:
        self.boxes: list[tuple[float, float, float, float]] = []

    def add_glyph(self, node: GlyphNode, x: float, y: float) -> None:
        if node.glyph.strokes:
            self.boxes.append((x + node.ink_left, x + node.ink_right, y - node.ascent, y + node.descent))

    def add_strokes(self, strokes, role: str) -> None:
        for s in strokes:
            if s:
                xs, ys = [p[0] for p in s], [p[1] for p in s]
                self.boxes.append((min(xs), max(xs), min(ys), max(ys)))


def wants_row_snap(eq) -> bool:
    """A display whose rows should sit on ruled lines: align/gather (numbered or starred), or a
    bare ``aligned`` / ``gathered`` without an equation number."""
    if eq is None:
        return False
    return bool(eq.multirow or (_BARE_ROWS.match(eq.latex or "") and not any(eq.tags)))


def _find_rows(node: Node, path: tuple = (), scale: float = 1.0):
    """(path, cumulative scale, node) of the first node with ``row_dy`` - the same search as
    ``engine._row_offsets`` (through HBox children and Scaled), so tags match its rows."""
    if getattr(node, "row_dy", None) is not None:
        return path, scale, node
    if isinstance(node, Scaled):
        return _find_rows(node.child, path + (0,), scale * node.s)
    for i, c in enumerate(getattr(node, "children", ())):
        found = _find_rows(c, path + (i,), scale)
        if found is not None:
            return found
    return None


def _rebuild(node: Node, path: tuple, leaf: Node) -> Node:
    """A copy of ``node`` with the node at ``path`` replaced by ``leaf`` (metrics recomputed)."""
    if not path:
        return leaf
    if isinstance(node, Scaled):
        return Scaled(_rebuild(node.child, path[1:], leaf), node.s)
    kids = list(node.children)
    kids[path[0]] = _rebuild(kids[path[0]], path[1:], leaf)
    out = copy.copy(node)
    HBox.__init__(out, kids)
    return out


def row_steps(rows_boxes, pitch: float, min_gap: float, scale: float = 1.0) -> list[int]:
    """Whole pitches between consecutive rows: 1, or more where the ink would come closer than
    ``min_gap`` (line mm).  ``rows_boxes[i]``: ink boxes of row i relative to its own baseline,
    in the block's coordinates (multiplied by ``scale`` on the page)."""
    steps = []
    for above, below in zip(rows_boxes, rows_boxes[1:]):
        need = 0.0
        for ax0, ax1, _at, ab in above:
            for bx0, bx1, bt, _bb in below:
                if ax0 < bx1 + X_CLEAR / scale and bx0 < ax1 + X_CLEAR / scale:
                    need = max(need, ab - bt)
        steps.append(max(1, math.ceil((need * scale + min_gap) / pitch - 1e-6)))
    return steps


def snap_display_rows(line, eq, spec):
    """``line`` (a display line) with its rows a whole number of pitches apart and the first
    row on the baseline; the line itself when it is not a multi-row display (see module doc)."""
    if not wants_row_snap(eq) or len(line.atoms) != 1:
        return line
    atom = line.atoms[0]
    root = atom.node
    tagged = isinstance(root, Placed) and bool(root.items) and root.items[0][1] == 0.0
    formula = root.items[0][2] if tagged else root
    found = _find_rows(formula)
    if found is None:
        return line
    path, s, body = found
    old = list(body.row_dy)
    if len(old) < 2 or not isinstance(body, Placed):
        return line
    rows: list[list[int]] = [[] for _ in old]
    for k, (_dx, dy, _n) in enumerate(body.items):
        i = min(range(len(old)), key=lambda j: abs(old[j] - dy))
        if abs(old[i] - dy) > 1e-6:
            return line  # an item that belongs to no row: leave the block as typeset
        rows[i].append(k)
    boxes = []
    for i, members in enumerate(rows):
        sink = _BoxSink()
        for k in members:
            dx, _dy, n = body.items[k]
            n.emit(dx, 0.0, sink)
        boxes.append(sink.boxes)
    steps = row_steps(boxes, spec.line_pitch, 0.08 * spec.line_pitch, s)
    new = [old[0]]
    for st in steps:
        new.append(new[-1] - st * spec.line_pitch / s)
    items = []
    for i, members in enumerate(rows):
        for k in members:
            dx, _dy, n = body.items[k]
            items.append((dx, new[i], n))
    nb = copy.copy(body)
    Placed.__init__(nb, items, width=body.width)
    nb.row_dy = new
    formula = _rebuild(formula, path, nb)
    if tagged:
        moved = [(root.items[0][0], 0.0, formula)]
        for dx, dy, n in root.items[1:]:
            i = min(range(len(old)), key=lambda j: abs(old[j] * s - dy))
            moved.append((dx, new[i] * s if abs(old[i] * s - dy) < 1e-6 else dy, n))
        formula = Placed(moved, width=root.width)
    node = Placed([(0.0, -new[0] * s, formula)], width=formula.width)
    return replace(line, atoms=[replace(atom, node=node)])
