"""Synthetic skewed 'phone photo' of a marker page + end-to-end accuracy report."""
from __future__ import annotations

import math
import time

from ..raster import Canvas
from .homography import Mat, apply, find_homography, inv3, matmul
from .markers import PageLayout, detect_markers, draw_page_markers, fit_page


def make_page(layout: PageLayout, px_per_mm: float) -> tuple[Canvas, list[tuple[float, float]]]:
    """White page with the 4 markers and a grid of test crosses (returns the cross centres in mm)."""
    c = Canvas(int(round(layout.width * px_per_mm)), int(round(layout.height * px_per_mm)), 250)
    draw_page_markers(c, layout, px_per_mm)
    pts = []
    for gy in range(7):
        for gx in range(5):
            x = 35 + gx * (layout.width - 70) / 4
            y = 45 + gy * (layout.height - 90) / 6
            pts.append((x, y))
            k = px_per_mm
            c.line((x * k - 6, y * k), (x * k + 6, y * k), 1.5, 40)
            c.line((x * k, y * k - 6), (x * k, y * k + 6), 1.5, 40)
    return c, pts


def camera_homography(src_w: float, src_h: float, out_w: int, out_h: int, rotation_deg: float = 12.0,
                      keystone: float = 0.16, shear: float = 0.05) -> Mat:
    """Page px -> photo px: a tilted camera (keystone), slight shear and an in-plane rotation."""
    m = 0.08
    top_w = 1.0 - keystone
    quad = [(out_w * (m + keystone / 2 * (1 - 2 * m)) + shear * out_w, out_h * m),
            (out_w * (1 - m - keystone / 2 * (1 - 2 * m)) + shear * out_w, out_h * (m + 0.03)),
            (out_w * (1 - m), out_h * (1 - m)),
            (out_w * m, out_h * (1 - m - 0.02))]
    del top_w
    H = find_homography([(0, 0), (src_w, 0), (src_w, src_h), (0, src_h)], quad, refine=False)
    r = math.radians(rotation_deg)
    cx, cy = out_w / 2, out_h / 2
    R = [[math.cos(r), -math.sin(r), cx - cx * math.cos(r) + cy * math.sin(r)],
         [math.sin(r), math.cos(r), cy - cx * math.sin(r) - cy * math.cos(r)],
         [0, 0, 1]]
    RH = matmul(R, H)
    # like a person framing the shot: keep the whole sheet inside the photo with a small margin
    pts = [apply(RH, c) for c in ((0, 0), (src_w, 0), (src_w, src_h), (0, src_h))]
    bx0, by0 = min(p[0] for p in pts), min(p[1] for p in pts)
    bx1, by1 = max(p[0] for p in pts), max(p[1] for p in pts)
    margin = 0.03 * min(out_w, out_h)
    k = min(1.0, (out_w - 2 * margin) / (bx1 - bx0), (out_h - 2 * margin) / (by1 - by0))
    tx = out_w / 2 - k * (bx0 + bx1) / 2
    ty = out_h / 2 - k * (by0 + by1) / 2
    return matmul([[k, 0, tx], [0, k, ty], [0, 0, 1]], RH)


def warp(src: Canvas, H: Mat, out_w: int, out_h: int, background: int = 90) -> Canvas:
    Hi = inv3(H)
    out = Canvas(out_w, out_h, background)
    W, Hh = src.width, src.height
    for y in range(out_h):
        row = y * out_w
        for x in range(out_w):
            sx, sy = apply(Hi, (x + 0.5, y + 0.5))
            if 0 <= sx < W and 0 <= sy < Hh:
                out.px[row + x] = int(src.sample_bilinear(sx - 0.5, sy - 0.5))
    return out


def selftest(px_per_mm: float = 2.4, rotation_deg: float = 12.0, keystone: float = 0.16,
             out_size: tuple[int, int] = (560, 760), layout: PageLayout | None = None, save_prefix=None) -> dict:
    layout = layout or PageLayout()
    t0 = time.time()
    page, test_pts = make_page(layout, px_per_mm)
    Hcam = camera_homography(page.width, page.height, out_size[0], out_size[1], rotation_deg, keystone)
    photo = warp(page, Hcam, *out_size)
    t1 = time.time()
    markers = detect_markers(photo)
    fit = fit_page(markers, layout)
    t2 = time.time()
    errs = []
    for x, y in test_pts:
        img = apply(Hcam, (x * px_per_mm, y * px_per_mm))
        X, Y = fit.to_page(img)
        errs.append(math.hypot(X - x, Y - y))
    report = {
        "markers_found": [m.id for m in markers],
        "marker_bit_errors": [m.bit_errors for m in markers],
        "marker_corner_rms_mm": round(fit.rms_mm, 4),
        "marker_corner_max_mm": round(fit.max_mm, 4),
        "test_points": len(test_pts),
        "test_point_max_error_mm": round(max(errs), 4),
        "test_point_mean_error_mm": round(sum(errs) / len(errs), 4),
        "pass_threshold_mm": 0.5,
        "passed": max(errs) < 0.5 and len(markers) == 4,
        "photo_px": list(out_size),
        "page_px_per_mm": px_per_mm,
        "rotation_deg": rotation_deg,
        "keystone": keystone,
        "seconds_render": round(t1 - t0, 2),
        "seconds_detect_fit": round(t2 - t1, 2),
    }
    if save_prefix:
        photo.save_png(f"{save_prefix}_photo.png")
    return report
