"""Numbers in prose, table cells and plot labels are spaced by their ink (TEXT-QA).

A word is laid out with the font advances plus a uniform Latin tracking.  For a
*number* (``3.000``, ``-0.30``, ``101.325``, ``12,500``, ``95%``) that gave
uneven holes: the narrow ``1`` kept wide side bearings and the decimal point a
210-unit advance, so "6.35" read as "6. 35" and "101.325" as "1 0 1. 3 2 5",
and the style layer's independent per-digit jitter then opened "3.0 00"
(that half is fixed in :mod:`sciscribe.style.runs`).

:func:`word_kerns` gives every pair of neighbours inside a number the same
*visible* gap (ink to ink, in the em of the digits): digit-digit
``DIGIT_GAP``, a decimal point or thousands comma close to its digits, a sign
or ``%`` attached.  Everything that is not a number (words; ``H2O`` or
``v3.05`` - digits right after a letter are an index or a label) keeps the
uniform tracking.  ``LayoutEngine.text_atoms`` is the only caller; table cells
(``layout/tables.py``) and plot labels reach it through ``inline_atoms``.
"""
from __future__ import annotations

import re
from dataclasses import replace

from .boxes import GlyphNode, HBox

DIGITS = "0123456789"
SIGNS = "-+\u2212"
# a number starts after a non-alphanumeric (``v3.05`` / ``H2O`` are labels, not numbers)
NUMBER_RE = re.compile(r"(?<![A-Za-z0-9.,])[-+\u2212]?[0-9]+(?:[.,][0-9]+)*%?")

# visible ink gaps between neighbours inside a number (em of the digits)
# QA5 M2: 0.20 / 0.13 / 0.15 read "0.10 0 0" and "4 9.8" beside the 0.04-tracked letters
DIGIT_GAP = 0.15                         # 0 0 (was 0.20, the pre-TEXT-QA median)
POINT_BEFORE, POINT_AFTER = 0.11, 0.13   # 3 . 0  (was 0.13 / 0.15; still tighter than DIGIT_GAP)
COMMA_BEFORE, COMMA_AFTER = 0.07, 0.19   # 12 , 500
SIGN_GAP = 0.10                          # - 0.30
PERCENT_GAP = 0.08                       # 95 %


def number_gap(a: str, b: str) -> float | None:
    """Target ink gap (em) between neighbours ``a`` ``b`` of a number, None for other pairs."""
    da, db = a in DIGITS, b in DIGITS
    if da and db:
        return DIGIT_GAP
    if da and b == ".":
        return POINT_BEFORE
    if a == "." and db:
        return POINT_AFTER
    if da and b == ",":
        return COMMA_BEFORE
    if a == "," and db:
        return COMMA_AFTER
    if a in SIGNS and db:
        return SIGN_GAP
    if da and b == "%":
        return PERCENT_GAP
    return None


def word_kerns(word: list[GlyphNode], tracking: float, em: float) -> list[float]:
    """Kerns between the glyphs of one word: ``tracking``, except inside numbers (ink-based)."""
    kerns = [tracking] * max(0, len(word) - 1)
    text = "".join(g.char for g in word)
    if len(text) != len(word) or not any(c in DIGITS for c in text):
        return kerns
    for m in NUMBER_RE.finditer(text):
        for i in range(m.start(), m.end() - 1):
            a, b = word[i], word[i + 1]
            t = number_gap(a.char, b.char)
            if t is None or a.missing or b.missing or not a.glyph.strokes or not b.glyph.strokes:
                continue
            kerns[i] = t * a.em - ((a.width - a.ink_right) + b.ink_left)
    return kerns


# ---------------------------------------------------------------- QA4-3: a number keeps its unit
# "within 30 | s." / "5.0 | cm" / "25 | ℃" used to be split over two lines: the space between a
# number and its unit was an ordinary break.  :func:`bind_number_units` glues ``number, space,
# unit`` into one :class:`Glued` atom (the line breaker never splits an atom), so the pair moves to
# the next line together; once the lines are cut, :func:`unglue_atoms` puts the three original
# atoms back (``spacing.trim_line_edges``), so the emitted atoms - and the style layer's per-atom
# jitter, slope and number runs - are exactly what they were before.
# The unit test is a conservative whitelist - SI symbols (with the common prefixes), compounds of
# them (``mol/L``, ``kg·m⁻²``, ``J/(mol·K)``, ``m/s^2``), ℃ % ‰ ° and spelled-out unit words
# (``seconds``) - so "page 3 of" or "3 as" stay breakable.
TRAIL = ".,;:!?)]}\u201d\u2019\"'\u3002\uff0c\uff1b\uff1a\uff09"
SYMBOL_UNITS = frozenset(["\u2103", "\u2109", "%", "\uff05", "\u2030", "\u00b0", "\u00b0C", "\u00b0F", "K"])
BASE_UNITS = frozenset("m g s A K N J W C V F \u03a9 S T H L l Pa Hz Wb mol eV M".split())
PREFIXES = frozenset("kMGm\u03bc\u00b5np")       # kilo mega giga milli micro nano pico
CD_BASES = frozenset("m L l g".split())          # centi- / deci- only for cm dm cL dL cg ...
OTHER_UNITS = frozenset("min h hPa bar atm mmHg cal kcal dB ppm ppb rpm keV MeV GeV Da kDa \u00c5 \u00b0C".split())
WORD_UNITS = frozenset("""second seconds sec secs minute minutes mins hour hours hr hrs day days
    meter meters metre metres kilometer kilometers kilometre kilometres centimeter centimeters
    centimetre centimetres millimeter millimeters millimetre millimetres gram grams kilogram
    kilograms milligram milligrams liter liters litre litres milliliter milliliters millilitre
    millilitres mole moles volt volts amp amps ampere amperes ohm ohms watt watts joule joules
    newton newtons pascal pascals kelvin degree degrees percent hertz calorie calories""".split())
