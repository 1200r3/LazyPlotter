"""Keep neighbouring glyphs apart after the style jitter (self-QA round 4).

The deformer moves, scales, turns and slants every glyph on its own and shifts
words independently, so now and then two neighbours end up touching although
the layout left a clear gap between them: ``c(`` in ``c(HAc)`` reads as
``d(``, the bracket runs into the ``H``, ``sciscribe自`` loses the gap the
CJK/Latin spacing rule set.  A hand writing fast gets close, but it does not
write one letter into the next.

:func:`keep_ink_gaps` compares the ink of side-by-side glyphs before and after
the deformation (same line, overlapping vertically, nearest neighbour to the
right) and, where the jitter closed the layout gap below
``min(layout gap, max(KEEP_FRAC x layout gap, PEN_MM + CLEAR_MM))``, pushes
the two glyphs apart by the missing distance, half each way.  Pairs that are
tight by design (attached scripts, kerned pairs) are left alone, nothing is
reshaped, and pages where the jitter never closed a gap come out unchanged.

The layout gap is measured between ink boxes, but the gap after the jitter is
the real clearance of the ink: the least horizontal distance between the two
glyphs at the same height or one band apart (:func:`profile_gaps`, bands of ``BAND_MM``).  Two
slanted letters overlap as boxes - the top of one leans over the foot of the
next - although their parallel stems stand as far apart as upright ones; the
box measure took the slant for a collision and pushed every letter of a
slanted word apart, into the word spaces ("concentrationof", QA4 H3).
"""
from __future__ import annotations

from collections import defaultdict

from ..ir import INK

PEN_MM = 0.42             # nib the pages are drawn with (previews and the plotter default)
CLEAR_MM = 0.25           # least white left between two neighbours - if the layout gave that much (0.12 still read as joined)
KEEP_FRAC = 0.35          # ... or this share of the layout gap: a fast hand varies the spacing, it does not collide
WORD_KEEP_FRAC = 0.7      # a word space between two letters keeps this share: pushes inside a word must not
                          # eat it ("fade within" read as one word, QA5 M4)
MIN_LAYOUT_GAP_EM = 0.04  # tighter pairs are tight by design (scripts, kerned pairs): not protected
MAX_LAYOUT_GAP_EM = 1.5   # farther apart than this the jitter cannot close the gap
V_OVERLAP = 0.2           # share of the smaller glyph's height two ink boxes overlap to count as side by side
MAX_PASSES = 12           # a push may tighten the next pair: sweep until every pair is within TOL_MM
TOL_MM = 0.005
BAND_MM = 0.25            # height of the horizontal bands the ink clearance is measured in


class InkBoxes(dict):
    """``{glyph: (x0, y0, x1, y1)}`` plus ``strokes``: the glyph's point lists at that moment (the
    deformer assigns new lists, so these keep the layout's ink for :func:`neighbour_pairs`)."""

    strokes: dict


def glyph_ink_boxes(page) -> InkBoxes:
    """Ink bounding box (x0, y0, x1, y1) per glyph index."""
    boxes = InkBoxes()
    boxes.strokes = {}
    for s in page.strokes:
        if s.kind != INK or s.glyph < 0 or not s.points:
            continue
        xs = [p[0] for p in s.points]
        ys = [p[1] for p in s.points]
        bb = (min(xs), min(ys), max(xs), max(ys))
        b = boxes.get(s.glyph)
        boxes[s.glyph] = bb if b is None else (min(b[0], bb[0]), min(b[1], bb[1]), max(b[2], bb[2]), max(b[3], bb[3]))
        boxes.strokes.setdefault(s.glyph, []).append(s.points)
    return boxes


def _band_gap(a: dict, b: dict) -> float | None:
    """Least horizontal ink distance of two band profiles, same band or one band apart."""
    gaps = [b[k + d][0] - a[k][1] for k in a for d in (-1, 0, 1) if k + d in b]
    return min(gaps) if gaps else None


def neighbour_pairs(page, boxes) -> list[tuple[int, int, float]]:
    """(left glyph, right glyph, ink gap in mm) for glyphs side by side on a line."""
    lines: dict[int, list[int]] = defaultdict(list)
    for gi in boxes:
        g = page.glyphs[gi]
        if not g.missing and g.char.strip():
            lines[g.line].append(gi)
    pairs = []
    for idx in lines.values():
        idx.sort(key=lambda i: (boxes[i][0], i))
        for k, i in enumerate(idx):
            bi = boxes[i]
            em = page.glyphs[i].em
            for j in idx[k + 1:]:
                bj = boxes[j]
                gap = bj[0] - bi[2]
                if gap > MAX_LAYOUT_GAP_EM * em:
                    break  # sorted by left edge: every later glyph starts farther right
                overlap = min(bi[3], bj[3]) - max(bi[1], bj[1])
                if overlap < V_OVERLAP * min(bi[3] - bi[1], bj[3] - bj[1]) or bj[2] <= bi[2]:
                    continue  # above / below (scripts, fraction parts) or inside the left glyph
                gj = page.glyphs[j]
                if (gap <= MIN_LAYOUT_GAP_EM * em and getattr(boxes, "strokes", None)
                        and page.glyphs[i].script == gj.script == "latin"
                        and page.glyphs[i].char.isalpha() and gj.char.isalpha()):
                    # an overhang (the hook of f over a, the arm of r over o) closes the boxes, not the ink
                    prof = _profiles_of({i: boxes.strokes.get(i, []), j: boxes.strokes.get(j, [])})
                    ink = _band_gap(prof[i], prof[j])
                    gap = ink if ink is not None else gap
                if gap > MIN_LAYOUT_GAP_EM * em:
                    pairs.append((i, j, gap))
                break  # only the nearest neighbour in this band
    return pairs


