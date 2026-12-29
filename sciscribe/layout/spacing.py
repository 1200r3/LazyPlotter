"""Prose spacing refinements (TEXT-QA): full-width punctuation and CJK/Latin gaps.

Everything here post-processes atoms built by
:class:`~sciscribe.layout.engine.LayoutEngine`, so ``engine.py`` only wires two
calls (numbers have their own module, :mod:`sciscribe.layout.numerals`):

* :func:`refine_spacing` - on the atoms of one inline run (after
  ``LayoutEngine._cjk_spacing``):

  1. a space next to full-width punctuation is dropped (the mark carries its
     own blank: ``kPa ），`` -> ``kPa），``);
  2. the gap between a Chinese character and a Latin word / number / inline
     formula is set from the ink on both sides, so it *reads* as
     ``CJK_LATIN_INK`` em whatever the glyphs (``L``, ``1`` and formulas with
     side kerns used to give 0.24-0.35 em); a source space there is replaced,
     never added;
  3. full-width punctuation is compressed (simplified clreq): the outer blank
     of a bracket or quote is capped at ``OUTER_BLANK``, the inner blank of a
     quote at ``QUOTE_INNER_BLANK`` (a quote hugs the text it encloses, on both
     sides alike), and of two marks in a row the blank between them is squeezed
     (``）。`` ``。”`` -> one of them half-width; ``。“`` ``”“`` ``，“`` ``、（``
     keep ``PAIR_GAP_CLOSE_OPEN``);
  4. a full-width stop right after Latin text or an inline formula keeps at
     least ``STOP_AFTER_LATIN`` em of ink gap (QA2: ``R₃。`` read as ``R₃₀``).

* :func:`trim_line_edges` - on broken lines: an opening bracket at the start of
  a line and closing punctuation at its end lose their outer blank (no hole at
  the margin; a centred heading centres on its ink).

Full-width punctuation atoms carry their state in a ``punct`` attribute
(glyph node, left trim, right trim, tail kern); trims only ever remove blank
space next to the ink, the glyph itself is untouched.
"""
from __future__ import annotations

import math
from dataclasses import replace

from ..fonts.glyph import script_of
from .boxes import GlyphNode, HBox, Kern, Node
from .numerals import bind_number_units, unglue_atoms  # QA4-3: a number and its unit never split

OPENING = frozenset("（【「『“‘《〈〔［｛")
CLOSING = frozenset("）】」』”’》〉〕］｝")
STOPS = frozenset("，。、；：？！")  # mainland convention: ink on the left, blank on the right
FULLWIDTH_PUNCT = OPENING | CLOSING | STOPS

# all in em of the punctuation glyph (the CJK em)
OUTER_BLANK = 0.20          # most blank allowed on the outer side of a bracket / quote
PAIR_GAP_SAME = 0.10        # most ink gap between two closing (or two opening) marks in a row
PAIR_GAP_CLOSE_OPEN = 0.25  # ... between a closing mark / stop and an opening mark
LINE_START_BLANK = 0.03     # blank left before an opening bracket that starts a line
QUOTE_INNER_BLANK = 0.05    # most blank between a quote and the text it encloses (QA2: ” used to sit 0.13 em off)
QUOTES_OPEN = frozenset("“‘")
QUOTES_CLOSE = frozenset("”’")

# Chinese character <-> Latin / digits / inline math, in CJK em
CJK_LATIN_INK = 0.30        # visible ink-to-ink gap (the inserted kern averages ~0.2 em)
CJK_LATIN_MIN = 0.10        # bounds of the inserted kern
CJK_LATIN_MAX = 0.26
# least ink gap between Latin text / a formula and a following ，。、；：？！ - the same visible gap
# a Chinese character gets there, so the stop reads as text, not as part of the formula (QA2)
STOP_AFTER_LATIN = CJK_LATIN_INK

# ------------------------------------------------------------- ink extents
class _InkSink:
    """Records the horizontal ink extent of whatever a node emits."""

    def __init__(self) -> None:
        self.x0, self.x1 = math.inf, -math.inf

    def add_glyph(self, node: GlyphNode, x: float, y: float) -> None:
        if node.glyph.strokes:
            self.x0 = min(self.x0, x + node.ink_left)
            self.x1 = max(self.x1, x + node.ink_right)

    def add_strokes(self, strokes, role: str) -> None:
        for s in strokes:
            for px, _py in s:
                self.x0 = min(self.x0, px)
                self.x1 = max(self.x1, px)


def ink_blanks(node: Node) -> tuple[float, float] | None:
    """(blank left of the ink, blank right of the ink) inside ``node``'s advance, or None if inkless."""
    sink = _InkSink()
    node.emit(0.0, 0.0, sink)
    if sink.x0 > sink.x1:
        return None
    return sink.x0, node.width - sink.x1


# ------------------------------------------------------------- punctuation
def _punct_state(atom):
    """[glyph node, left trim, right trim, tail kern] of a full-width punctuation atom, else None."""
    st = getattr(atom, "punct", None)
    if st is not None:
        return st
    if atom.kind != "cjk" or atom.char not in FULLWIDTH_PUNCT or not isinstance(atom.node, HBox):
        return None
    kids = atom.node.children
    if not kids or not isinstance(kids[0], GlyphNode) or kids[0].missing or not kids[0].glyph.strokes:
        return None
    if not all(isinstance(k, Kern) for k in kids[1:]):
        return None
    st = [kids[0], 0.0, 0.0, sum(k.width for k in kids[1:])]
    atom.punct = st
    return st


def _blanks(st) -> tuple[float, float]:
    """Remaining (left, right) blank of a punctuation atom after its trims."""
    gn, lt, rt, _tail = st
    return gn.ink_left - lt, (gn.width - gn.ink_right) - rt


