"""VectorIR -> G-code.

Pipeline (strictly decoupled stages)::

    PageIR ink strokes
      -> page->machine transform (swap/origin/invert, never compensating $3)
      -> Douglas-Peucker simplification (profile tolerance, default 0.08 mm)
      -> pen-up travel ordering (+ optional stroke reversal)
      -> near-path merging (default 0.3 mm, pen stays down)
      -> optional geometric post-processing (gcode.postprocess, default off)
      -> PRE-FLIGHT soft-limit check (any point outside -> SoftLimitError)
      -> pen-lift strategy + protocol back-end formatting
      -> safety lint (no $H when forbidden, no M3/M5 on Z machines, no XY+Z
         diagonal plunge, explicit F after every Z move, no EEPROM writes)
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

from ..config import MachineProfile
from ..geometry import Point, dist
from ..ir import INK, PageIR
from .backends import Backend, backend_for, f3
from .optimize import Path, merge_near, order_paths, simplify_paths, travel_length
from .postprocess import PostProcessConfig, postprocess_for
from .transform import PageToMachine


class SoftLimitError(ValueError):
    """Raised when any mapped point leaves the machine's safe envelope."""


class SafetyLintError(ValueError):
    """Raised when generated G-code violates a hard safety rule."""


@dataclass
class CompileOptions:
    simplify_tol: float | None = None  # mm, default from profile
    merge_gap: float | None = None  # mm, default from profile
    order: str = "group-greedy"
    allow_reverse: bool = True
    offset: tuple[float, float] = (0.0, 0.0)
    return_home: bool = True
    include_comments: bool = True
    title: str = ""
    postprocess: PostProcessConfig | None = None  # None = the profile's path_postprocess section (absent = off)


@dataclass
class GcodeProgram:
    lines: list[str]
    stats: dict = field(default_factory=dict)
    machine_paths: list[list[Point]] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n".join(self.lines) + "\n"


@dataclass
class Envelope:
    x_max: float
    y_max: float
    z_min: float | None = None
    z_max: float | None = None
    x_min: float = 0.0
    y_min: float = 0.0
    guard: float = 0.0
    eps: float = 1e-6

    @staticmethod
    def from_profile(profile: MachineProfile) -> "Envelope":
        lim = profile.limits
        if "safe_soft_limit_x_mm" not in lim or "safe_soft_limit_y_mm" not in lim:
            raise SoftLimitError(f"profile {profile.key!r} has no safe_soft_limit_x/y_mm - refusing to compile")
        return Envelope(float(lim["safe_soft_limit_x_mm"]), float(lim["safe_soft_limit_y_mm"]),
                        lim.get("safe_soft_limit_z_min_mm"), lim.get("safe_soft_limit_z_max_mm"),
                        guard=float(lim.get("margin_guard_mm", 0.0)))

    def check_xy(self, p: Point, what: str = "point") -> None:
        x, y = p
        if not (math.isfinite(x) and math.isfinite(y)):
            raise SoftLimitError(f"{what} is not finite: {p}")
        if x < self.x_min - self.eps or x > self.x_max + self.eps or y < self.y_min - self.eps or y > self.y_max + self.eps:
            raise SoftLimitError(
                f"{what} ({x:.3f}, {y:.3f}) outside soft limits X[{self.x_min}, {self.x_max}] Y[{self.y_min}, {self.y_max}]")

    def check_z(self, z: float) -> None:
        if self.z_min is not None and z < float(self.z_min) - self.eps:
            raise SoftLimitError(f"Z {z} below soft limit {self.z_min}")
        if self.z_max is not None and z > float(self.z_max) + self.eps:
            raise SoftLimitError(f"Z {z} above soft limit {self.z_max}")

    def near_edge(self, p: Point) -> bool:
        x, y = p
        g = self.guard
        return g > 0 and (x < self.x_min + g or y < self.y_min + g or x > self.x_max - g or y > self.y_max - g)


_Z_RE = re.compile(r"\bZ-?\d")
_XY_RE = re.compile(r"\b[XY]-?\d")
_F_RE = re.compile(r"\bF\d")


