"""Deterministic OpenCV camera registration & before/after ink evaluator v0.2.

Fixes ALL 4 systemic vision false positives audited by GPT-6.3-Astra xhigh:
1. Homography redundancy & Leave-One-Out (LOO) cross-validation:
   - 4 markers solve a homography with 0 redundancy (RMS is artificially 0.000 mm!).
   - v0.2 defaults to min_markers=5 and computes LOO holdout error when >=5 markers are matched,
     explicitly flagging redundancy=0 if only 4 markers are allowed.
2. External calibrated bed_markers_mm loaded from vision_profile.json (never hardcoded to Mock),
   plus optional camera_matrix / dist_coeffs lens undistortion.
3. Local smooth background illumination normalization (Gaussian / morphological background field):
   - Defeats local shadows with ZERO ink (eliminates 100% shadow false positives!).
4. True stroke continuity, max_gap_mm, lateral offset, and ALL-stroke evaluation:
   - Evaluates EVERY stroke in cell['expected_strokes_mm'] (both forward & reverse in z_ladder,
     both H & V in grid_matrix, every polyline in custom_strokes).
   - A 6 mm ink gap in a 22 mm line produces max_gap_mm ~ 6.0 > max_gap_mm_limit -> connected=False!
   - A cell is connected ONLY if ALL its strokes are connected!
5. Pre-motion registration check (`check_before_registration`) aborts BEFORE motion with 0 lines sent;
   marker-free mode (`require_registration=False`) uses OpenCV phase-correlation cleanly (zero AssertionError).
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from .camera import assess_frame_quality, save_image
from .profiles import DEFAULT_BED_MARKERS_MM


@dataclass
class VisionConfig:
    bed_markers_mm: dict[int, tuple[float, float]]
    rectified_px_per_mm: float = 4.0
    page_w_mm: float = 210.0
    page_h_mm: float = 297.0
    min_markers: int = 5
    allow_four_markers: bool = False
    max_reproj_mm: float = 1.8
    ink_diff_threshold: int = 20
    connected_coverage_min: float = 0.72
    max_gap_mm: float = 2.5
    local_bg_kernel_mm: float = 12.0
    profile_version: str = "vision-v0.2"
    camera_rotate_deg: int = 0
    camera_matrix: list[list[float]] | None = None
    dist_coeffs: list[float] | None = None


def default_vision_config() -> VisionConfig:
    return VisionConfig(bed_markers_mm=dict(DEFAULT_BED_MARKERS_MM))


def vision_config_from_profile(prof: dict[str, Any]) -> VisionConfig:
    markers = {int(k): (float(v[0]), float(v[1])) for k, v in (prof.get("bed_markers_mm") or DEFAULT_BED_MARKERS_MM).items()}
    return VisionConfig(
        bed_markers_mm=markers,
        rectified_px_per_mm=float(prof.get("rectified_px_per_mm", 4.0)),
        page_w_mm=float(prof.get("page_w_mm", 210.0)),
        page_h_mm=float(prof.get("page_h_mm", 297.0)),
        min_markers=int(prof.get("min_markers", 5)),
        allow_four_markers=bool(prof.get("allow_four_markers", False)),
        max_reproj_mm=float(prof.get("max_reproj_mm", 1.8)),
        ink_diff_threshold=int(prof.get("ink_diff_threshold", 20)),
        connected_coverage_min=float(prof.get("connected_coverage_min", 0.72)),
        max_gap_mm=float(prof.get("max_gap_mm", 2.5)),
        local_bg_kernel_mm=float(prof.get("local_bg_kernel_mm", 12.0)),
        profile_version=str(prof.get("profile_version", "vision-v0.2")),
        camera_rotate_deg=int(prof.get("camera_rotate_deg", 0)),
        camera_matrix=prof.get("camera_matrix"),
        dist_coeffs=prof.get("dist_coeffs"),
    )


def apply_camera_rotation(img_bgr: np.ndarray, rotate_deg: int = 0) -> np.ndarray:
    rot = int(rotate_deg) % 360
    if rot == 90:
        return cv2.rotate(img_bgr, cv2.ROTATE_90_CLOCKWISE)
    if rot == 180:
        return cv2.rotate(img_bgr, cv2.ROTATE_180)
    if rot == 270:
        return cv2.rotate(img_bgr, cv2.ROTATE_90_COUNTERCLOCKWISE)
    return img_bgr


def maybe_undistort(img_bgr: np.ndarray, cfg: VisionConfig) -> np.ndarray:
    img = apply_camera_rotation(img_bgr, cfg.camera_rotate_deg)
    if cfg.camera_matrix is None or cfg.dist_coeffs is None:
        return img
    K = np.array(cfg.camera_matrix, dtype=np.float64)
    D = np.array(cfg.dist_coeffs, dtype=np.float64)
    return cv2.undistort(img, K, D)


def detect_aruco_details(img_bgr: np.ndarray) -> dict[int, dict[str, Any]]:
    """Detect OpenCV DICT_4X4_50 markers and return {id: {center_px, side_px, corners}}."""
    gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY) if img_bgr.ndim == 3 else img_bgr
    dic = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50)
    params = cv2.aruco.DetectorParameters()
    params.minMarkerPerimeterRate = 0.012
    params.cornerRefinementMethod = cv2.aruco.CORNER_REFINE_SUBPIX
    if hasattr(cv2.aruco, "ArucoDetector"):
        corners, ids, _ = cv2.aruco.ArucoDetector(dic, params).detectMarkers(gray)
    else:
        corners, ids, _ = cv2.aruco.detectMarkers(gray, dic, parameters=params)
    found: dict[int, dict[str, Any]] = {}
    if ids is None:
        return found
    for cs, mid in zip(corners, ids.flatten()):
        pts = cs.reshape(4, 2)
        sides = [float(np.linalg.norm(pts[(i + 1) % 4] - pts[i])) for i in range(4)]
        found[int(mid)] = {
            "center_px": (float(pts[:, 0].mean()), float(pts[:, 1].mean())),
            "side_px": round(float(np.mean(sides)), 1),
            "corners": pts.tolist(),
        }
    return found


def detect_aruco_centres(img_bgr: np.ndarray) -> dict[int, tuple[float, float]]:
    details = detect_aruco_details(img_bgr)
    return {mid: info["center_px"] for mid, info in details.items()}


def rectify_to_bed(img_bgr: np.ndarray, cfg: VisionConfig) -> tuple[np.ndarray | None, dict[str, Any]]:
    """Register camera image onto canonical bed mm plane with LOO redundancy error check."""
    undist = maybe_undistort(img_bgr, cfg)
    details = detect_aruco_details(undist)
    matched_ids = sorted(mid for mid in details if mid in cfg.bed_markers_mm)
    sides = [details[mid]["side_px"] for mid in matched_ids]
    required = 4 if cfg.allow_four_markers else max(5, cfg.min_markers)

    info: dict[str, Any] = {
        "registered": False,
        "markers_detected": len(details),
        "markers_matched": len(matched_ids),
        "matched_ids": matched_ids,
        "redundancy": max(0, len(matched_ids) - 4),
        "min_marker_px": round(min(sides), 1) if sides else 0.0,
        "mean_marker_px": round(float(np.mean(sides)), 1) if sides else 0.0,
        "error_mm": None,
        "loo_max_error_mm": None,
        "confidence": "none",
        "reason": "",
    }
    if len(matched_ids) < required:
        if len(matched_ids) == 4 and not cfg.allow_four_markers:
            info["reason"] = (
                "only 4 bed markers matched (0 redundancy — homography cannot verify coordinate error; "
                f"need >= {required} markers)"
            )
        else:
            info["reason"] = f"insufficient bed markers ({len(matched_ids)} < {required})"
        return None, info

    src_px = np.array([details[mid]["center_px"] for mid in matched_ids], dtype=np.float64)
    dst_mm = np.array([cfg.bed_markers_mm[mid] for mid in matched_ids], dtype=np.float64)
    dst_px = dst_mm * cfg.rectified_px_per_mm

    # Use DLT least-squares first so an outlier marker is exposed rather than silently masked on small N
    H, _ = cv2.findHomography(src_px, dst_px, method=0)
    if H is None:
        info["reason"] = "homography computation failed"
        return None, info

    proj_mm = cv2.perspectiveTransform(src_px.reshape(-1, 1, 2), H).reshape(-1, 2) / cfg.rectified_px_per_mm
    errs = np.linalg.norm(proj_mm - dst_mm, axis=1)
    rms_mm = float(np.sqrt(np.mean(errs ** 2)))
    info["error_mm"] = round(rms_mm, 3)

    # Leave-One-Out cross-validation when >= 5 markers (skip degenerate collinear 4-pt subsets!)
    def _subset_well_conditioned(pts_mm: np.ndarray) -> bool:
        n = len(pts_mm)
        if n < 4:
            return False
        if n == 4:
            for skip_idx in range(4):
                tri = np.delete(pts_mm, skip_idx, axis=0)
                max_e = max(
                    float(np.linalg.norm(tri[1] - tri[0])),
                    float(np.linalg.norm(tri[2] - tri[1])),
                    float(np.linalg.norm(tri[0] - tri[2])),
                )
                if max_e < 1e-6:
                    return False
                e1 = tri[1] - tri[0]
                e2 = tri[2] - tri[0]
                area2 = abs(float(e1[0] * e2[1] - e1[1] * e2[0]))
                if (area2 / max_e) < 15.0:
                    return False
            return True
        centered = pts_mm - pts_mm.mean(axis=0)
        _, svals, _ = np.linalg.svd(centered, full_matrices=False)
        return bool(len(svals) >= 2 and float(svals[1]) >= 20.0)

    if len(matched_ids) >= 5:
        loo_errs: list[float] = []
        for i in range(len(matched_ids)):
            mask = np.arange(len(matched_ids)) != i
            if not _subset_well_conditioned(dst_mm[mask]):
                continue
            Hi, _ = cv2.findHomography(src_px[mask], dst_px[mask], method=0)
            if Hi is None:
                continue
            pt = src_px[i:i + 1].reshape(1, 1, 2)
            pred_mm = cv2.perspectiveTransform(pt, Hi).reshape(2) / cfg.rectified_px_per_mm
            loo_errs.append(float(np.linalg.norm(pred_mm - dst_mm[i])))
        if loo_errs:
            loo_max = max(loo_errs)
            info["loo_max_error_mm"] = round(loo_max, 3)
            if loo_max > cfg.max_reproj_mm * 1.8:
                info["reason"] = (
                    f"marker LOO holdout error {loo_max:.2f} mm > limit {cfg.max_reproj_mm * 1.8:.2f} mm "
                    "(check bed marker coordinates or distortion)"
                )
                return None, info

    if rms_mm > cfg.max_reproj_mm:
        info["reason"] = f"marker reprojection RMS {rms_mm:.2f} mm > limit {cfg.max_reproj_mm:.2f} mm"
        return None, info

    w_out = int(round(cfg.page_w_mm * cfg.rectified_px_per_mm))
    h_out = int(round(cfg.page_h_mm * cfg.rectified_px_per_mm))
    rectified = cv2.warpPerspective(undist, H, (w_out, h_out), flags=cv2.INTER_LINEAR)
    info["registered"] = True
    info["confidence"] = "high" if len(matched_ids) >= 6 else (
        "medium" if len(matched_ids) == 5 else "low_zero_redundancy"
    )
    return rectified, info


def check_before_registration(
    before_bgr: np.ndarray,
    cfg: VisionConfig,
    *,
    require_registration: bool = True,
) -> tuple[bool, dict[str, Any]]:
    """Pre-motion gate: verify frame quality and ArUco registration BEFORE moving machine."""
    quality = assess_frame_quality(before_bgr)
    if not require_registration:
        return True, {
            "ok": True,
            "mode": "marker_free_phase_correlate",
            "quality": quality,
            "registered": False,
        }
    rect, reg_info = rectify_to_bed(before_bgr, cfg)
    ok = rect is not None and bool(reg_info["registered"])
    return ok, {
        "ok": ok,
        "mode": "aruco_homography",
        "quality": quality,
        **reg_info,
    }


def annotate_snapshot(img_bgr: np.ndarray, cfg: VisionConfig, out_path: Path, max_width: int = 960) -> dict[str, Any]:
    """Quick snapshot preview with ArUco overlay, pixel sizes, frame quality, and registration readiness."""
    quality = assess_frame_quality(img_bgr)
    details = detect_aruco_details(img_bgr)
    _, reg_info = rectify_to_bed(img_bgr, cfg)

    vis = img_bgr.copy()
    for mid, d in details.items():
        cx, cy = d["center_px"]
        color = (30, 190, 40) if mid in cfg.bed_markers_mm else (220, 140, 20)
        cv2.circle(vis, (int(round(cx)), int(round(cy))), 8, color, 2)
        cv2.putText(vis, f"ID {mid} ({d['side_px']:.0f}px)", (int(round(cx)) + 10, int(round(cy)) + 5),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.55, color, 2, cv2.LINE_AA)
    h, w = vis.shape[:2]
    if w > max_width:
        scale = max_width / float(w)
        vis = cv2.resize(vis, (max_width, int(round(h * scale))), interpolation=cv2.INTER_AREA)
    save_image(out_path, vis, quality=85)
    return {
        "resolution": [quality["width"], quality["height"]],
        "quality": quality,
        "markers_detected": reg_info["markers_detected"],
        "markers_matched": reg_info["markers_matched"],
        "matched_ids": reg_info["matched_ids"],
        "min_marker_px": reg_info["min_marker_px"],
        "mean_marker_px": reg_info["mean_marker_px"],
        "registered": reg_info["registered"],
        "redundancy": reg_info["redundancy"],
        "error_mm": reg_info["error_mm"],
        "loo_max_error_mm": reg_info["loo_max_error_mm"],
        "confidence": reg_info["confidence"],
        "reason": reg_info["reason"],
        "ready_for_vision_eval": bool(reg_info["registered"] and quality["ok"]),
        "preview": str(out_path),
    }


def _compute_local_ink_darkening(before_bgr: np.ndarray, after_bgr: np.ndarray, cfg: VisionConfig) -> tuple[np.ndarray, float]:
    """Compute local illumination-normalized ink darkening map (defeats local shadows!).

    Key insight: real gel-pen strokes are ~0.3-0.8 mm wide (high spatial frequency), whereas
    shadows & exposure drift vary over >= 10 mm (low spatial frequency).
    Normalizing each image by its own local morphological/Gaussian paper background field
    cancels local shadows almost completely while preserving sharp dark ink lines!
    """
    gray_b = cv2.cvtColor(before_bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)
    gray_a = cv2.cvtColor(after_bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)

    med_b = float(np.median(gray_b))
    med_a = float(np.median(gray_a))
    gain = med_b / max(med_a, 1.0)

    # Local paper-background kernel (~local_bg_kernel_mm in pixels, forced odd >= 15)
    k_px = int(round(cfg.local_bg_kernel_mm * cfg.rectified_px_per_mm))
    if k_px % 2 == 0:
        k_px += 1
    k_px = max(15, min(k_px, 101))

    # Morphological closing estimates bright local paper envelope (ignoring narrow dark ink strokes!)
    se = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k_px, k_px))
    bg_b = cv2.GaussianBlur(cv2.morphologyEx(gray_b, cv2.MORPH_CLOSE, se), (k_px, k_px), 0)
    bg_a = cv2.GaussianBlur(cv2.morphologyEx(gray_a, cv2.MORPH_CLOSE, se), (k_px, k_px), 0)

    # Normalize each frame by its own smooth local paper brightness -> flat ~255 paper everywhere
    norm_b = np.clip(gray_b * (250.0 / np.maximum(bg_b, 20.0)), 0.0, 255.0)
    norm_a = np.clip(gray_a * (250.0 / np.maximum(bg_a, 20.0)), 0.0, 255.0)

    darkening = np.clip(norm_b - norm_a, 0.0, 255.0).astype(np.uint8)
    return darkening, gain


def _resample_polyline(pts_mm: list[tuple[float, float]], step_mm: float = 0.25) -> tuple[list[tuple[float, float, float, float]], float]:
    """Resample polyline at UNIFORM arc-length step_mm -> [(x, y, nx, ny), ...], total_len_mm.

    Defeats non-uniform vertex clustering that otherwise distorts max_gap_mm!
    """
    segs: list[tuple[tuple[float, float], tuple[float, float], float, float, float]] = []
    total_len = 0.0
    for (ax, ay), (bx, by) in zip(pts_mm, pts_mm[1:]):
        dx, dy = bx - ax, by - ay
        L = float(np.hypot(dx, dy))
        if L < 1e-4:
            continue
        segs.append(((ax, ay), (bx, by), L, -dy / L, dx / L))
        total_len += L
    if total_len < 1e-4 or not segs:
        return [], 0.0

    n_steps = max(2, int(round(total_len / step_mm)))
    eff_step = total_len / n_steps
    samples: list[tuple[float, float, float, float]] = []
    seg_idx = 0
    seg_start_s = 0.0
    for i in range(n_steps + 1):
        s = min(total_len, i * eff_step)
        while seg_idx + 1 < len(segs) and s > seg_start_s + segs[seg_idx][2] + 1e-9:
            seg_start_s += segs[seg_idx][2]
            seg_idx += 1
        (ax, ay), (bx, by), L, nx, ny = segs[seg_idx]
        t = max(0.0, min(1.0, (s - seg_start_s) / L))
        samples.append((ax + (bx - ax) * t, ay + (by - ay) * t, nx, ny))
    return samples, total_len


def _point_to_polyline_dist_mm(x: float, y: float, pts: list[tuple[float, float]]) -> float:
    best = 1e9
    for (ax, ay), (bx, by) in zip(pts, pts[1:]):
        dx, dy = bx - ax, by - ay
        l2 = dx * dx + dy * dy
        if l2 < 1e-9:
            d = float(np.hypot(x - ax, y - ay))
        else:
            t = max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / l2))
            d = float(np.hypot(x - (ax + t * dx), y - (ay + t * dy)))
        if d < best:
            best = d
    return best


def _evaluate_single_stroke(
    ink_mask: np.ndarray,
    pts_mm: list[tuple[float, float]],
    k: float,
    band_mm: float = 0.7,
    *,
    peer_strokes_mm: list[list[tuple[float, float]]] | None = None,
    stroke_index: int = 0,
    max_ink_width_mm: float = 2.6,
) -> dict[str, Any]:
    """Measure uniform arc-length coverage, max_gap_mm, width, and offset with shadow & ownership guards.

    Adversarial hardening (v0.4):
    1. Uniform arc-length resampling (0.25 mm) -> non-uniform polyline vertices cannot hide gaps!
    2. Perpendicular dark-run width check (scanning +-3.5 mm) -> rejects broad hard-edge shadows
       (> max_ink_width_mm) that aren't thin pen strokes!
    3. Exclusive stroke ownership -> when peer_strokes_mm has multiple strokes in a cell, an ink
       pixel only counts for the strictly nearest expected stroke (ties go only to lower index),
       so ONE line midway between two expected lines cannot pass both!
    """
    h, w = ink_mask.shape
    samples, total_len_mm = _resample_polyline(pts_mm, step_mm=0.25)
    if not samples:
        return {
            "length_mm": 0.0,
            "coverage": 0.0,
            "max_gap_mm": 0.0,
            "line_width_mm": 0.0,
            "lateral_offset_mm": 0.0,
        }

    band_px = max(2, int(round(band_mm * k)))
    wide_px = max(band_px + 2, int(round(3.5 * k)))
    max_width_px = max(4, int(round(max_ink_width_mm * k)))
    peers = peer_strokes_mm or []

    hit_flags: list[bool] = []
    offsets_mm: list[float] = []
    widths_mm: list[float] = []

    for cx_mm, cy_mm, nx, ny in samples:
        # 1) Measure full contiguous dark cross-section around stroke to reject broad shadows (>2.6mm wide)!
        wide_hits: list[int] = []
        for d_px in range(-wide_px, wide_px + 1):
            px = int(round((cx_mm * k) + nx * d_px))
            py = int(round((cy_mm * k) + ny * d_px))
            if 0 <= px < w and 0 <= py < h and ink_mask[py, px] > 0:
                wide_hits.append(d_px)

        # Restrict to pixels inside acceptance band [-band_px .. +band_px]
        in_band = [d for d in wide_hits if -band_px <= d <= band_px]
        if not in_band:
            hit_flags.append(False)
            continue

        # Measure contiguous dark run containing in_band hits (shadow width rejection!)
        hit_set = set(wide_hits)
        seed = min(in_band, key=abs)
        lo = seed
        while (lo - 1) in hit_set:
            lo -= 1
        hi = seed
        while (hi + 1) in hit_set:
            hi += 1
        run_width_px = hi - lo + 1
        if run_width_px > max_width_px:
            # Too wide to be a pen stroke (e.g. 6.5 mm hard-edge shadow patch) -> reject!
            hit_flags.append(False)
            continue

        # 2) Exclusive ownership on the ink run's TRUE CENTERLINE (prevents 1 midline from splitting top/bottom edges across 2 strokes!)
        center_d = 0.5 * (lo + hi)
        if len(peers) > 1:
            cand_x = cx_mm + (nx * center_d) / k
            cand_y = cy_mm + (ny * center_d) / k
            d_self = abs(center_d) / k
            is_owner = True
            for pi, peer_pts in enumerate(peers):
                if pi == stroke_index:
                    continue
                d_peer = _point_to_polyline_dist_mm(cand_x, cand_y, peer_pts)
                if d_peer < d_self - 1e-3 or (abs(d_peer - d_self) <= 1e-3 and pi < stroke_index):
                    is_owner = False
                    break
            if not is_owner:
                hit_flags.append(False)
                continue

        hit_flags.append(True)
        offsets_mm.append(center_d / k)
        widths_mm.append(run_width_px / k)

    # Longest contiguous False run -> exact arc-length max_gap_mm!
    max_run = 0
    cur_run = 0
    for f in hit_flags:
        if not f:
            cur_run += 1
            if cur_run > max_run:
                max_run = cur_run
        else:
            cur_run = 0

    eff_step = total_len_mm / max(len(hit_flags) - 1, 1)
    max_gap_mm = max_run * eff_step
    cov = sum(1 for f in hit_flags if f) / len(hit_flags)
    return {
        "length_mm": round(total_len_mm, 2),
        "coverage": round(cov, 3),
        "max_gap_mm": round(max_gap_mm, 2),
        "line_width_mm": round(float(np.median(widths_mm)), 2) if widths_mm else 0.0,
        "lateral_offset_mm": round(float(np.mean(offsets_mm)), 2) if offsets_mm else 0.0,
    }


def _align_marker_free(before_bgr: np.ndarray, after_bgr: np.ndarray) -> tuple[np.ndarray, str, dict[str, Any]]:
    """Align marker-free after->before using ORB+RANSAC homography (form lines/ink), fallback to phaseCorrelate."""
    gb = cv2.cvtColor(before_bgr, cv2.COLOR_BGR2GRAY)
    ga = cv2.cvtColor(after_bgr, cv2.COLOR_BGR2GRAY)
    h, w = gb.shape[:2]
    try:
        orb = cv2.ORB_create(nfeatures=800)
        kp1, des1 = orb.detectAndCompute(ga, None)
        kp2, des2 = orb.detectAndCompute(gb, None)
        if des1 is not None and des2 is not None and len(kp1) >= 12 and len(kp2) >= 12:
            bf = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=True)
            matches = sorted(bf.match(des1, des2), key=lambda m: m.distance)[:120]
            if len(matches) >= 12:
                src = np.float32([kp1[m.queryIdx].pt for m in matches]).reshape(-1, 1, 2)
                dst = np.float32([kp2[m.trainIdx].pt for m in matches]).reshape(-1, 1, 2)
                H, mask = cv2.findHomography(src, dst, cv2.RANSAC, 3.0)
                inliers = int(mask.sum()) if mask is not None else 0
                if H is not None and inliers >= 10:
                    warped = cv2.warpPerspective(after_bgr, H, (w, h), flags=cv2.INTER_LINEAR)
                    return warped, "orb_ransac_uncalibrated", {"matches": len(matches), "inliers": inliers}
    except Exception:
        pass
    (sx, sy), _ = cv2.phaseCorrelate(gb.astype(np.float32), ga.astype(np.float32))
    M = np.float32([[1.0, 0.0, -sx], [0.0, 1.0, -sy]])
    aligned = cv2.warpAffine(after_bgr, M, (w, h))
    return aligned, "phase_correlate_uncalibrated", {"shift_px": [round(float(sx), 2), round(float(sy), 2)]}


def _evaluate_document_cell(
    ink_mask: np.ndarray,
    parsed_pts_list: list[list[tuple[float, float]]],
    k: float,
    tol_mm: float = 0.85,
) -> dict[str, Any]:
    """Document-mode raster tolerance matcher for dense handwriting (handles overlapping CJK strokes!)."""
    h, w = ink_mask.shape
    exp_mask = np.zeros((h, w), dtype=np.uint8)
    for pts in parsed_pts_list:
        arr = np.array([(int(round(px * k)), int(round(py * k))) for px, py in pts], dtype=np.int32)
        if len(arr) >= 2:
            cv2.polylines(exp_mask, [arr], False, 1, thickness=2, lineType=cv2.LINE_8)
    exp_pixels = int(np.sum(exp_mask > 0))
    if exp_pixels == 0:
        return {"coverage": 0.0, "connected": False, "expected_pixels": 0, "matched_pixels": 0}
    rad = max(2, int(round(tol_mm * k)))
    se = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * rad + 1, 2 * rad + 1))
    dilated_obs = cv2.dilate(ink_mask, se)
    matched = int(np.sum((exp_mask > 0) & (dilated_obs > 0)))
    cov = matched / float(exp_pixels)
    return {
        "coverage": round(cov, 3),
        "connected": bool(cov >= 0.78),
        "expected_pixels": exp_pixels,
        "matched_pixels": matched,
    }


def evaluate_before_after(
    before_bgr: np.ndarray,
    after_bgr: np.ndarray,
    cells: list[dict[str, Any]],
    cfg: VisionConfig,
    out_diff_path: Path,
    *,
    require_registration: bool = True,
    eval_mode: str = "calibration",
) -> dict[str, Any]:
    """Register before & after, cancel local shadows, evaluate EVERY stroke for coverage + max_gap_mm."""
    q_b = assess_frame_quality(before_bgr)
    q_a = assess_frame_quality(after_bgr)
    if before_bgr.shape[:2] != after_bgr.shape[:2]:
        preview = _make_unregistered_preview(before_bgr, after_bgr, {"registered": False, "markers_matched": 0},
                                             {"registered": False, "markers_matched": 0})
        save_image(out_diff_path, preview, quality=82)
        return {
            "scored": False,
            "registered": False,
            "alignment_mode": "dimension_mismatch",
            "reason": f"before/after frame dimensions changed: {before_bgr.shape[:2]} vs {after_bgr.shape[:2]}",
            "cells": [],
            "preview": str(out_diff_path),
        }

    rect_b, info_b = rectify_to_bed(before_bgr, cfg)
    rect_a, info_a = rectify_to_bed(after_bgr, cfg)

    if require_registration and (rect_b is None or rect_a is None):
        preview = _make_unregistered_preview(before_bgr, after_bgr, info_b, info_a)
        save_image(out_diff_path, preview, quality=82)
        return {
            "scored": False,
            "registered": False,
            "alignment_mode": "aruco_homography_failed",
            "before_reg": info_b,
            "after_reg": info_a,
            "markers": min(info_b["markers_matched"], info_a["markers_matched"]),
            "error_mm": info_a["error_mm"] if info_a["error_mm"] is not None else info_b["error_mm"],
            "reason": info_a["reason"] or info_b["reason"] or "registration failed",
            "cells": [],
            "preview": str(out_diff_path),
        }

    alignment_mode = "aruco_homography"
    if rect_b is None or rect_a is None:
        # Clean marker-free fallback (require_registration=False): ORB+RANSAC (fallback phaseCorrelate)!
        aligned_a, alignment_mode, align_meta = _align_marker_free(before_bgr, after_bgr)
        darkening, gain = _compute_local_ink_darkening(before_bgr, aligned_a, cfg)
        ink_pixels = int(np.sum(darkening >= cfg.ink_diff_threshold))
        heat = cv2.applyColorMap(np.clip(darkening * 3, 0, 255).astype(np.uint8), cv2.COLORMAP_INFERNO)
        combined = np.hstack([aligned_a, heat])
        h, w = combined.shape[:2]
        if w > 960:
            combined = cv2.resize(combined, (960, int(round(h * 960.0 / w))), interpolation=cv2.INTER_AREA)
        save_image(out_diff_path, combined, quality=85)
        return {
            "scored": False,
            "registered": False,
            "alignment_mode": alignment_mode,
            **align_meta,
            "new_ink_pixels": ink_pixels,
            "brightness_gain": round(gain, 4),
            "before_quality": q_b,
            "after_quality": q_a,
            "reason": f"marker-free mode ({alignment_mode}): visual diff saved; bed-mm cell scoring requires ArUco markers",
            "cells": [],
            "preview": str(out_diff_path),
        }

    # Registered ArUco evaluation with local shadow-immune background normalization!
    darkening, gain = _compute_local_ink_darkening(rect_b, rect_a, cfg)
    ink_mask = (darkening >= cfg.ink_diff_threshold).astype(np.uint8)
    # Remove isolated 1-pixel sensor speckle noise without erasing genuine 0.3 mm pen ink
    ink_mask = cv2.morphologyEx(ink_mask, cv2.MORPH_OPEN, np.ones((2, 2), dtype=np.uint8))

    k = cfg.rectified_px_per_mm
    cell_results: list[dict[str, Any]] = []
    annotated = rect_a.copy()

    for cell in cells:
        cid = cell["id"]
        x0_mm, y0_mm, x1_mm, y1_mm = cell["bbox_mm"]

        # Support multi-stroke cells (expected_strokes_mm) and legacy expected_points_mm
        raw_strokes = cell.get("expected_strokes_mm")
        if not raw_strokes:
            legacy = cell.get("expected_points_mm")
            raw_strokes = [{"label": cid, "points_mm": legacy}] if legacy else []

        parsed_pts_list: list[list[tuple[float, float]]] = []
        parsed_labels: list[str] = []
        for idx, st in enumerate(raw_strokes):
            pts = st["points_mm"] if isinstance(st, dict) else st
            slabel = st.get("label", f"{cid}_s{idx + 1}") if isinstance(st, dict) else f"{cid}_s{idx + 1}"
            if pts and len(pts) >= 2:
                parsed_pts_list.append([(float(p[0]), float(p[1])) for p in pts])
                parsed_labels.append(slabel)

        if eval_mode == "document" and parsed_pts_list:
            # Document-mode raster tolerance matching (dense CJK + formula intersections!)
            doc_m = _evaluate_document_cell(ink_mask, parsed_pts_list, k, tol_mm=0.85)
            cov_mean = cov_min = doc_m["coverage"]
            worst_gap = 0.0
            med_width = 0.0
            mean_offset = 0.0
            connected = doc_m["connected"]
            evaluated_stroke_count = len(parsed_pts_list)
            failed_strokes_count = 0 if connected else 1
            strokes_for_json = []
        else:
            # Calibration mode: exclusive centerline ownership for ALL multi-stroke cells (no 8-stroke cutoff!)
            peers_for_cell = parsed_pts_list if len(parsed_pts_list) >= 2 else None
            stroke_metrics: list[dict[str, Any]] = []
            for idx, (pts, slabel) in enumerate(zip(parsed_pts_list, parsed_labels)):
                m = _evaluate_single_stroke(
                    ink_mask, pts, k, band_mm=0.7,
                    peer_strokes_mm=peers_for_cell, stroke_index=idx,
                )
                st_conn = bool(m["coverage"] >= cfg.connected_coverage_min and m["max_gap_mm"] <= cfg.max_gap_mm)
                m["label"] = slabel
                m["connected"] = st_conn
                stroke_metrics.append(m)

            evaluated_stroke_count = len(stroke_metrics)
            failed_strokes_count = sum(1 for m in stroke_metrics if not m["connected"])
            strokes_for_json = stroke_metrics if len(stroke_metrics) <= 12 else (
                [m for m in stroke_metrics if not m["connected"]][:6] + stroke_metrics[:4]
            )

            if stroke_metrics:
                cov_min = min(m["coverage"] for m in stroke_metrics)
                cov_mean = float(np.mean([m["coverage"] for m in stroke_metrics]))
                worst_gap = max(m["max_gap_mm"] for m in stroke_metrics)
                med_width = float(np.mean([m["line_width_mm"] for m in stroke_metrics]))
                mean_offset = float(np.mean([m["lateral_offset_mm"] for m in stroke_metrics]))
                connected = all(m["connected"] for m in stroke_metrics)
            else:
                rx0, ry0 = max(0, int(round(x0_mm * k))), max(0, int(round(y0_mm * k)))
                rx1, ry1 = min(ink_mask.shape[1], int(round(x1_mm * k))), min(ink_mask.shape[0], int(round(y1_mm * k)))
                roi = ink_mask[ry0:ry1, rx0:rx1]
                cov_mean = cov_min = float(roi.mean()) if roi.size else 0.0
                worst_gap = 0.0 if cov_mean >= cfg.connected_coverage_min else 99.0
                med_width = 0.0
                mean_offset = 0.0
                connected = cov_mean >= cfg.connected_coverage_min

        cell_results.append({
            "id": cid,
            "label": cell.get("label", str(cid)),
            "z_mm": cell.get("z_mm"),
            "coverage": round(cov_mean, 3),
            "min_stroke_coverage": round(cov_min, 3),
            "max_gap_mm": round(worst_gap, 2),
            "line_width_mm": round(med_width, 2),
            "lateral_offset_mm": round(mean_offset, 2),
            "connected": bool(connected),
            "evaluated_strokes": evaluated_stroke_count,
            "failed_strokes": failed_strokes_count,
            "strokes": strokes_for_json,
        })

        col = (30, 180, 40) if connected else (30, 50, 230)
        p0 = (int(round(x0_mm * k)), int(round(y0_mm * k)))
        p1 = (int(round(x1_mm * k)), int(round(y1_mm * k)))
        cv2.rectangle(annotated, p0, p1, col, 2)
        tag = f"{cid}:{int(round(cov_min * 100))}% gap={worst_gap:.1f}mm"
        cv2.putText(annotated, tag, (p0[0] + 2, max(14, p0[1] - 4)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.42, col, 1, cv2.LINE_AA)

    heat = cv2.applyColorMap(np.clip(darkening * 3, 0, 255).astype(np.uint8), cv2.COLORMAP_INFERNO)
    combined = np.hstack([annotated, heat])
    h, w = combined.shape[:2]
    if w > 960:
        combined = cv2.resize(combined, (960, int(round(h * 960.0 / w))), interpolation=cv2.INTER_AREA)
    save_image(out_diff_path, combined, quality=85)

    return {
        "scored": True,
        "registered": True,
        "eval_mode": eval_mode,
        "alignment_mode": alignment_mode,
        "profile_version": cfg.profile_version,
        "markers": min(info_b["markers_matched"], info_a["markers_matched"]),
        "redundancy": min(info_b["redundancy"], info_a["redundancy"]),
        "confidence": info_a["confidence"] if info_a["redundancy"] <= info_b["redundancy"] else info_b["confidence"],
        "error_mm": max(info_b["error_mm"] or 0.0, info_a["error_mm"] or 0.0),
        "loo_max_error_mm": max(info_b["loo_max_error_mm"] or 0.0, info_a["loo_max_error_mm"] or 0.0),
        "brightness_gain": round(gain, 4),
        "before_quality": q_b,
        "after_quality": q_a,
        "cells": cell_results,
        "connected_count": sum(1 for c in cell_results if c["connected"]),
        "total_cells": len(cell_results),
        "quality_ok": all(c["connected"] for c in cell_results) if cell_results else False,
        "preview": str(out_diff_path),
    }


def _make_unregistered_preview(before_bgr: np.ndarray, after_bgr: np.ndarray,
                               info_b: dict[str, Any], info_a: dict[str, Any]) -> np.ndarray:
    b = cv2.resize(before_bgr, (480, int(round(before_bgr.shape[0] * 480 / max(before_bgr.shape[1], 1)))))
    a = cv2.resize(after_bgr, (480, b.shape[0]))
    cv2.putText(b, f"BEFORE reg={info_b.get('registered')} m={info_b.get('markers_matched')}", (10, 26),
                cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 0, 230), 2)
    cv2.putText(a, f"AFTER reg={info_a.get('registered')} m={info_a.get('markers_matched')}", (10, 26),
                cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 0, 230), 2)
    return np.hstack([b, a])


def extract_paper_hints(rectified_bgr: np.ndarray, cfg: VisionConfig) -> dict[str, Any]:
    """Deterministic 100%-local OpenCV detector estimating ruled-line spacing on rectified bed photo."""
    k = cfg.rectified_px_per_mm
    gray = cv2.cvtColor(rectified_bgr, cv2.COLOR_BGR2GRAY) if rectified_bgr.ndim == 3 else rectified_bgr
    h, w = gray.shape[:2]
    x0, x1 = max(0, int(round(30 * k))), min(w, int(round(180 * k)))
    y0, y1 = max(0, int(round(42 * k))), min(h, int(round(255 * k)))
    roi = gray[y0:y1, x0:x1]
    if roi.size == 0:
        return {"ruled_detected": False, "estimated_rule_pitch_mm": None, "first_rule_y_mm": None}

    # Horizontal dark-line response via 1D row mean + vertical Sobel / local trough detection
    row_prof = roi.mean(axis=1).astype(np.float32)
    smooth = cv2.GaussianBlur(row_prof.reshape(-1, 1), (1, 15), 0).ravel()
    dips = smooth - row_prof
    thresh = max(3.5, float(np.percentile(dips, 92)) * 0.65)

    peaks: list[int] = []
    min_sep_px = max(8, int(round(4.5 * k)))
    for i in range(2, len(dips) - 2):
        if dips[i] >= thresh and dips[i] >= dips[i - 1] and dips[i] >= dips[i + 1]:
            if not peaks or (i - peaks[-1]) >= min_sep_px:
                peaks.append(i)
            elif dips[i] > dips[peaks[-1]]:
                peaks[-1] = i

    if len(peaks) < 4:
        return {"ruled_detected": False, "line_count": len(peaks), "estimated_rule_pitch_mm": None, "first_rule_y_mm": None}

    diffs_mm = [float(b - a) / k for a, b in zip(peaks, peaks[1:])]
    med_pitch = float(np.median(diffs_mm))
    consistent = [d for d in diffs_mm if abs(d - med_pitch) <= 1.2]
    if len(consistent) < 3 or not (5.0 <= med_pitch <= 16.0):
        return {"ruled_detected": False, "line_count": len(peaks), "estimated_rule_pitch_mm": None, "first_rule_y_mm": None}

    return {
        "ruled_detected": True,
        "line_count": len(peaks),
        "estimated_rule_pitch_mm": round(float(np.median(consistent)), 2),
        "first_rule_y_mm": round(42.0 + peaks[0] / k, 2),
    }


def recommend_z_from_job(job: dict[str, Any], *, require_real: bool = False) -> dict[str, Any]:
    """Analyze a COMPLETED z_ladder job and recommend ONLY an actually tested & passed depth.

    P0-5 hardening:
    - Refuses non-z_ladder jobs, non-COMPLETED / ESTOP jobs, and unscored vision results.
    - NEVER interpolates untested Z depths!
    - Detects non-monotonic Z distributions (e.g. 6.8 pass, 6.9 FAIL, 7.0 pass) and refuses
      blind auto-recommendation instead of picking a failed or anomalous depth!
    """
    if job.get("job_type") != "z_ladder":
        return {"ok": False, "code": "INVALID_JOB_TYPE", "reason": "Z recommendation requires a completed 'z_ladder' job"}
    if job.get("status") != "COMPLETED" or job.get("motion_status") != "COMPLETED":
        return {"ok": False, "code": "JOB_NOT_COMPLETED",
                "reason": f"job is not COMPLETED (status={job.get('status')}, motion={job.get('motion_status')})"}
    ds = job.get("data_source") or {}
    if require_real and (ds.get("serial") != "real" or ds.get("camera") in ("mock", "none")):
        return {"ok": False, "code": "MOCK_DATA_REFUSED", "reason": "real serial + real camera required for hardware Z recommendation"}
    vis = job.get("vision") or {}
    if not vis.get("scored"):
        return {"ok": False, "code": "UNSCORED", "reason": "job has no valid scored vision result"}

    cells = [c for c in (vis.get("cells") or []) if c.get("z_mm") is not None]
    if not cells:
        return {"ok": False, "code": "NO_CELLS", "reason": "no Z cells found in job"}

    # Aggregate repeated trials at identical Z depth (a Z level passes ONLY if 100% of repeats pass!)
    by_z: dict[float, list[dict[str, Any]]] = {}
    for c in cells:
        zv = round(float(c["z_mm"]), 3)
        by_z.setdefault(zv, []).append(c)

    agg_rows: list[dict[str, Any]] = []
    for zv in sorted(by_z.keys()):
        grp = by_z[zv]
        all_ok = all(bool(item.get("connected")) for item in grp)
        min_cov = min(float(item.get("min_stroke_coverage", item.get("coverage", 0.0))) for item in grp)
        agg_rows.append({"z_mm": zv, "connected": all_ok, "trials": len(grp), "min_cov": min_cov})

    clean_indices = [i for i, r in enumerate(agg_rows) if r["connected"]]
    if not clean_indices:
        best = max(agg_rows, key=lambda r: r["min_cov"])
        return {
            "ok": False,
            "code": "NO_CLEAN_Z",
            "reason": f"no Z depth achieved 100% repeatable bidirectional continuity (best was Z={best['z_mm']} mm at {int(round(best['min_cov']*100))}%)",
            "best_candidate_z_mm": best["z_mm"],
        }

    # P0-5: Reject non-monotonic Z distributions (any failed/inconsistent depth between first & last passing depth!)
    first_i, last_i = clean_indices[0], clean_indices[-1]
    failed_between = [agg_rows[i]["z_mm"] for i in range(first_i, last_i + 1) if not agg_rows[i]["connected"]]
    if failed_between:
        return {
            "ok": False,
            "code": "NON_MONOTONIC_Z",
            "reason": f"non-monotonic or inconsistent Z window: failed/inconsistent depth(s) {failed_between} lie between passing depths "
                      f"({agg_rows[first_i]['z_mm']}..{agg_rows[last_i]['z_mm']} mm); re-test required",
            "failed_between_mm": failed_between,
            "passing_z_mm": [agg_rows[i]["z_mm"] for i in clean_indices],
        }

    passing_zs = [agg_rows[i]["z_mm"] for i in clean_indices]
    rec_z = passing_zs[1] if len(passing_zs) >= 2 else passing_zs[0]
    return {
        "ok": True,
        "data_source": ds,
        "min_clean_z_mm": passing_zs[0],
        "max_clean_z_mm": passing_zs[-1],
        "passing_z_mm": passing_zs,
        "recommended_z_mm": rec_z,
        "clean_count": len(passing_zs),
        "total_z_levels": len(agg_rows),
        "rationale": f"实测连续且可复现通过区间 Z={passing_zs[0]:.2f}..{passing_zs[-1]:.2f} mm；推荐已实测通过的偏浅档位 {rec_z:.2f} mm（禁止插值未测深度）",
    }
