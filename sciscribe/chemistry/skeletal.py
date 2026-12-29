r"""Restrained single-line skeletal formulas for common organic molecules (SCI-020).

Deliberately small - this is **not** a general SMILES layout engine:

* benzene rings (Kekulé or circle style) with substituents on positions 1-6
  (ortho / meta / para), cyclohexane;
* short zig-zag chains with heteroatom groups and simple branches;
* named molecules: phenol, toluene, benzoic acid, nitrobenzene, aniline,
  salicylic acid, aspirin, cyclohexane, ethanol, acetic acid, acetaldehyde,
  ethyl acetate;
* optional RDKit bridge (``smiles: ...``) used only when RDKit is installed:
  RDKit only supplies kekulized bond orders and 2-D coordinates
  (:func:`rdkit_mol_data`); the drawing itself is plain Python
  (:func:`mol_structure`) with the same conventions as the built-in set.

Anything else raises :class:`UnsupportedStructureError` with the supported
syntax - nothing is ever drawn by guessing.

Syntax (inside math, also inside ``\ce{...}`` next to reaction arrows)::

    \struct{aspirin}
    \struct{benzene; 1:OH, 2:COOH}          ring positions 1..6, 1 = top, clockwise
    \struct{benzene; circle; 1:NO2}         circle instead of Kekulé double bonds
    \struct{cyclohexane}
    \struct{chain: C-C(=O)-O-C-C}           zig-zag chain, '-' single / '=' double,
                                            '(...)' one branch atom on a vertex
    \struct{smiles: CC(=O)O}                only with RDKit installed
    \struct{smiles: c1ccc2ccccc2c1; circle} aromatic rings as circles (default Kekulé)

Geometry is built in the shared 1000-UPM y-down glyph grid: one bond is
``BOND`` units, ring angles are exactly 120°, the ring (or chain) centre sits
on the math axis so ``+`` signs and arrows line up with it, and atom labels
are written with the current font stack's single-line glyphs - the built-in
Latin set by default, an external font when one is stacked in front of it
(FONT-030, :func:`sciscribe.fonts.sources.label_glyph`); digits become
subscripts.  The result is a :class:`~sciscribe.fonts.glyph.Glyph` registered
under a private-use character - in the shared symbol set for the built-in
labels, in a per-document overlay of the stack otherwise - so the math
typesetter places it like any other symbol.
"""
from __future__ import annotations

import math
import re
import zlib
from dataclasses import dataclass, field

BOND = 600.0  # bond length in font units (1000 = 1 em): ring about 2.3x the label cap height
LABEL_SCALE = 0.78  # atom labels relative to normal text
SUB_SCALE = 0.62  # digit subscripts relative to the label
SUB_DROP = 150.0  # subscript baseline drop (font units before LABEL_SCALE)
LABEL_GAP = 55.0  # clearance between a bond end and its atom label
# QA2: at the default size (bond ~4.3 mm) and pen (0.42 mm) a line spacing of
# 0.18 BOND left ~0.35 mm of paper between the two lines of C=O - after the style
# jitter they read as one thick line.  Now 0.26 / 0.24 BOND: ~0.7 / ~0.6 mm of paper
# (the centred pair is a little wider: both of its lines jitter independently).
KEKULE_OFFSET = 0.24  # inner double-bond line: distance from the ring edge (x BOND)
KEKULE_TRIM = 0.16  # ... and shortened at both ends (x BOND)
DOUBLE_OFFSET = 0.13  # chain double bonds: half spacing of the two lines (x BOND)
CIRCLE_RATIO = 0.6  # inner circle radius / ring radius
SUBST_LEN = 0.8  # visible substituent bond (x BOND)
SIDE_BEARING = 60.0
PUA_BASE = 0xF0000  # supplementary private use area A
MAX_MOL_ATOMS = 60  # heavy atoms of a \struct{smiles: ...} drawing
CHARGE_SIZE = 0.34  # charge sign (+ / -) size relative to the label cap height
H_VGAP = 0.18  # gap between an atom symbol and hydrogens written above / below it (x cap height)
RDKIT_BOND = 1.5  # RDKit's 2-D bond length (only used to scale bond-less fragments)
H_LEFT_FIRST = {"O", "S", "Se", "Te", "F", "Cl", "Br", "I"}  # lone atoms: H2O, HCl ... but NH3, CH4
MIN_BOND_LINE = 0.2 * BOND  # a bond squeezed between two labels never vanishes
LABEL_BOND_LINE = 0.3 * BOND  # visible line wanted between two labels (N-O, O-O): room is made for it
MAX_STRETCH = 1.5  # ... by moving a terminal atom out, else by stretching the drawing at most this much

GROUPS = {  # group as written on the right / top / bottom -> mirrored form for the left side
    "OH": "HO", "COOH": "HOOC", "CHO": "OHC", "NO2": "O2N", "NH2": "H2N", "CH3": "H3C",
    "COOCH3": "H3COOC", "OCOCH3": "H3CCOO", "Cl": "Cl", "Br": "Br", "F": "F", "I": "I", "CN": "NC",
}

NAMED = {
    "benzene": "benzene",
    "phenol": "benzene; 1:OH",
    "toluene": "benzene; 1:CH3",
    "benzoic_acid": "benzene; 1:COOH",
    "nitrobenzene": "benzene; 1:NO2",
    "aniline": "benzene; 1:NH2",
    "salicylic_acid": "benzene; 1:COOH, 2:OH",
    "aspirin": "benzene; 1:COOH, 2:OCOCH3",
    "acetylsalicylic_acid": "benzene; 1:COOH, 2:OCOCH3",
    "methyl_benzoate": "benzene; 1:COOCH3",
    "cyclohexane": "cyclohexane",
    "ethanol": "chain: C-C-OH",
    "acetic_acid": "chain: C-C(=O)-OH",
    "acetaldehyde": "chain: C-C=O",
    "ethyl_acetate": "chain: C-C(=O)-O-C-C",
}
ALIASES = {"苯": "benzene", "苯酚": "phenol", "甲苯": "toluene", "苯甲酸": "benzoic_acid", "硝基苯": "nitrobenzene",
           "苯胺": "aniline", "水杨酸": "salicylic_acid", "阿司匹林": "aspirin", "乙酰水杨酸": "aspirin",
           "环己烷": "cyclohexane", "乙醇": "ethanol", "乙酸": "acetic_acid", "乙醛": "acetaldehyde",
           "乙酸乙酯": "ethyl_acetate"}

