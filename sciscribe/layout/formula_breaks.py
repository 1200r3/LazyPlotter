"""Line breaks inside a long inline formula, the way TeX breaks them (QA2).

An inline ``$...$`` formula used to be one unbreakable atom: when it did not
fit at the end of a line it moved whole to the next one, leaving the line
before it far short (``sample_lab_report.md``: ``$\\Delta = \\frac{...}{800}
\\times 100\\% \\approx -0.30\\%$`` left a 54 mm hole).  TeX may break an
inline formula after a relation (``\\relpenalty``) or a binary operator
(``\\binoppenalty``) of the formula's outermost level, and nowhere else.

:func:`split_math_atom` cuts the typeset formula at exactly those places:

* only the top level of the formula counts - fractions, scripts, radicals,
  ``\\left...\\right`` groups, ``\\text`` and the like are nested boxes and
  are never cut; neither is anything between a plain ``(`` ``[`` ``{`` ``⟨``
  (or ``|`` ``‖``) and its partner;
* a break goes *after* a relation (``= ≈ ≠ < > ≤ ≥ ≡ ∝ ∼ → ⇒ ∈ ...``) or a
  binary operator (``+ − × ÷ ± ∓ · ...``) that the typesetter actually spaced
  as one, i.e. with its math space on both sides - a unary minus, a sign in
  front of a number or an operator at the very start or end is not a break;
* the operator stays at the end of the line and nothing is repeated on the
  next one; the math space after it becomes a discardable space atom, so on
  one line the pieces sit exactly where the whole formula would;
* only formulas at least ``MIN_SPLIT_FRACTION`` of the line wide are cut:
  a short formula still moves to the next line as a whole;
* (QA4-3) never at the ``×`` / ``·`` of scientific notation (``2.0 \\times
  10^{5}``: a number, the operator, then ``10`` with a superscript) - "2.0 ×"
  at a line end with "10⁵ N/C" on the next line read as two numbers;
* (QA4-3) relations first, like TeX's ``\\relpenalty`` < ``\\binoppenalty``:
  the breaker is greedy and does not weigh penalties, so a binary operator is
  offered as a cut only inside a relation-to-relation stretch at least
  ``BINOP_MIN_SEGMENT`` of the line wide; a shorter stretch (``U = \\varphi_A
  - \\varphi_B = 12``) moves as a whole and the line breaks after its ``=``.
  A number and its unit (``2.0\\times10^{5}\\,\\mathrm{N/C}``) are never
  separated: a thin space is not a break point.

The line breaker (``LayoutEngine.break_lines``) asks for the pieces only when
a formula does not fit on the current line (and ``_fit_atoms`` when it is
wider than a whole line, instead of shrinking it), so formulas that fit and
display formulas come out exactly as before.
"""
from __future__ import annotations

from dataclasses import replace

from .boxes import GlyphNode, HBox, Kern, Placed

MIN_SPLIT_FRACTION = 0.3  # of the line width: narrower formulas are never cut
BINOP_MIN_SEGMENT = 0.15  # of the line width: narrower relation-to-relation stretches keep their + − ×
SCI_TIMES = frozenset("×·⋅∙")  # the operator of scientific notation
RELATIONS = frozenset("=<>≈≠≤≥≡∝∼≪≫∈∉→←↔⇒⇔⇌⇋:⊥∥")
BINARY = frozenset("+-−*∗±∓×÷·∘⊕⊖")
OPENING = frozenset("([{⟨")
CLOSING = frozenset(")]}⟩")
TOGGLES = frozenset("|‖")


def _char(node) -> str | None:
    return node.char if isinstance(node, GlyphNode) else None


def _power_of_ten(children, j: int) -> bool:
    """``children[j:]`` starts with ``10^{n}``: a ``1``, then a ``0`` carrying a superscript."""
    if j + 1 >= len(children) or _char(children[j]) != "1" or not isinstance(children[j + 1], Placed):
        return False
    items = children[j + 1].items
    base = [n for _, dy, n in items if abs(dy) < 1e-9]
    return len(base) == 1 and _char(base[0]) == "0" and any(dy > 1e-9 for _, dy, _n in items)


def _scientific_times(children, k: int) -> bool:
    """``children[k]`` is the ``×`` / ``·`` between a number and ``10^{n}`` (``2.0 × 10⁵``)."""
    left = _char(children[k - 2]) if k >= 2 else None
    return (_char(children[k]) in SCI_TIMES and left is not None and (left.isdigit() or left == ")")
            and _power_of_ten(children, k + 2))


def break_points(children) -> list[int]:
    """Indices of top-level operators a line may break after (see the module doc)."""
    out = []
    depth = 0
    inside_bars: set[str] = set()
    n = len(children)
    for k, c in enumerate(children):
        ch = _char(c)
        if ch is None:
            continue
        spaced = (0 < k < n - 2 and isinstance(children[k - 1], Kern) and children[k - 1].width > 0
                  and isinstance(children[k + 1], Kern) and children[k + 1].width > 0)
        if ch in OPENING:
            depth += 1
        elif ch in CLOSING:
            depth = max(0, depth - 1)
        elif ch in TOGGLES and not spaced:
            inside_bars ^= {ch}
        elif (ch in RELATIONS or ch in BINARY) and spaced and depth == 0 and not inside_bars \
                and not _scientific_times(children, k):
            out.append(k)
    return out


def preferred_cuts(children, cuts: list[int], line_width: float) -> list[int]:
    """``cuts`` without the binary operators of short relation-to-relation stretches (relations first)."""
    rel = [k for k in cuts if _char(children[k]) in RELATIONS]
    xs = [0.0]
    for c in children:
        xs.append(xs[-1] + c.width)
    out = []
    for k in cuts:
        if k not in rel:
            lo = max([r + 2 for r in rel if r < k], default=0)
            hi = min([r for r in rel if r > k], default=len(children))
            if xs[hi] - xs[lo] < BINOP_MIN_SEGMENT * line_width:
                continue
        out.append(k)
    return out


def split_math_atom(atom, line_width: float):
    """The pieces of an inline formula atom - ``[math, space, math, space, ..., math]`` -
    or None when it may not be cut (too short, no break point, not a plain inline formula)."""
    if atom.kind != "math" or atom.width < MIN_SPLIT_FRACTION * line_width:
        return None
    node = atom.node
    if not isinstance(node, HBox) or len(node.children) != 3:
        return None
    pad0, body, pad1 = node.children
    if not (isinstance(pad0, Kern) and isinstance(pad1, Kern) and isinstance(body, HBox)):
        return None
    kids = body.children
    cuts = preferred_cuts(kids, break_points(kids), line_width)
    if not cuts:
        return None
    pieces = []
    start = 0
    for k in cuts:
        seg = kids[start:k + 1]
        if start == 0:
            seg = [pad0] + seg
        pieces.append(replace(atom, node=HBox(seg)))
        pieces.append(replace(atom, node=Kern(kids[k + 1].width), kind="space", char=" ", stretch=True))
        start = k + 2
    pieces.append(replace(atom, node=HBox(kids[start:] + [pad1])))
    return pieces
