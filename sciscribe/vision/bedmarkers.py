"""Extended pure-Python marker code book for permanent bed fiducials (ALIGN-010).

The page markers keep their ids 0..3 and their exact bit patterns from
:data:`sciscribe.vision.markers.CODES` (that module is not touched, so the
4-marker page detector behaves exactly as before).  Bed fiducials use ids
4..15 from :data:`BED_CODES`.

:data:`BED_CODES` was produced by :func:`search_codes` - a deterministic greedy
scan of all 65 536 4x4 patterns in ascending order - and is frozen here as
literals.  Rules for every code in :data:`EXTENDED_CODES`:

* 6..10 black inner cells (no nearly empty / nearly full squares);
* it differs from its own 90/180/270 degree rotations in >= 6 bits;
* it differs from every rotation of every other code in >= 6 bits.

So a decoder that accepts <= 2 wrong bits never confuses two ids or two
orientations.  ``tests/test_bed_align.py`` re-checks the rules and that the
search still reproduces the frozen table.

With OpenCV, real ArUco ``DICT_4X4_50`` markers can be used instead (same
numeric ids, different printed patterns): see ``ArucoDetector`` in
:mod:`sciscribe.vision.bedalign`.
"""
from __future__ import annotations

import math

from ..raster import Canvas
from .homography import apply, find_homography
from .markers import CODES, Marker, _bits, _components, _hull, _quad_from_hull, _refine, _rot, otsu

PAGE_IDS: tuple[int, ...] = tuple(sorted(CODES))

BED_CODES: dict[int, str] = {
    4: "0000000010011111",
    5: "0000000101101011",
    6: "0000001011100101",
    7: "0000011110001001",
    8: "0000011111111110",
    9: "0001010110100111",
    10: "0001100010101001",
    11: "0001110000001110",
    12: "0001110111011011",
    13: "0010111010111011",
    14: "0011001111111001",
    15: "0101000111001101",
}
BED_IDS: tuple[int, ...] = tuple(sorted(BED_CODES))
EXTENDED_CODES: dict[int, str] = {**CODES, **BED_CODES}

MIN_DISTANCE = 6
BLACK_RANGE = (6, 10)


def _as_int(bits) -> int:
    return int("".join(str(b) for b in bits), 2)


def _rotations(bits) -> list[int]:
    out, b = [], tuple(bits)
    for _ in range(4):
        out.append(_as_int(b))
        b = _rot(b)
    return out


def _popcount(v: int) -> int:
    return bin(v).count("1")


def search_codes(base: dict[int, str] | None = None, count: int = 12, min_distance: int = MIN_DISTANCE,
                 black_range: tuple[int, int] = BLACK_RANGE) -> dict[int, str]:
    """Deterministic greedy search: scan 0..65535 ascending, keep a pattern when it obeys the rules
    (see the module docstring) against ``base`` and everything kept so far.  New ids follow ``base``."""
    base = dict(CODES if base is None else base)
    taken = [r for code in base.values() for r in _rotations(_bits(code))]
    out: dict[int, str] = {}
    next_id = max(base) + 1 if base else 0
    for v in range(1 << 16):
        if len(out) >= count:
            break
        code = format(v, "016b")
        bits = _bits(code)
        if not black_range[0] <= sum(bits) <= black_range[1]:
            continue
        rots = _rotations(bits)
        if min(_popcount(rots[0] ^ rots[k]) for k in (1, 2, 3)) < min_distance:
            continue
        if any(_popcount(r ^ t) < min_distance for r in rots for t in taken):
            continue
        out[next_id] = code
        next_id += 1
        taken.extend(rots)
    return out


def code_distances(codes: dict[int, str]) -> int:
    """Smallest bit distance between any two (code, rotation) pairs, self-rotations included."""
    seen = [(mid, r) for mid, code in codes.items() for r in _rotations(_bits(code))]
    best = 16
    for i in range(len(seen)):
        for j in range(i + 1, len(seen)):
            best = min(best, _popcount(seen[i][1] ^ seen[j][1]))
    return best


# ---------------------------------------------------------------- drawing
def black_cells(code: str) -> list[tuple[int, int]]:
    """(row, col) of every black cell of the 6x6 marker (outer ring + inner bits)."""
    bits = _bits(code)
    return [(r, c) for r in range(6) for c in range(6)
            if r in (0, 5) or c in (0, 5) or bits[(r - 1) * 4 + (c - 1)] == 1]


def marker_polygons(mid: int, centre: tuple[float, float], size: float, angle_rad: float = 0.0,
                    codes: dict[int, str] | None = None) -> list[list[tuple[float, float]]]:
    """Black cells of marker ``mid`` as squares, centred on ``centre``, edge ``size``, turned by ``angle_rad``.

    Corner order of the whole marker matches :class:`~sciscribe.vision.markers.Marker` (TL TR BR BL in the
    marker's own frame), so a detector reports the corners in the same order."""
    code = (codes or EXTENDED_CODES)[mid]
    cell = size / 6.0
    c, s = math.cos(angle_rad), math.sin(angle_rad)
    cx, cy = centre

    def pt(u, v):
        x, y = (u - 3.0) * cell, (v - 3.0) * cell
        return (cx + c * x - s * y, cy + s * x + c * y)

    return [[pt(col, r), pt(col + 1, r), pt(col + 1, r + 1), pt(col, r + 1)] for r, col in black_cells(code)]


