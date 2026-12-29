"""Two-dimensional single-line math typesetter (TeX-inspired, handwriting-tuned).

Everything is built from the shared box model (:mod:`sciscribe.layout.boxes`):
glyphs are single-line strokes, fraction bars / radicals / delimiters /
arrows are generated procedurally as single strokes - never hollow outlines.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace

from ..fonts.glyph import AXIS, BASELINE, UPM, FontStack, Glyph, script_of
from ..geometry import flatten_cubic
from ..layout.boxes import GlyphNode, HBox, Kern, Node, Placed, StrokeNode
from .ast import (
    MAccent,
    MArrow,
    MBigOp,
    MBoxed,
    MChar,
    MFrac,
    MFunc,
    MLeftRight,
    MList,
    MMatrix,
    MNode,
    MScripts,
    MSpace,
    MSqrt,
    MStack,
    MStyle,
    MText,
    MVArrow,
)
from .clearance import (ScriptPivot, align_fractions, den_ink_top, is_short_bar, needs_accent_lift, scripted_bar,
                        short_bar_down, sup_ink_kern)
from .parser import MathSyntaxError, parse_tex


@dataclass(frozen=True)
class MathParams:
    script_scale: float = 0.62  # style spec: sub_super_scale
    scriptscript_scale: float = 0.50
    text_frac_scale: float = 0.74  # numerator/denominator of inline (text-style) fractions
    sup_rise: float = 0.35  # style spec: superscript_y_rise_ratio (x em)
    sub_drop: float = 0.25  # style spec: subscript_y_drop_ratio (x em)
    frac_overhang: float = 0.16  # bar extends this much (x em) past num/den on each side
    frac_gap_display: float = 0.14
    frac_gap_text: float = 0.10
    thin: float = 2 / 18
    med: float = 3 / 18
    thick: float = 4 / 18
    radical_clearance: float = 0.13
    bigop_display_scale: float = 1.45
    bigop_text_scale: float = 1.08
    integral_display_scale: float = 1.9
    integral_text_scale: float = 1.2
    arrow_min_len: float = 1.6
    delim_min_half: float = 0.5

    @staticmethod
    def from_style_spec(spec: dict) -> "MathParams":
        cs = spec.get("coordinate_standard", {})
        return MathParams(script_scale=float(cs.get("sub_super_scale", 0.62)),
                          sup_rise=float(cs.get("superscript_y_rise_ratio", 0.35)),
                          sub_drop=float(cs.get("subscript_y_drop_ratio", 0.25)))


@dataclass(frozen=True)
class Style:
    level: str  # D (display) | T (text) | F (inline-fraction parts) | S (script) | SS
    cramped: bool
    base_em: float
    s_scale: float = 0.62
    ss_scale: float = 0.50
    f_scale: float = 0.74

    @property
    def em(self) -> float:
        return self.base_em * {"D": 1.0, "T": 1.0, "F": self.f_scale, "S": self.s_scale,
                               "SS": self.ss_scale}[self.level]

    def _lv(self, mapping: dict, cramped: bool | None = None) -> "Style":
        return replace(self, level=mapping[self.level], cramped=self.cramped if cramped is None else cramped)

    def sup(self) -> "Style":
        return self._lv({"D": "S", "T": "S", "F": "SS", "S": "SS", "SS": "SS"})

    def sub(self) -> "Style":
        return self._lv({"D": "S", "T": "S", "F": "SS", "S": "SS", "SS": "SS"}, True)

    def num(self) -> "Style":
        return self._lv({"D": "T", "T": "F", "F": "SS", "S": "SS", "SS": "SS"})

    def den(self) -> "Style":
        return self._lv({"D": "T", "T": "F", "F": "SS", "S": "SS", "SS": "SS"}, True)

    def cramp(self) -> "Style":
        return replace(self, cramped=True)

    def at(self, level: str) -> "Style":
        return replace(self, level=level)


SPACING = {
    ("ord", "op"): "thin", ("ord", "bin"): "med", ("ord", "rel"): "thick", ("ord", "inner"): "thin",
    ("op", "ord"): "thin", ("op", "op"): "thin", ("op", "rel"): "thick", ("op", "inner"): "thin",
    ("bin", "ord"): "med", ("bin", "op"): "med", ("bin", "open"): "med", ("bin", "inner"): "med",
    ("rel", "ord"): "thick", ("rel", "op"): "thick", ("rel", "open"): "thick", ("rel", "inner"): "thick",
    ("close", "op"): "thin", ("close", "bin"): "med", ("close", "rel"): "thick", ("close", "inner"): "thin",
    ("punct", "ord"): "thin", ("punct", "op"): "thin", ("punct", "rel"): "thin", ("punct", "open"): "thin",
    ("punct", "close"): "thin", ("punct", "punct"): "thin", ("punct", "inner"): "thin",
    ("inner", "ord"): "thin", ("inner", "op"): "thin", ("inner", "bin"): "med", ("inner", "rel"): "thick",
    ("inner", "open"): "thin", ("inner", "punct"): "thin", ("inner", "inner"): "thin",
}
SCRIPT_SPACING = {("ord", "op"), ("op", "ord"), ("op", "op"), ("close", "op"), ("inner", "op")}
TEXT_ESCAPES = {"\\%": "%", "\\_": "_", "\\&": "&", "\\$": "$", "\\#": "#", "\\ ": " ", "~": " ",
                "\\,": " ", "\\{": "{", "\\}": "}"}


def arrow_strokes(kind: str, x0: float, x1: float, y: float, em: float) -> list[list[tuple[float, float]]]:
    h = 0.12 * em
    hl = 0.24 * em
    off = 0.085 * em
    L = x1 - x0
    if kind == "->":
        return [[(x0, y), (x1, y)], [(x1 - hl, y - h), (x1, y), (x1 - hl, y + h)]]
    if kind == "<-":
        return [[(x1, y), (x0, y)], [(x0 + hl, y - h), (x0, y), (x0 + hl, y + h)]]
    if kind == "<->":
        return [[(x0, y), (x1, y)], [(x1 - hl, y - h), (x1, y), (x1 - hl, y + h)],
                [(x0 + hl, y - h), (x0, y), (x0 + hl, y + h)]]
    if kind in ("<=>", "<=>>", "<<=>"):
        tx0, tx1, bx0, bx1 = x0, x1, x0, x1
        if kind == "<=>>":
            bx0, bx1 = x0 + 0.22 * L, x1 - 0.22 * L
        if kind == "<<=>":
            tx0, tx1 = x0 + 0.22 * L, x1 - 0.22 * L
        tdx, tdy = harpoon_hook(tx1 - tx0, em)  # QA3-3: barbs sized to their own shaft (were 0.27 em)
        bdx, bdy = harpoon_hook(bx1 - bx0, em)
        off = EQ_OFF * em
        return [[(tx0, y - off), (tx1, y - off), (tx1 - tdx, y - off - tdy)],
                [(bx1, y + off), (bx0, y + off), (bx0 + bdx, y + off + bdy)]]
    if kind == "=":  # QA3-3: \xlongequal - a long equals sign, no heads
        off = EQ_OFF * em
        return [[(x0, y - off), (x1, y - off)], [(x0, y + off), (x1, y + off)]]
    if kind == "<-->":
        return [[(x0, y - off), (x1, y - off)], [(x1 - hl, y - off - h), (x1, y - off), (x1 - hl, y - off + h)],
                [(x1, y + off), (x0, y + off)], [(x0 + hl, y + off - h), (x0, y + off), (x0 + hl, y + off + h)]]
    if kind == "=>":
        return [[(x0, y - off), (x1 - 0.1 * em, y - off)], [(x0, y + off), (x1 - 0.1 * em, y + off)],
                [(x1 - hl, y - off - h), (x1, y), (x1 - hl, y + off + h)]]
    raise ValueError(f"unknown arrow kind {kind!r}")


# QA3-3 - reaction arrows and their conditions.
# Equilibrium barbs: a chemistry teacher's harpoon barb is about a quarter of its shaft, at ~30 deg.
# The old fixed 0.27 em barb on a >= 1.6 em shaft (1/6) vanished into the line once styled and the
# arrow read as "=".  Barb = HOOK_FRAC x its own shaft, clamped to [HOOK_MIN, HOOK_MAX] em.
HOOK_FRAC = 0.28
HOOK_MIN, HOOK_MAX = 0.34, 0.42  # em
HOOK_DEG = 28.0
HOOK_CLEAR = 0.18  # em between a barb's tip and the end of the condition above / below it
# Half the distance between the two lines of an equilibrium arrow / \xlongequal (the '=' glyph: 0.085 em);
# a bit wider, so the two shafts never run together under the styling's bow in compact hands.
EQ_OFF = 0.10
DOUBLE_LINE_KINDS = ("<=>", "<=>>", "<<=>", "<-->", "=>", "=")
HARPOON_KINDS = ("<=>", "<=>>", "<<=>")
# Conditions over / under an arrow.  Latin, digits and Delta stay at script size (TeX's \xrightarrow);
# a condition containing hanzi is written larger - at script size (3.5 mm em in compact_notes) a
# 10-stroke 高 / 催 / 剂 closes up into a blot under a 0.4 mm pen.  COND_CJK_SCALE x the arrow's em
# (~0.75 x the body hanzi size, since math em = 0.94 x CJK em), and never under COND_CJK_MIN_EM mm
# (unless that is larger than the formula's own em).
COND_CJK_SCALE = 0.80
COND_CJK_MIN_EM = 4.0  # mm
COND_CJK_CELL = 0.84  # hanzi advance inside a condition (x its em): a written word, not 1-em boxes
COND_GAP = 0.14  # em between the arrow's ink and the condition's ink
COND_GAP_CJK = 0.17  # ... a hanzi condition: its long bottom / top 一 strokes run parallel to the shaft
COND_SIDE = 0.275  # em of shaft past the condition on each side (heads / barbs need more, see arrow())
COND_SIDE_CJK = 0.36  # a hanzi condition also stays clear of a plain arrow head (0.24 em long)


def harpoon_hook(shaft: float, em: float) -> tuple[float, float]:
    """(dx, dy) of an equilibrium barb on a shaft ``shaft`` long."""
    hk = min(HOOK_MAX * em, max(HOOK_MIN * em, HOOK_FRAC * shaft))
    a = math.radians(HOOK_DEG)
    return hk * math.cos(a), hk * math.sin(a)


def _has_cjk(node) -> bool:
    if isinstance(node, MChar):
        return script_of(node.ch) in ("cjk", "cjk_punct")
    if isinstance(node, MText):
        return any(script_of(c) in ("cjk", "cjk_punct") for c in node.text)
    if isinstance(node, (list, tuple)):
        return any(_has_cjk(i) for i in node)
    if isinstance(node, MNode):
        return any(_has_cjk(v) for v in vars(node).values() if isinstance(v, (MNode, list, tuple)))
    return False


def _tight_cjk(box: Node) -> Node:
    """Hanzi of a condition in COND_CJK_CELL cells, ink centred (math lays them out in 1-em boxes)."""
    if not isinstance(box, HBox):
        return box
    out: list[Node] = []
    prev_cjk = None
    for c in box.children:
        if isinstance(c, GlyphNode) and c.script in ("cjk", "cjk_punct") and not c.missing:
            ink = c.ink_right - c.ink_left
            cell = max(COND_CJK_CELL * c.em, ink + 0.08 * c.em) if c.script == "cjk" else ink + 0.12 * c.em
            cell = min(cell, c.width)
            out.append(Placed([(cell / 2 - (c.ink_left + c.ink_right) / 2, 0.0, c)], width=cell))
            prev_cjk = c
            continue
        if isinstance(c, Kern) and prev_cjk is not None and abs(c.width - 0.06 * prev_cjk.em) < 1e-9:
            prev_cjk = None  # text()'s tracking after a hanzi: the cell already spaces it
            continue
        prev_cjk = None
        out.append(_tight_cjk(c))
    return HBox(out)


def _ink_span(strokes, xa: float, xb: float) -> tuple[float, float] | None:
    """(top, bottom) of the strokes' ink between x = xa and x = xb (local y-down)."""
    ys: list[float] = []
    for st in strokes:
        for (px, py), (qx, qy) in zip(st, st[1:]):
            lo, hi = max(xa, min(px, qx)), min(xb, max(px, qx))
            if lo > hi:
                continue
            if abs(qx - px) < 1e-12:
                ys += [py, qy]
                continue
            for x in (lo, hi):
                ys.append(py + (qy - py) * (x - px) / (qx - px))
    return (min(ys), max(ys)) if ys else None


