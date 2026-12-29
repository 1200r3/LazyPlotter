"""TeX-flavoured box model used by both the prose and the math typesetter.

All metrics are millimetres.  A node is drawn with ``emit(x, y, sink)`` where
``(x, y)`` is its baseline-left origin in page coordinates (y grows down).
``ascent`` is the extent above the baseline, ``descent`` the extent below.
"""
from __future__ import annotations

from typing import Iterable, Protocol, Sequence

from ..fonts.glyph import BASELINE, UPM, Glyph
from ..geometry import Point


class Sink(Protocol):
    def add_glyph(self, node: "GlyphNode", x: float, y: float) -> None: ...

    def add_strokes(self, strokes: Sequence[Sequence[Point]], role: str) -> None: ...


class Node:
    width: float = 0.0
    ascent: float = 0.0
    descent: float = 0.0
    kind: str = "node"

    def emit(self, x: float, y: float, sink: Sink) -> None:  # pragma: no cover - abstract
        raise NotImplementedError

    @property
    def height(self) -> float:
        return self.ascent + self.descent


class Kern(Node):
    kind = "kern"

    def __init__(self, width: float):
        self.width = width

    def emit(self, x: float, y: float, sink: Sink) -> None:
        return None

    def __repr__(self) -> str:
        return f"Kern({self.width:.2f})"


class GlyphNode(Node):
    kind = "glyph"

    def __init__(self, glyph: Glyph, em: float, missing: bool = False, char: str | None = None,
                 script: str | None = None):
        self.glyph = glyph
        self.em = em
        self.missing = missing
        self.char = char if char is not None else glyph.char
        self.script = script or glyph.script
        self.width = glyph.advance * em / UPM
        if glyph.strokes:
            x0, y0, x1, y1 = glyph.bbox()
            self.ascent = max(0.0, (BASELINE - y0) * em / UPM)
            self.descent = max(0.0, (y1 - BASELINE) * em / UPM)
            self.ink_left = x0 * em / UPM
            self.ink_right = x1 * em / UPM
        else:
            self.ascent = self.descent = 0.0
            self.ink_left = 0.0
            self.ink_right = self.width

    def emit(self, x: float, y: float, sink: Sink) -> None:
        sink.add_glyph(self, x, y)

    def __repr__(self) -> str:
        return f"GlyphNode({self.char!r}, em={self.em:.2f})"


class StrokeNode(Node):
    """Free-form strokes in local mm (origin = baseline-left, y grows down)."""

    kind = "strokes"

    def __init__(self, strokes: Iterable[Sequence[Point]], width: float, ascent: float, descent: float,
                 role: str = "symbol"):
        self.strokes = [list(s) for s in strokes]
        self.width = width
        self.ascent = ascent
        self.descent = descent
        self.role = role

    def emit(self, x: float, y: float, sink: Sink) -> None:
        sink.add_strokes([[(x + px, y + py) for px, py in s] for s in self.strokes], self.role)


class HBox(Node):
    kind = "hbox"

    def __init__(self, children: Iterable[Node] = ()):
        self.children: list[Node] = []
        for c in children:
            self.append(c)

    def append(self, node: Node) -> None:
        self.children.append(node)
        self.width = sum(c.width for c in self.children)
        self.ascent = max([0.0] + [c.ascent for c in self.children])
        self.descent = max([0.0] + [c.descent for c in self.children])

    def emit(self, x: float, y: float, sink: Sink) -> None:
        cx = x
        for c in self.children:
            c.emit(cx, y, sink)
            cx += c.width

    def __repr__(self) -> str:
        return f"HBox({self.children!r})"


class Placed(Node):
    """Children at explicit offsets: (dx, dy_up, node); dy_up > 0 raises the child."""

    kind = "placed"

    def __init__(self, items: Iterable[tuple[float, float, Node]], width: float | None = None,
                 ascent: float | None = None, descent: float | None = None):
        self.items = list(items)
        ext_w = max([0.0] + [dx + n.width for dx, _, n in self.items])
        ext_a = max([0.0] + [dy + n.ascent for _, dy, n in self.items])
        ext_d = max([0.0] + [n.descent - dy for _, dy, n in self.items])
        self.width = ext_w if width is None else width
        self.ascent = ext_a if ascent is None else ascent
        self.descent = ext_d if descent is None else descent

    def emit(self, x: float, y: float, sink: Sink) -> None:
        for dx, dy, n in self.items:
            n.emit(x + dx, y - dy, sink)


class _ScaleSink:
    def __init__(self, sink: Sink, x0: float, y0: float, s: float):
        self.sink, self.x0, self.y0, self.s = sink, x0, y0, s

    def _t(self, x: float, y: float) -> tuple[float, float]:
        return (self.x0 + (x - self.x0) * self.s, self.y0 + (y - self.y0) * self.s)

    def add_glyph(self, node: "GlyphNode", x: float, y: float) -> None:
        scaled = GlyphNode(node.glyph, node.em * self.s, node.missing, node.char, node.script)
        self.sink.add_glyph(scaled, *self._t(x, y))

    def add_strokes(self, strokes, role: str) -> None:
        self.sink.add_strokes([[self._t(px, py) for px, py in s] for s in strokes], role)

    def __getattr__(self, name):  # forward line/atom bookkeeping attributes
        return getattr(self.sink, name)


class Scaled(Node):
    """Uniformly scale a node about its baseline-left origin (used to fit over-wide formulas)."""

    kind = "scaled"

    def __init__(self, child: Node, s: float):
        self.child = child
        self.s = s
        self.width = child.width * s
        self.ascent = child.ascent * s
        self.descent = child.descent * s

    def emit(self, x: float, y: float, sink: Sink) -> None:
        self.child.emit(x, y, _ScaleSink(sink, x, y, self.s))


def hbox(*nodes: Node) -> HBox:
    return HBox(nodes)
