"""Five-layer parametric handwriting deformation ("ordinary Chinese STEM student").

All scripts - CJK centre-lines, built-in Latin/digits, STEM symbols, fraction
bars, radicals, arrows - run through the *same* pipeline, so mixed lines look
written by one hand with one pen:

1. **global habit**   CJK horizontals rise ~3.5 deg, verticals lean ~1 deg,
                      compact 0.91 aspect; Latin/digits get the matching ~6 deg
                      slant (secondary skeleton deformation) + softened geometry;
                      slightly stiff corners.
2. **per glyph**      every *occurrence* differs: width/height scale, rotation,
                      centre-of-mass shift (seeded by char + occurrence index).
3. **components**     left/right (or top/bottom) parts of a CJK character drift
                      apart / together and rescale independently.
4. **per stroke**     smooth length change, end-point offsets that fade along the
                      stroke, a gentle bow, a small exit overshoot; stroke order
                      is preserved.
5. **line flow**      mean-reverting character-spacing jitter, a slow baseline
                      wave and left-margin drift per line; optional whole-line
                      slope (STYLE-020: lines climbing across blank paper).

There is **no per-point random noise**: every displacement is an affine map
or a smooth low-frequency function, as required by the style spec.
"""
from __future__ import annotations

import json
import math
import random
from collections import defaultdict
from dataclasses import dataclass, fields
from pathlib import Path

from ..fonts.centerline import split_components
from ..geometry import Affine, Point, dist, polyline_length, resample
from ..ir import INK, DocumentIR, GlyphInstance, PageIR, Stroke
from .runs import RUN_STROKE_K, number_runs, run_jitter  # TEXT-QA: written numbers move as one unit

LATIN_SCRIPTS = ("latin", "digit", "punct", "greek")


@dataclass
class StyleParams:
    seed: int = 42
    # 1. global habit
    h_tilt_deg: float = 3.5
    v_lean_deg: float = 1.0
    aspect: float = 0.91
    corner_stiffness: float = 0.74
    # 2. per glyph
    width_jitter: float = 0.055
    height_jitter: float = 0.055
    rotation_jitter_deg: float = 2.4
    com_shift: float = 0.035
    # 3. components
    component_spacing_jitter: float = 0.035
    component_scale_jitter: float = 0.03
    # 4. per stroke
    length_jitter: float = 0.03
    endpoint_offset: float = 0.025
    bow: float = 0.025
    overshoot: float = 0.015
    # 5. line flow
    spacing_jitter: float = 0.045
    baseline_wave: float = 0.035
    wave_period_chars: float = 14.0
    margin_drift_mm: float = 1.0
    # STYLE-020 whole-line one-sided slope (blank / big-box paper); 0 / absent = off, output unchanged
    line_slope_deg_mean: float = 0.0  # habit shared by every line, + = rising to the right
    line_slope_deg_jitter: float = 0.0  # per-line random fine tuning
    max_line_slope_drift_mm: float = 2.5  # guard rail: |offset| never exceeds this (mm)
    # Latin / digit harmonisation
    latin_slant_deg: float = 6.0
    latin_corner_stiffness: float = 0.68
    round_geometric: bool = True
    # rendering hint
    pen_weight_jitter: float = 0.06
    rule_slope_deg: float = 1.5
    math_variation: float = 0.75  # formulas are written a little more carefully than prose

    @staticmethod
    def from_spec(spec: dict, seed: int | None = None) -> "StyleParams":
        L = spec.get("layered_deformation_params", {})
        g = L.get("global_habit", {})
        pg = L.get("per_glyph_variation", {})
        rc = L.get("radical_and_component", {})
        ps = L.get("per_stroke_variation", {})
        lf = L.get("line_and_layout_flow", {})
        lh = L.get("latin_digit_harmonization", {})
        tr = spec.get("observed_student_traits", {})
        p = StyleParams(
            seed=int(seed if seed is not None else L.get("seed", 42)),
            h_tilt_deg=float(g.get("horizontal_stroke_tilt_deg", tr.get("cjk_horizontal_upward_tilt_deg", 3.5))),
            v_lean_deg=float(g.get("vertical_stroke_lean_deg", tr.get("cjk_vertical_lean_deg", 1.0))),
            aspect=float(g.get("overall_aspect_ratio", tr.get("cjk_compact_aspect_ratio", 0.91))),
            corner_stiffness=float(g.get("corner_stiffness", 0.74)),
            width_jitter=float(pg.get("width_scale_jitter", 0.055)),
            height_jitter=float(pg.get("height_scale_jitter", 0.055)),
            rotation_jitter_deg=float(pg.get("rotation_deg_jitter", 2.4)),
            com_shift=float(pg.get("center_of_mass_shift_ratio", 0.035)),
            component_spacing_jitter=float(rc.get("substructure_spacing_jitter", 0.035)),
            component_scale_jitter=float(rc.get("stroke_group_scale_jitter", 0.03)),
            length_jitter=float(ps.get("length_jitter", 0.03)),
            endpoint_offset=float(ps.get("endpoint_offset_ratio", 0.025)),
            bow=float(ps.get("subtle_bow_curvature_ratio", 0.025)),
            overshoot=float(ps.get("overshoot_exit_ratio", 0.015)),
            spacing_jitter=float(lf.get("char_spacing_jitter_ratio", 0.045)),
            baseline_wave=float(lf.get("baseline_wave_amplitude_ratio", 0.035)),
            wave_period_chars=float(lf.get("baseline_wave_period_chars", 14)),
            margin_drift_mm=float(lf.get("left_margin_drift_mm", 1.0)),
            line_slope_deg_mean=float(lf.get("line_slope_deg_mean", 0.0)),
            line_slope_deg_jitter=float(lf.get("line_slope_deg_jitter", 0.0)),
            max_line_slope_drift_mm=float(lf.get("max_line_slope_drift_mm", 2.5)),
            latin_slant_deg=float(lh.get("match_cjk_slant_deg", tr.get("latin_digit_italic_lean_deg", 6.0))),
            latin_corner_stiffness=float(lh.get("match_corner_stiffness", 0.68)),
            round_geometric=bool(lh.get("round_overly_geometric_curves", True)),
        )
        if L.get("forbid_per_point_random_noise", True) is False:
            raise ValueError("this engine never adds per-point noise; refusing a spec that asks for it")
        return p

    def scaled(self, k: float) -> "StyleParams":
        """Same habit, variation amplitudes multiplied by ``k`` (0 = perfectly regular)."""
        vals = {f.name: getattr(self, f.name) for f in fields(self)}
        for name in ("width_jitter", "height_jitter", "rotation_jitter_deg", "com_shift", "component_spacing_jitter",
                     "component_scale_jitter", "length_jitter", "endpoint_offset", "bow", "overshoot",
                     "spacing_jitter", "baseline_wave", "margin_drift_mm", "pen_weight_jitter", "rule_slope_deg",
                     "line_slope_deg_jitter"):
            vals[name] = vals[name] * k
        return StyleParams(**vals)