DOT_CHARS = ("·", "⋅")  # \cdot, \bullet, chemistry hydrate dot, \cdots
DOT_RADIUS = 0.032  # em: a written dot, not a pen-tip speck (QA-010: \cdot was nearly invisible)
ACCENT_GAP = 0.10  # em between the ink top of the body and a bar / overline (TeX ~3 rule widths)
SUP_ACCENT_GAP = 0.14  # em between the right end of a bar and a following superscript


def dot_ring(cx: float, cy: float, r: float, n: int = 12) -> list[tuple[float, float]]:
    """A tiny closed loop: with the pen width it reads as a solid written dot."""
    return [(cx + r * math.cos(2 * math.pi * k / n - math.pi / 2), cy + r * math.sin(2 * math.pi * k / n - math.pi / 2))
            for k in range(n + 1)]


_DOT_GLYPHS: dict[str, Glyph] = {}


def dot_glyph(ch: str, advance: float = 260.0) -> Glyph:
    """Math centre dot drawn as a small ring on the math axis (same advance as the font's dot)."""
    g = _DOT_GLYPHS.get(ch)
    if g is None:
        g = Glyph(ch, advance, [dot_ring(advance / 2, AXIS, DOT_RADIUS * UPM)], script="symbol", source="mathtex:dot")
        _DOT_GLYPHS[ch] = g
    return g


