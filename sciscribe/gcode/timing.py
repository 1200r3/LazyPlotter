"""GRBL-like motion time estimate: junction-deviation cornering + trapezoidal profiles.

Short handwriting strokes are dominated by acceleration and cornering, so a
plain length/feed estimate is far too optimistic.  This mirrors GRBL's
planner closely enough for job-time predictions:

* junction speed  v^2 = a * delta * s / (1 - s),  s = sin(theta/2) of the turn,
  delta = ``$11`` junction deviation;
* forward / backward passes limit every junction by what acceleration allows;
* each block is a trapezoid (or triangle) between its entry and exit speeds;
* every pen lift/drop and every pen-up travel starts and ends at rest.
"""
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class MotionLimits:
    accel_xy: float = 1000.0  # mm/s^2  ($120/$121)
    accel_z: float = 500.0  # mm/s^2   ($122)
    max_rate_xy: float = 250.0  # mm/s  ($110/$111)
    max_rate_z: float = 100.0  # mm/s   ($112)
    junction_dev: float = 0.01  # mm    ($11)

    @staticmethod
    def from_profile(profile) -> "MotionLimits":
        snap = (profile.data.get("probed_eeprom_snapshot") or {}) if profile is not None else {}
        mo = profile.motion if profile is not None else {}

        def g(key, default):
            v = snap.get(key)
            return float(v) if v is not None else default

        return MotionLimits(
            accel_xy=min(g("$120", float(mo.get("accel_xy_mm_s2", 1000.0))), g("$121", 1e9)),
            accel_z=g("$122", float(mo.get("accel_z_mm_s2", 500.0))),
            max_rate_xy=min(g("$110", 15000.0), g("$111", 1e9)) / 60.0,
            max_rate_z=g("$112", 6000.0) / 60.0,
            junction_dev=g("$11", float(mo.get("junction_deviation_mm", 0.01))),
        )


def block_time(L: float, v0: float, v1: float, vmax: float, a: float) -> float:
    """Time for one block of length L with entry v0, exit v1, cruise <= vmax, accel a."""
    if L <= 0:
        return 0.0
    vmax = max(vmax, 1e-6)
    v0, v1 = min(v0, vmax), min(v1, vmax)
    d_acc = (vmax * vmax - v0 * v0) / (2 * a)
    d_dec = (vmax * vmax - v1 * v1) / (2 * a)
    if d_acc + d_dec <= L:
        return (vmax - v0) / a + (vmax - v1) / a + (L - d_acc - d_dec) / vmax
    # triangle: peak speed reached mid-block
    vp = math.sqrt(max((2 * a * L + v0 * v0 + v1 * v1) / 2, max(v0, v1) ** 2))
    return max(0.0, (vp - v0) / a) + max(0.0, (vp - v1) / a)


def polyline_time(pts: list[tuple[float, float]], feed_mm_s: float, lim: MotionLimits,
                  feeds: list[float] | None = None) -> float:
    """Pen-down polyline that starts and ends at rest (pen drop / lift around it).

    ``feeds`` (optional, mm/s per segment) lets the feed change inside the run
    (path post-processing slow-downs): every block cruises at its own feed and a
    junction is capped by the slower of its two blocks, as in Grbl's planner."""
    n = len(pts)
    if n < 2:
        return 0.0
    a = lim.accel_xy
    vmax = min(feed_mm_s, lim.max_rate_xy)
    vm = [vmax] * (n - 1) if feeds is None else [min(f, lim.max_rate_xy) for f in feeds]
    lens, dirs = [], []
    for i in range(n - 1):
        dx, dy = pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]
        L = math.hypot(dx, dy)
        lens.append(L)
        dirs.append((dx / L, dy / L) if L > 1e-12 else (0.0, 0.0))
    m = len(lens)
    vj = [0.0] * (m + 1)  # speed at each vertex
    for i in range(1, m):
        (ax, ay), (bx, by) = dirs[i - 1], dirs[i]
        cos_t = -(ax * bx + ay * by)  # GRBL convention: angle between reversed prev and next
        cos_t = max(-1.0, min(1.0, cos_t))
        s = math.sqrt(max(0.0, 0.5 * (1.0 - cos_t)))
        cap = min(vm[i - 1], vm[i])
        if s >= 0.999999:
            vj[i] = cap
        else:
            vj[i] = min(cap, math.sqrt(a * lim.junction_dev * s / (1.0 - s)))
    for i in range(1, m + 1):  # forward pass (acceleration)
        vj[i] = min(vj[i], math.sqrt(vj[i - 1] ** 2 + 2 * a * lens[i - 1]))
    vj[m] = 0.0
    for i in range(m - 1, -1, -1):  # backward pass (deceleration)
        vj[i] = min(vj[i], math.sqrt(vj[i + 1] ** 2 + 2 * a * lens[i]))
    return sum(block_time(lens[i], vj[i], vj[i + 1], vm[i], a) for i in range(m))


def straight_time(L: float, feed_mm_s: float, a: float, vmax_cap: float) -> float:
    return block_time(L, 0.0, 0.0, min(feed_mm_s, vmax_cap), a)
