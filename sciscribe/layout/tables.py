"""Hand-ruled tables and plot blocks (SCI-010).

Everything specific to the two block types lives here; ``layout/engine.py``
only dispatches to :func:`block_lines` (standalone layout of a ``plot`` or
``table`` block) and :func:`place_table` (a table placed row by row on the
ruled grid inside ``LayoutEngine.layout_blocks``).  The functions take the
``LayoutEngine`` as their first argument and use its spec, fonts, math
builder, warnings and the two counters ``plot_fits`` / ``table_count``.
"""
from __future__ import annotations

import math
import random

from ..plot import AXIS_ROLE, parse_plot_spec, plot_geometry
from .boxes import HBox, Node, Placed, Scaled, StrokeNode
from .engine import Atom, Line, PageSink
from .markdown import Block, split_inline

TABLE_PAD = 2.0         # mm between a cell rule and its text (left/right)
TABLE_PAD_V = 1.0       # mm minimum between text ink and the rules above/below
TABLE_TILT_DEG = 0.25   # hand-ruled grid: max tilt of a rule
TABLE_OVERSHOOT = 0.8   # mm a rule may run past its corner


def block_lines(eng, block: Block) -> list[Line]:
    """Lines for a ``plot`` block, or for a ``table`` block laid out outside ``layout_blocks``."""
    if block.kind == "plot":
        return [plot_line(eng, block)]
    # normally placed by layout_blocks; standalone: one line per row
    return [Line(atoms=[Atom(n, "math", "table")], kind="table") for n in table_chunk(eng, block)[0]]


def label_node(eng, text: str, em: float, is_math: bool) -> Node:
    if is_math and eng.math_builder is not None:
        return eng.math_builder(text, em * eng.spec.latin_scale, False)
    atoms = eng.inline_atoms(split_inline(text), em)
    return HBox([a.node for a in atoms])


def plot_line(eng, block: Block) -> Line:
    sp = eng.spec
    spec = parse_plot_spec(block.source)
    w = min(sp.text_width, spec.width or 0.66 * sp.text_width)
    h = spec.height or round(0.58 * w / sp.line_pitch) * sp.line_pitch
    seed = sum(ord(c) for c in block.source) % 100003
    nodes: dict[tuple[str, float, bool], Node] = {}

    def node_of(text: str, size: float, is_math: bool) -> Node:
        key = (text, size, is_math)
        if key not in nodes:
            nodes[key] = label_node(eng, text, sp.em * size, is_math)
        return nodes[key]

    def measure(text: str, size: float, is_math: bool) -> tuple[float, float, float]:
        n = node_of(text, size, is_math)  # real glyph metrics, so labels are placed without collisions
        return n.width, n.ascent, n.descent

    geo = plot_geometry(spec, w, h, sp.em, seed=seed, measure=measure, title_width=sp.text_width)
    eng.plot_fits.append(geo.fit)
    h = geo.height  # a little taller when the fit equation needed a band of its own
    items: list[tuple[float, float, Node]] = [  # the two axes first: plot.connect_plot_axes finds them by role
        (0.0, 0.0, StrokeNode(geo.strokes[:2], w, h, 0.0, role=AXIS_ROLE)),
        (0.0, 0.0, StrokeNode(geo.strokes[2:], w, h, 0.0, role="plot"))]
    for text, x, y, anchor, size, is_math in geo.labels:
        node = node_of(text, size, is_math)
        dx = x - (node.width if anchor == "r" else node.width / 2 if anchor == "c" else 0.0)
        items.append((dx, -y, node))
    node = Placed(items, width=w, ascent=h, descent=0.0)
    ln = Line(atoms=[Atom(node, "math", "plot")], align="center", kind="plot")
    ln.gap_before = ln.gap_after = 0.25 * sp.line_pitch
    return ln


def table_cells(eng, block: Block):
    """Cell nodes (scaled to fit), column widths and alignments of a table block."""
    sp = eng.spec
    em = sp.em
    pad = TABLE_PAD
    ncol = max(len(r) for r in block.rows)
    nodes = []
    for r, row in enumerate(block.rows):
        cells = []
        for c in range(ncol):
            inl = row[c] if c < len(row) else []
            atoms = eng.inline_atoms(inl, em) if inl else []
            cells.append(HBox([a.node for a in atoms]))
        nodes.append(cells)
    natural = [max(nodes[r][c].width for r in range(len(nodes))) + 2 * pad for c in range(ncol)]
    natural = [max(w, 1.6 * em) for w in natural]
    total = sum(natural)
    widths = natural if total <= sp.text_width else [w * sp.text_width / total for w in natural]
    for r in range(len(nodes)):
        for c in range(ncol):
            n = nodes[r][c]
            if n.width > widths[c] - 2 * pad + 1e-9:
                nodes[r][c] = Scaled(n, max(0.3, (widths[c] - 2 * pad) / n.width))
    aligns = (list(block.aligns) + ["left"] * ncol)[:ncol]
    return nodes, widths, aligns


