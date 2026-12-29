"""EiBotBoard (EBB) back-end: AxiDraw-class pen plotters, *not* G-code.

The EBB speaks a tiny ASCII command set (firmware v2.x/v3.x, legacy reply mode)::

    EM,1,1            enable both motors, 1/16 microstepping (also zeroes the step counters)
    SC,4,<n> / SC,5,<n>   servo position for pen UP / pen DOWN (units of 83.3 ns) - RAM only
    SP,1,<ms>         pen UP,   then wait <ms> before the next command
    SP,0,<ms>         pen DOWN, then wait <ms>
    SM,<ms>,<s1>,<s2> straight constant-velocity move: motor 1 / motor 2 relative steps
    V / QS / QP / QG  read-only queries

Every command is answered by ``OK`` (``\\r\\n``); errors start with ``!``
(e.g. ``!8 Err: Unknown command``).

Geometry: current AxiDraw models are mixed-axis (CoreXY / H-bot).  With
machine deltas ``dx, dy`` in steps, ``motor1 = dx + dy`` and
``motor2 = dx - dy`` (``kinematics: "corexy"``; ``"cartesian"`` sends X/Y
straight to motor 1/2).  The default resolution 2032 steps/inch (80 steps/mm
at 1/16 microstepping) and the CoreXY sign convention follow pyaxidraw and
are **not verified on hardware by this project** - every value is a profile
key so it can be corrected without code changes.

The geometry pipeline (page->machine, simplify, ordering, merge, per-point
soft-limit pre-flight) is shared with the G-code compiler.  Output files use
``;`` comment lines (stripped by :class:`sciscribe.ebb_serial.EBBStreamer`).

Motion profile: ``SM`` is a constant-velocity move, so by default every
polyline segment is one SM at the profile feed.  With ``ebb.accel_mm_s2``
(pen down) / ``ebb.travel_accel_mm_s2`` (pen up) set, segments follow a
trapezoidal velocity profile instead: a look-ahead planner starts and ends
every pen-down path at rest, limits corner speeds with a junction-deviation
rule (``ebb.junction_deviation_mm``) and slices the acceleration / deceleration
ramps into SM pieces of at most ``ebb.accel_time_slice_ms`` (the cruise part
stays one SM).  Targets are absolute rounded step positions, so the total
step count is identical to the constant-velocity program.  Missing keys or 0
keep the constant-velocity output byte for byte.

Safety: only a whitelist of commands is ever written (no ``BL`` bootloader,
``RB``/``R`` reboot, ``ST`` flash nickname, ``CU`` limit-check changes,
``SC,0..3`` pin remaps, ``HM`` homing, ``SE`` engraver ...); every SM is
checked against the firmware's 25 kHz step-rate limit; the job starts and
ends with the pen up.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass

from ..config import MachineProfile
from ..geometry import dist
from ..ir import INK, PageIR

MAX_STEP_RATE = 25000.0  # steps / s per motor (EBB firmware limit)
MIN_STEP_RATE = 1.31  # steps / s - conservative floor from EBB 2.x firmware
MAX_SM_MS = 16_777_215  # conservative (EBB 2.x 24-bit); v3 allows 32-bit
MAX_SP_MS = 65_535
DEFAULT_STEPS_PER_MM = 2032.0 / 25.4  # 80 steps/mm at 1/16 microstep

_ALLOWED = re.compile(
    r"^(EM,[0-5](,[0-5])?"
    r"|SP,[01](,\d{1,5})?"
    r"|SC,(4|5|10|11|12),\d{1,5}"
    r"|SM,\d+,-?\d+(,-?\d+)?"
    r"|V|QS|QP|QG|QB|QE|QM)$"
)


class EBBSafetyError(ValueError):
    """A generated / supplied EBB program breaks a hard safety rule."""


def ebb_params(profile: MachineProfile) -> dict:
    """Resolved EBB parameters (all overridable from the profile's ``ebb`` section)."""
    e = profile.section("ebb")
    pen = profile.pen
    return {
        "steps_per_mm": float(e.get("steps_per_mm", DEFAULT_STEPS_PER_MM)),
        "kinematics": e.get("kinematics", "corexy"),
        "microstep_mode": int(e.get("microstep_mode", 1)),
        "pen_up_delay_ms": int(pen.get("pen_up_delay_ms", 200)),
        "pen_down_delay_ms": int(pen.get("pen_down_delay_ms", 200)),
        "servo_up": pen.get("servo_up_position"),
        "servo_down": pen.get("servo_down_position"),
        "servo_rate": pen.get("servo_rate"),
        # trapezoidal velocity profile (0 / missing = constant-velocity SM moves)
        "accel_mm_s2": float(e.get("accel_mm_s2", 0.0) or 0.0),
        "travel_accel_mm_s2": float(e.get("travel_accel_mm_s2", e.get("accel_mm_s2", 0.0)) or 0.0),
        "junction_deviation_mm": float(e.get("junction_deviation_mm", 0.02)),
        "accel_time_slice_ms": float(e.get("accel_time_slice_ms", 25.0)),
    }


def motor_steps(dx: int, dy: int, kinematics: str) -> tuple[int, int]:
    if kinematics == "corexy":
        return dx + dy, dx - dy
    if kinematics == "cartesian":
        return dx, dy
    raise EBBSafetyError(f"unknown EBB kinematics {kinematics!r}")


def xy_from_motor(m1: int, m2: int, kinematics: str) -> tuple[float, float]:
    if kinematics == "corexy":
        return (m1 + m2) / 2.0, (m1 - m2) / 2.0
    return float(m1), float(m2)


def sm_duration_ms(s1: int, s2: int, length_mm: float, speed_mm_s: float) -> int:
    """Duration for one SM: requested speed, but never faster than 25 kHz per motor."""
    want = 1000.0 * length_mm / max(speed_mm_s, 1e-6)
    fastest = 1000.0 * max(abs(s1), abs(s2)) / MAX_STEP_RATE
    return max(1, int(math.ceil(max(want, fastest))))


def trapezoid_profile(length: float, v_start: float, v_end: float, v_max: float,
                      accel: float) -> tuple[float, float, float, float]:
    """(accel distance, cruise distance, decel distance, peak speed) for one segment.

    Short segments degrade to a triangle (no cruise, peak below ``v_max``);
    ``v_start`` / ``v_end`` must already be reachable (the planner guarantees it)."""
    if length <= 0:
        return 0.0, 0.0, 0.0, max(v_start, v_end)
    vp = min(v_max, math.sqrt(max(0.0, (2.0 * accel * length + v_start ** 2 + v_end ** 2) / 2.0)))
    vp = max(vp, v_start, v_end)
    da = max(0.0, (vp * vp - v_start * v_start) / (2.0 * accel))
    dd = max(0.0, (vp * vp - v_end * v_end) / (2.0 * accel))
    if da + dd > length:  # rounding guard: give the excess back to the cruise-less triangle
        k = length / (da + dd)
        da, dd = da * k, dd * k
    return da, length - da - dd, dd, vp


def junction_speed(u_in: tuple[float, float], u_out: tuple[float, float], accel: float,
                   deviation: float, v_max: float) -> float:
    """Highest speed through the corner between unit directions ``u_in`` -> ``u_out``
    (junction-deviation rule, as in Grbl): straight on = ``v_max``, reversal = 0."""
    cos_t = -(u_in[0] * u_out[0] + u_in[1] * u_out[1])  # angle between the reversed in-direction and out
    if cos_t <= -0.999999:
        return v_max
    if cos_t >= 0.999999 or deviation <= 0:
        return 0.0
    sin_half = math.sqrt(max(0.0, 0.5 * (1.0 - cos_t)))
    return min(v_max, math.sqrt(accel * deviation * sin_half / (1.0 - sin_half)))


def plan_speeds(points, v_max: float, accel: float, deviation: float, caps=None) -> list[float]:
    """Speeds at every point of a pen-down polyline: start and end at rest, corners
    limited by :func:`junction_speed`, every change reachable with ``accel``
    (forward and backward passes).  ``caps`` (optional): per-segment top speed
    (path post-processing slow-downs); a vertex is capped by its slower segment."""
    n = len(points)
    if n < 2:
        return [0.0] * n
    seg = [dist(points[i], points[i + 1]) for i in range(n - 1)]
    dirs = [((points[i + 1][0] - points[i][0]) / L, (points[i + 1][1] - points[i][1]) / L) if L > 0 else None
            for i, L in enumerate(seg)]
    v = [0.0] * n
    for i in range(1, n - 1):
        a, b = dirs[i - 1], dirs[i]
        vm = v_max if caps is None else min(caps[i - 1], caps[i])
        v[i] = vm if (a is None or b is None) else junction_speed(a, b, accel, deviation, vm)
    for i in range(1, n):  # forward: cannot accelerate faster than accel
        v[i] = min(v[i], math.sqrt(v[i - 1] ** 2 + 2.0 * accel * seg[i - 1]))
    for i in range(n - 2, -1, -1):  # backward: must be able to brake in time
        v[i] = min(v[i], math.sqrt(v[i + 1] ** 2 + 2.0 * accel * seg[i]))
    v[0] = v[-1] = 0.0
    return v


def lint_ebb(lines: list[str]) -> list[str]:
    """Return a list of violations (empty == safe)."""
    problems: list[str] = []
    pen_up = None
    for n, raw in enumerate(lines, 1):
        line = raw.split(";", 1)[0].strip().upper()
        if not line:
            continue
        if not _ALLOWED.match(line):
            problems.append(f"line {n}: command not on the EBB whitelist: {line}")
            continue
        parts = line.split(",")
        if parts[0] == "SP":
            pen_up = parts[1] == "1"
            if len(parts) > 2 and int(parts[2]) > MAX_SP_MS:
                problems.append(f"line {n}: SP delay above {MAX_SP_MS} ms")
        elif parts[0] == "SC" and int(parts[2]) > 65535:
            problems.append(f"line {n}: SC value above 65535")
        elif parts[0] == "SM":
            ms = int(parts[1])
            steps = [int(v) for v in parts[2:4]]
            if ms < 1 or ms > MAX_SM_MS:
                problems.append(f"line {n}: SM duration {ms} ms out of range")
                continue
            for s in steps:
                rate = abs(s) * 1000.0 / ms
                if rate > MAX_STEP_RATE + 1e-9:
                    problems.append(f"line {n}: step rate {rate:.0f}/s above {MAX_STEP_RATE:.0f}")
                if s and rate < MIN_STEP_RATE:
                    problems.append(f"line {n}: step rate {rate:.3f}/s below {MIN_STEP_RATE}")
            if pen_up is None:
                problems.append(f"line {n}: motion before the pen state was set")
    if pen_up is False:
        problems.append("program ends with the pen DOWN")
    return problems


@dataclass
class _Emitter:
    spm: float
    kin: str
    lines: list
    pos_steps: tuple = (0, 0)  # machine X/Y in (integer) steps

    def _emit(self, s1: int, s2: int, ms: int) -> int:
        """Write one move as SM line(s); returns the emitted duration in ms.

        Split into equal chunks when longer than the 24-bit duration limit, or
        when a motor would otherwise step slower than the firmware minimum
        (a 1-step drift on a long nearly-diagonal move)."""
        chunks = max(1, math.ceil(ms / MAX_SM_MS))
        moving = [abs(v) for v in (s1, s2) if v]
        if moving and min(moving) * 1000.0 / ms < MIN_STEP_RATE:
            chunks = max(chunks, math.ceil(ms * MIN_STEP_RATE / 1000.0 / 0.995))
        done1 = done2 = 0
        per = max(1, math.ceil(ms / chunks))
        for k in range(1, chunks + 1):
            c1, c2 = round(s1 * k / chunks) - done1, round(s2 * k / chunks) - done2
            done1 += c1
            done2 += c2
            self.lines.append(f"SM,{per},{c1},{c2}")
        return per * chunks

    def move_to(self, x_mm: float, y_mm: float, speed_mm_s: float) -> float:
        tx, ty = int(round(x_mm * self.spm)), int(round(y_mm * self.spm))
        dx, dy = tx - self.pos_steps[0], ty - self.pos_steps[1]
        if dx == 0 and dy == 0:
            return 0.0
        length = math.hypot(dx, dy) / self.spm
        s1, s2 = motor_steps(dx, dy, self.kin)
        ms = sm_duration_ms(s1, s2, length, speed_mm_s)
        self._emit(s1, s2, ms)
        self.pos_steps = (tx, ty)
        return ms / 1000.0

    def _timed(self, x_mm: float, y_mm: float, ms_wanted: float) -> int:
        """One SM to an absolute target taking ``ms_wanted`` (never faster than 25 kHz)."""
        tx, ty = int(round(x_mm * self.spm)), int(round(y_mm * self.spm))
        dx, dy = tx - self.pos_steps[0], ty - self.pos_steps[1]
        if dx == 0 and dy == 0:
            return 0
        s1, s2 = motor_steps(dx, dy, self.kin)
        ms = max(1, int(round(ms_wanted)), int(math.ceil(1000.0 * max(abs(s1), abs(s2)) / MAX_STEP_RATE)))
        self.pos_steps = (tx, ty)
        return self._emit(s1, s2, ms)

    def segment(self, a, b, v_start: float, v_end: float, v_max: float, accel: float, slice_ms: float) -> float:
        """Trapezoidal move a -> b (mm); ramps sliced into <= ``slice_ms`` SM pieces. Returns seconds."""
        L = dist(a, b)
        if L <= 0:
            return 0.0
        da, dc, dd, vp = trapezoid_profile(L, v_start, v_end, v_max, accel)
        ta = (vp - v_start) / accel if da > 0 else 0.0
        td = (vp - v_end) / accel if dd > 0 else 0.0
        tc = dc / vp if dc > 0 and vp > 0 else 0.0
        dt = max(1.0, slice_ms) / 1000.0
        pieces: list[tuple[float, float]] = []  # (distance from a at the end of the piece, seconds)
        if ta + tc + td <= dt:
            pieces.append((L, ta + tc + td))
        else:
            if ta > 0:
                n = max(1, math.ceil(ta / dt - 1e-9))
                for k in range(1, n + 1):
                    t = ta * k / n
                    pieces.append((v_start * t + 0.5 * accel * t * t, ta / n))
            if tc > 0:
                pieces.append((da + dc, tc))
            if td > 0:
                n = max(1, math.ceil(td / dt - 1e-9))
                for k in range(1, n + 1):
                    t = td * k / n
                    pieces.append((da + dc + vp * t - 0.5 * accel * t * t, td / n))
        ms = 0
        ux, uy = (b[0] - a[0]) / L, (b[1] - a[1]) / L
        for k, (s_end, secs) in enumerate(pieces):
            if k == len(pieces) - 1:
                s_end = L  # land exactly on the vertex
            ms += self._timed(a[0] + ux * s_end, a[1] + uy * s_end, 1000.0 * secs)
        return ms / 1000.0

    def path(self, points, v_max: float, accel: float, deviation: float, slice_ms: float, caps=None) -> float:
        """A whole polyline from rest to rest with look-ahead corner speeds. Returns seconds.
        ``caps``: optional per-segment top speeds (see :func:`plan_speeds`)."""
        v = plan_speeds(points, v_max, accel, deviation, caps)
        secs = 0.0
        for i in range(len(points) - 1):
            vm = v_max if caps is None else caps[i]
            secs += self.segment(points[i], points[i + 1], v[i], v[i + 1], vm, accel, slice_ms)
        return secs


def compile_page_ebb(page: PageIR, profile: MachineProfile, options=None):
    """PageIR -> EBB command program (a :class:`~sciscribe.gcode.compiler.GcodeProgram`)."""
    from .compiler import CompileOptions, Envelope, GcodeProgram
    from .optimize import Path, merge_near, order_paths, simplify_paths, travel_length
    from .postprocess import postprocess_for
    from .transform import PageToMachine

    opt = options or CompileOptions()
    motion = profile.motion
    prm = ebb_params(profile)
    if prm["steps_per_mm"] <= 0:
        raise EBBSafetyError("steps_per_mm must be positive")
    tol = opt.simplify_tol if opt.simplify_tol is not None else float(motion.get("path_simplify_tolerance_mm", 0.08))
    gap = opt.merge_gap if opt.merge_gap is not None else float(motion.get("near_path_merge_mm", 0.3))
    write_v = float(motion.get("xy_write_feed_mm_min", 1500)) / 60.0
    travel_v = float(motion.get("xy_travel_feed_mm_min", 4000)) / 60.0
    xf = PageToMachine.from_profile(profile.coords, page.width, page.height, opt.offset)
    env = Envelope.from_profile(profile)

    raw = []
    for s in page.strokes:
        if s.kind != INK or not s.points:
            continue
        grp = page.glyphs[s.glyph].line if 0 <= s.glyph < len(page.glyphs) else -1
        raw.append(Path([xf(p) for p in s.points], grp))
    points_in = sum(len(p.points) for p in raw)
    paths = simplify_paths(raw, tol)
    naive_travel = travel_length(paths)
    lift_mm = (prm["pen_up_delay_ms"] + prm["pen_down_delay_ms"]) / 1000.0 * travel_v  # group-2opt only
    paths = order_paths(paths, (0.0, 0.0), opt.allow_reverse, opt.order,
                        end=(0.0, 0.0) if opt.return_home else None, merge_gap=gap, lift_cost_mm=lift_mm)
    paths = merge_near(paths, gap)
    ppr = postprocess_for(paths, profile, opt.postprocess)  # GEO-010, None when disabled (default)
    if ppr is not None:
        paths = ppr.paths
    for i, p in enumerate(paths):  # soft limits after post-processing
        for q in p.points:
            env.check_xy(q, f"path {i} point")

    lines: list[str] = []
    if opt.include_comments:
        lines.append(f"; sciscribe EBB program - {profile.display_name}")
        if opt.title:
            lines.append(f"; job: {opt.title}")
        lines.append(f"; page {page.number}: {page.width:g}x{page.height:g} mm, origin={xf.origin}, "
                     f"kinematics={prm['kinematics']}, {prm['steps_per_mm']:.4f} steps/mm")
        lines.append("; park the carriage at the paper origin with the pen UP before running (EM zeroes the counters)")
        if ppr is not None:
            lines.append(f"; path post-processing: {ppr.counts['passes']}")
    lines.append(f"EM,{prm['microstep_mode']},{prm['microstep_mode']}")
    if prm["servo_up"] is not None:
        lines.append(f"SC,4,{int(prm['servo_up'])}")
    if prm["servo_down"] is not None:
        lines.append(f"SC,5,{int(prm['servo_down'])}")
    if prm["servo_rate"] is not None:
        lines.append(f"SC,10,{int(prm['servo_rate'])}")
    up = f"SP,1,{prm['pen_up_delay_ms']}"
    down = f"SP,0,{prm['pen_down_delay_ms']}"
    lines.append(up)
    em = _Emitter(prm["steps_per_mm"], prm["kinematics"], lines)
    acc_w, acc_t = prm["accel_mm_s2"], prm["travel_accel_mm_s2"]
    dev, slice_ms = prm["junction_deviation_mm"], prm["accel_time_slice_ms"]

    def travel(target) -> float:
        if acc_t > 0:  # from the current (rounded) position, at rest at both ends
            here = (em.pos_steps[0] / em.spm, em.pos_steps[1] / em.spm)
            return em.segment(here, target, 0.0, 0.0, travel_v, acc_t, slice_ms)
        return em.move_to(target[0], target[1], travel_v)

    pos = (0.0, 0.0)
    write_len = travel_len = 0.0
    secs = prm["pen_up_delay_ms"] / 1000.0
    pen_downs = 0
    for k, p in enumerate(paths):
        travel_len += dist(pos, p.start)
        secs += travel(p.start)
        lines.append(down)
        secs += prm["pen_down_delay_ms"] / 1000.0
        pen_downs += 1
        caps = [write_v * f for f in ppr.factors[k]] if ppr is not None else None  # per-segment speed
        if acc_w > 0:
            secs += em.path(p.points, write_v, acc_w, dev, slice_ms, caps)
            write_len += sum(dist(a, b) for a, b in zip(p.points, p.points[1:]))
        else:
            prev = p.start
            for j, q in enumerate(p.points[1:]):
                secs += em.move_to(q[0], q[1], caps[j] if caps is not None else write_v)
                write_len += dist(prev, q)
                prev = q
        lines.append(up)
        secs += prm["pen_up_delay_ms"] / 1000.0
        pos = p.end
    if opt.return_home:
        travel_len += dist(pos, (0.0, 0.0))
        secs += travel((0.0, 0.0))
    if opt.include_comments:
        lines.append("; end of job (pen is up, motors stay enabled)")

    problems = lint_ebb(lines)
    if problems:
        raise EBBSafetyError("unsafe EBB program generated:\n  " + "\n  ".join(problems[:20]))
    stats = {
        "paths": len(paths),
        "pen_downs": pen_downs,
        "points_in": points_in,
        "points_out": sum(len(p.points) for p in paths),
        "write_mm": round(write_len, 1),
        "travel_mm": round(travel_len, 1),
        "travel_mm_unordered": round(naive_travel, 1),
        "estimated_seconds": round(secs, 1),
        "near_edge_points": 0,
        "lines": len(lines),
        "backend": "ebb_" + prm["kinematics"],
    }
    if acc_w > 0 or acc_t > 0:
        stats["motion_profile"] = (f"trapezoid: write {acc_w:g} / travel {acc_t:g} mm/s^2, "
                                   f"junction {dev:g} mm, slice {slice_ms:g} ms")
    if ppr is not None:
        stats["postprocess"] = ppr.counts
    return GcodeProgram(lines, stats, [p.points for p in paths])


def simulate_ebb(text: str, profile: MachineProfile):
    """Replay an EBB program: returns a :class:`~sciscribe.gcode.simulator.SimResult` (same SVG renderer)."""
    from .simulator import Move, SimResult

    prm = ebb_params(profile)
    spm, kin = prm["steps_per_mm"], prm["kinematics"]
    lim = profile.limits
    res = SimResult()
    m1 = m2 = 0
    down = False
    x = y = 0.0
    xs, ys = [0.0], [0.0]
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.split(";", 1)[0].strip().upper()
        if not line:
            continue
        if not _ALLOWED.match(line):
            res.warnings.append(f"line {n}: non-whitelisted command {line}")
            continue
        parts = line.split(",")
        cmd = parts[0]
        if cmd == "EM":
            m1 = m2 = 0
            x = y = 0.0
        elif cmd == "SP":
            new_down = parts[1] == "0"
            if new_down and not down:
                res.pen_downs += 1
            if new_down != down:
                res.z_moves += 1
            down = new_down
            res.dwell_s += (int(parts[2]) if len(parts) > 2 else 0) / 1000.0
        elif cmd == "SM":
            ms = int(parts[1])
            s1 = int(parts[2])
            s2 = int(parts[3]) if len(parts) > 3 else 0
            for s in (s1, s2):
                if abs(s) * 1000.0 / ms > MAX_STEP_RATE + 1e-9:
                    res.warnings.append(f"line {n}: step rate above {MAX_STEP_RATE:.0f}/s")
            m1 += s1
            m2 += s2
            sx, sy = xy_from_motor(m1, m2, kin)
            nx, ny = sx / spm, sy / spm
            L = math.hypot(nx - x, ny - y)
            feed = 60.0 * L / (ms / 1000.0) if ms else 0.0
            mv = Move("write" if down else "travel", (x, y, 0.0), (nx, ny, 0.0), feed, n)
            res.moves.append(mv)
            if down:
                res.write_mm += L
            else:
                res.travel_mm += L
            res.est_seconds += ms / 1000.0
            x, y = nx, ny
            xs.append(x)
            ys.append(y)
            if "safe_soft_limit_x_mm" in lim and not (
                    -1e-6 <= x <= lim["safe_soft_limit_x_mm"] + 1e-6 and -1e-6 <= y <= lim["safe_soft_limit_y_mm"] + 1e-6):
                res.out_of_bounds.append(f"line {n}: ({x:.3f}, {y:.3f})")
    if down:
        res.warnings.append("program ends with the pen DOWN")
    res.est_seconds += res.dwell_s
    res.naive_seconds = res.est_seconds
    res.bbox = (min(xs), min(ys), max(xs), max(ys))
    return res
