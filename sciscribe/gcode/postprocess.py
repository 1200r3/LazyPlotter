"""Generic geometric post-processing of machine paths (GEO-010, issue #185 rule 2).

Runs in the compile chain (G-code and EBB) after near-path merging and BEFORE
the pre-flight soft-limit check, so the soft limits always see the final points::

    transform -> simplify -> order/merge -> [post-processing] -> soft limits -> emit -> lint

Passes, in this fixed order (each one is off by default)::

    1. dejitter       (去抖)     drop vertices that make micro-segments or zig-zags
    2. smooth         (平滑)     bounded corner cutting; sharp corners stay sharp
    3. corners        (急弯)     slow down near sharp turns, or split the stroke there
    4. short_strokes  (短笔降速)  slow down whole short pen-down paths (dots, accents)

Rules every pass keeps:

* the first and last point of every pen-down path never move;
* geometry passes stay within ``max_deviation_mm`` (symmetric Hausdorff distance)
  of their input, and only ever produce points on or inside the input's convex
  hull, so they cannot push ink outside a rectangular envelope;
* feed factors are in (0, 1]: post-processing may slow down, never speed up
  beyond the profile write feed;
* no Z / pen-lift parameter is touched (``split`` only adds ordinary pen lifts).

Units: millimetres, degrees and ratios of the profile write feed.  A *turn
angle* is the change of direction at a vertex: 0 = straight on, 90 = right
angle, 180 = full reversal.

The default :class:`PostProcessConfig` is the identity: the compilers skip
this module entirely, so their output stays byte-identical.  Per machine, the
config comes from an optional ``path_postprocess`` section of the profile
entry (schema: ``sciscribe/data/path_postprocess.schema.json``); a
``CompileOptions.postprocess`` object, or ``sciscribe gcode --postprocess``,
overrides it for one job.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field, fields, replace
from pathlib import Path as FsPath

from ..geometry import Point, dist, lerp, polyline_length
from .optimize import Path

SCHEMA_FILE = FsPath(__file__).resolve().parent.parent / "data" / "path_postprocess.schema.json"
PASS_ORDER = ("dejitter", "smooth", "corners", "short_strokes")
PASS_ALIASES = {"short": "short_strokes"}
CORNER_MODES = ("slow", "split")

EPS = 1e-9  # float slack on deviation bounds
MIN_TURN_DEG = 0.5  # smooth: (almost) straight vertices are left alone
MIN_CUT_MM = 0.01  # smooth: a corner cut shorter than this is skipped (adds points, changes nothing)
BREAK_TOL_MM = 0.02  # corners/slow: no extra break point this close to an existing vertex
MIN_RATIO = 0.05  # feed factors below 5 % are refused (ink bleeds; EBB step rates near the firmware floor)


class PostProcessConfigError(ValueError):
    """A ``path_postprocess`` config has an unknown key, a wrong type or a value out of range."""


# --------------------------------------------------------------------------
# config dataclasses (field metadata = the single source of types and ranges)
# --------------------------------------------------------------------------
def _flag(doc: str = "switch this pass on"):
    return field(default=False, metadata={"kind": "bool", "doc": doc})


def _num(default, lo, hi, unit: str, doc: str, lo_open: bool = False, hi_open: bool = False,
         integer: bool = False):
    return field(default=default, metadata={"kind": "int" if integer else "number", "min": lo, "max": hi,
                                            "min_open": lo_open, "max_open": hi_open, "unit": unit, "doc": doc})


def _enum(default: str, choices: tuple, doc: str):
    return field(default=default, metadata={"kind": "enum", "enum": choices, "doc": doc})


def _check(section: str, f, value):
    """Validate one field value against its metadata; returns the normalised value."""
    meta, name = f.metadata, f"{section}.{f.name}"
    kind = meta["kind"]
    if kind == "bool":
        if not isinstance(value, bool):
            raise PostProcessConfigError(f"{name} must be true or false, got {value!r}")
        return value
    if kind == "enum":
        if value not in meta["enum"]:
            raise PostProcessConfigError(f"{name} must be one of {list(meta['enum'])}, got {value!r}")
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)) or (kind == "int" and not isinstance(value, int)):
        want = "an integer" if kind == "int" else "a number"
        raise PostProcessConfigError(f"{name} must be {want}, got {value!r}")
    if not math.isfinite(value):
        raise PostProcessConfigError(f"{name} must be finite, got {value!r}")
    lo, hi = meta["min"], meta["max"]
    if value < lo or value > hi or (meta["min_open"] and value == lo) or (meta["max_open"] and value == hi):
        rng = f"{'(' if meta['min_open'] else '['}{lo:g}, {hi:g}{')' if meta['max_open'] else ']'}"
        raise PostProcessConfigError(f"{name} = {value!r} is out of range {rng} {meta['unit']}".rstrip())
    return value if kind == "int" else float(value)


class _Section:
    NAME = ""

    def __post_init__(self):
        for f in fields(self):
            object.__setattr__(self, f.name, _check(self.NAME, f, getattr(self, f.name)))

    @classmethod
    def from_value(cls, value):
        """``true`` / ``false`` (= enabled with defaults / disabled) or an object of this section's keys."""
        if isinstance(value, bool):
            return cls(enabled=value)
        if not isinstance(value, dict):
            raise PostProcessConfigError(f"{cls.NAME} must be true, false or an object, got {value!r}")
        known = {f.name for f in fields(cls)}
        unknown = sorted(set(value) - known)
        if unknown:
            raise PostProcessConfigError(f"{cls.NAME}: unknown key(s) {unknown}; allowed: {sorted(known)}")
        return cls(**value)

    def to_dict(self) -> dict:
        return {f.name: getattr(self, f.name) for f in fields(self)}


