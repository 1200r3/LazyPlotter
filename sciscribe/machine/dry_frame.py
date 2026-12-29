"""Hover dry frame ("3 秒悬空走框", HW-010): trace the job's bounding box once with the pen up.

The operator runs this before a job to see where it will land on the paper.  Rules (same style and
safety as ``gcode.compiler.asymmetric_l_dryrun``):

* the pen NEVER goes down: Z machines go to the hover Z (``ZFloatWindow.hover_z_mm``, default the
  profile ``pen_up_z_mm``) with a pure Z move, trace the rectangle with explicit-F XY moves and go back
  to ``pen_up_z_mm``; servo machines trace at pen-up and never send the pen-down command (M3);
* every corner and every Z is checked against ``Envelope.from_profile``: the frame is refused
  (``SoftLimitError``), never clamped, when it leaves the soft limits;
* a hover Z at or below the contact Z is refused;
* no ``$`` commands, no ``G28`` / ``$H`` homing, no EEPROM writes; ``lint_program`` must be clean;
* the feed is chosen so that one lap takes about ``duration_s`` per ``simulate()``'s timing model,
  capped by the profile ``xy_travel_feed_mm_min`` and ``DryFrame.max_feed_mm_min``.

EBB (AxiDraw) profiles are refused for now (``DryFrameError``).  This module only builds text: it never
opens a port.
"""
from __future__ import annotations

import math
import re

from ..config import MachineProfile
from ..gcode.backends import backend_for, f3
from ..gcode.compiler import Envelope, GcodeProgram, SafetyLintError, SoftLimitError, lint_program
from ..gcode.simulator import simulate
from ..gcode.transform import PageToMachine
from ..ir import PageIR
from .capabilities import CapabilityError, MachineCapabilities, depth, has_z_axis, pen_z

MIN_FEED_MM_MIN = 60.0  # 1 mm/s: slower than this the frame is pointless
MIN_PERIMETER_MM = 0.1
DEFAULT_PAGE_SIZE = (210.0, 297.0)

_Z_VALUE = re.compile(r"\bZ\s*([-+]?\d*\.?\d+)")


class DryFrameError(ValueError):
    """The dry frame cannot be built (no ink, unsupported protocol, bad arguments)."""


def _rect_seconds(wx: float, wy: float, feed: float, profile: MachineProfile) -> float:
    """One lap of a wx x wy machine rectangle at ``feed`` (pen up), timed by ``simulate()``."""
    text = "\n".join(["G91", f"G1 X{f3(wx)} F{f3(feed)}", f"G1 Y{f3(wy)}", f"G1 X{f3(-wx)}", f"G1 Y{f3(-wy)}"])
    return simulate(text, profile).est_seconds


def _solve_feed(wx: float, wy: float, duration: float, cap: float, profile: MachineProfile):
    """-> (feed mm/min, lap seconds, capped?).  Lap time decreases with feed; bisect for ``duration``."""
    t_cap = _rect_seconds(wx, wy, cap, profile)
    if t_cap >= duration:
        return cap, t_cap, True
    floor = min(MIN_FEED_MM_MIN, cap)
    t_floor = _rect_seconds(wx, wy, floor, profile)
    if t_floor <= duration:  # tiny frame: even 1 mm/s is quicker than asked
        return floor, t_floor, False
    lo, hi = floor, cap
    for _ in range(40):
        mid = (lo + hi) / 2
        if _rect_seconds(wx, wy, mid, profile) > duration:
            lo = mid
        else:
            hi = mid
    feed = float(min(cap, max(floor, round(hi))))
    return feed, _rect_seconds(wx, wy, feed, profile), False


def _frame_bbox(page: PageIR | None, bbox, margin: float):
    if bbox is not None:
        try:
            x0, y0, x1, y1 = (float(v) for v in bbox)
        except (TypeError, ValueError):
            raise DryFrameError(f"bbox must be (x0, y0, x1, y1) in page mm, got {bbox!r}") from None
        if not all(math.isfinite(v) for v in (x0, y0, x1, y1)):
            raise DryFrameError(f"bbox is not finite: {bbox!r}")
        x0, x1 = min(x0, x1), max(x0, x1)
        y0, y1 = min(y0, y1), max(y0, y1)
    else:
        if page is None:
            raise DryFrameError("dry frame needs a page (its ink bounding box) or an explicit bbox")
        if not any(s.points for s in page.ink()):
            raise DryFrameError(f"page {page.number} has no ink strokes: nothing to frame (pass an explicit bbox)")
        x0, y0, x1, y1 = page.ink_bbox()
    return x0 - margin, y0 - margin, x1 + margin, y1 + margin


