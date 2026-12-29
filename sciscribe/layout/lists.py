"""QA4-2: list items -- nesting level, hanging indent, markers as a student writes them.

* Level ``n`` (``Block.level``, from the source indentation, see :func:`markdown._list_level`) starts
  its marker ``n`` first-line indents (2 CJK characters, the same amount as a body paragraph's
  first-line indent, layout/prose.py) from the left margin; level 0 stays flush left, like the
  numbered paragraphs prose.py writes flush left.
* Hanging indent: the lines a long item wraps onto start under the item's text, not under the marker.
* Ordered markers keep the source number and punctuation (``1.`` ``2)`` ``3、``: never renumbered).
  Unordered markers ``-`` ``*`` ``+`` are all written as a short dash ``-``: one pen stroke (a filled
  bullet is a blot or a tiny circle with a pen plotter), what students write for a bullet in a
  handwritten report, and a level-0 ``-`` list keeps its earlier output; ``*`` would read as an
  asterisk or multiplication and ``+`` as a plus sign.  Depth is shown by the indent alone.
"""
from __future__ import annotations

from .boxes import Kern
from .markdown import Block

UNORDERED = "-*+"
BULLET = "-"
MAX_INDENT_SHARE = 0.5  # deep levels never push the text into the right half of the text block


def display_marker(marker: str) -> str:
    return BULLET if marker in UNORDERED else marker


def level_indent(spec, level: int) -> float:
    """Left edge (mm from the margin) of a level-``level`` marker: one first-line indent per level."""
    step = spec.paragraph_indent * spec.em * (spec.cjk_advance + spec.cjk_spacing)
    return min(max(0, level) * step, MAX_INDENT_SHARE * spec.text_width)


def item_lines(eng, block: Block) -> list:
    from .engine import Atom  # engine imports this module
    sp = eng.spec
    em = sp.em
    marker = eng.text_atoms(display_marker(block.marker), em * sp.latin_scale)
    marker.append(Atom(Kern(0.25 * em), "space", " ", stretch=False))
    mw = sum(a.width for a in marker)
    left = level_indent(sp, block.level)
    # one break pass over marker + text: the first line holds the marker in the full width, every
    # later line is ``mw`` narrower and starts under the text (hanging indent)
    lines = eng.break_lines(marker + eng.inline_atoms(block.inlines, em), sp.text_width - left - mw,
                            first_indent=-mw)
    for k, ln in enumerate(lines):
        ln.indent = left if k == 0 else left + mw
    return lines
