"""Display-equation numbering: ``\\tag``, ``\\notag``, ``\\label`` / ``\\eqref`` and numbered environments.

Pure text pre-processing so the math typesetter stays oblivious of numbering:

* ``$$ \\begin{equation} ... \\end{equation} $$`` and ``multline`` -> one number;
  ``align`` / ``gather`` -> one number **per row** (rows split on top-level ``\\\\``);
  starred variants are unnumbered;
* ``\\tag{3a}`` -> "(3a)", ``\\tag*{★}`` -> "★" (always shown, counter untouched);
* ``\\notag`` / ``\\nonumber`` suppress the number of that row;
* ``\\label{key}`` + ``\\eqref{key}`` ("(n)") / ``\\ref{key}`` ("n") anywhere in the text.

Numbering mode (``PageSpec.equation_numbering``): ``"envs"`` (LaTeX semantics,
default), ``"all"`` (every display unless ``\\notag``/starred), ``"off"``
(only explicit ``\\tag``), ``"section"`` (``envs`` semantics, numbers of the
form "(2.3)" = 3rd numbered row of section 2, like LaTeX's
``\\numberwithin{equation}{section}``).

Sections for ``"section"`` mode are the headings of one Markdown level
(``PageSpec.equation_section_level``, default 2 = ``##``), counted in order of
appearance - Chinese headings such as "实验二：…" or "二、…" are simply the
2nd such heading; their numerals are never parsed.  Headings of other levels
neither start nor reset a section, so numbers stay unique in the document.
The equation counter restarts at every section heading.  Displays before the
first section heading belong to section 0 and read "(0.1)", "(0.2)" ... -
exactly what LaTeX prints with ``\\numberwithin`` before the first
``\\section`` - so they can never be mistaken for section-numbered ones.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

WRAP_ENVS = ("equation", "multline")  # single row
ROW_ENVS = ("align", "gather", "flalign", "alignat")  # one number per row
_ENV_RE = re.compile(r"^\\begin\{(\w+)(\*?)\}(.*)\\end\{\1\2\}$", re.S)


def _group(src: str, i: int) -> tuple[str, int]:
    """Balanced ``{...}`` starting at ``src[i] == '{'`` -> (content, index after)."""
    if i >= len(src) or src[i] != "{":
        return "", i
    depth = 0
    for j in range(i, len(src)):
        c = src[j]
        if c == "\\":
            continue
        if c == "{" and (j == 0 or src[j - 1] != "\\"):
            depth += 1
        elif c == "}" and src[j - 1] != "\\":
            depth -= 1
            if depth == 0:
                return src[i + 1:j], j + 1
    return src[i + 1:], len(src)


def split_rows(body: str) -> list[str]:
    """Split on top-level ``\\\\`` (not inside braces or nested environments)."""
    rows, depth, env, start, i = [], 0, 0, 0, 0
    while i < len(body):
        c = body[i]
        if c == "\\":
            if body.startswith("\\\\", i):
                if depth == 0 and env == 0:
                    rows.append(body[start:i])
                    i += 2
                    if i < len(body) and body[i] == "[":  # \\[2pt]
                        close = body.find("]", i)
                        i = close + 1 if close > 0 else i
                    start = i
                    continue
                i += 2
                continue
            if body.startswith("\\begin", i):
                env += 1
            elif body.startswith("\\end", i):
                env -= 1
            i += 2 if i + 1 < len(body) and not body[i + 1].isalpha() else 1
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
        i += 1
    rows.append(body[start:])
    return rows


@dataclass
class RowMarks:
    tag: str | None = None  # formatted explicit tag
    notag: bool = False
    label: str | None = None


def strip_marks(src: str) -> tuple[str, RowMarks]:
    """Remove ``\\tag``/``\\notag``/``\\label`` at any depth of one row; return the cleaned source."""
    marks = RowMarks()
    out, i = [], 0
    while i < len(src):
        m = re.match(r"\\(tag\*?|notag|nonumber|label)(?![A-Za-z])", src[i:])
        if not m:
            out.append(src[i])
            i += 1
            continue
        name = m.group(1)
        j = i + m.end()
        while j < len(src) and src[j] == " ":
            j += 1
        if name in ("notag", "nonumber"):
            marks.notag = True
            i = j
            continue
        content, j = _group(src, j)
        content = content.strip()
        if name == "label":
            marks.label = content
        elif name == "tag*":
            marks.tag = content
        else:
            marks.tag = f"({content})"
        i = j
    return "".join(out).strip(), marks


@dataclass
class DisplayEq:
    latex: str
    rows: list[RowMarks] = field(default_factory=list)
    numbered: bool = False  # environment would number (before mode / notag)
    multirow: bool = False  # one tag slot per row
    starred: bool = False
    tags: list[str | None] = field(default_factory=list)  # final, per row (single entry when not multirow)


def parse_display(latex: str) -> DisplayEq:
    src = latex.strip()
    m = _ENV_RE.match(src)
    env, star, body = (m.group(1), m.group(2), m.group(3)) if m else ("", "", src)
    if env in WRAP_ENVS:
        clean, marks = strip_marks(body)
        return DisplayEq(clean, [marks], numbered=not star, starred=bool(star))
    if env in ROW_ENVS:
        rows, cleaned = [], []
        for r in split_rows(body):
            c, mk = strip_marks(r)
            if not c and mk.tag is None and mk.label is None:
                continue  # blank trailing row (the parser drops it too)
            cleaned.append(c)
            rows.append(mk)
        inner = "aligned" if env != "gather" else "gathered"
        return DisplayEq(f"\\begin{{{inner}}}" + " \\\\ ".join(cleaned) + f"\\end{{{inner}}}", rows,
                         numbered=not star, multirow=True, starred=bool(star))
    clean, marks = strip_marks(src)
    return DisplayEq(clean, [marks], numbered=False)


NUMBERING_MODES = ("envs", "all", "off", "section")


def number_displays(eqs: list[DisplayEq], mode: str = "envs",
                    sections: list[int] | None = None) -> tuple[dict[str, str], int]:
    """Assign final tags in document order; returns (label -> tag, equations numbered).

    ``sections`` (``"section"`` mode only) gives the section number of each
    display, parallel to ``eqs``; without it every display is in section 0.
    The counter restarts whenever the section number changes."""
    if mode not in NUMBERING_MODES:
        raise ValueError(f"unknown equation numbering {mode!r}; use one of {', '.join(NUMBERING_MODES)}")
    if sections is not None and len(sections) != len(eqs):
        raise ValueError("sections must give one section number per display")
    labels: dict[str, str] = {}
    n = total = 0
    current = None
    for k, eq in enumerate(eqs):
        eq.tags = []
        auto = ((mode == "all" and not eq.starred) or (mode in ("envs", "section") and eq.numbered))
        sec = (sections[k] if sections is not None else 0) if mode == "section" else None
        if mode == "section" and sec != current:
            current, n = sec, 0
        for mk in eq.rows:
            tag = None
            if mk.tag is not None:
                tag = mk.tag
            elif auto and not mk.notag:
                n += 1
                total += 1
                tag = f"({sec}.{n})" if mode == "section" else f"({n})"
            eq.tags.append(tag)
            if mk.label and tag is not None:
                labels[mk.label] = tag
    return labels, total


def section_numbers(blocks, level: int = 2) -> list[int]:
    """Section number of every ``math`` block in ``blocks`` (document order):
    the count of level-``level`` headings seen before it (0 before the first)."""
    sec, out = 0, []
    for b in blocks:
        if b.kind == "heading" and b.level == level:
            sec += 1
        elif b.kind == "math" and b.inlines:
            out.append(sec)
    return out


_REF_RE = re.compile(r"\\(eqref|ref)\s*\{([^{}]*)\}")


def resolve_refs(text: str, labels: dict[str, str], in_math: bool, warnings: list[str] | None = None) -> str:
    def sub(m: re.Match) -> str:
        key = m.group(2).strip()
        tag = labels.get(key)
        if tag is None:
            if warnings is not None:
                warnings.append(f"undefined equation label {key!r}")
            tag = "(??)"
        if m.group(1) == "ref" and tag.startswith("(") and tag.endswith(")"):
            tag = tag[1:-1]
        return f"\\text{{{tag}}}" if in_math else tag

    return _REF_RE.sub(sub, text)
