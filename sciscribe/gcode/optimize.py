"""Path preparation: Douglas-Peucker simplification, near-path merging and
pen-up travel ordering."""
from __future__ import annotations

import math
from bisect import bisect_left, insort
from dataclasses import dataclass

from ..geometry import Point, dedupe, dist, rdp

ORDER_MODES = ("reading", "group-greedy", "greedy", "group-2opt")

# group-2opt local-search budget.  Everything is counted, nothing is timed, so
# the result never depends on machine speed or load.
TWO_OPT_NEIGHBOURS = 8  # candidate endpoints per endpoint (K nearest, same line)
TWO_OPT_MAX_PASSES = 30  # full scans of one line per sweep
TWO_OPT_MAX_SWEEPS = 3  # page sweeps; line boundaries are re-anchored each sweep
TWO_OPT_MOVES_PER_STROKE = 12  # applied improving moves per stroke and sweep (+ 50)
OR_OPT_MAX_LEN = 3  # Or-opt moves chains of 1..3 consecutive strokes


@dataclass
class Path:
    points: list[Point]
    group: int = 0  # ordering window (e.g. text line) - travel is optimised inside a window

    @property
    def start(self) -> Point:
        return self.points[0]

    @property
    def end(self) -> Point:
        return self.points[-1]

    def reversed(self) -> "Path":
        return Path(self.points[::-1], self.group)


def simplify_paths(paths: list[Path], tol: float) -> list[Path]:
    out = []
    for p in paths:
        pts = dedupe(p.points, 1e-4)
        if len(pts) == 1:
            pts = [pts[0], (pts[0][0] + 0.05, pts[0][1])]  # keep dots plottable
        out.append(Path(rdp(pts, tol), p.group))
    return out


def order_paths(paths: list[Path], start: Point = (0.0, 0.0), allow_reverse: bool = True,
                mode: str = "group-greedy", end: Point | None = None, merge_gap: float = 0.0,
                lift_cost_mm: float = 0.0) -> list[Path]:
    """Reduce pen-up travel.

    ``reading``      keep IR (writing) order, only flip strokes when helpful;
    ``group-greedy`` nearest-neighbour inside each group (text line), groups
                     kept in reading order - natural *and* efficient;
    ``greedy``       global nearest-neighbour;
    ``group-2opt``   ``group-greedy`` refined by 2-opt / Or-opt local search
                     inside each group (opt-in, see :func:`_order_group_2opt`).

    ``end`` (where the pen goes after the last path, e.g. the return-home move),
    ``merge_gap`` (the ``merge_near`` gap) and ``lift_cost_mm`` (price of one
    pen lift in mm of travel) are used by ``group-2opt`` only; the other modes
    ignore them and stay exactly as they were.
    """
    if mode not in ORDER_MODES:
        raise ValueError(mode)
    if mode == "group-2opt":
        return _order_group_2opt(paths, start, allow_reverse, end, merge_gap, lift_cost_mm)
    if mode == "reading":
        out, pos = [], start
        for p in paths:
            if allow_reverse and dist(pos, p.end) + 1e-9 < dist(pos, p.start):
                p = p.reversed()
            out.append(p)
            pos = p.end
        return out
    if mode == "greedy":
        groups = [paths]
    else:
        groups, cur, last = [], [], None
        for p in paths:
            if last is not None and p.group != last:
                groups.append(cur)
                cur = []
            cur.append(p)
            last = p.group
        if cur:
            groups.append(cur)
    out, pos = [], start
    for grp in groups:
        remaining = list(grp)
        while remaining:
            best_i, best_rev, best_d = 0, False, float("inf")
            for i, p in enumerate(remaining):
                d = dist(pos, p.start)
                if d < best_d:
                    best_i, best_rev, best_d = i, False, d
                if allow_reverse:
                    d2 = dist(pos, p.end)
                    if d2 < best_d:
                        best_i, best_rev, best_d = i, True, d2
            p = remaining.pop(best_i)
            if best_rev:
                p = p.reversed()
            out.append(p)
            pos = p.end
    return out