def bed_markers_svg(ids=BED_IDS[:8], size_mm: float = 16.0, quiet_mm: float | None = None) -> str:
    """Printable SVG (A4) with bed fiducials: each marker on a white sticker with a quiet zone and four
    ticks pointing at its centre (helps to glue it and to jog the carriage over the centre)."""
    quiet = size_mm / 4.0 if quiet_mm is None else quiet_mm
    pitch = size_mm + 2 * quiet + 12.0
    cols = max(1, int((210.0 - 20.0) // pitch))
    out = ["<svg xmlns='http://www.w3.org/2000/svg' width='210mm' height='297mm' viewBox='0 0 210 297'>"
           "<rect width='100%' height='100%' fill='#fff'/>",
           f"<text x='105' y='12' text-anchor='middle' font-size='3.5' font-family='sans-serif'>sciscribe bed "
           f"fiducials - print at 100% - markers {size_mm:g} mm - keep the white border</text>"]
    for k, mid in enumerate(ids):
        if mid not in EXTENDED_CODES or mid in PAGE_IDS:
            raise ValueError(f"bed fiducial ids must be in {BED_IDS[0]}..{BED_IDS[-1]} (got {mid})")
        x0 = 10.0 + (k % cols) * pitch + quiet
        y0 = 22.0 + (k // cols) * pitch + quiet
        cx, cy = x0 + size_mm / 2, y0 + size_mm / 2
        out.append(f"<rect x='{x0 - quiet:.3f}' y='{y0 - quiet:.3f}' width='{size_mm + 2 * quiet:.3f}' "
                   f"height='{size_mm + 2 * quiet:.3f}' fill='none' stroke='#999' stroke-width='0.2'/>")
        for poly in marker_polygons(mid, (cx, cy), size_mm):
            (ax, ay), _, (bx, by), _ = poly
            out.append(f"<rect x='{ax:.3f}' y='{ay:.3f}' width='{bx - ax:.3f}' height='{by - ay:.3f}' fill='#000'/>")
        h = size_mm / 2 + quiet
        for dx, dy in ((0, -1), (1, 0), (0, 1), (-1, 0)):
            out.append(f"<line x1='{cx + dx * h:.3f}' y1='{cy + dy * h:.3f}' x2='{cx + dx * (h + 4):.3f}' "
                       f"y2='{cy + dy * (h + 4):.3f}' stroke='#000' stroke-width='0.3'/>")
        out.append(f"<text x='{cx:.3f}' y='{cy + h + 8:.3f}' text-anchor='middle' font-size='3' "
                   f"font-family='sans-serif'>id {mid}</text>")
    out.append("</svg>")
    return "\n".join(out)


# --------------------------------------------------------------- detection
def _decode_with(c: Canvas, quad, thr: int, codes: dict[int, str], max_bit_errors: int = 2):
    """Same sampling as markers._decode, against an arbitrary code book."""
    Hc = find_homography([(0, 0), (6, 0), (6, 6), (0, 6)], quad, refine=False)
    samples = []
    for r in range(6):
        row = []
        for col in range(6):
            x, y = apply(Hc, (col + 0.5, r + 0.5))
            row.append(1 if c.sample_bilinear(x - 0.5, y - 0.5) <= thr else 0)
        samples.append(row)
    border = samples[0] + samples[5] + [samples[i][0] for i in range(6)] + [samples[i][5] for i in range(6)]
    if sum(border) < len(border) - 2:
        return None
    bits = tuple(samples[r][col] for r in range(1, 5) for col in range(1, 5))
    best = None
    for mid, code in codes.items():
        ref = _bits(code)
        for rot in range(4):
            err = sum(a != b for a, b in zip(bits, ref))
            if best is None or err < best[2]:
                best = (mid, rot, err)
            ref = _rot(ref)
    if best and best[2] <= max_bit_errors:
        return best
    return None


def detect_markers_ext(c: Canvas, codes: dict[int, str] | None = None, min_area: int = 120,
                       max_frac: float = 0.05) -> list[Marker]:
    """:func:`~sciscribe.vision.markers.detect_markers` with a selectable code book (default: ids 0..15)."""
    codes = EXTENDED_CODES if codes is None else codes
    thr = otsu(c)
    W = c.width
    found: dict[int, Marker] = {}
    for comp in _components(c, thr, min_area, int(max_frac * c.width * c.height)):
        sset = set(comp)
        pts = [(i % W, i // W) for i in comp]
        boundary = [(x + 0.5, y + 0.5) for (x, y), i in zip(pts, comp)
                    if (i - 1) not in sset or (i + 1) not in sset or (i - W) not in sset or (i + W) not in sset]
        quad = _quad_from_hull(_hull([(x + 0.5, y + 0.5) for x, y in pts]))
        if quad is None:
            continue
        sides = [math.hypot(quad[k][0] - quad[(k + 1) % 4][0], quad[k][1] - quad[(k + 1) % 4][1]) for k in range(4)]
        if min(sides) < 8 or max(sides) / max(min(sides), 1e-6) > 2.5:
            continue
        quad = _refine(quad, boundary)
        dec = _decode_with(c, quad, thr, codes)
        if dec is None:
            continue
        mid, rot, err = dec
        ordered = quad[rot:] + quad[:rot] if rot else quad
        m = Marker(mid, [(float(x), float(y)) for x, y in ordered], err)
        if mid not in found or err < found[mid].bit_errors:
            found[mid] = m
    return [found[k] for k in sorted(found)]
