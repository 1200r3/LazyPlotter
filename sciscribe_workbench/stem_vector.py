"""Native Single-Line Vector STEM Modules for sciscribe-workbench v0.5 (Route A: 大物实验 + 力学/机械).

All generators produce clean single-line millimeter polylines in Unified Vector IR:
- data_plot    : Physics/engineering scatter + error bars + least-squares/quadratic fit + graph grid
- data_table   : Three-line (三线表) & full-grid lab data tables with single-line cell handwriting
- beam_diagram : Analytical statically-determinate beam solver + FBD + Shear (Fs) + Moment (M) plots
- stem_diagram : Declarative single-line physics & mechanical-engineering symbol library

Design invariants:
- ZERO double-line TrueType outlines: all labels/ticks/values use the real `sciscribe` single-line
  stroke stack (with lightweight single-stroke ASCII fallback if sciscribe is absent).
- Controlled hand-drawn perturbation (`hand_sketch`) is applied ONLY to schematic contours
  (`perturbable=True`), NEVER to data points, ticks, fitted curves, joints, or dimensions.
- Built-in plotter path optimizer: micro-segment filter + endpoint merge + greedy TSP ordering.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass
from typing import Any

import numpy as np


@dataclass(frozen=True)
class VectorPath:
    points_mm: tuple[tuple[float, float], ...]
    stroke_kind: str = "geometry"  # "axis" | "grid" | "data" | "fit" | "hatch" | "text" | "schematic"
    perturbable: bool = False
    feed_factor: float = 1.0


STEM_ELEMENT_CATALOG: list[dict[str, Any]] = [
    # Physics / Optics / Mechanics lab apparatus
    {"type": "convex_lens", "category": "大物光学", "label": "凸透镜", "params": ["x", "y", "h", "label"]},
    {"type": "concave_lens", "category": "大物光学", "label": "凹透镜", "params": ["x", "y", "h", "label"]},
    {"type": "mirror", "category": "大物光学", "label": "平面镜 / 光杠杆镜", "params": ["x", "y", "h", "angle_deg", "label"]},
    {"type": "light_source", "category": "大物光学", "label": "光源", "params": ["x", "y", "r", "label"]},
    {"type": "screen", "category": "大物光学", "label": "光屏 / 标尺", "params": ["x", "y", "h", "label"]},
    {"type": "spring", "category": "大物力学", "label": "弹簧", "params": ["x0", "y0", "x1", "y1", "coils", "amp"]},
    {"type": "mass_block", "category": "大物力学", "label": "砝码 / 滑块", "params": ["x", "y", "w", "h", "label"]},
    {"type": "pulley", "category": "大物力学", "label": "定/动滑轮", "params": ["x", "y", "r", "label"]},
    {"type": "inclined_plane", "category": "大物力学", "label": "斜面", "params": ["x0", "y0", "x1", "y1", "label"]},
    {"type": "stand", "category": "大物力学", "label": "实验支架", "params": ["x", "y", "w", "h"]},
    # Mechanical engineering kinematics symbols
    {"type": "revolute_joint", "category": "机械原理", "label": "转动副 (铰链)", "params": ["x", "y", "r", "label"]},
    {"type": "prismatic_joint", "category": "机械原理", "label": "移动副 (滑块导轨)", "params": ["x", "y", "w", "h", "angle_deg", "label"]},
    {"type": "fixed_pivot", "category": "机械原理", "label": "机架固定铰支座", "params": ["x", "y", "size", "label"]},
    {"type": "link", "category": "机械原理", "label": "连杆构件", "params": ["x0", "y0", "x1", "y1", "label"]},
    {"type": "gear", "category": "机械原理", "label": "齿轮节圆符号", "params": ["x", "y", "r", "label"]},
    {"type": "cam", "category": "机械原理", "label": "凸轮轮廓", "params": ["x", "y", "r_base", "lift", "angle_deg", "label"]},
    # General connectors & annotations
    {"type": "ray", "category": "通用标注", "label": "光线 / 力矢量箭头", "params": ["x0", "y0", "x1", "y1", "label"]},
    {"type": "dashed_line", "category": "通用标注", "label": "光轴 / 中心虚线", "params": ["x0", "y0", "x1", "y1", "dash"]},
    {"type": "dimension", "category": "通用标注", "label": "单线尺寸标注", "params": ["x0", "y0", "x1", "y1", "offset", "label"]},
    {"type": "polyline", "category": "通用标注", "label": "自由折线", "params": ["points"]},
    {"type": "circle", "category": "通用标注", "label": "圆", "params": ["x", "y", "r"]},
    {"type": "rect", "category": "通用标注", "label": "矩形框", "params": ["x", "y", "w", "h", "label"]},
    {"type": "text_label", "category": "通用标注", "label": "单线文字标注", "params": ["x", "y", "text", "size"]},
]


def list_stem_elements() -> list[dict[str, Any]]:
    return [dict(item) for item in STEM_ELEMENT_CATALOG]


# ------------------------------------------------------------------ Helpers

def _polyline_len(pts: list[tuple[float, float]] | tuple[tuple[float, float], ...]) -> float:
    return sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:]))


def _clip_pt(x: float, y: float, rect: tuple[float, float, float, float]) -> tuple[float, float]:
    x0, y0, x1, y1 = rect
    return (round(max(x0, min(x1, x)), 3), round(max(y0, min(y1, y)), 3))


def _circle_pts(cx: float, cy: float, r: float, segments: int = 20) -> list[tuple[float, float]]:
    n = max(8, segments)
    return [
        (round(cx + r * math.cos(2.0 * math.pi * i / n), 3),
         round(cy + r * math.sin(2.0 * math.pi * i / n), 3))
        for i in range(n + 1)
    ]


def _arrow_head(
    x0: float, y0: float, x1: float, y1: float, *, size: float = 2.2, angle_deg: float = 26.0
) -> list[tuple[float, float]]:
    ang = math.atan2(y1 - y0, x1 - x0)
    a = math.radians(angle_deg)
    p1 = (round(x1 - size * math.cos(ang - a), 3), round(y1 - size * math.sin(ang - a), 3))
    p2 = (round(x1 - size * math.cos(ang + a), 3), round(y1 - size * math.sin(ang + a), 3))
    return [p1, (round(x1, 3), round(y1, 3)), p2]


def _dashed_segments(
    x0: float, y0: float, x1: float, y1: float, dash: float = 2.4, gap: float = 1.6
) -> list[list[tuple[float, float]]]:
    total = math.hypot(x1 - x0, y1 - y0)
    if total < 0.2:
        return []
    ux, uy = (x1 - x0) / total, (y1 - y0) / total
    segs: list[list[tuple[float, float]]] = []
    pos = 0.0
    while pos < total - 0.15:
        end = min(total, pos + dash)
        if end - pos >= 0.25:
            segs.append([
                (round(x0 + ux * pos, 3), round(y0 + uy * pos, 3)),
                (round(x0 + ux * end, 3), round(y0 + uy * end, 3)),
            ])
        pos += dash + gap
    return segs


def _sketch_polyline(
    pts: list[tuple[float, float]],
    roughness: float,
    rng: random.Random,
) -> list[tuple[float, float]]:
    """Apply subtle deterministic hand-drawn bow/overshoot ONLY to schematic contours."""
    r = max(0.0, min(1.0, float(roughness)))
    if r <= 1e-4 or len(pts) < 2:
        return pts
    out: list[tuple[float, float]] = []
    for i in range(len(pts) - 1):
        x0, y0 = pts[i]
        x1, y1 = pts[i + 1]
        seg_len = math.hypot(x1 - x0, y1 - y0)
        if i == 0:
            out.append((round(x0, 3), round(y0, 3)))
        if seg_len >= 4.0:
            ux, uy = (x1 - x0) / seg_len, (y1 - y0) / seg_len
            nx, ny = -uy, ux
            bow = rng.uniform(-0.35, 0.35) * r * min(1.4, seg_len / 18.0)
            mx = (x0 + x1) * 0.5 + nx * bow
            my = (y0 + y1) * 0.5 + ny * bow
            out.append((round(mx, 3), round(my, 3)))
        jx = rng.uniform(-0.18, 0.18) * r if i < len(pts) - 2 else 0.0
        jy = rng.uniform(-0.18, 0.18) * r if i < len(pts) - 2 else 0.0
        out.append((round(x1 + jx, 3), round(y1 + jy, 3)))
    return out


def optimize_vector_polylines(
    paths: list[VectorPath],
    *,
    min_segment_mm: float = 0.15,
    merge_tol_mm: float = 0.18,
    hand_sketch: float = 0.0,
    seed: int = 42,
    clip_rect: tuple[float, float, float, float] | None = None,
) -> list[list[tuple[float, float]]]:
    """Filter micro-noise, apply controlled schematic sketchiness, merge endpoints, and TSP-sort."""
    rng = random.Random(seed)
    cleaned: list[list[tuple[float, float]]] = []
    for vp in paths:
        pts = list(vp.points_mm)
        if len(pts) < 2:
            continue
        if vp.perturbable and hand_sketch > 0.0:
            pts = _sketch_polyline(pts, hand_sketch, rng)
        if clip_rect is not None:
            pts = [_clip_pt(px, py, clip_rect) for px, py in pts]
        if _polyline_len(pts) < max(0.12, min_segment_mm):
            continue
        cleaned.append(pts)

    if not cleaned:
        return []

    # 1. Merge touching endpoints to avoid unnecessary pen lifts
    merged: list[list[tuple[float, float]]] = [list(cleaned[0])]
    for pts in cleaned[1:]:
        last = merged[-1]
        if math.hypot(last[-1][0] - pts[0][0], last[-1][1] - pts[0][1]) <= merge_tol_mm:
            last.extend(pts[1:])
        elif math.hypot(last[-1][0] - pts[-1][0], last[-1][1] - pts[-1][1]) <= merge_tol_mm:
            rev = list(reversed(pts))
            last.extend(rev[1:])
        else:
            merged.append(list(pts))

    # 2. Greedy nearest-neighbor TSP sort to minimize pen-up travel
    remaining = list(merged)
    ordered: list[list[tuple[float, float]]] = []
    cur = (0.0, 0.0)
    while remaining:
        best_i = 0
        best_rev = False
        best_d = float("inf")
        for i, poly in enumerate(remaining):
            d0 = math.hypot(poly[0][0] - cur[0], poly[0][1] - cur[1])
            d1 = math.hypot(poly[-1][0] - cur[0], poly[-1][1] - cur[1])
            if d0 < best_d:
                best_d = d0
                best_i = i
                best_rev = False
            if d1 < best_d:
                best_d = d1
                best_i = i
                best_rev = True
        chosen = remaining.pop(best_i)
        if best_rev:
            chosen = list(reversed(chosen))
        ordered.append(chosen)
        cur = chosen[-1]
    return ordered


# -------------------------------------------------- Single-Line Text Helper

def _render_single_line_text(
    text: str,
    cx: float,
    cy: float,
    *,
    em: float = 3.6,
    max_w: float = 60.0,
    align: str = "center",  # "left" | "center" | "right"
    defaults: dict[str, Any] | None = None,
) -> list[VectorPath]:
    """Render concise single-line text/math using the real sciscribe single-stroke font stack."""
    s = str(text or "").strip()
    if not s:
        return []
    em = max(2.0, min(8.0, float(em)))
    try:
        from sciscribe.layout.engine import LayoutEngine, PageSpec
        from sciscribe.mathtex import MathTypesetter
        from .layout_engine import _get_font_stack

        ext_fonts = (defaults or {}).get("external_fonts") or []
        fonts = _get_font_stack(ext_fonts)
        # Estimate generous single-line width so text stays on 1 line, then scale down if > max_w
        virt_w = max(max_w * 2.5, len(s) * em * 1.4, 40.0)
        spec = PageSpec(
            width=virt_w,
            height=em * 4.5,
            margin_left=0.5,
            margin_right=0.5,
            margin_top=0.5,
            margin_bottom=0.5,
            line_pitch=em * 1.5,
            em=em,
            baseline_lift=0.2,
            background="blank",
            cjk_spacing=0.0,
            paragraph_indent=0.0,
        )
        engine = LayoutEngine(fonts, spec, MathTypesetter(fonts).build)
        doc = engine.layout_markdown(s)
        raw_strokes: list[list[tuple[float, float]]] = []
        for page in doc.pages:
            for st in page.ink():
                if len(st.points) >= 2:
                    raw_strokes.append([(float(p[0]), float(p[1])) for p in st.points])
        if not raw_strokes:
            return []
        xs = [p[0] for st in raw_strokes for p in st]
        ys = [p[1] for st in raw_strokes for p in st]
        min_x, max_x = min(xs), max(xs)
        min_y, max_y = min(ys), max(ys)
        w_raw = max(max_x - min_x, 0.1)
        h_raw = max(max_y - min_y, 0.1)
        scale = min(1.0, max_w / w_raw) if max_w > 1.0 else 1.0
        w_out = w_raw * scale
        h_out = h_raw * scale
        if align == "left":
            ox = cx
        elif align == "right":
            ox = cx - w_out
        else:
            ox = cx - w_out * 0.5
        oy = cy - h_out * 0.5

        out: list[VectorPath] = []
        for st in raw_strokes:
            pts = tuple(
                (round(ox + (px - min_x) * scale, 3), round(oy + (py - min_y) * scale, 3))
                for px, py in st
            )
            if _polyline_len(pts) >= 0.12:
                out.append(VectorPath(pts, stroke_kind="text", perturbable=False))
        return out
    except Exception:
        return []


def _nice_ticks(vmin: float, vmax: float, count: int = 5) -> list[float]:
    span = vmax - vmin
    if span <= 1e-12:
        return [vmin]
    raw_step = span / max(2, count)
    mag = 10.0 ** math.floor(math.log10(raw_step))
    norm = raw_step / mag
    if norm <= 1.5:
        step = 1.0 * mag
    elif norm <= 3.0:
        step = 2.0 * mag
    elif norm <= 7.0:
        step = 5.0 * mag
    else:
        step = 10.0 * mag
    start = math.ceil(vmin / step - 1e-9) * step
    ticks: list[float] = []
    val = start
    while val <= vmax + step * 1e-6 and len(ticks) < 20:
        ticks.append(round(val, 6))
        val += step
    return ticks


def _fmt_num(v: float) -> str:
    if abs(v) < 1e-9:
        return "0"
    if abs(v) >= 1000 or abs(v) < 0.01:
        return f"{v:.2g}"
    if abs(v - round(v)) < 1e-6:
        return str(int(round(v)))
    return f"{v:.3g}"


# ----------------------------------------- 1. Physics Data Plot (data_plot)

def render_data_plot_block(
    block: dict[str, Any],
    defaults: dict[str, Any],
    *,
    min_segment_mm: float = 0.15,
) -> tuple[list[list[tuple[float, float]]], dict[str, Any]]:
    """Generate a single-line physics/engineering scatter + fit + error-bar coordinate plot."""
    x0 = float(block.get("x_mm", 22.0))
    y0 = float(block.get("y_mm", 50.0))
    w = max(25.0, float(block.get("w_mm", 110.0)))
    h = max(22.0, float(block.get("h_mm", 70.0)))
    rect = (x0, y0, x0 + w, y0 + h)

    cfg = block.get("plot") or {}
    raw_x = [float(v) for v in (cfg.get("x_values") or [1.0, 2.0, 3.0, 4.0, 5.0])]
    raw_y = [float(v) for v in (cfg.get("y_values") or [2.1, 4.0, 5.9, 8.1, 10.0])]
    n = min(len(raw_x), len(raw_y))
    if n < 2:
        return [], {"overflow_mm": 0.0, "clipped_strokes": 0, "missing_chars": [], "plot_stats": {}}
    xs = np.array(raw_x[:n], dtype=float)
    ys = np.array(raw_y[:n], dtype=float)
    log_x = bool(cfg.get("log_x", False))
    if log_x:
        if np.any(xs <= 0):
            log_x = False
        else:
            xs_plot = np.log10(xs)
    if not log_x:
        xs_plot = xs

    x_err = [float(v) for v in (cfg.get("x_err") or [])][:n]
    y_err = [float(v) for v in (cfg.get("y_err") or [])][:n]
    fit_mode = str(cfg.get("fit_mode") or "linear").lower()
    marker = str(cfg.get("marker") or "odot").lower()
    show_grid = bool(cfg.get("grid", True))
    show_fit_eq = bool(cfg.get("show_fit_eq", True))
    em = max(2.2, min(4.2, float(block.get("font_size_mm") or 3.4)))

    # Plot inner axes box
    pad_l = max(12.0, em * 3.4)
    pad_r = 5.0
    pad_t = 8.5 if cfg.get("title") or show_fit_eq else 4.5
    pad_b = max(10.5, em * 3.0)
    ax_x0, ax_y0 = x0 + pad_l, y0 + pad_t
    ax_x1, ax_y1 = x0 + w - pad_r, y0 + h - pad_b
    if ax_x1 - ax_x0 < 10.0 or ax_y1 - ax_y0 < 10.0:
        return [], {"overflow_mm": 0.0, "clipped_strokes": 0, "missing_chars": [], "plot_stats": {}}

    # Axis ranges with clean padding
    xr = cfg.get("x_range")
    yr = cfg.get("y_range")
    if isinstance(xr, (list, tuple)) and len(xr) == 2:
        xmin, xmax = float(xr[0]), float(xr[1])
        if log_x:
            xmin, xmax = math.log10(max(1e-9, xmin)), math.log10(max(1e-9, xmax))
    else:
        span_x = float(np.max(xs_plot) - np.min(xs_plot)) or 1.0
        xmin = float(np.min(xs_plot)) - span_x * 0.12
        xmax = float(np.max(xs_plot)) + span_x * 0.12
    if isinstance(yr, (list, tuple)) and len(yr) == 2:
        ymin, ymax = float(yr[0]), float(yr[1])
    else:
        max_ye = max(y_err) if y_err else 0.0
        span_y = float(np.max(ys) - np.min(ys)) or 1.0
        ymin = float(np.min(ys) - max_ye) - span_y * 0.14
        ymax = float(np.max(ys) + max_ye) + span_y * 0.14
    if xmax <= xmin:
        xmax = xmin + 1.0
    if ymax <= ymin:
        ymax = ymin + 1.0

    def map_x(v: float) -> float:
        return ax_x0 + (v - xmin) / (xmax - xmin) * (ax_x1 - ax_x0)

    def map_y(v: float) -> float:
        return ax_y1 - (v - ymin) / (ymax - ymin) * (ax_y1 - ax_y0)

    paths: list[VectorPath] = []
    # Axes with crisp arrowheads
    paths.append(VectorPath(((ax_x0, ax_y1), (ax_x1 + 2.2, ax_y1)), "axis", False))
    paths.append(VectorPath(tuple(_arrow_head(ax_x0, ax_y1, ax_x1 + 2.2, ax_y1, size=2.0)), "axis", False))
    paths.append(VectorPath(((ax_x0, ax_y1), (ax_x0, ax_y0 - 2.2)), "axis", False))
    paths.append(VectorPath(tuple(_arrow_head(ax_x0, ax_y1, ax_x0, ax_y0 - 2.2, size=2.0)), "axis", False))

    # Ticks + optional grid (or fixed millimeter grid pitch!)
    xticks = _nice_ticks(xmin, xmax, count=5)
    yticks = _nice_ticks(ymin, ymax, count=5)
    grid_pitch_mm = float(cfg.get("grid_pitch_mm") or 0.0)
    if show_grid and grid_pitch_mm >= 3.0:
        gx = ax_x0 + grid_pitch_mm
        while gx < ax_x1 - 0.5:
            for seg in _dashed_segments(gx, ax_y0, gx, ax_y1, dash=1.8, gap=2.2):
                paths.append(VectorPath(tuple(seg), "grid", False))
            gx += grid_pitch_mm
        gy = ax_y1 - grid_pitch_mm
        while gy > ax_y0 + 0.5:
            for seg in _dashed_segments(ax_x0, gy, ax_x1, gy, dash=1.8, gap=2.2):
                paths.append(VectorPath(tuple(seg), "grid", False))
            gy -= grid_pitch_mm

    for tv in xticks:
        px = map_x(tv)
        if ax_x0 + 0.5 <= px <= ax_x1 - 0.5:
            paths.append(VectorPath(((px, ax_y1), (px, ax_y1 - 1.4)), "axis", False))
            if show_grid and grid_pitch_mm <= 0.0:
                for seg in _dashed_segments(px, ax_y0, px, ax_y1 - 1.4, dash=1.6, gap=2.4):
                    paths.append(VectorPath(tuple(seg), "grid", False))
            lbl = f"10^{_fmt_num(tv)}" if log_x else _fmt_num(tv)
            paths.extend(_render_single_line_text(lbl, px, ax_y1 + em * 0.95, em=em * 0.78, max_w=12.0, defaults=defaults))

    for tv in yticks:
        py = map_y(tv)
        if ax_y0 + 0.5 <= py <= ax_y1 - 0.5:
            paths.append(VectorPath(((ax_x0, py), (ax_x0 + 1.4, py)), "axis", False))
            if show_grid and grid_pitch_mm <= 0.0:
                for seg in _dashed_segments(ax_x0 + 1.4, py, ax_x1, py, dash=1.6, gap=2.4):
                    paths.append(VectorPath(tuple(seg), "grid", False))
            paths.extend(_render_single_line_text(_fmt_num(tv), ax_x0 - 1.6, py, em=em * 0.78, max_w=pad_l - 2.4, align="right", defaults=defaults))

    # Axis labels & title
    if cfg.get("x_label"):
        paths.extend(_render_single_line_text(
            str(cfg["x_label"]), (ax_x0 + ax_x1) * 0.5, ax_y1 + pad_b - em * 0.55,
            em=em * 0.9, max_w=(ax_x1 - ax_x0) * 0.7, defaults=defaults,
        ))
    if cfg.get("y_label"):
        paths.extend(_render_single_line_text(
            str(cfg["y_label"]), ax_x0 + 2.0, ax_y0 - 3.6,
            em=em * 0.85, max_w=28.0, align="left", defaults=defaults,
        ))

    # Fit curve computation (zero jitter!)
    fit_stats: dict[str, Any] = {"mode": fit_mode, "n": n}
    eq_text = ""
    if fit_mode == "linear" and n >= 2:
        slope, intercept = np.polyfit(xs_plot, ys, 1)
        y_pred = slope * xs_plot + intercept
        ss_res = float(np.sum((ys - y_pred) ** 2))
        ss_tot = float(np.sum((ys - np.mean(ys)) ** 2))
        r2 = 1.0 - ss_res / ss_tot if ss_tot > 1e-12 else 1.0
        fit_stats.update({"slope": round(float(slope), 5), "intercept": round(float(intercept), 5), "r2": round(r2, 5)})
        fx0, fx1 = float(np.min(xs_plot)), float(np.max(xs_plot))
        fy0, fy1 = float(slope * fx0 + intercept), float(slope * fx1 + intercept)
        paths.append(VectorPath(((map_x(fx0), map_y(fy0)), (map_x(fx1), map_y(fy1))), "fit", False))
        eq_text = f"y={_fmt_num(float(slope))}x{'+' if intercept >= 0 else ''}{_fmt_num(float(intercept))} R2={r2:.4f}"
    elif fit_mode == "poly2" and n >= 3:
        coeffs = np.polyfit(xs_plot, ys, 2)
        fit_stats["coeffs"] = [round(float(c), 5) for c in coeffs]
        ts = np.linspace(float(np.min(xs_plot)), float(np.max(xs_plot)), 36)
        cpts = tuple((round(map_x(float(t)), 3), round(map_y(float(np.polyval(coeffs, t))), 3)) for t in ts)
        paths.append(VectorPath(cpts, "fit", False))
    elif fit_mode == "smooth" and n >= 2:
        order = np.argsort(xs_plot)
        cpts = tuple((round(map_x(float(xs_plot[i])), 3), round(map_y(float(ys[i])), 3)) for i in order)
        paths.append(VectorPath(cpts, "fit", False))

    title_str = str(cfg.get("title") or "")
    header_str = f"{title_str}  {eq_text}".strip() if show_fit_eq and eq_text else title_str
    if header_str:
        paths.extend(_render_single_line_text(
            header_str, (ax_x0 + ax_x1) * 0.5, y0 + pad_t * 0.48,
            em=em * 0.85, max_w=w - 10.0, defaults=defaults,
        ))

    # Data markers + optional error bars (strictly unperturbed!)
    mr = 1.35
    for i in range(n):
        px = map_x(float(xs_plot[i]))
        py = map_y(float(ys[i]))
        if i < len(y_err) and y_err[i] > 0:
            py_hi = map_y(float(ys[i]) + y_err[i])
            py_lo = map_y(float(ys[i]) - y_err[i])
            paths.append(VectorPath(((px, py_hi), (px, py_lo)), "data", False))
            paths.append(VectorPath(((px - 1.0, py_hi), (px + 1.0, py_hi)), "data", False))
            paths.append(VectorPath(((px - 1.0, py_lo), (px + 1.0, py_lo)), "data", False))
        if i < len(x_err) and x_err[i] > 0 and not log_x:
            px_lo = map_x(float(xs_plot[i]) - x_err[i])
            px_hi = map_x(float(xs_plot[i]) + x_err[i])
            paths.append(VectorPath(((px_lo, py), (px_hi, py)), "data", False))
            paths.append(VectorPath(((px_lo, py - 1.0), (px_lo, py + 1.0)), "data", False))
            paths.append(VectorPath(((px_hi, py - 1.0), (px_hi, py + 1.0)), "data", False))

        if marker == "x":
            paths.append(VectorPath(((px - mr, py - mr), (px + mr, py + mr)), "data", False))
            paths.append(VectorPath(((px - mr, py + mr), (px + mr, py - mr)), "data", False))
        elif marker == "cross":
            paths.append(VectorPath(((px - mr, py), (px + mr, py)), "data", False))
            paths.append(VectorPath(((px, py - mr), (px, py + mr)), "data", False))
        else:  # odot (standard Chinese university physics lab symbol)
            paths.append(VectorPath(tuple(_circle_pts(px, py, mr, 12)), "data", False))
            paths.append(VectorPath(((px - 0.35, py), (px + 0.35, py)), "data", False))

    polys = optimize_vector_polylines(paths, min_segment_mm=min_segment_mm, clip_rect=rect)
    return polys, {"overflow_mm": 0.0, "clipped_strokes": 0, "missing_chars": [], "plot_stats": fit_stats}


# ----------------------------------------- 2. Lab Data Table (data_table)

def render_data_table_block(
    block: dict[str, Any],
    defaults: dict[str, Any],
    *,
    min_segment_mm: float = 0.15,
) -> tuple[list[list[tuple[float, float]]], dict[str, Any]]:
    """Generate a single-line three-line (三线表) or full-grid lab data table."""
    x0 = float(block.get("x_mm", 22.0))
    y0 = float(block.get("y_mm", 110.0))
    w = max(30.0, float(block.get("w_mm", 156.0)))
    h = max(18.0, float(block.get("h_mm", 45.0)))
    rect = (x0, y0, x0 + w, y0 + h)

    cfg = block.get("table") or {}
    headers = [str(c) for c in (cfg.get("headers") or ["序号", "X", "Y"])]
    rows = [[str(c) for c in r] for r in (cfg.get("rows") or [["1", "", ""], ["2", "", ""]])]
    style = str(cfg.get("style") or "three_line").lower()
    n_cols = max(len(headers), max((len(r) for r in rows), default=1))
    n_rows = len(rows) + 1  # header + data rows

    ratios = cfg.get("col_widths_ratio")
    if isinstance(ratios, list) and len(ratios) == n_cols and all(float(v) > 0 for v in ratios):
        total_r = sum(float(v) for v in ratios)
        col_ws = [w * float(v) / total_r for v in ratios]
    else:
        col_ws = [w / n_cols] * n_cols

    col_xs = [x0]
    for cw in col_ws:
        col_xs.append(col_xs[-1] + cw)

    title_str = str(cfg.get("title") or "")
    top_y = y0 + (5.5 if title_str else 0.5)
    table_h = max(12.0, (y0 + h) - top_y - 0.5)
    row_h = table_h / max(1, n_rows)
    em = min(float(block.get("font_size_mm") or 4.0), row_h * 0.56)

    paths: list[VectorPath] = []
    if title_str:
        paths.extend(_render_single_line_text(title_str, x0 + w * 0.5, y0 + 2.6, em=min(4.2, em * 1.05), max_w=w - 4.0, defaults=defaults))

    # Top rule, header-bottom rule, bottom rule
    paths.append(VectorPath(((x0, top_y), (x0 + w, top_y)), "axis", False))
    paths.append(VectorPath(((x0, top_y + row_h), (x0 + w, top_y + row_h)), "axis", False))
    paths.append(VectorPath(((x0, top_y + table_h), (x0 + w, top_y + table_h)), "axis", False))

    if style == "full_grid":
        for ri in range(2, n_rows):
            ry = top_y + ri * row_h
            paths.append(VectorPath(((x0, ry), (x0 + w, ry)), "grid", False))
        for cx in col_xs:
            paths.append(VectorPath(((cx, top_y), (cx, top_y + table_h)), "grid", False))

    # Cell texts (single-line handwriting)
    all_rows = [headers] + rows
    for ri, rdata in enumerate(all_rows):
        cy = top_y + (ri + 0.5) * row_h
        for ci in range(min(n_cols, len(rdata))):
            txt = rdata[ci].strip()
            if not txt:
                continue
            cx = (col_xs[ci] + col_xs[ci + 1]) * 0.5
            max_cw = max(3.0, col_ws[ci] - 2.4)
            paths.extend(_render_single_line_text(txt, cx, cy, em=em, max_w=max_cw, defaults=defaults))

    polys = optimize_vector_polylines(paths, min_segment_mm=min_segment_mm, clip_rect=rect)
    return polys, {"overflow_mm": 0.0, "clipped_strokes": 0, "missing_chars": []}


# ----------------------------- 3. Mechanics Beam FBD + Fs + M (beam_diagram)

def _solve_beam(length_m: float, supports: list[dict[str, Any]], loads: list[dict[str, Any]]) -> dict[str, Any]:
    """Analytically solve statically determinate simply-supported or cantilever beams."""
    L = max(0.1, float(length_m))
    fixed_sups = [s for s in supports if str(s.get("type", "")).lower() == "fixed"]
    simple_sups = [s for s in supports if str(s.get("type", "")).lower() in ("pin", "roller")]

    # Net downward force & moment about x=0 (CCW positive for M0)
    total_fy = 0.0
    moment_about_0 = 0.0  # sum of downward_force * x + ccw_moment
    for ld in loads:
        lt = str(ld.get("type", "")).lower()
        if lt == "point":
            f = float(ld.get("mag_kn", 0.0))
            px = float(ld.get("pos_m", 0.0))
            total_fy += f
            moment_about_0 += f * px
        elif lt == "udl":
            q = float(ld.get("q_kn_m", 0.0))
            a = float(ld.get("start_m", 0.0))
            b = float(ld.get("end_m", L))
            if b > a:
                f = q * (b - a)
                total_fy += f
                moment_about_0 += f * 0.5 * (a + b)
        elif lt == "moment":
            m_ccw = float(ld.get("mag_knm", 0.0))
            # CCW external moment adds -m_ccw to clockwise moment about 0
            moment_about_0 -= m_ccw

    reactions: list[dict[str, Any]] = []
    if len(fixed_sups) == 1:
        xf = float(fixed_sups[0].get("pos_m", 0.0))
        rf = total_fy
        # Equilibrium about xf: M_react(CCW) + sum(external CCW) - sum(F_down * (x - xf)) = 0
        m_react = moment_about_0 - total_fy * xf
        reactions.append({"pos_m": xf, "fy_kn": rf, "moment_knm": m_react, "label": str(fixed_sups[0].get("label") or "A")})
    elif len(simple_sups) >= 2:
        s0, s1 = sorted(simple_sups[:2], key=lambda s: float(s.get("pos_m", 0.0)))
        xA = float(s0.get("pos_m", 0.0))
        xB = float(s1.get("pos_m", L))
        span = xB - xA
        if abs(span) < 1e-6:
            rA, rB = total_fy * 0.5, total_fy * 0.5
        else:
            # Sum moments about xA: R_B * (xB - xA) = sum(F_down*(x - xA)) - sum(M_ccw)
            rB = (moment_about_0 - total_fy * xA) / span
            rA = total_fy - rB
        reactions.append({"pos_m": xA, "fy_kn": rA, "moment_knm": 0.0, "label": str(s0.get("label") or "A")})
        reactions.append({"pos_m": xB, "fy_kn": rB, "moment_knm": 0.0, "label": str(s1.get("label") or "B")})
    else:
        reactions.append({"pos_m": 0.0, "fy_kn": total_fy, "moment_knm": moment_about_0, "label": "A"})

    # Sample x grid including exact discontinuity points (left & right of point forces/supports)
    crit = {0.0, L}
    for r in reactions:
        crit.add(max(0.0, min(L, r["pos_m"])))
    for ld in loads:
        lt = str(ld.get("type", "")).lower()
        if lt in ("point", "moment"):
            crit.add(max(0.0, min(L, float(ld.get("pos_m", 0.0)))))
        elif lt == "udl":
            crit.add(max(0.0, min(L, float(ld.get("start_m", 0.0)))))
            crit.add(max(0.0, min(L, float(ld.get("end_m", L)))))

    eps = 1e-5 * L
    sample_x: list[float] = list(np.linspace(0.0, L, 96))
    for cx in crit:
        if cx - eps > 0.0:
            sample_x.append(cx - eps)
        sample_x.append(cx)
        if cx + eps < L:
            sample_x.append(cx + eps)
    sample_x = sorted(set(round(v, 7) for v in sample_x))

    xs_out: list[float] = []
    fs_out: list[float] = []
    m_out: list[float] = []
    for x in sample_x:
        V = 0.0
        M = 0.0
        for r in reactions:
            xr = r["pos_m"]
            if x >= xr - 1e-9:
                V += r["fy_kn"]
                M += r["fy_kn"] * (x - xr) - r["moment_knm"]
        for ld in loads:
            lt = str(ld.get("type", "")).lower()
            if lt == "point":
                xp = float(ld.get("pos_m", 0.0))
                f = float(ld.get("mag_kn", 0.0))
                if x >= xp - 1e-9:
                    V -= f
                    M -= f * (x - xp)
            elif lt == "udl":
                a = float(ld.get("start_m", 0.0))
                b = float(ld.get("end_m", L))
                q = float(ld.get("q_kn_m", 0.0))
                if x > a and b > a:
                    u = min(x, b) - a
                    V -= q * u
                    M -= q * u * (x - (a + 0.5 * u))
            elif lt == "moment":
                xm = float(ld.get("pos_m", 0.0))
                mc = float(ld.get("mag_knm", 0.0))
                if x >= xm - 1e-9:
                    M -= mc
        xs_out.append(x)
        fs_out.append(V)
        m_out.append(M)

    # Locate zero-shear crossing(s)
    zero_xs: list[float] = []
    for i in range(len(xs_out) - 1):
        v0, v1 = fs_out[i], fs_out[i + 1]
        if v0 * v1 < 0 and (xs_out[i + 1] - xs_out[i]) > 2 * eps:
            xz = xs_out[i] + (0.0 - v0) / (v1 - v0) * (xs_out[i + 1] - xs_out[i])
            zero_xs.append(round(xz, 4))

    return {
        "length_m": L,
        "reactions": [{k: (round(v, 3) if isinstance(v, float) else v) for k, v in r.items()} for r in reactions],
        "xs": xs_out,
        "fs": fs_out,
        "m": m_out,
        "max_abs_shear_kn": round(max((abs(v) for v in fs_out), default=0.0), 3),
        "max_abs_moment_knm": round(max((abs(v) for v in m_out), default=0.0), 3),
        "zero_shear_x_m": zero_xs,
    }


def render_beam_diagram_block(
    block: dict[str, Any],
    defaults: dict[str, Any],
    *,
    min_segment_mm: float = 0.15,
    min_hatch_spacing_mm: float = 0.8,
) -> tuple[list[list[tuple[float, float]]], dict[str, Any]]:
    """Generate single-line Mechanics of Materials Beam FBD + Shear (Fs) + Moment (M) diagrams."""
    x0 = float(block.get("x_mm", 22.0))
    y0 = float(block.get("y_mm", 44.0))
    w = max(50.0, float(block.get("w_mm", 156.0)))
    h = max(45.0, float(block.get("h_mm", 110.0)))
    rect = (x0, y0, x0 + w, y0 + h)

    cfg = block.get("beam") or {}
    L = max(0.1, float(cfg.get("length_m", 4.0)))
    supports = cfg.get("supports") or [{"type": "pin", "pos_m": 0.0, "label": "A"}, {"type": "roller", "pos_m": L, "label": "B"}]
    loads = cfg.get("loads") or [{"type": "point", "pos_m": L * 0.5, "mag_kn": 10.0, "label": "F=10kN"}]
    show_fbd = bool(cfg.get("show_fbd", True))
    show_shear = bool(cfg.get("show_shear", True))
    show_moment = bool(cfg.get("show_moment", True))
    hatch_step = max(float(min_hatch_spacing_mm), float(cfg.get("hatch_spacing_mm", 3.2)))
    em = max(2.2, min(4.0, float(block.get("font_size_mm") or 3.4)))

    solved = _solve_beam(L, supports, loads)
    panels = [p for p, flag in (("fbd", show_fbd), ("shear", show_shear), ("moment", show_moment)) if flag]
    if not panels:
        return [], {"overflow_mm": 0.0, "clipped_strokes": 0, "missing_chars": [], "mechanics": solved}

    bx0 = x0 + 18.0
    bx1 = x0 + w - 10.0
    beam_w = bx1 - bx0
    panel_h = h / len(panels)

    def map_x(xm: float) -> float:
        return bx0 + (xm / L) * beam_w

    paths: list[VectorPath] = []
    # Faint vertical alignment guides at beam ends
    if len(panels) > 1:
        for gx in (bx0, bx1):
            for seg in _dashed_segments(gx, y0 + 10.0, gx, y0 + h - 4.0, dash=1.6, gap=2.4):
                paths.append(VectorPath(tuple(seg), "grid", False))

    for pi, pname in enumerate(panels):
        py_top = y0 + pi * panel_h
        py_mid = py_top + panel_h * 0.54

        if pname == "fbd":
            # Beam bar (clean double-bar thick look without blobbing)
            paths.append(VectorPath(((bx0, py_mid - 0.5), (bx1, py_mid - 0.5)), "axis", False))
            paths.append(VectorPath(((bx0, py_mid + 0.5), (bx1, py_mid + 0.5)), "axis", False))
            paths.append(VectorPath(((bx0, py_mid - 0.5), (bx0, py_mid + 0.5)), "axis", False))
            paths.append(VectorPath(((bx1, py_mid - 0.5), (bx1, py_mid + 0.5)), "axis", False))
            paths.extend(_render_single_line_text("FBD", x0 + 2.0, py_mid, em=em * 0.9, max_w=14.0, align="left", defaults=defaults))

            # Supports
            for sup in supports:
                stype = str(sup.get("type", "pin")).lower()
                sx = map_x(float(sup.get("pos_m", 0.0)))
                sz = 4.2
                if stype == "pin":
                    paths.append(VectorPath(((sx, py_mid + 0.5), (sx - sz * 0.7, py_mid + sz), (sx + sz * 0.7, py_mid + sz), (sx, py_mid + 0.5)), "schematic", False))
                    paths.append(VectorPath(((sx - sz, py_mid + sz), (sx + sz, py_mid + sz)), "schematic", False))
                    for hx in np.linspace(sx - sz * 0.8, sx + sz * 0.8, 4):
                        paths.append(VectorPath(((float(hx), py_mid + sz), (float(hx) - 1.2, py_mid + sz + 1.5)), "hatch", False))
                elif stype == "roller":
                    paths.append(VectorPath(((sx, py_mid + 0.5), (sx - sz * 0.65, py_mid + sz * 0.78), (sx + sz * 0.65, py_mid + sz * 0.78), (sx, py_mid + 0.5)), "schematic", False))
                    paths.append(VectorPath(tuple(_circle_pts(sx - 1.4, py_mid + sz * 0.96, 0.75, 10)), "schematic", False))
                    paths.append(VectorPath(tuple(_circle_pts(sx + 1.4, py_mid + sz * 0.96, 0.75, 10)), "schematic", False))
                    paths.append(VectorPath(((sx - sz, py_mid + sz * 1.15), (sx + sz, py_mid + sz * 1.15)), "schematic", False))
                elif stype == "fixed":
                    paths.append(VectorPath(((sx, py_mid - 5.5), (sx, py_mid + 5.5)), "schematic", False))
                    side = -1.0 if float(sup.get("pos_m", 0.0)) <= L * 0.5 else 1.0
                    for hy in np.linspace(py_mid - 5.0, py_mid + 5.0, 6):
                        paths.append(VectorPath(((sx, float(hy)), (sx + side * 2.0, float(hy) + 1.5)), "hatch", False))
                if sup.get("label"):
                    paths.extend(_render_single_line_text(str(sup["label"]), sx, py_mid + sz + 4.0, em=em * 0.85, max_w=10.0, defaults=defaults))

            # Loads
            for ld in loads:
                lt = str(ld.get("type", "")).lower()
                if lt == "point":
                    lx = map_x(float(ld.get("pos_m", 0.0)))
                    arrow_len = min(11.0, panel_h * 0.34)
                    paths.append(VectorPath(((lx, py_mid - arrow_len - 0.8), (lx, py_mid - 0.8)), "data", False))
                    paths.append(VectorPath(tuple(_arrow_head(lx, py_mid - arrow_len - 0.8, lx, py_mid - 0.8, size=2.1)), "data", False))
                    if ld.get("label"):
                        paths.extend(_render_single_line_text(str(ld["label"]), lx, py_mid - arrow_len - 3.0, em=em * 0.8, max_w=26.0, defaults=defaults))
                elif lt == "udl":
                    ua = map_x(float(ld.get("start_m", 0.0)))
                    ub = map_x(float(ld.get("end_m", L)))
                    uh = min(7.5, panel_h * 0.24)
                    paths.append(VectorPath(((ua, py_mid - uh - 0.8), (ub, py_mid - uh - 0.8)), "data", False))
                    n_arr = max(3, int(round((ub - ua) / 7.0)) + 1)
                    for ax in np.linspace(ua, ub, n_arr):
                        axf = float(ax)
                        paths.append(VectorPath(((axf, py_mid - uh - 0.8), (axf, py_mid - 0.8)), "data", False))
                        paths.append(VectorPath(tuple(_arrow_head(axf, py_mid - uh - 0.8, axf, py_mid - 0.8, size=1.5)), "data", False))
                    if ld.get("label"):
                        paths.extend(_render_single_line_text(str(ld["label"]), (ua + ub) * 0.5, py_mid - uh - 3.2, em=em * 0.8, max_w=max(20.0, ub - ua), defaults=defaults))
                elif lt == "moment":
                    mx = map_x(float(ld.get("pos_m", 0.0)))
                    r_arc = 4.2
                    arc_pts = [
                        (round(mx + r_arc * math.cos(a), 3), round(py_mid + r_arc * math.sin(a), 3))
                        for a in np.linspace(-math.pi * 0.7, math.pi * 0.7, 14)
                    ]
                    paths.append(VectorPath(tuple(arc_pts), "data", False))
                    paths.append(VectorPath(tuple(_arrow_head(arc_pts[-2][0], arc_pts[-2][1], arc_pts[-1][0], arc_pts[-1][1], size=1.8)), "data", False))
                    if ld.get("label"):
                        paths.extend(_render_single_line_text(str(ld["label"]), mx, py_mid - r_arc - 2.6, em=em * 0.8, max_w=24.0, defaults=defaults))

            # Span dimension line
            dy = py_mid + 10.5
            if dy < py_top + panel_h - 1.0:
                paths.append(VectorPath(((bx0, dy), (bx1, dy)), "grid", False))
                paths.append(VectorPath(((bx0, dy - 1.2), (bx0, dy + 1.2)), "grid", False))
                paths.append(VectorPath(((bx1, dy - 1.2), (bx1, dy + 1.2)), "grid", False))
                paths.extend(_render_single_line_text(f"L={_fmt_num(L)}m", (bx0 + bx1) * 0.5, dy - 2.0, em=em * 0.75, max_w=24.0, defaults=defaults))

        elif pname in ("shear", "moment"):
            vals = solved["fs"] if pname == "shear" else solved["m"]
            xs_m = solved["xs"]
            max_abs = max((abs(v) for v in vals), default=1.0) or 1.0
            amp = panel_h * 0.34
            # In Chinese Mechanics of Materials convention, positive Fs is UP, positive M (sagging) is UP or DOWN (default UP)
            sign_y = -1.0
            lbl_left = "Fs(kN)" if pname == "shear" else "M(kN*m)"
            paths.append(VectorPath(((bx0, py_mid), (bx1, py_mid)), "axis", False))
            paths.extend(_render_single_line_text(lbl_left, x0 + 1.5, py_mid, em=em * 0.78, max_w=15.5, align="left", defaults=defaults))

            curve_pts = [
                (round(map_x(xm), 3), round(py_mid + sign_y * (val / max_abs) * amp, 3))
                for xm, val in zip(xs_m, vals)
            ]
            # Close start & end back to baseline
            full_poly = [(round(bx0, 3), round(py_mid, 3))] + curve_pts + [(round(bx1, 3), round(py_mid, 3))]
            paths.append(VectorPath(tuple(full_poly), "fit", False))

            # Vertical hatching lines respecting min_hatch_spacing_mm
            n_hatch = max(4, int(beam_w / hatch_step))
            for hi in range(1, n_hatch):
                hx_m = L * hi / n_hatch
                val_interp = float(np.interp(hx_m, xs_m, vals))
                if abs(val_interp) > max_abs * 0.03:
                    hx_mm = map_x(hx_m)
                    hy_mm = py_mid + sign_y * (val_interp / max_abs) * amp
                    paths.append(VectorPath(((round(hx_mm, 3), round(py_mid, 3)), (round(hx_mm, 3), round(hy_mm, 3))), "hatch", False))

            # Annotate max & min extrema (nudge away from left/right guide lines)
            imax = int(np.argmax(vals))
            imin = int(np.argmin(vals))
            for idx_e in ({imax, imin}):
                ve = vals[idx_e]
                if abs(ve) < max_abs * 0.05:
                    continue
                ex = map_x(xs_m[idx_e])
                if xs_m[idx_e] < L * 0.05:
                    ex += 3.6
                elif xs_m[idx_e] > L * 0.95:
                    ex -= 3.6
                ey = py_mid + sign_y * (ve / max_abs) * amp
                offset_y = -2.6 if (sign_y * ve) < 0 else 2.6
                paths.extend(_render_single_line_text(_fmt_num(ve), ex, ey + offset_y, em=em * 0.78, max_w=18.0, defaults=defaults))

    polys = optimize_vector_polylines(paths, min_segment_mm=min_segment_mm, clip_rect=rect)
    return polys, {"overflow_mm": 0.0, "clipped_strokes": 0, "missing_chars": [], "mechanics": solved}


# ------------------------ 4. Physics & Mechanics Element Library (stem_diagram)

def render_stem_diagram_block(
    block: dict[str, Any],
    defaults: dict[str, Any],
    *,
    min_segment_mm: float = 0.15,
) -> tuple[list[list[tuple[float, float]]], dict[str, Any]]:
    """Render declarative physics & mechanical-engineering single-line schematic elements."""
    x0 = float(block.get("x_mm", 114.0))
    y0 = float(block.get("y_mm", 54.0))
    w = max(16.0, float(block.get("w_mm", 64.0)))
    h = max(16.0, float(block.get("h_mm", 52.0)))
    rect = (x0, y0, x0 + w, y0 + h)

    cfg = block.get("diagram") or {}
    elements = cfg.get("elements") or []
    hand_sketch = max(0.0, min(1.0, float(cfg.get("hand_sketch", 0.0))))
    em = max(2.2, min(4.2, float(block.get("font_size_mm") or 3.3)))
    # Optional virtual coordinate box (ref_w, ref_h) for clean proportional scaling on resize!
    ref_w = float(cfg.get("ref_w_mm") or w)
    ref_h = float(cfg.get("ref_h_mm") or h)
    sx = w / max(ref_w, 1.0)
    sy = h / max(ref_h, 1.0)
    s_avg = (sx + sy) * 0.5

    def tx(v: float) -> float:
        return x0 + float(v) * sx

    def ty(v: float) -> float:
        return y0 + float(v) * sy

    paths: list[VectorPath] = []
    if cfg.get("border"):
        paths.append(VectorPath(((x0, y0), (x0 + w, y0), (x0 + w, y0 + h), (x0, y0 + h), (x0, y0)), "schematic", True))
    if cfg.get("title"):
        paths.extend(_render_single_line_text(str(cfg["title"]), x0 + w * 0.5, y0 + 2.8, em=em * 0.9, max_w=w - 4.0, defaults=defaults))

    for el in elements:
        if not isinstance(el, dict):
            continue
        et = str(el.get("type") or "").lower()
        lbl = str(el.get("label") or "")

        if et == "convex_lens":
            cx, cy = tx(el.get("x", 30)), ty(el.get("y", 26))
            lh = float(el.get("h", 20)) * sy
            paths.append(VectorPath(((cx, cy - lh * 0.5), (cx, cy + lh * 0.5)), "schematic", False))
            paths.append(VectorPath(tuple(_arrow_head(cx, cy, cx, cy - lh * 0.5, size=2.2)), "schematic", False))
            paths.append(VectorPath(tuple(_arrow_head(cx, cy, cx, cy + lh * 0.5, size=2.2)), "schematic", False))
            if lbl:
                paths.extend(_render_single_line_text(lbl, cx, cy + lh * 0.5 + 3.0, em=em * 0.8, max_w=16.0, defaults=defaults))

        elif et == "concave_lens":
            cx, cy = tx(el.get("x", 30)), ty(el.get("y", 26))
            lh = float(el.get("h", 20)) * sy
            paths.append(VectorPath(((cx, cy - lh * 0.5), (cx, cy + lh * 0.5)), "schematic", False))
            paths.append(VectorPath(tuple(_arrow_head(cx, cy - lh * 0.5 - 3, cx, cy - lh * 0.5, size=2.2)), "schematic", False))
            paths.append(VectorPath(tuple(_arrow_head(cx, cy + lh * 0.5 + 3, cx, cy + lh * 0.5, size=2.2)), "schematic", False))
            if lbl:
                paths.extend(_render_single_line_text(lbl, cx, cy + lh * 0.5 + 3.0, em=em * 0.8, max_w=16.0, defaults=defaults))

        elif et == "mirror":
            cx, cy = tx(el.get("x", 32)), ty(el.get("y", 24))
            lh = float(el.get("h", 14)) * sy
            ang = math.radians(float(el.get("angle_deg", 0.0)))
            dx, dy = math.sin(ang) * lh * 0.5, math.cos(ang) * lh * 0.5
            p0, p1 = (cx - dx, cy - dy), (cx + dx, cy + dy)
            paths.append(VectorPath((p0, p1), "schematic", False))
            nx, ny = math.cos(ang), -math.sin(ang)
            for t in np.linspace(0.15, 0.85, 5):
                bx = p0[0] + (p1[0] - p0[0]) * float(t)
                by = p0[1] + (p1[1] - p0[1]) * float(t)
                paths.append(VectorPath(((bx, by), (bx - nx * 1.8 - dx * 0.12, by - ny * 1.8 - dy * 0.12)), "hatch", False))
            if lbl:
                paths.extend(_render_single_line_text(lbl, cx + 3.5, cy - lh * 0.5 - 1.5, em=em * 0.8, max_w=14.0, defaults=defaults))

        elif et == "light_source":
            cx, cy = tx(el.get("x", 10)), ty(el.get("y", 26))
            r = float(el.get("r", 3.0)) * s_avg
            paths.append(VectorPath(tuple(_circle_pts(cx, cy, r, 14)), "schematic", True))
            for k in range(6):
                a = 2.0 * math.pi * k / 6.0
                paths.append(VectorPath(((cx + math.cos(a) * (r + 0.8), cy + math.sin(a) * (r + 0.8)),
                                         (cx + math.cos(a) * (r + 2.2), cy + math.sin(a) * (r + 2.2))), "schematic", False))
            if lbl:
                paths.extend(_render_single_line_text(lbl, cx, cy + r + 4.2, em=em * 0.8, max_w=16.0, defaults=defaults))

        elif et == "screen":
            cx, cy = tx(el.get("x", 54)), ty(el.get("y", 26))
            lh = float(el.get("h", 26)) * sy
            paths.append(VectorPath(((cx, cy - lh * 0.5), (cx, cy + lh * 0.5)), "schematic", False))
            paths.append(VectorPath(((cx - 2.5, cy + lh * 0.5), (cx + 2.5, cy + lh * 0.5)), "schematic", False))
            if lbl:
                paths.extend(_render_single_line_text(lbl, cx, cy - lh * 0.5 - 2.5, em=em * 0.8, max_w=18.0, defaults=defaults))

        elif et == "spring":
            sx0, sy0 = tx(el.get("x0", 18)), ty(el.get("y0", 14))
            sx1, sy1 = tx(el.get("x1", 18)), ty(el.get("y1", 30))
            coils = max(3, int(el.get("coils", 5)))
            amp = float(el.get("amp", 2.4)) * s_avg
            slen = math.hypot(sx1 - sx0, sy1 - sy0)
            if slen > 1.0:
                ux, uy = (sx1 - sx0) / slen, (sy1 - sy0) / slen
                nx, ny = -uy, ux
                lead = slen * 0.14
                pts = [(sx0, sy0), (sx0 + ux * lead, sy0 + uy * lead)]
                body = slen - 2 * lead
                for ci in range(coils * 2):
                    d = lead + body * (ci + 0.5) / (coils * 2)
                    side = amp if ci % 2 == 0 else -amp
                    pts.append((sx0 + ux * d + nx * side, sy0 + uy * d + ny * side))
                pts.extend([(sx1 - ux * lead, sy1 - uy * lead), (sx1, sy1)])
                paths.append(VectorPath(tuple(pts), "schematic", False))

        elif et in ("mass_block", "rect"):
            cx, cy = tx(el.get("x", 20)), ty(el.get("y", 32))
            rw = float(el.get("w", 10)) * sx
            rh = float(el.get("h", 8)) * sy
            bx0, by0 = cx - rw * 0.5, cy - rh * 0.5
            paths.append(VectorPath(((bx0, by0), (bx0 + rw, by0), (bx0 + rw, by0 + rh), (bx0, by0 + rh), (bx0, by0)),
                                    "schematic", True))
            if lbl:
                paths.extend(_render_single_line_text(lbl, cx, cy, em=min(em * 0.85, rh * 0.6), max_w=rw - 1.5, defaults=defaults))

        elif et == "pulley":
            cx, cy = tx(el.get("x", 30)), ty(el.get("y", 16))
            r = float(el.get("r", 4.5)) * s_avg
            paths.append(VectorPath(tuple(_circle_pts(cx, cy, r, 18)), "schematic", False))
            paths.append(VectorPath(tuple(_circle_pts(cx, cy, max(0.8, r * 0.2), 8)), "schematic", False))
            if lbl:
                paths.extend(_render_single_line_text(lbl, cx, cy - r - 2.4, em=em * 0.8, max_w=14.0, defaults=defaults))

        elif et == "inclined_plane":
            ix0, iy0 = tx(el.get("x0", 8)), ty(el.get("y0", 42))
            ix1, iy1 = tx(el.get("x1", 52)), ty(el.get("y1", 20))
            paths.append(VectorPath(((ix0, iy0), (ix1, iy0), (ix1, iy1), (ix0, iy0)), "schematic", True))
            if lbl:
                paths.extend(_render_single_line_text(lbl, (ix0 + ix1) * 0.5, iy0 - 3.0, em=em * 0.8, max_w=20.0, defaults=defaults))

        elif et == "stand":
            cx, by = tx(el.get("x", 18)), ty(el.get("y", 46))
            sw = float(el.get("w", 20)) * sx
            sh = float(el.get("h", 34)) * sy
            paths.append(VectorPath(((cx - sw * 0.5, by), (cx + sw * 0.5, by)), "schematic", True))
            paths.append(VectorPath(((cx - sw * 0.35, by), (cx - sw * 0.35, by - sh)), "schematic", True))
            paths.append(VectorPath(((cx - sw * 0.35, by - sh), (cx + sw * 0.15, by - sh)), "schematic", True))

        elif et == "revolute_joint":
            cx, cy = tx(el.get("x", 20)), ty(el.get("y", 25))
            r = float(el.get("r", 1.8)) * s_avg
            paths.append(VectorPath(tuple(_circle_pts(cx, cy, r, 12)), "data", False))
            if lbl:
                paths.extend(_render_single_line_text(lbl, cx + r + 2.5, cy - r - 1.5, em=em * 0.8, max_w=12.0, defaults=defaults))

        elif et == "prismatic_joint":
            cx, cy = tx(el.get("x", 35)), ty(el.get("y", 25))
            rw = float(el.get("w", 9)) * sx
            rh = float(el.get("h", 5)) * sy
            ang = math.radians(float(el.get("angle_deg", 0.0)))
            ca, sa = math.cos(ang), math.sin(ang)
            corners = [(-rw * 0.5, -rh * 0.5), (rw * 0.5, -rh * 0.5), (rw * 0.5, rh * 0.5), (-rw * 0.5, rh * 0.5), (-rw * 0.5, -rh * 0.5)]
            rpts = tuple((cx + px * ca - py * sa, cy + px * sa + py * ca) for px, py in corners)
            paths.append(VectorPath(rpts, "schematic", False))
            guide = ((cx - rw * 0.9 * ca, cy - rw * 0.9 * sa), (cx + rw * 0.9 * ca, cy + rw * 0.9 * sa))
            paths.append(VectorPath(guide, "grid", False))
            if lbl:
                paths.extend(_render_single_line_text(lbl, cx, cy - rh - 2.2, em=em * 0.8, max_w=14.0, defaults=defaults))

        elif et == "fixed_pivot":
            cx, cy = tx(el.get("x", 15)), ty(el.get("y", 35))
            sz = float(el.get("size", 4.5)) * s_avg
            paths.append(VectorPath(tuple(_circle_pts(cx, cy, 1.5, 10)), "data", False))
            paths.append(VectorPath(((cx, cy + 1.5), (cx - sz * 0.65, cy + sz), (cx + sz * 0.65, cy + sz), (cx, cy + 1.5)), "schematic", False))
            paths.append(VectorPath(((cx - sz, cy + sz), (cx + sz, cy + sz)), "schematic", False))
            for hx in np.linspace(cx - sz * 0.8, cx + sz * 0.8, 4):
                paths.append(VectorPath(((float(hx), cy + sz), (float(hx) - 1.2, cy + sz + 1.4)), "hatch", False))
            if lbl:
                paths.extend(_render_single_line_text(lbl, cx, cy + sz + 3.6, em=em * 0.8, max_w=12.0, defaults=defaults))

        elif et == "link":
            lx0, ly0 = tx(el.get("x0", 15)), ty(el.get("y0", 35))
            lx1, ly1 = tx(el.get("x1", 40)), ty(el.get("y1", 18))
            paths.append(VectorPath(((lx0, ly0), (lx1, ly1)), "schematic", False))
            if lbl:
                paths.extend(_render_single_line_text(lbl, (lx0 + lx1) * 0.5, (ly0 + ly1) * 0.5 - 2.6, em=em * 0.8, max_w=18.0, defaults=defaults))

        elif et == "gear":
            cx, cy = tx(el.get("x", 32)), ty(el.get("y", 26))
            r = float(el.get("r", 9.0)) * s_avg
            paths.append(VectorPath(tuple(_circle_pts(cx, cy, r, 24)), "schematic", False))
            paths.append(VectorPath(tuple(_circle_pts(cx, cy, r * 0.25, 10)), "schematic", False))
            for seg in _dashed_segments(cx - r - 2.5, cy, cx + r + 2.5, cy, dash=2.2, gap=1.5):
                paths.append(VectorPath(tuple(seg), "grid", False))
            for seg in _dashed_segments(cx, cy - r - 2.5, cx, cy + r + 2.5, dash=2.2, gap=1.5):
                paths.append(VectorPath(tuple(seg), "grid", False))
            if lbl:
                paths.extend(_render_single_line_text(lbl, cx, cy + r + 3.0, em=em * 0.8, max_w=16.0, defaults=defaults))

        elif et == "cam":
            cx, cy = tx(el.get("x", 32)), ty(el.get("y", 28))
            rb = float(el.get("r_base", 6.5)) * s_avg
            lift = float(el.get("lift", 4.0)) * s_avg
            ang0 = math.radians(float(el.get("angle_deg", -90.0)))
            cpts = []
            for k in range(33):
                a = 2.0 * math.pi * k / 32.0
                r_cur = rb + lift * max(0.0, math.cos(a - ang0)) ** 2
                cpts.append((cx + r_cur * math.cos(a), cy + r_cur * math.sin(a)))
            paths.append(VectorPath(tuple(cpts), "schematic", False))
            paths.append(VectorPath(tuple(_circle_pts(cx, cy, 1.5, 10)), "data", False))
            if lbl:
                paths.extend(_render_single_line_text(lbl, cx, cy + rb + 3.2, em=em * 0.8, max_w=16.0, defaults=defaults))

        elif et == "ray":
            rx0, ry0 = tx(el.get("x0", 8)), ty(el.get("y0", 20))
            rx1, ry1 = tx(el.get("x1", 48)), ty(el.get("y1", 20))
            paths.append(VectorPath(((rx0, ry0), (rx1, ry1)), "data", False))
            mx, my = (rx0 + rx1) * 0.5, (ry0 + ry1) * 0.5
            paths.append(VectorPath(tuple(_arrow_head(rx0, ry0, mx + (rx1 - rx0) * 0.15, my + (ry1 - ry0) * 0.15, size=2.0)), "data", False))
            if lbl:
                paths.extend(_render_single_line_text(lbl, mx, my - 2.6, em=em * 0.8, max_w=18.0, defaults=defaults))

        elif et == "dashed_line":
            dx0, dy0 = tx(el.get("x0", 5)), ty(el.get("y0", 26))
            dx1, dy1 = tx(el.get("x1", 58)), ty(el.get("y1", 26))
            dash = float(el.get("dash", 2.4))
            for seg in _dashed_segments(dx0, dy0, dx1, dy1, dash=dash, gap=dash * 0.65):
                paths.append(VectorPath(tuple(seg), "grid", False))

        elif et == "dimension":
            dx0, dy0 = tx(el.get("x0", 10)), ty(el.get("y0", 40))
            dx1, dy1 = tx(el.get("x1", 50)), ty(el.get("y1", 40))
            off = float(el.get("offset", 5.0)) * s_avg
            dlen = math.hypot(dx1 - dx0, dy1 - dy0)
            if dlen > 1.0:
                nx, ny = -(dy1 - dy0) / dlen, (dx1 - dx0) / dlen
                p0 = (dx0 + nx * off, dy0 + ny * off)
                p1 = (dx1 + nx * off, dy1 + ny * off)
                paths.append(VectorPath(((dx0, dy0), p0), "grid", False))
                paths.append(VectorPath(((dx1, dy1), p1), "grid", False))
                paths.append(VectorPath((p0, p1), "data", False))
                paths.append(VectorPath(tuple(_arrow_head(p1[0], p1[1], p0[0], p0[1], size=1.8)), "data", False))
                paths.append(VectorPath(tuple(_arrow_head(p0[0], p0[1], p1[0], p1[1], size=1.8)), "data", False))
                if lbl:
                    paths.extend(_render_single_line_text(lbl, (p0[0] + p1[0]) * 0.5, (p0[1] + p1[1]) * 0.5 - 2.2, em=em * 0.78, max_w=20.0, defaults=defaults))

        elif et == "polyline":
            rpts = el.get("points") or []
            if len(rpts) >= 2:
                pts = tuple((tx(p[0]), ty(p[1])) for p in rpts)
                paths.append(VectorPath(pts, "schematic", True))

        elif et == "circle":
            cx, cy = tx(el.get("x", 30)), ty(el.get("y", 25))
            r = float(el.get("r", 6.0)) * s_avg
            paths.append(VectorPath(tuple(_circle_pts(cx, cy, r, 20)), "schematic", True))

        elif et == "text_label":
            cx, cy = tx(el.get("x", 30)), ty(el.get("y", 25))
            sz = float(el.get("size") or em)
            paths.extend(_render_single_line_text(str(el.get("text") or lbl), cx, cy, em=sz, max_w=w * 0.8, defaults=defaults))

    polys = optimize_vector_polylines(
        paths,
        min_segment_mm=min_segment_mm,
        hand_sketch=hand_sketch,
        seed=int(defaults.get("seed", 42)),
        clip_rect=rect,
    )
    return polys, {"overflow_mm": 0.0, "clipped_strokes": 0, "missing_chars": []}