def _order_group_2opt(paths: list[Path], start: Point, allow_reverse: bool, end: Point | None,
                      merge_gap: float = 0.0, lift_cost_mm: float = 0.0) -> list[Path]:
    """``group-greedy`` + 2-opt / Or-opt, groups (text lines) kept in reading order.

    Objective: pen-up travel + ``lift_cost_mm`` per pen lift, where a hop of at
    most ``merge_gap`` between two strokes costs no lift (``merge_near`` will
    join them with the pen down).  The greedy order is the starting tour and
    every applied move strictly lowers the objective of the *whole page*: each
    line is optimised as an open path from the previous line's exit to the next
    line's entry (or ``end`` after the last line), so the line's first stroke is
    free and the jump between lines is part of the cost.  If the result still
    has more pen-up travel than ``group-greedy`` (possible only when lifts are
    priced), ``group-greedy`` is returned instead.  Strokes are only reordered
    and - if ``allow_reverse`` - reversed, never edited.
    """
    greedy = order_paths(paths, start, allow_reverse, "group-greedy")
    groups: list[list[Path]] = []
    for p in greedy:  # the contiguous runs group-greedy used (it keeps them intact)
        if groups and groups[-1][-1].group == p.group:
            groups[-1].append(p)
        else:
            groups.append([p])
    lines = [_LineTour(grp) for grp in groups]
    for _ in range(TWO_OPT_MAX_SWEEPS):
        gained, pos = 0.0, start
        for k, line in enumerate(lines):
            last = k + 1 == len(lines)
            nxt = end if last else lines[k + 1].first_point()
            gained += line.improve(pos, nxt, allow_reverse, merge_gap, lift_cost_mm, s_is_ink=k > 0, e_is_ink=not last)
            pos = line.last_point()
        if gained <= 1e-6:
            break
    out = [p for line in lines for p in line.paths()]

    def travel(seq: list[Path]) -> float:
        return travel_length(seq, start) + (dist(seq[-1].end, end) if seq and end is not None else 0.0)

    return out if travel(out) <= travel(greedy) + 1e-9 else greedy


def _knn(xs: list[float], ys: list[float], m: int, queries: list[int], k: int) -> dict[int, list]:
    """K nearest stroke endpoints (ids ``0..m-1``, endpoint ``e`` belongs to stroke ``e >> 1``).

    Returns ``{query: [(distance, endpoint), ...]}`` sorted by distance; a stroke
    endpoint never lists itself or the other end of its own stroke.  Sweep along
    the wider axis of the line, so it is ~O(m * k) for line-shaped groups.
    """
    if max(xs[:m]) - min(xs[:m]) >= max(ys[:m]) - min(ys[:m]):
        key, other = xs, ys
    else:
        key, other = ys, xs
    order = sorted(range(m), key=lambda e: (key[e], e))
    keys = [key[e] for e in order]
    rank = {e: r for r, e in enumerate(order)}
    out = {}
    for q in queries:
        kq, oq = key[q], other[q]
        if q < m:
            lo, hi, own = rank[q] - 1, rank[q] + 1, q ^ 1
        else:
            hi = bisect_left(keys, kq)
            lo, own = hi - 1, -1
        best: list[tuple[float, int]] = []
        while True:
            gl = kq - keys[lo] if lo >= 0 else math.inf
            gh = keys[hi] - kq if hi < m else math.inf
            if gl <= gh:
                g, e = gl, (order[lo] if lo >= 0 else -1)
            else:
                g, e = gh, order[hi]
            if g == math.inf or (len(best) == k and g * g >= best[-1][0]):
                break
            if gl <= gh:
                lo -= 1
            else:
                hi += 1
            if e == own:
                continue
            d2 = (key[e] - kq) ** 2 + (other[e] - oq) ** 2
            if len(best) < k:
                insort(best, (d2, e))
            elif (d2, e) < best[-1]:
                insort(best, (d2, e))
                best.pop()
        out[q] = [(math.sqrt(d2), e) for d2, e in best]
    return out


class _LineTour:
    """One line (group) of strokes in a mutable order: ``seq`` lists stroke
    indices, stroke ``t`` is entered at endpoint ``2t + rev[t]`` and left at
    ``2t + 1 - rev[t]`` (endpoint ``2t`` = ``grp[t].start``).  The K-nearest
    endpoint lists depend on the geometry only, so they are built once."""

    def __init__(self, grp: list[Path]) -> None:
        self.grp = grp
        n = len(grp)
        self.xs = [c for p in grp for c in (p.start[0], p.end[0])]
        self.ys = [c for p in grp for c in (p.start[1], p.end[1])]
        self.nb = _knn(self.xs, self.ys, 2 * n, list(range(2 * n)), TWO_OPT_NEIGHBOURS) if n > 1 else \
            {e: [] for e in range(2 * n)}
        self.seq = list(range(n))
        self.rev = [0] * n

    def first_point(self) -> Point:
        t = self.seq[0]
        e = 2 * t + self.rev[t]
        return (self.xs[e], self.ys[e])

    def last_point(self) -> Point:
        t = self.seq[-1]
        e = 2 * t + 1 - self.rev[t]
        return (self.xs[e], self.ys[e])

    def paths(self) -> list[Path]:
        return [self.grp[t].reversed() if self.rev[t] else self.grp[t] for t in self.seq]

    def improve(self, s: Point, e_pt: Point | None, allow_reverse: bool, gap: float, lam: float,
                s_is_ink: bool, e_is_ink: bool) -> float:
        """2-opt / Or-opt on the open path from ``s`` through the line to
        ``e_pt`` (``None`` = free end); ``s`` / ``e_pt`` are ink endpoints
        (mergeable) when ``s_is_ink`` / ``e_is_ink``.  Returns the objective
        saved (> 0) or 0.0 with the order left untouched."""
        n = len(self.grp)
        if n < 2 and not allow_reverse:
            return 0.0
        return _improve_line(self, n, s, e_pt, allow_reverse, gap, lam, s_is_ink, e_is_ink)


