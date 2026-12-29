"""Loader for ``stem_symbols.json`` - the single-line STEM symbol database."""
from __future__ import annotations

import json
from pathlib import Path

from ..geometry import flatten_arc
from .glyph import BASELINE, Glyph, GlyphSet
from .latin import latin_set
from .pathdsl import parse

SYMBOLS_PATH = Path(__file__).with_name("stem_symbols.json")


def _compose(spec: dict) -> list:
    """Ring + centred inner text (circled digits, meters), optional horizontal leads."""
    strokes = []
    if "ring" in spec:
        cx, cy, r = spec["ring"]
        if "leads" in spec:
            x0, x1 = spec["leads"]
            strokes.append([(x0, cy), (cx - r, cy)])
            strokes.append([(cx + r, cy), (x1, cy)])
        strokes.append(flatten_arc(cx, cy, r, r, -90, 270, 2.0))
        inner = spec.get("inner", "")
        s = float(spec.get("scale", 0.55))
        lat = latin_set()
        width = sum(lat.get(ch).advance for ch in inner) * s
        x = cx - width / 2
        # vertically centre the ink of the inner text on the ring centre
        ys = [v for ch in inner for st in lat.get(ch).strokes for _, v in st]
        mid = (min(ys) + max(ys)) / 2 if ys else (186 + BASELINE) / 2
        for ch in inner:
            g = lat.get(ch)
            for st in g.strokes:
                strokes.append([(x + u * s, cy + (v - mid) * s) for u, v in st])
            x += g.advance * s
    return strokes


def load_symbol_table(path: Path | None = None) -> dict:
    with open(path or SYMBOLS_PATH, "r", encoding="utf-8") as fh:
        return json.load(fh)


def build_symbol_set(path: Path | None = None) -> GlyphSet:
    data = load_symbol_table(path)
    gs = GlyphSet("stem-symbols")
    for key, entry in data["symbols"].items():
        if "path" in entry:
            strokes = parse(entry["path"])
        elif "compose" in entry:
            strokes = _compose(entry["compose"])
        else:
            raise ValueError(f"symbol {key!r} has neither path nor compose")
        gs.add(Glyph(key, float(entry["adv"]), strokes, script="symbol" if entry.get("cat") != "cjk_punct" else "cjk_punct",
                     source="stem-symbols", meta={"name": entry.get("name", ""), "cat": entry.get("cat", "")}))
    return gs


_CACHE: GlyphSet | None = None


def symbol_set() -> GlyphSet:
    global _CACHE
    if _CACHE is None:
        _CACHE = build_symbol_set()
    return _CACHE


def symbols_grid_document(cols: int = 8, cell: float = 23.0, em: float = 9.0, title: str = "sciscribe STEM single-line symbols"):
    """A DocumentIR showing every symbol of the database with its code point / name label."""
    from ..ir import INK, DocumentIR, GlyphInstance, PageIR, Stroke
    from .glyph import UPM

    data = load_symbol_table()
    gs = symbol_set()
    lat = latin_set()
    keys = list(data["symbols"])
    rows = (len(keys) + cols - 1) // cols
    margin = 10.0
    width = margin * 2 + cols * cell
    height = margin * 2 + 14 + rows * cell
    page = PageIR(width, height)

    def text(s: str, x: float, y: float, size: float) -> None:
        k = size / UPM
        for ch in s:
            g = lat.get(ch) or lat.get("?")
            gi = page.add_glyph(GlyphInstance(ch, "latin", x, y, size, g.advance * k))
            for st in g.strokes:
                page.strokes.append(Stroke([(x + u * k, y + (v - BASELINE) * k) for u, v in st], INK, "label", gi))
            x += g.advance * k

    text(title + f"  ({len(keys)} symbols)", margin, margin + 6, 5.0)
    for i, key in enumerate(keys):
        r, c = divmod(i, cols)
        x0 = margin + c * cell
        y0 = margin + 14 + r * cell
        page.strokes.append(Stroke([(x0, y0), (x0 + cell, y0), (x0 + cell, y0 + cell), (x0, y0 + cell), (x0, y0)],
                                   "guide", "frame"))
        g = gs.get(key)
        k = em / UPM
        gx = x0 + (cell - g.advance * k) / 2
        base = y0 + 3.5 + (BASELINE - 100) * k
        gi = page.add_glyph(GlyphInstance(key, "symbol", gx, base, em, g.advance * k))
        for st in g.strokes:
            page.strokes.append(Stroke([(gx + u * k, base + (v - BASELINE) * k) for u, v in st], INK, "symbol", gi))
        label = key[1:] if key.startswith("@") else "U+%04X" % ord(key[0])
        lsize = 2.6 if len(label) < 12 else 2.0
        text(label[:16], x0 + 1.2, y0 + cell - 1.4, lsize)
    return DocumentIR([page], {"title": title, "symbols": len(keys)})