@dataclass(frozen=True)
class Dejitter(_Section):
    """去抖: drop interior vertices that make micro-segments or near-reversals (zig-zag noise),
    so the planner is not fed tiny back-and-forth moves."""

    NAME = "dejitter"
    enabled: bool = _flag()
    min_segment_mm: float = _num(0.2, 0.0, 5.0, "mm", "a vertex touching a segment shorter than this is a candidate")
    zigzag_angle_deg: float = _num(120.0, 0.0, 180.0, "deg", "a vertex turning by at least this angle is a "
                                   "candidate (0 = straight on, 180 = full reversal)", lo_open=True)
    max_deviation_mm: float = _num(0.1, 0.0, 1.0, "mm", "a candidate is dropped only if every dropped vertex "
                                   "stays this close to the new segment (Hausdorff bound of the pass)")


@dataclass(frozen=True)
class Smooth(_Section):
    """平滑: Chaikin-style corner cutting with a hard deviation bound; endpoints fixed and
    turns of ``protect_angle_deg`` or more left sharp (glyph corners: 'M', 'L', CJK turns)."""

    NAME = "smooth"
    enabled: bool = _flag()
    iterations: int = _num(1, 1, 4, "", "corner-cutting rounds (each round gets max_deviation_mm / iterations)",
                           integer=True)
    max_deviation_mm: float = _num(0.05, 0.0, 1.0, "mm", "Hausdorff bound of the whole pass", lo_open=True)
    protect_angle_deg: float = _num(60.0, 0.0, 180.0, "deg", "vertices turning by this angle or more are kept "
                                    "sharp", lo_open=True)


@dataclass(frozen=True)
class Corners(_Section):
    """急弯: interior turns sharper than ``angle_deg``.  ``slow``: the path within ``slow_len_mm``
    (arc length) of the corner is written at write feed x ``slow_ratio``.  ``split``: the stroke
    is broken at the corner into separate pen-down paths (costs a pen lift/drop per corner and
    can leave a dot or a hairline gap there)."""

    NAME = "corners"
    enabled: bool = _flag()
    angle_deg: float = _num(80.0, 0.0, 180.0, "deg", "turns sharper than this are corners", lo_open=True,
                            hi_open=True)
    mode: str = _enum("slow", CORNER_MODES, "slow = lower feed near the corner; split = lift the pen at the corner")
    slow_len_mm: float = _num(1.0, 0.0, 20.0, "mm", "slow mode: arc length before and after the corner "
                              "that is slowed", lo_open=True)
    slow_ratio: float = _num(0.5, MIN_RATIO, 1.0, "", "slow mode: feed factor near the corner")


@dataclass(frozen=True)
class ShortStrokes(_Section):
    """短笔降速: a whole pen-down path shorter than ``max_len_mm`` (dots, accents, tiny strokes)
    is written at write feed x ``ratio``."""

    NAME = "short_strokes"
    enabled: bool = _flag()
    max_len_mm: float = _num(1.5, 0.0, 50.0, "mm", "paths shorter than this are slowed", lo_open=True)
    ratio: float = _num(0.5, MIN_RATIO, 1.0, "", "feed factor for short paths")


SECTIONS = {"dejitter": Dejitter, "smooth": Smooth, "corners": Corners, "short_strokes": ShortStrokes}


