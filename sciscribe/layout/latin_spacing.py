"""Optical spacing of Latin letters and words in running text (QA4 H3).

The built-in single-line Latin glyphs carry generous side bearings (about 0.09 em a side) and the
layout added a 0.04 em tracking on top, so the letters of a word stood about 0.21 em apart while a
word space was only about 2.2 times that.  Once the style layer jittered the letters, a hand read
"concentrationof" next to "hydro chl oric"; even unstyled, ``t`` (stem far right of its crossbar),
``l`` and ``i`` opened holes inside words ("concentra tion", "lit tle").

Here two neighbouring letters of one word are spaced by their *optical* gap: the white between the
right profile of the left glyph and the left profile of the right glyph, sampled in horizontal
bands from the ascender line to the baseline.  Bands in the x-height zone count fully, bands above
it ``ASCENDER_WEIGHT``; each band's white is capped at the narrowest band + ``DEPTH`` em, so an open
side (``c``, ``r``, ``L``, the crossbar of ``T``) does not pull its neighbour in too far.  The kern
makes the weighted mean ``LETTER_GAP`` em, but never leaves less than ``MIN_INK`` em of real white
in any band - except between two crossbars (the bars of ``tt``, ``ft``: both band ends on a near-
horizontal stroke), which may come to ``MIN_BAR`` em, as a hand writes them almost as one stroke.
The bands alone miss a diagonal approach - the end of the arm of ``r`` and the top of the bowl of
``a`` / ``o`` sit in neighbouring bands (QA5 H3: ``ra`` 0.08 mm, ``ro`` touching) - so the kern is also
widened until the true 2-D distance between the facing sides of the two glyphs is ``MIN_INK``
(crossbar against crossbar excepted).  The result depends only on the two glyphs, so it is cached.  A word space between two letters is set the same way to ``WORD_GAP`` em of optical
white (at least ``WORD_GAP_RATIO`` times the letter gap), within ``SPACE_MIN``..``SPACE_MAX`` em.

Everything is measured on the glyphs' own strokes, so an external Latin font (``--font``) is
spaced by the same rule; pairs that are not two letters (digits - see ``numerals.py`` -,
punctuation, symbols, CJK) keep the plain tracking.
"""
from __future__ import annotations

import math

from ..fonts.glyph import BASELINE, UPM, XHEIGHT_TOP

LETTER_GAP = 0.165  # em: optical white between two letters of one word
WORD_GAP = 0.52  # em: optical white of a word space between two letters
WORD_GAP_RATIO = 3.2  # a word space is at least this many letter gaps
MIN_INK = 0.11  # em centre line to centre line (~0.7 mm at the default size: a 0.42 mm pen leaves ~0.3 mm white)
MIN_BAR = 0.04  # em: two crossbars at the same height (tt, ft) may come this close
BAR_SLOPE = 0.25  # a segment with |dy| <= BAR_SLOPE x |dx| is a crossbar
DEPTH = 0.10  # em: a band counts at most this much wider than the narrowest band
ASCENDER_WEIGHT = 0.4  # weight of a band above the x-height (cap / ascender zone)
KERN_MIN, KERN_MAX = -0.14, 0.06  # em: bounds of the letter kern
SPACE_MIN, SPACE_MAX = 0.22, 0.48  # em: bounds of the word-space kern
BAND = 25.0  # font units per band
TOP = 150.0  # font units: highest band (ascender line)
STEP = 8.0  # font units: densification step of the strokes


def is_letter(node) -> bool:
    """A Latin (or Greek) letter glyph that has ink: the pairs this module spaces."""
    g = getattr(node, "glyph", None)
    return (g is not None and not getattr(node, "missing", False) and bool(g.strokes)
            and len(node.char) == 1 and node.char.isalpha() and node.script in ("latin", "greek"))


