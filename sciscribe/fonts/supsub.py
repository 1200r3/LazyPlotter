"""Unicode superscript / subscript digits in running text (QA5 M5).

Lab reports type ``cm²``, ``m³``, ``10⁻³`` and ``H₂O`` as plain Unicode, outside ``$...$``; no
glyph set had U+00B2 U+00B3 U+00B9 U+2070-U+207B U+2080-U+208B, so they came out as crossed
"missing" boxes.  This set *composes* them from the built-in digits, ``+`` and the bar of ``+`` -
no new hand-drawn paths: every glyph is its base glyph scaled by :data:`SCALE` (the math-mode
``sub_super_scale``), advance and side bearings included, so they sit beside the digits like the
digits sit beside each other.

* superscripts: the top of the ink stays on the digit top (:data:`~.glyph.DIGIT_TOP`, 186);
* subscripts: the foot of the ink drops :data:`SUB_DROP` below the baseline (820);
* ``⁺ ⁻ ₊ ₋`` are centred on the middle of their scaled digits.

The set is appended to the font stack *after* the STEM symbol table, so a symbol that exists there
(or in an external font placed first) always wins; math mode (``$x^2$``) typesets the ASCII
digits itself and never looks these code points up.
"""
from __future__ import annotations

from .glyph import BASELINE, DIGIT_TOP, Glyph, GlyphSet, script_of
from .latin import latin_set

SCALE = 0.62        # = mathtex MathParams.script_scale (style spec sub_super_scale)
SUB_DROP = 100.0    # font units: a subscript's foot sits this far below the baseline

SUPERSCRIPTS = {"\u2070": "0", "\u00b9": "1", "\u00b2": "2", "\u00b3": "3", "\u2074": "4", "\u2075": "5",
                "\u2076": "6", "\u2077": "7", "\u2078": "8", "\u2079": "9", "\u207a": "+", "\u207b": "-"}
SUBSCRIPTS = {chr(0x2080 + i): str(i) for i in range(10)}
SUBSCRIPTS.update({"\u208a": "+", "\u208b": "-"})

_DIGIT_MID = (DIGIT_TOP + BASELINE) / 2  # 503: the middle of a full-size digit


def _base(src: str) -> tuple[float, list, float]:
    """(advance, strokes, y of the glyph's vertical reference) of the full-size source glyph."""
    plus = latin_set().get("+")
    if src == "+":
        return plus.advance, plus.strokes, (plus.bbox()[1] + plus.bbox()[3]) / 2
    if src == "-":  # the bar of "+" (as wide as the plus, centred on the same axis)
        bar = [st for st in plus.strokes if st[0][1] == st[-1][1]]
        return plus.advance, bar, bar[0][0][1]
    g = latin_set().get(src)
    return g.advance, g.strokes, None


def _compose(ch: str, src: str, sup: bool) -> Glyph:
    adv, strokes, mid = _base(src)
    top = DIGIT_TOP if sup else BASELINE + SUB_DROP - (BASELINE - DIGIT_TOP) * SCALE
    if mid is None:   # a digit: its band [186, 820] maps to [top, top + 634 * SCALE]
        def ty(y: float) -> float:
            return top + (y - DIGIT_TOP) * SCALE
    else:             # a sign: centred on the middle of the scaled digits
        centre = top + (_DIGIT_MID - DIGIT_TOP) * SCALE

        def ty(y: float) -> float:
            return centre + (y - mid) * SCALE
    out = [[(x * SCALE, ty(y)) for x, y in st] for st in strokes]
    return Glyph(ch, round(adv * SCALE, 2), out, script=script_of(ch), source="supsub",
                 meta={"base": src, "position": "sup" if sup else "sub"})


def build_supsub() -> GlyphSet:
    gs = GlyphSet("unicode-supsub")
    for ch, src in SUPERSCRIPTS.items():
        gs.add(_compose(ch, src, True))
    for ch, src in SUBSCRIPTS.items():
        gs.add(_compose(ch, src, False))
    return gs


_CACHE: GlyphSet | None = None


def supsub_set() -> GlyphSet:
    global _CACHE
    if _CACHE is None:
        _CACHE = build_supsub()
    return _CACHE