def lint_program(lines: list[str], profile: MachineProfile, backend: Backend) -> list[str]:
    """Return a list of violations (empty == safe)."""
    problems: list[str] = []
    pen = profile.pen
    forbid_servo = bool(pen.get("forbid_servo_commands")) or backend.z_moves
    explicit_f = bool(profile.motion.get("explicit_modal_feed_after_z", True))
    after_z = False
    for n, raw in enumerate(lines, 1):
        line = raw.split(";", 1)[0].strip()
        if not line:
            continue
        up = line.upper()
        if up.startswith("$"):
            if up.startswith("$H") and profile.forbid_homing:
                problems.append(f"line {n}: homing command forbidden by profile: {line}")
            elif re.match(r"^\$\d+\s*=", up) or up.startswith("$RST") or up.startswith("$N"):
                problems.append(f"line {n}: EEPROM/settings write is forbidden: {line}")
            else:
                problems.append(f"line {n}: system '$' command in a job file: {line}")
        if profile.forbid_homing and re.match(r"^G28(\D|$)", up):
            problems.append(f"line {n}: G28 homing forbidden by profile")
        if forbid_servo and re.search(r"\bM0?[345]\b", up):
            problems.append(f"line {n}: spindle/servo command on a Z-lift machine: {line}")
        has_z = bool(_Z_RE.search(up))
        has_xy = bool(_XY_RE.search(up))
        if has_z and has_xy and pen.get("forbid_diagonal_plunge", True):
            problems.append(f"line {n}: diagonal XY+Z move: {line}")
        if has_z:
            after_z = True
            continue
        if has_xy and re.match(r"^G0?1(\D|$)", up):
            if after_z and explicit_f and not _F_RE.search(up):
                problems.append(f"line {n}: first XY write after Z move lacks explicit F: {line}")
            after_z = False
    return problems


def _lift_cost_mm(profile: MachineProfile, backend: Backend, travel_feed: float) -> float:
    """Pen-up travel (mm) that takes as long as one pen drop + lift on this
    machine: the price ``group-2opt`` puts on breaking a near-path merge."""
    from .simulator import simulate

    secs = simulate("\n".join(backend.pen_down() + backend.pen_up()), profile).est_seconds
    return secs * travel_feed / 60.0


def compile_page(page: PageIR, profile: MachineProfile, options: CompileOptions | None = None) -> GcodeProgram:
    if profile.protocol == "ebb":
        from .ebb import compile_page_ebb

        return compile_page_ebb(page, profile, options)
    opt = options or CompileOptions()
    backend = backend_for(profile)
    motion = profile.motion
    tol = opt.simplify_tol if opt.simplify_tol is not None else float(motion.get("path_simplify_tolerance_mm", 0.08))
    gap = opt.merge_gap if opt.merge_gap is not None else float(motion.get("near_path_merge_mm", 0.3))
    write_feed = float(motion.get("xy_write_feed_mm_min", 2000))
    travel_feed = float(motion.get("xy_travel_feed_mm_min", 4000))
    if profile.coords.get("homing_enabled") and profile.forbid_homing:
        raise SafetyLintError("profile claims homing_enabled but forbids homing commands - inconsistent")

    xf = PageToMachine.from_profile(profile.coords, page.width, page.height, opt.offset)
    env = Envelope.from_profile(profile)

    # 1. collect + transform
    raw: list[Path] = []
    for s in page.strokes:
        if s.kind != INK or not s.points:
            continue
        grp = page.glyphs[s.glyph].line if 0 <= s.glyph < len(page.glyphs) else -1
        raw.append(Path([xf(p) for p in s.points], grp))
    points_in = sum(len(p.points) for p in raw)
    # 2. simplify
    paths = simplify_paths(raw, tol)
    # 3. order + merge
    naive_travel = travel_length(paths)
    lift_mm = _lift_cost_mm(profile, backend, travel_feed) if opt.order == "group-2opt" else 0.0
    paths = order_paths(paths, (0.0, 0.0), opt.allow_reverse, opt.order,
                        end=(0.0, 0.0) if opt.return_home else None, merge_gap=gap, lift_cost_mm=lift_mm)
    paths = merge_near(paths, gap)
    ppr = postprocess_for(paths, profile, opt.postprocess)  # 3b. GEO-010, None when disabled (default)
    if ppr is not None:
        paths = ppr.paths
    # 4. pre-flight soft limits (every single point, after post-processing)
    near_edge = 0
    for i, p in enumerate(paths):
        for q in p.points:
            env.check_xy(q, f"path {i} point")
            near_edge += env.near_edge(q)
    if backend.z_moves:
        env.check_z(float(profile.pen.get("pen_up_z_mm", 0.0)))
        env.check_z(float(profile.pen.get("pen_down_z_mm", 0.0)))

    # 5. emit
    lines: list[str] = []
    if opt.include_comments:
        lines.append(f"; sciscribe G-code - {profile.display_name}")
        if opt.title:
            lines.append(f"; job: {opt.title}")
        lines.append(f"; page {page.number}: {page.width:g}x{page.height:g} mm, origin={xf.origin}, swap_xy={xf.swap_xy}")
        lines.append("; firmware direction masks ($3) are NOT compensated; homing is never issued")
        if ppr is not None:
            lines.append(f"; path post-processing: {ppr.counts['passes']}")
    lines.extend(backend.header())
    lines.extend(backend.pen_up())
    pos = (0.0, 0.0)
    write_len = travel_len = 0.0
    pen_downs = 0
    for k, p in enumerate(paths):
        travel_len += dist(pos, p.start)
        lines.append(backend.travel(*p.start))
        lines.extend(backend.pen_down())
        pen_downs += 1
        last_f = None  # explicit F on the first write after the pen drop, then only when the feed changes
        prev = p.start
        for j, q in enumerate(p.points[1:]):
            f = write_feed * ppr.factors[k][j] if ppr is not None else write_feed
            lines.append(backend.write(q[0], q[1], f if f != last_f else None))
            write_len += dist(prev, q)
            prev = q
            last_f = f
        lines.extend(backend.pen_up())
        pos = p.end
    lines.extend(backend.footer())
    if opt.return_home:
        travel_len += dist(pos, (0.0, 0.0))
        lines.append(backend.travel(0.0, 0.0))
    if opt.include_comments:
        lines.append("; end of job (pen is up)")

    problems = lint_program(lines, profile, backend)
    if problems:
        raise SafetyLintError("unsafe G-code generated:\n  " + "\n  ".join(problems[:20]))

    from .simulator import simulate  # one timing model for compiler and replay

    est = simulate("\n".join(lines), profile).est_seconds
    stats = {
        "paths": len(paths),
        "pen_downs": pen_downs,
        "points_in": points_in,
        "points_out": sum(len(p.points) for p in paths),
        "write_mm": round(write_len, 1),
        "travel_mm": round(travel_len, 1),
        "travel_mm_unordered": round(naive_travel, 1),
        "estimated_seconds": round(est, 1),
        "near_edge_points": near_edge,
        "lines": len(lines),
        "backend": backend.name,
    }
    if ppr is not None:
        stats["postprocess"] = ppr.counts
    return GcodeProgram(lines, stats, [p.points for p in paths])