def _improve_line(line: _LineTour, n: int, s: Point, e_pt: Point | None, allow_reverse: bool, gap: float,
                  lam: float, s_is_ink: bool, e_is_ink: bool) -> float:
    # Endpoint ids: 0..2n-1 strokes, sid = the fixed start, eid = the fixed end
    # (-1 when free).  Edge cost: length, minus ``lam`` when it is a mergeable
    # hop (<= gap between two ink endpoints).  First-improvement local search.
    hyp = math.hypot
    sid = 2 * n
    xs = line.xs + [s[0]]
    ys = line.ys + [s[1]]
    eid = -1  # -1: free end, edge cost 0
    if e_pt is not None:
        eid = 2 * n + 1
        xs.append(e_pt[0])
        ys.append(e_pt[1])
    no_merge = {sid} if not s_is_ink else set()
    if eid >= 0 and not e_is_ink:
        no_merge.add(eid)
    seq, rev = line.seq[:], line.rev[:]
    pos = [0] * n
    for k, t in enumerate(seq):
        pos[t] = k
    nb = dict(line.nb)
    for q in (sid, eid) if eid >= 0 else (sid,):
        nb[q] = sorted((hyp(xs[q] - xs[e], ys[q] - ys[e]), e) for e in range(2 * n))[:TWO_OPT_NEIGHBOURS]
    eps = 1e-9

    def cd(a: int, b: int, dd: float) -> float:  # edge cost from its length
        if dd <= gap and lam and a not in no_merge and b not in no_merge:
            return dd - lam  # pen stays down: no lift, no travel move
        return dd

    def c(a: int, b: int) -> float:
        return 0.0 if b < 0 else cd(a, b, hyp(xs[a] - xs[b], ys[a] - ys[b]))

    def prev_exit(i: int) -> int:
        if i == 0:
            return sid
        t = seq[i - 1]
        return 2 * t + 1 - rev[t]

    def next_entry(j: int) -> int:
        if j == n - 1:
            return eid
        t = seq[j + 1]
        return 2 * t + rev[t]

    def cost() -> float:
        total, prev = 0.0, sid
        for t in seq:
            total += c(prev, 2 * t + rev[t])
            prev = 2 * t + 1 - rev[t]
        return total + c(prev, eid)

    def reverse(i: int, j: int) -> None:  # 2-opt: reverse positions i..j and flip each stroke
        seq[i:j + 1] = seq[i:j + 1][::-1]
        for k in range(i, j + 1):
            t = seq[k]
            pos[t] = k
            rev[t] ^= 1

    def move(i: int, ln: int, after: int, flip: bool) -> None:  # Or-opt: re-insert seq[i:i+ln] after stroke `after`
        seg = seq[i:i + ln]
        del seq[i:i + ln]
        if flip:
            seg.reverse()
            for t in seg:
                rev[t] ^= 1
        at = 0 if after < 0 else (pos[after] + 1 if pos[after] < i else pos[after] - ln + 1)
        seq[at:at] = seg
        for k in range(min(i, at), max(i, at) + ln):
            pos[seq[k]] = k

    # Neighbour-list rule: an improving move needs a new edge cheaper than the
    # edge it replaces, so a scan stops at the first candidate that is longer
    # than both that edge and the merge gap (lists are sorted by distance).
    def try_2opt(i: int) -> bool:
        t = seq[i]
        a = prev_exit(i)
        ft = 2 * t + rev[t]
        c1 = c(a, ft)
        for da, e in nb[a]:  # new edge a -> (old exit of u), u at j >= i
            if da > gap and da >= c1 - eps:
                break
            u = e >> 1
            if (e & 1) == rev[u]:
                continue
            j = pos[u]
            if j < i:
                continue
            b = next_entry(j)
            if cd(a, e, da) + c(ft, b) - c1 - c(e, b) < -eps:
                reverse(i, j)
                return True
        if eid < 0:  # free end: reverse the whole tail
            last = seq[-1]
            if c(a, 2 * last + 1 - rev[last]) - c1 < -eps:
                reverse(i, n - 1)
                return True
        b = next_entry(i)
        if b < 0:
            return False
        et = 2 * t + 1 - rev[t]
        c2 = c(et, b)
        for db, e in nb[b]:  # new edge (old entry of u) -> b, u at k <= i
            if db > gap and db >= c2 - eps:
                break
            u = e >> 1
            if (e & 1) != rev[u]:
                continue
            k = pos[u]
            if k > i:
                continue
            a2 = prev_exit(k)
            if c(a2, et) + cd(e, b, db) - c(a2, e) - c2 < -eps:
                reverse(k, i)
                return True
        return False

    def try_oropt(i: int, ln: int) -> bool:
        if i + ln > n:
            return False
        f_t, l_t = seq[i], seq[i + ln - 1]
        a, b = prev_exit(i), next_entry(i + ln - 1)
        f, l = 2 * f_t + rev[f_t], 2 * l_t + 1 - rev[l_t]
        gain = c(a, f) + c(l, b) - c(a, b)  # saved by cutting the chain out
        if gain <= eps:
            return False
        for df, e in nb[f]:
            if df > gap and df >= gain - eps:
                break
            u = e >> 1
            q = pos[u]
            if i <= q < i + ln:
                continue
            if (e & 1) != rev[u]:  # e = exit of u: insert after u as is
                if q != i - 1:
                    y = next_entry(q)
                    if cd(e, f, df) + c(l, y) - c(e, y) - gain < -eps:
                        move(i, ln, u, False)
                        return True
            elif allow_reverse and q != i + ln:  # e = entry of u: insert before u, flipped
                x = prev_exit(q)
                if c(x, l) + cd(f, e, df) - c(x, e) - gain < -eps:
                    move(i, ln, seq[q - 1] if q > 0 else -1, True)
                    return True
        for dl, e in nb[l]:
            if dl > gap and dl >= gain - eps:
                break
            u = e >> 1
            q = pos[u]
            if i <= q < i + ln:
                continue
            if (e & 1) == rev[u]:  # e = entry of u: insert before u as is
                if q != i + ln:
                    x = prev_exit(q)
                    if c(x, f) + cd(l, e, dl) - c(x, e) - gain < -eps:
                        move(i, ln, seq[q - 1] if q > 0 else -1, False)
                        return True
            elif allow_reverse and q != i - 1:  # e = exit of u: insert after u, flipped
                y = next_entry(q)
                if cd(e, l, dl) + c(f, y) - c(e, y) - gain < -eps:
                    move(i, ln, u, True)
                    return True
        if i > 0:  # in front of the line (right after the previous line's exit)
            y = 2 * seq[0] + rev[seq[0]]
            if c(sid, f) + c(l, y) - c(sid, y) - gain < -eps:
                move(i, ln, -1, False)
                return True
            if allow_reverse and c(sid, l) + c(f, y) - c(sid, y) - gain < -eps:
                move(i, ln, -1, True)
                return True
        return False

    before = cost()
    budget = TWO_OPT_MOVES_PER_STROKE * n + 50
    moves = 0
    for _ in range(TWO_OPT_MAX_PASSES):
        improved = False
        for i in range(n):
            if allow_reverse and try_2opt(i):
                improved, moves = True, moves + 1
            for ln in range(1, OR_OPT_MAX_LEN + 1):
                if try_oropt(i, ln):
                    improved, moves = True, moves + 1
            if moves >= budget:
                break
        if not improved or moves >= budget:
            break
    after = cost()
    if after >= before - 1e-9:  # nothing gained (or float noise): keep the line untouched
        return 0.0
    line.seq, line.rev = seq, rev
    return before - after


def merge_near(paths: list[Path], gap: float) -> list[Path]:
    """Join consecutive paths whose end/start are closer than ``gap`` (pen stays down)."""
    if not paths:
        return []
    out = [Path(list(paths[0].points), paths[0].group)]
    for p in paths[1:]:
        if dist(out[-1].end, p.start) <= gap:
            out[-1].points.extend(p.points if dist(out[-1].end, p.start) > 1e-6 else p.points[1:])
        else:
            out.append(Path(list(p.points), p.group))
    return out


def travel_length(paths: list[Path], start: Point = (0.0, 0.0)) -> float:
    total, pos = 0.0, start
    for p in paths:
        total += dist(pos, p.start)
        pos = p.end
    return total
