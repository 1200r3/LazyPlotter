"""Outline glyph -> single-line centre-line strokes.

Pipeline: rasterise the filled outline -> Zhang-Suen thinning (+ staircase
clean-up) -> pixel graph (end points / junction clusters / edges) -> spur
pruning -> straight-through pairing at junctions (a cross becomes two
strokes, a T keeps its bar) -> smoothing + Douglas-Peucker -> end-point
restoration -> stroke direction (left->right, top->bottom) and an
approximate Chinese stroke order.

Works for any outline font with uniform-ish stroke width (Hei / Sans styles
are ideal).  Output strokes are on the shared 1000-UPM, y-down grid.
"""
from __future__ import annotations

import math
from collections import defaultdict

from ..geometry import Point, dist, polyline_length, rdp
from ..raster import Canvas

N8 = [(1, 0), (1, -1), (0, -1), (-1, -1), (-1, 0), (-1, 1), (0, 1), (1, 1)]  # E NE N NW W SW S SE


def rasterize(contours: list[list[Point]], res: int) -> set[tuple[int, int]]:
    c = Canvas(res, res, 255)
    c.fill_polygons(contours, ink=0, rule="nonzero", supersample=2)
    return {(i % res, i // res) for i, v in enumerate(c.px) if v < 128}


def _nb(p, fg):
    x, y = p
    return [(x + dx, y + dy) in fg for dx, dy in N8]


def zhang_suen(fg: set) -> set:
    fg = set(fg)
    while True:
        changed = False
        for step in (0, 1):
            remove = []
            for p in fg:
                x, y = p
                P2 = (x, y - 1) in fg
                P3 = (x + 1, y - 1) in fg
                P4 = (x + 1, y) in fg
                P5 = (x + 1, y + 1) in fg
                P6 = (x, y + 1) in fg
                P7 = (x - 1, y + 1) in fg
                P8 = (x - 1, y) in fg
                P9 = (x - 1, y - 1) in fg
                seq = (P2, P3, P4, P5, P6, P7, P8, P9, P2)
                B = P2 + P3 + P4 + P5 + P6 + P7 + P8 + P9
                if B < 2 or B > 6:
                    continue
                A = sum(1 for i in range(8) if not seq[i] and seq[i + 1])
                if A != 1:
                    continue
                if step == 0 and ((P2 and P4 and P6) or (P4 and P6 and P8)):
                    continue
                if step == 1 and ((P2 and P4 and P8) or (P2 and P6 and P8)):
                    continue
                remove.append(p)
            if remove:
                fg.difference_update(remove)
                changed = True
        if not changed:
            return fg


def remove_staircases(sk: set) -> set:
    """Drop L-corner pixels whose two 4-neighbours are already 8-connected."""
    sk = set(sk)
    changed = True
    while changed:
        changed = False
        for p in sorted(sk):
            x, y = p
            n = (x, y - 1) in sk
            e = (x + 1, y) in sk
            s = (x, y + 1) in sk
            w = (x - 1, y) in sk
            cnt = sum((x + dx, y + dy) in sk for dx, dy in N8)
            if cnt != 2:
                continue
            if (n and e) or (e and s) or (s and w) or (w and n):
                sk.discard(p)
                changed = True
    return sk


class _Graph:
    def __init__(self, sk: set):
        self.sk = sk
        self.deg = {p: sum((p[0] + dx, p[1] + dy) in sk for dx, dy in N8) for p in sk}
        self.node_of: dict = {}
        self.node_pos: dict = {}
        self.node_deg: dict = defaultdict(int)
        self.edges: list[dict] = []
        self._cluster()
        self._trace()

    def nbrs(self, p):
        x, y = p
        return [(x + dx, y + dy) for dx, dy in N8 if (x + dx, y + dy) in self.sk]

    def _cluster(self):
        nid = 0
        special = [p for p in self.sk if self.deg[p] != 2]
        for p in special:
            if p in self.node_of:
                continue
            if self.deg[p] <= 1:
                self.node_of[p] = nid
                self.node_pos[nid] = p
                nid += 1
                continue
            stack, members = [p], []
            self.node_of[p] = nid
            while stack:
                q = stack.pop()
                members.append(q)
                for r in self.nbrs(q):
                    if r not in self.node_of and self.deg[r] >= 3:
                        self.node_of[r] = nid
                        stack.append(r)
            self.node_pos[nid] = (sum(m[0] for m in members) / len(members), sum(m[1] for m in members) / len(members))
            nid += 1
        self.next_id = nid

    def _trace(self):
        used = set()
        for p in list(self.node_of):
            for q in self.nbrs(p):
                if (p, q) in used or self.node_of.get(q) == self.node_of[p]:
                    continue
                path = [p, q]
                used.add((p, q))
                used.add((q, p))
                prev, cur = p, q
                while cur not in self.node_of:
                    cand = [r for r in self.nbrs(cur) if r != prev and (cur, r) not in used]
                    if not cand:
                        break
                    # prefer 4-neighbours to stay on the line
                    cand.sort(key=lambda r: abs(r[0] - cur[0]) + abs(r[1] - cur[1]))
                    nxt = cand[0]
                    used.add((cur, nxt))
                    used.add((nxt, cur))
                    path.append(nxt)
                    prev, cur = cur, nxt
                a = self.node_of[p]
                b = self.node_of.get(cur, None)
                if b is None:
                    b = self.next_id
                    self.next_id += 1
                    self.node_pos[b] = cur
                    self.node_of[cur] = b
                pts = [self.node_pos[a]] + path[1:-1] + [self.node_pos[b]]
                self.edges.append({"a": a, "b": b, "pts": [(float(x), float(y)) for x, y in pts], "alive": True})
                self.node_deg[a] += 1
                self.node_deg[b] += 1
        # pure cycles (no end point, no junction): e.g. an isolated ring
        rest = [p for p in self.sk if p not in self.node_of and not any((p, q) in used for q in self.nbrs(p))]
        seen = set()
        for p in rest:
            if p in seen:
                continue
            loop = [p]
            seen.add(p)
            cur, prev = p, None
            while True:
                cand = [r for r in self.nbrs(cur) if r != prev and r not in seen]
                if not cand:
                    break
                prev, cur = cur, cand[0]
                seen.add(cur)
                loop.append(cur)
            if len(loop) > 3:
                loop.append(loop[0])
                nid = self.next_id
                self.next_id += 1
                self.node_pos[nid] = loop[0]
                self.edges.append({"a": nid, "b": nid, "pts": [(float(x), float(y)) for x, y in loop], "alive": True})
                self.node_deg[nid] += 2


def _direction(pts, from_start: bool, reach: float) -> tuple[float, float]:
    seq = pts if from_start else pts[::-1]
    p0 = seq[0]
    acc = 0.0
    q = seq[-1]
    for i in range(1, len(seq)):
        acc += dist(seq[i - 1], seq[i])
        if acc >= reach:
            q = seq[i]
            break
    dx, dy = q[0] - p0[0], q[1] - p0[1]
    L = math.hypot(dx, dy) or 1.0
    return (dx / L, dy / L)


def _direction_away(pts, from_start: bool, r1: float, r2: float) -> tuple[float, float]:
    """Branch direction measured between arc lengths r1..r2 from the node (ignores junction blobs)."""
    seq = pts if from_start else pts[::-1]
    total = polyline_length(seq)
    if total <= r1 * 1.2:
        return _direction(seq, True, total)
    from ..geometry import point_at_length

    a = point_at_length(seq, min(r1, total))
    b = point_at_length(seq, min(r2, total))
    dx, dy = b[0] - a[0], b[1] - a[1]
    L = math.hypot(dx, dy) or 1.0
    return (dx / L, dy / L)


def _prune_spurs(g: _Graph, spur_len: float, rounds: int = 3) -> None:
    for _ in range(rounds):
        changed = False
        deg = defaultdict(int)
        for e in g.edges:
            if e["alive"]:
                deg[e["a"]] += 1
                deg[e["b"]] += 1
        for e in g.edges:
            if not e["alive"] or e["a"] == e["b"]:
                continue
            L = polyline_length(e["pts"])
            if L < spur_len and ((deg[e["a"]] == 1 and deg[e["b"]] >= 3) or (deg[e["b"]] == 1 and deg[e["a"]] >= 3)):
                e["alive"] = False
                deg[e["a"]] -= 1
                deg[e["b"]] -= 1
                changed = True
        if not changed:
            break


def _contract_short(g: _Graph, max_len: float) -> None:
    """Merge junction clusters joined by a very short edge (two crossings that the
    thinning split apart) so that straight-through pairing sees every branch."""
    while True:
        deg = defaultdict(int)
        for e in g.edges:
            if e["alive"]:
                deg[e["a"]] += 1
                deg[e["b"]] += 1
        target = None
        for e in g.edges:
            if (e["alive"] and e["a"] != e["b"] and deg[e["a"]] >= 3 and deg[e["b"]] >= 3
                    and polyline_length(e["pts"]) <= max_len):
                target = e
                break
        if target is None:
            return
        a, b = target["a"], target["b"]
        target["alive"] = False
        pa, pb = g.node_pos[a], g.node_pos[b]
        merged = ((pa[0] + pb[0]) / 2, (pa[1] + pb[1]) / 2)
        g.node_pos[a] = merged
        for e in g.edges:
            if not e["alive"]:
                continue
            if e["b"] == b:
                e["b"] = a
            if e["a"] == b:
                e["a"] = a
            if e["a"] == a:
                e["pts"][0] = merged
            if e["b"] == a:
                e["pts"][-1] = merged


def _chains(g: _Graph, reach: float, max_turn_deg: float = 42.0) -> list[list[Point]]:
    """Pair edges straight-through at every node and walk the resulting chains.

    ``reach`` is the stroke width in pixels; branch directions are measured
    between 0.8 and 2.2 widths away from the junction."""
    alive = [i for i, e in enumerate(g.edges) if e["alive"]]
    ends = defaultdict(list)  # node -> [(edge_idx, at_start)]
    for i in alive:
        e = g.edges[i]
        ends[e["a"]].append((i, True))
        ends[e["b"]].append((i, False))
    link = {}  # (edge, at_start) -> (edge, at_start)
    cos_lim = -math.cos(math.radians(max_turn_deg))
    for node, lst in ends.items():
        if len(lst) < 2:
            continue
        dirs = {k: _direction_away(g.edges[k[0]]["pts"], k[1], 0.8 * reach, 2.2 * reach) for k in lst}
        if len(lst) == 2:
            a, b = lst
            if a[0] != b[0]:
                link[a] = b
                link[b] = a
            continue
        pairs = []
        for i in range(len(lst)):
            for j in range(i + 1, len(lst)):
                if lst[i][0] == lst[j][0]:
                    continue
                da, db = dirs[lst[i]], dirs[lst[j]]
                cosv = da[0] * db[0] + da[1] * db[1]  # -1 == perfectly straight through
                pairs.append((cosv, lst[i], lst[j]))
        pairs.sort(key=lambda t: t[0])
        taken = set()
        for cosv, a, b in pairs:
            if cosv > cos_lim:
                break
            if a in taken or b in taken:
                continue
            link[a] = b
            link[b] = a
            taken.add(a)
            taken.add(b)
    done = set()
    out = []

    def edge_pts(i, forward):
        pts = g.edges[i]["pts"]
        return pts if forward else pts[::-1]

    for i in alive:
        if i in done:
            continue
        # walk backwards to a chain start
        start_i, start_fwd = i, True
        seen = {i}
        while True:
            back = link.get((start_i, True)) if start_fwd else link.get((start_i, False))
            if back is None or back[0] in seen:
                break
            j, at_start = back
            seen.add(j)
            start_i, start_fwd = j, not at_start
        chain: list[Point] = []
        cur, fwd = start_i, start_fwd
        while cur is not None and cur not in done:
            done.add(cur)
            pts = edge_pts(cur, fwd)
            if chain:
                node = g.edges[cur]["a"] if fwd else g.edges[cur]["b"]
                if len(ends[node]) >= 3 and len(chain) > 1 and len(pts) > 1:
                    chain.pop()  # straight through a junction: drop the junction blob centre
                chain.extend(pts[1:])
            else:
                chain.extend(pts)
            nxt = link.get((cur, False) if fwd else (cur, True))
            if nxt is None:
                break
            cur, fwd = nxt[0], nxt[1]
        out.append(chain)
    return out


def _smooth(pts: list[Point], eps: float) -> list[Point]:
    """Corner-preserving smoothing: light moving average + Douglas-Peucker (no corner cutting)."""
    if len(pts) < 3:
        return list(pts)
    sm = [pts[0]]
    for i in range(1, len(pts) - 1):
        a, b, c = pts[i - 1], pts[i], pts[i + 1]
        sm.append(((a[0] + 2 * b[0] + c[0]) / 4, (a[1] + 2 * b[1] + c[1]) / 4))
    sm.append(pts[-1])
    return rdp(sm, eps)


def _line_intersection(p1, p2, p3, p4):
    d1 = (p2[0] - p1[0], p2[1] - p1[1])
    d2 = (p4[0] - p3[0], p4[1] - p3[1])
    den = d1[0] * d2[1] - d1[1] * d2[0]
    if abs(den) < 1e-9:
        return None
    t = ((p3[0] - p1[0]) * d2[1] - (p3[1] - p1[1]) * d2[0]) / den
    return (p1[0] + t * d1[0], p1[1] + t * d1[1])


def restore_corners(pts: list[Point], width: float) -> list[Point]:
    """Replace the short diagonal that thinning leaves at an L-corner by the true corner."""
    pts = list(pts)
    i = 1
    while i + 2 < len(pts):
        a, b, c, d = pts[i - 1], pts[i], pts[i + 1], pts[i + 2]
        short = dist(b, c)
        l1, l3 = dist(a, b), dist(c, d)
        if short < 1.8 * width and l1 > 1.4 * short and l3 > 1.4 * short:
            v1 = ((b[0] - a[0]) / l1, (b[1] - a[1]) / l1)
            v3 = ((d[0] - c[0]) / l3, (d[1] - c[1]) / l3)
            turn = math.degrees(math.acos(max(-1.0, min(1.0, v1[0] * v3[0] + v1[1] * v3[1]))))
            if turn > 50:
                x = _line_intersection(a, b, c, d)
                if x is not None and dist(x, b) < 2.2 * width and dist(x, c) < 2.2 * width:
                    pts[i:i + 2] = [x]
                    continue
        i += 1
    return pts


def _extend(pts: list[Point], amount: float, at_start: bool) -> list[Point]:
    d = _direction(pts, at_start, amount * 2.5)
    if at_start:
        p = pts[0]
        return [(p[0] - d[0] * amount, p[1] - d[1] * amount)] + pts[1:]
    p = pts[-1]
    return pts[:-1] + [(p[0] - d[0] * amount, p[1] - d[1] * amount)]


def classify(pts: list[Point]) -> str:
    (x0, y0), (x1, y1) = pts[0], pts[-1]
    dx, dy = x1 - x0, y1 - y0
    ang = math.degrees(math.atan2(dy, dx))
    if abs(dx) >= abs(dy) * 1.7:
        return "h"
    if abs(dy) >= abs(dx) * 1.7:
        return "v"
    return "p" if dx * dy < 0 else "n"


def orient(pts: list[Point]) -> list[Point]:
    """Writing direction: horizontals left->right, everything else from the top."""
    kind = classify(pts)
    (x0, y0), (x1, y1) = pts[0], pts[-1]
    if kind == "h":
        return pts if x0 <= x1 else pts[::-1]
    if pts[0] == pts[-1]:
        return pts
    return pts if y0 <= y1 else pts[::-1]


def _poly_min_dist(p: Point, poly: list[Point]) -> float:
    best = float("inf")
    for i in range(len(poly) - 1):
        a, b = poly[i], poly[i + 1]
        dx, dy = b[0] - a[0], b[1] - a[1]
        L2 = dx * dx + dy * dy
        t = 0.0 if L2 == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / L2))
        best = min(best, math.hypot(p[0] - (a[0] + t * dx), p[1] - (a[1] + t * dy)))
    return best


