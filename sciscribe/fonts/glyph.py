"""Glyph model, glyph sets and the font fallback stack.

Every script (built-in Latin, STEM symbols, CJK skeletons, external single-line
fonts) is normalised into the same 1000-UPM, y-down grid::

    y = 80   top of the CJK box          y = 170  Latin cap height
    y = 820  baseline                    y = 920  bottom of the CJK box
"""
from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from typing import Callable, Iterable

from ..geometry import Point, bbox

UPM = 1000.0
BASELINE = 820.0
CAP_TOP = 170.0
XHEIGHT_TOP = 400.0
DIGIT_TOP = 186.0
ASC_TOP = 150.0
DESC_BOTTOM = 1010.0
AXIS = 570.0  # math axis (centre of '+', '=', fraction bars)
CJK_TOP, CJK_BOTTOM = 80.0, 920.0


@dataclass
class Glyph:
    char: str
    advance: float
    strokes: list[list[Point]]
    script: str = "latin"
    source: str = "builtin"
    lsb_hint: float = 0.0  # optional extra kerning hint
    meta: dict = field(default_factory=dict)

    def bbox(self):
        return bbox(p for s in self.strokes for p in s)

    def ink_extent_x(self) -> tuple[float, float]:
        if not self.strokes:
            return (0.0, self.advance)
        b = self.bbox()
        return (b[0], b[2])


class GlyphSet:
    """A named mapping char -> Glyph, optionally lazily built."""

    def __init__(self, name: str, glyphs: dict[str, Glyph] | None = None,
                 loader: Callable[[str], Glyph | None] | None = None):
        self.name = name
        self._glyphs: dict[str, Glyph] = dict(glyphs or {})
        self._loader = loader

    def __contains__(self, ch: str) -> bool:
        return self.get(ch) is not None

    def __len__(self) -> int:
        return len(self._glyphs)

    def chars(self) -> list[str]:
        return sorted(self._glyphs)

    def get(self, ch: str) -> Glyph | None:
        g = self._glyphs.get(ch)
        if g is None and self._loader is not None:
            g = self._loader(ch)
            if g is not None:
                self._glyphs[ch] = g
        return g

    def add(self, g: Glyph) -> None:
        self._glyphs[g.char] = g


def script_of(ch: str) -> str:
    cp = ord(ch)
    if ch.isdigit() and cp < 128:
        return "digit"
    if ch.isascii() and ch.isalpha():
        return "latin"
    if 0x4E00 <= cp <= 0x9FFF or 0x3400 <= cp <= 0x4DBF or 0x20000 <= cp <= 0x2FFFF:
        return "cjk"
    if 0x3000 <= cp <= 0x303F or 0xFF00 <= cp <= 0xFFEF or ch in "“”‘’…—":
        return "cjk_punct"
    if 0x0370 <= cp <= 0x03FF:
        return "greek"
    if ch.isascii():
        return "punct"
    cat = unicodedata.category(ch)
    if cat.startswith("S") or cat.startswith("P"):
        return "symbol"
    return "symbol"


def missing_glyph(ch: str) -> Glyph:
    """Visible, plotter-safe placeholder (a crossed box) for characters we cannot draw."""
    if script_of(ch) in ("cjk", "cjk_punct"):
        x0, x1, y0, y1, adv = 120.0, 880.0, 120.0, 880.0, 1000.0
    else:
        x0, x1, y0, y1, adv = 70.0, 430.0, 220.0, 820.0, 500.0
    box = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
    diag = [(x0, y0), (x1, y1)]
    return Glyph(ch, adv, [box, diag], script="missing", source="placeholder")


class FontStack:
    """Ordered list of glyph sets; first match wins."""

    def __init__(self, sets: Iterable[GlyphSet] = ()):
        self.sets: list[GlyphSet] = list(sets)
        self.missing: dict[str, int] = {}

    def add(self, gs: GlyphSet, first: bool = False) -> None:
        if first:
            self.sets.insert(0, gs)
        else:
            self.sets.append(gs)

    def lookup(self, ch: str) -> Glyph | None:
        for gs in self.sets:
            g = gs.get(ch)
            if g is not None:
                return g
        return None

    def glyph(self, ch: str) -> tuple[Glyph, bool]:
        """Return (glyph, is_missing).  Missing chars get a placeholder and are counted."""
        g = self.lookup(ch)
        if g is not None:
            return g, False
        self.missing[ch] = self.missing.get(ch, 0) + 1
        return missing_glyph(ch), True

    def has(self, ch: str) -> bool:
        return self.lookup(ch) is not None