_EXP = r"(?:\^[-\u2212+]?\d+|\^\{[-\u2212+]?\d+\}|[\u207a\u207b]?[\u2070\u00b9\u00b2\u00b3\u2074-\u2079]+)"
_TOKEN_RE = re.compile(r"(?P<base>[^\d^\u207a\u207b\u2070\u00b9\u00b2\u00b3\u2074-\u2079]+)(?P<exp>" + _EXP
                       + r"|[-\u2212]?\d)?")
_NUM_WORD_RE = re.compile(r"[(\[\u201c\u2018\"'\uff08]?[-+\u2212\u00b1~\u2248]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
                          r"(?:[\u2013~-]\d+(?:\.\d+)?)?"
                          r"(?:[\u00d7\u00b7]10[\u207a\u207b]?[\u2070\u00b9\u00b2\u00b3\u2074-\u2079]+)?")
# a formula that ends in a number or a power of ten (``$2.0\times10^5$ N/C``), not in an index (``t_2``)
_MATH_NUM_RE = re.compile(r"(?:(?<![_^{\d.])\d+(?:\.\d+)?|10\^\{?[-\u2212]?\d+\}?)\s*$")


def _unit_token(tok: str, compound: bool) -> bool:
    m = _TOKEN_RE.fullmatch(tok)
    if m is None:
        return False
    base, exp = m["base"], m["exp"] or ""
    if exp and (exp[0].isdigit() or exp[0] in "-\u2212"):
        if not compound:  # "m2" alone is a label, "m/s2" is a unit
            return False
    if base in BASE_UNITS or base in OTHER_UNITS:
        return True
    head, rest = base[:1], base[1:]
    if head in PREFIXES and rest in BASE_UNITS:
        return True
    return head in "cd" and rest in CD_BASES


def is_unit(word: str) -> bool:
    """True when ``word`` (trailing punctuation ignored) is a unit symbol / unit word (see above)."""
    w = word.rstrip(TRAIL)
    if not w:
        return False
    if w in SYMBOL_UNITS or w in OTHER_UNITS or w.lower() in WORD_UNITS:
        return True
    if "/" in w:
        w = w.replace("(", "").replace(")", "")
    toks = re.split(r"[/\u00b7\u22c5\u2219*]", w)
    return all(toks) and all(_unit_token(t, len(toks) > 1) for t in toks)


def _is_number_atom(a) -> bool:
    if a.kind == "text":
        return _NUM_WORD_RE.fullmatch(a.char) is not None
    return a.kind == "math" and _MATH_NUM_RE.search(a.char) is not None


def _is_unit_atom(a) -> bool:
    if a.kind == "text":
        return is_unit(a.char)
    return a.kind == "cjk" and a.char in SYMBOL_UNITS  # a full-width ％


class Glued(HBox):
    """The nodes of ``number, space, unit`` side by side; ``parts`` keeps the three atoms."""

    def __init__(self, parts):
        super().__init__([p.node for p in parts])
        self.parts = list(parts)


def bind_number_units(atoms: list) -> list:
    """``number, space, unit`` -> one atom, so no line break falls between a number and its unit."""
    if len(atoms) < 3:
        return atoms
    out = []
    i = 0
    while i < len(atoms):
        a = atoms[i]
        if (i + 2 < len(atoms) and atoms[i + 1].kind == "space" and _is_number_atom(a)
                and _is_unit_atom(atoms[i + 2])):
            u = atoms[i + 2]
            out.append(replace(a, node=Glued(atoms[i:i + 3]), char=f"{a.char} {u.char}"))
            i += 3
            continue
        out.append(a)
        i += 1
    return out


def unglue_atoms(atoms: list) -> list:
    """The atoms with every :class:`Glued` one replaced by its three parts again."""
    if not any(isinstance(a.node, Glued) for a in atoms):
        return atoms
    out = []
    for a in atoms:
        out.extend(a.node.parts if isinstance(a.node, Glued) else [a])
    return out
