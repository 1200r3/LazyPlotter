r"""``\ce{...}`` - a compact mhchem-compatible chemistry parser.

Covers what STEM lab reports use:

* stoichiometric coefficients: ``2MnO4-``, ``10CO2``, ``1/2O2``;
* automatic subscripts for digits after elements / groups: ``H2SO4``, ``Ca(OH)2``;
* charges: trailing ``+``/``-`` (``H+``, ``MnO4-``) and explicit ``^{2-}``, ``^2+``,
  stacked with subscripts like TeX ``O_4^{2-}``;
* reaction arrows ``->  <-  <->  <=>  <=>>  <<=>  =>`` with optional
  ``[above][below]`` conditions (lengthened to fit, centred);
* gas ``^`` (↑) and precipitate ``v`` (↓) markers, hydrate dots ``*``/``.``,
  bonds ``-`` ``=`` ``#`` between atoms, states ``(aq) (s) (l) (g)``,
  embedded ``$...$`` or ``\command`` TeX.
"""
from __future__ import annotations

import re

from .ast import MArrow, MChar, MList, MNode, MScripts, MSpace, MText, MVArrow

ARROW_RE = re.compile(r"^(<=>>|<<=>|<=>|<-->|<->|->|<-|=>)")
STATE_RE = re.compile(r"^\((aq|s|l|g|sol|cr|aq\.)\)")


def _split_terms(s: str) -> list[str]:
    terms, buf, depth = [], [], 0
    for c in s:
        if c in "[{":
            depth += 1
        elif c in "]}":
            depth -= 1
        if c.isspace() and depth == 0:
            if buf:
                terms.append("".join(buf))
                buf = []
            continue
        buf.append(c)
    if buf:
        terms.append("".join(buf))
    return terms


def _read_bracket(s: str, i: int, open_c: str, close_c: str) -> tuple[str, int]:
    depth = 0
    for j in range(i, len(s)):
        if s[j] == open_c:
            depth += 1
        elif s[j] == close_c:
            depth -= 1
            if depth == 0:
                return s[i + 1:j], j + 1
    raise ValueError(f"unbalanced {open_c}{close_c} in {s!r}")


def _tex(src: str) -> MNode:
    from .parser import TexParser

    return TexParser(src).parse()


def _arg(src: str) -> MNode:
    """Arrow argument: TeX if it starts with a command, otherwise chemistry."""
    src = src.strip()
    if src.startswith("{") and src.endswith("}"):
        src = src[1:-1].strip()
    if not src:
        return MList([])
    if src.startswith("\\") or src.startswith("$"):
        return _tex(src.strip("$"))
    return parse_ce(src)


def _roman(text: str) -> MList:
    return MList([MChar(c, "ord", roman=True) for c in text])


def _charge_text(t: str) -> MList:
    out = []
    for c in t:
        if c == "-":
            out.append(MChar("−", "ord", roman=True))
        else:
            out.append(MChar(c, "ord", roman=True))
    return MList(out)


def _attach(items: list[MNode], sub: MNode | None = None, sup: MNode | None = None) -> None:
    if not items:
        items.append(MScripts(None, sub, sup))
        return
    last = items[-1]
    if isinstance(last, MScripts):
        if sub is not None and last.sub is None:
            last.sub = sub
            return
        if sup is not None and last.sup is None:
            last.sup = sup
            return
    items[-1] = MScripts(last, sub, sup)