def table_chunk(eng, block: Block, rows: list[int] | None = None):
    """Placed nodes, one per row (baseline = the row's text baseline), plus layout metadata.

    Every row band is an integer number of line pitches tall and all bands
    share the same distance ``d`` from text baseline to the rule below it,
    so consecutive rows on the ruled grid always meet exactly."""
    sp = eng.spec
    nodes, widths, aligns = table_cells(eng, block)
    P = sp.line_pitch
    rows = list(range(len(nodes))) if rows is None else rows
    d = max(TABLE_PAD_V + max(n.descent for n in nodes[r]) for r in range(len(nodes)))
    d = max(d, 0.18 * P)
    ks = []
    for r in range(len(nodes)):
        asc = max([0.0] + [n.ascent for n in nodes[r]])
        ks.append(max(1, math.ceil((asc + d + TABLE_PAD_V - 1e-9) / P)))
    # QA3: a right-aligned (numeric) column is filled in the way it is by hand - the body cells keep a common
    # right edge (decimal points line up) but as a block centred under the header, not pushed against the rule
    block = [max([nodes[r][c].width for r in range(1, len(nodes))] or [0.0]) for c in range(len(widths))]
    out = []
    for r in rows:
        items = []
        x = 0.0
        for c, n in enumerate(nodes[r]):
            if aligns[c] == "center":
                dx = x + (widths[c] - n.width) / 2
            elif aligns[c] == "right" and len(nodes) > 1:
                bw = max(block[c], n.width)
                dx = x + max(TABLE_PAD, (widths[c] - bw) / 2) + bw - n.width
            elif aligns[c] == "right":
                dx = x + widths[c] - TABLE_PAD - n.width
            else:
                dx = x + TABLE_PAD
            items.append((dx, 0.0, n))
            x += widths[c]
        out.append(Placed(items, width=sum(widths)))
    return out, {"widths": widths, "d": d, "k": ks, "pitch": P}


def table_frame(widths, y_rules, d_top_extra: float, seed: int) -> StrokeNode:
    """Hand-drawn grid: every rule slightly tilted, overshooting its ends a little."""
    rng = random.Random(seed)
    xs = [0.0]
    for w in widths:
        xs.append(xs[-1] + w)
    y0, y1 = y_rules[0], y_rules[-1]
    strokes = []

    def rule(p0, p1):
        (a, b), (c, e) = p0, p1
        L = math.hypot(c - a, e - b) or 1.0
        ux, uy = (c - a) / L, (e - b) / L
        tilt = math.radians(TABLE_TILT_DEG) * rng.uniform(-1, 1) * L / 2
        o0, o1 = TABLE_OVERSHOOT * rng.uniform(0.4, 1.0), TABLE_OVERSHOOT * rng.uniform(0.4, 1.0)
        mx, my = (a + c) / 2, (b + e) / 2
        return [(a - ux * o0 - uy * tilt, b - uy * o0 + ux * tilt), (mx, my),
                (c + ux * o1 + uy * tilt, e + uy * o1 - ux * tilt)]

    for y in y_rules:
        strokes.append(rule((xs[0], y), (xs[-1], y)))
    for x in xs:
        strokes.append(rule((x, y0), (x, y1)))
    return StrokeNode(strokes, xs[-1], -y0, y1, role="table")


def _required_baseline(sp, min_gap, profile, prev_baseline, boxes, gap_before: float) -> float:
    """Lowest baseline at which no box touches an x-overlapping box above it.

    Same rule (and the same arithmetic, so the same floats) as the
    ``required_baseline`` closure in ``LayoutEngine.layout_blocks``; it is
    restated here because a table that moves to a new page needs the rule with
    the *new* page's empty profile, which the closure cannot see."""
    need = prev_baseline + 0.55 * sp.line_pitch  # never closer than ~half a line
    floor_y = sp.margin_top
    for x0, x1, asc, _ in boxes:
        below = floor_y
        for px0, px1, pbot in profile:
            if px0 < x1 + 0.6 and x0 < px1 + 0.6:
                below = max(below, pbot)
        need = max(need, below + gap_before + min_gap + asc)
    return need