SYNTAX_HELP = ("supported: \\struct{name} with name in " + ", ".join(sorted(NAMED))
               + "; \\struct{benzene; [circle;] 1:OH, 2:COOH} with groups " + " ".join(sorted(GROUPS))
               + "; \\struct{cyclohexane}; \\struct{chain: C-C(=O)-O-C-C}; \\struct{smiles: ...[; circle]} needs RDKit")

Point = tuple[float, float]


class UnsupportedStructureError(ValueError):
    """The requested structure is outside the restrained built-in set (and RDKit is not available)."""


@dataclass
class Structure:
    """Skeletal geometry before it becomes a glyph (y down, arbitrary origin)."""

    lines: list[list[Point]] = field(default_factory=list)  # open polylines: bonds, double-bond lines
    loops: list[list[Point]] = field(default_factory=list)  # closed polylines: ring, inner circle
    labels: list[tuple[str, Point, str]] = field(default_factory=list)  # (text, attach point, side)
    core: tuple[float, float] = (0.0, 0.0)  # point placed on the math axis (ring centre / chain mid)
    atoms: dict[str, Point] = field(default_factory=dict)  # named reference points (for tests)
    meta: dict = field(default_factory=dict)
    marks: list[list[Point]] = field(default_factory=list)  # charge signs (+ / -) and their digits


# ----------------------------------------------------------------- helpers
def _unit(dx: float, dy: float) -> Point:
    n = math.hypot(dx, dy)
    return (dx / n, dy / n)


def ring_vertex(k: int, r: float = BOND, centre: Point = (0.0, 0.0)) -> Point:
    """Vertex ``k`` (1..6) of a pointy-top hexagon: 1 = top, then clockwise."""
    a = math.radians(90.0 - 60.0 * (k - 1))
    return (centre[0] + r * math.cos(a), centre[1] - r * math.sin(a))


def _label_parts(text: str):
    """[(char, is_subscript)] - digits after a letter become subscripts."""
    return [(c, c.isdigit() and i > 0) for i, c in enumerate(text)]


def _label_layout(text: str):
    """Strokes of ``text`` written left to right on baseline y = 0 (y down), plus
    the ink box of every character: ([strokes], [(char, (x0, y0, x1, y1))])."""
    from ..fonts import BASELINE, latin_set
    from ..fonts.sources import label_glyph  # FONT-030: the current font stack, else the built-in Latin

    lat = latin_set()
    parts = _label_parts(text)
    glyphs = [label_glyph(ch) for ch, _ in parts]
    builtin = all(g is not None and g is lat.get(ch) for g, (ch, _) in zip(glyphs, parts))
    hit = _LAYOUT_CACHE.get((text, id(lat))) if builtin else None  # only built-in labels are shared
    if hit is not None:
        return hit
    pen = 0.0
    strokes, boxes = [], []
    for g, (ch, sub) in zip(glyphs, parts):
        if g is None:
            raise UnsupportedStructureError(f"no single-line glyph for {ch!r} in label {text!r}")
        k = LABEL_SCALE * (SUB_SCALE if sub else 1.0)
        dy = SUB_DROP * LABEL_SCALE if sub else 0.0
        pts_all = []
        for s in g.strokes:
            pts = [(pen + x * k, (y - BASELINE) * k + dy) for x, y in s]
            strokes.append(pts)
            pts_all.extend(pts)
        if pts_all:
            xs, ys = [p[0] for p in pts_all], [p[1] for p in pts_all]
            boxes.append((ch, (min(xs), min(ys), max(xs), max(ys))))
        else:
            boxes.append((ch, (pen, -100.0, pen + g.advance * k, 0.0)))
        pen += g.advance * k + (8.0 if sub else 25.0) * LABEL_SCALE
    if builtin:
        _LAYOUT_CACHE[(text, id(lat))] = (strokes, boxes)  # callers never mutate the cached lists
    return strokes, boxes


_LAYOUT_CACHE: dict = {}


def _element_groups(boxes):
    """Group label characters into element symbols: an uppercase letter plus the lowercase letters after it."""
    groups, in_symbol = [], False
    for c, b in boxes:
        if c.isupper():
            groups.append([b])
            in_symbol = True
        elif c.islower() and in_symbol:
            groups[-1].append(b)
        else:
            in_symbol = False
    return groups


def _attach_box(text: str, side: str):
    """Ink box of the attaching element symbol ('O', 'N', 'Cl'): the first symbol of the label, or the
    last one on the left side ('HO', 'H2N', 'HOOC')."""
    _, boxes = _label_layout(text)
    g = _element_groups(boxes)
    g = g[-1] if side == "left" else g[0]
    return (min(b[0] for b in g), min(b[1] for b in g), max(b[2] for b in g), max(b[3] for b in g))


def _gap(text: str, side: str, u: Point) -> float:
    """Distance from the label anchor back along the bond direction ``u`` to clear the attaching letter."""
    x0, y0, x1, y1 = _attach_box(text, side)
    hw, hh = (x1 - x0) / 2, (y1 - y0) / 2
    tx = hw / abs(u[0]) if abs(u[0]) > 1e-9 else math.inf
    ty = hh / abs(u[1]) if abs(u[1]) > 1e-9 else math.inf
    return min(tx, ty) + LABEL_GAP


def _side_of(u: Point) -> str:
    return "right" if u[0] > 0.2 else ("left" if u[0] < -0.2 else "right")