def parse_formula(tok: str) -> list[MNode]:
    items: list[MNode] = []
    i, n = 0, len(tok)
    m = re.match(r"^(\d+/\d+|\d+(?:\.\d+)?)(?=[A-Z(\[])", tok)
    if m:
        coef = m.group(1)
        if "/" in coef:
            from .ast import MFrac

            a, b = coef.split("/")
            items.append(MFrac(_roman(a), _roman(b), True, "T"))
        else:
            items.extend(MChar(c, "ord", roman=True) for c in coef)
        items.append(MSpace(0.04))
        i = m.end()
    while i < n:
        c = tok[i]
        st = STATE_RE.match(tok[i:])
        if st:
            items.append(MSpace(0.08))
            items.append(MText(st.group(0)))
            i += st.end()
            continue
        if c.isupper():
            j = i + 1
            if j < n and tok[j].islower() and tok[j] != "v":
                j += 1
            items.append(_roman(tok[i:j]))
            i = j
            continue
        if c.isdigit():
            j = i
            while j < n and tok[j].isdigit():
                j += 1
            _attach(items, sub=_roman(tok[i:j]))
            i = j
            continue
        if c in "([":
            close = ")" if c == "(" else "]"
            inner, j = _read_bracket(tok, i, c, close)
            group = [MChar(c, "open", roman=True)] + parse_formula(inner) + [MChar(close, "close", roman=True)]
            items.append(MList(group))
            i = j
            continue
        if c == "^":
            if i + 1 < n and tok[i + 1] == "{":
                inner, j = _read_bracket(tok, i + 1, "{", "}")
            else:
                mm = re.match(r"^\^(\d*[+-]+|\d+|[a-z])", tok[i:])
                if not mm:
                    i += 1
                    continue
                inner, j = mm.group(1), i + mm.end()
            _attach(items, sup=_charge_text(inner) if re.fullmatch(r"[\d+\-.]+", inner) else _tex(inner))
            i = j
            continue
        if c == "_":
            if i + 1 < n and tok[i + 1] == "{":
                inner, j = _read_bracket(tok, i + 1, "{", "}")
            else:
                inner, j = tok[i + 1:i + 2], i + 2
            _attach(items, sub=_roman(inner) if inner.isalnum() else _tex(inner))
            i = j
            continue
        if c in "+-":
            rest = tok[i:]
            if re.fullmatch(r"[+-]+", rest):  # trailing charge
                _attach(items, sup=_charge_text(rest))
                i = n
                continue
            if c == "-" and i + 1 < n and (tok[i + 1].isupper() or tok[i + 1] in "(["):
                items.append(MChar("−", "ord", roman=True))  # single bond
                i += 1
                continue
            items.append(MChar("+" if c == "+" else "−", "ord", roman=True))
            i += 1
            continue
        if c == "=":
            items.append(MChar("=", "ord", roman=True))
            i += 1
            continue
        if c == "#":
            items.append(MChar("≡", "ord", roman=True))
            i += 1
            continue
        if c in "*.·" and i + 1 < n:
            items.append(MSpace(0.08))
            items.append(MChar("·", "ord", roman=True))
            items.append(MSpace(0.08))
            # QA3-3: what follows the hydrate dot is a new formula with its own full-size
            # coefficient (CuSO4*5H2O, CaSO4*1/2H2O): the 5 used to become a subscript of the dot
            items.extend(parse_formula(tok[i + 1:]))
            break
        if c == "\\" or c == "$":
            items.append(_tex(tok[i:].strip("$")))
            break
        items.append(MChar(c, "ord", roman=True))
        i += 1
    return items


def parse_ce(src: str) -> MList:
    out: list[MNode] = []
    for term in _split_terms(src):
        if term == "+":
            out.append(MChar("+", "bin", roman=True))
            continue
        if term == "^":
            out.append(MSpace(0.1))
            out.append(MVArrow(up=True))
            continue
        if term == "v":
            out.append(MSpace(0.1))
            out.append(MVArrow(up=False))
            continue
        am = ARROW_RE.match(term)
        if am:
            kind = am.group(1)
            rest = term[am.end():]
            args = []
            while rest.startswith("["):
                inner, j = _read_bracket(rest, 0, "[", "]")
                args.append(inner)
                rest = rest[j:]
            above = _arg(args[0]) if len(args) > 0 and args[0].strip() else None
            below = _arg(args[1]) if len(args) > 1 and args[1].strip() else None
            out.append(MArrow(kind, above, below))
            if rest:
                out.extend(parse_formula(rest))
            continue
        if term in ("=", "<", ">"):
            out.append(MChar(term, "rel"))
            continue
        if term.startswith("\\") or term.startswith("$"):
            tex = _tex(term.strip("$"))
            if len(tex.items) == 1 and isinstance(tex.items[0], MArrow):
                tex = tex.items[0]  # \xlongequal{点燃}: a relation, spaced like the mhchem arrows
            out.append(tex)
            continue
        out.append(MList(parse_formula(term)))
    return MList(out)
