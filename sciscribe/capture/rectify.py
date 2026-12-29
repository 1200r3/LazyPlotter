"""Phone photo of a 4-marker sheet -> top-down page image + accuracy report (UI-020).

Reuses :mod:`sciscribe.vision`: the pure-Python fiducial detector (the
markers printed by ``sciscribe markers`` / :func:`~sciscribe.vision.marker_sheet_svg`),
the normalised-DLT homography and the inverse-mapping rectifier.  When OpenCV
with ``cv2.aruco`` is installed and fewer than four sciscribe markers are
found, real ArUco ``DICT_4X4_50`` ids 0-3 are tried as well.

Large photos are decimated to at most :data:`DETECT_MAX_SIDE` pixels before
detection; the reported marker corners and the homography refer to the
*original* image pixels.
"""
from __future__ import annotations

import math
import time

from ..vision.homography import matmul
from ..vision.markers import PageLayout, detect_markers, fit_page, rectify
from .imageio import CaptureUnavailable, ImageDecodeError, decode_gray, downscale  # noqa: F401

DETECT_MAX_SIDE = 1600
MIN_MARKERS = 3
GOOD_ERROR_MM = 0.5


class MarkerError(ValueError):
    """Too few corner markers were found in the photo."""

    def __init__(self, message: str, found: list[int]):
        super().__init__(message)
        self.found = found


def _aruco_markers(canvas):  # pragma: no cover - only with opencv-contrib installed
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
    except ImportError:
        return []
    if not hasattr(cv2, "aruco"):
        return []
    from ..vision.markers import detect_markers_cv2

    arr = np.frombuffer(bytes(canvas.px), dtype=np.uint8).reshape(canvas.height, canvas.width)
    try:
        return detect_markers_cv2(arr)
    except Exception:  # noqa: BLE001 - detector API differences between OpenCV versions
        return []


def rectify_photo(image_bytes: bytes, page_mm=(210.0, 297.0), *, marker_mm: float = 18.0, inset_mm: float = 8.0,
                  px_per_mm: float = 2.0, max_side: int = DETECT_MAX_SIDE) -> dict:
    """Detect the 4 corner markers, fit the page homography and render a top-down preview.

    Returns ``preview_png`` (bytes, grayscale, ``px_per_mm``), ``markers``
    (id, corners in original image px, bit errors), ``markers_found``,
    ``reprojection_error_mm`` (RMS of the marker-corner residuals on the page),
    ``max_error_mm``, ``page_mm``, ``image_px``, ``homography_px_to_mm``,
    ``decoder``, ``detector``, ``seconds`` and ``warnings``.

    Raises :class:`ImageDecodeError` (not an image / too large),
    :class:`CaptureUnavailable` (JPEG etc. without OpenCV or Pillow) and
    :class:`MarkerError` (fewer than :data:`MIN_MARKERS` markers)."""
    t0 = time.perf_counter()
    pw, ph = float(page_mm[0]), float(page_mm[1])
    if not (20 <= pw <= 2000 and 20 <= ph <= 2000):
        raise ValueError(f"page size {pw} x {ph} mm out of range")
    if not (5 <= marker_mm <= 100 and 0 <= inset_mm <= 100 and 2 * (marker_mm + inset_mm) < min(pw, ph)):
        raise ValueError("marker size / inset do not fit the page")
    canvas, info = decode_gray(image_bytes, max_side=max_side)
    small, f = downscale(canvas, max_side)
    # canvas px -> original px (continuous coordinates, pixel centres at +0.5)
    s = info["scale"]
    a = s * f
    b = -(f - 1) / 2.0 * s
    layout = PageLayout(width=pw, height=ph, size=float(marker_mm), inset=float(inset_mm))
    markers = detect_markers(small)
    detector = "sciscribe"
    if len(markers) < 4:
        alt = _aruco_markers(small)
        if len(alt) > len(markers):
            markers, detector = alt, "aruco"
    found = [m.id for m in markers]
    if len(markers) < MIN_MARKERS:
        raise MarkerError(f"found {len(markers)} of the 4 corner markers ({found}); photograph the whole sheet "
                          "flat, in good light, with all four corner markers visible", found)
    warnings = []
    if len(markers) < 4:
        missing = sorted(set(range(4)) - set(found))
        warnings.append(f"only {len(markers)} of 4 markers found (missing {missing}); accuracy is reduced")
    fit = fit_page(markers, layout)
    if fit.rms_mm > GOOD_ERROR_MM:
        warnings.append(f"reprojection error {fit.rms_mm:.2f} mm > {GOOD_ERROR_MM} mm: the sheet may be curved "
                        "or the photo blurred; retake it")
    flat = rectify(small, fit, layout, px_per_mm=px_per_mm)
    S = [[1.0 / a, 0.0, -b / a], [0.0, 1.0 / a, -b / a], [0.0, 0.0, 1.0]]  # original px -> canvas px
    H = matmul(fit.H, S)
    k = H[2][2] if abs(H[2][2]) > 1e-12 else 1.0
    H = [[v / k for v in row] for row in H]
    out_markers = [{"id": m.id, "bit_errors": m.bit_errors,
                    "corners_px": [[round(a * x + b, 2), round(a * y + b, 2)] for x, y in m.corners]}
                   for m in markers]
    return {
        "preview_png": flat.to_png_bytes(),
        "preview_px_per_mm": px_per_mm,
        "markers": out_markers,
        "markers_found": found,
        "reprojection_error_mm": round(fit.rms_mm, 4),
        "max_error_mm": round(fit.max_mm, 4),
        "page_mm": [pw, ph],
        "image_px": info["image_px"],
        "detect_px": [small.width, small.height],
        "homography_px_to_mm": [[float(f"{v:.10g}") for v in row] for row in H],
        "decoder": info["decoder"],
        "detector": detector,
        "seconds": round(time.perf_counter() - t0, 3),
        "warnings": warnings,
    }


def page_point(result: dict, x_px: float, y_px: float) -> tuple[float, float]:
    """Map an original-image pixel position to page mm with a :func:`rectify_photo` result."""
    H = result["homography_px_to_mm"]
    w = H[2][0] * x_px + H[2][1] * y_px + H[2][2]
    if abs(w) < 1e-12 or not math.isfinite(w):
        raise ValueError("point at infinity")
    return ((H[0][0] * x_px + H[0][1] * y_px + H[0][2]) / w, (H[1][0] * x_px + H[1][1] * y_px + H[1][2]) / w)
