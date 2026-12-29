"""Vision closed loop: rectified photo of a written page  <->  the IR that was sent.

1. ink mask of the rectified photo (dark pixels; ruling and the four marker
   squares are ignored);
2. two-pass chamfer distance transform that also propagates the *nearest ink
   pixel* (pure Python, ~1 s for an A4 page at 2 px/mm);
3. robust affine ICP: IR ink points (resampled every ``step_mm``) are matched
   to their nearest photo ink pixel, a 6-parameter affine is refitted with
   outlier rejection, repeated until it settles;
4. report: residual error per IR point before/after the fit, ink the machine
   missed (IR far from any photo ink) and extra ink (photo ink far from the
   IR), the fitted offset / per-axis scale / rotation / shear and what they
   suggest for the machine profile (**advice only - nothing is written to
   the controller**);
5. SVG heat map: faded photo underneath, IR segments coloured by error.

Conventions: page millimetres, y down (same as the IR).  The fitted affine maps
*IR -> where the ink actually landed*.
"""
from __future__ import annotations

import base64
import math
from dataclasses import dataclass, field

from ..geometry import resample
from ..ir import INK
from ..raster import Canvas
from .markers import PageLayout, otsu

INF = 1e18


def ink_mask(img: Canvas, px_per_mm: float, layout: PageLayout | None = None, max_threshold: int = 150,
             marker_pad_mm: float = 2.0) -> bytearray:
    """1 = ink.  Threshold = Otsu capped at ``max_threshold`` (keeps pale ruling out)."""
    thr = min(otsu(img), max_threshold)
    W, H = img.width, img.height
    mask = bytearray(W * H)
    px = img.px
    for i in range(W * H):
        if px[i] < thr:
            mask[i] = 1
    if layout is not None:
        for mid in range(4):
            x, y = layout.marker_origin(mid)
            x0 = max(0, int((x - marker_pad_mm) * px_per_mm))
            y0 = max(0, int((y - marker_pad_mm) * px_per_mm))
            x1 = min(W, int(math.ceil((x + layout.size + marker_pad_mm) * px_per_mm)))
            y1 = min(H, int(math.ceil((y + layout.size + marker_pad_mm) * px_per_mm)))
            for yy in range(y0, y1):
                mask[yy * W + x0:yy * W + x1] = bytes(x1 - x0)
    return mask


def nearest_map(mask: bytearray, W: int, H: int) -> tuple[list[float], list[int]]:
    """Chamfer (1, sqrt 2) distance in px and index of the nearest ink pixel (-1 when none)."""
    n = W * H
    dist = [0.0 if mask[i] else INF for i in range(n)]
    near = [i if mask[i] else -1 for i in range(n)]
    d2 = math.sqrt(2.0)

    def relax(i, j, w):
        if near[j] >= 0 and dist[j] + w < dist[i]:
            dist[i] = dist[j] + w
            near[i] = near[j]

    for y in range(H):
        row = y * W
        for x in range(W):
            i = row + x
            if dist[i] == 0.0:
                continue
            if x > 0:
                relax(i, i - 1, 1.0)
            if y > 0:
                relax(i, i - W, 1.0)
                if x > 0:
                    relax(i, i - W - 1, d2)
                if x + 1 < W:
                    relax(i, i - W + 1, d2)
    for y in range(H - 1, -1, -1):
        row = y * W
        for x in range(W - 1, -1, -1):
            i = row + x
            if dist[i] == 0.0:
                continue
            if x + 1 < W:
                relax(i, i + 1, 1.0)
            if y + 1 < H:
                relax(i, i + W, 1.0)
                if x + 1 < W:
                    relax(i, i + W + 1, d2)
                if x > 0:
                    relax(i, i + W - 1, d2)
    return dist, near


def fit_affine(src: list[tuple[float, float]], dst: list[tuple[float, float]]) -> list[float]:
    """Least-squares affine [a, b, c, d, e, f]: x' = a x + b y + c, y' = d x + e y + f."""
    sxx = sxy = syy = sx = sy = 0.0
    n = float(len(src))
    bx = [0.0, 0.0, 0.0]
    by = [0.0, 0.0, 0.0]
    for (x, y), (u, v) in zip(src, dst):
        sxx += x * x
        sxy += x * y
        syy += y * y
        sx += x
        sy += y
        bx[0] += x * u
        bx[1] += y * u
        bx[2] += u
        by[0] += x * v
        by[1] += y * v
        by[2] += v
    from .homography import solve_linear

    M = [[sxx, sxy, sx], [sxy, syy, sy], [sx, sy, n]]
    a, b, c = solve_linear([r[:] for r in M], bx)
    d, e, f = solve_linear([r[:] for r in M], by)
    return [a, b, c, d, e, f]