def compile_document(doc, profile: MachineProfile, options: CompileOptions | None = None) -> list[GcodeProgram]:
    return [compile_page(p, profile, options) for p in doc.pages]


def asymmetric_l_dryrun(profile: MachineProfile, right_mm: float = 20.0, down_mm: float = 10.0,
                        page_width: float = 210.0, page_height: float = 297.0) -> GcodeProgram:
    """Pen-less dry run: from the work origin move RIGHT then DOWN (page directions).

    Lets the operator verify swap_xy / mirroring and steps-per-mm with a ruler.
    The pen is kept UP the whole time (Z stays at pen_up).
    """
    backend = backend_for(profile)
    xf = PageToMachine.from_profile(profile.coords, page_width, page_height)
    env = Envelope.from_profile(profile)
    start_page = (0.0, 0.0) if xf.origin == "top_left" else (0.0, page_height)
    a = xf(start_page)
    b = xf((start_page[0] + right_mm, start_page[1]))
    c = xf((start_page[0] + right_mm, start_page[1] + down_mm))
    for q in (a, b, c):
        env.check_xy(q, "dry-run point")
    jog = float(profile.motion.get("xy_jog_feed_mm_min", 1000))
    lines = [
        f"; sciscribe ASYMMETRIC L DRY RUN - {profile.display_name}",
        "; REMOVE THE PEN. Keep a hand on the power switch.",
        f"; expected: carriage moves {right_mm:g} mm to the RIGHT (page +X), then {down_mm:g} mm DOWN the page (+Y)",
        f"; machine mapping: swap_xy={xf.swap_xy}, origin={xf.origin}",
        f"; machine targets: A{a} -> B{b} -> C{c}",
    ]
    lines += backend.header()
    lines += backend.pen_up()
    lines.append(f"G1 X{f3(a[0])} Y{f3(a[1])} F{f3(jog)}")
    lines.append(f"G1 X{f3(b[0])} Y{f3(b[1])} F{f3(jog)}")
    lines.append("G4 P1" if not backend.name.startswith("marlin") else "G4 P1000")
    lines.append(f"G1 X{f3(c[0])} Y{f3(c[1])} F{f3(jog)}")
    lines.append("; measure: first leg must be exactly %g mm, second leg %g mm" % (right_mm, down_mm))
    problems = lint_program(lines, profile, backend)
    if problems:
        raise SafetyLintError("; ".join(problems))
    return GcodeProgram(lines, {"right_mm": right_mm, "down_mm": down_mm, "pen": "up (no pen-down command)"},
                        [[a, b, c]])