# ----------------------------------------------------------------- rings
def ring_structure(substituents: dict[int, str] | None = None, aromatic: bool = True,
                   circle: bool = False) -> Structure:
    st = Structure()
    verts = [ring_vertex(k) for k in range(1, 7)]
    for k, v in enumerate(verts, 1):
        st.atoms[f"r{k}"] = v
    st.loops.append(verts + [verts[0]])
    if aromatic and circle:
        rr = CIRCLE_RATIO * BOND
        n = 36
        st.loops.append([(rr * math.cos(2 * math.pi * i / n), rr * math.sin(2 * math.pi * i / n)) for i in range(n + 1)])
    elif aromatic:
        for a, b in ((0, 1), (2, 3), (4, 5)):  # edges 1-2, 3-4, 5-6
            (ax, ay), (bx, by) = verts[a], verts[b]
            ux, uy = _unit(bx - ax, by - ay)
            mx, my = (ax + bx) / 2, (ay + by) / 2
            nx, ny = _unit(-mx, -my)  # towards the centre
            d, t = KEKULE_OFFSET * BOND, KEKULE_TRIM * BOND
            st.lines.append([(ax + nx * d + ux * t, ay + ny * d + uy * t), (bx + nx * d - ux * t, by + ny * d - uy * t)])
    for pos, group in sorted((substituents or {}).items()):
        if pos not in range(1, 7):
            raise UnsupportedStructureError(f"ring position {pos} out of range 1..6")
        if group not in GROUPS:
            raise UnsupportedStructureError(f"unsupported substituent {group!r}; {SYNTAX_HELP}")
        v = verts[pos - 1]
        u = _unit(v[0], v[1])  # radial, outwards
        side = _side_of(u)
        text = GROUPS[group] if side == "left" else group
        gap = _gap(text, side, u)
        p = (v[0] + u[0] * (SUBST_LEN * BOND + gap), v[1] + u[1] * (SUBST_LEN * BOND + gap))
        st.lines.append([v, (p[0] - u[0] * gap, p[1] - u[1] * gap)])
        st.labels.append((text, p, side))
        st.atoms[f"s{pos}"] = p
    st.core = (0.0, 0.0)
    st.meta = {"kind": "ring", "aromatic": aromatic, "circle": circle, "substituents": dict(substituents or {})}
    return st


# ----------------------------------------------------------------- chains
_ATOM = r"[A-Z][a-z]?\d*(?:[A-Z][a-z]?\d*)*"
_CHAIN_TOKEN = re.compile(rf"\s*(?:(?P<bond>[-=])|(?P<atom>{_ATOM})|(?P<branch>\((?P<bb>[-=]?)(?P<ba>{_ATOM})\)))")
_CARBON = re.compile(r"^C(H\d?)?$")


def parse_chain(src: str):
    """'C-C(=O)-OH' -> [(atom, bond_to_previous, [(branch_bond, branch_atom)])]."""
    out, bond, pos = [], None, 0
    src = src.strip()
    while pos < len(src):
        m = _CHAIN_TOKEN.match(src, pos)
        if not m or m.end() == pos:
            raise UnsupportedStructureError(f"cannot parse chain {src!r} near {src[pos:]!r}; {SYNTAX_HELP}")
        pos = m.end()
        if m.group("bond"):
            if bond is not None or not out:
                raise UnsupportedStructureError(f"misplaced bond in chain {src!r}")
            bond = m.group("bond")
        elif m.group("atom"):
            if out and bond is None:
                raise UnsupportedStructureError(f"missing bond before {m.group('atom')!r} in chain {src!r}")
            out.append((m.group("atom"), bond or "-", []))
            bond = None
        else:
            if not out:
                raise UnsupportedStructureError(f"branch before the first atom in chain {src!r}")
            out[-1][2].append((m.group("bb") or "-", m.group("ba")))
    if bond is not None or not out:
        raise UnsupportedStructureError(f"chain {src!r} ends with a bond or is empty")
    if len(out) > 12:
        raise UnsupportedStructureError("chains longer than 12 atoms are outside the built-in set")
    return out


def _is_carbon(atom: str) -> bool:
    return bool(_CARBON.match(atom))