@dataclass(frozen=True)
class PostProcessConfig:
    """All post-processing switches of one machine (or one job).  Default = everything off = identity."""

    dejitter: Dejitter = field(default_factory=Dejitter)
    smooth: Smooth = field(default_factory=Smooth)
    corners: Corners = field(default_factory=Corners)
    short_strokes: ShortStrokes = field(default_factory=ShortStrokes)
    note: str = ""  # free text for the operator (e.g. who tuned the values, on which pen); ignored

    def __post_init__(self):
        for name, cls in SECTIONS.items():
            if not isinstance(getattr(self, name), cls):
                raise PostProcessConfigError(f"{name} must be a {cls.__name__}, got {getattr(self, name)!r}")
        if not isinstance(self.note, str):
            raise PostProcessConfigError(f"note must be a string, got {self.note!r}")

    @property
    def enabled_passes(self) -> tuple[str, ...]:
        return tuple(n for n in PASS_ORDER if getattr(self, n).enabled)

    @property
    def enabled(self) -> bool:
        return bool(self.enabled_passes)

    @classmethod
    def from_dict(cls, data) -> "PostProcessConfig":
        """Strict parse: unknown keys, wrong types and out-of-range values raise
        :class:`PostProcessConfigError`.  Missing keys keep their defaults (``enabled`` = false)."""
        if not isinstance(data, dict):
            raise PostProcessConfigError(f"path_postprocess must be an object, got {data!r}")
        allowed = set(SECTIONS) | {"note"}
        unknown = sorted(set(data) - allowed)
        if unknown:
            raise PostProcessConfigError(f"unknown key(s) {unknown}; allowed: {sorted(allowed)}")
        kw = {name: SECTIONS[name].from_value(data[name]) for name in SECTIONS if name in data}
        return cls(**kw, note=data.get("note", ""))

    def to_dict(self) -> dict:
        out = {name: getattr(self, name).to_dict() for name in SECTIONS}
        if self.note:
            out["note"] = self.note
        return out

    @classmethod
    def from_profile(cls, profile) -> "PostProcessConfig":
        """The profile entry's optional ``path_postprocess`` section (absent -> everything off)."""
        data = getattr(profile, "data", None) or {}
        sec = data.get("path_postprocess")
        if sec is None:
            return cls()
        try:
            return cls.from_dict(sec)
        except PostProcessConfigError as exc:
            raise PostProcessConfigError(f"machine profile {getattr(profile, 'key', '?')!r}: "
                                         f"path_postprocess: {exc}") from None

    def only(self, names) -> "PostProcessConfig":
        """Same parameters, but exactly the passes in ``names`` switched on."""
        names = set(names)
        return replace(self, **{n: replace(getattr(self, n), enabled=n in names) for n in SECTIONS})


def parse_pass_list(spec: str, base: PostProcessConfig | None = None) -> PostProcessConfig:
    """``"dejitter,smooth"`` -> ``base`` with exactly those passes on.  Names: dejitter, smooth,
    corners, short (= short_strokes), all, none.  Parameters come from ``base`` (default values
    when ``base`` is None)."""
    base = base or PostProcessConfig()
    chosen: set[str] = set()
    for tok in (t.strip().lower() for t in spec.split(",")):
        if not tok:
            continue
        tok = PASS_ALIASES.get(tok, tok)
        if tok == "all":
            chosen |= set(PASS_ORDER)
        elif tok in ("none", "off"):
            chosen.clear()
        elif tok in SECTIONS:
            chosen.add(tok)
        else:
            raise PostProcessConfigError(f"unknown pass {tok!r}; use dejitter, smooth, corners, short, all or "
                                         "none (a JSON config file must end in .json)")
    return base.only(chosen)


def config_from_cli(profile, spec: str | None) -> PostProcessConfig | None:
    """``sciscribe gcode --postprocess`` value -> config.

    ``None`` (option not given) returns None, so the compiler falls back to the
    profile's ``path_postprocess`` section.  ``FILE.json`` = a JSON object in the
    schema's shape; anything else = a pass list (:func:`parse_pass_list`) using
    the profile's parameters.  Bad input exits with a one-line message."""
    if spec is None:
        return None
    try:
        if spec.lower().endswith(".json"):
            return PostProcessConfig.from_dict(json.loads(FsPath(spec).read_text(encoding="utf-8")))
        return parse_pass_list(spec, PostProcessConfig.from_profile(profile))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"--postprocess {spec}: {exc}") from None


