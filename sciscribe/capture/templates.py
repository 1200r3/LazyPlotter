"""Rectangle templates: write report text into the blank boxes of a pre-printed sheet (UI-020).

A template is plain JSON::

    {"name": "lab_report_a4", "page_mm": [210, 297],
     "boxes": [{"id": "purpose", "label": "实验目的", "x_mm": 20, "y_mm": 40,
                "w_mm": 170, "h_mm": 36, "line_pitch_mm": 9}, ...]}

* :func:`validate_template` checks it (boxes inside the page, positive sizes,
  unique whitelisted ids, ``name`` matching ``^[A-Za-z0-9_-]{1,64}$``) and
  returns a normalised copy;
* :func:`list_templates` / :func:`load_template` / :func:`save_template`
  keep templates as ``<name>.json`` in one directory - never outside it
  (``$SCISCRIBE_TEMPLATES_DIR``, else the repository's ``templates/``, else
  ``~/.sciscribe/templates``);
* :func:`build_template_document` typesets each box's Markdown with the real
  layout engine into the box (width = ``w_mm``, line pitch =
  ``line_pitch_mm``, origin = the box's top-left corner) and returns one
  :class:`~sciscribe.ir.DocumentIR` page that every exporter (SVG, PDF,
  G-code, EBB, GIF, player) accepts.  Text that does not fit is reported
  as an overflow warning and is not drawn: no ink ever leaves its box.

Tables degrade row by row instead of disappearing.  The layout engine
already writes a too-long table as header + the rows that fit, its frame
closed below the last of them; the rest goes to a second virtual page (not
written).  It accepts a last row reaching up to half a line pitch past the
bottom edge, though, and the hand-ruled frame overshoots its corners, so
that chunk - one rigid block, one "line" for the style layer - often pokes a
millimetre or two out of the box.  Such a table is moved up into free space
and, if that is not enough, shrunk uniformly by at most ``1 - S_MIN``
(25 %); a table that would need more loses rows from its end (re-laid out
by the engine, so the frame closes at the new last row) and, when not even
header + one row fits, is not written at all.  Every warning names the box
id and label and what was lost: lines, table rows, millimetres.
"""
from __future__ import annotations

import json
import math
import os
import re
from dataclasses import replace
from pathlib import Path

NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
ENV_DIR = "SCISCRIBE_TEMPLATES_DIR"
MAX_BOXES = 100
MAX_LABEL = 120
MAX_DESCRIPTION = 500
MAX_TEXT = 200_000  # characters per box (the web API caps a whole request at 200 KB)
MAX_FILE = 1_000_000
PAD_X_MM = 1.5  # writing starts this far inside the left/right edge of a box
SHIFT_MAX_MM = 1.0  # a deformed line poking out by less than this is nudged back in instead of dropped
INSET_MM = 0.8  # nudged lines keep this clearance from the printed left/right frame lines
V_INSET_MM = 0.3  # ... and this from the top/bottom frame lines
S_MIN = 0.75  # a table is shrunk to fit its box by at most 25 %; beyond that it loses rows from its end
S_FLOOR = 0.70  # ... after the style deformation it may shrink a little further before it is dropped
TABLE_GAP = 0.15  # x line pitch: a table moved up keeps this clearance from the ink above it
_BOX_KEYS = ("x_mm", "y_mm", "w_mm", "h_mm", "line_pitch_mm")


class TemplateError(ValueError):
    """Invalid template or template request."""


class TemplateNotFound(TemplateError, LookupError):
    """No template of that name in the template directory (a LookupError too: the web API maps it to 404)."""


# ----------------------------------------------------------------- storage
def default_dir() -> Path:
    env = os.environ.get(ENV_DIR)
    if env:
        return Path(env)
    from ..config import REPO_ROOT

    repo = REPO_ROOT / "templates"
    if repo.is_dir():
        return repo
    return Path.home() / ".sciscribe" / "templates"


def _dir(directory) -> Path:
    return Path(directory) if directory is not None else default_dir()


