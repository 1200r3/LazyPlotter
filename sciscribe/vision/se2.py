"""Rigid planar transforms SE(2): rotation + translation, no scale (ALIGN-010).

Pure standard library.  Used by :mod:`sciscribe.vision.bedalign` to model how a
sheet of paper actually lies on the bed compared with where the G-code
expects it.  Paper does not stretch, so the model has three parameters only:
an angle and a shift.

Conventions
-----------
* A transform maps ``p -> R(theta) p + t`` with ``R = [[cos, -sin], [sin, cos]]``.
* ``theta`` turns the frame's +x axis towards its +y axis.  On a y-down frame
  (photo, page) a positive angle looks clockwise; on a y-up frame it looks
  counter-clockwise.  The maths does not care.
* ``a.compose(b)`` means "apply ``b`` first, then ``a``":
  ``a.compose(b).apply(p) == a.apply(b.apply(p))``.
* Residuals are Euclidean distances in the units of the input (mm here).
* ``p95`` uses the **nearest-rank** percentile: the smallest residual r such
  that at least 95 % of all residuals are <= r (``sorted[ceil(0.95 n) - 1]``).
  It never interpolates below an observed value, so it is conservative: for
  fewer than 20 residuals it equals the maximum.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Hashable, Sequence

Pt = tuple[float, float]


class DegenerateError(ValueError):
    """The points do not determine a rigid transform (too few, coincident, not finite...)."""


@dataclass(frozen=True)
class SE2:
    """Rigid transform ``p -> R(theta) p + t`` (angle in radians, shift in mm)."""

    theta_rad: float = 0.0
    tx_mm: float = 0.0
    ty_mm: float = 0.0

    # ------------------------------------------------------------ builders
    @staticmethod
    def identity() -> "SE2":
        return SE2(0.0, 0.0, 0.0)

    @staticmethod
    def from_degrees(theta_deg: float, tx_mm: float = 0.0, ty_mm: float = 0.0) -> "SE2":
        return SE2(math.radians(theta_deg), tx_mm, ty_mm)

    @staticmethod
    def about(theta_rad: float, centre: Pt, shift: Pt = (0.0, 0.0)) -> "SE2":
        """Rotate by ``theta_rad`` about ``centre``, then shift by ``shift``."""
        c, s = math.cos(theta_rad), math.sin(theta_rad)
        cx, cy = centre
        return SE2(theta_rad, cx - (c * cx - s * cy) + shift[0], cy - (s * cx + c * cy) + shift[1])

    # ----------------------------------------------------------- properties
    @property
    def theta_deg(self) -> float:
        return math.degrees(self.theta_rad)

    @property
    def translation(self) -> Pt:
        return (self.tx_mm, self.ty_mm)

    def matrix(self) -> list[list[float]]:
        """3x3 homogeneous matrix (nested lists, same layout as vision.homography)."""
        c, s = math.cos(self.theta_rad), math.sin(self.theta_rad)
        return [[c, -s, self.tx_mm], [s, c, self.ty_mm], [0.0, 0.0, 1.0]]

    # -------------------------------------------------------------- mapping
    def apply(self, p: Sequence[float]) -> Pt:
        c, s = math.cos(self.theta_rad), math.sin(self.theta_rad)
        x, y = float(p[0]), float(p[1])
        return (c * x - s * y + self.tx_mm, s * x + c * y + self.ty_mm)

    def apply_all(self, points: Sequence[Sequence[float]]) -> list[Pt]:
        c, s = math.cos(self.theta_rad), math.sin(self.theta_rad)
        tx, ty = self.tx_mm, self.ty_mm
        return [(c * p[0] - s * p[1] + tx, s * p[0] + c * p[1] + ty) for p in points]

    def inverse(self) -> "SE2":
        c, s = math.cos(self.theta_rad), math.sin(self.theta_rad)
        tx, ty = self.tx_mm, self.ty_mm
        return SE2(-self.theta_rad, -(c * tx + s * ty), -(-s * tx + c * ty))

    def compose(self, other: "SE2") -> "SE2":
        """``self o other``: apply ``other`` first, then ``self``."""
        tx, ty = self.apply((other.tx_mm, other.ty_mm))
        return SE2(_wrap(self.theta_rad + other.theta_rad), tx, ty)

    def displacement(self, p: Sequence[float]) -> float:
        """How far ``p`` moves under this transform."""
        q = self.apply(p)
        return math.hypot(q[0] - p[0], q[1] - p[1])

    # ------------------------------------------------------------------ JSON
    def to_dict(self) -> dict:
        return {"theta_rad": self.theta_rad, "theta_deg": self.theta_deg, "tx_mm": self.tx_mm, "ty_mm": self.ty_mm}

    @staticmethod
    def from_dict(d: dict) -> "SE2":
        """Reads ``theta_rad`` (preferred) or ``theta_deg``, plus ``tx_mm`` / ``ty_mm``."""
        if "theta_rad" in d:
            theta = float(d["theta_rad"])
        elif "theta_deg" in d:
            theta = math.radians(float(d["theta_deg"]))
        else:
            raise ValueError("SE2 needs theta_rad or theta_deg")
        out = SE2(theta, float(d.get("tx_mm", 0.0)), float(d.get("ty_mm", 0.0)))
        if not all(math.isfinite(v) for v in (out.theta_rad, out.tx_mm, out.ty_mm)):
            raise ValueError(f"SE2 values must be finite: {d}")
        return out


def _wrap(a: float) -> float:
    """Angle into (-pi, pi]."""
    a = math.fmod(a, 2 * math.pi)
    if a <= -math.pi:
        a += 2 * math.pi
    elif a > math.pi:
        a -= 2 * math.pi
    return a


# ------------------------------------------------------------------- fitting
def _check_points(src, dst, weights=None) -> tuple[list[Pt], list[Pt], list[float]]:
    if len(src) != len(dst):
        raise DegenerateError(f"src has {len(src)} points but dst has {len(dst)}")
    if len(src) < 2:
        raise DegenerateError(f"a rigid fit needs >= 2 point pairs (got {len(src)})")
    s = [(float(p[0]), float(p[1])) for p in src]
    d = [(float(p[0]), float(p[1])) for p in dst]
    if not all(math.isfinite(v) for p in s + d for v in p):
        raise DegenerateError("points must be finite numbers")
    if weights is None:
        w = [1.0] * len(s)
    else:
        if len(weights) != len(s):
            raise DegenerateError(f"{len(weights)} weights for {len(s)} points")
        w = [float(v) for v in weights]
        if not all(math.isfinite(v) and v >= 0 for v in w):
            raise DegenerateError("weights must be finite and >= 0")
        if sum(1 for v in w if v > 0) < 2:
            raise DegenerateError("a rigid fit needs >= 2 points with a positive weight")
    return s, d, w


def fit_se2(src: Sequence[Sequence[float]], dst: Sequence[Sequence[float]],
            weights: Sequence[float] | None = None) -> SE2:
    """Least-squares rigid transform with ``fit.apply(src[i]) ~ dst[i]``.

    Closed form (2-D Kabsch / Umeyama without scale): centre both point sets
    on their weighted centroids, the angle is ``atan2(sum w (x'v' - y'u'),
    sum w (x'u' + y'v'))``, the shift moves the src centroid onto the dst one.
    Raises :class:`DegenerateError` for fewer than two pairs, coincident src
    points, collapsed dst points, non-finite values or bad weights."""
    s, d, w = _check_points(src, dst, weights)
    W = sum(w)
    csx = sum(wi * p[0] for wi, p in zip(w, s)) / W
    csy = sum(wi * p[1] for wi, p in zip(w, s)) / W
    cdx = sum(wi * p[0] for wi, p in zip(w, d)) / W
    cdy = sum(wi * p[1] for wi, p in zip(w, d)) / W
    a = b = spread_s = spread_d = 0.0
    for wi, (x, y), (u, v) in zip(w, s, d):
        x, y, u, v = x - csx, y - csy, u - cdx, v - cdy
        a += wi * (x * u + y * v)
        b += wi * (x * v - y * u)
        spread_s += wi * (x * x + y * y)
        spread_d += wi * (u * u + v * v)
    scale = 1.0 + max(abs(c) for p in s + d for c in p)
    if math.sqrt(spread_s / W) <= 1e-9 * scale:
        raise DegenerateError("src points coincide: the rotation is undefined")
    if math.sqrt(spread_d / W) <= 1e-9 * scale or math.hypot(a, b) <= 1e-12 * max(spread_s, spread_d):
        raise DegenerateError("dst points coincide: the rotation is undefined")
    theta = math.atan2(b, a)
    c, sn = math.cos(theta), math.sin(theta)
    return SE2(theta, cdx - (c * csx - sn * csy), cdy - (sn * csx + c * csy))


def residuals(fit: SE2, src: Sequence[Sequence[float]], dst: Sequence[Sequence[float]]) -> list[float]:
    """Distance between ``fit.apply(src[i])`` and ``dst[i]`` for every pair."""
    return [math.hypot(q[0] - r[0], q[1] - r[1]) for q, r in zip(fit.apply_all(src), dst)]


def percentile_nearest_rank(values: Sequence[float], q: float) -> float:
    """Nearest-rank percentile (0 < q <= 100): ``sorted(values)[ceil(q / 100 * n) - 1]``."""
    if not values:
        raise ValueError("percentile of an empty list")
    if not 0 < q <= 100:
        raise ValueError(f"percentile q must be in (0, 100], got {q}")
    vs = sorted(float(v) for v in values)
    rank = math.ceil(q / 100.0 * len(vs) - 1e-9)
    return vs[min(len(vs), max(1, rank)) - 1]


def residual_stats(values: Sequence[float]) -> dict:
    """``{"n", "mean", "rms", "p95", "max"}`` of residual distances.

    ``p95`` is the nearest-rank 95th percentile (see the module docstring).
    For an empty list ``n`` is 0 and every other value is ``None`` (no data is
    not the same as zero error)."""
    vals = [float(v) for v in values]
    if not vals:
        return {"n": 0, "mean": None, "rms": None, "p95": None, "max": None}
    if not all(math.isfinite(v) and v >= 0 for v in vals):
        raise ValueError("residuals must be finite and >= 0")
    n = len(vals)
    return {"n": n, "mean": sum(vals) / n, "rms": math.sqrt(sum(v * v for v in vals) / n),
            "p95": percentile_nearest_rank(vals, 95.0), "max": max(vals)}


# -------------------------------------------------------------- robust fit
@dataclass
class RobustSE2Fit:
    """Result of :func:`fit_se2_robust`.

    ``residuals`` and ``inliers`` have one entry per input point (residuals are
    measured against the final ``se2``); ``stats`` summarises the inlier
    residuals only.  ``ok`` is False when fewer than ``min_inliers`` groups
    agree: the caller must then refuse, not use ``se2``."""

    se2: SE2
    inliers: list[bool]
    residuals: list[float]
    stats: dict
    inlier_groups: list = field(default_factory=list)
    outlier_groups: list = field(default_factory=list)
    min_inliers: int = 2
    hypotheses: int = 0
    iterations: int = 0

    @property
    def ok(self) -> bool:
        return len(self.inlier_groups) >= self.min_inliers


MAX_PAIR_HYPOTHESES = 600
MAX_LEAVE_ONE_OUT = 50  # leave-one-group-out hypotheses only up to this many groups


def _pair_list(g: int) -> list[tuple[int, int]]:
    """All group pairs, or a deterministic spread-out subset when there are too many."""
    if g * (g - 1) // 2 <= MAX_PAIR_HYPOTHESES:
        return [(i, j) for i in range(g) for j in range(i + 1, g)]
    step = max(1, g // (MAX_PAIR_HYPOTHESES // 2))
    out = []
    for i in range(0, g, step):
        out.append((i, (i + g // 2) % g))
        out.append((i, (i + g // 3) % g))
    return [(min(a, b), max(a, b)) for a, b in out if a != b]


def fit_se2_robust(src: Sequence[Sequence[float]], dst: Sequence[Sequence[float]], *, inlier_mm: float = 1.0,
                   min_inliers: int = 3, groups: Sequence[Hashable] | None = None, max_iter: int = 10) -> RobustSE2Fit:
    """Rigid fit that drops gross outliers - deterministic, no random sampling.

    ``groups`` (optional, one label per point) makes points share their fate:
    the four corners of one marker are accepted or rejected together.  A group
    is an inlier when **all** its points lie within ``inlier_mm`` of the fit.

    Hypotheses, tried in a fixed order: all points, every pair of groups (a
    deterministic subset when there are very many groups) and every
    leave-one-group-out set (up to :data:`MAX_LEAVE_ONE_OUT` groups).  The
    hypothesis with the most inlier groups wins (ties: smaller sum of squared
    inlier residuals, then the earlier one).  It is refined by refitting on its
    inliers until the inlier set stops changing.

    ``min_inliers`` counts groups (= points when ``groups`` is None).  The
    result is returned even when too few groups agree; check ``result.ok``.
    Raises :class:`DegenerateError` when no hypothesis can be fitted at all."""
    s, d, _ = _check_points(src, dst)
    if not (math.isfinite(inlier_mm) and inlier_mm > 0):
        raise ValueError("inlier_mm must be > 0")
    labels = list(range(len(s))) if groups is None else list(groups)
    if len(labels) != len(s):
        raise DegenerateError(f"{len(labels)} group labels for {len(s)} points")
    order: list = []
    members: dict = {}
    for i, lab in enumerate(labels):
        if lab not in members:
            members[lab] = []
            order.append(lab)
        members[lab].append(i)
    G = len(order)

    hyps: list[list[int]] = [list(range(len(s)))]
    hyps += [sorted(members[order[a]] + members[order[b]]) for a, b in _pair_list(G)]
    if 3 <= G <= MAX_LEAVE_ONE_OUT:
        hyps += [[i for lab in order if lab != out for i in members[lab]] for out in order]

    def evaluate(idx):
        fit = fit_se2([s[i] for i in idx], [d[i] for i in idx])
        res = residuals(fit, s, d)
        good = [lab for lab in order if max(res[i] for i in members[lab]) <= inlier_mm]
        sse = sum(res[i] ** 2 for lab in good for i in members[lab])
        return fit, res, good, sse

    best = None
    tried = 0
    for idx in hyps:
        try:
            cand = evaluate(idx)
        except DegenerateError:
            continue
        tried += 1
        if best is None or (len(cand[2]), -cand[3]) > (len(best[2]), -best[3]):
            best = cand
    if best is None:
        raise DegenerateError("no subset of the points determines a rigid transform")

    # invariant: `good` is exactly the inlier set of `fit`
    fit, res, good, _ = best
    iters = 0
    while good and iters < max_iter:
        iters += 1
        idx = [i for lab in good for i in members[lab]]
        try:
            nfit, nres, ngood, _ = evaluate(idx)
        except DegenerateError:
            break
        if len(ngood) < len(good):  # never let refinement shrink the consensus: keep the previous fit
            break
        fit, res = nfit, nres
        if ngood == good:
            break
        good = ngood
    good_set = set(good)
    inl = [labels[i] in good_set for i in range(len(s))]
    return RobustSE2Fit(fit, inl, res, residual_stats([r for r, ok in zip(res, inl) if ok]), list(good),
                        [lab for lab in order if lab not in good_set], int(min_inliers), tried, iters)