# Line flow (VIS-030 follow-up).  The horizontal wander of the atoms on a line is
# an AR(1) process.  With the original atom-to-atom correlation 0.75 the
# stationary drift was right but neighbouring atoms jumped too much, and on top
# of that every CJK glyph got its own independent x centre-of-mass shift (which
# enters each gap twice): the realised gap jitter was ~1.6-2x the calibrated
# char_spacing_jitter_ratio and the tails read as spaces ("学会 不", "实验 结果").
# Now: correlation 0.93 with the innovation scaled by sqrt((1-phi^2)/(1-0.75^2)),
# so the stationary drift amplitude is exactly what it was, but the gap-to-gap
# jump drops by ~half; CJK glyphs keep half of their independent x shift.
FLOW_PHI = 0.93
_FLOW_PHI_CALIBRATED = 0.75  # the correlation the spec's drift amplitude was tuned with
CJK_COM_X_SHARE = 0.5
# QA4 H3: a letter's own x shift goes into the gaps to both neighbours of a narrow (~0.17 em)
# letter gap - "hydro chl oric"; words still wander as a whole in the line flow.
LATIN_COM_X_SHARE = 0.35
# Writers place the next character from the *ink* they just wrote, not from a
# grid: after all glyph deformation, a gap between two neighbouring CJK
# characters that falls outside page-median +- 2 sigma (sigma = the calibrated
# spacing jitter, 0.8 x char_spacing_jitter_ratio x em) is pulled back, keeping
# 30 % of the excess so spacing stays irregular; the correction then fades out
# (x0.85 per atom) so the line end does not drift.
FLOW_GAP_SIGMAS = 2.0
FLOW_GAP_KEEP = 0.3
FLOW_CORR_DECAY = 0.85
# STYLE-020 line slope.  On blank or big-box paper a hand's lines climb (or sink)
# steadily from the left margin.  Every layout atom (CJK character, word, inline
# formula, whole display formula) moves *rigidly* by -tan(slope) x (atom centre x -
# left margin), so glyph shapes and formula structure are untouched and the offset
# grows by ~0.1 mm per character.  slope = line_slope_deg_mean + a bounded
# per-line jitter (own random stream: every other layer draws exactly the numbers
# it drew before).  Guard rails:
# * the offset never exceeds max_line_slope_drift_mm: identity up to
#   SLOPE_KNEE x cap, then a tanh shoulder (no kink where the cap starts to act);
# * ruled paper pulls the hand back onto the printed line: slope x
#   RULED_SLOPE_SCALE and cap RULED_DRIFT_PITCH x line pitch;
# * two neighbouring lines may approach each other by at most
#   SLOPE_CLEARANCE_SHARE of the ink clearance between them (line-spacing
#   collision guard: a bound on their slope difference);
# * tables and plots are drawn with a ruler: their lines do not slope.
SLOPE_KNEE = 0.6
RULED_SLOPE_SCALE = 0.25
RULED_DRIFT_PITCH = 0.05
SLOPE_CLEARANCE_SHARE = 0.5
SLOPE_EXEMPT_ROLES = ("table", "plot")


def soft_cap(v: float, cap: float, knee: float = SLOPE_KNEE) -> float:
    """Identity for |v| <= knee x cap, then a smooth (C1) tanh shoulder that never exceeds +-cap."""
    if cap <= 0:
        return 0.0
    a = knee * cap
    m = abs(v)
    if m <= a:
        return v
    return math.copysign(a + (cap - a) * math.tanh((m - a) / (cap - a)), v)


def guard_slopes(tans: list[float], limits: list[float], fixed: list[bool]) -> list[float]:
    """Make |tans[i+1] - tans[i]| <= limits[i] for every neighbour pair; ``fixed`` entries stay put.

    Forward / backward clamping passes move each free slope towards its
    neighbours; if a pair is still out of bounds after that, all slopes shrink by
    one common factor (the fixed ones are 0, so they stay 0)."""
    t = list(tans)
    n = len(t)
    for _ in range(20):
        changed = False
        for order in (range(1, n), range(n - 2, -1, -1)):
            for i in order:
                if fixed[i]:
                    continue
                j, lim = (i - 1, limits[i - 1]) if order.step == 1 else (i + 1, limits[i])
                v = min(t[j] + lim, max(t[j] - lim, t[i]))
                if v != t[i]:
                    t[i], changed = v, True
        if not changed:
            break
    shrink = 1.0
    for i in range(n - 1):
        d = abs(t[i + 1] - t[i])
        if d > limits[i] + 1e-12:
            shrink = min(shrink, limits[i] / d)
    return [v * shrink for v in t] if shrink < 1.0 else t