def _meet(a: list[Point], b: list[Point], tol: float) -> bool:
    """True when two strokes cross or one ends on the other (T / L junctions)."""
    from ..geometry import segments_intersect

    for i in range(len(a) - 1):
        for j in range(len(b) - 1):
            if segments_intersect(a[i], a[i + 1], b[j], b[j + 1]):
                return True
    return any(_poly_min_dist(p, b) < tol for p in (a[0], a[-1])) or any(_poly_min_dist(p, a) < tol for p in (b[0], b[-1]))


def stroke_order(strokes: list[list[Point]]) -> list[list[Point]]:
    """Approximate GB stroke order with precedence rules + a stable topological sort.

    * components (left/right or top/bottom parts) are written in reading order;
    * strokes that cross or touch: horizontals first (先横后竖), left-falling
      before right-falling (先撇后捺);
    * strokes that are clearly above / left of each other: top first, then left
      (先上后下, 先左后右);
    * anything undecided follows the start point (top band, then x).
    """
    n = len(strokes)
    if n < 2:
        return strokes
    boxes = [(min(p[0] for p in s), min(p[1] for p in s), max(p[0] for p in s), max(p[1] for p in s)) for s in strokes]
    groups = split_components(boxes)
    kinds = [classify(s) for s in strokes]
    keys = [(groups[i], round(strokes[i][0][1] / 45.0), strokes[i][0][0]) for i in range(n)]

    def decide(i: int, j: int) -> int:
        if groups[i] != groups[j]:
            return 1 if groups[i] < groups[j] else -1
        if _meet(strokes[i], strokes[j], 28.0):
            ki, kj = kinds[i], kinds[j]
            if ki == "h" and kj != "h":
                return 1
            if kj == "h" and ki != "h":
                return -1
            if ki == "p" and kj == "n":
                return 1
            if kj == "p" and ki == "n":
                return -1
        bi, bj = boxes[i], boxes[j]
        if bi[3] < bj[1] + 20:
            return 1
        if bj[3] < bi[1] + 20:
            return -1
        if bi[2] < bj[0] + 20:
            return 1
        if bj[2] < bi[0] + 20:
            return -1
        return 0

    succ = [[] for _ in range(n)]
    indeg = [0] * n
    for i in range(n):
        for j in range(i + 1, n):
            d = decide(i, j)
            if d > 0:
                succ[i].append(j)
                indeg[j] += 1
            elif d < 0:
                succ[j].append(i)
                indeg[i] += 1
    done = [False] * n
    order = []
    while len(order) < n:
        ready = [i for i in range(n) if not done[i] and indeg[i] == 0]
        if not ready:  # cycle: fall back to the start-point key
            ready = [i for i in range(n) if not done[i]]
        k = min(ready, key=lambda i: keys[i])
        done[k] = True
        order.append(k)
        for j in succ[k]:
            indeg[j] -= 1
    return [strokes[i] for i in order]


