"""Offline G-code replay: parse -> moves -> statistics + SVG visualisation.

Works on *any* GRBL/Marlin pen-plotter file (not only ours): tracks G0/G1,
G90/G91, G20/G21, F, Z pen height (or M3/M5 servo state) and dwells.
The SVG shows pen-down writing as solid black lines and pen-up travel as red
dashed lines, in page orientation (machine -> page via the profile mapping),
with the soft-limit envelope and a stats panel.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

from ..config import MachineProfile
from .transform import PageToMachine

_WORD = re.compile(r"([A-Z])\s*([-+]?\d*\.?\d+)")


@dataclass
class Move:
    kind: str  # write | travel | z
    start: tuple[float, float, float]
    end: tuple[float, float, float]
    feed: float
    line: int

    @property
    def xy_len(self) -> float:
        return math.hypot(self.end[0] - self.start[0], self.end[1] - self.start[1])


@dataclass
class SimResult:
    moves: list[Move] = field(default_factory=list)
    write_mm: float = 0.0
    travel_mm: float = 0.0
    z_moves: int = 0
    pen_downs: int = 0
    dwell_s: float = 0.0
    est_seconds: float = 0.0  # acceleration-aware (GRBL-like planner)
    naive_seconds: float = 0.0  # length / feed only
    bbox: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    out_of_bounds: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def summary(self) -> dict:
        return {"write_mm": round(self.write_mm, 1), "travel_mm": round(self.travel_mm, 1), "pen_downs": self.pen_downs,
                "z_moves": self.z_moves, "est_seconds": round(self.est_seconds, 1),
                "naive_seconds": round(self.naive_seconds, 1),
                "bbox_machine": [round(v, 2) for v in self.bbox], "out_of_bounds": len(self.out_of_bounds),
                "warnings": len(self.warnings)}


def simulate(text: str, profile: MachineProfile | None = None, rapid_feed: float | None = None) -> SimResult:
    if profile is not None and profile.protocol == "ebb":
        from .ebb import simulate_ebb

        return simulate_ebb(text, profile)
    pen = profile.pen if profile else {}
    motion = profile.motion if profile else {}
    lim = profile.limits if profile else {}
    up_z = float(pen.get("pen_up_z_mm", 0.0))
    down_z = float(pen.get("pen_down_z_mm", 5.0))
    servo = pen.get("type") == "servo_pwm"
    rapid = float(rapid_feed or motion.get("xy_travel_feed_mm_min", 6000))
    res = SimResult()
    x = y = 0.0
    z = up_z
    absolute = True
    scale = 1.0
    feed = float(motion.get("xy_write_feed_mm_min", 1000))
    mode = 0
    servo_down = False
    xs, ys = [0.0], [0.0]

    def is_down(zz: float) -> bool:
        if servo:
            return servo_down
        mid = (up_z + down_z) / 2
        return zz > mid if down_z > up_z else zz < mid

    for n, raw in enumerate(text.splitlines(), 1):
        line = re.sub(r"\([^)]*\)", "", raw).split(";", 1)[0].strip().upper()
        if not line or line.startswith("$"):
            continue
        words = _WORD.findall(line)
        codes = [(k, float(v)) for k, v in words]
        g = [v for k, v in codes if k == "G"]
        m = [v for k, v in codes if k == "M"]
        for v in g:
            if v in (0, 1):
                mode = int(v)
            elif v == 90:
                absolute = True
            elif v == 91:
                absolute = False
            elif v == 20:
                scale = 25.4
            elif v == 21:
                scale = 1.0
            elif v == 4:
                p = next((val for k, val in codes if k == "P"), 0.0)
                res.dwell_s += p / 1000.0 if (profile and profile.protocol.startswith("marlin")) else p
            elif v == 28:
                res.warnings.append(f"line {n}: G28 homing")
        for v in m:
            if v in (3, 4):
                servo_down = True
            elif v == 5:
                servo_down = False
        vals = dict(codes)
        if "F" in vals:
            feed = vals["F"] * scale
        if not any(k in vals for k in "XYZ") or any(v == 4 for v in g):
            continue
        nx = (vals["X"] * scale if absolute else x + vals["X"] * scale) if "X" in vals else x
        ny = (vals["Y"] * scale if absolute else y + vals["Y"] * scale) if "Y" in vals else y
        nz = (vals["Z"] * scale if absolute else z + vals["Z"] * scale) if "Z" in vals else z
        if "Z" in vals and ("X" in vals or "Y" in vals):
            res.warnings.append(f"line {n}: diagonal XY+Z move")
        if nz != z:
            res.z_moves += 1
            if is_down(nz) and not is_down(z):
                res.pen_downs += 1
            res.est_seconds += abs(nz - z) / (max(feed, 1.0) / 60.0) if mode == 1 else 0.05
            res.moves.append(Move("z", (x, y, z), (x, y, nz), feed, n))
            z = nz
        if nx != x or ny != y:
            down = is_down(z)
            kind = "write" if (down and mode == 1) else ("travel" if not down else "write")
            mv = Move(kind, (x, y, z), (nx, ny, z), feed if mode == 1 else rapid, n)
            if down and mode == 0:
                res.warnings.append(f"line {n}: rapid G0 move with the pen down")
            res.moves.append(mv)
            L = mv.xy_len
            if kind == "write":
                res.write_mm += L
            else:
                res.travel_mm += L
            res.est_seconds += L / (max(mv.feed, 1.0) / 60.0)
            x, y = nx, ny
            xs.append(x)
            ys.append(y)
        if lim and "safe_soft_limit_x_mm" in lim:
            if not (-1e-6 <= x <= lim["safe_soft_limit_x_mm"] + 1e-6 and -1e-6 <= y <= lim["safe_soft_limit_y_mm"] + 1e-6):
                res.out_of_bounds.append(f"line {n}: ({x:.3f}, {y:.3f})")
    if servo_down or (not servo and is_down(z)):
        res.warnings.append("program ends with the pen DOWN")
    res.est_seconds += res.dwell_s
    res.naive_seconds = res.est_seconds
    res.est_seconds = planned_time(res, profile) + res.dwell_s
    res.bbox = (min(xs), min(ys), max(xs), max(ys))
    return res


def planned_time(res: SimResult, profile: MachineProfile | None) -> float:
    """Acceleration-aware time: pen-down runs are planned as polylines, everything else stops."""
    from .timing import MotionLimits, polyline_time, straight_time

    lim = MotionLimits.from_profile(profile)
    total = 0.0
    run: list = []
    run_feed = 0.0
    feeds: list = []  # per-segment feed of the run (differs only after path post-processing slow-downs)

    def flush():
        nonlocal total, run, feeds
        if len(run) >= 2:
            mixed = any(f != run_feed for f in feeds)
            total += polyline_time(run, run_feed / 60.0, lim, [f / 60.0 for f in feeds] if mixed else None)
        run, feeds = [], []

    for mv in res.moves:
        if mv.kind == "write":
            if not run:
                run = [(mv.start[0], mv.start[1])]
                run_feed = mv.feed
            run.append((mv.end[0], mv.end[1]))
            feeds.append(mv.feed)
            continue
        flush()
        if mv.kind == "travel":
            total += straight_time(mv.xy_len, mv.feed / 60.0, lim.accel_xy, lim.max_rate_xy)
        elif mv.kind == "z":
            total += straight_time(abs(mv.end[2] - mv.start[2]), mv.feed / 60.0, lim.accel_z, lim.max_rate_z)
    flush()
    return total


def render_sim_svg(res: SimResult, profile: MachineProfile, page_w: float = 210.0, page_h: float = 297.0,
                   title: str = "sciscribe G-code replay") -> str:
    xf = PageToMachine.from_profile(profile.coords, page_w, page_h)
    lim = profile.limits
    pad, panel = 10.0, 30.0
    W, H = page_w + 2 * pad, page_h + 2 * pad + panel

    def P(mx, my):
        px, py = xf.inverse((mx, my))
        return px + pad, py + pad + panel

    out = [f"<svg xmlns='http://www.w3.org/2000/svg' width='{W:.1f}mm' height='{H:.1f}mm' viewBox='0 0 {W:.1f} {H:.1f}'>",
           f"<rect width='{W:.1f}' height='{H:.1f}' fill='#ffffff'/>",
           f"<rect x='{pad}' y='{pad + panel}' width='{page_w}' height='{page_h}' fill='#fcfcfa' stroke='#bbb' stroke-width='0.3'/>"]
    if "safe_soft_limit_x_mm" in lim:
        corners = [P(0, 0), P(lim["safe_soft_limit_x_mm"], 0), P(lim["safe_soft_limit_x_mm"], lim["safe_soft_limit_y_mm"]),
                   P(0, lim["safe_soft_limit_y_mm"])]
        out.append("<polygon fill='none' stroke='#2a8' stroke-width='0.35' stroke-dasharray='3 1.5' points='"
                   + " ".join(f"{a:.2f},{b:.2f}" for a, b in corners) + "'/>")
    ox, oy = P(0, 0)
    out.append(f"<circle cx='{ox:.2f}' cy='{oy:.2f}' r='1.6' fill='none' stroke='#26c' stroke-width='0.4'/>")
    out.append(f"<text x='{ox + 2.2:.2f}' y='{oy - 1.5:.2f}' font-size='3' fill='#26c' font-family='sans-serif'>origin</text>")
    travel, write = [], []
    for mv in res.moves:
        if mv.kind == "z":
            continue
        a, b = P(mv.start[0], mv.start[1]), P(mv.end[0], mv.end[1])
        seg = f"M{a[0]:.2f} {a[1]:.2f}L{b[0]:.2f} {b[1]:.2f}"
        (write if mv.kind == "write" else travel).append(seg)
    out.append("<path fill='none' stroke='#d22' stroke-width='0.18' stroke-dasharray='1.2 0.8' opacity='0.75' d='"
               + "".join(travel) + "'/>")
    out.append("<path fill='none' stroke='#111' stroke-width='0.28' stroke-linecap='round' stroke-linejoin='round' d='"
               + "".join(write) + "'/>")
    s = res.summary()
    mins, secs = divmod(int(round(res.est_seconds)), 60)
    lines = [title + f" - {profile.display_name}",
             f"pen-down writing {s['write_mm']} mm (black) | pen-up travel {s['travel_mm']} mm (red dashed) | "
             f"pen lifts {s['pen_downs']} | est. {mins} min {secs:02d} s",
             f"machine bbox X {s['bbox_machine'][0]}..{s['bbox_machine'][2]} Y {s['bbox_machine'][1]}..{s['bbox_machine'][3]} mm"
             f" | soft-limit violations {s['out_of_bounds']} | warnings {s['warnings']}"]
    for i, t in enumerate(lines):
        t = t.replace("&", "&amp;").replace("<", "&lt;")
        out.append(f"<text x='{pad}' y='{pad + 5 + i * 6}' font-size='{4.2 if i == 0 else 3.3}' "
                   f"font-family='sans-serif' fill='#222'>{t}</text>")
    out.append("</svg>")
    return "\n".join(out) + "\n"
