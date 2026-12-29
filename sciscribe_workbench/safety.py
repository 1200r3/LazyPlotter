"""Safety guardrails and structured batch G-code compiler for sciscribe-workbench v0.2.

Hard safety guarantees (upgraded per GPT-6.3-Astra xhigh audit):
1. All MachineEnvelope bounds are validated at construction (finite, ordered, bounded).
2. Real hardware defaults to UNVERIFIED (origin/z_ref/transform = False); mock helper
   explicitly marks simulation verified.
3. Pen-down vs pen-up permissions are separated:
   - Pen-down is forbidden in the left channel (x_page <= left_channel_x_max_mm) AND in the
     top binder-clip band (y_page < clip_y_page_min_mm).
   - EVERY segment (both G0 travel and G1 write) is checked via exact Liang-Barsky
     segment-vs-rectangle intersection against the clip keep-out box. Travel segments that
     would diagonally cross the clip keep-out are automatically routed around safe waypoints.
4. Feed quantization never produces F0 (minimum 10 mm/min); lint_gcode_lines re-validates
   formatted numeric coordinates, Z bounds, F > 0, and segment keep-out intersection!
5. CompiledBatch is deeply frozen (immutable tuple of G-code lines); payload hash is
   re-computed right before serial execution to defeat in-memory tampering.
6. ArmAuthorization enforces finite positive TTL (1..600 s).
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any


class SafetyError(ValueError):
    """Raised whenever a job, config, or G-code line violates a hard safety guardrail."""


def _finite(val: Any, name: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise SafetyError(f"{name} must be numeric, got {val!r}")
    v = float(val)
    if not math.isfinite(v):
        raise SafetyError(f"{name} must be finite, got {val!r}")
    return v


def _strict_bool(val: Any, name: str) -> bool:
    if not isinstance(val, bool):
        raise SafetyError(f"{name} must be boolean (true/false), got {val!r}")
    return val


@dataclass(frozen=True)
class MachineEnvelope:
    """Verified BtWriter hard safety envelope (machine mm & page mm)."""

    x_min_mm: float = -270.0
    x_max_mm: float = 0.0
    y_min_mm: float = 0.0
    y_max_mm: float = 190.0
    clip_y_page_min_mm: float = 35.0
    clip_box_page_mm: tuple[float, float, float, float] = (35.0, 0.0, 145.0, 35.0)
    left_channel_x_max_mm: float = 15.0
    z_up_mm: float = 0.0
    z_max_mm: float = 8.5
    default_z_mm: float = 2.5
    z_approach_mm: float = 0.0  # 0.0 = single-stage; > z_up_mm enables 2-stage soft landing
    z_approach_feed_mm_min: float = 240.0
    z_touch_feed_mm_min: float = 60.0
    z_lift_feed_mm_min: float = 400.0
    max_feed_mm_min: float = 3500.0
    default_feed_mm_min: float = 1200.0
    max_strokes_per_batch: int = 4000
    max_dwell_ms: int = 500
    # P0 #3 fix: default False so real serial MUST pass explicit verification!
    origin_verified: bool = False
    z_ref_verified: bool = False
    transform_verified: bool = False
    profile_version: str = "machine-v0.4.1"
    # P0-1 v0.4.1: strictly zero WCO enforced so G90 WPos == MPos with zero soft-limit penetration!
    wco_expected_mm: tuple[float, float, float] = (0.0, 0.0, 0.0)
    start_pos_tolerance_mm: float = 0.5
    end_pos_tolerance_mm: float = 0.5

    def __post_init__(self) -> None:
        xmin = _finite(self.x_min_mm, "x_min_mm")
        xmax = _finite(self.x_max_mm, "x_max_mm")
        ymin = _finite(self.y_min_mm, "y_min_mm")
        ymax = _finite(self.y_max_mm, "y_max_mm")
        if xmin >= xmax or ymin >= ymax:
            raise SafetyError(f"invalid XY bounds: X=[{xmin},{xmax}], Y=[{ymin},{ymax}]")
        zup = _finite(self.z_up_mm, "z_up_mm")
        zmax = _finite(self.z_max_mm, "z_max_mm")
        if zup < 0.0 or zmax <= zup or zmax > 15.0:
            raise SafetyError(f"invalid Z limits: z_up={zup}, z_max={zmax} (must satisfy 0 <= z_up < z_max <= 15)")
        zdef = _finite(self.default_z_mm, "default_z_mm")
        if zdef < zup or zdef > zmax:
            raise SafetyError(f"default_z_mm={zdef} outside [{zup}, {zmax}]")
        zapp = _finite(self.z_approach_mm, "z_approach_mm")
        if zapp < 0.0 or zapp >= zmax:
            raise SafetyError(f"z_approach_mm={zapp} must be in [0, z_max_mm)")
        mfeed = _finite(self.max_feed_mm_min, "max_feed_mm_min")
        if mfeed < 10.0 or mfeed > 10000.0:
            raise SafetyError(f"max_feed_mm_min={mfeed} outside [10, 10000]")
        for fname, fval in (
            ("z_approach_feed_mm_min", self.z_approach_feed_mm_min),
            ("z_touch_feed_mm_min", self.z_touch_feed_mm_min),
            ("z_lift_feed_mm_min", self.z_lift_feed_mm_min),
            ("default_feed_mm_min", self.default_feed_mm_min),
        ):
            fv = _finite(fval, fname)
            if fv < 10.0 or fv > mfeed + 1e-6:
                raise SafetyError(f"{fname}={fv} outside [10, {mfeed}]")
        if len(self.wco_expected_mm) != 3 or any(abs(_finite(v, "wco_expected_mm")) > 1e-6 for v in self.wco_expected_mm):
            raise SafetyError("wco_expected_mm must be [0, 0, 0] to prevent MPos=WPos+WCO hard-limit penetration")
        clip_y = _finite(self.clip_y_page_min_mm, "clip_y_page_min_mm")
        if clip_y < 0.0 or clip_y > 120.0:
            raise SafetyError(f"clip_y_page_min_mm={clip_y} outside [0, 120]")
        lcx = _finite(self.left_channel_x_max_mm, "left_channel_x_max_mm")
        if lcx < 0.0 or lcx > 40.0:
            raise SafetyError(f"left_channel_x_max_mm={lcx} outside [0, 40]")
        if len(self.clip_box_page_mm) != 4:
            raise SafetyError("clip_box_page_mm must have 4 coordinates")
        cx0, cy0, cx1, cy1 = (_finite(v, f"clip_box[{i}]") for i, v in enumerate(self.clip_box_page_mm))
        if cx0 >= cx1 or cy0 >= cy1:
            raise SafetyError("clip_box_page_mm must satisfy x0 < x1 and y0 < y1")
        if isinstance(self.max_strokes_per_batch, bool) or self.max_strokes_per_batch < 1:
            raise SafetyError("max_strokes_per_batch must be >= 1")
        if isinstance(self.max_dwell_ms, bool) or not (0 <= self.max_dwell_ms <= 5000):
            raise SafetyError("max_dwell_ms must be in [0, 5000]")
        _finite(self.start_pos_tolerance_mm, "start_pos_tolerance_mm")
        _finite(self.end_pos_tolerance_mm, "end_pos_tolerance_mm")
        if self.start_pos_tolerance_mm <= 0 or self.end_pos_tolerance_mm <= 0:
            raise SafetyError("position tolerances must be > 0")

    @classmethod
    def for_mock(cls, **kwargs: Any) -> "MachineEnvelope":
        defaults: dict[str, Any] = {
            "origin_verified": True,
            "z_ref_verified": True,
            "transform_verified": True,
        }
        defaults.update(kwargs)
        return cls(**defaults)

    def with_verified(self, *, origin: bool | None = None, z_ref: bool | None = None,
                      transform: bool | None = None) -> "MachineEnvelope":
        d = self.to_dict()
        d["clip_box_page_mm"] = tuple(d["clip_box_page_mm"])
        d["wco_expected_mm"] = tuple(d["wco_expected_mm"])
        if origin is not None:
            d["origin_verified"] = bool(origin)
        if z_ref is not None:
            d["z_ref_verified"] = bool(z_ref)
        if transform is not None:
            d["transform_verified"] = bool(transform)
        return MachineEnvelope(**d)

    def page_to_machine(self, x_page: float, y_page: float) -> tuple[float, float]:
        """Verified BtWriter mapping: page +X (right) -> +Y_machine, page +Y (down) -> -X_machine."""
        return (-float(y_page), float(x_page))

    def machine_to_page(self, x_mach: float, y_mach: float) -> tuple[float, float]:
        """Inverse mapping: machine (Xm, Ym) -> page (X_page=Ym, Y_page=-Xm)."""
        return (float(y_mach), -float(x_mach))

    def keepout_rect_page(self) -> tuple[float, float, float, float]:
        """Conservative top keep-out rectangle in page mm (strictly excludes left channel)."""
        cx0, cy0, cx1, cy1 = self.clip_box_page_mm
        # Any point with x_page > left_channel_x_max_mm and y_page < clip_y_page_min_mm is keep-out!
        return (
            min(cx0, self.left_channel_x_max_mm + 1e-3),
            min(cy0, 0.0),
            max(cx1, self.y_max_mm),
            max(cy1, self.clip_y_page_min_mm),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "x_min_mm": self.x_min_mm,
            "x_max_mm": self.x_max_mm,
            "y_min_mm": self.y_min_mm,
            "y_max_mm": self.y_max_mm,
            "clip_y_page_min_mm": self.clip_y_page_min_mm,
            "clip_box_page_mm": list(self.clip_box_page_mm),
            "left_channel_x_max_mm": self.left_channel_x_max_mm,
            "z_up_mm": self.z_up_mm,
            "z_max_mm": self.z_max_mm,
            "default_z_mm": self.default_z_mm,
            "z_approach_mm": self.z_approach_mm,
            "z_approach_feed_mm_min": self.z_approach_feed_mm_min,
            "z_touch_feed_mm_min": self.z_touch_feed_mm_min,
            "z_lift_feed_mm_min": self.z_lift_feed_mm_min,
            "max_feed_mm_min": self.max_feed_mm_min,
            "default_feed_mm_min": self.default_feed_mm_min,
            "max_strokes_per_batch": self.max_strokes_per_batch,
            "max_dwell_ms": self.max_dwell_ms,
            "origin_verified": self.origin_verified,
            "z_ref_verified": self.z_ref_verified,
            "transform_verified": self.transform_verified,
            "profile_version": self.profile_version,
            "wco_expected_mm": list(self.wco_expected_mm),
            "start_pos_tolerance_mm": self.start_pos_tolerance_mm,
            "end_pos_tolerance_mm": self.end_pos_tolerance_mm,
        }


@dataclass(frozen=True)
class PenProfile:
    """Independent per-pen calibration & safety profile (v0.5 multi-pen architecture).

    Strict rules:
    - Effective Z & feed ceilings always take min(machine_envelope, pen_profile).
    - Missing pen_id NEVER falls back silently to another pen profile.
    - Authorization hash binds pen_profile snapshot + verification_epoch so an arm token
      cannot cross a manual pen swap.
    """

    pen_id: str
    label: str = "Standard Pen"
    pen_type: str = "gel"  # "gel" | "pencil" | "fineliner" | "custom"
    tip_mm: float = 0.5
    color: str = "#1e293b"
    mount_height_mm: float = 3.5
    lead_extend_mm: float = 0.0
    z_up_mm: float = 0.0
    z_approach_mm: float = 0.0
    z_down_mm: float = 2.5
    z_max_mm: float = 8.5
    z_approach_feed_mm_min: float = 240.0
    z_touch_feed_mm_min: float = 60.0
    z_lift_feed_mm_min: float = 400.0
    feed_mm_min: float = 1200.0
    corner_feed_mm_min: float = 900.0
    lift_dwell_ms: int = 60
    offset_dx_mm: float = 0.0
    offset_dy_mm: float = 0.0
    pause_every_mm: float = 0.0
    min_segment_mm: float = 0.12
    min_hatch_spacing_mm: float = 0.6
    profile_version: str = "pen-v0.5"

    def __post_init__(self) -> None:
        pid = str(self.pen_id or "").strip()
        if not pid or not re.match(r"^[A-Za-z0-9_-]{1,48}$", pid):
            raise SafetyError(f"invalid pen_id {self.pen_id!r}")
        if str(self.pen_type) not in ("gel", "pencil", "fineliner", "custom"):
            raise SafetyError(f"invalid pen_type {self.pen_type!r}")
        tip = _finite(self.tip_mm, "tip_mm")
        if not (0.1 <= tip <= 3.0):
            raise SafetyError(f"tip_mm={tip} outside [0.1, 3.0]")
        mh = _finite(self.mount_height_mm, "mount_height_mm")
        if not (0.0 <= mh <= 20.0):
            raise SafetyError(f"mount_height_mm={mh} outside [0, 20]")
        le = _finite(self.lead_extend_mm, "lead_extend_mm")
        if not (0.0 <= le <= 5.0):
            raise SafetyError(f"lead_extend_mm={le} outside [0, 5]")
        zup = _finite(self.z_up_mm, "pen.z_up_mm")
        zmax = _finite(self.z_max_mm, "pen.z_max_mm")
        zdown = _finite(self.z_down_mm, "pen.z_down_mm")
        zapp = _finite(self.z_approach_mm, "pen.z_approach_mm")
        if zup < 0.0 or zmax <= zup or zmax > 15.0:
            raise SafetyError(f"pen {pid}: invalid z_up={zup}, z_max={zmax}")
        if zdown < zup or zdown > zmax:
            raise SafetyError(f"pen {pid}: z_down_mm={zdown} outside [{zup}, {zmax}]")
        if zapp < 0.0 or zapp >= zmax:
            raise SafetyError(f"pen {pid}: z_approach_mm={zapp} must be in [0, {zmax})")
        for fname, fval in (
            ("z_approach_feed_mm_min", self.z_approach_feed_mm_min),
            ("z_touch_feed_mm_min", self.z_touch_feed_mm_min),
            ("z_lift_feed_mm_min", self.z_lift_feed_mm_min),
            ("feed_mm_min", self.feed_mm_min),
            ("corner_feed_mm_min", self.corner_feed_mm_min),
        ):
            fv = _finite(fval, f"pen.{fname}")
            if not (10.0 <= fv <= 10000.0):
                raise SafetyError(f"pen {pid}: {fname}={fv} outside [10, 10000]")
        if isinstance(self.lift_dwell_ms, bool) or not (0 <= int(self.lift_dwell_ms) <= 5000):
            raise SafetyError(f"pen {pid}: lift_dwell_ms={self.lift_dwell_ms} outside [0, 5000]")
        dx = _finite(self.offset_dx_mm, "offset_dx_mm")
        dy = _finite(self.offset_dy_mm, "offset_dy_mm")
        if abs(dx) > 10.0 or abs(dy) > 10.0:
            raise SafetyError(f"pen {pid}: swap offset ({dx}, {dy}) exceeds +/-10 mm safety limit; re-clamp pen")
        pe = _finite(self.pause_every_mm, "pause_every_mm")
        if pe < 0.0 or pe > 50000.0:
            raise SafetyError(f"pen {pid}: pause_every_mm={pe} outside [0, 50000]")
        ms = _finite(self.min_segment_mm, "min_segment_mm")
        if not (0.05 <= ms <= 5.0):
            raise SafetyError(f"pen {pid}: min_segment_mm={ms} outside [0.05, 5.0]")
        mhatch = _finite(self.min_hatch_spacing_mm, "min_hatch_spacing_mm")
        if not (0.2 <= mhatch <= 10.0):
            raise SafetyError(f"pen {pid}: min_hatch_spacing_mm={mhatch} outside [0.2, 10.0]")

    def effective_envelope(self, env: MachineEnvelope) -> MachineEnvelope:
        """Intersect machine envelope and pen profile, strictly taking the safer ceiling."""
        eff_z_max = min(env.z_max_mm, self.z_max_mm)
        eff_z_up = max(env.z_up_mm, self.z_up_mm)
        if self.z_down_mm > eff_z_max + 1e-6 or self.z_down_mm < eff_z_up - 1e-6:
            raise SafetyError(
                f"pen {self.pen_id!r} z_down_mm={self.z_down_mm} violates effective Z window [{eff_z_up}, {eff_z_max}]"
            )
        eff_z_app = self.z_approach_mm
        if eff_z_app >= eff_z_max - 1e-6:
            raise SafetyError(
                f"pen {self.pen_id!r} z_approach_mm={eff_z_app} >= effective z_max_mm={eff_z_max}"
            )
        eff_max_feed = min(env.max_feed_mm_min, max(self.feed_mm_min, self.z_lift_feed_mm_min,
                                                    self.z_approach_feed_mm_min, self.z_touch_feed_mm_min))
        eff_feed = min(eff_max_feed, self.feed_mm_min)
        d = env.to_dict()
        d["clip_box_page_mm"] = tuple(d["clip_box_page_mm"])
        d["wco_expected_mm"] = tuple(d["wco_expected_mm"])
        d["z_up_mm"] = eff_z_up
        d["z_max_mm"] = eff_z_max
        d["default_z_mm"] = self.z_down_mm
        d["z_approach_mm"] = eff_z_app
        d["z_approach_feed_mm_min"] = min(eff_max_feed, self.z_approach_feed_mm_min)
        d["z_touch_feed_mm_min"] = min(eff_max_feed, self.z_touch_feed_mm_min)
        d["z_lift_feed_mm_min"] = min(eff_max_feed, self.z_lift_feed_mm_min)
        d["max_feed_mm_min"] = eff_max_feed
        d["default_feed_mm_min"] = eff_feed
        return MachineEnvelope(**d)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pen_id": self.pen_id,
            "label": self.label,
            "pen_type": self.pen_type,
            "tip_mm": self.tip_mm,
            "color": self.color,
            "mount_height_mm": self.mount_height_mm,
            "lead_extend_mm": self.lead_extend_mm,
            "z_up_mm": self.z_up_mm,
            "z_approach_mm": self.z_approach_mm,
            "z_down_mm": self.z_down_mm,
            "z_max_mm": self.z_max_mm,
            "z_approach_feed_mm_min": self.z_approach_feed_mm_min,
            "z_touch_feed_mm_min": self.z_touch_feed_mm_min,
            "z_lift_feed_mm_min": self.z_lift_feed_mm_min,
            "feed_mm_min": self.feed_mm_min,
            "corner_feed_mm_min": self.corner_feed_mm_min,
            "lift_dwell_ms": int(self.lift_dwell_ms),
            "offset_dx_mm": self.offset_dx_mm,
            "offset_dy_mm": self.offset_dy_mm,
            "pause_every_mm": self.pause_every_mm,
            "min_segment_mm": self.min_segment_mm,
            "min_hatch_spacing_mm": self.min_hatch_spacing_mm,
            "profile_version": self.profile_version,
        }


def compute_pen_swap_offset(
    ref_pts_mm: list[tuple[float, float]] | list[list[float]],
    measured_pts_mm: list[tuple[float, float]] | list[list[float]],
    *,
    max_divergence_mm: float = 1.2,
    min_baseline_mm: float = 40.0,
) -> dict[str, Any]:
    """Compute two-cross pen-swap translation compensation; refuses crooked mounts exceeding tolerance."""
    if len(ref_pts_mm) != 2 or len(measured_pts_mm) != 2:
        raise SafetyError("pen swap offset calibration requires exactly 2 distant reference & measured crosses")
    r0 = (_finite(ref_pts_mm[0][0], "ref[0].x"), _finite(ref_pts_mm[0][1], "ref[0].y"))
    r1 = (_finite(ref_pts_mm[1][0], "ref[1].x"), _finite(ref_pts_mm[1][1], "ref[1].y"))
    m0 = (_finite(measured_pts_mm[0][0], "meas[0].x"), _finite(measured_pts_mm[0][1], "meas[0].y"))
    m1 = (_finite(measured_pts_mm[1][0], "meas[1].x"), _finite(measured_pts_mm[1][1], "meas[1].y"))

    baseline = math.hypot(r1[0] - r0[0], r1[1] - r0[1])
    if baseline < min_baseline_mm:
        raise SafetyError(f"two crosses are only {baseline:.1f} mm apart (need >= {min_baseline_mm:.0f} mm)")

    dx0, dy0 = r0[0] - m0[0], r0[1] - m0[1]
    dx1, dy1 = r1[0] - m1[0], r1[1] - m1[1]
    divergence = math.hypot(dx1 - dx0, dy1 - dy0)
    dx = round((dx0 + dx1) / 2.0, 3)
    dy = round((dy0 + dy1) / 2.0, 3)

    if divergence > max_divergence_mm:
        return {
            "ok": False,
            "re_clamp_required": True,
            "divergence_mm": round(divergence, 3),
            "max_divergence_mm": max_divergence_mm,
            "raw_offsets_mm": [[round(dx0, 3), round(dy0, 3)], [round(dx1, 3), round(dy1, 3)]],
            "reason": (
                f"两点偏移差异 {divergence:.2f} mm > 容差 {max_divergence_mm:.2f} mm，"
                "说明笔杆装歪或纸张发生位移，禁止强行平移拟合，请重新装夹铅笔。"
            ),
        }
    if abs(dx) > 10.0 or abs(dy) > 10.0:
        return {
            "ok": False,
            "re_clamp_required": True,
            "divergence_mm": round(divergence, 3),
            "offset_dx_mm": dx,
            "offset_dy_mm": dy,
            "reason": f"偏心量 ({dx:.2f}, {dy:.2f}) mm 超出 ±10 mm 安全补偿上限，请重新居中装笔。",
        }
    return {
        "ok": True,
        "re_clamp_required": False,
        "offset_dx_mm": dx,
        "offset_dy_mm": dy,
        "divergence_mm": round(divergence, 3),
        "baseline_mm": round(baseline, 2),
        "reason": f"双十字一致度良好（差异 {divergence:.2f} mm），建议补偿 dx={dx:+.2f} mm, dy={dy:+.2f} mm。",
    }


def segment_intersects_rect(
    p0: tuple[float, float],
    p1: tuple[float, float],
    rect: tuple[float, float, float, float],
    *,
    eps: float = 1e-6,
) -> bool:
    """Exact Liang-Barsky test: True if segment p0->p1 enters the interior of rect=(x0,y0,x1,y1)."""
    x0, y0 = p0
    x1, y1 = p1
    rx0, ry0, rx1, ry1 = rect
    # Shrink rect slightly by eps so grazing the safe boundary (e.g. y_page == 35.0) is allowed
    rx0 += eps
    ry0 += eps
    rx1 -= eps
    ry1 -= eps
    if rx0 >= rx1 or ry0 >= ry1:
        return False

    dx = x1 - x0
    dy = y1 - y0
    t0, t1 = 0.0, 1.0
    for p, q in (
        (-dx, x0 - rx0),
        (dx, rx1 - x0),
        (-dy, y0 - ry0),
        (dy, ry1 - y0),
    ):
        if abs(p) < 1e-12:
            if q < 0.0:
                return False
        else:
            r = q / p
            if p < 0.0:
                if r > t1:
                    return False
                if r > t0:
                    t0 = r
            else:
                if r < t0:
                    return False
                if r < t1:
                    t1 = r
    return t0 <= t1


def check_point_safe(
    x_page: float,
    y_page: float,
    env: MachineEnvelope,
    *,
    pen_down: bool = True,
    allow_home: bool = False,
    label: str = "point",
) -> tuple[float, float]:
    """Validate page point & mapped machine coordinates with distinct pen-down / pen-up rules."""
    xp = _finite(x_page, f"{label}.x_page")
    yp = _finite(y_page, f"{label}.y_page")
    xm, ym = env.page_to_machine(xp, yp)
    if xm < env.x_min_mm - 1e-6 or xm > env.x_max_mm + 1e-6:
        raise SafetyError(f"{label}: machine X={xm:.3f} outside [{env.x_min_mm}, {env.x_max_mm}]")
    if ym < env.y_min_mm - 1e-6 or ym > env.y_max_mm + 1e-6:
        raise SafetyError(f"{label}: machine Y={ym:.3f} outside [{env.y_min_mm}, {env.y_max_mm}]")
    if allow_home and abs(xp) < 1e-6 and abs(yp) < 1e-6:
        return xm, ym

    if pen_down:
        # Pen-down strictly prohibited in top clip band AND left travel channel!
        if yp < env.clip_y_page_min_mm - 1e-6:
            raise SafetyError(
                f"{label}: pen-down page Y={yp:.2f} mm enters top clip keep-out (< {env.clip_y_page_min_mm} mm)"
            )
        if xp <= env.left_channel_x_max_mm + 1e-6:
            raise SafetyError(
                f"{label}: pen-down page X={xp:.2f} mm enters left travel-only channel (<= {env.left_channel_x_max_mm} mm)"
            )
    else:
        # Pen-up travel may use left channel (xp <= left_channel_x_max_mm) OR safe area (yp >= clip_y_page_min_mm)
        if yp < env.clip_y_page_min_mm - 1e-6 and xp > env.left_channel_x_max_mm + 1e-6:
            raise SafetyError(
                f"{label}: travel point ({xp:.2f}, {yp:.2f}) enters top binder-clip keep-out"
            )
    return xm, ym


def check_z_safe(z_mm: float, env: MachineEnvelope, label: str = "z_mm") -> float:
    z = _finite(z_mm, label)
    if z < env.z_up_mm - 1e-6 or z > env.z_max_mm + 1e-6:
        raise SafetyError(f"{label}={z:.3f} outside hard Z limits [{env.z_up_mm}, {env.z_max_mm}]")
    return z


def check_feed_safe(feed: float, env: MachineEnvelope, label: str = "feed_mm_min") -> float:
    f = _finite(feed, label)
    if f < 10.0 or f > env.max_feed_mm_min + 1e-6:
        raise SafetyError(f"{label}={f:.2f} outside [10.0, {env.max_feed_mm_min}]")
    return f


def _safe_travel_waypoints_page(
    start_page: tuple[float, float],
    target_page: tuple[float, float],
    env: MachineEnvelope,
) -> list[tuple[float, float]]:
    """Return safe pen-up travel waypoints from start_page to target_page avoiding clip keep-out."""
    keepout = env.keepout_rect_page()
    if not segment_intersects_rect(start_page, target_page, keepout):
        return [target_page]

    safe_y = env.clip_y_page_min_mm + 1.0
    sx, sy = start_page
    tx, ty = target_page

    # Route around the L-shaped safe corridor: either down left channel first, or out to safe_y first!
    candidates: list[list[tuple[float, float]]] = []
    if sx <= env.left_channel_x_max_mm + 1e-6 and ty >= env.clip_y_page_min_mm - 1e-6:
        # Descending from left channel to main writing area: go down along sx to ty, then across to tx
        candidates.append([(sx, ty), target_page])
        candidates.append([(0.0, safe_y), (tx, safe_y), target_page])
    elif tx <= env.left_channel_x_max_mm + 1e-6 and sy >= env.clip_y_page_min_mm - 1e-6:
        # Returning from writing area into left channel: go horizontally to tx (or 0) at sy, then up to ty
        candidates.append([(tx, sy), target_page])
        candidates.append([(0.0, max(sy, safe_y)), (0.0, ty), target_page])
    else:
        # General detour via safe_y or left channel (0, safe_y)
        candidates.append([(sx, safe_y), (tx, safe_y), target_page])
        candidates.append([(0.0, max(sy, safe_y)), (0.0, max(ty, safe_y)), target_page])

    for path in candidates:
        cur = start_page
        valid = True
        for wp in path:
            try:
                check_point_safe(wp[0], wp[1], env, pen_down=False, allow_home=True, label="detour")
            except SafetyError:
                valid = False
                break
            if segment_intersects_rect(cur, wp, keepout):
                valid = False
                break
            cur = wp
        if valid:
            return path

    raise SafetyError(
        f"cannot find clip-safe pen-up detour from {start_page} to {target_page}"
    )


# Strict whitelist G-code linter: only G21, G90, G0, G1, G4 allowed; zero $, G28, M3/4/5, diagonal XY+Z
_ALLOWED_RE = re.compile(
    r"^(?:G21|G90|G0\s+X-?\d+(?:\.\d+)?\s+Y-?\d+(?:\.\d+)?|"
    r"G1\s+Z-?\d+(?:\.\d+)?\s+F\d+(?:\.\d+)?|"
    r"G1\s+X-?\d+(?:\.\d+)?\s+Y-?\d+(?:\.\d+)?(?:\s+F\d+(?:\.\d+)?)?|"
    r"G4\s+P\d+(?:\.\d+)?)$"
)
_FORBIDDEN_RE = re.compile(r"(\$|G28|G30|M0?[345]\b|G92)", re.IGNORECASE)


def lint_gcode_lines(lines: tuple[str, ...] | list[str], env: MachineEnvelope) -> None:
    """Strict second-layer whitelist + kinematic + keep-out segment linter."""
    if not lines:
        raise SafetyError("empty G-code program")
    keepout = env.keepout_rect_page()
    cur_page = (0.0, 0.0)
    cur_z = env.z_up_mm

    for idx, raw in enumerate(lines, 1):
        code = raw.split(";", 1)[0].strip()
        if not code:
            continue
        if _FORBIDDEN_RE.search(code):
            raise SafetyError(f"line {idx}: forbidden command blocked: {code}")
        if not _ALLOWED_RE.match(code):
            raise SafetyError(f"line {idx}: command outside strict whitelist (G21/G90/G0/G1/G4): {code}")
        if "Z" in code and ("X" in code or "Y" in code):
            raise SafetyError(f"line {idx}: diagonal XY+Z plunge forbidden: {code}")

        m_f = re.search(r"F(\d+(?:\.\d+)?)", code)
        if m_f:
            fval = float(m_f.group(1))
            if fval < 10.0 or fval > env.max_feed_mm_min + 1e-6:
                raise SafetyError(f"line {idx}: quantized feed F={fval} outside [10, {env.max_feed_mm_min}]")

        m_z = re.search(r"Z(-?\d+(?:\.\d+)?)", code)
        if m_z:
            new_z = check_z_safe(float(m_z.group(1)), env, f"line {idx} Z")
            # P0-1 fix: EVERY Z plunge (new_z > z_up_mm) MUST verify cur_page is pen-down safe!
            if new_z > env.z_up_mm + 1e-4:
                check_point_safe(cur_page[0], cur_page[1], env, pen_down=True,
                                 allow_home=False, label=f"line {idx} Z-plunge at {cur_page}")
            cur_z = new_z

        m_xy = re.search(r"X(-?\d+(?:\.\d+)?)\s+Y(-?\d+(?:\.\d+)?)", code)
        if m_xy:
            xm, ym = float(m_xy.group(1)), float(m_xy.group(2))
            nxt_page = env.machine_to_page(xm, ym)
            is_down = cur_z > env.z_up_mm + 1e-4
            if is_down and code.startswith("G0"):
                raise SafetyError(f"line {idx}: rapid G0 forbidden while pen is down (Z={cur_z:.3f})")
            check_point_safe(nxt_page[0], nxt_page[1], env, pen_down=is_down,
                             allow_home=(not is_down), label=f"line {idx}")
            if segment_intersects_rect(cur_page, nxt_page, keepout):
                raise SafetyError(
                    f"line {idx}: segment {cur_page} -> {nxt_page} crosses top binder-clip keep-out!"
                )
            cur_page = nxt_page

    if cur_z > env.z_up_mm + 1e-4:
        raise SafetyError("G-code program ends with pen still down (Z > z_up_mm)")


@dataclass(frozen=True)
class StrokeSpec:
    """One structured stroke in page coordinates (mm)."""

    cell_id: str
    points_page: tuple[tuple[float, float], ...]
    z_mm: float
    feed_mm_min: float = 2500.0
    pen_down: bool = True  # False for dry-frame hover moves
    stroke_label: str = ""

    def __init__(
        self,
        cell_id: str,
        points_page: list[tuple[float, float]] | tuple[tuple[float, float], ...],
        z_mm: float,
        feed_mm_min: float = 2500.0,
        pen_down: bool = True,
        stroke_label: str = "",
    ) -> None:
        pd = _strict_bool(pen_down, "pen_down")
        pts = tuple((_finite(p[0], "pt.x"), _finite(p[1], "pt.y")) for p in points_page)
        object.__setattr__(self, "cell_id", str(cell_id))
        object.__setattr__(self, "points_page", pts)
        object.__setattr__(self, "z_mm", _finite(z_mm, "z_mm"))
        object.__setattr__(self, "feed_mm_min", _finite(feed_mm_min, "feed_mm_min"))
        object.__setattr__(self, "pen_down", pd)
        object.__setattr__(self, "stroke_label", str(stroke_label or cell_id))


def compute_batch_hash(
    job_type: str,
    gcode_lines: tuple[str, ...] | list[str],
    envelope_dict: dict[str, Any],
    *,
    pen_profile_dict: dict[str, Any] | None = None,
    verification_epoch: int | None = None,
) -> str:
    payload: dict[str, Any] = {
        "job_type": job_type,
        "lines": list(gcode_lines),
        "envelope": envelope_dict,
    }
    if pen_profile_dict is not None:
        payload["pen_profile"] = pen_profile_dict
    if verification_epoch is not None:
        payload["verification_epoch"] = int(verification_epoch)
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


@dataclass(frozen=True)
class CompiledBatch:
    job_id: str
    job_type: str
    gcode_lines: tuple[str, ...]
    cells: tuple[dict[str, Any], ...]
    stats: dict[str, Any]
    payload_hash: str
    envelope_snapshot: dict[str, Any]
    sheet_id: str = ""
    bboxes_mm: tuple[tuple[float, float, float, float], ...] = ()
    eval_cells: tuple[dict[str, Any], ...] = ()
    pen_profile_snapshot: dict[str, Any] | None = None
    verification_epoch: int | None = None

    def verify_integrity(
        self,
        current_env: MachineEnvelope,
        *,
        current_pen: PenProfile | None = None,
        current_epoch: int | None = None,
    ) -> None:
        """Re-compute content + config + pen + epoch hash right before execution."""
        eff_env = current_pen.effective_envelope(current_env) if current_pen is not None else current_env
        expected_env = eff_env.to_dict()
        if expected_env != self.envelope_snapshot:
            raise SafetyError("machine/pen envelope changed after dry-run; re-run dry-run and arm")
        if self.pen_profile_snapshot is not None:
            if current_pen is None or current_pen.to_dict() != self.pen_profile_snapshot:
                raise SafetyError(
                    f"active pen mismatch (batch bound to pen_id={self.pen_profile_snapshot.get('pen_id')!r}); "
                    "re-run dry-run and arm for the mounted pen"
                )
        if self.verification_epoch is not None and current_epoch is not None:
            if int(current_epoch) != int(self.verification_epoch):
                raise SafetyError(
                    "pen swap or verification epoch changed after dry-run; authorization cannot span a pen swap"
                )
        recomputed = compute_batch_hash(
            self.job_type,
            self.gcode_lines,
            self.envelope_snapshot,
            pen_profile_dict=self.pen_profile_snapshot,
            verification_epoch=self.verification_epoch,
        )
        if recomputed != self.payload_hash:
            raise SafetyError("compiled batch payload integrity mismatch (tampering detected)")
        lint_gcode_lines(self.gcode_lines, eff_env)


def compile_structured_strokes(
    job_id: str,
    job_type: str,
    strokes: list[StrokeSpec],
    cells_meta: list[dict[str, Any]],
    env: MachineEnvelope,
    *,
    lift_dwell_ms: int = 60,
    z_feed_mm_min: float | None = None,
    sheet_id: str = "",
    eval_cells: list[dict[str, Any]] | None = None,
    pen_profile: PenProfile | None = None,
    verification_epoch: int | None = None,
    segment_index: int | None = None,
) -> CompiledBatch:
    """Compile validated StrokeSpec list into strictly safe GRBL G-code with optional per-pen limits & offset."""
    eff_env = pen_profile.effective_envelope(env) if pen_profile is not None else env
    if not (eff_env.origin_verified and eff_env.z_ref_verified and eff_env.transform_verified):
        raise SafetyError(
            "machine origin, Z reference, and coordinate transform must be verified before compiling "
            "(run /probe and confirm startup verification on real hardware)"
        )
    if not strokes:
        raise SafetyError("batch has zero strokes")

    # Apply pen-specific tip offset compensation & optional lead-advance segmentation
    eff_strokes = list(strokes)
    dx_off = pen_profile.offset_dx_mm if pen_profile is not None else 0.0
    dy_off = pen_profile.offset_dy_mm if pen_profile is not None else 0.0
    if abs(dx_off) > 1e-6 or abs(dy_off) > 1e-6:
        shifted_list: list[StrokeSpec] = []
        for st in eff_strokes:
            if st.pen_down:
                spts = [(round(px + dx_off, 3), round(py + dy_off, 3)) for px, py in st.points_page]
                shifted_list.append(StrokeSpec(
                    st.cell_id, spts, z_mm=st.z_mm, feed_mm_min=st.feed_mm_min,
                    pen_down=st.pen_down, stroke_label=st.stroke_label,
                ))
            else:
                shifted_list.append(st)
        eff_strokes = shifted_list

    pause_budget = pen_profile.pause_every_mm if pen_profile is not None else 0.0
    lead_checkpoints: list[dict[str, Any]] = []
    total_segments = 1
    if pause_budget > 0.0:
        seg_buckets: list[list[StrokeSpec]] = [[]]
        seg_len_acc = 0.0
        cum_len = 0.0
        for idx_s, st in enumerate(eff_strokes):
            slen = sum(
                math.hypot(b[0] - a[0], b[1] - a[1])
                for a, b in zip(st.points_page, st.points_page[1:])
            ) if st.pen_down else 0.0
            if seg_buckets[-1] and seg_len_acc + slen > pause_budget:
                lead_checkpoints.append({
                    "after_stroke_index": idx_s,
                    "cumulative_write_mm": round(cum_len, 1),
                    "segment_completed": len(seg_buckets),
                })
                seg_buckets.append([])
                seg_len_acc = 0.0
            seg_buckets[-1].append(st)
            seg_len_acc += slen
            cum_len += slen
        total_segments = len(seg_buckets)
        if segment_index is not None:
            if isinstance(segment_index, bool) or not isinstance(segment_index, int) or not (1 <= segment_index <= total_segments):
                raise SafetyError(f"segment_index={segment_index} outside [1, {total_segments}]")
            eff_strokes = seg_buckets[segment_index - 1]

    if len(eff_strokes) > eff_env.max_strokes_per_batch:
        raise SafetyError(f"batch has {len(eff_strokes)} strokes > limit {eff_env.max_strokes_per_batch}")
    if isinstance(lift_dwell_ms, bool) or lift_dwell_ms < 0 or lift_dwell_ms > eff_env.max_dwell_ms:
        raise SafetyError(f"lift_dwell_ms={lift_dwell_ms} outside [0, {eff_env.max_dwell_ms}]")
    z_lift_f = check_feed_safe(z_feed_mm_min if z_feed_mm_min is not None else eff_env.z_lift_feed_mm_min, eff_env, "z_lift_feed_mm_min")
    z_app_f = check_feed_safe(eff_env.z_approach_feed_mm_min, eff_env, "z_approach_feed_mm_min")
    z_touch_f = check_feed_safe(z_feed_mm_min if z_feed_mm_min is not None else eff_env.z_touch_feed_mm_min, eff_env, "z_touch_feed_mm_min")
    keepout = eff_env.keepout_rect_page()
    pen_tag = f" pen={pen_profile.pen_id}" if pen_profile is not None else ""

    lines: list[str] = [
        f"; sciscribe-workbench v0.5.0 batch {job_id} ({job_type}{pen_tag})",
        "G21",
        "G90",
        f"G1 Z{eff_env.z_up_mm:.3f} F{z_lift_f:.0f}",
    ]

    write_mm = 0.0
    travel_mm = 0.0
    write_time_s = 0.0
    z_time_s = 0.0
    pen_downs = 0
    cur_page = (0.0, 0.0)
    cur_xm, cur_ym = 0.0, 0.0
    xs_m: list[float] = []
    ys_m: list[float] = []
    stroke_bboxes: list[tuple[float, float, float, float]] = []

    for si, st in enumerate(eff_strokes):
        if len(st.points_page) < 2:
            raise SafetyError(f"stroke #{si} ({st.cell_id}) needs >= 2 points")
        z = check_z_safe(st.z_mm, eff_env, f"stroke #{si}.z_mm")
        # P0-1 fix: pen_down=False MUST stay at z_up_mm (never plunge while claiming pen-up!)
        if not st.pen_down and z > eff_env.z_up_mm + 1e-6:
            raise SafetyError(
                f"stroke #{si} ({st.cell_id}): pen_down=False cannot plunge Z={z:.3f} > z_up_mm={eff_env.z_up_mm:.3f}"
            )
        feed = check_feed_safe(min(st.feed_mm_min, eff_env.max_feed_mm_min), eff_env, f"stroke #{si}.feed_mm_min")

        # Validate every point & verify stroke has positive total length and never crosses keep-out
        mapped_m: list[tuple[float, float]] = []
        total_len = 0.0
        for pi, (px, py) in enumerate(st.points_page):
            xm, ym = check_point_safe(px, py, eff_env, pen_down=st.pen_down, label=f"stroke #{si} pt {pi}")
            mapped_m.append((xm, ym))
            if pi > 0:
                p_prev = st.points_page[pi - 1]
                p_cur = (px, py)
                if segment_intersects_rect(p_prev, p_cur, keepout):
                    raise SafetyError(
                        f"stroke #{si} ({st.cell_id}) segment {p_prev}->{p_cur} intersects clip keep-out"
                    )
                total_len += math.hypot(px - p_prev[0], py - p_prev[1])
        if total_len < 0.1:
            raise SafetyError(f"stroke #{si} ({st.cell_id}) has near-zero length ({total_len:.4f} mm)")

        if st.pen_down:
            sxs = [p[0] for p in st.points_page]
            sys_ = [p[1] for p in st.points_page]
            stroke_bboxes.append((min(sxs), min(sys_), max(sxs), max(sys_)))

        # Safe pen-up travel from cur_page -> start of stroke (auto-detours around clip!)
        start_page = st.points_page[0]
        waypoints = _safe_travel_waypoints_page(cur_page, start_page, eff_env)
        for wp in waypoints:
            wxm, wym = eff_env.page_to_machine(wp[0], wp[1])
            if math.hypot(wxm - cur_xm, wym - cur_ym) > 1e-4:
                lines.append(f"G0 X{wxm:.3f} Y{wym:.3f}")
                travel_mm += math.hypot(wxm - cur_xm, wym - cur_ym)
                cur_xm, cur_ym = wxm, wym
                cur_page = wp
                xs_m.append(wxm)
                ys_m.append(wym)

        if st.pen_down:
            if eff_env.z_approach_mm > eff_env.z_up_mm + 1e-6 and z > eff_env.z_approach_mm + 1e-6:
                lines.append(f"G1 Z{eff_env.z_approach_mm:.3f} F{z_app_f:.0f}")
                lines.append(f"G1 Z{z:.3f} F{z_touch_f:.0f}")
                z_time_s += (eff_env.z_approach_mm - eff_env.z_up_mm) / z_app_f * 60.0
                z_time_s += (z - eff_env.z_approach_mm) / z_touch_f * 60.0
            else:
                plunge_f = z_touch_f if eff_env.z_approach_mm > eff_env.z_up_mm + 1e-6 else z_lift_f
                lines.append(f"G1 Z{z:.3f} F{plunge_f:.0f}")
                z_time_s += abs(z - eff_env.z_up_mm) / plunge_f * 60.0
            pen_downs += 1

        for pi, (xm, ym) in enumerate(mapped_m[1:], 1):
            cmd = f"G1 X{xm:.3f} Y{ym:.3f} F{feed:.0f}" if pi == 1 else f"G1 X{xm:.3f} Y{ym:.3f}"
            lines.append(cmd)
            seg = math.hypot(xm - cur_xm, ym - cur_ym)
            if st.pen_down:
                write_mm += seg
            else:
                travel_mm += seg
            write_time_s += seg / feed * 60.0
            cur_xm, cur_ym = xm, ym
            cur_page = st.points_page[pi]
            xs_m.append(xm)
            ys_m.append(ym)

        # Lift cleanly + dwell to prevent drag marks
        if st.pen_down:
            lines.append(f"G1 Z{eff_env.z_up_mm:.3f} F{z_lift_f:.0f}")
            z_time_s += abs(z - eff_env.z_up_mm) / z_lift_f * 60.0
        if st.pen_down and lift_dwell_ms > 0:
            lines.append(f"G4 P{lift_dwell_ms / 1000.0:.3f}")
            z_time_s += lift_dwell_ms / 1000.0

    # Clip-safe return to (0, 0) via verified detour waypoints
    return_wps = _safe_travel_waypoints_page(cur_page, (0.0, 0.0), eff_env)
    for wp in return_wps:
        wxm, wym = eff_env.page_to_machine(wp[0], wp[1])
        if math.hypot(wxm - cur_xm, wym - cur_ym) > 1e-4:
            lines.append(f"G0 X{wxm:.3f} Y{wym:.3f}")
            travel_mm += math.hypot(wxm - cur_xm, wym - cur_ym)
            cur_xm, cur_ym = wxm, wym
            cur_page = wp

    gcode_tuple = tuple(lines)
    lint_gcode_lines(gcode_tuple, eff_env)

    env_dict = eff_env.to_dict()
    pen_dict = pen_profile.to_dict() if pen_profile is not None else None
    payload_hash = compute_batch_hash(
        job_type, gcode_tuple, env_dict,
        pen_profile_dict=pen_dict,
        verification_epoch=verification_epoch,
    )

    # Honest motion duration estimate using actual stroke feeds & conservative rapid rate (4500 mm/min)
    est_s = write_time_s + (travel_mm / 4500.0) * 60.0 + z_time_s + pen_downs * 0.08
    stats: dict[str, Any] = {
        "strokes": len(eff_strokes),
        "pen_downs": pen_downs,
        "lines": len(gcode_tuple),
        "write_mm": round(write_mm, 2),
        "travel_mm": round(travel_mm, 2),
        "estimated_seconds": round(est_s, 1),
        "machine_x_range": [round(min(xs_m), 3), round(max(xs_m), 3)] if xs_m else [0.0, 0.0],
        "machine_y_range": [round(min(ys_m), 3), round(max(ys_m), 3)] if ys_m else [0.0, 0.0],
        "soft_limit_violations": 0,
        "gcode_preview_head": list(gcode_tuple[:8]),
        "gcode_preview_tail": list(gcode_tuple[-4:]),
    }
    if pen_profile is not None:
        stats["pen_id"] = pen_profile.pen_id
        stats["pen_type"] = pen_profile.pen_type
        stats["pen_offset_mm"] = [pen_profile.offset_dx_mm, pen_profile.offset_dy_mm]
        stats["lead_budget_mm"] = pause_budget
        stats["lead_advance_checkpoints"] = lead_checkpoints
        stats["total_segments"] = total_segments
        if segment_index is not None:
            stats["segment_index"] = segment_index
    frozen_cells = tuple(copy.deepcopy(c) for c in cells_meta)
    frozen_eval_cells = tuple(copy.deepcopy(c) for c in (eval_cells if eval_cells is not None else cells_meta))
    return CompiledBatch(
        job_id=job_id,
        job_type=job_type,
        gcode_lines=gcode_tuple,
        cells=frozen_cells,
        stats=stats,
        payload_hash=payload_hash,
        envelope_snapshot=env_dict,
        sheet_id=sheet_id,
        bboxes_mm=tuple(stroke_bboxes),
        eval_cells=frozen_eval_cells,
        pen_profile_snapshot=pen_dict,
        verification_epoch=verification_epoch,
    )


@dataclass
class ArmAuthorization:
    """Timed, single-use authorization bound to one frozen dry-run payload hash."""

    token: str
    job_id: str
    payload_hash: str
    expires_at: float
    consumed: bool = False

    def is_valid(self, job_id: str, payload_hash: str, now: float | None = None) -> tuple[bool, str]:
        t = time.monotonic() if now is None else now
        if self.consumed:
            return False, "authorization already consumed (replay blocked)"
        if not math.isfinite(self.expires_at) or t > self.expires_at:
            return False, "authorization expired (re-arm required)"
        if self.job_id != job_id or self.payload_hash != payload_hash:
            return False, "authorization hash/job mismatch (re-run dry-run and arm)"
        return True, "ok"


def issue_arm_token(job_id: str, payload_hash: str, ttl_seconds: float = 120.0) -> ArmAuthorization:
    ttl = _finite(ttl_seconds, "ttl_seconds")
    if ttl < 1.0 or ttl > 600.0:
        raise SafetyError(f"ttl_seconds={ttl} must be finite and within [1.0, 600.0]")
    # Use hex token so it NEVER begins with '-' (avoids CLI argparse flag ambiguity!)
    return ArmAuthorization(
        token="arm_" + secrets.token_hex(16),
        job_id=job_id,
        payload_hash=payload_hash,
        expires_at=time.monotonic() + ttl,
        consumed=False,
    )