# Components of one hanzi (的 = 白 + 勺) get their own shift and scale.  Drawn independently, two neighbours
# could drift 0.14 em apart (rushed_lab) and the character read as two; a fast hand closes components up rather
# than spreading them.  The gap between neighbouring components may open by at most COMP_GAP_OPEN em and close
# by at most COMP_GAP_CLOSE em; the random draws are unchanged, only the later component of a pair is moved.
COMP_GAP_OPEN = 0.02
COMP_GAP_CLOSE = 0.05


def limit_component_gaps(spans, em: float) -> list[float]:
    """``spans`` = [(lo, hi, centre, shift, scale)] of the components along the split axis -> bounded shifts."""
    order = sorted(range(len(spans)), key=lambda i: (spans[i][0], i))
    out = [sp[3] for sp in spans]
    for a, b in zip(order, order[1:]):
        lo_a, hi_a, c_a, _, sc_a = spans[a]
        lo_b, _, c_b, _, sc_b = spans[b]
        delta = ((c_b + (lo_b - c_b) * sc_b + out[b]) - (c_a + (hi_a - c_a) * sc_a + out[a])) - (lo_b - hi_a)
        out[b] += max(-COMP_GAP_CLOSE * em, min(COMP_GAP_OPEN * em, delta)) - delta
    return out


def _g(rng: random.Random, amp: float) -> float:
    """Bounded gaussian: sigma = 0.8 amp, clipped to +-1.8 amp (calibrated on refs/ref_01..06)."""
    if amp == 0:
        return 0.0
    return max(-1.8 * amp, min(1.8 * amp, rng.gauss(0.0, 0.8 * amp)))


def soften_corners(pts: list[Point], radius: float, min_turn_deg: float = 35.0) -> list[Point]:
    """Pen-like corners: chamfer sharp turns by ``radius`` (stiff hand -> small radius)."""
    if radius <= 0 or len(pts) < 3:
        return pts
    out = [pts[0]]
    for i in range(1, len(pts) - 1):
        a, b, c = pts[i - 1], pts[i], pts[i + 1]
        l1, l2 = dist(a, b), dist(b, c)
        if l1 < 1e-9 or l2 < 1e-9:
            out.append(b)
            continue
        v1 = ((b[0] - a[0]) / l1, (b[1] - a[1]) / l1)
        v2 = ((c[0] - b[0]) / l2, (c[1] - b[1]) / l2)
        turn = math.degrees(math.acos(max(-1.0, min(1.0, v1[0] * v2[0] + v1[1] * v2[1]))))
        if turn < min_turn_deg:
            out.append(b)
            continue
        r = min(radius, 0.35 * l1, 0.35 * l2)
        out.append((b[0] - v1[0] * r, b[1] - v1[1] * r))
        out.append((b[0] + 0.15 * (v2[0] - v1[0]) * r, b[1] + 0.15 * (v2[1] - v1[1]) * r))
        out.append((b[0] + v2[0] * r, b[1] + v2[1] * r))
    out.append(pts[-1])
    return out


# Free strokes (radicals, brackets, arrow heads) are short polylines with real
# corners.  Uniform arc-length resampling used to skip those vertices and cut
# them off (VIS-040: the top-left corner of a wide \\sqrt came out chamfered),
# so they are resampled piecewise between corners and every corner survives.
CORNER_TURN_DEG = 30.0
# ... and each corner-to-corner run sags by at most this fraction of its own
# length, so a long straight run (the vinculum) stays visibly straight.
RUN_SAG_MAX = 0.005


def corner_indices(pts: list[Point], min_turn_deg: float = CORNER_TURN_DEG) -> list[int]:
    """Indices of the end points and of every vertex that turns by >= ``min_turn_deg``."""
    idx = [0]
    for i in range(1, len(pts) - 1):
        a, b, c = pts[i - 1], pts[i], pts[i + 1]
        l1, l2 = dist(a, b), dist(b, c)
        if l1 < 1e-9 or l2 < 1e-9:
            continue
        cos_t = ((b[0] - a[0]) * (c[0] - b[0]) + (b[1] - a[1]) * (c[1] - b[1])) / (l1 * l2)
        if math.degrees(math.acos(max(-1.0, min(1.0, cos_t)))) >= min_turn_deg:
            idx.append(i)
    idx.append(len(pts) - 1)
    return idx


def resample_keep_corners(pts: list[Point], step: float, min_turn_deg: float = CORNER_TURN_DEG) -> list[Point]:
    """Resample each corner-to-corner run separately: corners are kept exactly."""
    idx = corner_indices(pts, min_turn_deg)
    out = [pts[0]]
    for a, b in zip(idx, idx[1:]):
        out.extend(resample(pts[a:b + 1], step)[1:])
    return out


# Short marks (QA2): the endpoint offsets and the exit flick are drawn in em, so
# on a stroke much shorter than the em they used to rewrite the mark itself - an
# ideographic comma (0.12 em) turned by 25 deg into a comma or shrank to a dot, a
# math comma (_{P,n}) grew into a dash.  Below SHORT_STROKE_EM both shrink in
# proportion to the stroke length, so a short mark varies by the same fraction of
# its size as a stroke of SHORT_STROKE_EM does (longer strokes: unchanged).
SHORT_STROKE_EM = 0.25
# A closed stroke (0 O o, 。, dots, rings) moves its start and end together, with
# a weight that is smooth across the join, so the loop never opens.