def _check_output(lines: list[str], profile: MachineProfile, backend, hover: float | None) -> list[str]:
    """Extra guards on top of ``lint_program`` (which allows G28 when a profile permits homing)."""
    problems = []
    pen = profile.pen
    up_cmd = str(pen.get("pen_up_cmd", "M5")).strip().upper()
    down_cmd = str(pen.get("pen_down_cmd", "M3 S30")).strip().upper()
    for n, raw in enumerate(lines, 1):
        line = raw.split(";", 1)[0].strip().upper()
        if not line:
            continue
        if line.startswith("$"):
            problems.append(f"line {n}: '$' command in a dry frame: {line}")
        if re.match(r"^G(28|30)(\D|$)", line):
            problems.append(f"line {n}: homing / reference move in a dry frame: {line}")
        if backend.z_moves:
            if re.search(r"\bM0?[345]\b", line):
                problems.append(f"line {n}: spindle/servo command on a Z machine: {line}")
            for m in _Z_VALUE.finditer(line):
                # the lowest Z allowed is the hover Z or pen_up Z, whichever is lower (hover may sit above pen-up)
                if depth(float(m.group(1)), profile) > max(depth(hover, profile), 0.0) + 1e-9:
                    problems.append(f"line {n}: Z {m.group(1)} is below the hover / pen-up Z: {line}")
        else:
            if line == down_cmd or (re.search(r"\bM0?[34]\b", line) and line != up_cmd):
                problems.append(f"line {n}: pen-down command in a dry frame: {line}")
    return problems