def _profile(glyph) -> tuple[list, list, list, list]:
    """``(left, right, left_bar, right_bar)`` per band from ``TOP`` to the baseline: the ink x at each
    side (None: no ink) and whether that extreme lies on a crossbar; cached on the glyph."""
    cached = glyph.meta.get("_latin_profile") if isinstance(glyph.meta, dict) else None
    if cached is not None:
        return cached
    n = int(math.ceil((BASELINE - TOP) / BAND))
    left: list = [None] * n
    right: list = [None] * n
    lbar = [False] * n
    rbar = [False] * n

    def add(x: float, y: float, bar: bool) -> None:
        i = int((y - TOP) // BAND)
        if 0 <= i < n:
            if left[i] is None or x < left[i]:
                left[i], lbar[i] = x, bar
            if right[i] is None or x > right[i]:
                right[i], rbar[i] = x, bar

    for stroke in glyph.strokes:
        if len(stroke) == 1:
            add(*stroke[0], False)
        for (x0, y0), (x1, y1) in zip(stroke, stroke[1:]):
            bar = abs(y1 - y0) <= BAR_SLOPE * abs(x1 - x0)
            k = max(1, int(math.hypot(x1 - x0, y1 - y0) // STEP))
            for j in range(k + 1):
                t = j / k
                add(x0 + (x1 - x0) * t, y0 + (y1 - y0) * t, bar)
    out = (left, right, lbar, rbar)
    if isinstance(glyph.meta, dict):
        glyph.meta["_latin_profile"] = out
    return out


def optical_white(a, b) -> tuple[float, float, float] | None:
    """``(optical white, narrowest white, least white the kern must keep)`` in font units between
    glyph nodes ``a`` and ``b`` set side by side (b starts at a's advance), or None when no band has
    ink in both.  The last value is ``MIN_INK`` minus the narrowest white of the bands that are not
    crossbar against crossbar, or ``MIN_BAR`` minus that of the crossbar bands, whichever is larger."""
    _, ra, _, rbar = _profile(a.glyph)
    lb, _, lbar, _ = _profile(b.glyph)
    scale = b.em / a.em if a.em > 0 else 1.0  # same em inside one word; guard anyway
    rows = []
    for i, (r, l) in enumerate(zip(ra, lb)):
        if r is None or l is None:
            continue
        w = 1.0 if TOP + (i + 0.5) * BAND >= XHEIGHT_TOP else ASCENDER_WEIGHT
        rows.append(((a.glyph.advance - r) + l * scale, w, rbar[i] and lbar[i]))
    if not rows:
        return None
    narrow = min(g for g, _, _ in rows)
    cap = narrow + DEPTH * UPM
    total = sum(w for _, w, _ in rows)
    keep = max([MIN_INK * UPM - g for g, _, bar in rows if not bar]
               + [MIN_BAR * UPM - g for g, _, bar in rows if bar])
    return sum(min(g, cap) * w for g, w, _ in rows) / total, narrow, keep


FACING = 260.0  # font units: how far into each glyph the 2-D clearance looks for the facing side


def _points(glyph) -> list:
    """Densified ink points ``(x, y, on_crossbar)`` of a glyph in font units, cached on the glyph."""
    cached = glyph.meta.get("_latin_points") if isinstance(glyph.meta, dict) else None
    if cached is not None:
        return cached
    pts = []
    for stroke in glyph.strokes:
        if len(stroke) == 1:
            pts.append((stroke[0][0], stroke[0][1], False))
        for (x0, y0), (x1, y1) in zip(stroke, stroke[1:]):
            bar = abs(y1 - y0) <= BAR_SLOPE * abs(x1 - x0)
            k = max(1, int(math.hypot(x1 - x0, y1 - y0) // STEP))
            pts.extend((x0 + (x1 - x0) * j / k, y0 + (y1 - y0) * j / k, bar) for j in range(k + 1))
    if isinstance(glyph.meta, dict):
        glyph.meta["_latin_points"] = pts
    return pts


def _clearance(ga, gb, shift: float) -> float:
    """Least 2-D distance (font units) between the facing sides of ``ga`` and ``gb`` with ``gb``
    moved right by ``shift``; two crossbar points do not count (tt, ft may meet)."""
    pa = [p for p in _points(ga) if p[0] >= ga.advance - FACING]
    pb = [(x + shift, y, bar) for x, y, bar in _points(gb) if x <= FACING]
    best = math.inf
    for xa, ya, ba in pa:
        for xb, yb, bb in pb:
            if ba and bb:
                continue
            d = (xb - xa) ** 2 + (yb - ya) ** 2
            if d < best:
                best = d
    return math.sqrt(best)


def letter_kern(a, b, tracking: float) -> float:
    """Kern (mm) between two letters of one word; ``tracking`` (mm) when either is not a letter."""
    if not (is_letter(a) and is_letter(b)):
        return tracking
    ga, gb = a.glyph, b.glyph
    cache = ga.meta.setdefault("_latin_kerns", {}) if isinstance(ga.meta, dict) else {}
    hit = cache.get(id(gb))
    if hit is not None and hit[0] is gb:
        return hit[1] * a.em
    ow = optical_white(a, b)
    if ow is None:
        return tracking
    mean, _, keep = ow
    k = min(KERN_MAX, max(KERN_MIN, max(LETTER_GAP * UPM - mean, keep) / UPM))
    for _ in range(4):  # a diagonal approach the bands missed: widen until the 2-D clearance holds
        d = _clearance(ga, gb, ga.advance + k * UPM)
        if d >= MIN_INK * UPM - 0.5:
            break
        k += (MIN_INK * UPM - d) / UPM
    cache[id(gb)] = (gb, k)
    return k * a.em


def word_space(a, b, default: float) -> float:
    """Width (mm) of the space between a word ending in glyph ``a`` and one starting with ``b``;
    ``default`` unless both are letters."""
    if not (is_letter(a) and is_letter(b)):
        return default
    ow = optical_white(a, b)
    if ow is None:
        return default
    mean = ow[0]
    want = max(WORD_GAP, WORD_GAP_RATIO * LETTER_GAP) * UPM
    return min(SPACE_MAX, max(SPACE_MIN, (want - mean) / UPM)) * a.em


def respace_words(atoms: list, default_space: float) -> None:
    """Set every space atom between two Latin words (in place) to :func:`word_space`."""
    from .boxes import GlyphNode, HBox, Kern

    def edge(atom, last: bool):
        node = atom.node
        if atom.kind != "text" or not isinstance(node, HBox):
            return None
        glyphs = [c for c in node.children if isinstance(c, GlyphNode)]
        return (glyphs[-1] if last else glyphs[0]) if glyphs else None

    for i in range(1, len(atoms) - 1):
        sp = atoms[i]
        if sp.kind != "space" or not isinstance(sp.node, Kern):
            continue
        a, b = edge(atoms[i - 1], True), edge(atoms[i + 1], False)
        if a is None or b is None:
            continue
        w = word_space(a, b, default_space)
        if abs(w - sp.node.width) > 1e-12:
            sp.node = Kern(w)


def latin_word_kerns(word: list, tracking: float, em: float) -> list[float]:
    """Kerns between the glyphs of one word: digits by :func:`numerals.word_kerns` (ink-based),
    two letters by :func:`letter_kern`, anything else ``tracking``."""
    from .numerals import word_kerns

    kerns = word_kerns(word, tracking, em)
    for i in range(len(kerns)):
        if is_letter(word[i]) and is_letter(word[i + 1]):  # never part of a number
            kerns[i] = letter_kern(word[i], word[i + 1], tracking)
    return kerns