def _rebuild(atom) -> None:
    gn, lt, rt, tail = atom.punct
    atom.node = HBox([Kern(-lt), gn, Kern(tail - rt)])


def _trim_left(st, keep: float) -> None:
    """Shrink the blank on the left of the ink to at most ``keep`` (mm)."""
    left, _ = _blanks(st)
    if left > keep:
        st[1] += left - keep


def _trim_right(st, keep: float) -> None:
    _, right = _blanks(st)
    if right > keep:
        st[2] += right - keep


def _pad_left(st, want: float) -> None:
    """Grow the blank on the left of the ink to at least ``want`` (mm)."""
    left, _ = _blanks(st)
    if left < want:
        st[1] -= want - left


def _compress_pair(a, b) -> None:
    """Squeeze the blank between two full-width marks in a row (simplified clreq)."""
    sa, sb = a.punct, b.punct
    em = sa[0].em
    a_close = a.char in CLOSING or a.char in STOPS
    b_open = b.char in OPENING
    if a_close and not b_open:  # ）。 。” ”， ...: the first mark goes half-width
        target = PAIR_GAP_SAME * em
        _trim_right(sa, max(0.0, target - _blanks(sb)[0]))
    elif a_close and b_open:  # 。“ ”“ ，“ 、（ ...: a little air stays
        target = PAIR_GAP_CLOSE_OPEN * em
        _trim_right(sa, max(0.0, target - _blanks(sb)[0]))
        _trim_left(sb, max(0.0, target - _blanks(sa)[1]))
    elif a.char in OPENING and b_open:  # （“ 《【 ...: the second mark goes half-width
        target = PAIR_GAP_SAME * em
        _trim_left(sb, max(0.0, target - _blanks(sa)[1]))


# ------------------------------------------------------------------ public
def _is_cjk(a) -> bool:
    return a.kind == "cjk" and script_of(a.char[:1]) == "cjk"


def _is_latin(a) -> bool:
    return a.kind in ("text", "math")


def refine_spacing(atoms: list, em: float) -> list:
    """Spacing pass over the atoms of one inline run (``em`` = CJK em in mm); see the module doc."""
    marks = [_punct_state(a) is not None for a in atoms]
    if not any(marks) and not any(a.kind == "space" for a in atoms):
        return atoms
    # 1. no space next to full-width punctuation
    out = []
    for i, a in enumerate(atoms):
        if a.kind == "space":
            prev = next((j for j in range(i - 1, -1, -1) if atoms[j].kind != "space"), None)
            nxt = next((j for j in range(i + 1, len(atoms)) if atoms[j].kind != "space"), None)
            if (prev is not None and marks[prev]) or (nxt is not None and marks[nxt]):
                continue
        out.append(a)
    # 2. CJK <-> Latin / math gap from the ink on both sides
    for i in range(1, len(out) - 1):
        a, prev, nxt = out[i], out[i - 1], out[i + 1]
        if a.kind != "space" or not ((_is_cjk(prev) and _is_latin(nxt)) or (_is_latin(prev) and _is_cjk(nxt))):
            continue
        left, right = ink_blanks(prev.node), ink_blanks(nxt.node)
        if left is None or right is None:
            continue
        w = CJK_LATIN_INK * em - (left[1] + right[0])
        out[i] = replace(a, node=Kern(min(CJK_LATIN_MAX * em, max(CJK_LATIN_MIN * em, w))))
    # 3. full-width punctuation: outer blanks of brackets / quotes, then marks in a row
    for a in out:
        st = getattr(a, "punct", None)
        if st is None:
            continue
        if a.char in OPENING:
            _trim_left(st, OUTER_BLANK * st[0].em)
            if a.char in QUOTES_OPEN:
                _trim_right(st, QUOTE_INNER_BLANK * st[0].em)
        elif a.char in CLOSING:
            _trim_right(st, OUTER_BLANK * st[0].em)
            if a.char in QUOTES_CLOSE:
                _trim_left(st, QUOTE_INNER_BLANK * st[0].em)
    for a, b in zip(out, out[1:]):
        if getattr(a, "punct", None) is not None and getattr(b, "punct", None) is not None:
            _compress_pair(a, b)
    # 4. a full-width stop after Latin text / a formula: a CJK-sized gap, not a subscript-like dot
    for prev, a in zip(out, out[1:]):
        st = getattr(a, "punct", None)
        if st is None or a.char not in STOPS or not _is_latin(prev):
            continue
        blanks = ink_blanks(prev.node)
        if blanks is not None:
            _pad_left(st, STOP_AFTER_LATIN * st[0].em - blanks[1])
    for a in out:
        if getattr(a, "punct", None) is not None:
            _rebuild(a)
    out = bind_number_units(out)  # QA4-3: glue number + unit into one unbreakable atom
    return out


def trim_line_edges(lines: list) -> list:
    """Opening bracket at a line start / closing punctuation at a line end lose their outer blank."""
    for ln in lines:
        ln.atoms = unglue_atoms(ln.atoms)  # QA4-3: the lines are cut, number and unit are separate atoms again
    for ln in lines:
        if not ln.atoms:
            continue
        first, last = ln.atoms[0], ln.atoms[-1]
        st = getattr(first, "punct", None)
        if st is not None and first.char in OPENING:
            _trim_left(st, LINE_START_BLANK * st[0].em)
            _rebuild(first)
        st = getattr(last, "punct", None)
        if st is not None and (last.char in CLOSING or last.char in STOPS):
            _trim_right(st, 0.0)
            _rebuild(last)
    return lines