class _InkBox:
    """Sink that only records the ink bounding box of whatever is emitted into it."""

    def __init__(self):
        self.x0 = self.y0 = float("inf")
        self.x1 = self.y1 = float("-inf")

    def _p(self, x: float, y: float) -> None:
        self.x0, self.x1 = min(self.x0, x), max(self.x1, x)
        self.y0, self.y1 = min(self.y0, y), max(self.y1, y)

    def add_glyph(self, node, x: float, y: float) -> None:
        k = node.em / UPM
        for st in node.glyph.strokes:
            for u, v in st:
                self._p(x + u * k, y + (v - BASELINE) * k)

    def add_strokes(self, strokes, role: str) -> None:
        for st in strokes:
            for px, py in st:
                self._p(px, py)


def ink_bbox(node: Node) -> tuple[float, float, float, float] | None:
    """(x0, top, x1, bottom) of the node's ink relative to its origin; y grows down."""
    rec = _InkBox()
    node.emit(0.0, 0.0, rec)
    return None if rec.x0 == float("inf") else (rec.x0, rec.y0, rec.x1, rec.y1)


SUP_ACCENT_CLEAR = 0.14  # em: a superscript's ink foot stays this far above a bar (>= 0.06 em after styling)
OVERLINE_OVERHANG = 0.015  # em past the body's ink on each side (no wider: a long overline reads as a 2nd bar)
OVERLINE_FRAC_CLEAR = {"D": 0.36, "T": 0.30}  # em from the fraction bar to an overline topping the denominator
FRAC_BAR_PAST_OVERLINE = 0.18  # em: the fraction bar outruns an overline in the denominator on each side


class AccentedGlyph(Node):
    """A single glyph with an accent (\\bar, \\hat, \\vec ...).

    The accent strokes keep their ``accent`` role but are tied to the glyph's
    index, so the style engine moves, slants and varies them together with the
    letter (a bar no longer drifts left of a slanted ``d``)."""

    kind = "accented"

    def __init__(self, gnode: GlyphNode, strokes, ascent: float, accent_right: float, accent_height: float):
        self.gnode = gnode
        self.strokes = [list(st) for st in strokes]
        self.width = gnode.width
        self.ascent = ascent
        self.descent = gnode.descent
        self.ink_left = min([gnode.ink_left] + [x for st in self.strokes for x, _ in st])
        self.ink_right = gnode.ink_right
        self.accent_right = accent_right
        self.accent_height = accent_height

    def emit(self, x: float, y: float, sink) -> None:
        self.gnode.emit(x, y, sink)
        page = getattr(sink, "page", None)
        n0 = len(page.strokes) if page is not None else 0
        sink.add_strokes([[(x + px, y + py) for px, py in st] for st in self.strokes], "accent")
        if page is not None and page.glyphs:
            gi = len(page.glyphs) - 1
            for st in page.strokes[n0:]:
                st.glyph = gi


