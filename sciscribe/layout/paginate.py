"""Page-break rules on top of the greedy pagination (TEXT-QA).

``LayoutEngine.layout_blocks`` places line after line and opens a new page
when a line does not fit.  :func:`layout_with_page_rules` runs it, looks at
where the page breaks fell and, when a rule is broken, runs it again with one
more forced break (``(block index, line index)`` = "this line starts a page"):

* **orphan** - the first line of a multi-line paragraph or list item alone at
  the bottom of a page: the paragraph starts the next page;
* **widow** - its last line alone at the top of a page: the break moves up one
  line (the whole paragraph moves if it has at most three lines, so no orphan
  is left behind);
* **keep with next** - a heading, or a paragraph ending in ``：`` / ``:`` (the
  lead-in sentence of a formula, plot or table), stays on the page of the
  display formula or block that follows it: a heading or a lead-in of at most
  three lines moves as a whole, a longer lead-in takes its last two lines
  along.  A table reports its rows like lines (QA3-4; its first page always
  holds the header and at least one body row, see ``layout/tables.py``), so a
  heading or lead-in never stays behind at the bottom of the page before it;
  a forced break on a table's first row moves the whole table on (the table
  itself may still run over several pages).

A break in front of a block whose predecessor keeps with it (e.g. an orphan
or widow fix that moves the paragraph under a heading) is placed in front of
the predecessor instead (:func:`_kept_together`): the heading moves with the
paragraph.  Forcing both breaks would strand the heading alone on a page of
its own, with its body pushed to the next one (H25 / visual QA).

Only the earliest violation is fixed per pass (a break only moves what comes
after it, so every forced break is decided on a layout whose earlier pages
are final); a forced break on a line that already starts a page is ignored by
the engine, which guarantees termination.  The pass budget grows with the
page count (a fixed budget left the later violations of long documents
unfixed).  Documents without violations are laid out exactly once and come
out unchanged.
"""
from __future__ import annotations

from collections import defaultdict

MAX_PASSES = 6  # plus one per page: a pass fixes one violation, and long documents have more of them
TEXT_BLOCKS = ("para", "item")
LEAD_IN_ENDINGS = ("：", ":")
FOLLOWERS = ("math", "plot", "table")  # QA3-4: tables report their rows (block, row, page) too


def _snapshot(eng):
    mb = getattr(getattr(eng, "math_builder", None), "__self__", None)
    return (len(eng.warnings), len(eng.plot_fits), eng.table_count, dict(eng.fonts.missing),
            mb, len(getattr(mb, "warnings", [])) if mb is not None else 0)


def _restore(eng, snap) -> None:
    n_warn, n_fits, n_tables, missing, mb, n_mb = snap
    del eng.warnings[n_warn:]
    del eng.plot_fits[n_fits:]
    eng.table_count = n_tables
    eng.fonts.missing.clear()
    eng.fonts.missing.update(missing)
    if mb is not None and isinstance(getattr(mb, "warnings", None), list):
        del mb.warnings[n_mb:]


def _keeps_with_next(block, nxt) -> bool:
    if block.kind == "heading":
        return True
    return (block.kind in TEXT_BLOCKS and nxt.kind in FOLLOWERS
            and (block.source or "").rstrip().endswith(LEAD_IN_ENDINGS))


def _keep_break(block, n: int) -> int:
    """Line of a keep-with-next block that starts the page its follower is moved to."""
    return 0 if (block.kind == "heading" or n <= 3) else n - 2


def _kept_together(blocks, lines, fix):
    """Move a break in front of a block up in front of the block(s) that keep with it."""
    bi, li = fix
    while li == 0 and bi - 1 in lines and _keeps_with_next(blocks[bi - 1], blocks[bi]):
        bi -= 1
        li = _keep_break(blocks[bi], len(lines[bi]))
    return bi, li


def violations(blocks, placed):
    """Forced breaks (block index, line index) the rules ask for, in document order."""
    lines = defaultdict(list)
    for bi, li, page in placed:
        lines[bi].append((li, page))
    order = sorted(lines)
    for k, bi in enumerate(order):
        pages = [pg for _, pg in sorted(lines[bi])]
        n = len(pages)
        block = blocks[bi]
        if block.kind in TEXT_BLOCKS and n >= 2:
            if pages[0] != pages[1]:  # orphan: the first line alone at the bottom of a page
                yield _kept_together(blocks, lines, (bi, 0))
            elif pages[-1] != pages[-2]:  # widow: the last line alone at the top of a page
                yield _kept_together(blocks, lines, (bi, 0) if n <= 3 else (bi, n - 2))
        if k + 1 < len(order) and order[k + 1] == bi + 1 and _keeps_with_next(block, blocks[bi + 1]):
            next_page = min(pg for _, pg in lines[bi + 1])
            if next_page != pages[-1]:
                yield _kept_together(blocks, lines, (bi, _keep_break(block, n)))


def layout_with_page_rules(eng, blocks):
    """``eng.layout_blocks`` with orphan / widow / keep-with-next rules (see the module doc)."""
    snap = _snapshot(eng)
    breaks: set[tuple[int, int]] = set()
    attempt = 0
    while True:
        if attempt:
            _restore(eng, snap)
        placed: list[tuple[int, int, int]] = []
        doc = eng.layout_blocks(blocks, frozenset(breaks), placed)
        attempt += 1
        fix = next((v for v in violations(blocks, placed) if v not in breaks), None)
        if fix is None or attempt >= MAX_PASSES + len(doc.pages):
            break
        breaks.add(fix)
    return doc
