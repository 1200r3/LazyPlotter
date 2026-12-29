"""Written numbers move as one unit in the style layer (TEXT-QA).

Layer 2 of the deformer gives every glyph occurrence its own centre-of-mass
shift, rotation and scale.  Inside a number that independence is wrong: a
writer puts down ``3.000`` or ``101.325`` in one motion on one baseline, so a
digit shifted up by its own draw ("3.0 00": the first 0 raised, a hole after
it) reads as a broken number.  Digits of one number therefore

* share one vertical shift (drawn once per number) and keep only
  ``RUN_DY_OWN`` of their own,
* keep ``RUN_DX_OWN`` of their own horizontal shift (internal gaps stay even),
  ``RUN_ROT_OWN`` of their own rotation and ``RUN_STROKE_K`` of the per-stroke
  variation (end-point offsets and exit overshoot moved the ink edges and the
  feet of 1 / 4 / 7 by up to 0.05 em),
* scale and rotate about their common baseline instead of their own centre.

A number is a run of glyph instances that follow each other in emission order
on the same line and atom, at the same size, without a real gap, whose
characters match :data:`~sciscribe.layout.numerals.NUMBER_RE` (digits, a
decimal point or thousands comma between digits, a leading sign, a trailing
``%``) and that contains at least two glyphs.  The random numbers each glyph
draws are unchanged, so everything that is not a number deforms exactly as
before.
"""
from __future__ import annotations

from ..layout.numerals import NUMBER_RE

RUN_DY_OWN = 0.25
RUN_DX_OWN = 0.35
RUN_ROT_OWN = 0.6
RUN_STROKE_K = 0.6  # per-stroke variation (end offsets, overshoot) of a digit inside a number
RUN_CHARS = frozenset("0123456789.,+-\u2212%")
MAX_GAP_EM = 0.6  # a wider gap ends the number


def _joined(a, b) -> bool:
    if a.line != b.line or a.atom != b.atom or a.missing or b.missing:
        return False
    if abs(a.em - b.em) > 0.01 * max(a.em, b.em):
        return False
    if abs(b.y - a.y) > 0.25 * a.em:  # a different baseline (stacked axis ticks, a script)
        return False
    gap = b.x - (a.x + a.advance)
    return -0.3 * a.em <= gap <= MAX_GAP_EM * a.em


def number_runs(glyphs) -> dict[int, tuple]:
    """glyph index -> run key (line, atom, index of the first glyph) for the glyphs of written numbers."""
    runs: dict[int, tuple] = {}
    n = len(glyphs)
    i = 0
    while i < n:
        if glyphs[i].char not in RUN_CHARS:
            i += 1
            continue
        j = i
        while j + 1 < n and glyphs[j + 1].char in RUN_CHARS and _joined(glyphs[j], glyphs[j + 1]):
            j += 1
        if j > i:
            text = "".join(g.char for g in glyphs[i:j + 1])
            for m in NUMBER_RE.finditer(text):
                a, b = i + m.start(), i + m.end() - 1
                if b > a and any(c.isdigit() for c in m.group()):
                    key = (glyphs[a].line, glyphs[a].atom, a)
                    for k in range(a, b + 1):
                        runs[k] = key
        i = j + 1
    return runs


def run_jitter(dx: float, dy: float, rot: float, shared_dy: float) -> tuple[float, float, float]:
    """A digit's (dx, dy, rotation) inside a number, from its own draws and the number's shared shift."""
    return RUN_DX_OWN * dx, shared_dy + RUN_DY_OWN * dy, RUN_ROT_OWN * rot
