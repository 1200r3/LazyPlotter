"""VectorIR - the single source of truth shared by every renderer and backend.

Conventions (identical for SVG, PDF, G-code and the HTML player):

* units are **millimetres**;
* the origin is the **top-left corner of the page**, x grows to the right,
  y grows **downwards** (exactly like SVG);
* a :class:`Stroke` is one continuous pen-down polyline;
* ``kind="ink"`` strokes are plotted, ``kind="guide"`` strokes (ruled paper,
  frames, debug marks) are only ever drawn by the visual renderers.

The IR also keeps light-weight *glyph instance* records so that the style
engine can deform every glyph around its own em box after layout.
"""
from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from typing import Iterable, Iterator

from .geometry import Point, bbox, polyline_length, union_bbox

INK = "ink"
GUIDE = "guide"


@dataclass
class Stroke:
    points: list[Point]
    kind: str = INK
    role: str = "glyph"  # glyph | rule | radical | delimiter | arrow | symbol | decoration | test
    glyph: int = -1  # index into PageIR.glyphs (-1: not tied to a glyph)
    weight: float = 1.0  # relative pen weight hint for the realistic renderer
    line: int = -1  # layout line (for strokes not tied to a glyph: rules, radicals, arrows)
    atom: int = -1  # layout atom on that line

    def length(self) -> float:
        return polyline_length(self.points)

    def bbox(self):
        return bbox(self.points)

    def is_ink(self) -> bool:
        return self.kind == INK

    def to_dict(self) -> dict:
        d = {"p": [[round(x, 4), round(y, 4)] for x, y in self.points]}
        if self.kind != INK:
            d["k"] = self.kind
        if self.role != "glyph":
            d["r"] = self.role
        if self.glyph >= 0:
            d["g"] = self.glyph
        if self.weight != 1.0:
            d["w"] = round(self.weight, 3)
        if self.line >= 0:
            d["l"] = self.line
            d["a"] = self.atom
        return d

    @staticmethod
    def from_dict(d: dict) -> "Stroke":
        return Stroke(
            points=[(float(x), float(y)) for x, y in d["p"]],
            kind=d.get("k", INK),
            role=d.get("r", "glyph"),
            glyph=int(d.get("g", -1)),
            weight=float(d.get("w", 1.0)),
            line=int(d.get("l", -1)),
            atom=int(d.get("a", -1)),
        )


@dataclass
class GlyphInstance:
    """One placed glyph.  (x, y) is the baseline-left origin in page mm."""

    char: str
    script: str  # latin | digit | cjk | symbol | punct | math | missing
    x: float
    y: float
    em: float  # mm per 1000 font units
    advance: float  # mm
    line: int = 0
    atom: int = 0  # index of the top-level layout atom on its line
    occurrence: int = 0  # n-th time this char appears in the document
    missing: bool = False
    source: str = ""  # FONT-030: Glyph.source of the drawn glyph (runtime only, see to_dict)

    def to_dict(self) -> dict:
        d = asdict(self)
        d.pop("source", None)  # vectorir/1 JSON stays byte-identical; provenance is summarised in the stats
        for k in ("x", "y", "em", "advance"):
            d[k] = round(d[k], 4)
        return d


@dataclass
class PageIR:
    width: float
    height: float
    number: int = 1
    strokes: list[Stroke] = field(default_factory=list)
    glyphs: list[GlyphInstance] = field(default_factory=list)
    background: dict = field(default_factory=dict)
    meta: dict = field(default_factory=dict)

    def ink(self) -> Iterator[Stroke]:
        return (s for s in self.strokes if s.kind == INK)

    def guides(self) -> Iterator[Stroke]:
        return (s for s in self.strokes if s.kind != INK)

    def ink_bbox(self):
        return union_bbox(s.bbox() for s in self.ink() if s.points)

    def add_glyph(self, g: GlyphInstance) -> int:
        self.glyphs.append(g)
        return len(self.glyphs) - 1

    def to_dict(self) -> dict:
        return {
            "width": self.width,
            "height": self.height,
            "number": self.number,
            "background": self.background,
            "meta": self.meta,
            "glyphs": [g.to_dict() for g in self.glyphs],
            "strokes": [s.to_dict() for s in self.strokes],
        }

    @staticmethod
    def from_dict(d: dict) -> "PageIR":
        return PageIR(
            width=float(d["width"]),
            height=float(d["height"]),
            number=int(d.get("number", 1)),
            strokes=[Stroke.from_dict(s) for s in d.get("strokes", [])],
            glyphs=[GlyphInstance(**g) for g in d.get("glyphs", [])],
            background=d.get("background", {}),
            meta=d.get("meta", {}),
        )


@dataclass
class DocumentIR:
    pages: list[PageIR] = field(default_factory=list)
    meta: dict = field(default_factory=dict)

    SCHEMA = "sciscribe.vectorir/1"

    def ink_strokes(self) -> Iterable[tuple[PageIR, Stroke]]:
        for page in self.pages:
            for s in page.ink():
                yield page, s

    def stats(self) -> dict:
        strokes = points = 0
        length = 0.0
        missing = 0
        glyphs = 0
        for page in self.pages:
            glyphs += len(page.glyphs)
            missing += sum(1 for g in page.glyphs if g.missing)
            for s in page.ink():
                strokes += 1
                points += len(s.points)
                length += s.length()
        return {
            "pages": len(self.pages),
            "ink_strokes": strokes,
            "points": points,
            "ink_length_mm": round(length, 1),
            "glyphs": glyphs,
            "missing_glyphs": missing,
        }

    def validate(self) -> list[str]:
        """Return a list of problems (empty == valid)."""
        problems = []
        for page in self.pages:
            for i, s in enumerate(page.strokes):
                if len(s.points) < 1:
                    problems.append(f"page {page.number} stroke {i}: empty")
                for x, y in s.points:
                    if not (math.isfinite(x) and math.isfinite(y)):
                        problems.append(f"page {page.number} stroke {i}: non-finite point")
                        break
                if s.glyph >= len(page.glyphs):
                    problems.append(f"page {page.number} stroke {i}: dangling glyph ref {s.glyph}")
        return problems

    def to_json(self, indent: int | None = None) -> str:
        return json.dumps(
            {"schema": self.SCHEMA, "meta": self.meta, "pages": [p.to_dict() for p in self.pages]},
            ensure_ascii=False,
            indent=indent,
            separators=(",", ":") if indent is None else None,
        )

    @staticmethod
    def from_json(text: str) -> "DocumentIR":
        data = json.loads(text)
        if data.get("schema") != DocumentIR.SCHEMA:
            raise ValueError(f"unsupported IR schema: {data.get('schema')!r}")
        return DocumentIR(pages=[PageIR.from_dict(p) for p in data["pages"]], meta=data.get("meta", {}))
