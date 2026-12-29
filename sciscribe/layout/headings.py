"""Heading spacing and line breaking (QA3-4).

``layout/engine.py`` wires :func:`heading_lines` into ``block_lines`` and
honours ``Line.blank_before`` in ``layout_blocks``.

* **Space above.**  Headings used to get ``0.25`` line pitch of extra air on
  top of the usual ink clearance.  Whether that pushed them one ruled line
  further down depended on what was above: after a text line it did (an
  empty line), after a table it did not (the heading sat right under the
  bottom rule), and after a display formula the empty line was counted from
  the formula's baseline, so a tall formula (a fraction, a root) filled it
  with its lower half and the heading seemed glued to it.  Now the rule is
  visual: the ruled line above a heading is left empty - no ink in it except
  descents reaching less than :data:`BAND_TOLERANCE` of a pitch into it (a
  display's reserved air does not count as ink), on top of the usual
  clearance.  :data:`BLANK_LINES_BEFORE` sets the number of empty lines per
  level: one for every level, which is what the common case (a heading after
  a text line) already looked like, so most pages keep their line count.  A
  heading that a page break puts at the top of a later page starts on its
  first ruled line; at the start of the document the first ruled line stays
  empty above the title, as before.  Below a heading the text continues on
  the next ruled line.

* **No short tail.**  When a heading wraps and its last line would be shorter
  than :data:`MIN_TAIL_FRACTION` of the line (or :data:`MIN_TAIL_CELLS`
  characters, whichever is more; e.g. a lone ``证）``), the heading is broken
  again at the narrowest width that still needs the same number of lines:
  the breaks move forward and the lines come out balanced.  Body text is
  never re-broken.
"""
from __future__ import annotations

BLANK_LINES_BEFORE = {1: 1, 2: 1, 3: 1}  # empty ruled lines above a heading, by level (default 1)
MIN_TAIL_FRACTION = 0.25      # shortest acceptable last line of a wrapped heading (fraction of the line width)
MIN_TAIL_CELLS = 4            # ... or this many CJK characters, whichever is more
SEARCH_STEPS = 16             # bisection steps for the balanced width (~ width / 65000)
BAND_TOLERANCE = 0.5          # descents may reach this far (fraction of the pitch) into the empty line
RESERVED_X = 4.0              # profile entries starting this far left of the margin are reserved air, not ink


def blank_line_need(profile, spec, n: int) -> float:
    """Lowest baseline that leaves ``n`` empty ruled lines between the ink above (``profile`` of
    ``LayoutEngine.layout_blocks``; the page's top margin on an empty page) and a heading."""
    ink = max([spec.margin_top] + [b for x0, _x1, b in profile if x0 > spec.margin_left - RESERVED_X])
    return ink + (n + 1 - BAND_TOLERANCE) * spec.line_pitch


def _save(atoms):
    """Punctuation trim state of the atoms (``break_lines`` trims line-edge punctuation in place)."""
    return [(a, list(a.punct), a.node) for a in atoms if getattr(a, "punct", None) is not None]


def _restore(saved) -> None:
    for a, st, node in saved:
        a.punct[:] = st
        a.node = node


def balanced_lines(eng, atoms: list, width: float, cell: float) -> list:
    """``eng.break_lines(atoms, width)``, re-broken narrower when the last line is a short tail."""
    saved, n_warn = _save(atoms), len(eng.warnings)
    lines = eng.break_lines(atoms, width)
    if len(lines) < 2 or lines[-1].width >= max(MIN_TAIL_FRACTION * width, MIN_TAIL_CELLS * cell):
        return lines
    n = len(lines)
    lo = max([sum(a.width for a in atoms) / n] + [a.width for a in atoms])  # nothing is split or scaled
    hi = width
    if lo >= hi:
        return lines
    for _ in range(SEARCH_STEPS):
        mid = (lo + hi) / 2
        _restore(saved)
        if len(eng.break_lines(atoms, mid)) <= n:
            hi = mid
        else:
            lo = mid
    _restore(saved)
    del eng.warnings[n_warn:]
    better = eng.break_lines(atoms, hi)
    if len(better) == n and better[-1].width > lines[-1].width:
        return better
    _restore(saved)
    return eng.break_lines(atoms, width)


def heading_lines(eng, block, atoms: list, width: float, em: float) -> list:
    """Lines of a heading block (``em`` = its CJK em): balanced breaks, blank ruled lines above."""
    lines = balanced_lines(eng, atoms, width, eng.spec.cjk_advance * em)
    if lines:
        lines[0].blank_before = BLANK_LINES_BEFORE.get(block.level, 1)
    return lines