def _profiles(page, glyphs) -> dict[int, dict[int, list[float]]]:
    """``{glyph: {band: [left x, right x]}}`` of the ink of ``glyphs`` (bands of ``BAND_MM`` in y)."""
    lists: dict[int, list] = {gi: [] for gi in glyphs}
    for s in page.strokes:
        if s.kind == INK and s.glyph in lists and s.points:
            lists[s.glyph].append(s.points)
    return _profiles_of(lists)


def _profiles_of(lists: dict) -> dict[int, dict[int, list[float]]]:
    """Band profiles of ``{glyph: [point list, ...]}``."""
    out: dict[int, dict[int, list[float]]] = {gi: {} for gi in lists}
    half = BAND_MM / 2
    for gi, plist in lists.items():
        prof = out[gi]

        def add(x: float, y: float) -> None:
            b = int(y // BAND_MM)
            e = prof.get(b)
            if e is None:
                prof[b] = [x, x]
            elif x < e[0]:
                e[0] = x
            elif x > e[1]:
                e[1] = x

        for pts in plist:
            if not pts:
                continue
            add(*pts[0])
            for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
                n = max(1, int(abs(y1 - y0) / half) + 1)
                for k in range(1, n + 1):
                    t = k / n
                    add(x0 + (x1 - x0) * t, y0 + (y1 - y0) * t)
    return out


def profile_gaps(page, pairs) -> dict[tuple[int, int], float]:
    """Ink clearance (mm) of each ``(left, right)`` pair: the least horizontal distance between the
    two glyphs' ink at the same height; the box gap when they share no band."""
    prof = _profiles(page, {i for i, j, *_ in pairs} | {j for i, j, *_ in pairs})
    boxes = None
    out: dict[tuple[int, int], float] = {}
    for i, j, *_ in pairs:
        a, b = prof.get(i, {}), prof.get(j, {})
        g = _band_gap(a, b)  # the neighbouring bands count too: the arm of r meets the top of o one band lower
        if g is not None:
            out[(i, j)] = g
        else:
            if boxes is None:
                boxes = glyph_ink_boxes(page)
            if i in boxes and j in boxes:
                out[(i, j)] = boxes[j][0] - boxes[i][2]
    return out


def keep_ink_gaps(page, before: dict[int, tuple[float, float, float, float]]) -> int:
    """Push apart neighbours the jitter made touch (see the module doc); returns how many glyphs moved."""
    pairs = neighbour_pairs(page, before)
    if not pairs:
        return 0
    glyphs = page.glyphs

    def letter(i: int) -> bool:
        return glyphs[i].char.isalpha() and glyphs[i].script == "latin"

    def word_space(i: int, j: int) -> bool:
        return glyphs[i].atom != glyphs[j].atom and letter(i) and letter(j)

    # two Latin letters: the ink clearance (a slanted pair overlaps as boxes); every other pair - digits,
    # points, punctuation, CJK - is measured between its ink boxes exactly as before (QA4 H3 scope)
    after = profile_gaps(page, [p for p in pairs if letter(p[0]) and letter(p[1])])
    boxes = glyph_ink_boxes(page)
    for i, j, _ in pairs:
        if (i, j) not in after and i in boxes and j in boxes and not (letter(i) and letter(j)):
            after[(i, j)] = boxes[j][0] - boxes[i][2]

    keep = {(i, j): WORD_KEEP_FRAC if word_space(i, j) else KEEP_FRAC for i, j, _ in pairs}
    shift: dict[int, float] = defaultdict(float)
    for _ in range(MAX_PASSES):
        changed = False
        for i, j, g0 in pairs:
            if (i, j) not in after:
                continue
            g1 = after[(i, j)] + shift[j] - shift[i]
            target = min(g0, max(keep[(i, j)] * g0, PEN_MM + CLEAR_MM))
            if g1 < target - TOL_MM:
                d = target - g1
                shift[i] -= d / 2
                shift[j] += d / 2
                changed = True
        if not changed:
            break
    moved = {gi: dx for gi, dx in shift.items() if abs(dx) > 1e-9}
    if moved:
        for s in page.strokes:
            if s.kind == INK and s.glyph in moved and s.points:
                dx = moved[s.glyph]
                s.points = [(x + dx, y) for x, y in s.points]
    return len(moved)