def template_path(name: str, directory=None) -> Path:
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise TemplateError(f"invalid template name {name!r}: use 1-64 characters A-Z a-z 0-9 _ -")
    base = _dir(directory).resolve()
    path = (base / f"{name}.json").resolve()
    if path.parent != base:  # pragma: no cover - the whitelist already forbids separators
        raise TemplateError(f"template name {name!r} escapes the template directory")
    return path


def _num(value, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TemplateError(f"{what} must be a number, not {value!r}")
    v = float(value)
    if not math.isfinite(v):
        raise TemplateError(f"{what} must be finite")
    return v


def validate_template(tpl) -> dict:
    """Check a template and return a normalised copy (only known keys, floats)."""
    if not isinstance(tpl, dict):
        raise TemplateError("a template must be a JSON object")
    name = tpl.get("name")
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise TemplateError(f"invalid template name {name!r}: use 1-64 characters A-Z a-z 0-9 _ -")
    page = tpl.get("page_mm")
    if not isinstance(page, (list, tuple)) or len(page) != 2:
        raise TemplateError("page_mm must be [width, height] in mm")
    W, H = (_num(v, "page_mm") for v in page)
    if not (10 <= W <= 2000 and 10 <= H <= 2000):
        raise TemplateError(f"page_mm {W:g} x {H:g} mm out of range (10-2000 mm)")
    boxes = tpl.get("boxes")
    if not isinstance(boxes, list) or not boxes:
        raise TemplateError("boxes must be a non-empty list")
    if len(boxes) > MAX_BOXES:
        raise TemplateError(f"too many boxes ({len(boxes)} > {MAX_BOXES})")
    out_boxes, seen = [], set()
    for i, b in enumerate(boxes):
        if not isinstance(b, dict):
            raise TemplateError(f"box #{i + 1} must be an object")
        bid = b.get("id")
        if not isinstance(bid, str) or not NAME_RE.match(bid):
            raise TemplateError(f"box #{i + 1}: invalid id {bid!r} (1-64 characters A-Z a-z 0-9 _ -)")
        if bid in seen:
            raise TemplateError(f"duplicate box id {bid!r}")
        seen.add(bid)
        label = b.get("label", bid)
        if not isinstance(label, str) or len(label) > MAX_LABEL:
            raise TemplateError(f"box {bid!r}: label must be a string of at most {MAX_LABEL} characters")
        x, y, w, h, pitch = (_num(b.get(k), f"box {bid!r}: {k}") for k in _BOX_KEYS)
        if w < 5 or h <= 0:
            raise TemplateError(f"box {bid!r}: w_mm must be >= 5 and h_mm > 0")
        if x < 0 or y < 0 or x + w > W + 1e-6 or y + h > H + 1e-6:
            raise TemplateError(f"box {bid!r} ({x:g}, {y:g}, {w:g} x {h:g} mm) lies outside the "
                                f"{W:g} x {H:g} mm page")
        if not 2 <= pitch <= 40:
            raise TemplateError(f"box {bid!r}: line_pitch_mm {pitch:g} out of range (2-40 mm)")
        if pitch > h + 1e-6:
            raise TemplateError(f"box {bid!r}: not even one {pitch:g} mm line fits into its {h:g} mm height")
        out_boxes.append({"id": bid, "label": label, "x_mm": x, "y_mm": y, "w_mm": w, "h_mm": h,
                          "line_pitch_mm": pitch})
    out = {"name": name, "page_mm": [W, H], "boxes": out_boxes}
    desc = tpl.get("description")
    if desc is not None:
        if not isinstance(desc, str) or len(desc) > MAX_DESCRIPTION:
            raise TemplateError(f"description must be a string of at most {MAX_DESCRIPTION} characters")
        out["description"] = desc
    return out


def load_template(name: str, directory=None) -> dict:
    path = template_path(name, directory)
    if not path.is_file():
        raise TemplateNotFound(f"no template named {name!r}")
    if path.stat().st_size > MAX_FILE:
        raise TemplateError(f"template file {path.name} is larger than {MAX_FILE} bytes")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        raise TemplateError(f"cannot read template {name!r}: {exc}") from None
    if isinstance(data, dict):
        data = dict(data, name=name)  # the file name is authoritative
    return validate_template(data)


def list_templates(directory=None) -> list[dict]:
    """Summaries of the valid templates in the directory (invalid files are skipped)."""
    base = _dir(directory)
    if not base.is_dir():
        return []
    out = []
    for p in sorted(base.glob("*.json")):
        if not NAME_RE.match(p.stem):
            continue
        try:
            t = load_template(p.stem, base)
        except TemplateError:
            continue
        out.append({"name": t["name"], "description": t.get("description", ""), "page_mm": t["page_mm"],
                    "boxes": len(t["boxes"])})
    return out


def save_template(tpl, directory=None) -> Path:
    """Validate and write ``<name>.json`` atomically (replacing an existing template of that name)."""
    t = validate_template(tpl)
    path = template_path(t["name"], directory)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(t, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)
    return path


def resolve_template(template, directory=None) -> dict:
    """A template object (validated) or the name of a stored template (loaded)."""
    if isinstance(template, str):
        return load_template(template, directory)
    if isinstance(template, dict):
        return validate_template(template)
    raise TemplateError("template must be a template object or the name of a stored template")


# ------------------------------------------------------------------ layout
def _line_key(page, s, idx: int):
    if 0 <= s.glyph < len(page.glyphs):
        return page.glyphs[s.glyph].line
    if s.line >= 0:
        return s.line
    return ("free", idx)


def _lines_used(page) -> set:
    keys = set()
    for i, s in enumerate(page.strokes):
        if s.kind == "ink" and s.points:
            keys.add(_line_key(page, s, i))
    return keys


def _page_lines(page) -> dict:
    """``{line key: [x0, y0, x1, y1, rows]}``: ink bbox of every line and, for the chunk of a
    table, its number of rows including the header (0 for any other line).

    A table chunk is one line whose ``"table"`` frame strokes are the horizontal rules (top
    rule + one under each row) followed by the vertical ones (layout/tables.py)."""
    out: dict = {}
    for i, s in enumerate(page.strokes):
        if s.kind != "ink" or not s.points:
            continue
        d = out.setdefault(_line_key(page, s, i), [math.inf, math.inf, -math.inf, -math.inf, 0])
        for x, y in s.points:
            d[0], d[1], d[2], d[3] = min(d[0], x), min(d[1], y), max(d[2], x), max(d[3], y)
        if s.role == "table" and abs(s.points[-1][0] - s.points[0][0]) > abs(s.points[-1][1] - s.points[0][1]):
            d[4] += 1
    for d in out.values():
        d[4] = max(0, d[4] - 1)
    return out


def _table_fit(bbox, region, floor: float):
    """Uniform scale and shift that put a table's ink ``bbox`` inside ``region``.

    The table may move up as far as ``floor`` (the ink above it plus a clearance; never lower
    than it already is) and is scaled about its top centre only as far as needed.  Returns
    ``(s, cx, top, dx, dy, excess)``: ``x -> cx + (x - cx) * s + dx``, ``y -> top + (y - top) * s
    + dy``; ``excess`` = e.g. "2.4 mm too tall": how much too large the table was for the room it got."""
    x0, y0, x1, y1 = bbox[:4]
    rx0, ry0, rx1, ry1 = region
    lim = max(ry0, min(y0, floor))  # highest the table's top may go
    w, h = x1 - x0, y1 - y0
    sx = (rx1 - rx0) / w if w > 1e-9 else math.inf
    sy = (ry1 - lim) / h if h > 1e-9 else math.inf
    s = min(1.0, sx, sy)
    excess = f"{h - (ry1 - lim):.1f} mm too tall" if sy <= sx else f"{w - (rx1 - rx0):.1f} mm too wide"
    cx = (x0 + x1) / 2
    nx0, nx1, ny0, ny1 = cx - (cx - x0) * s, cx + (x1 - cx) * s, y0, y0 + h * s
    dx = rx0 - nx0 if nx0 < rx0 else (rx1 - nx1 if nx1 > rx1 else 0.0)
    dy = lim - ny0 if ny0 < lim else (ry1 - ny1 if ny1 > ry1 else 0.0)
    return s, cx, y0, dx, dy, excess


def _scale_needed(lines: dict, key, region, gap: float) -> float:
    """The scale :func:`_table_fit` would give the table line ``key`` of an undeformed box layout."""
    above = [d[3] for k, d in lines.items() if isinstance(k, int) and k < key]
    return _table_fit(lines[key], region, max(above) + gap if above else -math.inf)[0]


def _what(lines: int, rows: int, tables: int) -> str:
    parts = [f"{lines} line(s)"] if lines else []
    if rows:
        parts.append(f"{rows} table row(s)" + (f" (incl. {tables} whole table(s) with header)" if tables else ""))
    return " and ".join(parts)


def _box_name(b: dict) -> str:
    return f"box {b['id']!r} overflow" + (f" ({b['label']})" if b.get("label") and b["label"] != b["id"] else "")


def _layout_box(fonts, spec, builder, text: str, region, gap: float):
    """Lay ``text`` out on a box's virtual page (the engine's own page = the box).

    Returns ``(page, engine, cut, lost)``: the first page, the engine whose warnings apply,
    ``cut`` = the first line key of that page *not* to write (None: all of it) and ``lost`` =
    ``(text lines, table rows, whole tables)`` that do not fit.  When the last table of the page
    would need more than ``1 - S_MIN`` shrink to fit (it pokes out by more than the engine's half
    pitch tolerance allows to absorb), it is laid out again with fewer rows - the largest number
    that fits - or, when not even header + one row fit, cut off with everything after it."""
    from ..layout.engine import LayoutEngine
    from ..layout.markdown import parse_markdown
    from ..layout.paginate import layout_with_page_rules

    engine = LayoutEngine(fonts, spec, builder)
    sub = engine.layout_markdown(text)
    first, cut, blocks, after = sub.pages[0], None, None, 0
    lines = _page_lines(first)
    tkeys = sorted(k for k, d in lines.items() if d[4] and isinstance(k, int))
    if tkeys:
        tk = tkeys[-1]
        if lines[tk][3] - region[3] > SHIFT_MAX_MM and _scale_needed(lines, tk, region, gap) < S_MIN:
            blocks = parse_markdown(text)
            tables = [i for i, bl in enumerate(blocks) if bl.kind == "table" and bl.rows]
            if len(tables) >= len(tkeys):
                ti = tables[len(tkeys) - 1]
                after = sum(1 for k, d in lines.items() if isinstance(k, int) and k > tk and not d[4])
                missing = dict(fonts.missing)  # the first layout already counted every character of the box
                cut = tk
                for m in range(lines[tk][4] - 2, 0, -1):  # data rows to keep, fewest dropped first
                    eng = LayoutEngine(fonts, spec, builder)
                    shorter = replace(blocks[ti], rows=blocks[ti].rows[:m + 1])
                    trial = layout_with_page_rules(eng, blocks[:ti] + [shorter])  # what followed it does not fit
                    tl = _page_lines(trial.pages[0])
                    tt = sorted(k for k, d in tl.items() if d[4] and isinstance(k, int))
                    if (len(trial.pages) == 1 and len(tt) == len(tkeys)
                            and _scale_needed(tl, tt[-1], region, gap) >= S_MIN):
                        engine, first, cut = eng, trial.pages[0], None
                        break
                fonts.missing.clear()
                fonts.missing.update(missing)
    if len(sub.pages) == 1 and first is sub.pages[0] and cut is None:
        return first, engine, None, (0, 0, 0)
    if blocks is None:
        blocks = parse_markdown(text)
    final = _page_lines(first)
    drawn = [final[k][4] for k in sorted(k for k in final if isinstance(k, int))
             if final[k][4] and (cut is None or k < cut)]
    text_lost = after + sum(1 for p in sub.pages[1:] for d in _page_lines(p).values() if not d[4])
    rows_lost = whole = 0
    for i, n in enumerate(len(bl.rows) for bl in blocks if bl.kind == "table" and bl.rows):
        if i < len(drawn):
            rows_lost += max(0, n - drawn[i])
        else:
            rows_lost += n
            whole += 1
    return first, engine, cut, (text_lost, rows_lost, whole)


def build_template_document(template, box_texts: dict, settings=None, directory=None):
    """Typeset ``box_texts`` ({box id: Markdown}) into the template's boxes.

    Returns ``(DocumentIR, warnings)``.  ``settings`` (a
    :class:`~sciscribe.pipeline.RenderSettings`) supplies the typography: its
    page preset fixes the size of the writing relative to the line pitch, its
    style/seed the handwriting, plus fonts, CJK source and math switches; its
    page size and background are replaced by the template's."""
    from ..config import load_json, resolve_style
    from ..fonts.sources import resolve_font_stack
    from ..ir import GUIDE, INK, DocumentIR, GlyphInstance, PageIR, Stroke
    from ..pipeline import RenderSettings, _math_builder

    tpl = resolve_template(template, directory)
    settings = settings or RenderSettings()
    if not isinstance(box_texts, dict):
        raise TemplateError("box_texts must be an object {box id: markdown}")
    ids = [b["id"] for b in tpl["boxes"]]
    warnings: list[str] = [f"unknown box id {k!r} ignored" for k in box_texts if k not in ids]
    for k, v in box_texts.items():
        if k in ids and v is not None and not isinstance(v, str):
            raise TemplateError(f"box {k!r}: text must be a string")
        if isinstance(v, str) and len(v) > MAX_TEXT:
            raise TemplateError(f"box {k!r}: text longer than {MAX_TEXT} characters")

    fonts = resolve_font_stack(settings)  # FONT-030: the same font entry point as the pipeline
    builder = _math_builder(fonts) if settings.math else None
    base = settings.page_spec()
    style = resolve_style(settings.style)
    if style and style not in ("default", "highschool", True):
        lo = load_json(style).get("layout_overrides", {})
        upd = {k: float(lo[k]) for k in ("em", "line_pitch", "cjk_advance") if k in lo}
        if settings.em:
            upd.pop("em", None)
        if settings.line_pitch:
            upd.pop("line_pitch", None)
        base = replace(base, **upd)
    em_ratio = base.em / base.line_pitch  # writing size relative to the line pitch, as on the preset page
    lift_ratio = base.baseline_lift / base.line_pitch

    W, H = tpl["page_mm"]
    page = PageIR(width=W, height=H, number=1,
                  background={"type": "template", "template": tpl["name"],
                              "boxes": [[b["x_mm"], b["y_mm"], b["w_mm"], b["h_mm"]] for b in tpl["boxes"]]})
    occurrences: dict[str, int] = {}
    line_base = 0
    box_info = []
    box_lines: dict[str, set] = {}
    table_rows: dict[int, int] = {}  # line key of a table chunk -> its rows incl. header
    for b in tpl["boxes"]:
        x0, y0, bw, bh = b["x_mm"], b["y_mm"], b["w_mm"], b["h_mm"]
        page.strokes.append(Stroke([(x0, y0), (x0 + bw, y0), (x0 + bw, y0 + bh), (x0, y0 + bh), (x0, y0)],
                                   GUIDE, "frame"))
        info = {"id": b["id"], "label": b["label"], "lines": 0, "overflow_lines": 0, "overflow_rows": 0,
                "table_scale": 1.0}
        box_info.append(info)
        box_lines[b["id"]] = set()
        text = box_texts.get(b["id"])
        if not text or not text.strip():
            continue
        pitch = b["line_pitch_mm"]
        pad = min(PAD_X_MM, bw / 10.0)
        # QA3-4: a box is filled from its left edge, every paragraph alike; a table keeps the rows that fit
        # (a box has no next page to move them to - the field exists once the table page rules are in)
        box_rules = {"paragraph_indent": 0.0, **({"table_min_rows": 1} if hasattr(base, "table_min_rows") else {})}
        spec = replace(base, width=bw, height=bh, margin_left=pad, margin_right=pad, margin_top=0.0,
                       margin_bottom=0.0, line_pitch=pitch, em=em_ratio * pitch, baseline_lift=lift_ratio * pitch,
                       background="blank", name=f"template:{tpl['name']}:{b['id']}", **box_rules)
        inset, vin = min(INSET_MM, bw / 20.0), min(V_INSET_MM, bh / 20.0)
        first, engine, cut, (lost_lines, lost_rows, lost_tables) = _layout_box(
            fonts, spec, builder, text, (inset, vin, bw - inset, bh - vin), TABLE_GAP * pitch)
        # the engine's "table row taller than a page" means "than the box" here; the overflow warnings
        # below say precisely what that cost
        warnings.extend(f"box {b['id']!r}: {w}" for w in engine.warnings if not w.startswith("table row taller"))
        lines_here = _page_lines(first)
        g_off = len(page.glyphs)
        local = sorted(k for k in _lines_used(first) if isinstance(k, int) and (cut is None or k < cut))
        remap = {k: line_base + i for i, k in enumerate(local)}
        gmap: dict[int, int] = {}
        for gi, g in enumerate(first.glyphs):
            if cut is not None and g.line >= cut:
                continue
            gmap[gi] = len(page.glyphs) - g_off
            occ = occurrences.get(g.char, 0)
            occurrences[g.char] = occ + 1
            page.glyphs.append(GlyphInstance(g.char, g.script, g.x + x0, g.y + y0, g.em, g.advance,
                                             line=remap.get(g.line, line_base + len(local)), atom=g.atom,
                                             occurrence=occ, missing=g.missing, source=g.source))
        for si, s in enumerate(first.strokes):
            if s.kind != INK or not s.points:
                continue
            if cut is not None and (_line_key(first, s, si) not in remap or (s.glyph >= 0 and s.glyph not in gmap)):
                continue
            page.strokes.append(Stroke([(px + x0, py + y0) for px, py in s.points], INK, s.role,
                                       gmap[s.glyph] + g_off if s.glyph >= 0 else -1, s.weight,
                                       remap.get(s.line, -1) if s.line >= 0 else -1, s.atom))
        box_lines[b["id"]] = set(remap.values())
        table_rows.update((remap[k], lines_here[k][4]) for k in local if lines_here[k][4])
        line_base += len(local) + 1
        info["lines"] = len(local)
        info["overflow_lines"] = lost_lines
        info["overflow_rows"] = lost_rows
        if lost_lines or lost_rows:
            warnings.append(f"{_box_name(b)}: {_what(lost_lines, lost_rows, lost_tables)} did not fit into "
                            f"{bh:g} mm ({int(bh // pitch)} lines of {pitch:g} mm) and were not written")

    doc = DocumentIR(pages=[page], meta={"generator": "sciscribe", "template": {
        "name": tpl["name"], "page_mm": [W, H], "boxes": box_info}})
    if style:
        from ..style.deformer import StyleDeformer

        deformer = StyleDeformer.from_file(style, seed=settings.seed)
        tweak = (settings.extra or {}).get("style_params")  # Web Studio sliders: callable(StyleParams) -> StyleParams
        if callable(tweak):
            deformer.p = tweak(deformer.p)
        deformer.apply(doc)
        from ..plot import connect_plot_axes  # QA2: the plot axes still meet after the jitter
        connect_plot_axes(doc)
        doc.meta["style"] = str(settings.style)
    _keep_inside_boxes(page, tpl, box_lines, box_info, warnings, table_rows)
    doc.meta["missing_chars"] = dict(sorted(fonts.missing.items(), key=lambda kv: -kv[1]))
    doc.meta["warnings"] = list(warnings)
    return doc, warnings


def _keep_inside_boxes(page, tpl: dict, box_lines: dict, box_info: list, warnings: list,
                       table_rows: dict | None = None) -> None:
    """Nudge deformed lines back into their box (<= SHIFT_MAX_MM, tiny x squeeze); drop what cannot fit.

    A table chunk (``table_rows``: line key -> rows incl. header) that would be dropped is a rigid
    block: it moves up into free space and is shrunk uniformly down to ``S_FLOOR`` instead."""
    from ..ir import INK

    table_rows = table_rows or {}
    groups: dict = {}
    for i, s in enumerate(page.strokes):
        if s.kind == INK and s.points:
            groups.setdefault(_line_key(page, s, i), []).append(i)
    drop_lines: set = set()
    for b, info in zip(tpl["boxes"], box_info):
        inset = min(INSET_MM, b["w_mm"] / 20.0)
        vin = min(V_INSET_MM, b["h_mm"] / 20.0)
        bx0, by0 = b["x_mm"] + inset, b["y_mm"] + vin
        bx1, by1 = b["x_mm"] + b["w_mm"] - inset, b["y_mm"] + b["h_mm"] - vin
        room = bx1 - bx0
        dropped = dropped_rows = dropped_tables = 0
        floor = -math.inf  # lowest ink written so far in this box
        for key in sorted(box_lines[b["id"]]):
            idx = groups.get(key)
            if not idx:
                continue
            pts = [q for i in idx for q in page.strokes[i].points]
            x0 = min(p[0] for p in pts)
            x1 = max(p[0] for p in pts)
            y0 = min(p[1] for p in pts)
            y1 = max(p[1] for p in pts)
            kx, dx, dy, fits = 1.0, 0.0, 0.0, True
            if x1 - x0 > room:
                kx = room / (x1 - x0)
                fits = kx >= 0.85
            if fits:
                nx0, nx1 = x0, x0 + (x1 - x0) * kx
                dx = bx0 - nx0 if nx0 < bx0 else (bx1 - nx1 if nx1 > bx1 else 0.0)
                fits = y1 - y0 <= by1 - by0
            if fits:
                dy = by0 - y0 if y0 < by0 else (by1 - y1 if y1 > by1 else 0.0)
                fits = abs(dy) <= SHIFT_MAX_MM and abs(dx) <= 3 * SHIFT_MAX_MM
            rows = table_rows.get(key, 0)
            if not fits and rows:
                gap = TABLE_GAP * b["line_pitch_mm"]  # kept below the bottom rule too, when there is room
                fit = _table_fit((x0, y0, x1, y1), (bx0, by0, bx1, by1 - gap), floor + gap)
                if fit[0] < 1.0:
                    fit = _table_fit((x0, y0, x1, y1), (bx0, by0, bx1, by1), floor + gap)
                s, cx, top, tdx, tdy, excess = fit
                if s >= S_FLOOR:
                    for i in idx:
                        st = page.strokes[i]
                        st.points = [(cx + (px - cx) * s + tdx, top + (py - top) * s + tdy) for px, py in st.points]
                    for g in page.glyphs:
                        if g.line == key:
                            g.x, g.y = cx + (g.x - cx) * s + tdx, top + (g.y - top) * s + tdy
                            g.em, g.advance = g.em * s, g.advance * s
                    floor = max(floor, top + (y1 - top) * s + tdy)
                    if s < 1.0:
                        info["table_scale"] = min(info["table_scale"], round(s, 3))
                        warnings.append(f"{_box_name(b)}: a table of {rows} row(s) was {excess} for the box "
                                        f"and was written at {s:.0%} size")
                    continue
            if not fits:
                drop_lines.add(key)
                if rows:
                    dropped_rows += rows
                    dropped_tables += 1
                else:
                    dropped += 1
                continue
            if kx != 1.0 or dx or dy:
                for i in idx:
                    s = page.strokes[i]
                    s.points = [(x0 + (px - x0) * kx + dx, py + dy) for px, py in s.points]
                for g in page.glyphs:
                    if g.line == key:
                        g.x = x0 + (g.x - x0) * kx + dx
                        g.y += dy
            floor = max(floor, y1 + dy)
        if dropped or dropped_tables:
            info["lines"] -= dropped + dropped_tables
            info["overflow_lines"] += dropped
            info["overflow_rows"] += dropped_rows
            warnings.append(f"{_box_name(b)}: {_what(dropped, dropped_rows, dropped_tables)} would leave the box "
                            f"and were not written")
    if not drop_lines:
        return
    keep_glyph = [g.line not in drop_lines for g in page.glyphs]
    new_index, glyphs = {}, []
    for i, g in enumerate(page.glyphs):
        if keep_glyph[i]:
            new_index[i] = len(glyphs)
            glyphs.append(g)
    strokes = []
    for i, s in enumerate(page.strokes):
        if s.kind == INK and s.points and _line_key(page, s, i) in drop_lines:
            continue
        if s.glyph >= 0:
            s.glyph = new_index.get(s.glyph, -1)
        strokes.append(s)
    page.glyphs = glyphs
    page.strokes = strokes
