"""Human-Native & Agent-Bidirectional .sciscribe.json Layout Engine v0.3.

Integrates the real pluggable `sciscribe` vector handwriting engine (Chinese + English +
LaTeX math + skeletal chemistry + 4 styles + external fonts + GEO-010 generic path post-processing)
while remaining gracefully runnable even without `sciscribe` installed.

Capabilities:
1. Per-block real vector layout inside exact millimeter boxes (x_mm, y_mm, w_mm, h_mm).
2. Four explicit plot_mode behaviors:
   - 'write'       : real sciscribe vector handwriting strokes
   - 'skip'        : preview-only keep-out box (0 machine strokes — hand-drawn figures/charts!)
   - 'guide_marks' : 4 crisp 3.5 mm corner L-ticks for human ruler/figure alignment
   - 'pen_layer'   : real vector handwriting filtered by pen_layer for multi-pen workflows
3. Optional rigid SE(2) paper-alignment transform (tx_mm, ty_mm, theta_deg) and GEO-010
   generic geometric path post-processing (dejitter / smooth / corners / short_strokes).
4. Deterministic pre-check (clip keep-out, bed overflow, block overlap, TRUE vector overflow).
5. Compact SVG path export for live WYSIWYG canvas + high-res PNG renderer for VLM Agent self-review!
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from .camera import save_image
from .safety import MachineEnvelope, PenProfile, SafetyError, StrokeSpec
from .stem_vector import (
    list_stem_elements,
    render_beam_diagram_block,
    render_data_plot_block,
    render_data_table_block,
    render_stem_diagram_block,
)

STYLE_ALIASES: dict[str, str | None] = {
    "natural": "highschool_normal",
    "highschool_normal": "highschool_normal",
    "neat": "neat_exam",
    "neat_exam": "neat_exam",
    "fast": "rushed_lab",
    "rushed_lab": "rushed_lab",
    "compact": "compact_notes",
    "compact_notes": "compact_notes",
    "none": None,
}

_FONT_CACHE: dict[tuple[str, ...], Any] = {}


def _try_import_sciscribe() -> bool:
    try:
        import sciscribe  # noqa: F401
        return True
    except Exception:
        return False


def list_available_styles_and_fonts() -> dict[str, Any]:
    styles = [
        {"id": "highschool_normal", "label": "自然手写 (highschool_normal)"},
        {"id": "neat_exam", "label": "工整答卷 (neat_exam)"},
        {"id": "rushed_lab", "label": "流畅速写 (rushed_lab)"},
        {"id": "compact_notes", "label": "紧凑笔记 (compact_notes)"},
        {"id": "none", "label": "无变形原始骨架 (none)"},
    ]
    return {
        "sciscribe_engine_available": _try_import_sciscribe(),
        "styles": styles,
        "font_policy": "pluggable_default_stack (supports external_fonts override; never hardcoded)",
    }


def _get_font_stack(external_fonts: list[str] | None = None):
    from sciscribe.fonts.sources import resolve_font_stack

    key = tuple(str(f) for f in (external_fonts or []))
    if key not in _FONT_CACHE:
        _FONT_CACHE[key] = resolve_font_stack(
            fonts=list(key),
            cjk=True,
            symbols=True,
        )
    return _FONT_CACHE[key]


def _block_rect(b: dict[str, Any]) -> tuple[float, float, float, float]:
    x = float(b.get("x_mm", 22.0))
    y = float(b.get("y_mm", 45.0))
    w = max(4.0, float(b.get("w_mm", 40.0)))
    h = max(4.0, float(b.get("h_mm", 15.0)))
    return (x, y, x + w, y + h)


def _rects_overlap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
    return a[0] < b[2] - 0.1 and a[2] > b[0] + 0.1 and a[1] < b[3] - 0.1 and a[3] > b[1] + 0.1


def _apply_se2(pts: list[tuple[float, float]], se2: dict[str, Any] | None) -> list[tuple[float, float]]:
    if not se2:
        return pts
    tx = float(se2.get("tx_mm", 0.0))
    ty = float(se2.get("ty_mm", 0.0))
    deg = float(se2.get("theta_deg", 0.0))
    if abs(tx) < 1e-6 and abs(ty) < 1e-6 and abs(deg) < 1e-6:
        return pts
    cx = float(se2.get("origin_x_mm", 105.0))
    cy = float(se2.get("origin_y_mm", 148.5))
    rad = math.radians(deg)
    c, s = math.cos(rad), math.sin(rad)
    out: list[tuple[float, float]] = []
    for x, y in pts:
        dx, dy = x - cx, y - cy
        nx = cx + dx * c - dy * s + tx
        ny = cy + dx * s + dy * c + ty
        out.append((round(nx, 3), round(ny, 3)))
    return out


def _layout_block_with_sciscribe(
    b: dict[str, Any],
    defaults: dict[str, Any],
) -> tuple[list[list[tuple[float, float]]], dict[str, Any]]:
    """Lay out one text/math/chem block with the real sciscribe vector engine."""
    from sciscribe.config import resolve_style
    from sciscribe.layout.engine import LayoutEngine, PageSpec
    from sciscribe.mathtex import MathTypesetter
    from sciscribe.plot import connect_plot_axes
    from sciscribe.style.deformer import StyleDeformer

    x0, y0, x1, y1 = _block_rect(b)
    bw, bh = x1 - x0, y1 - y0
    em = max(2.2, float(b.get("font_size_mm") or defaults.get("font_size_mm", 5.6)))
    pitch = max(em * 1.15, float(b.get("line_pitch_mm") or defaults.get("line_pitch_mm", 8.0)))
    cspace_mm = float(b.get("char_spacing_mm") if b.get("char_spacing_mm") is not None else defaults.get("char_spacing_mm", 0.0))
    cspace_ratio = max(-0.15, min(0.8, cspace_mm / max(em, 1.0)))
    raw_style = str(b.get("style_preset") or defaults.get("style_preset", "highschool_normal"))
    style_name = STYLE_ALIASES.get(raw_style, raw_style)
    seed = int(defaults.get("seed", 42))
    first_indent_mm = max(0.0, float(b.get("first_line_indent_mm") or 0.0))
    content = str(b.get("content") or "").strip()
    if not content:
        return [], {"overflow_mm": 0.0, "missing_chars": [], "max_y_mm": y0}

    ext_fonts = defaults.get("external_fonts") or []
    fonts = _get_font_stack(ext_fonts)
    fonts.missing.clear()

    pad_x = 1.2
    pad_top = 0.6
    max_indent = max(0.0, bw - pad_x * 2.0 - em * 2.2)
    eff_first_indent = min(first_indent_mm, max_indent)
    # Use tall virtual height so LayoutEngine doesn't split across pages; we measure true ink overflow!
    spec = PageSpec(
        width=max(bw, 12.0),
        height=max(bh * 3.0, 260.0),
        margin_left=pad_x,
        margin_right=pad_x,
        margin_top=pad_top,
        margin_bottom=1.0,
        line_pitch=pitch,
        em=em,
        baseline_lift=max(0.4, pitch * 0.12),
        background="blank",
        cjk_spacing=cspace_ratio,
        paragraph_indent=0.0,
    )

    class _InlineStartEngine(LayoutEngine):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._did_first_indent = False

        def break_lines(self, atoms, max_width, first_indent=0.0):
            if eff_first_indent > 0.05 and not self._did_first_indent:
                self._did_first_indent = True
                return super().break_lines(atoms, max_width, first_indent=max(first_indent, eff_first_indent))
            return super().break_lines(atoms, max_width, first_indent=first_indent)

    engine = _InlineStartEngine(fonts, spec, MathTypesetter(fonts).build)
    doc = engine.layout_markdown(content)
    missing = sorted(fonts.missing.keys())

    if style_name:
        resolved = resolve_style(style_name)
        if resolved:
            deformer = StyleDeformer.from_file(resolved, seed=seed)
            deformer.apply(doc)
            connect_plot_axes(doc)

    polylines: list[list[tuple[float, float]]] = []
    max_local_y = 0.0
    clipped_count = 0
    for page in doc.pages:
        for st in page.ink():
            if len(st.points) < 2:
                continue
            ys = [pt[1] for pt in st.points]
            xs = [pt[0] for pt in st.points]
            max_local_y = max(max_local_y, max(ys))
            # Keep strokes whose vertical body fits inside block box (small 1.2mm descender slack)
            if min(ys) > bh + 1.2:
                clipped_count += 1
                continue
            shifted = [
                (
                    round(max(x0, min(x1, x0 + px)), 3),
                    round(max(y0, min(y1 + 1.0, y0 + py)), 3),
                )
                for px, py in st.points
            ]
            # Drop degenerate zero-length polylines
            plen = sum(math.hypot(b2[0] - a2[0], b2[1] - a2[1]) for a2, b2 in zip(shifted, shifted[1:]))
            if plen >= 0.12:
                polylines.append(shifted)

    overflow_mm = max(0.0, round(max_local_y - bh, 1))
    return polylines, {
        "overflow_mm": overflow_mm,
        "clipped_strokes": clipped_count,
        "missing_chars": missing,
        "max_y_mm": round(y0 + max_local_y, 2),
    }


def _fallback_block_strokes(b: dict[str, Any], defaults: dict[str, Any]) -> tuple[list[list[tuple[float, float]]], dict[str, Any]]:
    x0, y0, x1, y1 = _block_rect(b)
    em = max(2.2, float(b.get("font_size_mm") or defaults.get("font_size_mm", 5.6)))
    pitch = max(em + 1.0, float(b.get("line_pitch_mm") or defaults.get("line_pitch_mm", 8.0)))
    first_indent = max(0.0, float(b.get("first_line_indent_mm") or 0.0))
    content = str(b.get("content") or "").strip()
    lines = [ln for ln in content.splitlines() if ln.strip()] or [str(b.get("label") or "")]
    polylines: list[list[tuple[float, float]]] = []
    y_cur = y0 + em
    for idx_l, ln in enumerate(lines):
        if y_cur > y1 - 0.5:
            break
        sx0 = x0 + 1.0 + (min(first_indent, max(0.0, x1 - x0 - 8.0)) if idx_l == 0 else 0.0)
        frac = min(1.0, max(0.25, len(ln) * (em * 0.65) / max(x1 - sx0 - 1.0, 5.0)))
        sx1 = min(x1 - 1.0, sx0 + (x1 - sx0 - 1.0) * frac)
        if sx1 - sx0 >= 2.0:
            polylines.append([(round(sx0, 2), round(y_cur, 2)), (round(sx1, 2), round(y_cur, 2))])
        y_cur += pitch
    return polylines, {"overflow_mm": 0.0, "clipped_strokes": 0, "missing_chars": [], "max_y_mm": round(y_cur, 2)}


def _guide_mark_polylines(x0: float, y0: float, x1: float, y1: float) -> list[tuple[str, list[tuple[float, float]]]]:
    tick = min(3.5, (x1 - x0) * 0.25, (y1 - y0) * 0.25)
    return [
        ("TL", [(round(x0, 2), round(y0 + tick, 2)), (round(x0, 2), round(y0, 2)), (round(x0 + tick, 2), round(y0, 2))]),
        ("TR", [(round(x1 - tick, 2), round(y0, 2)), (round(x1, 2), round(y0, 2)), (round(x1, 2), round(y0 + tick, 2))]),
        ("BR", [(round(x1, 2), round(y1 - tick, 2)), (round(x1, 2), round(y1, 2)), (round(x1 - tick, 2), round(y1, 2))]),
        ("BL", [(round(x0 + tick, 2), round(y1, 2)), (round(x0, 2), round(y1, 2)), (round(x0, 2), round(y1 - tick, 2))]),
    ]


def _polylines_to_svg_d(polylines: list[list[tuple[float, float]]]) -> str:
    parts: list[str] = []
    for pts in polylines:
        if len(pts) < 2:
            continue
        p0 = pts[0]
        seg = [f"M{p0[0]:.2f} {p0[1]:.2f}"]
        for px, py in pts[1:]:
            seg.append(f"L{px:.2f} {py:.2f}")
        parts.append("".join(seg))
    return " ".join(parts)


def resolve_layout_page(doc: dict[str, Any], page_index: int = 1) -> tuple[list[dict[str, Any]], int, int, str]:
    """Resolve blocks for a 1-indexed page from either v2 pages[] or legacy v1 blocks[]."""
    pages = doc.get("pages")
    if isinstance(pages, list) and pages:
        total = len(pages)
        idx = int(page_index)
        if idx < 1 or idx > total:
            raise SafetyError(f"page_index={idx} outside [1, {total}]")
        pg = pages[idx - 1]
        if not isinstance(pg, dict):
            raise SafetyError(f"page #{idx} must be an object")
        return list(pg.get("blocks") or []), total, idx, str(pg.get("title") or f"第 {idx} 页")
    if int(page_index) != 1:
        raise SafetyError(f"single-page layout does not have page_index={page_index}")
    return list(doc.get("blocks") or []), 1, 1, str(doc.get("title") or "第 1 页")


def resolve_layout_page_obj(doc: dict[str, Any], page_index: int = 1) -> dict[str, Any]:
    """Return the raw page dict for a 1-indexed page (or empty dict for legacy v1)."""
    pages = doc.get("pages")
    if isinstance(pages, list) and pages:
        idx = int(page_index)
        if 1 <= idx <= len(pages) and isinstance(pages[idx - 1], dict):
            return pages[idx - 1]
    return {}


def render_layout_vectors(
    doc: dict[str, Any],
    env: MachineEnvelope,
    *,
    pen_layer_filter: str | None = None,
    se2: dict[str, Any] | None = None,
    page_index: int = 1,
    pen_profile: PenProfile | None = None,
) -> dict[str, Any]:
    """Full vector layout pass: sciscribe text/LaTeX + native STEM vector blocks + paper/locked-zone precheck."""
    blocks, page_count, resolved_page, page_title = resolve_layout_page(doc, page_index)
    page_obj = resolve_layout_page_obj(doc, resolved_page)
    defaults = doc.get("defaults") or {}
    pap = doc.get("paper") or {}
    eff_se2 = se2 if se2 is not None else (page_obj.get("se2") or doc.get("se2"))
    keepout = env.keepout_rect_page()
    hole_x_max = float(pap.get("hole_keepout_x_max_mm") or 0.0)
    locked_zones = list(pap.get("locked_zones") or []) + list(page_obj.get("locked_zones") or [])
    writable = (
        max(env.left_channel_x_max_mm + 1.0, hole_x_max),
        env.clip_y_page_min_mm,
        env.y_max_mm - 1.0,
        -env.x_min_mm - 1.0,
    )
    use_real = _try_import_sciscribe()
    min_seg = pen_profile.min_segment_mm if pen_profile is not None else 0.15
    min_hatch = pen_profile.min_hatch_spacing_mm if pen_profile is not None else 0.8

    issues: list[dict[str, Any]] = []
    rects: list[tuple[str, str, tuple[float, float, float, float]]] = []
    counts = {"write": 0, "skip": 0, "guide_marks": 0, "pen_layer": 0}
    pen_layers_summary: dict[str, dict[str, Any]] = {}
    total_chars = 0
    total_strokes = 0
    total_ink_mm = 0.0
    blocks_vectors: list[dict[str, Any]] = []

    for idx, b in enumerate(blocks):
        bid = str(b.get("id") or f"blk_{idx + 1}")
        label = str(b.get("label") or bid)
        kind = str(b.get("kind") or "text").strip().lower()
        pmode = str(b.get("plot_mode") or "write")
        layer = str(b.get("pen_layer") or "pen_1_black")
        counts[pmode] = counts.get(pmode, 0) + 1
        r = _block_rect(b)
        rects.append((bid, label, r))
        content = str(b.get("content") or "")
        if pmode != "skip":
            total_chars += len(content.replace("\n", "").replace(" ", ""))

        if pmode != "skip":
            check_rect = r
            if eff_se2 and (abs(float(eff_se2.get("tx_mm", 0.0))) > 1e-6
                            or abs(float(eff_se2.get("ty_mm", 0.0))) > 1e-6
                            or abs(float(eff_se2.get("theta_deg", 0.0))) > 1e-6):
                corners_t = _apply_se2([(r[0], r[1]), (r[2], r[1]), (r[2], r[3]), (r[0], r[3])], eff_se2)
                cxs = [p[0] for p in corners_t]
                cys = [p[1] for p in corners_t]
                check_rect = (min(cxs), min(cys), max(cxs), max(cys))
            if _rects_overlap(check_rect, keepout):
                issues.append({
                    "severity": "error", "code": "CLIP_KEEPOUT", "block_id": bid,
                    "message": f"区块「{label}」进入顶部燕尾夹禁区 (Y < {env.clip_y_page_min_mm} mm)",
                })
            if hole_x_max > 0.0 and check_rect[0] < hole_x_max - 0.1:
                issues.append({
                    "severity": "error", "code": "HOLE_KEEPOUT", "block_id": bid,
                    "message": f"区块「{label}」侵入左侧活页装订孔禁区 (X < {hole_x_max:.0f} mm)",
                })
            for lz in locked_zones:
                lrect = lz.get("rect_mm") if isinstance(lz, dict) else None
                if isinstance(lrect, (list, tuple)) and len(lrect) == 4:
                    lr_t = (float(lrect[0]), float(lrect[1]), float(lrect[2]), float(lrect[3]))
                    if _rects_overlap(check_rect, lr_t):
                        issues.append({
                            "severity": "error", "code": "LOCKED_ZONE", "block_id": bid,
                            "message": f"区块「{label}」侵入锁定禁写区「{lz.get('label', '锁定栏')}」",
                        })
            if check_rect[0] < writable[0] or check_rect[1] < writable[1] or check_rect[2] > writable[2] or check_rect[3] > writable[3]:
                issues.append({
                    "severity": "error", "code": "OUT_OF_BOUNDS", "block_id": bid,
                    "message": f"区块「{label}」超出安全书写范围 ({writable[0]:.0f}..{writable[2]:.0f}, {writable[1]:.0f}..{writable[3]:.0f} mm)",
                })

        if pmode == "skip" or (pen_layer_filter and layer != pen_layer_filter):
            blocks_vectors.append({
                "block_id": bid, "label": label, "kind": kind, "plot_mode": pmode, "pen_layer": layer,
                "polylines": [], "path_d": "", "stroke_count": 0, "overflow_mm": 0.0, "missing_chars": [],
            })
            continue

        if pmode == "guide_marks":
            gms = _guide_mark_polylines(*r)
            polys = [_apply_se2(pts, eff_se2) for _, pts in gms]
            meta: dict[str, Any] = {"overflow_mm": 0.0, "clipped_strokes": 0, "missing_chars": []}
        elif pmode in ("write", "pen_layer"):
            if kind == "data_plot":
                polys, meta = render_data_plot_block(b, defaults, min_segment_mm=min_seg)
            elif kind == "data_table":
                polys, meta = render_data_table_block(b, defaults, min_segment_mm=min_seg)
            elif kind == "beam_diagram":
                polys, meta = render_beam_diagram_block(b, defaults, min_segment_mm=min_seg, min_hatch_spacing_mm=min_hatch)
            elif kind == "stem_diagram":
                polys, meta = render_stem_diagram_block(b, defaults, min_segment_mm=min_seg)
            else:
                if use_real:
                    polys, meta = _layout_block_with_sciscribe(b, defaults)
                else:
                    polys, meta = _fallback_block_strokes(b, defaults)
            polys = [_apply_se2(pts, eff_se2) for pts in polys]
            if meta.get("overflow_mm", 0.0) > 0.8:
                issues.append({
                    "severity": "warning", "code": "TEXT_OVERFLOW", "block_id": bid,
                    "message": f"区块「{label}」真实笔迹超出框底 {meta['overflow_mm']:.1f} mm（请拉高文本框或缩小字号）",
                })
            if meta.get("missing_chars"):
                issues.append({
                    "severity": "warning", "code": "MISSING_GLYPHS", "block_id": bid,
                    "message": f"区块「{label}」含字库缺字: {''.join(meta['missing_chars'][:10])}",
                })
        else:
            raise SafetyError(f"block {bid!r} has unknown plot_mode {pmode!r}")

        blk_ink = sum(
            sum(math.hypot(p2[0] - p1[0], p2[1] - p1[1]) for p1, p2 in zip(pts, pts[1:]))
            for pts in polys
        )
        total_strokes += len(polys)
        total_ink_mm += blk_ink
        lsum = pen_layers_summary.setdefault(layer, {"blocks": 0, "strokes": 0, "ink_mm": 0.0})
        lsum["blocks"] += 1
        lsum["strokes"] += len(polys)
        lsum["ink_mm"] = round(lsum["ink_mm"] + blk_ink, 1)

        bv_item: dict[str, Any] = {
            "block_id": bid,
            "label": label,
            "kind": kind,
            "plot_mode": pmode,
            "pen_layer": layer,
            "polylines": polys,
            "path_d": _polylines_to_svg_d(polys),
            "stroke_count": len(polys),
            "ink_mm": round(blk_ink, 1),
            "overflow_mm": meta.get("overflow_mm", 0.0),
            "missing_chars": meta.get("missing_chars", []),
        }
        if "plot_stats" in meta:
            bv_item["plot_stats"] = meta["plot_stats"]
        if "mechanics" in meta:
            mech = meta["mechanics"]
            bv_item["mechanics_summary"] = {
                "reactions": mech["reactions"],
                "max_abs_shear_kn": mech["max_abs_shear_kn"],
                "max_abs_moment_knm": mech["max_abs_moment_knm"],
                "zero_shear_x_m": mech["zero_shear_x_m"],
            }
        blocks_vectors.append(bv_item)

    # Pairwise overlap check
    for i in range(len(rects)):
        for j in range(i + 1, len(rects)):
            id1, lb1, r1 = rects[i]
            id2, lb2, r2 = rects[j]
            if _rects_overlap(r1, r2):
                issues.append({
                    "severity": "warning", "code": "BLOCK_OVERLAP", "block_id": f"{id1},{id2}",
                    "message": f"区块「{lb1}」与「{lb2}」存在重叠，可能压字或侵入留白区",
                })

    if total_strokes > env.max_strokes_per_batch:
        issues.append({
            "severity": "warning", "code": "STROKE_BUDGET", "block_id": "document",
            "message": f"总笔画 {total_strokes} 超过单批上限 {env.max_strokes_per_batch}（可在配置调大上限或分页/分层书写）",
        })

    has_errors = any(it["severity"] == "error" for it in issues)
    precheck = {
        "ok": not has_errors,
        "engine": "sciscribe" if use_real else "fallback",
        "page_index": resolved_page,
        "page_count": page_count,
        "page_title": page_title,
        "error_count": sum(1 for it in issues if it["severity"] == "error"),
        "warning_count": sum(1 for it in issues if it["severity"] == "warning"),
        "block_counts": counts,
        "pen_layers": pen_layers_summary,
        "estimated_chars": total_chars,
        "total_strokes": total_strokes,
        "total_ink_mm": round(total_ink_mm, 1),
        "issues": issues,
    }
    return {
        "ok": precheck["ok"],
        "engine": precheck["engine"],
        "page_index": resolved_page,
        "page_count": page_count,
        "precheck": precheck,
        "blocks": blocks_vectors,
    }


def precheck_layout(doc: dict[str, Any], env: MachineEnvelope, *, page_index: int = 1) -> dict[str, Any]:
    return render_layout_vectors(doc, env, page_index=page_index)["precheck"]


def compile_layout_to_strokes(
    doc: dict[str, Any],
    env: MachineEnvelope,
    *,
    pen_layer_filter: str | None = None,
    se2: dict[str, Any] | None = None,
    page_index: int = 1,
    pen_profile: PenProfile | None = None,
) -> tuple[list[StrokeSpec], list[dict[str, Any]], list[dict[str, Any]]]:
    """Compile a .sciscribe.json layout page into safe StrokeSpecs + compact & full eval cells."""
    eff_env = pen_profile.effective_envelope(env) if pen_profile is not None else env
    defaults = doc.get("defaults") or {}
    if pen_profile is not None:
        default_z = pen_profile.z_down_mm
        default_feed = eff_env.default_feed_mm_min
    else:
        default_z = float(defaults["z_mm"]) if defaults.get("z_mm") is not None else eff_env.default_z_mm
        default_feed = float(defaults["feed_mm_min"]) if defaults.get("feed_mm_min") is not None else eff_env.default_feed_mm_min
    page_obj = resolve_layout_page_obj(doc, page_index)
    eff_se2 = se2 if se2 is not None else (page_obj.get("se2") or doc.get("se2"))
    blocks_page, _, _, _ = resolve_layout_page(doc, page_index)

    rendered = render_layout_vectors(
        doc, eff_env,
        pen_layer_filter=pen_layer_filter,
        se2=eff_se2,
        page_index=page_index,
        pen_profile=pen_profile,
    )
    if not rendered["precheck"]["ok"]:
        errs = [it["message"] for it in rendered["precheck"]["issues"] if it["severity"] == "error"]
        raise SafetyError(f"layout precheck failed: {'; '.join(errs)}")
    block_map = {str(b.get("id") or f"blk_{i + 1}"): b for i, b in enumerate(blocks_page)}

    # Optional GEO-010 generic path post-processing (dejitter / smooth / short_strokes)
    pp_cfg_raw = defaults.get("postprocess")
    pp_fn = None
    if pp_cfg_raw and _try_import_sciscribe():
        try:
            from sciscribe.gcode.optimize import Path as GPath
            from sciscribe.gcode.postprocess import PostProcessConfig, postprocess_paths

            pp_cfg = PostProcessConfig.from_dict(pp_cfg_raw)
            if pp_cfg.active():
                def _apply_pp(polys: list[list[tuple[float, float]]], base_feed: float):
                    gpaths = [GPath(points=list(p)) for p in polys]
                    out_paths, _ = postprocess_paths(gpaths, pp_cfg)
                    return [(list(gp.points), max(50.0, base_feed * gp.feed_factor)) for gp in out_paths]
                pp_fn = _apply_pp
        except Exception:
            pp_fn = None

    strokes: list[StrokeSpec] = []
    cells_meta: list[dict[str, Any]] = []
    eval_cells_full: list[dict[str, Any]] = []

    for bv in rendered["blocks"]:
        bid = bv["block_id"]
        pmode = bv["plot_mode"]
        polys = bv["polylines"]
        if pmode == "skip" or not polys:
            continue

        b = block_map.get(bid, {})
        x0, y0, x1, y1 = _block_rect(b)
        z = float(b["z_mm"]) if b.get("z_mm") is not None else default_z
        feed = float(b.get("feed_mm_min") or default_feed)

        if pp_fn is not None and pmode in ("write", "pen_layer") and bv.get("kind", "text") == "text":
            processed = pp_fn(polys, feed)
        else:
            processed = [(pts, feed) for pts in polys]

        all_expected: list[dict[str, Any]] = []
        for si, (pts, st_feed) in enumerate(processed):
            if len(pts) < 2:
                continue
            slabel = f"{bid}_s{si + 1}"
            strokes.append(StrokeSpec(bid, pts, z_mm=z, feed_mm_min=st_feed, pen_down=True, stroke_label=slabel))
            all_expected.append({"label": slabel, "points_mm": pts})

        all_xs = [pt[0] for st in all_expected for pt in st["points_mm"]]
        all_ys = [pt[1] for st in all_expected for pt in st["points_mm"]]
        if all_xs and all_ys:
            bb = [round(min(all_xs) - 1.5, 2), round(min(all_ys) - 1.5, 2),
                  round(max(all_xs) + 1.5, 2), round(max(all_ys) + 1.5, 2)]
        else:
            bb = [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)]
        base_cell = {
            "id": bid,
            "label": bv["label"],
            "kind": bv.get("kind", "text"),
            "plot_mode": pmode,
            "pen_layer": bv["pen_layer"],
            "z_mm": z,
            "stroke_count": len(all_expected),
            "bbox_mm": bb,
        }
        cells_meta.append({**base_cell, "expected_strokes_mm": all_expected[:8]})
        eval_cells_full.append({**base_cell, "expected_strokes_mm": all_expected})

    if not strokes:
        raise SafetyError("layout produced zero executable strokes (all blocks skipped or filtered out)")
    return strokes, cells_meta, eval_cells_full


def render_layout_preview_png(
    doc: dict[str, Any],
    env: MachineEnvelope,
    out_path: Path,
    *,
    bg_img_bgr: np.ndarray | None = None,
    px_per_mm: float = 5.0,
    se2: dict[str, Any] | None = None,
    page_index: int = 1,
    pen_layer_filter: str | None = None,
) -> dict[str, Any]:
    """Render a crisp two-color (black ink + graphite pencil) visual PNG for VLM Agent & Human inspection."""
    blocks_page, _, _, _ = resolve_layout_page(doc, page_index)
    rendered = render_layout_vectors(
        doc, env,
        pen_layer_filter=pen_layer_filter,
        se2=se2 if se2 is not None else doc.get("se2"),
        page_index=page_index,
    )
    w_px = int(round(210.0 * px_per_mm))
    h_px = int(round(297.0 * px_per_mm))

    if bg_img_bgr is not None and bg_img_bgr.size > 0:
        canvas = cv2.resize(bg_img_bgr, (w_px, h_px), interpolation=cv2.INTER_AREA)
        canvas = cv2.addWeighted(canvas, 0.55, np.full_like(canvas, 255), 0.45, 0)
    else:
        canvas = np.full((h_px, w_px, 3), 255, dtype=np.uint8)

    k = px_per_mm
    pap = doc.get("paper") or {}
    if pap.get("show_grid", False):
        gp = max(2.0, float(pap.get("grid_pitch_mm") or 5.0))
        gx = 20.0
        while gx <= 185.0:
            col = (210, 232, 215) if abs((gx - 20.0) % 10.0) < 0.1 else (232, 244, 235)
            cv2.line(canvas, (int(gx * k), int(40 * k)), (int(gx * k), int(265 * k)), col, 1)
            gx += gp
        gy = 40.0
        while gy <= 265.0:
            col = (210, 232, 215) if abs((gy - 40.0) % 10.0) < 0.1 else (232, 244, 235)
            cv2.line(canvas, (int(20 * k), int(gy * k)), (int(185 * k), int(gy * k)), col, 1)
            gy += gp
    elif pap.get("show_rules", True):
        pitch = max(4.0, float(pap.get("rule_pitch_mm", 8.0)))
        y = 46.0
        while y <= 262.0:
            cv2.line(canvas, (int(20 * k), int(y * k)), (int(185 * k), int(y * k)), (225, 228, 235), 1)
            y += pitch

    # Draw binding-hole keepout & locked teacher-grade zones
    hole_x = float(pap.get("hole_keepout_x_max_mm") or 0.0)
    if hole_x > 0:
        ov = canvas.copy()
        cv2.rectangle(ov, (0, 0), (int(hole_x * k), h_px), (235, 225, 255), -1)
        canvas = cv2.addWeighted(ov, 0.35, canvas, 0.65, 0)
    for lz in pap.get("locked_zones") or []:
        lr = lz.get("rect_mm") if isinstance(lz, dict) else None
        if isinstance(lr, (list, tuple)) and len(lr) == 4:
            lp0 = (int(round(float(lr[0]) * k)), int(round(float(lr[1]) * k)))
            lp1 = (int(round(float(lr[2]) * k)), int(round(float(lr[3]) * k)))
            ov = canvas.copy()
            cv2.rectangle(ov, lp0, lp1, (200, 215, 255), -1)
            canvas = cv2.addWeighted(ov, 0.4, canvas, 0.6, 0)
            cv2.rectangle(canvas, lp0, lp1, (80, 100, 210), 1)

    # Draw red clip keep-out & green writable envelope
    clip_y = int(round(env.clip_y_page_min_mm * k))
    left_x = int(round(env.left_channel_x_max_mm * k))
    overlay = canvas.copy()
    cv2.rectangle(overlay, (left_x, 0), (w_px, clip_y), (220, 220, 255), -1)
    canvas = cv2.addWeighted(overlay, 0.35, canvas, 0.65, 0)
    cv2.rectangle(canvas, (left_x, 0), (w_px, clip_y), (60, 60, 230), 2)
    cv2.rectangle(canvas, (left_x + int(k), clip_y),
                  (int(round(env.y_max_mm * k)), int(round(-env.x_min_mm * k))), (60, 180, 75), 1)

    # Draw block frames + real vector strokes (black ink vs graphite gray pencil!)
    vec_map = {bv["block_id"]: bv for bv in rendered["blocks"]}
    for idx, b in enumerate(blocks_page):
        bid = str(b.get("id") or f"blk_{idx + 1}")
        pmode = str(b.get("plot_mode") or "write")
        layer = str(b.get("pen_layer") or "pen_1_black")
        x0, y0, x1, y1 = _block_rect(b)
        p0, p1 = (int(round(x0 * k)), int(round(y0 * k))), (int(round(x1 * k)), int(round(y1 * k)))
        if pmode == "skip":
            ov = canvas.copy()
            cv2.rectangle(ov, p0, p1, (190, 230, 255), -1)
            canvas = cv2.addWeighted(ov, 0.35, canvas, 0.65, 0)
            cv2.rectangle(canvas, p0, p1, (20, 140, 230), 2)
            cv2.putText(canvas, f"SKIP: {bid}", (p0[0] + 6, p0[1] + 22),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.55, (20, 110, 190), 2, cv2.LINE_AA)
        elif pmode == "guide_marks":
            cv2.rectangle(canvas, p0, p1, (210, 170, 240), 1)
        elif "pencil" in layer:
            cv2.rectangle(canvas, p0, p1, (180, 185, 195), 1)
        else:
            cv2.rectangle(canvas, p0, p1, (220, 190, 170), 1)

        bv = vec_map.get(bid)
        if not bv:
            continue
        if pmode == "guide_marks":
            ink_col = (130, 50, 160)
        elif "pencil" in layer:
            ink_col = (98, 96, 94)  # graphite pencil gray!
        elif pmode == "pen_layer":
            ink_col = (160, 60, 25)
        else:
            ink_col = (28, 30, 42)
        thick = 1 if ("pencil" in layer and bv.get("kind") in ("data_plot", "data_table", "beam_diagram", "stem_diagram")) else 2
        for pts in bv["polylines"]:
            arr = np.array([(int(round(px * k)), int(round(py * k))) for px, py in pts], dtype=np.int32)
            if len(arr) >= 2:
                cv2.polylines(canvas, [arr], False, ink_col, thickness=thick, lineType=cv2.LINE_AA)

    if w_px > 960:
        canvas = cv2.resize(canvas, (960, int(round(h_px * 960.0 / w_px))), interpolation=cv2.INTER_AREA)
    save_image(out_path, canvas, quality=92)
    return {
        "preview_path": str(out_path),
        "engine": rendered["engine"],
        "page_index": rendered["page_index"],
        "page_count": rendered["page_count"],
        "precheck": rendered["precheck"],
    }