def _closed_weight(t: float) -> float:
    """Endpoint-offset weight of a closed stroke: 1 at the join (t = 0 and 1), 0 opposite, C1 across the join."""
    return 0.5 * (1.0 + math.cos(2.0 * math.pi * t))


# Hand-ruled tables (SCI-010 follow-up).  A table rule is drawn with a ruler in
# one motion, so it keeps its length (no length jitter: on a 120 mm rule that
# alone moved each end by up to ~3 mm) and, whatever the jitter and line flow
# did, each rule still runs at least this far past the outer frame line it meets.
TABLE_MIN_OVERSHOOT = 0.25  # mm


def _along(pts: list[Point], t: float, axis: int) -> float:
    """The other coordinate of a polyline where coordinate ``axis`` equals ``t`` (end segments extrapolated)."""
    o = 1 - axis
    for a, b in zip(pts, pts[1:]):
        lo, hi = sorted((a[axis], b[axis]))
        if lo <= t <= hi and hi > lo:
            return a[o] + (t - a[axis]) / (b[axis] - a[axis]) * (b[o] - a[o])
    first = min(range(len(pts)), key=lambda i: pts[i][axis])
    last = max(range(len(pts)), key=lambda i: pts[i][axis])
    i = first if abs(t - pts[first][axis]) <= abs(t - pts[last][axis]) else last
    a, b = pts[i], pts[i + 1] if i + 1 < len(pts) else pts[i - 1]
    if abs(b[axis] - a[axis]) < 1e-9:
        return a[o]
    return a[o] + (t - a[axis]) / (b[axis] - a[axis]) * (b[o] - a[o])


def connect_table_rules(page: PageIR, min_over: float = TABLE_MIN_OVERSHOOT) -> None:
    """Extend any table rule end that the deformation pulled short of the outer frame.

    The rules of one table chunk share ``(line, atom)``; a horizontal rule must
    pass the leftmost / rightmost vertical rule, a vertical rule the top /
    bottom rule, by ``min_over``.  A short end is moved along its own end
    segment, so the rule stays straight; ends that already cross are untouched."""
    groups: dict[tuple[int, int], list[Stroke]] = defaultdict(list)
    for s in page.strokes:
        if s.kind == INK and s.role == "table" and len(s.points) >= 2:
            groups[(s.line, s.atom)].append(s)
    for strokes in groups.values():
        def horizontal(s):
            return abs(s.points[-1][0] - s.points[0][0]) > abs(s.points[-1][1] - s.points[0][1])

        hs = [s for s in strokes if horizontal(s)]
        vs = [s for s in strokes if not horizontal(s)]
        if len(hs) < 2 or len(vs) < 2:
            continue
        for rules, frames, axis in ((hs, vs, 0), (vs, hs, 1)):
            mean = [sum(q[axis] for q in f.points) / len(f.points) for f in frames]
            low, high = frames[mean.index(min(mean))].points, frames[mean.index(max(mean))].points
            for s in rules:
                pts = s.points
                for frame, side in ((low, -1), (high, 1)):
                    i = 0 if (pts[0][axis] - pts[-1][axis]) * side > 0 else len(pts) - 1
                    end, prev = pts[i], pts[1 if i == 0 else -2]
                    target = _along(frame, end[1 - axis], 1 - axis) + side * min_over
                    d = (end[0] - prev[0], end[1] - prev[1])
                    if (end[axis] - target) * side >= 0 or d[axis] * side <= 1e-12:
                        continue
                    t = (target - end[axis]) / d[axis]
                    pts[i] = (end[0] + d[0] * t, end[1] + d[1] * t)


def merge_thin_components(boxes, groups: list[int], axis: int, min_width: float) -> list[int]:
    """Merge split components narrower than ``min_width`` (along the split axis) into the
    neighbour with the smaller gap, repeatedly.

    Centre-line fonts (Make Me a Hanzi medians) leave about half a stroke width between
    strokes that touch in the outline, so the projection split turns a lone stroke - the
    竖 of 阝 or of 冂, a dot of 忄, the short 竖 of 刂 - into its own "component", which
    the component jitter then moves away from the strokes it belongs to (随 rendered as
    "|随").  Real components (阝, 氵, 口 ... about 0.2 em and wider) are kept."""
    lo, hi = (0, 2) if axis == 0 else (1, 3)
    groups = list(groups)
    while True:
        ids = sorted(set(groups))
        if len(ids) < 2:
            break
        spans = {g: (min(b[lo] for b, gg in zip(boxes, groups) if gg == g),
                     max(b[hi] for b, gg in zip(boxes, groups) if gg == g)) for g in ids}
        order = sorted(ids, key=lambda g: spans[g][0])
        thin = min(order, key=lambda g: spans[g][1] - spans[g][0])
        if spans[thin][1] - spans[thin][0] >= min_width:
            break
        k = order.index(thin)
        cands = []
        if k > 0:
            cands.append((spans[thin][0] - spans[order[k - 1]][1], order[k - 1]))
        if k < len(order) - 1:
            cands.append((spans[order[k + 1]][0] - spans[thin][1], order[k + 1]))
        target = min(cands)[1]
        groups = [target if g == thin else g for g in groups]
    first = {g: min(b[lo] for b, gg in zip(boxes, groups) if gg == g) for g in set(groups)}
    remap = {g: i for i, g in enumerate(sorted(first, key=first.get))}
    return [remap[g] for g in groups]