# --------------------------------------------------------------------------
# geometry helpers
# --------------------------------------------------------------------------
def turn_deg(a: Point, b: Point, c: Point) -> float:
    """Turn angle at ``b`` in degrees (0 = straight on, 180 = full reversal; 0 for a zero-length leg)."""
    ux, uy, vx, vy = b[0] - a[0], b[1] - a[1], c[0] - b[0], c[1] - b[1]
    lu, lv = math.hypot(ux, uy), math.hypot(vx, vy)
    if lu < 1e-12 or lv < 1e-12:
        return 0.0
    return math.degrees(math.acos(max(-1.0, min(1.0, (ux * vx + uy * vy) / (lu * lv)))))


def seg_dist(p: Point, a: Point, b: Point) -> float:
    """Distance from ``p`` to the segment ``a``-``b``."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    L2 = dx * dx + dy * dy
    t = 0.0 if L2 == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / L2))
    return math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy)


def _toward(p: Point, q: Point, d: float) -> Point:
    L = dist(p, q)
    return p if L == 0 else lerp(p, q, d / L)


# --------------------------------------------------------------------------
# passes (pure functions on point lists)
# --------------------------------------------------------------------------
def dejitter(points: list[Point], cfg: Dejitter) -> list[Point]:
    """Greedy vertex removal.  An interior vertex is a candidate when a neighbouring segment is
    shorter than ``min_segment_mm`` or it turns by ``zigzag_angle_deg`` or more; it is dropped only
    if it and every vertex dropped since the last kept one lie within ``max_deviation_mm`` of the
    replacement segment.  Endpoints are kept; the result is within ``max_deviation_mm``
    (symmetric Hausdorff) of the input."""
    n = len(points)
    if n < 3:
        return list(points)
    kept = [points[0]]
    pending: list[Point] = []
    lim = cfg.max_deviation_mm + EPS
    for i in range(1, n - 1):
        a, p, b = kept[-1], points[i], points[i + 1]
        candidate = (dist(a, p) < cfg.min_segment_mm or dist(p, b) < cfg.min_segment_mm
                     or turn_deg(a, p, b) >= cfg.zigzag_angle_deg)
        if candidate and seg_dist(p, a, b) <= lim and all(seg_dist(q, a, b) <= lim for q in pending):
            pending.append(p)
        else:
            kept.append(p)
            pending = []
    kept.append(points[-1])
    return kept


def _cut_corners(pts: list[Point], dev: float, protect_deg: float) -> list[Point]:
    """One round: every vertex turning by theta (MIN_TURN_DEG <= theta < protect) is replaced by two
    points at distance c on its legs, c = min(leg/4, leg/4, dev / sin(theta/2)): the chord is then at
    most ``dev`` from the corner, and neighbouring cuts never overlap."""
    n = len(pts)
    if n < 3:
        return list(pts)
    out = [pts[0]]
    for i in range(1, n - 1):
        a, p, b = pts[i - 1], pts[i], pts[i + 1]
        t = turn_deg(a, p, b)
        if t < MIN_TURN_DEG or t >= protect_deg:
            out.append(p)
            continue
        c = min(dist(a, p) / 4.0, dist(p, b) / 4.0, dev / math.sin(math.radians(t) / 2.0))
        if c < MIN_CUT_MM:
            out.append(p)
            continue
        out.append(_toward(p, a, c))
        out.append(_toward(p, b, c))
    out.append(pts[-1])
    return out


def smooth(points: list[Point], cfg: Smooth) -> list[Point]:
    """Bounded Chaikin-style smoothing: ``iterations`` rounds of :func:`_cut_corners`, each with
    ``max_deviation_mm / iterations``, so the whole pass stays within ``max_deviation_mm``."""
    pts = list(points)
    for _ in range(cfg.iterations):
        pts = _cut_corners(pts, cfg.max_deviation_mm / cfg.iterations, cfg.protect_angle_deg)
    return pts


def find_corners(points: list[Point], angle_deg: float) -> list[int]:
    """Indices of interior vertices that turn by more than ``angle_deg``."""
    return [i for i in range(1, len(points) - 1) if turn_deg(points[i - 1], points[i], points[i + 1]) > angle_deg]


def split_at_corners(points: list[Point], corners: list[int]) -> list[list[Point]]:
    """Break a polyline at the given vertex indices (each piece ends / starts on the corner)."""
    pieces, start = [], 0
    for i in corners:
        pieces.append(points[start:i + 1])
        start = i
    pieces.append(points[start:])
    return pieces


def slow_near_corners(points: list[Point], corners: list[int], slow_len: float,
                      ratio: float) -> tuple[list[Point], list[float]]:
    """Feed factor per segment: ``ratio`` within ``slow_len`` (arc length) of a corner, else 1.
    Break points are inserted on the segments at exactly corner +- ``slow_len`` (collinear, so
    the geometry does not change) unless one would fall within BREAK_TOL_MM of a vertex."""
    n = len(points)
    if not corners:
        return list(points), [1.0] * (n - 1)
    s = [0.0]
    for i in range(n - 1):
        s.append(s[-1] + dist(points[i], points[i + 1]))
    cs = [s[i] for i in corners]
    cuts = sorted({min(max(c + d, 0.0), s[-1]) for c in cs for d in (-slow_len, slow_len)})
    pts, ss, ci = [points[0]], [0.0], 0
    for k in range(n - 1):
        sa, sb = s[k], s[k + 1]
        while ci < len(cuts) and cuts[ci] <= sa + BREAK_TOL_MM:
            ci += 1
        while ci < len(cuts) and cuts[ci] < sb - BREAK_TOL_MM:
            pts.append(lerp(points[k], points[k + 1], (cuts[ci] - sa) / (sb - sa)))
            ss.append(cuts[ci])
            ci += 1
        pts.append(points[k + 1])
        ss.append(sb)
    factors = []
    for k in range(len(pts) - 1):
        mid = 0.5 * (ss[k] + ss[k + 1])
        factors.append(ratio if any(abs(mid - c) <= slow_len for c in cs) else 1.0)
    return pts, factors


# --------------------------------------------------------------------------
# the hook
# --------------------------------------------------------------------------
@dataclass
class PostProcessResult:
    """``paths`` replace the compiler's paths; ``factors[k][j]`` is the feed factor (0 < f <= 1)
    of segment ``j`` (points ``j`` -> ``j + 1``) of ``paths[k]``.  Kept as a parallel list, not a
    field of :class:`~sciscribe.gcode.optimize.Path`, so ordering / merging / reversal code can
    never drop or misalign it."""

    paths: list[Path]
    factors: list[list[float]]
    counts: dict


def apply_postprocess(paths: list[Path], cfg: PostProcessConfig) -> PostProcessResult:
    """Run the enabled passes (fixed order :data:`PASS_ORDER`) on every path."""
    counts = {"passes": "+".join(cfg.enabled_passes), "points_removed": 0, "points_added": 0,
              "corners": 0, "splits": 0, "slow_segments": 0, "short_strokes": 0}
    out_paths: list[Path] = []
    out_factors: list[list[float]] = []
    dj, sm, co, sh = cfg.dejitter, cfg.smooth, cfg.corners, cfg.short_strokes
    for p in paths:
        pts = list(p.points)
        if dj.enabled:
            new = dejitter(pts, dj)
            counts["points_removed"] += len(pts) - len(new)
            pts = new
        if sm.enabled:
            new = smooth(pts, sm)
            counts["points_added"] += len(new) - len(pts)
            pts = new
        pieces = [(pts, [1.0] * (len(pts) - 1))]
        if co.enabled:
            idx = find_corners(pts, co.angle_deg)
            counts["corners"] += len(idx)
            if co.mode == "split":
                pieces = [(q, [1.0] * (len(q) - 1)) for q in split_at_corners(pts, idx)]
                counts["splits"] += len(pieces) - 1
            elif idx:
                new, f = slow_near_corners(pts, idx, co.slow_len_mm, co.slow_ratio)
                counts["points_added"] += len(new) - len(pts)
                pieces = [(new, f)]
        if pieces[0][0][0] != p.points[0] or pieces[-1][0][-1] != p.points[-1]:  # never: defence in depth
            raise AssertionError("post-processing moved a path endpoint")
        for q, f in pieces:
            if sh.enabled and polyline_length(q) < sh.max_len_mm:
                f = [min(v, sh.ratio) for v in f]
                counts["short_strokes"] += 1
            if len(f) != len(q) - 1 or not all(0.0 < v <= 1.0 for v in f):  # never: factors only slow down
                raise AssertionError("post-processing produced an invalid feed factor")
            out_paths.append(Path(q, p.group))
            out_factors.append(f)
    counts["slow_segments"] = sum(v < 1.0 for f in out_factors for v in f)
    return PostProcessResult(out_paths, out_factors, counts)


def postprocess_for(paths: list[Path], profile, override: PostProcessConfig | None = None) -> PostProcessResult | None:
    """The compilers' hook: ``override`` (``CompileOptions.postprocess``) or the profile's
    ``path_postprocess`` section; returns None when nothing is enabled (the caller then keeps its
    paths and emits exactly what it emitted before this module existed)."""
    cfg = override if override is not None else PostProcessConfig.from_profile(profile)
    return apply_postprocess(paths, cfg) if cfg.enabled else None
