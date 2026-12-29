"""A deliberately small Markdown + TeX-math reader for lab-report style input.

Supported blocks: ATX headings (``#``), paragraphs (soft-wrapped lines are
joined), ordered/unordered list items, display math (``$$ ... $$``, may span
lines), pipe tables (header row, ``|:--|:-:|--:|`` delimiter row, body rows;
cells may contain inline ``$TeX$``), fenced ````` ```plot ````` blocks (data
plot with a least-squares line, see :mod:`sciscribe.plot`) and blank-line
separation.  Inline: ``$...$`` math (``\\$`` escapes),
``**bold**`` / ``*em*`` / ```code``` markers are stripped to plain text.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

_CJK_RE = re.compile(r"[\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uff00-\uffef]")
_LIST_RE = re.compile(r"^\s*(?:(\d+)[.)、]|[-*+])\s+")


def _indent_cols(line: str) -> int:
    """Leading white space of a source line in columns (a Tab counts 4: one list level)."""
    lead = line[:len(line) - len(line.lstrip(" \t"))]
    return len(lead) + 3 * lead.count("\t")


def _list_level(cols: list[int], col: int) -> int:
    """QA4-2: nesting level of a list item whose marker starts at column ``col``.

    ``cols`` is the stack of marker columns of the open list levels (updated in place): >= 2 columns
    deeper than the innermost level opens a new level (2/3/4-space or Tab indents), a column within 1
    of an open level is that level, anything shallower closes the deeper levels."""
    while cols and col < cols[-1] - 1:
        cols.pop()
    if not cols:
        cols.append(col)
    elif col >= cols[-1] + 2:
        cols.append(col)
    return len(cols) - 1


@dataclass
class Inline:
    kind: str  # "text" | "math"
    value: str


@dataclass
class Block:
    kind: str  # "heading" | "para" | "item" | "math" | "table" | "plot"
    inlines: list[Inline] = field(default_factory=list)
    level: int = 0
    marker: str = ""
    source: str = ""
    rows: list = field(default_factory=list)    # table: [header cells, body row cells...], cells = list[Inline]
    aligns: list = field(default_factory=list)  # table: "left" | "center" | "right" per column
    cont: bool = False  # para: continues the paragraph of the in-paragraph $$ display above it (no indent)

    @property
    def text(self) -> str:
        return "".join(i.value if i.kind == "text" else f"${i.value}$" for i in self.inlines)


def _strip_emphasis(s: str) -> str:
    s = re.sub(r"\*\*(.+?)\*\*", r"\1", s)
    s = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"\1", s)
    s = re.sub(r"`([^`]+)`", r"\1", s)
    return s


def split_inline(text: str) -> list[Inline]:
    """Split a paragraph into text / inline-math runs."""
    out: list[Inline] = []
    buf: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n and text[i + 1] == "$":
            buf.append("$")
            i += 2
            continue
        if ch == "$":
            j = i + 1
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if text[j] == "$":
                    break
                j += 1
            if j < n and j > i + 1:
                if buf:
                    out.append(Inline("text", _strip_emphasis("".join(buf))))
                    buf = []
                out.append(Inline("math", text[i + 1:j].strip()))
                i = j + 1
                continue
        buf.append(ch)
        i += 1
    if buf:
        out.append(Inline("text", _strip_emphasis("".join(buf))))
    return [x for x in out if x.value != ""]


def _find_dd(s: str, start: int = 0) -> int:
    """Index of the next unescaped ``$$`` in ``s`` at or after ``start``; -1 if there is none."""
    i = start
    while i < len(s) - 1:
        if s[i] == "\\":
            i += 2
            continue
        if s[i] == "$" and s[i + 1] == "$":
            return i
        i += 1
    return -1


def _count_dd(s: str) -> int:
    n, i = 0, _find_dd(s)
    while i >= 0:
        n, i = n + 1, _find_dd(s, i + 2)
    return n


def _display_then_text(s: str) -> bool:
    """``$$a$$ more text`` - a paragraph that starts with a display, not a display block."""
    end = _find_dd(s, 2) if s.startswith("$$") else -1
    return end >= 0 and s[end + 2:].strip() != ""


def split_displays(src: str) -> list[tuple[str, str]]:
    """``text $$TeX$$ text`` inside a paragraph (Pandoc / Obsidian: a display formula on a line of its
    own, the paragraph continues after it) -> ``[("text", ...), ("math", ...), ...]``."""
    out: list[tuple[str, str]] = []
    i = 0
    while True:
        a = _find_dd(src, i)
        b = _find_dd(src, a + 2) if a >= 0 else -1
        if b < 0:
            out.append(("text", src[i:]))
            break
        out += [("text", src[i:a]), ("math", src[a + 2:b].strip())]
        i = b + 2
    return [(k, v) for k, v in out if v.strip()]


def _join_lines(lines: list[str]) -> str:
    out = ""
    for ln in lines:
        ln = ln.strip()
        if not out:
            out = ln
        elif _CJK_RE.match(out[-1:]) and _CJK_RE.match(ln[:1]):
            out += ln
        else:
            out += " " + ln
    return out


_TABLE_DELIM = re.compile(r"^\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?$")


def _table_cells(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    cells, buf, in_math, i = [], [], False, 0
    while i < len(s):
        ch = s[i]
        if ch == "\\" and i + 1 < len(s) and s[i + 1] in "|$":
            buf.append(s[i + 1] if s[i + 1] == "|" else s[i:i + 2])
            i += 2
            continue
        if ch == "$":
            in_math = not in_math
        if ch == "|" and not in_math:
            cells.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
        i += 1
    cells.append("".join(buf).strip())
    return cells


def _is_table_start(lines: list[str], i: int) -> bool:
    if i + 1 >= len(lines):
        return False
    head, delim = lines[i].strip(), lines[i + 1].strip()
    return "|" in head and bool(_TABLE_DELIM.match(delim)) and \
        len(_table_cells(delim)) == len(_table_cells(head))


def _parse_table(lines: list[str], i: int) -> tuple[Block, int]:
    head = _table_cells(lines[i])
    aligns = []
    for c in _table_cells(lines[i + 1]):
        c = c.strip()
        aligns.append("center" if c.startswith(":") and c.endswith(":") else
                      "right" if c.endswith(":") else "left")
    rows = [[split_inline(c) for c in head]]
    src = [lines[i].strip(), lines[i + 1].strip()]
    i += 2
    while i < len(lines) and lines[i].strip() and "|" in lines[i]:
        cells = _table_cells(lines[i])
        cells = (cells + [""] * len(head))[:len(head)]
        rows.append([split_inline(c) for c in cells])
        src.append(lines[i].strip())
        i += 1
    return Block("table", rows=rows, aligns=aligns, source="\n".join(src)), i


def parse_markdown(text: str) -> list[Block]:
    blocks: list[Block] = []
    para: list[str] = []
    lists: list[int] = []  # QA4-2: marker columns of the open list levels
    item = [0, -1]  # level and marker column of the list item collected in ``para`` (-1: not an item)
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")

    def flush_para() -> None:
        nonlocal para
        parts = split_displays(_join_lines(para)) if para and _find_dd(_join_lines(para)) >= 0 else []
        if any(kind == "math" for kind, _ in parts):  # $$ display(s) inside the paragraph
            for k, (kind, s) in enumerate(parts):
                if kind == "math":  # centred on its own line, never numbered (not a LaTeX environment)
                    tex = s if ("\\tag" in s or "\\begin" in s) else s + r" \notag"
                    blocks.append(Block("math", [Inline("math", tex)], source=f"$${s}$$"))
                elif k == 0:
                    para = [s.strip()]
                    flush_para()
                else:
                    blocks.append(Block("para", split_inline(s.strip()), source=s.strip(), cont=True))
            para = []
        if para:
            src = _join_lines(para)
            m = _LIST_RE.match(src)
            if m:
                marker = m.group(0).strip()
                blocks.append(Block("item", split_inline(src[m.end():]), level=item[0], marker=marker,
                                    source=src))
            else:
                blocks.append(Block("para", split_inline(src), source=src))
                lists.clear()  # a body paragraph ends the list
            para = []
        item[1] = -1

    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            flush_para()
            i += 1
            continue
        if stripped.startswith("```"):
            fence = stripped[3:].strip().lower()
            if fence == "plot":
                flush_para()
                body = []
                i += 1
                while i < len(lines) and not lines[i].strip().startswith("```"):
                    body.append(lines[i])
                    i += 1
                i += 1  # closing fence
                blocks.append(Block("plot", source="\n".join(body)))
                continue
        col = _indent_cols(line)
        # QA4-2: an indented non-list line continues the list item (also Chinese, no paragraph break)
        in_item = item[1] >= 0 and col >= item[1] + 2 and not _LIST_RE.match(stripped)
        if not para and not _LIST_RE.match(stripped):
            lists.clear()  # heading, display, table, plot or body paragraph: the list is over
        if not para and _is_table_start(lines, i):
            block, i = _parse_table(lines, i)
            blocks.append(block)
            continue
        if stripped.startswith("$$") and not _display_then_text(stripped):
            flush_para()
            body = stripped[2:]
            if body.endswith("$$") and len(body) >= 2:
                blocks.append(Block("math", [Inline("math", body[:-2].strip())], source=stripped))
                i += 1
                continue
            acc = [body]
            i += 1
            while i < len(lines):
                s = lines[i].strip()
                if s.endswith("$$"):
                    acc.append(s[:-2])
                    i += 1
                    break
                acc.append(s)
                i += 1
            blocks.append(Block("math", [Inline("math", " ".join(a for a in acc if a).strip())], source="$$"))
            continue
        hm = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if hm:
            flush_para()
            blocks.append(Block("heading", split_inline(hm.group(2).strip()), level=len(hm.group(1)),
                                source=stripped))
            i += 1
            continue
        if _LIST_RE.match(stripped) and para:
            flush_para()
        elif para and not in_item and _CJK_RE.search(para[-1]) and _CJK_RE.search(stripped):
            # Chinese prose: a source line break is a real paragraph/line break
            flush_para()
        if not para and _LIST_RE.match(stripped):
            item[:] = [_list_level(lists, col), col]
        para.append(stripped)
        # a list item ends at the next list item / blank line
        i += 1
        while _count_dd(para[-1]) % 2 and i < len(lines) and lines[i].strip():
            para[-1] += " " + lines[i].strip()  # a $$ display opened in the paragraph runs to its closing $$
            i += 1
    flush_para()
    return blocks