def apply_affine(A: list[float], p: tuple[float, float]) -> tuple[float, float]:
    return (A[0] * p[0] + A[1] * p[1] + A[2], A[3] * p[0] + A[4] * p[1] + A[5])


def decompose(A: list[float], centre: tuple[float, float]) -> dict:
    """Offset (at ``centre``), per-axis scale, rotation and shear of an affine."""
    a, b, d, e = A[0], A[1], A[3], A[4]
    sx = math.hypot(a, d)
    rot = math.atan2(d, a)
    shear = (a * b + d * e) / (sx * sx) if sx else 0.0
    sy = (a * e - b * d) / sx if sx else 0.0
    cx, cy = apply_affine(A, centre)
    return {"offset_x_mm": cx - centre[0], "offset_y_mm": cy - centre[1], "scale_x": sx, "scale_y": sy,
            "rotation_deg": math.degrees(rot), "shear": shear}


@dataclass
class CompareResult:
    affine: list[float]
    params: dict
    before_mm: list[float]  # per IR sample: distance to nearest photo ink, raw
    after_mm: list[float]  # ... after removing the fitted affine
    samples: list[tuple[float, float, int]]  # (x, y, stroke index) of the IR samples
    missing_frac: float
    extra_frac: float
    inliers: int
    iterations: int
    advice: list[str] = field(default_factory=list)

    def summary(self) -> dict:
        def stats(v):
            if not v:
                return {}
            s = sorted(v)
            return {"mean": round(sum(s) / len(s), 3), "p95": round(s[int(0.95 * (len(s) - 1))], 3),
                    "max": round(s[-1], 3)}

        return {"samples": len(self.samples), "error_before_mm": stats(self.before_mm),
                "error_after_fit_mm": stats(self.after_mm),
                "fit": {k: round(v, 5 if k.startswith("scale") or k == "shear" else 3) for k, v in self.params.items()},
                "missing_ink_frac": round(self.missing_frac, 4), "extra_ink_frac": round(self.extra_frac, 4),
                "inliers": self.inliers, "iterations": self.iterations, "advice": self.advice}