class MathTypesetter:
    def __init__(self, fonts: FontStack, params: MathParams | None = None):
        self.fonts = fonts
        self.p = params or MathParams()
        self.warnings: list[str] = []

    # ------------------------------------------------------------------ API
    def build(self, latex: str, em: float, display: bool = False) -> Node:
        style = Style("D" if display else "T", False, em, self.p.script_scale, self.p.scriptscript_scale,
                      self.p.text_frac_scale)
        try:
            ast, warns = parse_tex(latex)
        except (MathSyntaxError, ValueError) as exc:
            self.warnings.append(f"math parse error ({exc}); TeX source drawn verbatim")
            return self.text(latex, style)
        self.warnings.extend(warns)
        return self.hlist(ast, style)

    __call__ = build

    # -------------------------------------------------------------- helpers
    def axis(self, style: Style) -> float:
        return (BASELINE - AXIS) / UPM * style.em

    def char_box(self, ch: str, style: Style) -> Node:
        if len(ch) > 1:
            return HBox([self.char_box(c, style) for c in ch])
        g, missing = self.fonts.glyph(ch)
        return GlyphNode(g, style.em, missing=missing, char=ch, script="missing" if missing else script_of(ch))

    def hlist(self, node: MNode | None, style: Style) -> HBox:
        if node is None:
            return HBox()
        items = node.items if isinstance(node, MList) else [node]
        atoms: list[tuple[Node, str | None]] = []
        cur = style
        for it in items:
            if it is None:
                continue
            if isinstance(it, MStyle):
                cur = cur.at(it.level)
                continue
            res = self.atom(it, cur)
            if res is not None:
                atoms.append(res)
        align_fractions(atoms)  # MATH-QA: sibling fractions share numerator / denominator baselines
        # TeX rules 5/6: a binary operator with no left operand becomes ordinary
        prev = None
        for k, (b, c) in enumerate(atoms):
            if c is None:
                continue
            if c == "bin" and (prev is None or atoms[prev][1] in ("bin", "op", "rel", "open", "punct")):
                atoms[k] = (b, "ord")
                c = "ord"
            if c in ("rel", "close", "punct") and prev is not None and atoms[prev][1] == "bin":
                atoms[prev] = (atoms[prev][0], "ord")
            prev = k
        if prev is not None and atoms[prev][1] == "bin":
            atoms[prev] = (atoms[prev][0], "ord")
        out = HBox()
        prevc = None
        for b, c in atoms:
            if c is not None and prevc is not None:
                sp = self.space(prevc, c, style)
                if sp:
                    out.append(Kern(sp))
            out.append(b)
            if c is not None:
                prevc = c
        return out

    def space(self, a: str, b: str, style: Style) -> float:
        kind = SPACING.get((a, b))
        if kind is None:
            return 0.0
        if style.level in ("S", "SS") and (a, b) not in SCRIPT_SPACING:
            return 0.0
        return getattr(self.p, kind) * style.em

    # ---------------------------------------------------------------- atoms
    def atom(self, it: MNode, style: Style) -> tuple[Node, str | None] | None:
        if isinstance(it, MChar):
            if it.ch in DOT_CHARS:
                adv = self.fonts.lookup(it.ch).advance if self.fonts.has(it.ch) else 260.0
                return GlyphNode(dot_glyph(it.ch, adv), style.em, char=it.ch, script="symbol"), it.cls
            return self.char_box(it.ch, style), it.cls
        if isinstance(it, MList):
            return self.hlist(it, style), "ord"
        if isinstance(it, MSpace):
            return Kern(it.em * style.em), None
        if isinstance(it, MScripts):
            return self.scripts(it, style)
        if isinstance(it, MFrac):
            return self.frac(it, style), "inner"
        if isinstance(it, MSqrt):
            return self.sqrt(it, style), "ord"
        if isinstance(it, MAccent):
            return self.accent(it, style), "ord"
        if isinstance(it, MText):
            return self.text(it.text, style), "ord"
        if isinstance(it, MLeftRight):
            return self.leftright(it, style), "inner"
        if isinstance(it, MBigOp):
            return self.bigop(it, style), "op"
        if isinstance(it, MFunc):
            return self.func(it, style), "op"
        if isinstance(it, MMatrix):
            return self.matrix(it, style), "inner"
        if isinstance(it, MArrow):
            return self.arrow(it, style), "rel"
        if isinstance(it, MStack):
            base_cls = it.base.cls if isinstance(it.base, MChar) else "ord"
            if isinstance(it.base, MList) and len(it.base.items) == 1 and isinstance(it.base.items[0], MChar):
                base_cls = it.base.items[0].cls
            return self.stack(it, style), base_cls
        if isinstance(it, MBoxed):
            return self.boxed(it, style), "ord"
        if isinstance(it, MVArrow):
            return self.varrow(it, style), "ord"
        raise TypeError(f"unknown math node {it!r}")

    # -------------------------------------------------------------- scripts
    def place_scripts(self, base: Node, is_char: bool, sub: Node | None, sup: Node | None, style: Style,
                      sub_kern: float = 0.0) -> Node:
        p = self.p
        em = style.em
        xh = 0.42 * em
        if is_char:
            u = v = 0.0
        else:
            u = base.ascent - 0.38 * style.sup().em
            v = base.descent + 0.06 * style.sub().em
        if sup is not None:
            rise = p.sup_rise * em * (0.86 if style.cramped else 1.0)
            u = max(u, rise, sup.descent + 0.25 * xh)
        if sub is not None and sup is None:
            v = max(v, p.sub_drop * em * 0.8, sub.ascent - 0.8 * xh)
        if sub is not None and sup is not None:
            v = max(v, p.sub_drop * em)
            gap = (u - sup.descent) - (sub.ascent - v)
            min_gap = 0.12 * em
            if gap < min_gap:
                v += min_gap - gap
                psi = 0.8 * xh - (u - sup.descent)
                if psi > 0:
                    u += psi
                    v -= psi
        x = (base.ink_right + 0.035 * em) if is_char else base.width
        x_sup = x
        acc_right = getattr(base, "accent_right", None)
        acc_h = getattr(base, "accent_height", None)
        if sup is not None and acc_right is not None and needs_accent_lift(base, sup, u):  # MATH-QA: not on d
            # TeX places scripts against the whole accent box; additionally start the superscript
            # clear of the bar and lift its ink foot above the bar, so a bar next to a digit can
            # never read as a minus sign (QA-010: \bar{d}^2 looked like d^{-2})
            x_sup = max(x, acc_right + SUP_ACCENT_GAP * em)
            u = max(u, acc_h + SUP_ACCENT_CLEAR * em + sup.descent)
        if sup is not None and is_char:  # MATH-QA: ink-aware italic correction (d^2, (a)^2, 10^2)
            x_sup = sup_ink_kern(base, sup, x_sup, u, em)
        items: list = [(0.0, 0.0, base)]
        w = base.width
        if sup is not None:
            items.append((x_sup, u, ScriptPivot(sup, u)))
            w = max(w, x_sup + sup.width)
        if sub is not None:
            items.append((x + sub_kern, -v, sub))
            w = max(w, x + sub_kern + sub.width)
        return Placed(items, width=w + 0.02 * em)

    @staticmethod
    def _is_degree(sup: MNode | None) -> bool:
        if isinstance(sup, MList) and len(sup.items) == 1:
            sup = sup.items[0]
        return isinstance(sup, MChar) and sup.ch in ("∘", "°")

    def scripts(self, node: MScripts, style: Style) -> tuple[Node, str]:
        b = node.base
        if isinstance(b, MAccent) and b.kind in ("underbrace", "overbrace"):
            box = self.accent(b, style)
            sub = self.hlist(node.sub, style.sub()) if node.sub is not None else None
            sup = self.hlist(node.sup, style.sup()) if node.sup is not None else None
            return self.limits_stack(box, sub, sup, style), "ord"
        if node.sub is None and self._is_degree(node.sup):
            # ``25\,^\circ C``: a real degree sign at full size reads far better than a tiny ring
            res = self.atom(b, style) if b is not None else None
            base = res[0] if res is not None else Kern(0.0)
            cls = (res[1] if res is not None else None) or "ord"
            return HBox([base, Kern(0.02 * style.em), self.char_box("°", style)]), cls
        if isinstance(b, MBigOp):
            return self.bigop(b, style, node.sub, node.sup), "op"
        if isinstance(b, MFunc) and b.limits and style.level == "D" and node.sup is None:
            fn = self.func(b, style)
            sub = self.hlist(node.sub, style.sub())
            return self.limits_stack(fn, sub, None, style), "op"
        if b is None:
            base, cls = Kern(0.0), "ord"
        else:
            res = self.atom(b, style)
            base, cls = res if res is not None else (Kern(0.0), "ord")
            cls = cls or "ord"
            if isinstance(b, MFunc):
                cls = "op"
        is_char = (isinstance(base, GlyphNode) and not base.missing) or isinstance(base, AccentedGlyph)
        sup = self.hlist(node.sup, style.sup()) if node.sup is not None else None
        sub = self.hlist(node.sub, style.sub()) if node.sub is not None else None
        return self.place_scripts(base, is_char, sub, sup, style), cls

    def limits_stack(self, op: Node, sub: Node | None, sup: Node | None, style: Style) -> Node:
        em = style.em
        w = max(op.width, sub.width if sub else 0.0, sup.width if sup else 0.0)
        gap = 0.12 * em
        items = [((w - op.width) / 2, 0.0, op)]
        if sup is not None:
            items.append(((w - sup.width) / 2, op.ascent + gap + sup.descent, sup))
        if sub is not None:
            items.append(((w - sub.width) / 2, -(op.descent + gap + sub.ascent), sub))
        return Placed(items, width=w)

    # ------------------------------------------------------------ fractions
    @staticmethod
    def _top_overline(den: Node):
        """(height, x0, x1, body gap) of an overline that is the topmost ink of ``den``, else None."""
        kids = den.children if isinstance(den, HBox) else [den]
        top = ink_bbox(den)
        if top is None:
            return None
        x = 0.0
        best = None
        for c in kids:
            if getattr(c, "accent_kind", None) in ("overline", "bar") and getattr(c, "accent_height", None) is not None:
                if c.accent_height >= -top[1] - 1e-6 and (best is None or c.accent_height > best[0]):
                    best = (c.accent_height, x + c.accent_left, x + c.accent_right, c.accent_gap)
            x += c.width
        return best

    def frac(self, node: MFrac, style: Style) -> Node:
        p = self.p
        if node.force == "D":
            ns, ds = style.at("T"), style.at("T").cramp()
        elif node.force == "T":
            ns, ds = style.at("F"), style.at("F").cramp()
        else:
            ns, ds = style.num(), style.den()
        num = self.hlist(node.num, ns)
        den = self.hlist(node.den, ds)
        em = style.em
        axis = self.axis(style)
        gap = (p.frac_gap_display if style.level == "D" else p.frac_gap_text) * em
        over = p.frac_overhang * em if node.bar else 0.05 * em
        w = max(num.width, den.width) + 2 * over
        num_up = axis + gap + max(num.descent, 0.02 * em)
        den_down = max(den_ink_top(den, em), 0.3 * em) + gap - axis
        ov = (self._top_overline(den) or scripted_bar(den)) if node.bar else None
        if ov is not None and is_short_bar(ov, w):  # MATH-QA: a one-letter bar keeps its own clearance
            den_down, ov = max(den_down, short_bar_down(ov, style.level, em, axis)), None
        if ov is not None:
            # QA-010: an overline right under the fraction bar reads as a double bar "=": push the
            # denominator down (>= 0.36 em display / 0.30 em text, and >= 3x its own body gap) and
            # let the fraction bar outrun the overline on both sides
            h, ox0, ox1, ogap = ov
            clear = max(OVERLINE_FRAC_CLEAR.get(style.level, OVERLINE_FRAC_CLEAR["T"]) * em, 3.05 * ogap)
            den_down = max(den_down, clear + h - axis)
            need = FRAC_BAR_PAST_OVERLINE * em
            short = max(need - ((w - den.width) / 2 + ox0), need - (w - (w - den.width) / 2 - ox1), 0.0)
            w += 2 * short
        items = [((w - num.width) / 2, num_up, num), ((w - den.width) / 2, -den_down, den)]
        if node.bar:
            items.append((0.0, 0.0, StrokeNode([[(0.0, -axis), (w, -axis)]], w, axis, 0.0, role="rule")))
        body: Node = Placed(items, width=w)
        if node.delims:
            half = max(body.ascent - axis, body.descent + axis) + 0.06 * em
            body = HBox([self.delim(node.delims[0], half, style), body, self.delim(node.delims[1], half, style)])
        return HBox([Kern(0.05 * em), body, Kern(0.05 * em)])

    # -------------------------------------------------------------- radicals
    def sqrt(self, node: MSqrt, style: Style) -> Node:
        p = self.p
        body = self.hlist(node.body, style.cramp())
        em = style.em
        top = max(body.ascent, 0.62 * em) + p.radical_clearance * em
        bot = max(body.descent, 0.0) + 0.06 * em
        H = top + bot
        y_mid = bot - 0.42 * H
        tick = [(0.0, y_mid + 0.05 * em), (0.13 * em, y_mid - 0.04 * em)]
        v_x = 0.30 * em
        diag = min(max(0.18 * H, 0.26 * em), 0.62 * em)
        top_x = v_x + diag
        end_x = top_x + 0.06 * em + body.width + 0.10 * em
        pts = tick + [(v_x, bot), (top_x, -top), (end_x, -top)]
        shift = 0.0
        items = []
        if node.index is not None:
            idx = self.hlist(node.index, style.at("SS"))
            ix_right = 0.22 * em
            shift = max(0.0, idx.width - ix_right)
            items.append((shift + ix_right - idx.width, -(y_mid) + 0.10 * em + idx.descent, idx))
        rad = StrokeNode([[(x + shift, y) for x, y in pts]], end_x + shift, top, bot, role="radical")
        items.insert(0, (0.0, 0.0, rad))
        items.append((shift + top_x + 0.06 * em, 0.0, body))
        return Placed(items, width=end_x + shift + 0.05 * em, ascent=top + 0.03 * em, descent=bot)

    # ---------------------------------------------------------- big operators
    def bigop(self, op: MBigOp, style: Style, sub_ast: MNode | None = None, sup_ast: MNode | None = None) -> Node:
        p = self.p
        display = style.level == "D"
        is_int = op.ch in "∫∮"
        if is_int:
            scale = p.integral_display_scale if display else p.integral_text_scale
        else:
            scale = p.bigop_display_scale if display else p.bigop_text_scale
        if style.level in ("S", "SS"):
            scale = 1.0
        limits = op.limits if op.limits is not None else (display and not is_int)
        g, missing = self.fonts.glyph(op.ch)
        gem = style.em * scale
        gn = GlyphNode(g, gem, missing=missing, char=op.ch, script="symbol")
        if g.strokes:
            _, y0, _, y1 = g.bbox()
        else:
            y0, y1 = 170.0, 820.0
        yc = (y0 + y1) / 2
        shift_up = (yc - BASELINE) / UPM * gem + self.axis(style)
        opbox: Node = Placed([(0.0, shift_up, gn)])
        if sub_ast is None and sup_ast is None:
            return opbox
        sub = self.hlist(sub_ast, style.sub()) if sub_ast is not None else None
        sup = self.hlist(sup_ast, style.sup()) if sup_ast is not None else None
        if limits:
            return self.limits_stack(opbox, sub, sup, style)
        return self.place_scripts(opbox, False, sub, sup, style, sub_kern=-0.18 * style.em if is_int else 0.0)

    def func(self, fn: MFunc, style: Style) -> Node:
        return self.text(fn.name, style)

    # ------------------------------------------------------------ delimiters
    def delim(self, d: str, half: float, style: Style) -> Node:
        em = style.em
        if d == "":
            return Kern(0.04 * em)
        axis = self.axis(style)
        half = max(half, self.p.delim_min_half * em)
        top, bot = -axis - half, -axis + half
        H = bot - top
        mid = (top + bot) / 2
        pad = 0.07 * em
        tol = 0.01 * em
        strokes: list = []
        if d in "()":
            w = min(0.14 * em + 0.06 * H, 0.42 * em)
            if d == "(":
                strokes.append([(pad + w, top)] + flatten_cubic((pad + w, top), (pad - 0.02 * w, top + 0.27 * H),
                                                                 (pad - 0.02 * w, bot - 0.27 * H), (pad + w, bot), tol))
            else:
                strokes.append([(pad, top)] + flatten_cubic((pad, top), (pad + 1.02 * w, top + 0.27 * H),
                                                             (pad + 1.02 * w, bot - 0.27 * H), (pad, bot), tol))
        elif d in "[]":
            w = 0.2 * em
            if d == "[":
                strokes.append([(pad + w, top), (pad, top), (pad, bot), (pad + w, bot)])
            else:
                strokes.append([(pad, top), (pad + w, top), (pad + w, bot), (pad, bot)])
        elif d in "{}":
            w = 0.26 * em
            s = 1 if d == "{" else -1
            x_out = pad + (w if d == "{" else 0.0)
            x_mid = pad + 0.5 * w
            x_tip = pad + (0.0 if d == "{" else w)
            up = [(x_out, top)] + flatten_cubic((x_out, top), (x_mid + s * 0.02 * w, top), (x_mid, top + 0.05 * H),
                                                 (x_mid, top + 0.16 * H), tol)
            up += [(x_mid, mid - 0.14 * H)]
            up += flatten_cubic((x_mid, mid - 0.14 * H), (x_mid, mid - 0.03 * H), (x_mid - s * 0.2 * w, mid),
                                (x_tip, mid), tol)
            down = flatten_cubic((x_tip, mid), (x_mid - s * 0.2 * w, mid), (x_mid, mid + 0.03 * H),
                                 (x_mid, mid + 0.14 * H), tol)
            down += [(x_mid, bot - 0.16 * H)]
            down += flatten_cubic((x_mid, bot - 0.16 * H), (x_mid, bot - 0.05 * H), (x_mid + s * 0.02 * w, bot),
                                  (x_out, bot), tol)
            strokes.append(up + down)
        elif d == "|":
            w = 0.0
            strokes.append([(pad, top), (pad, bot)])
        elif d == "‖":
            w = 0.12 * em
            strokes += [[(pad, top), (pad, bot)], [(pad + w, top), (pad + w, bot)]]
        elif d in "⟨⟩":
            w = 0.22 * em
            if d == "⟨":
                strokes.append([(pad + w, top), (pad, mid), (pad + w, bot)])
            else:
                strokes.append([(pad, top), (pad + w, mid), (pad, bot)])
        elif d == "/":
            w = 0.3 * em
            strokes.append([(pad + w, top), (pad, bot)])
        else:
            return self.char_box(d, style)
        return StrokeNode(strokes, w + 2 * pad, -top, max(0.0, bot), role="delimiter")

    def leftright(self, node: MLeftRight, style: Style) -> Node:
        body = self.hlist(node.body, style)
        em = style.em
        axis = self.axis(style)
        half = max(body.ascent - axis, body.descent + axis) + 0.08 * em
        if node.mids:  # \middle (QA3-2): body's children are the segments; inner delimiters match the outer pair
            mid = [x for d, seg in zip(node.mids, body.children[1:]) for x in (self.delim(d, half, style), seg)]
            body = HBox(body.children[:1] + mid)
        return HBox([self.delim(node.left, half, style), body, self.delim(node.right, half, style)])

    # --------------------------------------------------------------- accents
    def accent(self, node: MAccent, style: Style) -> Node:
        body = self.hlist(node.body, style.cramp())
        em = style.em
        single = (len(body.children) == 1 and isinstance(body.children[0], GlyphNode))
        if single:
            gnode = body.children[0]
            x0, x1 = gnode.ink_left, gnode.ink_right
        else:
            ib = ink_bbox(body)
            if ib is not None and ib[2] > ib[0]:
                x0, x1 = ib[0] - OVERLINE_OVERHANG * em, ib[2] + OVERLINE_OVERHANG * em
            else:
                x0, x1 = 0.04 * em, body.width - 0.04 * em
        cx = (x0 + x1) / 2
        kind = node.kind
        # bars hug the ink (TeX: ~3 rule widths); the other accents keep their old clearance
        gap = ACCENT_GAP if kind in ("bar", "overline") else 0.16
        y = -(max(body.ascent, 0.42 * em) + gap * em)
        strokes: list = []
        extra = 0.10 * em
        if kind in ("bar", "overline"):
            if kind == "bar":  # as wide as the letter's ink, no wider (a long bar crowds the superscript)
                half = max(0.92 * (x1 - x0) / 2, 0.14 * em)
                x0, x1 = cx - half, cx + half
            strokes.append([(x0, y), (x1, y)])
        elif kind == "hat":
            strokes.append([(cx - 0.15 * em, y + 0.06 * em), (cx, y - 0.08 * em), (cx + 0.15 * em, y + 0.06 * em)])
            extra = 0.14 * em
        elif kind == "check":
            strokes.append([(cx - 0.15 * em, y - 0.08 * em), (cx, y + 0.06 * em), (cx + 0.15 * em, y - 0.08 * em)])
            extra = 0.14 * em
        elif kind == "vec":
            a, b = (x0, x1) if not single else (cx - 0.2 * em, cx + 0.2 * em)
            strokes += [[(a, y), (b, y)], [(b - 0.12 * em, y - 0.07 * em), (b, y), (b - 0.12 * em, y + 0.07 * em)]]
        elif kind == "dot":
            strokes.append(dot_ring(cx, y, 0.8 * DOT_RADIUS * em))
        elif kind == "ddot":
            for dx in (-0.09 * em, 0.09 * em):
                strokes.append(dot_ring(cx + dx, y, 0.8 * DOT_RADIUS * em))
        elif kind == "tilde":
            w = max(0.3 * em, (x1 - x0) * 0.8)
            strokes.append(flatten_cubic((cx - w / 2, y + 0.04 * em), (cx - w / 6, y - 0.12 * em),
                                         (cx + w / 6, y + 0.12 * em), (cx + w / 2, y - 0.04 * em), 0.01 * em))
            strokes[-1].insert(0, (cx - w / 2, y + 0.04 * em))
        elif kind in ("cancel", "bcancel", "xcancel"):
            top, bot = -max(body.ascent, 0.3 * em) - 0.04 * em, max(body.descent, 0.0) + 0.04 * em
            l, r = 0.02 * em, body.width - 0.02 * em
            if kind in ("cancel", "xcancel"):
                strokes.append([(l, bot), (r, top)])
            if kind in ("bcancel", "xcancel"):
                strokes.append([(l, top), (r, bot)])
            mark = StrokeNode(strokes, body.width, -top, bot, role="accent")
            return Placed([(0.0, 0.0, body), (0.0, 0.0, mark)], width=body.width)
        elif kind in ("underbrace", "overbrace"):
            w = body.width
            h = 0.22 * em
            down = kind == "underbrace"
            y0 = (max(body.descent, 0.0) + 0.1 * em) if down else -(max(body.ascent, 0.42 * em) + 0.1 * em)
            s_ = 1 if down else -1
            q = min(0.18 * em, w / 6)
            tol = 0.01 * em
            pts = [(0.0, y0)] + flatten_cubic((0.0, y0), (0.0, y0 + s_ * 0.5 * h), (0.3 * q, y0 + s_ * 0.5 * h),
                                              (q, y0 + s_ * 0.5 * h), tol)
            pts += [(w / 2 - q, y0 + s_ * 0.5 * h)]
            pts += flatten_cubic((w / 2 - q, y0 + s_ * 0.5 * h), (w / 2 - 0.3 * q, y0 + s_ * 0.5 * h),
                                 (w / 2, y0 + s_ * 0.6 * h), (w / 2, y0 + s_ * h), tol)
            pts += flatten_cubic((w / 2, y0 + s_ * h), (w / 2, y0 + s_ * 0.6 * h), (w / 2 + 0.3 * q, y0 + s_ * 0.5 * h),
                                 (w / 2 + q, y0 + s_ * 0.5 * h), tol)
            pts += [(w - q, y0 + s_ * 0.5 * h)]
            pts += flatten_cubic((w - q, y0 + s_ * 0.5 * h), (w - 0.3 * q, y0 + s_ * 0.5 * h), (w, y0 + s_ * 0.5 * h),
                                 (w, y0), tol)
            if down:
                mark = StrokeNode([pts], w, 0.0, y0 + h, role="accent")
                return Placed([(0.0, 0.0, body), (0.0, 0.0, mark)], width=w, descent=y0 + h + 0.03 * em)
            mark = StrokeNode([pts], w, -(y0 - h), 0.0, role="accent")
            return Placed([(0.0, 0.0, body), (0.0, 0.0, mark)], width=w, ascent=-(y0 - h) + 0.03 * em)
        elif kind == "underline":
            yb = max(body.descent, 0.0) + 0.1 * em
            strokes.append([(0.04 * em, yb), (body.width - 0.04 * em, yb)])
            return Placed([(0.0, 0.0, body), (0.0, 0.0, StrokeNode(strokes, body.width, 0.0, yb, role="accent"))],
                          width=body.width, descent=yb + 0.04 * em)
        acc_right = max(x for st in strokes for x, _ in st)
        acc_left = min(x for st in strokes for x, _ in st)
        acc_h = -min(yy for st in strokes for _, yy in st)
        if single:
            out = AccentedGlyph(gnode, strokes, -y + extra, acc_right, acc_h)
        else:
            mark = StrokeNode(strokes, body.width, -y + extra, 0.0, role="accent")
            out = Placed([(0.0, 0.0, body), (0.0, 0.0, mark)], width=body.width, ascent=-y + extra,
                         descent=body.descent)
            out.accent_right, out.accent_height = acc_right, acc_h
        out.accent_kind, out.accent_left, out.accent_gap = kind, acc_left, gap * em
        return out

    # ------------------------------------------------------------------ text
    def text(self, s: str, style: Style) -> Node:
        for k, v in TEXT_ESCAPES.items():
            s = s.replace(k, v)
        em = style.em
        box = HBox()
        for ch in s:
            if ch == " ":
                box.append(Kern(0.3 * em))
                continue
            box.append(self.char_box(ch, style))
            if script_of(ch) in ("cjk", "cjk_punct"):
                box.append(Kern(0.06 * em))
        return box

    # -------------------------------------------------------------- matrices
    def matrix(self, node: MMatrix, style: Style) -> Node:
        em = style.em
        cell_style = style.at("T") if style.level == "D" else style
        rows = [[self.hlist(c, cell_style) for c in r] for r in node.rows] or [[HBox()]]
        ncols = max(len(r) for r in rows)
        col_w = [max((r[j].width for r in rows if j < len(r)), default=0.0) for j in range(ncols)]
        col_gap = 0.9 * em if node.align == "c" else (0.0 if node.align == "rl" else 1.0 * em)
        row_gap = 0.32 * em
        asc = [max([c.ascent for c in r] + [0.6 * em]) for r in rows]
        desc = [max([c.descent for c in r] + [0.15 * em]) for r in rows]
        y = 0.0
        baselines = []
        for i in range(len(rows)):
            if i > 0:
                y += desc[i - 1] + row_gap + asc[i]
            baselines.append(y)
        total_top = -asc[0]
        total_bot = baselines[-1] + desc[-1]
        center = (total_top + total_bot) / 2
        shift = -self.axis(style) - center  # move block centre onto the math axis
        items = []
        for i, r in enumerate(rows):
            x = 0.0
            for j in range(ncols):
                if j < len(r):
                    cell = r[j]
                    if node.align == "l" or (node.align == "rl" and j % 2 == 1):
                        cx = x
                    elif node.align == "rl" and j % 2 == 0:
                        cx = x + col_w[j] - cell.width
                    else:
                        cx = x + (col_w[j] - cell.width) / 2
                    items.append((cx, -(baselines[i] + shift), cell))
                x += col_w[j] + (col_gap if j < ncols - 1 else 0.0)
        body = Placed(items, width=sum(col_w) + col_gap * (ncols - 1))
        body.row_dy = [-(b + shift) for b in baselines]  # row baselines, for equation numbers
        if not node.left and not node.right:
            return HBox([Kern(0.05 * em), body, Kern(0.05 * em)])
        axis = self.axis(style)
        half = max(body.ascent - axis, body.descent + axis) + 0.1 * em
        return HBox([self.delim(node.left, half, style), Kern(0.08 * em), body, Kern(0.08 * em),
                     self.delim(node.right, half, style)])

    # ---------------------------------------------------------------- arrows
    def arrow(self, node: MArrow, style: Style) -> Node:
        em = style.em
        axis = self.axis(style)

        def cond(ast: MNode | None, under: bool, cjk: bool) -> Node | None:  # QA3-3: hanzi conditions larger
            if ast is None:
                return None
            st = style.sub() if under else style.sup()
            if not cjk:
                return self.hlist(ast, st)
            target = max(st.em, min(style.em, max(COND_CJK_SCALE * style.em, COND_CJK_MIN_EM)))
            return _tight_cjk(self.hlist(ast, replace(st, level="S", s_scale=target / style.base_em)))

        cjk_up, cjk_down = _has_cjk(node.above), _has_cjk(node.below)
        above, below = cond(node.above, False, cjk_up), cond(node.below, True, cjk_down)
        content = max(above.width if above else 0.0, below.width if below else 0.0)
        side = (COND_SIDE_CJK if cjk_up or cjk_down else COND_SIDE) * em
        if node.kind in HARPOON_KINDS:  # the barbs stay clear of the condition's ends
            side = max(side, harpoon_hook(HOOK_MAX * em / HOOK_FRAC, em)[0] + HOOK_CLEAR * em)
        L = max(self.p.arrow_min_len * em, content + 2 * side)
        pad = 0.12 * em
        strokes = arrow_strokes(node.kind, pad, pad + L, -axis, em)
        width = L + 2 * pad
        top = -min(py for st in strokes for _, py in st)
        bot = max(0.0, max(py for st in strokes for _, py in st))
        items: list = [(0.0, 0.0, StrokeNode(strokes, width, max(axis + 0.2 * em, top), bot, role="arrow"))]
        off = 0.0
        if node.kind in DOUBLE_LINE_KINDS:  # conditions clear the upper / lower of two shafts
            off = (EQ_OFF if node.kind in HARPOON_KINDS + ("=",) else 0.085) * em
        if above is not None:
            x = (width - above.width) / 2
            span = _ink_span(strokes, x, x + above.width)  # sits on whatever ink is under it
            y_top = -span[0] if span else axis + off
            gap = (COND_GAP_CJK if cjk_up else COND_GAP) * em
            items.append((x, max(axis + off, y_top) + gap + above.descent, above))
        if below is not None:
            x = (width - below.width) / 2
            span = _ink_span(strokes, x, x + below.width)
            y_bot = -span[1] if span else axis - off
            gap = (COND_GAP_CJK if cjk_down else COND_GAP) * em
            items.append((x, min(axis - off, y_bot) - gap - below.ascent, below))
        return Placed(items, width=width)

    def varrow(self, node: MVArrow, style: Style) -> Node:
        em = style.em
        h = 0.72 * em
        x = 0.14 * em
        hw, hl = 0.1 * em, 0.16 * em
        if node.up:
            strokes = [[(x, 0.0), (x, -h)], [(x - hw, -h + hl), (x, -h), (x + hw, -h + hl)]]
        else:
            strokes = [[(x, -h), (x, 0.0)], [(x - hw, -hl), (x, 0.0), (x + hw, -hl)]]
        return StrokeNode(strokes, 0.32 * em, h, 0.0, role="arrow")

    def stack(self, node: MStack, style: Style) -> Node:
        em = style.em
        base = self.hlist(node.base, style)
        over = self.hlist(node.over, style.sup()) if node.over is not None else None
        under = self.hlist(node.under, style.sub()) if node.under is not None else None
        w = max(base.width, over.width if over else 0.0, under.width if under else 0.0)
        items = [((w - base.width) / 2, 0.0, base)]
        if over is not None:
            items.append(((w - over.width) / 2, base.ascent + 0.08 * em + over.descent, over))
        if under is not None:
            items.append(((w - under.width) / 2, -(base.descent + 0.08 * em + under.ascent), under))
        return Placed(items, width=w)

    def boxed(self, node: MBoxed, style: Style) -> Node:
        em = style.em
        body = self.hlist(node.body, style)
        pad = 0.18 * em
        x0, x1 = 0.0, body.width + 2 * pad
        y0, y1 = -(body.ascent + pad), body.descent + pad
        frame = StrokeNode([[(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]], x1, -y0, y1, role="frame")
        return Placed([(0.0, 0.0, frame), (pad, 0.0, body)], width=x1)