def chain_structure(src: str) -> Structure:
    atoms = parse_chain(src)
    st = Structure()
    up = (math.cos(math.radians(30)), -math.sin(math.radians(30)))
    down = (up[0], -up[1])
    pts: list[Point] = [(0.0, 0.0)]
    for i in range(1, len(atoms)):
        d = up if i % 2 == 1 else down
        pts.append((pts[-1][0] + d[0] * BOND, pts[-1][1] + d[1] * BOND))
    nodes = []  # (point, label or None, side)
    for i, (atom, _, _) in enumerate(atoms):
        nodes.append((pts[i], None if _is_carbon(atom) else atom, "right"))
        st.atoms[f"a{i}"] = pts[i]

    def bond(p: Point, q: Point, kind: str, lab_p, lab_q):
        u = _unit(q[0] - p[0], q[1] - p[1])
        a, b = p, q
        if lab_p:
            g = _gap(lab_p, "right", u)
            a = (p[0] + u[0] * g, p[1] + u[1] * g)
        if lab_q:
            g = _gap(lab_q, "right", u)
            b = (q[0] - u[0] * g, q[1] - u[1] * g)
        if kind == "=":
            o = DOUBLE_OFFSET * BOND
            nx, ny = -u[1], u[0]
            st.lines.append([(a[0] + nx * o, a[1] + ny * o), (b[0] + nx * o, b[1] + ny * o)])
            st.lines.append([(a[0] - nx * o, a[1] - ny * o), (b[0] - nx * o, b[1] - ny * o)])
        else:
            st.lines.append([a, b])

    for i in range(1, len(atoms)):
        bond(pts[i - 1], pts[i], atoms[i][1], nodes[i - 1][1], nodes[i][1])
    for i, (atom, _, branches) in enumerate(atoms):
        for j, (bk, ba) in enumerate(branches):
            if j > 0:
                raise UnsupportedStructureError("only one branch per chain atom is supported")
            if i == 0:
                d = (-up[0], up[1])
            elif i == len(atoms) - 1 and len(atoms) > 1:
                d = up if i % 2 == 0 else down
            else:
                d = (0.0, -1.0) if i % 2 == 1 else (0.0, 1.0)
            q = (pts[i][0] + d[0] * BOND, pts[i][1] + d[1] * BOND)
            lab = None if _is_carbon(ba) else ba
            bond(pts[i], q, bk, nodes[i][1], lab)
            if lab:
                nodes.append((q, lab, "right"))
            st.atoms[f"b{i}"] = q
    for p, lab, side in nodes:
        if lab:
            st.labels.append((lab, p, side))
    ys = [p[1] for p in pts]
    xs = [p[0] for p in pts]
    st.core = ((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2)
    st.meta = {"kind": "chain", "atoms": [a for a, _, _ in atoms]}
    return st


# ----------------------------------------------------------------- molecules from plain data
@dataclass(frozen=True)
class MolAtom:
    """One atom of a 2-D molecule drawing, in molfile / RDKit convention (y up, any scale)."""

    symbol: str
    pos: Point
    hs: int = 0  # attached hydrogens, written next to the atom's label
    charge: int = 0  # formal charge, drawn as a small + / - at the label's upper right


@dataclass(frozen=True)
class MolBond:
    a: int
    b: int
    order: int = 1  # 1, 2 or 3: aromatic rings arrive kekulized


_H_DIRS = {"right": (1.0, 0.0), "left": (-1.0, 0.0), "down": (0.0, 1.0), "up": (0.0, -1.0)}


def _dist_point_line(p: Point, a: Point, b: Point) -> float:
    return abs((b[0] - a[0]) * (a[1] - p[1]) - (a[0] - p[0]) * (b[1] - a[1])) / math.dist(a, b)


def _ray_exit(o: Point, u: Point, hw: float, hh: float) -> float:
    """Distance along ``u`` from ``o`` (relative to a box centred on the origin, half sizes ``hw`` x ``hh``)
    to where the ray leaves the box; 0 if the ray misses the box or has already left it."""
    t0, t1 = -math.inf, math.inf
    for oi, ui, h in ((o[0], u[0], hw), (o[1], u[1], hh)):
        if abs(ui) < 1e-12:
            if abs(oi) > h:
                return 0.0
            continue
        a, b = sorted(((-h - oi) / ui, (h - oi) / ui))
        t0, t1 = max(t0, a), min(t1, b)
    return t1 if t0 <= t1 and t1 > 0 else 0.0


def _segment_hits_box(a: Point, b: Point, box, pad: float = 0.0) -> bool:
    """Does segment a-b touch the axis-aligned ``box`` (x0, y0, x1, y1) grown by ``pad``?"""
    t0, t1 = 0.0, 1.0
    for ai, di, lo, hi in ((a[0], b[0] - a[0], box[0] - pad, box[2] + pad),
                           (a[1], b[1] - a[1], box[1] - pad, box[3] + pad)):
        if abs(di) < 1e-12:
            if ai < lo or ai > hi:
                return False
            continue
        lo_t, hi_t = sorted(((lo - ai) / di, (hi - ai) / di))
        t0, t1 = max(t0, lo_t), min(t1, hi_t)
        if t0 > t1:
            return False
    return True


def _grow(b, pad: float):
    return (b[0] - pad, b[1] - pad, b[2] + pad, b[3] + pad)


def _boxes_overlap(a, b) -> bool:
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def _union(boxes):
    return (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))


def _h_candidates(symbol: str, dirs: list[Point]) -> list[str]:
    """Where to write an atom's hydrogens, best first: away from its bonds, horizontal when that is free."""
    if not dirs:  # lone atom: H2O, H2S, HCl ... but NH3, CH4
        return ["left", "right", "down", "up"] if symbol in H_LEFT_FIRST else ["right", "left", "down", "up"]

    def clearance(name):
        v = _H_DIRS[name]
        return min(math.degrees(math.acos(max(-1.0, min(1.0, v[0] * d[0] + v[1] * d[1])))) for d in dirs)

    names = list(_H_DIRS)  # ties keep right, left, down, up
    if len(dirs) == 1:  # terminal atom: OH when the bond comes from the left or straight below / above, else HO
        first = "left" if dirs[0][0] > 0.2 else "right"
        return [first] + sorted((n for n in names if n != first), key=lambda n: -clearance(n))
    return sorted(names, key=lambda n: -round(clearance(n), 6))


def _h_labels(symbol: str, hpart: str, p: Point, where: str) -> list[tuple[str, Point, str]]:
    """Label tuples for an atom symbol with its hydrogens on side ``where`` (symbol centred on ``p``)."""
    if where == "right":
        return [(symbol + hpart, p, "right")]
    if where == "left":
        return [(hpart + symbol, p, "left")]
    _, y0, _, y1 = _attach_box(symbol, "right")
    _, hy0, _, hy1 = _attach_box(hpart, "right")
    dy = (y1 - y0) / 2 + H_VGAP * (y1 - y0) + (hy1 - hy0) / 2
    return [(symbol, p, "right"), (hpart, (p[0], p[1] + dy if where == "down" else p[1] - dy), "right")]


def _charge_strokes(charge: int, centre: Point, size: float) -> tuple[list[list[Point]], tuple]:
    """Strokes of a charge mark ('+', '-', '2+', ...) centred on ``centre``, and its box."""
    from ..fonts import BASELINE
    from ..fonts.sources import label_glyph

    cx, cy = centre
    digit = str(abs(charge)) if abs(charge) > 1 else ""
    strokes, dw = [], 0.0
    if digit:
        g = label_glyph(digit)
        k = size / 520.0  # digit about as tall as the sign
        pts = [(x * k, (y - BASELINE) * k) for st_ in g.strokes for x, y in st_]
        x0, x1 = min(q[0] for q in pts), max(q[0] for q in pts)
        y0, y1 = min(q[1] for q in pts), max(q[1] for q in pts)
        dw = (x1 - x0) + 0.25 * size
    w = size + dw
    left = cx - w / 2
    if digit:
        dx, dy = left - x0, cy - (y0 + y1) / 2
        strokes += [[(x * k + dx, (y - BASELINE) * k + dy) for x, y in st_] for st_ in g.strokes]
    sx = left + dw + size / 2
    strokes.append([(sx - size / 2, cy), (sx + size / 2, cy)])
    if charge > 0:
        strokes.append([(sx, cy - size / 2), (sx, cy + size / 2)])
    return strokes, (left, cy - size / 2, left + w, cy + size / 2)