class StyleDeformer:
    def __init__(self, params: StyleParams | None = None):
        self.p = params or StyleParams()

    @staticmethod
    def from_file(path=None, seed: int | None = None) -> "StyleDeformer":
        if path is None or path is True or path in ("default", "highschool"):
            from ..config import find_config

            path = find_config("style_spec_highschool.json")
        with open(path, "r", encoding="utf-8") as fh:
            spec = json.load(fh)
        return StyleDeformer(StyleParams.from_spec(spec, seed))

    def rng(self, *key) -> random.Random:
        return random.Random("|".join(str(k) for k in (self.p.seed,) + key))

    # ------------------------------------------------------------- public
    def apply(self, doc: DocumentIR) -> DocumentIR:
        from .gapkeep import glyph_ink_boxes, keep_ink_gaps

        for page in doc.pages:
            before = glyph_ink_boxes(page)  # the layout's gaps: the jitter must not write one glyph into the next
            self._defer_slope, self._deferred_slope = True, {}
            try:
                self.apply_page(page)
            finally:
                self._defer_slope = False
            keep_ink_gaps(page, before)
            if self._deferred_slope:  # STYLE-020: the line slope is a rigid move of whole atoms after gapkeep
                self._apply_line_slope(page, self._deferred_slope)
        doc.meta["style"] = {"engine": "sciscribe.style.deformer/5-layer", "seed": self.p.seed}
        return doc

    def apply_page(self, page: PageIR) -> None:
        by_glyph: dict[int, list[Stroke]] = defaultdict(list)
        free: list[Stroke] = []
        for s in page.strokes:
            if s.kind != INK or not s.points:
                continue
            if s.glyph >= 0:
                by_glyph[s.glyph].append(s)
            else:
                free.append(s)
        runs = number_runs(page.glyphs)
        for gi, g in enumerate(page.glyphs):
            if by_glyph.get(gi) and not g.missing:
                self.deform_glyph(g, by_glyph[gi], page.number, runs.get(gi))
        for k, s in enumerate(free):
            self.deform_free(s, page.number, k)
        self.line_flow(page)
        connect_table_rules(page)

    # ------------------------------------------------------------ layer 1-4
    def deform_glyph(self, g: GlyphInstance, strokes: list[Stroke], page_no: int, run: tuple | None = None) -> None:
        p = self.p
        rng = self.rng("glyph", g.char, g.occurrence)
        em = g.em
        pts_all = [q for s in strokes for q in s.points]
        xs = [q[0] for q in pts_all]
        ys = [q[1] for q in pts_all]
        cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
        cjk = g.script in ("cjk", "cjk_punct")
        k = 1.0 if cjk or g.script in LATIN_SCRIPTS else p.math_variation
        # 1. global habit
        if cjk:
            habit = Affine(1, 0, 0, -math.tan(math.radians(p.h_tilt_deg)), 1, 0).about(cx, cy)
            habit = Affine.shear_x(p.v_lean_deg).about(cx, cy) @ habit
            habit = Affine.scale(p.aspect, 1.0).about(cx, cy) @ habit
            stiff = p.corner_stiffness
        else:
            habit = Affine.shear_x(p.latin_slant_deg).about(cx, getattr(g, "slant_pivot_y", g.y))  # scripts: base line
            stiff = p.latin_corner_stiffness
        # 2. per glyph variation (different for every occurrence of the same char)
        sx = 1 + _g(rng, p.width_jitter * k)
        sy = 1 + _g(rng, p.height_jitter * k)
        rot = _g(rng, p.rotation_jitter_deg * k)
        dx = _g(rng, p.com_shift * k) * em
        dy = _g(rng, p.com_shift * k) * em
        if cjk:  # independent x shifts add straight into the gaps to both neighbours
            dx *= CJK_COM_X_SHARE
        elif g.script in LATIN_SCRIPTS and g.char.isalpha():
            dx *= LATIN_COM_X_SHARE
        if run is not None:  # digits of one number: shared baseline offset, small own jitter (style/runs.py)
            dx, dy, rot = run_jitter(dx, dy, rot, _g(self.rng("numrun", page_no, *run), p.com_shift * k) * em)
        ay = cy if run is None else g.y  # a number scales and turns about its common baseline
        var = Affine.translate(dx, dy) @ Affine.rotate(rot).about(cx, ay) @ Affine.scale(sx, sy).about(cx, ay)
        M = var @ habit
        # egg-shaped asymmetry for overly geometric Latin loops
        egg = _g(rng, 0.06) if (p.round_geometric and not cjk) else 0.0
        h = max(1e-6, max(ys) - min(ys))
        # 3. components (CJK left/right or top/bottom parts)
        comp_maps: dict[int, Affine] = {}
        if cjk and len(strokes) >= 3:
            boxes = [s.bbox() for s in strokes]
            groups = split_components(boxes, axis_gap=0.015 * em)
            if max(groups) > 0:
                vertical_split = self._split_is_horizontal(boxes, groups)
                groups = merge_thin_components(boxes, groups, 1 if vertical_split else 0, 0.12 * em)
            if max(groups) > 0:
                info = []
                ax = 1 if vertical_split else 0
                for gid in set(groups):
                    members = [b for b, gg in zip(boxes, groups) if gg == gid]
                    gx = (min(b[0] for b in members) + max(b[2] for b in members)) / 2
                    gy = (min(b[1] for b in members) + max(b[3] for b in members)) / 2
                    sh = _g(rng, p.component_spacing_jitter) * em
                    sc = 1 + _g(rng, p.component_scale_jitter)
                    info.append((gid, gx, gy, sc, (min(b[ax] for b in members), max(b[ax + 2] for b in members),
                                                   gy if vertical_split else gx, sh, sc)))
                shifts = limit_component_gaps([span for *_, span in info], em)  # 的 must not fall apart into 白 勺
                for (gid, gx, gy, sc, _), sh in zip(info, shifts):
                    t = Affine.translate(0, sh) if vertical_split else Affine.translate(sh, 0)
                    comp_maps[gid] = t @ Affine.scale(sc).about(gx, gy)
            for s, gid in zip(strokes, groups if comp_maps else [0] * len(strokes)):
                if gid in comp_maps:
                    s.points = comp_maps[gid].apply_all(s.points)
        corner_r = (1 - stiff) * 0.10 * em
        for si, s in enumerate(strokes):
            pts = s.points
            if egg:
                pts = [(cx + (x - cx) * (1 + egg * (y - cy) / h), y) for x, y in pts]
            pts = M.apply_all(pts)
            pts = soften_corners(pts, corner_r)
            s.points = self.stroke_variation(pts, em, self.rng("stroke", g.char, g.occurrence, si),
                                             k if run is None else RUN_STROKE_K * k)
            s.weight = 1 + _g(rng, self.p.pen_weight_jitter)

    @staticmethod
    def _split_is_horizontal(boxes, groups) -> bool:
        """True when components are stacked top/bottom (the split line is horizontal)."""
        by = defaultdict(list)
        for b, gid in zip(boxes, groups):
            by[gid].append(b)
        spans = [(min(b[0] for b in v), max(b[2] for b in v)) for v in by.values()]
        spans.sort()
        return all(spans[i][1] > spans[i + 1][0] for i in range(len(spans) - 1))

    def stroke_variation(self, pts: list[Point], em: float, rng: random.Random, k: float = 1.0,
                         keep_corners: bool = False, keep_length: bool = False) -> list[Point]:
        p = self.p
        if len(pts) < 2:
            return pts
        L = polyline_length(pts)
        if L < 1e-6:
            return pts
        closed = dist(pts[0], pts[-1]) < 0.08 * L
        if len(pts) < 6 and L > 0.25 * em:
            step = max(L / 8, 0.05 * em)
            pts = resample_keep_corners(pts, step) if keep_corners else resample(pts, step)
        (x0, y0), (x1, y1) = pts[0], pts[-1]
        chord = math.hypot(x1 - x0, y1 - y0)
        ux, uy = ((x1 - x0) / chord, (y1 - y0) / chord) if chord > 1e-9 else (1.0, 0.0)
        nx, ny = -uy, ux
        lj = _g(rng, p.length_jitter * k) * (0.0 if closed or keep_length else 1.0)
        g_bow = _g(rng, p.bow * k)
        bow = g_bow * min(L, 1.2 * em)
        e0 = (_g(rng, p.endpoint_offset * k) * em, _g(rng, p.endpoint_offset * k) * em)
        e1 = (_g(rng, p.endpoint_offset * k) * em, _g(rng, p.endpoint_offset * k) * em)
        short = L / (SHORT_STROKE_EM * em) if em > 0 else 1.0  # QA2: short marks keep their shape
        if short < 1.0:
            e0, e1 = (e0[0] * short, e0[1] * short), (e1[0] * short, e1[1] * short)
        # A stroke with real corners (keep_corners: radicals, brackets, arrow
        # heads) bows each corner-to-corner run along its own chord instead of
        # once along the whole stroke, so the corners stay put and a long
        # straight run (the vinculum of a radical) only sags by a fraction of
        # its own length (VIS-040).
        runs = corner_indices(pts) if keep_corners else [0, len(pts) - 1]
        multi = len(runs) > 2
        # cumulative arc-length parameter
        acc = [0.0]
        for i in range(1, len(pts)):
            acc.append(acc[-1] + dist(pts[i - 1], pts[i]))
        out = []
        for (x, y), s in zip(pts, acc):
            t = s / L
            if closed:  # QA2: one offset for the join, so 0 / O / o / 。 stay closed
                w0, w1 = _closed_weight(t), 0.0
            else:
                w0, w1 = (1 - t) ** 2, t ** 2  # endpoint offsets fade smoothly along the stroke
            if multi:
                bxv = byv = 0.0  # per-run bows are added below
            else:
                bx = math.sin(math.pi * t) * bow
                bxv, byv = nx * bx, ny * bx
            ox = (t - 0.5) * chord * lj * ux + bxv + w0 * e0[0] + w1 * e1[0]
            oy = (t - 0.5) * chord * lj * uy + byv + w0 * e0[1] + w1 * e1[1]
            out.append((x + ox, y + oy))
        ov = abs(_g(rng, p.overshoot * k)) * em if (not closed and len(out) >= 2) else 0.0
        if short < 1.0:
            ov *= short
        if multi:
            # first run uses the bow drawn above; later runs draw theirs after
            # everything else, so strokes without corners consume exactly the
            # same random numbers as before
            gs = [g_bow] + [_g(rng, p.bow * k) for _ in range(len(runs) - 2)]
            for g, a, b in zip(gs, runs, runs[1:]):
                sl = acc[b] - acc[a]
                (ax, ay), (bx2, by2) = pts[a], pts[b]
                cl = math.hypot(bx2 - ax, by2 - ay)
                if sl < 1e-9 or cl < 1e-9:
                    continue
                amp = g * min(sl, 1.2 * em)
                amp = max(-RUN_SAG_MAX * sl, min(RUN_SAG_MAX * sl, amp))
                rnx, rny = -(by2 - ay) / cl, (bx2 - ax) / cl
                for i in range(a + 1, b):
                    sag = math.sin(math.pi * (acc[i] - acc[a]) / sl) * amp
                    out[i] = (out[i][0] + rnx * sag, out[i][1] + rny * sag)
        if ov > 0:
            (ax, ay), (bx2, by2) = out[-2], out[-1]
            seg = math.hypot(bx2 - ax, by2 - ay)
            if seg > 1e-9:
                out[-1] = (bx2 + (bx2 - ax) / seg * ov, by2 + (by2 - ay) / seg * ov)
        return out

    def deform_free(self, s: Stroke, page_no: int, k: int) -> None:
        """Fraction bars, radicals, delimiters, arrows: same hand, gentler."""
        p = self.p
        rng = self.rng("free", page_no, k, round(s.points[0][0], 1), round(s.points[0][1], 1))
        L = s.length()
        em = max(2.0, min(8.0, L / 3)) if s.role == "rule" else 5.0
        if s.role == "rule":
            xs = [q[0] for q in s.points]
            ys = [q[1] for q in s.points]
            c = ((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2)
            s.points = Affine.rotate(-abs(_g(rng, p.rule_slope_deg)) if rng.random() < 0.7 else
                                     _g(rng, p.rule_slope_deg)).about(*c).apply_all(s.points)
        s.points = self.stroke_variation(s.points, em, rng, p.math_variation * 0.8, keep_corners=True,
                                         keep_length=s.role == "table")  # a ruled table line keeps its length
        s.weight = 1 + _g(rng, p.pen_weight_jitter)

    # ---------------------------------------------------------------- layer 5
    def _even_cjk_gaps(self, page: PageIR, lines, em_line, atom_dx) -> None:
        """Soft-limit extreme ink gaps between adjacent CJK characters (see FLOW_* above)."""
        ext: dict[tuple[int, int], list[float]] = {}
        cjk_atom: dict[tuple[int, int], bool] = {}
        for g in page.glyphs:
            key = (g.line, g.atom)
            cjk_atom[key] = cjk_atom.get(key, True) and g.script == "cjk" and not g.missing
        for s in page.strokes:
            if s.kind != INK or not s.points:
                continue
            if s.glyph >= 0:
                g = page.glyphs[s.glyph]
                key = (g.line, g.atom)
            elif s.line >= 0:
                key = (s.line, s.atom)
            else:
                continue
            xs = [q[0] for q in s.points]
            e = ext.setdefault(key, [math.inf, -math.inf])
            e[0] = min(e[0], min(xs))
            e[1] = max(e[1], max(xs))

        def pairs(ln):
            atoms = sorted({page.glyphs[i].atom for i in lines[ln]})
            for a, b in zip(atoms, atoms[1:]):
                if b == a + 1 and cjk_atom.get((ln, a)) and cjk_atom.get((ln, b)) \
                        and (ln, a) in ext and (ln, b) in ext:
                    yield a, b

        raw = [(ext[(ln, b)][0] + atom_dx[(ln, b)]) - (ext[(ln, a)][1] + atom_dx[(ln, a)])
               for ln in lines for a, b in pairs(ln)]
        if len(raw) < 3:
            return
        raw.sort()
        target = raw[len(raw) // 2]
        for ln in sorted(lines):
            sigma = 0.8 * self.p.spacing_jitter * em_line[ln]
            if sigma <= 0:
                continue
            hi, lo = target + FLOW_GAP_SIGMAS * sigma, target - FLOW_GAP_SIGMAS * sigma
            adjacent = dict(pairs(ln))  # a -> b
            prev_of = {b: a for a, b in adjacent.items()}
            corr = 0.0
            for a in sorted({page.glyphs[i].atom for i in lines[ln]}):
                corr *= FLOW_CORR_DECAY
                pa = prev_of.get(a)
                if pa is not None:
                    gap = (ext[(ln, a)][0] + atom_dx[(ln, a)] + corr) - (ext[(ln, pa)][1] + atom_dx[(ln, pa)])
                    if gap > hi:
                        corr -= (1 - FLOW_GAP_KEEP) * (gap - hi)
                    elif gap < lo:
                        corr += (1 - FLOW_GAP_KEEP) * (lo - gap)
                atom_dx[(ln, a)] += corr

    def line_flow(self, page: PageIR) -> None:
        p = self.p
        lines: dict[int, list[int]] = defaultdict(list)
        for gi, g in enumerate(page.glyphs):
            lines[g.line].append(gi)
        if not lines:
            return
        em_line = {ln: max(page.glyphs[i].em for i in idx) for ln, idx in lines.items()}
        drift = 0.0
        line_dx: dict[int, float] = {}
        atom_dx: dict[tuple[int, int], float] = {}
        line_phase: dict[int, float] = {}
        for ln in sorted(lines):
            rng = self.rng("line", page.number, ln)
            drift = 0.6 * drift + _g(rng, p.margin_drift_mm)
            line_dx[ln] = max(-1.5 * p.margin_drift_mm, min(1.5 * p.margin_drift_mm, drift))
            line_phase[ln] = rng.uniform(0, 2 * math.pi)
            off = 0.0
            atoms = sorted({page.glyphs[i].atom for i in lines[ln]})
            innov = p.spacing_jitter * em_line[ln] * math.sqrt(
                (1 - FLOW_PHI ** 2) / (1 - _FLOW_PHI_CALIBRATED ** 2))
            for a in atoms:
                off = FLOW_PHI * off + _g(rng, innov)
                atom_dx[(ln, a)] = off
        self._even_cjk_gaps(page, lines, em_line, atom_dx)
        slope_dy = self._line_slope_offsets(page, lines, em_line)  # STYLE-020; {} when the slope is off
        for s in page.strokes:
            if s.kind != INK:
                continue
            if s.glyph >= 0:
                g = page.glyphs[s.glyph]
                ln, a = g.line, g.atom
            elif s.line >= 0:
                ln, a = s.line, s.atom
            else:
                continue
            if ln not in line_dx:
                continue
            em = em_line[ln]
            period = max(1e-6, p.wave_period_chars * 0.8 * em)
            dx = line_dx[ln] + atom_dx.get((ln, a), 0.0)
            amp = p.baseline_wave * em
            ph = line_phase[ln]
            if s.glyph >= 0:
                s.points = [(x + dx, y + amp * math.sin(2 * math.pi * x / period + ph)) for x, y in s.points]
            else:
                # Free strokes (fraction bars, radicals, delimiters, arrows) are
                # drawn in one motion: their ends follow the wavy baseline but the
                # stroke is not bent by it (VIS-040: a wide vinculum curved by the
                # wave), i.e. the wave is interpolated linearly between its ends.
                xs = [q[0] for q in s.points]
                xa, xb = min(xs), max(xs)
                wa = amp * math.sin(2 * math.pi * xa / period + ph)
                wb = amp * math.sin(2 * math.pi * xb / period + ph)
                span = xb - xa
                s.points = [(x + dx, y + (wa if span < 1e-9 else wa + (wb - wa) * (x - xa) / span))
                            for x, y in s.points]
        if slope_dy:
            if getattr(self, "_defer_slope", False):
                self._deferred_slope = slope_dy
            else:
                self._apply_line_slope(page, slope_dy)

    # ------------------------------------------------- layer 5: line slope
    @staticmethod
    def _stroke_key(page: PageIR, s: Stroke):
        if s.glyph >= 0:
            g = page.glyphs[s.glyph]
            return g.line, g.atom
        return (s.line, s.atom) if s.line >= 0 else None

    def _line_slope_offsets(self, page: PageIR, lines, em_line) -> dict[tuple[int, int], float]:
        """STYLE-020: rigid y offset (mm) of every (line, atom) for the whole-line slope (see SLOPE_*)."""
        p = self.p
        if p.line_slope_deg_mean == 0 and p.line_slope_deg_jitter == 0:
            return {}
        atom_x: dict[tuple[int, int], list[float]] = {}  # ink x extent per atom, before the line flow
        line_ink: dict[int, list[float]] = {}  # top, bottom, right end of each line's ink
        exempt: set[int] = set()
        for s in page.strokes:
            key = self._stroke_key(page, s) if s.kind == INK and s.points else None
            if key is None:
                continue
            if s.role in SLOPE_EXEMPT_ROLES:
                exempt.add(key[0])
            xs = [q[0] for q in s.points]
            ys = [q[1] for q in s.points]
            e = atom_x.setdefault(key, [math.inf, -math.inf])
            e[0], e[1] = min(e[0], min(xs)), max(e[1], max(xs))
            f = line_ink.setdefault(key[0], [math.inf, -math.inf, -math.inf])
            f[0], f[1], f[2] = min(f[0], min(ys)), max(f[1], max(ys)), max(f[2], max(xs))
        if not atom_x:
            return {}
        bg = page.background or {}
        margins = bg.get("margins") or []
        x0 = float(margins[0]) if margins else min(e[0] for e in atom_x.values())
        cap = max(0.0, p.max_line_slope_drift_mm)
        scale = 1.0
        if bg.get("type") == "ruled":
            scale = RULED_SLOPE_SCALE
            pitch = float(bg.get("line_pitch") or 0.0)
            cap = min(cap, RULED_DRIFT_PITCH * pitch) if pitch > 0 else 0.0
        order = sorted(line_ink)
        fixed = [ln in exempt or ln not in lines for ln in order]  # tables, plots, glyph-less rules
        tans = []
        for ln, fx in zip(order, fixed):
            if fx:
                tans.append(0.0)
                continue
            rng = self.rng("slope", page.number, ln)
            tans.append(scale * math.tan(math.radians(p.line_slope_deg_mean + _g(rng, p.line_slope_deg_jitter))))
        limits = []
        for la, lb in zip(order, order[1:]):
            wave = p.baseline_wave * (em_line.get(la, 0.0) + em_line.get(lb, 0.0))  # both waves may close in
            clear = max(0.0, line_ink[lb][0] - line_ink[la][1] - wave)
            reach = max(1.0, line_ink[la][2] - x0, line_ink[lb][2] - x0)
            limits.append(SLOPE_CLEARANCE_SHARE * clear / reach)
        tan_of = dict(zip(order, guard_slopes(tans, limits, fixed)))
        out = {}
        for (ln, a), (xa, xb) in atom_x.items():
            t = tan_of.get(ln, 0.0)
            if t:
                out[(ln, a)] = soft_cap(-t * ((xa + xb) / 2 - x0), cap)
        return out

    def _apply_line_slope(self, page: PageIR, slope_dy: dict[tuple[int, int], float]) -> None:
        for s in page.strokes:
            key = self._stroke_key(page, s) if s.kind == INK and s.points else None
            d = slope_dy.get(key) if key is not None else None
            if d:
                s.points = [(x, y + d) for x, y in s.points]


def apply_style(doc: DocumentIR, spec_path=None, seed: int | None = None) -> DocumentIR:
    return StyleDeformer.from_file(spec_path, seed).apply(doc)