def dry_frame_program(page: PageIR | None, profile: MachineProfile, caps: MachineCapabilities | None = None, *,
                      bbox=None, offset: tuple[float, float] = (0.0, 0.0), duration_s: float | None = None,
                      margin_mm: float | None = None, page_size: tuple[float, float] | None = None,
                      return_home: bool = True, title: str = "") -> GcodeProgram:
    """G-code that traces the job frame once with the pen up / hovering.

    ``page``: its INK bounding box is the frame (unless ``bbox`` = (x0, y0, x1, y1) in page mm is given).
    ``offset``: the same page-space shift as ``CompileOptions.offset`` / ``gcode --offset``.
    ``duration_s`` / ``margin_mm`` default to ``caps.dry_frame``; ``caps`` defaults to
    ``MachineCapabilities.from_profile(profile)`` (sidecar / profile section / defaults).
    ``page_size`` (mm) is only used when ``page`` is None (default A4 portrait).
    Raises ``SoftLimitError`` (frame outside the envelope), ``SafetyLintError`` (hover at/below contact,
    unsafe output), ``CapabilityError`` (invalid capabilities) or ``DryFrameError``.
    """
    if profile.protocol == "ebb":
        raise DryFrameError("dry frame is not supported for EBB (AxiDraw) profiles yet: "
                            "only GRBL / Marlin G-code machines")
    if caps is None:
        caps = MachineCapabilities.from_profile(profile)
    problems = caps.validate(profile)
    if problems:
        raise CapabilityError("machine capabilities are invalid - refusing to build a dry frame:\n  "
                              + "\n  ".join(problems))
    if profile.coords.get("homing_enabled") and profile.forbid_homing:
        raise SafetyLintError("profile claims homing_enabled but forbids homing commands - inconsistent")
    cfg = caps.dry_frame
    duration = float(cfg.duration_s if duration_s is None else duration_s)
    margin = float(cfg.margin_mm if margin_mm is None else margin_mm)
    if not (math.isfinite(duration) and 0 < duration <= 120):
        raise DryFrameError(f"duration must be in (0, 120] s, got {duration}")
    if not (math.isfinite(margin) and margin >= 0):
        raise DryFrameError(f"margin must be >= 0 mm, got {margin}")

    backend = backend_for(profile)
    x0, y0, x1, y1 = _frame_bbox(page, bbox, margin)
    pw, ph = (page.width, page.height) if page is not None else (page_size or DEFAULT_PAGE_SIZE)
    xf = PageToMachine.from_profile(profile.coords, pw, ph, offset)
    corners = [xf(p) for p in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]
    env = Envelope.from_profile(profile)
    for i, q in enumerate(corners):
        try:
            env.check_xy(q, f"dry-frame corner {i + 1}")
        except SoftLimitError as exc:
            raise SoftLimitError(f"{exc}: the dry frame (ink box + {margin:g} mm margin, offset {offset}) leaves the "
                                 "soft limits - refusing (never clamped); use a smaller --margin or move the job "
                                 "with --offset") from None

    up = hover = contact = None
    if backend.z_moves:
        if not has_z_axis(profile) or caps.z_float_window is None:  # pragma: no cover - validate() covers this
            raise SafetyLintError("Z machine without a z_float_window")
        up, down = pen_z(profile)
        win = caps.z_float_window
        contact = win.contact_z_mm
        hover = win.hover_z_mm if cfg.z_source == "hover" else up
        if depth(hover, profile) >= depth(contact, profile) or depth(hover, profile) >= depth(down, profile):
            raise SafetyLintError(f"hover Z {f3(hover)} is at or below the contact Z {f3(contact)} / pen_down Z "
                                  f"{f3(down)}: the pen would touch the paper - refusing")
        env.check_z(hover)
        env.check_z(up)

    xs, ys = [q[0] for q in corners], [q[1] for q in corners]
    wx, wy = max(xs) - min(xs), max(ys) - min(ys)
    if 2 * (wx + wy) < MIN_PERIMETER_MM:
        raise DryFrameError("the frame has zero size (a single point with no margin): nothing to trace")
    travel_feed = float(profile.motion.get("xy_travel_feed_mm_min", 4000))
    cap = travel_feed if cfg.max_feed_mm_min is None else min(travel_feed, float(cfg.max_feed_mm_min))
    feed, lap_s, capped = _solve_feed(wx, wy, duration, cap, profile)

    corner_txt = " -> ".join(f"({f3(a)}, {f3(b)})" for a, b in corners)
    lines = [f"; sciscribe DRY FRAME (hover trace) - {profile.display_name}"]
    if title:
        lines.append(f"; job: {title}")
    lines.append("; the pen stays UP / hovering the whole time: no pen-down command is issued")
    if backend.z_moves:
        lines.append(f"; hover Z{f3(hover)} (pen_up Z{f3(up)}, paper contact Z{f3(contact)}): Z never reaches the paper")
    else:
        lines.append("; servo pen: traced at pen-up; the pen-down command (M3) is never sent")
    lines += [
        "; NO HOMING: $H / G28 are never issued - the work origin must already be set by the operator",
        f"; CHECK THE PAPER POSITION: the carriage traces the job frame (ink box + {margin:g} mm) once, "
        f"about {lap_s:.1f} s",
        f"; frame page mm: x {x0:.2f}..{x1:.2f}  y {y0:.2f}..{y1:.2f}; machine corners {corner_txt}",
    ]
    lines += backend.header()
    lines += backend.pen_up()
    lines.append(backend.travel(*corners[0]))
    if backend.z_moves and hover != up:
        # pure Z move down to the hover height, spelled by the back-end (GrblZStepper / MarlinZ ``_z``); no XY here
        lines.append(backend._z(hover))
    lines.append(f"G1 X{f3(corners[1][0])} Y{f3(corners[1][1])} F{f3(feed)}")  # explicit F after the Z move
    for q in corners[2:] + corners[:1]:
        lines.append(f"G1 X{f3(q[0])} Y{f3(q[1])}")
    if backend.z_moves:
        lines += backend.pen_up()  # back to pen_up Z before any travel
    if return_home:
        lines.append(backend.travel(0.0, 0.0))
    lines.append("; end of dry frame (pen is up; nothing was drawn)")

    problems = lint_program(lines, profile, backend) + _check_output(lines, profile, backend, hover)
    if problems:
        raise SafetyLintError("unsafe dry frame generated:\n  " + "\n  ".join(problems[:20]))

    sim_profile = profile.with_overrides(pen_control={"pen_up_z_mm": hover}) if backend.z_moves else profile
    sim = simulate("\n".join(lines), sim_profile)
    stats = {
        "kind": "dry_frame",
        "backend": backend.name,
        "pen": "up / hovering (no pen-down command)",
        "hover_z_mm": hover,
        "pen_up_z_mm": up,
        "contact_z_mm": contact,
        "feed_mm_min": feed,
        "feed_cap_mm_min": cap,
        "target_seconds": round(duration, 2),
        "frame_seconds": round(lap_s, 2),
        "duration_capped": capped,
        "estimated_seconds": round(sim.est_seconds, 2),
        "simulated_pen_downs": sim.pen_downs,
        "perimeter_mm": round(2 * (wx + wy), 1),
        "margin_mm": margin,
        "frame_page_bbox": [round(v, 3) for v in (x0, y0, x1, y1)],
        "frame_machine_bbox": [round(v, 3) for v in (min(xs), min(ys), max(xs), max(ys))],
        "near_edge_corners": sum(env.near_edge(q) for q in corners),
        "lines": len(lines),
    }
    return GcodeProgram(lines, stats, [corners + corners[:1]])