def split_components(boxes, axis_gap: float = 18.0) -> list[int]:
    """Group strokes into left/right (or top/bottom) components using projection gaps."""
    n = len(boxes)
    if n < 2:
        return [0] * n

    def groups_along(lo_i, hi_i):
        order = sorted(range(n), key=lambda i: boxes[i][lo_i])
        gid = [0] * n
        cur, reach = 0, boxes[order[0]][hi_i]
        for i in order:
            if boxes[i][lo_i] > reach + axis_gap:
                cur += 1
            gid[i] = cur
            reach = max(reach, boxes[i][hi_i])
        return gid, cur + 1

    gx, nx = groups_along(0, 2)
    if nx > 1:
        return gx
    gy, ny = groups_along(1, 3)
    return gy if ny > 1 else [0] * n


def outline_to_centerlines(contours: list[list[Point]], upm: float, ascender: float, *, res: int = 160,
                           box=(80.0, 920.0)) -> tuple[list[list[Point]], dict]:
    """Font-unit outline (y up) -> strokes on the 1000-UPM y-down grid (CJK box ``box``)."""
    s = res / float(upm)
    pix = [[(x * s, (ascender - y) * s) for x, y in c] for c in contours]
    fg = rasterize(pix, res)
    if not fg:
        return [], {"pixels": 0}
    sk = remove_staircases(zhang_suen(fg))
    width_px = len(fg) / max(1.0, len(sk))
    g = _Graph(sk)
    _prune_spurs(g, spur_len=max(3.0, 1.1 * width_px))
    _contract_short(g, max_len=max(3.0, 1.25 * width_px))
    chains = _chains(g, reach=max(3.0, width_px))
    lo, hi = box
    k = (hi - lo) / res
    strokes = []
    for ch in chains:
        if polyline_length(ch) < max(2.0, 0.5 * width_px):
            continue
        sm = restore_corners(_smooth(ch, eps=0.75), width_px)
        closed = dist(ch[0], ch[-1]) < 1.5 and len(ch) > 8
        if not closed:
            sm = _extend(_extend(sm, 0.32 * width_px, True), 0.32 * width_px, False)
        pts = [(lo + x * k, lo + y * k) for x, y in sm]
        strokes.append(orient(pts))
    strokes = stroke_order(strokes)
    info = {"pixels": len(fg), "skeleton": len(sk), "stroke_width_units": round(width_px * k, 1),
            "strokes": len(strokes)}
    return strokes, info
