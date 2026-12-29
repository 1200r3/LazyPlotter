"""Chinese prose conventions (QA3-4): first-line indent, 省略号 and 破折号.

``layout/engine.py`` only wires two calls:

* :func:`paragraph_indent` - every body paragraph starts two characters in
  (clreq / Chinese school writing: 段首空两格), whatever its length and whether
  it opens with a Chinese character, a Latin letter, a digit or an inline
  formula.  Exceptions (start at the margin):

  - paragraphs whose prose contains no Chinese character at all (English text,
    a formula on its own) - a Western paragraph gets no Chinese indent;
  - paragraphs that open with a number or an answer label, which work like
    list markers and are written flush left so the label stands out (and
    match the parser's own list items ``1. ...``, never indented):
    ``一、`` ``（1）`` ``(a)`` ``1.`` ``1、`` ``①`` ``⑴`` ``⒈`` ``【解析】``
    ``例1`` and ``解：`` ``答：`` ``证明：`` ``证：`` ``分析：`` ``注：`` ``说明：``
    ``点评：`` ``评注：`` (see :data:`LABEL_RE`); ``1.5 kg`` is a number, not a label;
  - continuation paragraphs (``Block.cont``) - handled by the engine.

* :func:`cjk_marks` - on the atoms of one inline run, before the spacing passes:

  - a run of ``…`` next to Chinese text, or paired (``……``), is drawn on the
    middle line of the characters, one CJK cell per ``…``: ``……`` with the
    six-dot glyph ``@ellipsis_cjk`` (two characters wide, evenly spaced dots;
    one glyph, so the style's per-character squeeze and jitter cannot bunch
    the dots three and three), a lone ``…`` with the midline ellipsis ``⋯``.
    A single ``…`` between Latin text / formulas (``a, b, …, z``) keeps the
    baseline glyph; math ``\\ldots`` is untouched;
  - a run of two or more ``—`` (``——``) becomes one atom drawn with the
    two-em dash ``⸺``: one stroke two CJK cells long, no gap or jitter seam
    in the middle (a lone ``—`` is unchanged).

  Either run is a single atom, so it is never split over two lines; the atom
  keeps the source characters (``……``) for the line-breaking rules.
"""
from __future__ import annotations

import re

from ..fonts.glyph import script_of
from .boxes import GlyphNode, HBox, Kern

HAN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U0002ffff]")
_CN_NUM = "一二三四五六七八九十百零〇"
LABEL_RE = re.compile(
    r"\s*(?:"
    rf"[{_CN_NUM}]+[、．.]"                                   # 一、  二.
    rf"|[（(]\s*(?:\d+|[{_CN_NUM}]+|[A-Za-z])\s*[)）]"      # （1） (2) （一） (a)
    r"|\d+(?:[.．](?!\d)|[、)）])"                           # 1.  1、  1)  - not 1.5
    r"|[\u2460-\u24ff\u2776-\u2793]"                         # ① ⑴ ⒈ ❶ ...
    r"|【[^】]{1,8}】"                                        # 【解析】 【答案】
    r"|例\s*\d+"                                              # 例1  例 2
    r"|(?:解|答|证明|证|分析|注|说明|点评|评注)\s*[:：]"      # answer labels
    r")")

ELLIPSIS, MID_ELLIPSIS, ELLIPSIS_PAIR = "…", "⋯", "@ellipsis_cjk"
DASH, TWO_EM_DASH = "—", "⸺"
SHARED_MARKS = "“”‘’…—"  # also used in Western text: they do not make a context Chinese


def paragraph_indent(block, spec) -> float:
    """First-line indent (mm) of a ``para`` block (see the module doc); the engine zeroes it for ``cont``."""
    prose = "".join(i.value for i in block.inlines if i.kind == "text")
    opening = block.inlines[0].value if block.inlines and block.inlines[0].kind == "text" else ""
    if not HAN_RE.search(prose) or LABEL_RE.match(opening):
        return 0.0
    return spec.paragraph_indent * spec.em * (spec.cjk_advance + spec.cjk_spacing)


def _chinese(atom) -> bool:
    """A Chinese character or full-width punctuation mark (not a mark shared with Western text)."""
    return atom is not None and atom.kind == "cjk" and atom.char[:1] not in SHARED_MARKS \
        and script_of(atom.char[:1]) in ("cjk", "cjk_punct")


def _neighbour(atoms, i: int, step: int):
    j = i + step
    while 0 <= j < len(atoms) and atoms[j].kind == "space":
        j += step
    return atoms[j] if 0 <= j < len(atoms) else None


def _mark_atom(eng, atoms, i: int, j: int, em: float):
    """The atom replacing atoms[i:j] (a run of … or —), or None to keep them."""
    ch, n = atoms[i].char, j - i
    if ch == ELLIPSIS:
        if n < 2 and not (_chinese(_neighbour(atoms, i, -1)) or _chinese(_neighbour(atoms, j - 1, 1))):
            return None
        keys = [ELLIPSIS_PAIR] * (n // 2) + [MID_ELLIPSIS] * (n % 2)
    elif n >= 2:
        keys = [TWO_EM_DASH] * (n // 2) + [DASH] * (n % 2)
    else:
        return None
    nodes = []
    for key in keys:
        g, missing = eng.fonts.glyph(key)
        if missing:
            return None
        nodes.append(GlyphNode(g, em, char=key, script="cjk_punct"))
    return type(atoms[i])(HBox(nodes + [Kern(eng.spec.cjk_spacing * em)]), "cjk", ch * n)


def cjk_marks(eng, atoms: list, em: float) -> list:
    """Chinese 省略号 / 破折号 runs in one inline run (``em`` = CJK em in mm); see the module doc."""
    if not any(a.kind == "cjk" and a.char in (ELLIPSIS, DASH) for a in atoms):
        return atoms
    out, i = [], 0
    while i < len(atoms):
        a = atoms[i]
        if a.kind == "cjk" and a.char in (ELLIPSIS, DASH):
            j = i
            while j < len(atoms) and atoms[j].kind == "cjk" and atoms[j].char == a.char:
                j += 1
            new = _mark_atom(eng, atoms, i, j, em)
            out.extend([new] if new is not None else atoms[i:j])
            i = j
            continue
        out.append(a)
        i += 1
    return out