def place_table(eng, block: Block, doc, occurrences, slots, page, sink, line_no, profile, prev_baseline,
                min_gap, rows_placed: list | None = None):
    """Put a table's rows onto the ruled grid one by one; a table that runs off the
    page continues on the next one with its header row repeated.  Where it breaks,
    both pages hold at least ``spec.table_min_rows`` body rows (QA4: no lone first row
    under the header at a page bottom, no lone last row overleaf); a table that
    cannot be split that way starts on the next page as a whole (unless the page
    is still empty, where it takes what fits).  Template boxes set it to 1: a box has
    no next page, the rows that fit are written and the rest reported.

    Returns the updated ``(page, sink, line_no, profile, prev_baseline)`` of
    ``LayoutEngine.layout_blocks``; ``rows_placed`` (if given) receives ``(row, page
    number)`` of every row - a repeated header is not listed again (QA3-4: page rules)."""
    sp = eng.spec
    row_nodes, meta = table_chunk(eng, block)
    widths, d, ks, P = meta["widths"], meta["d"], meta["k"], meta["pitch"]
    tw = sum(widths)
    x0 = sp.margin_left + max(0.0, (sp.text_width - tw) / 2)
    eng.table_count += 1
    limit = sp.height - sp.margin_bottom + 0.5 * P
    pending = list(range(1, len(row_nodes)))
    chunk_no = 0

    def fits(i: int) -> bool:
        return 0 <= i < len(slots) and slots[i] + d <= limit

    while True:
        need = _required_baseline(sp, min_gap, profile, prev_baseline, [(x0, x0 + tw, ks[0] * P - d, d)], 0.2 * P)
        start = next((i for i, y in enumerate(slots) if y >= need - 1e-6), None)
        placed: list[tuple[int, int]] = []
        if start is not None and fits(start):
            placed, cur = [(0, start)], start
            for r in pending:
                if not fits(cur + ks[r]):
                    break
                cur += ks[r]
                placed.append((r, cur))
        if placed and 0 < len(placed) - 1 < len(pending):  # QA4: the table breaks after this page
            keep = min(len(placed) - 1, len(pending) - sp.table_min_rows)  # leaves enough rows for overleaf
            if keep >= sp.table_min_rows:
                placed = placed[:keep + 1]
            elif profile or line_no > 0:
                placed = []  # too few rows fit here: the table starts on the next page
        if not placed or (pending and len(placed) < 2):
            if profile or line_no > 0:  # page already has ink: start the table on a new page
                page = eng._new_page(doc)
                sink = PageSink(page, occurrences)
                line_no, profile, prev_baseline = 0, [], sp.margin_top - sp.line_pitch
                continue
            # an empty page and still too tall: place header + one row regardless
            first = max(0, ks[0] - 1)
            placed = [(0, first)] + ([(pending[0], first + ks[pending[0]])] if pending else [])
            eng.warnings.append("table row taller than a page; it overflows the bottom margin")
        y_ref = slots[placed[0][1]] if placed[0][1] < len(slots) else slots[-1]
        sink.line, sink.atom = line_no, 0  # the whole chunk moves as one block in the style layer
        rules = [-(ks[0] * P - d)]
        for r, si in placed:
            base = slots[si] if si < len(slots) else slots[-1] + (si - len(slots) + 1) * P
            row_nodes[r].emit(x0, base, sink)
            rules.append(base + d - y_ref)
        table_frame(widths, rules, 0.0, seed=1009 * eng.table_count + chunk_no).emit(x0, y_ref, sink)
        if rows_placed is not None:
            rows_placed.extend((r, len(doc.pages)) for r, _ in placed if r or not chunk_no)
        bottom = y_ref + rules[-1]
        profile = [b for b in profile if b[2] > bottom - 1.5 * sp.line_pitch]
        profile.append((x0 - 1.0, x0 + tw + 1.0, bottom + 0.3))
        prev_baseline = y_ref + rules[-1] - d
        line_no += 1
        chunk_no += 1
        pending = pending[len(placed) - 1:]
        if not pending:
            break
        page = eng._new_page(doc)
        sink = PageSink(page, occurrences)
        line_no, profile, prev_baseline = 0, [], sp.margin_top - sp.line_pitch
    return page, sink, line_no, profile, prev_baseline