def mol_structure(atoms, bonds, rings=(), aromatic=(), circle: bool = False) -> Structure:
    """Skeletal drawing of a molecule given as plain data - no RDKit needed.

    ``atoms``: :class:`MolAtom` (or ``(symbol, (x, y), hs, charge)``) in y-up coordinates of any scale
    (the median bond becomes ``BOND``); ``bonds``: :class:`MolBond` (or ``(a, b, order)``) with
    kekulized orders 1-3; ``rings``: atom-index cycles in ring order; ``aromatic``: one flag per ring,
    used by ``circle``.  Conventions follow the built-in set: carbons are bare vertices, every other
    atom has its element symbol centred on the atom with the hydrogens on the side away from its
    bonds and a formal charge at the upper right; bonds stop short of labels; a ring double bond is
    an inner line towards the ring centre, trimmed at both ends (``KEKULE_OFFSET`` / ``KEKULE_TRIM``);
    a double bond to a terminal atom (C=O) is a centred pair; other double bonds put their second
    line on the side of their substituents; a triple bond is three lines."""
    atoms = [a if isinstance(a, MolAtom) else MolAtom(*a) for a in atoms]
    bonds = [b if isinstance(b, MolBond) else MolBond(*b) for b in bonds]
    n = len(atoms)
    if not n:
        raise UnsupportedStructureError("empty molecule")
    if n > MAX_MOL_ATOMS:
        raise UnsupportedStructureError(f"molecules with more than {MAX_MOL_ATOMS} heavy atoms are outside the drawable set")
    for a in atoms:
        if abs(a.charge) > 3 or not 0 <= a.hs <= 4:
            raise UnsupportedStructureError(f"atom {a.symbol} with charge {a.charge:+d} and {a.hs} H is not supported")
    nbr: list[list[int]] = [[] for _ in atoms]
    order: dict[frozenset, int] = {}
    for b in bonds:
        if not (0 <= b.a < n and 0 <= b.b < n) or b.a == b.b:
            raise UnsupportedStructureError(f"bond {b.a}-{b.b} does not join two atoms of the molecule")
        if b.order not in (1, 2, 3):
            raise UnsupportedStructureError(f"bond order {b.order} is not supported (1, 2 or 3)")
        key = frozenset((b.a, b.b))
        if key in order:
            raise UnsupportedStructureError(f"bond {b.a}-{b.b} given twice")
        order[key] = b.order
        nbr[b.a].append(b.b)
        nbr[b.b].append(b.a)
    seen_atoms, todo = {0}, [0]
    while todo:
        for j in nbr[todo.pop()]:
            if j not in seen_atoms:
                seen_atoms.add(j)
                todo.append(j)
    if len(seen_atoms) < n:
        raise UnsupportedStructureError(
            "disconnected molecule (SMILES with '.'): write each fragment as its own \\struct{...}, or ions with \\ce{...}")
    lengths = sorted(math.dist(atoms[b.a].pos, atoms[b.b].pos) for b in bonds)
    if lengths:
        m = len(lengths) // 2
        med = lengths[m] if len(lengths) % 2 else (lengths[m - 1] + lengths[m]) / 2
    else:
        med = RDKIT_BOND
    if med < 1e-9:
        raise UnsupportedStructureError("degenerate 2-D coordinates (zero-length bonds)")
    k = BOND / med
    P = [(a.pos[0] * k, -a.pos[1] * k) for a in atoms]  # glyph grid: y down
    for b in bonds:
        if math.dist(P[b.a], P[b.b]) < 0.2 * BOND:
            raise UnsupportedStructureError(f"bond {b.a}-{b.b} is too short in the 2-D coordinates")
    labelled = [a.symbol != "C" or not nbr[i] for i, a in enumerate(atoms)]
    half: dict[int, tuple[float, float]] = {}  # label box (element symbol + LABEL_GAP) half sizes
    for i, a in enumerate(atoms):
        if labelled[i]:
            x0, y0, x1, y1 = _attach_box(a.symbol, "right")
            half[i] = ((x1 - x0) / 2 + LABEL_GAP, (y1 - y0) / 2 + LABEL_GAP)
    stretch = 1.0  # labels keep their size, so a bond between two labels (nitro N-O) needs a longer bond
    for b in bonds:
        if b.a not in half or b.b not in half:
            continue
        u = _unit(P[b.b][0] - P[b.a][0], P[b.b][1] - P[b.a][1])
        want = _ray_exit((0.0, 0.0), u, *half[b.a]) + _ray_exit((0.0, 0.0), (-u[0], -u[1]), *half[b.b]) + LABEL_BOND_LINE
        have = math.dist(P[b.a], P[b.b])
        if want <= have:
            continue
        ends = [x for x in (b.b, b.a) if len(nbr[x]) == 1]
        if ends:  # terminal atom: move it out along its bond
            x = ends[0]
            y = b.a if x == b.b else b.b
            v = _unit(P[x][0] - P[y][0], P[x][1] - P[y][1])
            P[x] = (P[y][0] + v[0] * want, P[y][1] + v[1] * want)
        else:
            stretch = max(stretch, min(MAX_STRETCH, want / have))
    if stretch > 1.0:
        P = [(x * stretch, y * stretch) for x, y in P]

    def segment(i: int, j: int, off: float = 0.0, nrm: Point = (0.0, 0.0), trim: float = 0.0):
        """Bond line i-j shifted by ``off`` along ``nrm``, trimmed by ``trim`` and out of both label boxes."""
        p, q = P[i], P[j]
        u = _unit(q[0] - p[0], q[1] - p[1])
        o = (nrm[0] * off, nrm[1] * off)
        s0 = max(trim, _ray_exit(o, u, *half[i]) if i in half else 0.0)
        s1 = max(trim, _ray_exit(o, (-u[0], -u[1]), *half[j]) if j in half else 0.0)
        room = math.dist(p, q) - MIN_BOND_LINE
        if s0 + s1 > room:  # two labels close together: keep a short visible bond rather than none
            s0, s1 = s0 * room / (s0 + s1), s1 * room / (s0 + s1)
        return [(p[0] + o[0] + u[0] * s0, p[1] + o[1] + u[1] * s0), (q[0] + o[0] - u[0] * s1, q[1] + o[1] - u[1] * s1)]

    rings = [tuple(r) for r in rings]
    aromatic = list(aromatic) + [False] * (len(rings) - len(aromatic))
    edge_rings: dict[frozenset, list[int]] = {}
    for ri, r in enumerate(rings):
        if len(r) < 3:
            raise UnsupportedStructureError(f"ring {r} has fewer than 3 atoms")
        for t in range(len(r)):
            e = frozenset((r[t], r[(t + 1) % len(r)]))
            if e not in order:
                raise UnsupportedStructureError(f"ring {r} is not closed by bonds")
            edge_rings.setdefault(e, []).append(ri)
    doubles = [sum(order[frozenset((r[t], r[(t + 1) % len(r)]))] == 2 for t in range(len(r))) for r in rings]
    centre = [(sum(P[i][0] for i in r) / len(r), sum(P[i][1] for i in r) / len(r)) for r in rings]
    radius: dict[int, float] = {}
    for ri, r in enumerate(rings):
        if not (circle and aromatic[ri]):
            continue
        c = centre[ri]
        inr = min(_dist_point_line(c, P[r[t]], P[r[(t + 1) % len(r)]]) for t in range(len(r)))
        full = CIRCLE_RATIO / math.cos(math.radians(30.0)) * inr  # hexagon: exactly CIRCLE_RATIO * BOND
        rad = full
        for i in r:  # keep the circle out of ring atoms' label boxes (pyridine N, ...)
            if i in half:
                dx = max(abs(c[0] - P[i][0]) - half[i][0], 0.0)
                dy = max(abs(c[1] - P[i][1]) - half[i][1], 0.0)
                rad = min(rad, math.hypot(dx, dy))
        if rad >= 0.55 * full:  # otherwise this ring keeps its Kekulé double bonds
            radius[ri] = rad
    circled = set(radius)

    st = Structure()
    d_in, t_in, o2 = KEKULE_OFFSET * BOND, KEKULE_TRIM * BOND, DOUBLE_OFFSET * BOND
    for b in bonds:
        e = frozenset((b.a, b.b))
        p, q = P[b.a], P[b.b]
        u = _unit(q[0] - p[0], q[1] - p[1])
        nrm = (-u[1], u[0])
        mid = ((p[0] + q[0]) / 2, (p[1] + q[1]) / 2)
        in_rings = edge_rings.get(e, [])
        plain = [ri for ri in in_rings if ri not in circled]  # rings that still show Kekulé double bonds
        bo = 1 if b.order == 2 and in_rings and not plain else b.order  # only circled rings: the circle says it
        if bo == 1:
            lines = [segment(b.a, b.b)]
        elif bo == 3:
            lines = [segment(b.a, b.b, off, nrm) for off in (0.0, 2 * o2, -2 * o2)]
        else:
            side = 0.0
            if in_rings:  # inner line towards the centre of the (uncircled) ring that holds most double bonds
                ri = max(plain, key=lambda r: (doubles[r], len(rings[r]) == 6, -r))
                c = centre[ri]
                side = 1.0 if (c[0] - mid[0]) * nrm[0] + (c[1] - mid[1]) * nrm[1] > 0 else -1.0
            elif len(nbr[b.a]) > 1 and len(nbr[b.b]) > 1:  # chain double bond: towards its substituents
                sub = sum((P[x][0] - mid[0]) * nrm[0] + (P[x][1] - mid[1]) * nrm[1]
                          for i, j in ((b.a, b.b), (b.b, b.a)) for x in nbr[i] if x != j)
                side = 0.0 if abs(sub) < 0.05 * BOND else math.copysign(1.0, sub)
            if side:
                lines = [segment(b.a, b.b), segment(b.a, b.b, side * d_in, nrm, t_in)]
            else:  # to a terminal atom (C=O) or balanced: centred pair
                lines = [segment(b.a, b.b, o2, nrm), segment(b.a, b.b, -o2, nrm)]
        st.lines.extend(lines)
    for ri in sorted(circled):
        c, rad = centre[ri], radius[ri]
        st.loops.append([(c[0] + rad * math.cos(2 * math.pi * i / 36), c[1] + rad * math.sin(2 * math.pi * i / 36))
                         for i in range(37)])

    segs = list(st.lines)

    def free(boxes, pad: float, others=()) -> bool:
        return (not any(_segment_hits_box(sg[0], sg[1], bx, pad) for sg in segs for bx in boxes)
                and not any(_boxes_overlap(_grow(bx, pad), ob) for bx in boxes for ob in others))

    taken: list[tuple] = []  # placed label character boxes, then charge marks
    mains: dict[int, tuple] = {}  # atom -> ink box of its main label (symbol with horizontal H)
    for i, a in enumerate(atoms):
        if not labelled[i]:
            continue
        p = P[i]
        hpart = ("H" + (str(a.hs) if a.hs > 1 else "")) if a.hs else ""
        if not hpart:
            labs = [(a.symbol, p, "right")]
        else:
            dirs = [_unit(P[j][0] - p[0], P[j][1] - p[1]) for j in nbr[i]]
            cands = _h_candidates(a.symbol, dirs)
            labs = None
            for where in cands:
                trial = _h_labels(a.symbol, hpart, p, where)
                placed = [bx for _, bx in _placed_boxes(trial)]
                hboxes = placed[:len(placed) - len(a.symbol)] if where == "left" else placed[len(a.symbol):]
                if free(hboxes, LABEL_GAP / 2, taken):
                    labs = trial
                    break
            labs = labs or _h_labels(a.symbol, hpart, p, cands[0])
        st.labels.extend(labs)
        taken.extend(bx for _, bx in _placed_boxes(labs))
        mains[i] = _union([bx for _, bx in _placed_boxes(labs[:1])])

    up_right = math.radians(-45.0)  # y down
    for i, a in enumerate(atoms):
        if not a.charge:
            continue
        p = P[i]
        dirs = [_unit(P[j][0] - p[0], P[j][1] - p[1]) for j in nbr[i]]
        _, cy0, _, cy1 = _attach_box(a.symbol if labelled[i] else "C", "right")
        cap = cy1 - cy0
        size = CHARGE_SIZE * cap
        w = size * (2.0 if abs(a.charge) > 1 else 1.0)
        main = mains.get(i)
        spots = []
        if main is not None:  # textbook place: upper right of the label
            spots.append((main[2] + 0.12 * cap + w / 2, main[1] + 0.15 * cap))
        if dirs:  # else: the middle of the widest gap between its bonds (ties: nearest the upper right)
            angs = sorted(math.atan2(d[1], d[0]) for d in dirs)
            gaps = [((angs[(t + 1) % len(angs)] - angs[t]) % (2 * math.pi)) or 2 * math.pi for t in range(len(angs))]
            mids = [angs[t] + gaps[t] / 2 for t in range(len(angs))]
            order_ = sorted(range(len(angs)), key=lambda t: (-round(gaps[t], 6),
                                                              abs((mids[t] - up_right + math.pi) % (2 * math.pi) - math.pi)))
            for t in order_:
                v = (math.cos(mids[t]), math.sin(mids[t]))
                if main is None:  # bare carbon vertex
                    r = 0.34 * BOND
                else:
                    cx, cy = (main[0] + main[2]) / 2, (main[1] + main[3]) / 2
                    r = _ray_exit((p[0] - cx, p[1] - cy), v, (main[2] - main[0]) / 2, (main[3] - main[1]) / 2)
                    r += 0.12 * cap + max(w, size) / 2
                spots.append((p[0] + v[0] * r, p[1] + v[1] * r))
        if main is not None:
            spots += [(main[0] - 0.12 * cap - w / 2, main[1] + 0.15 * cap),
                      (main[2] + 0.12 * cap + w / 2, main[3] - 0.15 * cap),
                      (main[0] - 0.12 * cap - w / 2, main[3] - 0.15 * cap)]
        elif not dirs:
            spots.append((p[0] + 0.34 * BOND * math.cos(up_right), p[1] + 0.34 * BOND * math.sin(up_right)))
        best = None
        for c in spots:
            strokes, box = _charge_strokes(a.charge, c, size)
            if free([box], LABEL_GAP / 2, taken):
                best = (strokes, box)
                break
        strokes, box = best or _charge_strokes(a.charge, spots[0], size)
        st.marks.extend(strokes)
        taken.append(box)

    for i, q in enumerate(P):
        st.atoms[f"m{i}"] = q
    ring_atoms = sorted({i for r in rings for i in r})
    ref = ring_atoms or [i for i, a in enumerate(atoms) if a.symbol == "C"] or list(range(n))
    xs, ys = [P[i][0] for i in ref], [P[i][1] for i in ref]
    st.core = ((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2)  # ring system (else skeleton) on the math axis
    st.meta = {"kind": "molecule", "rings": len(rings), "circle": bool(circled)}
    return st


# ----------------------------------------------------------------- RDKit bridge (optional)
def rdkit_mol_data(smiles: str):
    """SMILES -> (atoms, bonds, rings, aromatic) for :func:`mol_structure`, using RDKit only for
    parsing, kekulized bond orders, ring perception and canonical 2-D coordinates."""
    try:
        from rdkit import Chem, rdBase  # type: ignore
        from rdkit.Chem import rdDepictor  # type: ignore
    except ImportError:
        raise UnsupportedStructureError(
            f"\\struct{{smiles: {smiles}}} needs RDKit (pip install rdkit); the offline built-in set is: {SYNTAX_HELP}") from None
    block = getattr(rdBase, "BlockLogs", None)
    guard = block() if block else None  # keep RDKit's parse errors off stderr: we raise our own
    try:
        mol = Chem.MolFromSmiles(smiles)
    finally:
        del guard
    if mol is None:
        raise UnsupportedStructureError(f"RDKit could not parse SMILES {smiles!r}")
    if mol.GetNumAtoms() > MAX_MOL_ATOMS:
        raise UnsupportedStructureError(f"molecules with more than {MAX_MOL_ATOMS} heavy atoms are outside the drawable set")
    for atom in mol.GetAtoms():
        where = f"{atom.GetSymbol()} (atom {atom.GetIdx() + 1}) in {smiles!r}"
        if atom.GetAtomicNum() == 0:
            raise UnsupportedStructureError(f"dummy / query atom {where} is not supported")
        if atom.GetIsotope():
            raise UnsupportedStructureError(f"isotope label on {where} is not supported")
        if atom.GetChiralTag() != Chem.ChiralType.CHI_UNSPECIFIED:
            raise UnsupportedStructureError(
                f"stereo centre (@ / @@) at {where} needs wedge bonds, which are not supported; write the SMILES without @")
        if atom.GetNumRadicalElectrons():
            raise UnsupportedStructureError(f"radical on {where} is not supported")
    kinds = {Chem.BondType.SINGLE: 1, Chem.BondType.DOUBLE: 2, Chem.BondType.TRIPLE: 3, Chem.BondType.AROMATIC: 0}
    for bond in mol.GetBonds():
        if bond.GetBondType() not in kinds:
            raise UnsupportedStructureError(f"bond type {bond.GetBondType()} in {smiles!r} is not supported")
    rings = [tuple(r) for r in mol.GetRingInfo().AtomRings()]
    aromatic = [all(mol.GetBondBetweenAtoms(r[t], r[(t + 1) % len(r)]).GetIsAromatic() for t in range(len(r)))
                for r in rings]
    try:
        Chem.Kekulize(mol, clearAromaticFlags=True)
    except Exception as exc:  # pragma: no cover - sanitised SMILES always kekulize
        raise UnsupportedStructureError(f"RDKit could not kekulize {smiles!r}: {exc}") from None
    rdDepictor.Compute2DCoords(mol, canonOrient=True)
    conf = mol.GetConformer()
    atoms = []
    for atom in mol.GetAtoms():
        pos = conf.GetAtomPosition(atom.GetIdx())
        atoms.append(MolAtom(atom.GetSymbol(), (pos.x, pos.y), atom.GetTotalNumHs(), atom.GetFormalCharge()))
    bonds = [MolBond(b.GetBeginAtomIdx(), b.GetEndAtomIdx(), kinds[b.GetBondType()]) for b in mol.GetBonds()]
    return atoms, bonds, rings, aromatic


def smiles_structure(smiles: str, circle: bool = False) -> Structure:
    """``\\struct{smiles: ...}``: RDKit supplies the data, :func:`mol_structure` draws it."""
    atoms, bonds, rings, aromatic = rdkit_mol_data(smiles)
    st = mol_structure(atoms, bonds, rings, aromatic, circle=circle)
    st.meta = {"kind": "smiles", "smiles": smiles, "circle": circle, "rings": len(rings)}
    return st


# ----------------------------------------------------------------- spec parsing
def normalise_spec(spec: str) -> str:
    s = " ".join(spec.strip().split())
    key = s.lower().replace(" ", "_").replace("-", "_")
    if s in ALIASES:
        return NAMED[ALIASES[s]]
    if key in NAMED:
        return NAMED[key]
    return s


def build_structure(spec: str) -> Structure:
    """Spec string (see module docstring) -> :class:`Structure`; raises UnsupportedStructureError."""
    s = normalise_spec(spec)
    low = s.lower()
    if low.startswith("smiles:"):
        smi, *opts = [part.strip() for part in s.split(":", 1)[1].split(";")]
        circle = False
        for opt in filter(None, opts):
            if opt.lower() not in ("circle", "kekule"):
                raise UnsupportedStructureError(f"unknown option {opt!r} in {spec!r} (smiles options: circle, kekule)")
            circle = opt.lower() == "circle"
        if not smi:
            raise UnsupportedStructureError(f"empty SMILES in {spec!r}; {SYNTAX_HELP}")
        return smiles_structure(smi, circle=circle)
    if low.startswith("chain:"):
        return chain_structure(s.split(":", 1)[1])
    parts = [p.strip() for p in s.split(";") if p.strip()]
    if not parts:
        raise UnsupportedStructureError(f"empty structure; {SYNTAX_HELP}")
    head = parts[0].lower()
    if head not in ("benzene", "cyclohexane"):
        raise UnsupportedStructureError(f"unsupported structure {spec!r}; {SYNTAX_HELP}")
    circle = False
    subs: dict[int, str] = {}
    for p in parts[1:]:
        if p.lower() in ("circle", "kekule"):
            circle = p.lower() == "circle"
            continue
        for item in p.split(","):
            item = item.strip()
            m = re.fullmatch(r"(\d)\s*:\s*([A-Za-z0-9]+)", item)
            if not m:
                raise UnsupportedStructureError(f"cannot parse substituent {item!r} in {spec!r}; {SYNTAX_HELP}")
            pos = int(m.group(1))
            if pos in subs:
                raise UnsupportedStructureError(f"ring position {pos} given twice in {spec!r}")
            subs[pos] = m.group(2)
    if head == "cyclohexane" and subs:
        raise UnsupportedStructureError("substituted cyclohexane is outside the built-in set")
    return ring_structure(subs, aromatic=head == "benzene", circle=circle)


# ----------------------------------------------------------------- glyph
def _label_offset(text: str, anchor: Point, side: str) -> Point:
    """Shift that puts the centre of the label's attaching element symbol on ``anchor``."""
    bx0, by0, bx1, by1 = _attach_box(text, side)
    return anchor[0] - (bx0 + bx1) / 2, anchor[1] - (by0 + by1) / 2


def _placed_boxes(labels) -> list[tuple[str, tuple[float, float, float, float]]]:
    out = []
    for text, anchor, side in labels:
        _, boxes = _label_layout(text)
        dx, dy = _label_offset(text, anchor, side)
        out.extend((c, (x0 + dx, y0 + dy, x1 + dx, y1 + dy)) for c, (x0, y0, x1, y1) in boxes)
    return out


def label_boxes(st: Structure) -> list[tuple[str, tuple[float, float, float, float]]]:
    """Ink box of every label character as placed in the drawing: [(char, (x0, y0, x1, y1))]."""
    return _placed_boxes(st.labels)


def structure_strokes(st: Structure) -> list[list[Point]]:
    """All single-line strokes: rings / circles, bonds, the atom labels' own glyph strokes, charge marks."""
    strokes = [list(s) for s in st.loops] + [list(s) for s in st.lines]
    for text, anchor, side in st.labels:
        lstrokes, _ = _label_layout(text)
        dx, dy = _label_offset(text, anchor, side)
        strokes.extend([[(x + dx, y + dy) for x, y in s] for s in lstrokes])
    strokes.extend(list(s) for s in st.marks)
    return strokes


def structure_glyph(spec: str, char: str = "\U000F0000"):
    """Glyph of a structure in the 1000-UPM y-down grid: the core (ring centre / chain middle) on the math axis."""
    from ..fonts.glyph import AXIS, Glyph

    st = build_structure(spec)
    strokes = structure_strokes(st)
    xs = [x for s in strokes for x, _ in s]
    dx = SIDE_BEARING - min(xs)
    dy = AXIS - st.core[1]
    strokes = [[(x + dx, y + dy) for x, y in s] for s in strokes]
    adv = max(xs) - min(xs) + 2 * SIDE_BEARING
    meta = {"spec": spec, "normalised": normalise_spec(spec), "kind": st.meta.get("kind"),
            "atoms": {k: (x + dx, y + dy) for k, (x, y) in st.atoms.items()},
            "core": (st.core[0] + dx, st.core[1] + dy)}
    return Glyph(char, adv, strokes, script="symbol", source="organic", meta=meta)


_REGISTRY: dict[str, str] = {}


def struct_char(spec: str) -> str:
    """Private-use character whose glyph (registered in the symbol set - or, when the current font
    stack puts another font before the built-in Latin, in that stack's overlay) draws ``spec``.

    Deterministic: the code point comes from a CRC of the normalised spec (linear
    probing on the rare collision), so the same structure always maps to the
    same character."""
    from ..fonts.sources import active_font_stack, generated_overlay, uses_builtin_latin
    from ..fonts.symbols import symbol_set

    key = normalise_spec(spec)
    ch = _REGISTRY.get(key)
    stack = active_font_stack()  # FONT-030: labels from an external font -> that document's own overlay
    gs = symbol_set() if uses_builtin_latin(stack) else generated_overlay(stack, "organic")
    if ch is None:
        cp = PUA_BASE + zlib.crc32(key.encode("utf-8")) % 0xFFFD
        used = set(_REGISTRY.values())
        while chr(cp) in used:
            cp = PUA_BASE + (cp - PUA_BASE + 1) % 0xFFFD
        ch = chr(cp)
        gs.add(structure_glyph(spec, ch))  # raises UnsupportedStructureError before registering
        _REGISTRY[key] = ch
    elif gs.get(ch) is None:
        gs.add(structure_glyph(spec, ch))
    return ch
