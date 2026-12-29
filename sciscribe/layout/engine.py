"""Page layout: Markdown blocks -> lines -> pages -> :class:`DocumentIR`.

* greedy line breaking with CJK rules (no line may start with closing
  punctuation, no line may end with an opening bracket; Latin words never
  split),
* formula-aware line pitch: a line's baseline is pushed down (snapping to the
  ruled-paper grid) until its ascent clears the previous line's descent, so
  tall fractions never collide with neighbouring lines,
* automatic pagination with optional ruled-paper / big-frame backgrounds.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Callable

from ..fonts.glyph import BASELINE, UPM, FontStack, script_of
from ..geometry import Point
from ..ir import GUIDE, INK, DocumentIR, GlyphInstance, PageIR, Stroke
from .boxes import GlyphNode, HBox, Kern, Node, Placed, Scaled
from .equations import number_displays, parse_display, resolve_refs, section_numbers
from .formula_breaks import split_math_atom  # QA2: TeX-like breaks inside a long inline formula
from .markdown import Block, Inline, parse_markdown
from .latin_spacing import latin_word_kerns, respace_words  # QA4: letters / words spaced by their ink
from .rowsnap import snap_display_rows  # QA2: align/gather rows on the ruled lines
from .spacing import refine_spacing, trim_line_edges  # TEXT-QA: punctuation, CJK/Latin gaps
from .headings import blank_line_need, heading_lines  # QA3-4: an empty line above headings, no short tail
from .prose import cjk_marks, paragraph_indent  # QA3-4: first-line indent, Chinese …… and ——
from .lists import item_lines  # QA4-2: nested lists
from .linefit import fit_line  # QA4 M2: inline fractions no longer cost a ruled line

NO_LINE_START = set("，。、；：？！）】」』”’》〉…%,.;:?!)]}·℃°")
NO_LINE_END = set("（【「『“‘《〈([{")
CJK_SCRIPTS = ("cjk", "cjk_punct")


@dataclass
class PageSpec:
    width: float = 210.0
    height: float = 297.0
    margin_left: float = 20.0
    margin_right: float = 18.0
    margin_top: float = 22.0
    margin_bottom: float = 18.0
    line_pitch: float = 9.0  # ruled-line spacing (mm)
    em: float = 7.6  # mm per 1000 font units: CJK ink ~5.7 mm on 9 mm lines (calibrated on refs/ref_04)
    baseline_lift: float = 0.9  # writing sits this far above the ruled line
    background: str = "ruled"  # ruled | box | blank
    cjk_advance: float = 0.80  # CJK cell width (fraction of em): compact student hand (style spec 0.91 aspect, 0.11 gap)
    cjk_spacing: float = 0.0  # extra tracking between CJK cells (fraction of em)
    cjk_optical: float = 0.7  # optical CJK spacing: centre each character's ink in its cell and narrow the
    #                           cell of narrow characters (电 日 目 ...) by this fraction of their width deficit; 0 = fixed cells
    latin_scale: float = 0.94  # Latin/digits/math relative to CJK (cap = 0.82 x CJK ink height)
    latin_tracking: float = 0.04
    cjk_latin_gap: float = 0.16  # gap between CJK and Latin/math runs (fraction of em)
    paragraph_indent: float = 2.0  # in CJK em
    display_gap: float = 0.35  # extra space around display math (fraction of pitch)
    equation_numbering: str = "envs"  # envs (LaTeX semantics) | all | off | section  (explicit \tag always shown)
    equation_section_level: int = 2  # "section" numbering: headings of this level (## = 2) start sections
    table_min_rows: int = 2  # QA4: body rows a table keeps on each side of a page break (layout/tables.py)
    name: str = "A4_lab"

    @property
    def text_width(self) -> float:
        return self.width - self.margin_left - self.margin_right

    def ruled_baselines(self) -> list[float]:
        out = []
        k = 1
        while True:
            y = self.margin_top + k * self.line_pitch
            if y > self.height - self.margin_bottom + 1e-6:
                break
            out.append(y)
            k += 1
        return out


PAGE_PRESETS: dict[str, PageSpec] = {
    "A4_lab": PageSpec(),
    "A4_default": PageSpec(margin_left=31.8, margin_right=31.8, margin_top=25.4, margin_bottom=25.4,
                           line_pitch=(297 - 50.8) / 30, em=5.8, name="A4_default"),
    "A5_lab_pad": PageSpec(width=148, height=210, margin_left=9.0, margin_right=9.1, margin_top=44.8,
                           margin_bottom=10.6, line_pitch=(210 - 44.8 - 10.6) / 18, em=5.6, name="A5_lab_pad"),
    "notebook_168x210": PageSpec(width=168, height=210, margin_left=5.0, margin_right=5.0, margin_top=16.0,
                                 margin_bottom=8.3, line_pitch=(210 - 24.3) / 24, em=5.3, name="notebook_168x210"),
}


def page_preset(name: str, **overrides) -> PageSpec:
    if name not in PAGE_PRESETS:
        raise KeyError(f"unknown page preset {name!r}; choose from {sorted(PAGE_PRESETS)}")
    return replace(PAGE_PRESETS[name], **overrides)


# --------------------------------------------------------------------------
# sink: turns emitted nodes into IR strokes
# --------------------------------------------------------------------------
class PageSink:
    def __init__(self, page: PageIR, occurrences: dict[str, int]):
        self.page = page
        self.line = 0
        self.atom = 0
        self.occurrences = occurrences

    def add_glyph(self, node: GlyphNode, x: float, y: float) -> None:
        g = node.glyph
        occ = self.occurrences.get(node.char, 0)
        self.occurrences[node.char] = occ + 1
        idx = self.page.add_glyph(GlyphInstance(
            char=node.char, script=node.script, x=x, y=y, em=node.em, advance=node.width,
            line=self.line, atom=self.atom, occurrence=occ, missing=node.missing, source=g.source))
        k = node.em / UPM
        for s in g.strokes:
            pts = [(x + u * k, y + (v - BASELINE) * k) for u, v in s]
            self.page.strokes.append(Stroke(pts, INK, "glyph", idx))

    def add_strokes(self, strokes, role: str) -> None:
        for s in strokes:
            if len(s) >= 2:
                self.page.strokes.append(Stroke([(float(x), float(y)) for x, y in s], INK, role, -1,
                                                line=self.line, atom=self.atom))


# --------------------------------------------------------------------------
# atoms and lines
# --------------------------------------------------------------------------
@dataclass
class Atom:
    node: Node
    kind: str = "text"  # text | space | cjk | math | punct
    char: str = ""
    stretch: bool = False  # can be dropped at a line break (spaces)

    @property
    def width(self) -> float:
        return self.node.width


@dataclass
class Line:
    atoms: list[Atom] = field(default_factory=list)
    indent: float = 0.0
    align: str = "left"  # left | center
    gap_before: float = 0.0
    gap_after: float = 0.0
    kind: str = "text"
    blank_before: int = 0  # QA3-4: empty ruled lines above it (headings), not at the top of a later page

    @property
    def width(self) -> float:
        return self.indent + sum(a.width for a in self.atoms)

    @property
    def ascent(self) -> float:
        return max([0.0] + [a.node.ascent for a in self.atoms])

    @property
    def descent(self) -> float:
        return max([0.0] + [a.node.descent for a in self.atoms])


MathBuilder = Callable[[str, float, bool], Node]


class LayoutEngine:
    def __init__(self, fonts: FontStack, spec: PageSpec | None = None, math_builder: MathBuilder | None = None):
        self.fonts = fonts
        self.spec = spec or PageSpec()
        self.math_builder = math_builder or self._fallback_math
        self.warnings: list[str] = []
        self._eqs: dict = {}
        self.equation_labels: dict[str, str] = {}
        self.plot_fits: list = []   # LineFit (or None) of every plot block, in document order
        self.table_count = 0

    # ------------------------------------------------------------------ atoms
    def glyph_node(self, ch: str, em: float) -> GlyphNode:
        g, missing = self.fonts.glyph(ch)
        return GlyphNode(g, em, missing=missing, char=ch, script=script_of(ch) if not missing else "missing")

    def _fallback_math(self, latex: str, em: float, display: bool) -> Node:
        """Stage-0 fallback: write the TeX source verbatim."""
        box = HBox()
        for ch in latex:
            box.append(self.glyph_node(ch, em))
        return box

    def text_atoms(self, text: str, em: float) -> list[Atom]:
        atoms: list[Atom] = []
        word: list[GlyphNode] = []
        sp = self.spec

        def flush_word() -> None:
            nonlocal word
            if word:
                box = HBox()
                kerns = latin_word_kerns(word, sp.latin_tracking * em, em)  # numbers / letters by their ink
                for i, gn in enumerate(word):
                    box.append(gn)
                    if i < len(word) - 1:
                        box.append(Kern(kerns[i]))
                atoms.append(Atom(box, "text", "".join(n.char for n in word)))
                word = []

        for ch in text:
            if ch in "\t\n":
                ch = " "
            scr = script_of(ch)
            if ch == " ":
                flush_word()
                if atoms and atoms[-1].kind != "space":
                    atoms.append(Atom(Kern(0.30 * em), "space", " ", stretch=True))
                continue
            if scr in CJK_SCRIPTS or (scr == "missing" and ord(ch) > 0x2E80):
                flush_word()
                cem = em / sp.latin_scale  # CJK keeps the full em
                gn = self.glyph_node(ch, cem)
                if scr == "cjk" or gn.missing:
                    cell = sp.cjk_advance * cem
                    off = -(gn.width - cell) / 2
                    if sp.cjk_optical > 0 and scr == "cjk" and not gn.missing and gn.glyph.strokes:
                        cell, off = _optical_cell(gn, cell, cem, sp.cjk_optical)
                    node = Placed([(off, 0.0, gn)], width=cell)
                else:  # full-width punctuation keeps its own (already compact) advance
                    node = gn
                atoms.append(Atom(HBox([node, Kern(sp.cjk_spacing * cem)]), "cjk", ch))
                continue
            word.append(self.glyph_node(ch, em))
        flush_word()
        respace_words(atoms, 0.30 * em)  # a word space is ~3.7 letter gaps of optical white
        return atoms

    def inline_atoms(self, inlines: list[Inline], em: float) -> list[Atom]:
        """``em`` is the CJK em; Latin text and math use ``em * latin_scale``."""
        sp = self.spec
        lem = em * sp.latin_scale
        atoms: list[Atom] = []
        for item in inlines:
            if item.kind == "text":
                txt = item.value
                if txt[:1].isspace() and atoms and atoms[-1].kind != "space":
                    atoms.append(Atom(Kern(0.30 * lem), "space", " ", stretch=True))
                atoms.extend(self.text_atoms(txt, lem))
                if txt[-1:].isspace() and atoms and atoms[-1].kind != "space":
                    atoms.append(Atom(Kern(0.30 * lem), "space", " ", stretch=True))
            else:
                node = self.math_builder(item.value, lem, False)
                atoms.append(Atom(HBox([Kern(0.04 * lem), node, Kern(0.04 * lem)]), "math", item.value))
        return refine_spacing(self._cjk_spacing(cjk_marks(self, atoms, em), em), em)  # punctuation / CJK-Latin gaps

    def _cjk_spacing(self, atoms: list[Atom], em: float) -> list[Atom]:
        """Spaces next to CJK become a small fixed gap; CJK touching Latin/math gets one."""
        gap = self.spec.cjk_latin_gap * em

        def is_cjk(a):
            return a.kind == "cjk" and script_of(a.char[:1]) == "cjk"

        def is_latin(a):
            return a.kind in ("text", "math")

        out: list[Atom] = []
        for a in atoms:
            if out:
                prev = out[-1]
                if a.kind == "space" and is_cjk(prev):
                    out.append(Atom(Kern(gap), "space", " ", stretch=True))
                    continue
                if prev.kind == "space" and len(out) >= 2 and is_cjk(a) and is_latin(out[-2]):
                    out[-1] = Atom(Kern(gap), "space", " ", stretch=True)
                elif (is_cjk(prev) and is_latin(a)) or (is_latin(prev) and is_cjk(a)):
                    out.append(Atom(Kern(gap), "space", " ", stretch=True))
            out.append(a)
        return out

    # ------------------------------------------------------------ breaking
    def _fit_atoms(self, atoms: list[Atom], width: float) -> list[Atom]:
        """Split over-wide words into characters; shrink over-wide formulas."""
        out: list[Atom] = []
        for a in atoms:
            if a.width <= width or a.kind == "space":
                out.append(a)
                continue
            if (parts := split_math_atom(a, width)) is not None:  # break it rather than shrink it
                out.extend(self._fit_atoms(parts, width))
                continue
            node = a.node
            if a.kind == "text" and isinstance(node, HBox):
                for child in node.children:
                    if isinstance(child, GlyphNode):
                        out.append(Atom(HBox([child, Kern(self.spec.latin_tracking * child.em)]), "text", child.char))
                self.warnings.append(f"word wider than line split into characters: {a.char[:30]!r}")
                continue
            s = max(0.35, (width - 0.5) / a.width)
            self.warnings.append(f"{a.kind} atom {a.width:.1f} mm wider than line {width:.1f} mm; scaled x{s:.2f}")
            out.append(Atom(Scaled(node, s), a.kind, a.char))
        return out

    def break_lines(self, atoms: list[Atom], width: float, first_indent: float = 0.0) -> list[Line]:
        atoms = self._fit_atoms(atoms, width)
        lines: list[Line] = []
        cur = Line(indent=first_indent)
        cur_w = first_indent
        i = 0
        while i < len(atoms):
            a = atoms[i]
            if a.kind == "space" and not cur.atoms:
                i += 1
                continue
            if cur.atoms and cur_w + a.width > width + 1e-6:
                if (parts := split_math_atom(a, width)) is not None:  # break inside the formula
                    atoms[i:i + 1] = parts
                    continue
                # allow hanging closing punctuation
                if a.char and a.char[:1] in NO_LINE_START and a.width < 0.9 * self.spec.em:
                    cur.atoms.append(a)
                    cur_w += a.width
                    i += 1
                    continue
                # do not end a line with an opening bracket
                carry: list[Atom] = []
                while cur.atoms and cur.atoms[-1].char[-1:] in NO_LINE_END:
                    carry.insert(0, cur.atoms.pop())
                while cur.atoms and cur.atoms[-1].kind == "space":
                    cur.atoms.pop()
                lines.append(cur)
                cur = Line(atoms=carry)
                cur_w = sum(x.width for x in carry)
                if a.kind == "space":
                    i += 1
                continue
            if not cur.atoms and a.width > width:
                self.warnings.append(f"atom wider than line ({a.width:.1f} > {width:.1f} mm): {a.char[:30]!r}")
            cur.atoms.append(a)
            cur_w += a.width
            i += 1
        while cur.atoms and cur.atoms[-1].kind == "space":
            cur.atoms.pop()
        if cur.atoms:
            lines.append(cur)
        return trim_line_edges(lines)

    # -------------------------------------------------------------- blocks
    def block_lines(self, block: Block) -> list[Line]:
        sp = self.spec
        em = sp.em
        if block.kind == "heading":
            scale = {1: 1.12, 2: 1.04}.get(block.level, 1.0)
            atoms = self.inline_atoms(block.inlines, em * scale)
            lines = heading_lines(self, block, atoms, sp.text_width, em * scale)
            for ln in lines:
                ln.align = "center" if block.level == 1 else "left"
                ln.kind = "heading"
            return lines
        if block.kind == "math":
            eq = self._eqs.get(id(block))
            if eq is None:
                eq = parse_display(block.inlines[0].value)
                number_displays([eq], sp.equation_numbering)
            if any(eq.tags):
                return [self._tagged_display(eq, block.inlines[0].value)]
            node = self.math_builder(resolve_refs(eq.latex, self.equation_labels, True, self.warnings),
                                     em * sp.latin_scale, True)
            if node.width > sp.text_width:
                s = max(0.35, (sp.text_width - 0.5) / node.width)
                self.warnings.append(f"display formula {node.width:.1f} mm wider than text block; scaled x{s:.2f}")
                node = Scaled(node, s)
            ln = Line(atoms=[Atom(node, "math", block.inlines[0].value)], align="center", kind="display")
            ln.gap_before = ln.gap_after = sp.display_gap * sp.line_pitch
            return [ln]
        if block.kind in ("plot", "table"):  # SCI-010 block types, see layout/tables.py
            from .tables import block_lines
            return block_lines(self, block)
        if block.kind == "item":  # QA4-2: nesting level, hanging indent, markers: see layout/lists.py
            return item_lines(self, block)
        # paragraph
        atoms = self.inline_atoms(block.inlines, em)
        indent = paragraph_indent(block, sp)  # every body paragraph; labels, Western text: see layout/prose.py
        if block.cont:  # text after an in-paragraph $$ display continues that paragraph: no new indent
            indent = 0.0
        return self.break_lines(atoms, sp.text_width, first_indent=indent)

    def _tagged_display(self, eq, source: str) -> Line:
        """Display formula with equation numbers flush right (one per row for align/gather)."""
        sp = self.spec
        lem = sp.em * sp.latin_scale
        node = self.math_builder(resolve_refs(eq.latex, self.equation_labels, True, self.warnings), lem, True)
        tag_nodes = [HBox([a.node for a in self.text_atoms(t, lem)]) if t else None for t in eq.tags]
        tagw = max(t.width for t in tag_nodes if t is not None)
        avail = sp.text_width - tagw - 0.8 * sp.em
        scale = 1.0
        if node.width > avail:
            scale = max(0.35, (avail - 0.5) / node.width)
            self.warnings.append(f"numbered display formula {node.width:.1f} mm too wide; scaled x{scale:.2f}")
            node = Scaled(node, scale)
        mx = (sp.text_width - node.width) / 2
        if mx + node.width > avail:  # TeX: shift the formula left rather than collide with the tag
            mx = max(0.0, (avail - node.width) / 2)
        offsets = [0.0]
        if eq.multirow:
            found = _row_offsets(node)
            if found is not None and len(found) == len(tag_nodes):
                offsets = found
            else:
                self.warnings.append("could not match equation numbers to rows; numbering the block once")
                first = next(t for t in tag_nodes if t is not None)
                tag_nodes = [first]
        items = [(mx, 0.0, node)]
        for dy, t in zip(offsets, tag_nodes):
            if t is not None:
                items.append((sp.text_width - t.width, dy, t))
        ln = Line(atoms=[Atom(Placed(items, width=sp.text_width), "math", source)], align="left", kind="display")
        ln.gap_before = ln.gap_after = sp.display_gap * sp.line_pitch
        return ln

    def _prepare_equations(self, blocks: list[Block]) -> list[Block]:
        """Number displays in document order and resolve \\eqref / \\ref everywhere."""
        self._eqs = {id(b): parse_display(b.inlines[0].value) for b in blocks if b.kind == "math" and b.inlines}
        secs = section_numbers(blocks, self.spec.equation_section_level) \
            if self.spec.equation_numbering == "section" else None
        self.equation_labels, _ = number_displays(list(self._eqs.values()), self.spec.equation_numbering, secs)
        out = []
        for b in blocks:
            if b.kind != "math" and any("ref" in i.value for i in b.inlines):
                b = replace(b, inlines=[Inline(i.kind, resolve_refs(i.value, self.equation_labels, i.kind == "math",
                                                                    self.warnings)) for i in b.inlines])
            out.append(b)
        return out

    # ---------------------------------------------------------- pagination
    def _new_page(self, doc: DocumentIR) -> PageIR:
        sp = self.spec
        page = PageIR(width=sp.width, height=sp.height, number=len(doc.pages) + 1,
                      background={"type": sp.background, "line_pitch": sp.line_pitch,
                                  "margins": [sp.margin_left, sp.margin_top, sp.margin_right, sp.margin_bottom]})
        page.strokes.extend(self.background_strokes())
        doc.pages.append(page)
        return page

    def background_strokes(self) -> list[Stroke]:
        sp = self.spec
        out: list[Stroke] = []
        x0, x1 = sp.margin_left - 3.0, sp.width - sp.margin_right + 3.0
        if sp.background == "ruled":
            for y in sp.ruled_baselines():
                out.append(Stroke([(x0, y), (x1, y)], GUIDE, "ruling"))
        elif sp.background == "box":
            y0, y1 = sp.margin_top - 3.0, sp.height - sp.margin_bottom + 3.0
            out.append(Stroke([(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)], GUIDE, "frame"))
        return out

    def layout_blocks(self, blocks: list[Block], breaks=frozenset(), placed: list | None = None) -> DocumentIR:
        sp = self.spec
        doc = DocumentIR(meta={"page_spec": sp.__dict__.copy(), "generator": "sciscribe"})
        math_warns = getattr(getattr(self.math_builder, "__self__", None), "warnings", None)
        n_math = len(math_warns) if isinstance(math_warns, list) else 0
        blocks = self._prepare_equations(blocks)
        occurrences: dict[str, int] = {}
        page = self._new_page(doc)
        sink = PageSink(page, occurrences)
        slots = [y - sp.baseline_lift for y in sp.ruled_baselines()]
        line_no = 0
        min_gap = 0.08 * sp.line_pitch
        # bottom profile of what is already on the page: [(x0, x1, lowest y)], per atom
        profile: list[tuple[float, float, float]] = []
        prev_baseline = sp.margin_top - sp.line_pitch

        def atom_boxes(ln: Line) -> tuple[float, list[tuple[float, float, float, float]]]:
            x = sp.margin_left + ln.indent
            if ln.align == "center":
                x = sp.margin_left + max(0.0, (sp.text_width - ln.width) / 2)
            x_start = x
            boxes = []
            for atom in ln.atoms:
                if atom.node.ascent > 0 or atom.node.descent > 0:
                    boxes.append((x, x + atom.width, atom.node.ascent, atom.node.descent))
                x += atom.width
            return x_start, boxes

        def required_baseline(boxes, gap_before: float) -> float:
            """Lowest baseline at which no atom box touches an x-overlapping box above it."""
            need = prev_baseline + 0.55 * sp.line_pitch  # never closer than ~half a line
            floor_y = sp.margin_top
            for x0, x1, asc, _ in boxes:
                below = floor_y
                for px0, px1, pbot in profile:
                    if px0 < x1 + 0.6 and x0 < px1 + 0.6:
                        below = max(below, pbot)
                need = max(need, below + gap_before + min_gap + asc)
            return need

        for bi, block in enumerate(blocks):
            if block.kind == "table" and block.rows:  # SCI-010: rows go onto the ruled grid one by one
                from .tables import place_table
                if (bi, 0) in breaks and line_no > 0:  # QA3-4: forced by layout/paginate.py - the table moves on
                    page = self._new_page(doc)
                    sink, line_no, profile, prev_baseline = PageSink(page, occurrences), 0, [], sp.margin_top - sp.line_pitch
                rows: list = []  # QA3-4: (row, page) of every row, for keep-with-next in layout/paginate.py
                page, sink, line_no, profile, prev_baseline = place_table(
                    self, block, doc, occurrences, slots, page, sink, line_no, profile, prev_baseline, min_gap, rows)
                if placed is not None:
                    placed.extend((bi, r, pg) for r, pg in rows)
                continue
            for li, ln in enumerate(self.block_lines(block)):
                if ln.kind == "display":
                    ln = snap_display_rows(ln, self._eqs.get(id(block)), sp)
                x_start, boxes = atom_boxes(ln)
                if ln.kind == "text":  # QA4 M2: real ink columns; inline formulas shrunk to keep the next ruled line
                    ln, boxes = fit_line(ln, sp, min_gap, x_start, lambda b, g=ln.gap_before: required_baseline(b, g), slots)
                desc = ln.descent
                need = required_baseline(boxes, ln.gap_before)
                if ln.blank_before and (line_no or len(doc.pages) == 1):  # QA3-4: not at the top of a later page
                    need = max(need, blank_line_need(profile, sp, ln.blank_before))
                baseline = next((s for s in slots if s >= need - 1e-6), None)
                if baseline is None or baseline + desc > sp.height - sp.margin_bottom + 0.5 * sp.line_pitch \
                        or ((bi, li) in breaks and line_no > 0):  # forced by layout/paginate.py
                    page = self._new_page(doc)
                    sink = PageSink(page, occurrences)
                    line_no = 0
                    profile = []
                    prev_baseline = sp.margin_top - sp.line_pitch
                    need = required_baseline(boxes, 0.0)
                    baseline = next((s for s in slots if s >= need - 1e-6), slots[0])
                x = x_start
                sink.line = line_no
                for ai, atom in enumerate(ln.atoms):
                    sink.atom = ai
                    atom.node.emit(x, baseline, sink)
                    x += atom.width
                # keep the profile of the last ~2 lines (older ink is far above anything new)
                profile = [b for b in profile if b[2] > baseline - 1.5 * sp.line_pitch]
                full_bottom = baseline + max(desc, 0.12 * sp.em) + ln.gap_after
                if ln.gap_after > 0:  # display blocks reserve their gap across the whole width
                    profile.append((sp.margin_left - 5, sp.width - sp.margin_right + 5, full_bottom))
                for x0, x1, _asc, dsc in boxes:
                    profile.append((x0, x1, baseline + max(dsc, 0.12 * sp.em)))
                if not boxes:
                    profile.append((sp.margin_left, sp.width - sp.margin_right, full_bottom))
                prev_baseline = baseline
                line_no += 1
                if placed is not None:
                    placed.append((bi, li, len(doc.pages)))
        if isinstance(math_warns, list):  # QA3-2: this layout's typesetter warnings (unknown \commands), once each
            self.warnings += [w for w in dict.fromkeys(math_warns[n_math:]) if w not in self.warnings]
        return doc

    def layout_markdown(self, text: str) -> DocumentIR:
        from ..fonts.sources import using_font_stack  # FONT-030: \struct labels etc. draw from this stack
        from .paginate import layout_with_page_rules  # orphans, widows, lead-ins kept with their formula
        with using_font_stack(self.fonts):
            return layout_with_page_rules(self, parse_markdown(text))


# Median ink width of the benchmark characters in the 1000-unit grid (both CJK
# sources are normalised to it); narrower characters get proportionally narrower cells.
CJK_REF_INK = 731.0
CJK_MIN_CELL = 0.75  # never narrow a cell by more than 25 %


def _optical_cell(gn, cell: float, cem: float, strength: float) -> tuple[float, float]:
    """(cell width, glyph offset) that centre the ink of a CJK glyph in its cell.

    Fixed em cells leave visible holes next to narrow or off-centre characters
    (QA-010: the 电 in 测电阻 / 弱电解质 looked like it had a space before it):
    the cell shrinks by ``strength`` x the ink-width deficit (at most 25 %) and
    the ink centre, not the em box centre, goes to the middle of the cell."""
    ink_w = gn.ink_right - gn.ink_left
    ref = CJK_REF_INK * cem / UPM
    if ink_w < ref:
        cell *= max(CJK_MIN_CELL, 1.0 - strength * (ref - ink_w) / ref)
    return cell, cell / 2.0 - (gn.ink_left + gn.ink_right) / 2.0


def _row_offsets(node: Node, scale: float = 1.0) -> list[float] | None:
    """Row baseline offsets (dy_up) of the first top-level aligned/gathered block inside ``node``."""
    rows = getattr(node, "row_dy", None)
    if rows is not None:
        return [r * scale for r in rows]
    if isinstance(node, Scaled):
        return _row_offsets(node.child, scale * node.s)
    for c in getattr(node, "children", ()):
        r = _row_offsets(c, scale)
        if r is not None:
            return r
    return None


def layout_markdown(text: str, fonts: FontStack | None = None, spec: PageSpec | None = None,
                    math_builder: MathBuilder | None = None) -> tuple[DocumentIR, LayoutEngine]:
    from ..fonts.sources import resolve_font_stack

    engine = LayoutEngine(fonts or resolve_font_stack(), spec, math_builder)
    doc = engine.layout_markdown(text)
    doc.meta["missing_chars"] = dict(sorted(engine.fonts.missing.items(), key=lambda kv: -kv[1]))
    doc.meta["warnings"] = list(engine.warnings)
    return doc, engine