def compare_photo_to_page(img: Canvas, page, px_per_mm: float, layout: PageLayout | None = None,
                          step_mm: float = 0.5, max_match_mm: float = 2.5, iters: int = 60,
                          missing_mm: float = 1.0, profile=None) -> CompareResult:
    """``img`` must be the rectified photo (page mm * ``px_per_mm`` = px), e.g. from :func:`rectify`."""
    W, H = img.width, img.height
    mask = ink_mask(img, px_per_mm, layout)
    dist, near = nearest_map(mask, W, H)
    k = 1.0 / px_per_mm

    samples: list[tuple[float, float, int]] = []
    for si, s in enumerate(page.strokes):
        if s.kind != INK or not s.points:
            continue
        pts = resample(s.points, step_mm) if len(s.points) > 1 else list(s.points)
        samples.extend((x, y, si) for x, y in pts)
    if not samples:
        raise ValueError("page has no ink to compare")

    def lookup(p):
        x, y = int(p[0] * px_per_mm), int(p[1] * px_per_mm)
        if not (0 <= x < W and 0 <= y < H):
            return INF, None
        i = y * W + x
        j = near[i]
        if j < 0:
            return INF, None
        return dist[i] * k, ((j % W + 0.5) * k, (j // W + 0.5) * k)

    A = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0]
    before = [min(lookup((x, y))[0], 99.0) for x, y, _ in samples]
    gate = max_match_mm
    inl = 0
    it = 0
    for it in range(1, iters + 1):
        src, dst = [], []
        for x, y, _ in samples:
            q = apply_affine(A, (x, y))
            d, hit = lookup(q)
            if hit is not None and d <= gate:
                src.append((x, y))
                dst.append(hit)
        if len(src) < 12:
            break
        newA = fit_affine(src, dst)
        delta = max(abs(u - v) for u, v in zip(newA, A))
        A = newA
        inl = len(src)
        gate = max(4 * step_mm / 2, 0.8 * gate)  # tighten the gate as the fit improves
        if delta < 1e-5:
            break
    after = [min(lookup(apply_affine(A, (x, y)))[0], 99.0) for x, y, _ in samples]

    # extra ink: photo ink pixels far from the (fitted) IR
    ir = Canvas(W, H, 255)
    for s in page.strokes:
        if s.kind == INK and len(s.points) > 1:
            ir.polyline([(apply_affine(A, p)[0] * px_per_mm, apply_affine(A, p)[1] * px_per_mm) for p in s.points],
                        1.0, 0)
    irmask = bytearray(1 if v < 128 else 0 for v in ir.px)
    idist, _ = nearest_map(irmask, W, H)
    ink_px = [i for i in range(W * H) if mask[i]]
    extra = sum(1 for i in ink_px if idist[i] * k > missing_mm) / max(1, len(ink_px))
    missing = sum(1 for v in after if v > missing_mm) / len(after)

    xs = [x for x, _, _ in samples]
    ys = [y for _, y, _ in samples]
    centre = ((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2)
    params = decompose(A, centre)
    res = CompareResult(A, params, before, after, samples, missing, extra, inl, it)
    res.advice = calibration_advice(params, profile)
    return res


def calibration_advice(p: dict, profile=None, tol_scale: float = 0.003, tol_mm: float = 0.3,
                       tol_deg: float = 0.2) -> list[str]:
    """Human-readable suggestions (Chinese + English); never applied automatically."""
    out = []
    swap = bool(profile.coords.get("swap_xy")) if profile is not None else False
    for axis in ("x", "y"):
        s = p[f"scale_{axis}"]
        if abs(s - 1.0) > tol_scale:
            mach = {"x": "Y", "y": "X"}[axis] if swap else axis.upper()
            out.append(f"页面 {axis} 方向实际尺寸是指令的 {s:.4f} 倍 → 机器 {mach} 轴 steps/mm 建议 ×{1 / s:.4f}"
                       f"（GRBL 请人工核对 ${'100' if mach == 'X' else '101'}，本工具不写 EEPROM） / page {axis} scale {s:.4f}: "
                       f"machine {mach} steps/mm x{1 / s:.4f}")
    dx, dy = p["offset_x_mm"], p["offset_y_mm"]
    if math.hypot(dx, dy) > tol_mm:
        out.append(f"整体偏移 ({dx:+.2f}, {dy:+.2f}) mm → 编译时 `sciscribe gcode --offset {-dx:.2f},{-dy:.2f}` 抵消，或重新对零 / "
                   f"global offset: compensate with page offset ({-dx:+.2f}, {-dy:+.2f}) mm or re-zero")
    if abs(p["rotation_deg"]) > tol_deg:
        out.append(f"整页旋转 {p['rotation_deg']:+.2f}° → 多半是纸放歪了，请对齐纸边 / page rotated: square the paper")
    if abs(p["shear"]) > 0.004:
        out.append(f"剪切 {p['shear']:+.4f} → X/Y 轴不垂直（龙门歪斜），需机械调整 / shear: gantry not square")
    if not out:
        out.append("几何误差在容差内，无需调整 / geometry within tolerance")
    return out


def _rgb_png(W: int, H: int, rgb: bytearray) -> bytes:
    import struct
    import zlib

    raw = bytearray()
    for y in range(H):
        raw.append(0)
        raw.extend(rgb[y * W * 3:(y + 1) * W * 3])

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", W, H, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 6)) + chunk(b"IEND", b""))


def error_colour(e: float) -> str:
    """0 mm green -> 0.5 mm yellow -> >=1 mm red."""
    t = max(0.0, min(1.0, e / 1.0))
    if t < 0.5:
        r, g = int(510 * t), 170
    else:
        r, g = 255, int(170 * (1 - (t - 0.5) * 2))
    return f"#{r:02x}{g:02x}20"


def heatmap_svg(img: Canvas, res: CompareResult, page, px_per_mm: float, use_fit: bool = False,
                title: str = "sciscribe photo vs IR") -> str:
    """Faded photo + IR samples coloured by error (raw, or after removing the fitted affine)."""
    W, H = img.width, img.height
    rgb = bytearray(W * H * 3)
    for i, v in enumerate(img.px):
        f = 255 - (255 - v) * 0.35  # fade
        rgb[3 * i] = rgb[3 * i + 1] = rgb[3 * i + 2] = int(f)
    b64 = base64.b64encode(_rgb_png(W, H, rgb)).decode("ascii")
    errs = res.after_mm if use_fit else res.before_mm
    pw, ph = page.width, page.height
    panel = 32.0
    out = [f"<svg xmlns='http://www.w3.org/2000/svg' width='{pw:.1f}mm' height='{ph + panel:.1f}mm' "
           f"viewBox='0 {-panel:.1f} {pw:.1f} {ph + panel:.1f}'>",
           f"<rect x='0' y='{-panel}' width='{pw}' height='{ph + panel}' fill='#fff'/>",
           f"<image x='0' y='0' width='{W / px_per_mm:.2f}' height='{H / px_per_mm:.2f}' href='data:image/png;base64,{b64}'/>"]
    by_colour: dict[str, list[str]] = {}
    prev = None
    for (x, y, si), e in zip(res.samples, errs):
        if prev is not None and prev[2] == si:
            c = error_colour(e)
            by_colour.setdefault(c, []).append(f"M{prev[0]:.2f} {prev[1]:.2f}L{x:.2f} {y:.2f}")
        prev = (x, y, si)
    for c, segs in sorted(by_colour.items()):
        out.append(f"<path fill='none' stroke='{c}' stroke-width='0.45' stroke-linecap='round' d='{''.join(segs)}'/>")
    s = res.summary()
    eb, ea, fit = s["error_before_mm"], s["error_after_fit_mm"], s["fit"]
    lines = [f"{title} - colour = {'residual after fit' if use_fit else 'raw'} error (green 0, yellow 0.5, red >= 1 mm)",
             f"raw mean {eb.get('mean')} / p95 {eb.get('p95')} mm | after affine fit mean {ea.get('mean')} / p95 {ea.get('p95')} mm"
             f" | missing ink {100 * s['missing_ink_frac']:.1f}% | extra ink {100 * s['extra_ink_frac']:.1f}%",
             f"fit: offset ({fit['offset_x_mm']:+.2f}, {fit['offset_y_mm']:+.2f}) mm, scale x {fit['scale_x']:.4f}, "
             f"y {fit['scale_y']:.4f}, rotation {fit['rotation_deg']:+.2f} deg, shear {fit['shear']:+.4f}"]
    for i, t in enumerate(lines):
        t = t.replace("&", "&amp;").replace("<", "&lt;")
        out.append(f"<text x='4' y='{-panel + 6 + i * 6.5:.1f}' font-size='{4.0 if i == 0 else 3.4}' "
                   f"font-family='sans-serif' fill='#222'>{t}</text>")
    for i in range(11):
        out.append(f"<rect x='{14 + i * 5:.1f}' y='-7.2' width='5' height='3' fill='{error_colour(i / 10)}'/>")
    out.append("<text x='4' y='-4.6' font-size='2.8' font-family='sans-serif'>0 mm</text>")
    out.append("<text x='70.5' y='-4.6' font-size='2.8' font-family='sans-serif'>&gt;= 1 mm</text>")
    out.append("</svg>")
    return "\n".join(out) + "\n"


def synthetic_written_photo(page, px_per_mm: float, affine: list[float], layout: PageLayout | None = None,
                            pen_mm: float = 0.45, drop_every: int = 0, blot: tuple[float, float] | None = None) -> Canvas:
    """Rectified 'photo' of the page as a machine with geometric error ``affine`` would write it."""
    c = Canvas(int(page.width * px_per_mm), int(page.height * px_per_mm), 248)
    if layout is not None:
        from .markers import draw_page_markers

        draw_page_markers(c, layout, px_per_mm)
    n = 0
    for s in page.strokes:
        pts = [apply_affine(affine, p) if s.kind == INK else p for p in s.points]
        pts = [(x * px_per_mm, y * px_per_mm) for x, y in pts]
        if s.kind == INK:
            n += 1
            if drop_every and n % drop_every == 0:
                continue
            c.polyline(pts, max(1.0, pen_mm * px_per_mm), 35)
        else:
            c.polyline(pts, 1.0, 205)  # pale ruling
    if blot:
        x, y = blot
        for r in range(1, int(1.5 * px_per_mm)):
            c.polyline([((x * px_per_mm) + r * math.cos(a / 8 * math.pi), (y * px_per_mm) + r * math.sin(a / 8 * math.pi))
                        for a in range(17)], 1.0, 30)
    return c
