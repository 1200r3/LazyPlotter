"""A tiny path language for authoring single-line (centre-line) glyphs.

Coordinates are absolute font units on the shared 1000-UPM grid (y grows
downwards, baseline at y=820).  Commands::

    M x y                 start a new stroke (pen up -> pen down)
    L x y [x y ...]       straight segments
    Q cx cy x y           quadratic Bezier
    C c1x c1y c2x c2y x y cubic Bezier
    O cx cy rx ry a0 a1   elliptical arc, angles in degrees (0 = +x, 90 = +y/down);
                          a0 > a1 runs counter-clockwise on screen.  The arc
                          continues the current stroke only when it directly
                          follows ``M`` or starts where the stroke ends;
                          otherwise it starts a new stroke.
    D x y                 a dot at (x, y): a small hooked press (~0.06 em, see
                          :func:`dot_stroke`), always its own stroke
    Z                     line back to the first point of the current stroke

Example (the letter "b")::

    "M 100 150 L 100 820 C 120 560 200 400 270 400 ..."
"""
from __future__ import annotations

import math
import re

from ..geometry import Point, dist, flatten_arc, flatten_cubic, flatten_quad

_TOKEN = re.compile(r"[MLQCODZmlqcodz]|-?\d+(?:\.\d+)?")
ARITY = {"M": 2, "L": 2, "Q": 4, "C": 6, "O": 6, "D": 2, "Z": 0}
DOT_SIZE = 64.0  # font units: extent of a "dot" press (a real gel-pen dot, not a pin prick)
DOT_LEN = DOT_SIZE  # backwards-compatible name


def dot_stroke(x: float, y: float, size: float = DOT_SIZE) -> list[Point]:
    """A pen dot as a firm gel-pen press: a tiny, almost closed loop round (x, y).

    A dot used to be a 2-point tap ~11 units (~0.09 mm) long; after the style
    layer's endpoint jitter and the tapered gel-pen outline it rendered as a
    sliver of "dust" (QA-010 defect B).  The loop has diameter size / 2 (with
    the pen width the ink is ~0.08 em across), every renderer fills it as a
    solid round blob, it stays round under the style jitter (start and end
    coincide, so the style layer treats it as closed: no length jitter, no exit
    flick that would turn a decimal point into a 、), and the plotter makes a
    real pen-down move instead of a pin prick."""
    r = 0.25 * size
    n = 10
    return [(x + r * math.cos(math.radians(200 + 345 * k / n)), y + r * math.sin(math.radians(200 + 345 * k / n)))
            for k in range(n + 1)]


class PathSyntaxError(ValueError):
    pass


def parse(path: str, tol: float = 2.5) -> list[list[Point]]:
    """Parse a path string into a list of polylines (font units)."""
    tokens = _TOKEN.findall(path)
    strokes: list[list[Point]] = []
    cur: list[Point] | None = None
    i = 0
    cmd = None
    last_was_move = False
    while i < len(tokens):
        tok = tokens[i]
        if tok.isalpha():
            cmd = tok.upper()
            i += 1
            if cmd == "Z":
                if cur and len(cur) > 1:
                    cur.append(cur[0])
                last_was_move = False
                continue
        if cmd is None:
            raise PathSyntaxError(f"path must start with a command: {path[:40]!r}")
        n = ARITY[cmd]
        args = tokens[i:i + n]
        if len(args) < n or any(a.isalpha() for a in args):
            raise PathSyntaxError(f"command {cmd} needs {n} numbers near token {i}: {path[:60]!r}")
        v = [float(a) for a in args]
        i += n
        if cmd == "M":
            cur = [(v[0], v[1])]
            strokes.append(cur)
            cmd = "L"  # implicit lineto after moveto, like SVG
            last_was_move = True
            continue
        was_move = last_was_move
        last_was_move = False
        if cmd == "D":
            x, y = v
            strokes.append(dot_stroke(x, y))
            cur = None
        elif cur is None and cmd != "O":
            raise PathSyntaxError(f"{cmd} without a current point: {path[:60]!r}")
        elif cmd == "L":
            cur.append((v[0], v[1]))
        elif cmd == "Q":
            cur.extend(flatten_quad(cur[-1], (v[0], v[1]), (v[2], v[3]), tol))
        elif cmd == "C":
            cur.extend(flatten_cubic(cur[-1], (v[0], v[1]), (v[2], v[3]), (v[4], v[5]), tol))
        elif cmd == "O":
            arc = flatten_arc(v[0], v[1], v[2], v[3], v[4], v[5], tol)
            if cur is not None and dist(cur[-1], arc[0]) < 1.5:
                cur.extend(arc[1:])
            elif cur is not None and was_move:
                if len(cur) == 1:
                    cur[0] = arc[0]
                    cur.extend(arc[1:])
                else:
                    cur.extend(arc)
            else:
                cur = list(arc)
                strokes.append(cur)
    return [s for s in strokes if len(s) >= 2]
