"""Photo-to-Template Paper Analyzer & Local Calibration Overlay Builder (v0.6).

Zero-LLM-token deterministic OpenCV pipeline:
1. Ingests real-machine handoff calibration data (`preview.json`) into a local-only
   layered visual overlay (board edges, printed grid, conservative ROI, 75 ink-test zones)
   WITHOUT overwriting public defaults or machine configs.
2. Rectifies a real lab-report sheet photo (live camera OR uploaded JPG/PNG) via:
   - Priority 1: Bed ArUco DICT_4X4_50 1:1 registration (respecting camera_rotate_deg + auto-90° retry)
   - Priority 2: Automatic 4-corner white-sheet quadrilateral perspective warp (for handheld photos)
   - Priority 3: Direct canonical A4 fit (for already-cropped scans)
3. Detects exact printed horizontal rules (y_mm list & pitch), grid lines, printed boxes/tables,
   and paper margins, then generates a ready-to-edit `.sciscribe.json` template snapped cleanly
   onto the real report paper and clipped to safe/conservative writable bounds!
"""
from __future__ import annotations

import copy
import json
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from .safety import MachineEnvelope, SafetyError
from .vision_eval import VisionConfig, apply_camera_rotation, detect_aruco_details, rectify_to_bed


def build_calibration_overlay_from_handoff(
    preview_json_path: Path,
    *,
    real_bed_markers_mm: dict[str, list[float]] | None = None,
    camera_rotate_deg: int = 90,
) -> dict[str, Any]:
    """Read a real-hardware handoff preview.json (read-only) and build a compact layered overlay."""
    if not preview_json_path.is_file():
        raise SafetyError(f"handoff preview.json not found: {preview_json_path}")
    raw = json.loads(preview_json_path.read_text(encoding="utf-8"))
    geo = raw.get("geometry_observation") or {}
    roi = raw.get("initial_ink_roi_page") or {}
    rx = roi.get("x") or [16.0, 170.0]
    ry = roi.get("y") or [40.0, 235.0]
    initial_roi = [float(rx[0]), float(ry[0]), float(rx[1]), float(ry[1])]
    rec_box = [float(v) for v in (geo.get("recommended_test_only_box") or [16.0, 46.0, 174.0, 244.0])]
    soft_lim = [float(v) for v in (geo.get("soft_limits") or [0.0, 0.0, 190.0, 270.0])]

    obs_compact: list[dict[str, Any]] = []
    pass_cnt = 0
    for ob in geo.get("observations") or []:
        pts = ob.get("points_page_mm") or []
        if not pts:
            continue
        xs = [float(p[0]) for p in pts]
        ys = [float(p[1]) for p in pts]
        passed = bool(ob.get("pass", False))
        if passed:
            pass_cnt += 1
        obs_compact.append({
            "id": str(ob.get("id") or ""),
            "cx_mm": round(sum(xs) / len(xs), 2),
            "cy_mm": round(sum(ys) / len(ys), 2),
            "z_mm": float(ob.get("z_mm", 0.0)),
            "h_pct": round(float(ob.get("horizontal_pct", 0.0)), 1),
            "v_pct": round(float(ob.get("vertical_pct", 0.0)), 1),
            "pass": passed,
        })

    return {
        "schema_version": "calibration-overlay-v1",
        "mode": str(raw.get("mode") or "offline_preview_only"),
        "machine": str(raw.get("machine") or "Unknown Machine"),
        "source_file": preview_json_path.name,
        "initial_ink_roi_page": initial_roi,
        "recommended_test_only_box": rec_box,
        "soft_limits_page": soft_lim,
        "board_visible_quad_mm": geo.get("manual_visible_xy_mm") or [],
        "printed_grid_quad_mm": geo.get("grid_xy_mm") or [],
        "pen_observation": raw.get("pen") or {},
        "z_compensation_enabled": bool(raw.get("z_compensation_enabled", False)),
        "template_registered": bool(raw.get("template_registered", False)),
        "bed_markers_verified_for_app": bool(raw.get("bed_markers_verified_for_app", False)),
        "camera_rotate_deg": int(camera_rotate_deg),
        "real_bed_markers_mm": copy.deepcopy(real_bed_markers_mm) if real_bed_markers_mm else {},
        "observations_total": len(obs_compact),
        "observations_passed": pass_cnt,
        "observations_uncertain": len(obs_compact) - pass_cnt,
        "observations": obs_compact,
        "notices": [
            "本图层来自本机实测观测，仅供预览与保守试排参考，不直接覆盖安全边界。",
            f"首版保守试排安全区：X {initial_roi[0]:g}..{initial_roi[2]:g} mm, Y {initial_roi[1]:g}..{initial_roi[3]:g} mm（顶部 Y<35 禁写，中央燕尾夹危险）。",
            "裸板外观边界 ≠ 承载边界；固定底板码只跟踪相机，真实套写须结合纸边/横线特征复核。",
            "像素配准误差 ≠ 实际写字精度；Z 为指令量而非实测高度，禁止自动外推未测 Z。",
        ],
    }


def _order_quad_points(pts: np.ndarray) -> np.ndarray:
    pts = pts.reshape(4, 2).astype(np.float32)
    s = pts.sum(axis=1)
    diff = np.diff(pts, axis=1).ravel()
    return np.array([
        pts[int(np.argmin(s))],
        pts[int(np.argmin(diff))],
        pts[int(np.argmax(s))],
        pts[int(np.argmax(diff))],
    ], dtype=np.float32)


def _detect_paper_quad(img_bgr: np.ndarray) -> np.ndarray | None:
    h, w = img_bgr.shape[:2]
    scale = min(1.0, 960.0 / max(w, h))
    small = cv2.resize(img_bgr, (int(round(w * scale)), int(round(h * scale))), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    blur = cv2.GaussianBlur(gray, (7, 7), 0)

    _, thr = cv2.threshold(blur, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (9, 9))
    closed = cv2.morphologyEx(thr, cv2.MORPH_CLOSE, kernel)

    candidates: list[tuple[float, np.ndarray]] = []
    img_area = float(small.shape[0] * small.shape[1])
    for binary in (closed, cv2.Canny(blur, 40, 120)):
        contours, _ = cv2.findContours(binary, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for cnt in sorted(contours, key=cv2.contourArea, reverse=True)[:8]:
            area = cv2.contourArea(cnt)
            if area < img_area * 0.18 or area > img_area * 0.97:
                continue
            peri = cv2.arcLength(cnt, True)
            approx = cv2.approxPolyDP(cnt, 0.025 * peri, True)
            if len(approx) == 4 and cv2.isContourConvex(approx):
                quad = _order_quad_points(approx.reshape(4, 2)) / scale
                qw = 0.5 * (np.linalg.norm(quad[1] - quad[0]) + np.linalg.norm(quad[2] - quad[3]))
                qh = 0.5 * (np.linalg.norm(quad[3] - quad[0]) + np.linalg.norm(quad[2] - quad[1]))
                ratio = qw / max(qh, 1.0)
                if 0.52 <= ratio <= 1.85:
                    candidates.append((area, quad))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def rectify_paper_image(
    img_bgr: np.ndarray,
    cfg: VisionConfig,
    *,
    allow_quad_fallback: bool = True,
    extra_bed_markers_mm: dict[str, list[float]] | None = None,
) -> tuple[np.ndarray, dict[str, Any]]:
    if img_bgr is None or img_bgr.size == 0:
        raise SafetyError("empty image supplied for paper template extraction")

    rect, reg_info = rectify_to_bed(img_bgr, cfg)
    if rect is not None and reg_info.get("registered"):
        return rect, {
            "rectification_mode": "bed_aruco_1to1",
            "registered_to_bed": True,
            "reg_info": reg_info,
            "accuracy_note": "已通过底板 ArUco 码 1:1 透视矫正（支持任意横拍/竖拍自动旋正）。",
        }

    # Rotation-invariant retry with 4-marker fallback (covers landscape/portrait handheld photos cleanly)
    cfg_any = copy.deepcopy(cfg)
    cfg_any.camera_rotate_deg = 0
    cfg_any.allow_four_markers = True
    cfg_any.min_markers = 4
    rect_any, reg_any = rectify_to_bed(img_bgr, cfg_any)
    if rect_any is not None and reg_any.get("registered"):
        return rect_any, {
            "rectification_mode": "bed_aruco_1to1_auto_orient",
            "registered_to_bed": True,
            "reg_info": reg_any,
            "accuracy_note": f"已自动旋正并通过 {reg_any.get('markers_matched')} 个底板 ArUco 码完成 1:1 透视矫正。",
        }

    # Secondary calibrated real-bed marker table (e.g. local calibration_overlay.json while camera_mode is still mock)
    if extra_bed_markers_mm:
        cfg_ext = copy.deepcopy(cfg_any)
        cfg_ext.bed_markers_mm = {int(k): (float(v[0]), float(v[1])) for k, v in extra_bed_markers_mm.items()}
        rect_ext, reg_ext = rectify_to_bed(img_bgr, cfg_ext)
        if rect_ext is not None and reg_ext.get("registered"):
            return rect_ext, {
                "rectification_mode": "bed_aruco_1to1_calibrated",
                "registered_to_bed": True,
                "reg_info": reg_ext,
                "accuracy_note": f"已自动使用本机实测底板码（{reg_ext.get('markers_matched')} 枚，误差 {reg_ext.get('error_mm')} mm）完成 1:1 透视矫正。",
            }

    if not allow_quad_fallback:
        raise SafetyError(f"ArUco bed registration failed: {reg_info.get('reason')}")

    upright = apply_camera_rotation(img_bgr, cfg.camera_rotate_deg)
    if upright.shape[1] > upright.shape[0]:
        upright = cv2.rotate(upright, cv2.ROTATE_90_CLOCKWISE)

    k = cfg.rectified_px_per_mm
    w_px = int(round(cfg.page_w_mm * k))
    h_px = int(round(cfg.page_h_mm * k))

    quad = _detect_paper_quad(upright)
    if quad is not None:
        qw = float(np.linalg.norm(quad[1] - quad[0]))
        qh = float(np.linalg.norm(quad[3] - quad[0]))
        if qw > qh * 1.1:
            quad = np.array([quad[3], quad[0], quad[1], quad[2]], dtype=np.float32)
        dst = np.array([[0, 0], [w_px - 1, 0], [w_px - 1, h_px - 1], [0, h_px - 1]], dtype=np.float32)
        M = cv2.getPerspectiveTransform(quad, dst)
        warped = cv2.warpPerspective(upright, M, (w_px, h_px), flags=cv2.INTER_LINEAR, borderValue=(255, 255, 255))
        return warped, {
            "rectification_mode": "paper_quad_warp",
            "registered_to_bed": False,
            "reg_info": reg_info,
            "paper_quad_px": [[round(float(p[0]), 1), round(float(p[1]), 1)] for p in quad],
            "accuracy_note": "未检测到足够底板 ArUco 码，已自动识别纸张四角并透视拉直为 A4 模板（上机前请配合实拍底图复核对齐）。",
        }

    fitted = cv2.resize(upright, (w_px, h_px), interpolation=cv2.INTER_AREA)
    return fitted, {
        "rectification_mode": "direct_a4_fit",
        "registered_to_bed": False,
        "reg_info": reg_info,
        "accuracy_note": "已将上传图像直接按 A4 尺寸适配提取模板（无底板 ArUco 绑定，上机前请先做走框或叠图复核）。",
    }


def _detect_rules_and_grid(gray: np.ndarray, k: float) -> dict[str, Any]:
    h, w = gray.shape[:2]
    x0 = max(0, int(round(22.0 * k)))
    x1 = min(w, int(round(175.0 * k)))
    y0 = max(0, int(round(36.0 * k)))
    y1 = min(h, int(round(265.0 * k)))
    if x1 - x0 < 30 or y1 - y0 < 60:
        return {"ruled_detected": False, "grid_detected": False, "rule_ys_mm": [], "rule_pitch_mm": 8.0, "rule_count": 0, "grid_pitch_mm": 0.0, "first_rule_y_mm": None, "last_rule_y_mm": None}

    roi = gray[y0:y1, x0:x1]
    row_prof = roi.mean(axis=1).astype(np.float32)
    win = max(9, int(round(3.5 * k)) | 1)
    smooth = cv2.GaussianBlur(row_prof.reshape(-1, 1), (1, win), 0).ravel()
    dips = smooth - row_prof
    thresh = max(3.0, float(np.percentile(dips, 93)) * 0.58)

    peaks: list[int] = []
    min_sep_px = max(8, int(round(4.2 * k)))
    for i in range(2, len(dips) - 2):
        if dips[i] >= thresh and dips[i] >= dips[i - 1] and dips[i] >= dips[i + 1]:
            if not peaks or (i - peaks[-1]) >= min_sep_px:
                peaks.append(i)
            elif dips[i] > dips[peaks[-1]]:
                peaks[-1] = i

    rule_ys_mm = [round((y0 + p) / k, 2) for p in peaks]
    ruled = False
    pitch_mm = 8.0
    if len(rule_ys_mm) >= 4:
        diffs = [b - a for a, b in zip(rule_ys_mm, rule_ys_mm[1:])]
        med = float(np.median(diffs))
        consistent = [d for d in diffs if abs(d - med) <= 1.3]
        if len(consistent) >= 3 and 4.5 <= med <= 16.0:
            ruled = True
            pitch_mm = round(float(np.median(consistent)), 2)

    col_prof = roi.mean(axis=0).astype(np.float32)
    smooth_c = cv2.GaussianBlur(col_prof.reshape(1, -1), (win, 1), 0).ravel()
    dips_c = smooth_c - col_prof
    thresh_c = max(3.0, float(np.percentile(dips_c, 93)) * 0.58)
    vpeaks: list[int] = []
    for i in range(2, len(dips_c) - 2):
        if dips_c[i] >= thresh_c and dips_c[i] >= dips_c[i - 1] and dips_c[i] >= dips_c[i + 1]:
            if not vpeaks or (i - vpeaks[-1]) >= min_sep_px:
                vpeaks.append(i)
            elif dips_c[i] > dips_c[vpeaks[-1]]:
                vpeaks[-1] = i
    grid_detected = False
    grid_pitch = 0.0
    if ruled and len(vpeaks) >= 5:
        vdiffs = [float(b - a) / k for a, b in zip(vpeaks, vpeaks[1:])]
        vmed = float(np.median(vdiffs))
        vcons = [d for d in vdiffs if abs(d - vmed) <= 1.3]
        if len(vcons) >= 4 and 4.5 <= vmed <= 15.0:
            grid_detected = True
            grid_pitch = round(float(np.median(vcons)), 2)

    return {
        "ruled_detected": ruled,
        "grid_detected": grid_detected,
        "rule_count": len(rule_ys_mm),
        "rule_ys_mm": rule_ys_mm,
        "rule_pitch_mm": pitch_mm,
        "grid_pitch_mm": grid_pitch,
        "first_rule_y_mm": rule_ys_mm[0] if rule_ys_mm else None,
        "last_rule_y_mm": rule_ys_mm[-1] if rule_ys_mm else None,
    }


def _detect_printed_boxes(gray: np.ndarray, k: float) -> list[dict[str, Any]]:
    inv = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 25, 12)
    h_len = max(20, int(round(18.0 * k)))
    v_len = max(16, int(round(12.0 * k)))
    h_lines = cv2.morphologyEx(inv, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (h_len, 1)))
    v_lines = cv2.morphologyEx(inv, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (1, v_len)))
    grid_mask = cv2.dilate(cv2.bitwise_or(h_lines, v_lines), cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3)))

    contours, _ = cv2.findContours(grid_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    boxes: list[dict[str, Any]] = []
    for cnt in contours:
        x, y, bw, bh = cv2.boundingRect(cnt)
        x_mm, y_mm = x / k, y / k
        w_mm, h_mm = bw / k, bh / k
        if w_mm < 22.0 or h_mm < 10.0 or (w_mm > 195.0 and h_mm > 260.0):
            continue
        sub_h = h_lines[y:y + bh, x:x + bw]
        sub_v = v_lines[y:y + bh, x:x + bw]
        if int(np.count_nonzero(sub_h)) < h_len or int(np.count_nonzero(sub_v)) < v_len:
            continue
        role = "table_or_box"
        if y_mm < 52.0 and h_mm < 35.0:
            role = "header_box"
        elif x_mm >= 120.0 and y_mm >= 220.0 and h_mm <= 45.0:
            role = "teacher_grade_box"
        boxes.append({
            "role": role,
            "rect_mm": [round(x_mm, 1), round(y_mm, 1), round(x_mm + w_mm, 1), round(y_mm + h_mm, 1)],
        })
    boxes.sort(key=lambda b: (b["rect_mm"][1], b["rect_mm"][0]))
    return boxes[:12]


def analyze_paper_and_build_template(
    rect_bgr: np.ndarray,
    *,
    px_per_mm: float = 4.0,
    env: MachineEnvelope,
    calibration_overlay: dict[str, Any] | None = None,
    template_name: str = "scanned_lab_report",
    bg_preview_url: str = "",
) -> dict[str, Any]:
    gray = cv2.cvtColor(rect_bgr, cv2.COLOR_BGR2GRAY) if rect_bgr.ndim == 3 else rect_bgr
    rules = _detect_rules_and_grid(gray, px_per_mm)
    boxes = _detect_printed_boxes(gray, px_per_mm)

    if calibration_overlay and isinstance(calibration_overlay.get("initial_ink_roi_page"), list):
        rx0, ry0, rx1, ry1 = [float(v) for v in calibration_overlay["initial_ink_roi_page"]]
        safe_x0 = max(env.left_channel_x_max_mm + 1.0, rx0)
        safe_y0 = max(env.clip_y_page_min_mm + 2.0, ry0)
        safe_x1 = min(env.y_max_mm - 2.0, rx1)
        safe_y1 = min(-env.x_min_mm - 5.0, ry1)
    else:
        safe_x0 = max(env.left_channel_x_max_mm + 3.0, 20.0)
        safe_y0 = max(env.clip_y_page_min_mm + 5.0, 42.0)
        safe_x1 = min(env.y_max_mm - 5.0, 175.0)
        safe_y1 = min(-env.x_min_mm - 12.0, 248.0)

    pitch = float(rules["rule_pitch_mm"])
    em = round(max(4.0, min(5.6, pitch * 0.62)), 1)
    locked_zones: list[dict[str, Any]] = []
    for idx_b, bx in enumerate(boxes):
        if bx["role"] == "teacher_grade_box":
            locked_zones.append({
                "id": f"detected_grade_{idx_b + 1}",
                "label": "自动识别评分/签名栏（锁定禁写）",
                "rect_mm": bx["rect_mm"],
            })

    in_rules = [y for y in rules["rule_ys_mm"] if safe_y0 + 2.0 <= y <= safe_y1 - 4.0]
    first_y = round(max(safe_y0, (in_rules[0] - em - 0.8) if in_rules else safe_y0), 1)
    last_y = round(min(safe_y1, (in_rules[-1] + 2.0) if in_rules else safe_y1), 1)

    blocks: list[dict[str, Any]] = []
    table_bands: list[tuple[float, float]] = []
    for ti, bx in enumerate(boxes):
        if bx["role"] != "table_or_box":
            continue
        x0, y0, x1, y1 = bx["rect_mm"]
        cx0, cy0 = max(safe_x0, x0), max(safe_y0, y0)
        cx1, cy1 = min(safe_x1, x1), min(safe_y1, y1)
        if cx1 - cx0 >= 20.0 and cy1 - cy0 >= 12.0:
            table_bands.append((cy0, cy1))
            blocks.append({
                "id": f"tbl_detected_{ti + 1}",
                "kind": "guide_box",
                "label": f"识别到印刷表框 #{ti + 1}（默认跳过，防压印刷线）",
                "x_mm": round(cx0, 1),
                "y_mm": round(cy0, 1),
                "w_mm": round(cx1 - cx0, 1),
                "h_mm": round(cy1 - cy0, 1),
                "font_size_mm": em,
                "line_pitch_mm": pitch,
                "style_preset": "neat_exam",
                "plot_mode": "skip",
                "pen_layer": "pen_1_black",
                "z_mm": None,
                "content": "原纸已印有表格/框线（如需机写填表请改用文本框叠加）",
            })

    table_bands.sort()
    cur_y = first_y
    band_idx = 0
    for by0, by1 in table_bands:
        if by0 - cur_y >= pitch * 2.0:
            band_idx += 1
            blocks.append({
                "id": f"txt_zone_{band_idx}",
                "kind": "text",
                "label": f"自动贴线书写区 #{band_idx}",
                "x_mm": round(safe_x0 + 2.0, 1),
                "y_mm": round(cur_y, 1),
                "w_mm": round(safe_x1 - safe_x0 - 4.0, 1),
                "h_mm": round(by0 - cur_y - 2.0, 1),
                "font_size_mm": em,
                "line_pitch_mm": pitch,
                "char_spacing_mm": 0.0,
                "style_preset": "highschool_normal",
                "plot_mode": "write",
                "pen_layer": "pen_1_black",
                "z_mm": None,
                "content": "一、实验原理与记录\n（已自动对齐实拍报告纸横线，可直接改字或导入 PDF 自动填满）",
            })
        cur_y = max(cur_y, by1 + 3.0)

    if last_y - cur_y >= max(16.0, pitch * 2.0):
        band_idx += 1
        blocks.append({
            "id": f"txt_zone_{band_idx}",
            "kind": "text",
            "label": "实验报告正文书写区（已贴合实拍横线）" if band_idx == 1 else f"自动贴线书写区 #{band_idx}",
            "x_mm": round(safe_x0 + 2.0, 1),
            "y_mm": round(cur_y, 1),
            "w_mm": round(safe_x1 - safe_x0 - 4.0, 1),
            "h_mm": round(last_y - cur_y, 1),
            "font_size_mm": em,
            "line_pitch_mm": pitch,
            "char_spacing_mm": 0.0,
            "style_preset": "highschool_normal",
            "plot_mode": "write",
            "pen_layer": "pen_1_black",
            "z_mm": None,
            "content": "一、实验目的与原理\n（本区块已根据实拍纸张自动生成，支持直接编辑或一键导入 PDF 排版）",
        })

    paper_profile: dict[str, Any] = {
        "preset": "scanned_custom",
        "label": f"实拍自动生成模板 ({template_name})",
        "width_mm": 210.0,
        "height_mm": 297.0,
        "margin_left_mm": round(safe_x0, 1),
        "margin_right_mm": round(210.0 - safe_x1, 1),
        "margin_top_mm": round(safe_y0, 1),
        "margin_bottom_mm": round(297.0 - safe_y1, 1),
        "rule_pitch_mm": pitch,
        "grid_pitch_mm": float(rules["grid_pitch_mm"]),
        "detected_rule_ys_mm": rules["rule_ys_mm"],
        "show_rules": bool(rules["ruled_detected"]),
        "show_grid": bool(rules["grid_detected"]),
        "hole_keepout_x_max_mm": 0.0,
        "locked_zones": locked_zones,
        "safe_box_mm": [round(safe_x0, 1), round(safe_y0, 1), round(safe_x1, 1), round(safe_y1, 1)],
        "template_bg_url": bg_preview_url,
    }

    frame = detect_printed_frame_mm(rect_bgr, px_per_mm)
    layout = {
        "schema_version": "sciscribe-layout-v2",
        "name": template_name,
        "title": f"实拍实验报告套模版（行距 {pitch:g} mm）",
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "paper": paper_profile,
        "defaults": {
            "font_size_mm": em,
            "line_pitch_mm": pitch,
            "char_spacing_mm": 0.0,
            "style_preset": "highschool_normal",
            "seed": 42,
            "z_mm": None,
            "feed_mm_min": None,
            "external_fonts": [],
        },
        "pages": [
            {
                "page_index": 1,
                "title": "第 1 页（由实拍纸张自动生成）",
                "bg_preview_url": bg_preview_url,
                "bg_opacity": 0.55,
                "anchor_frame_mm": frame,
                "locked_zones": [],
                "se2": None,
                "blocks": blocks,
            }
        ],
    }

    return {
        "ok": True,
        "analysis": {
            "ruled_detected": rules["ruled_detected"],
            "grid_detected": rules["grid_detected"],
            "rule_count": rules["rule_count"],
            "rule_pitch_mm": pitch,
            "first_rule_y_mm": rules["first_rule_y_mm"],
            "detected_boxes": boxes,
            "safe_box_mm": paper_profile["safe_box_mm"],
        },
        "paper": paper_profile,
        "layout": layout,
    }


def detect_printed_frame_mm(rect_bgr: np.ndarray, px_per_mm: float = 4.0) -> dict[str, Any] | None:
    """Detect the crisp rectangular printed outer frame (or fallback white-paper edge) on a 1:1 bed image."""
    if rect_bgr is None or rect_bgr.size == 0:
        return None
    k = float(px_per_mm)
    rg = cv2.cvtColor(rect_bgr, cv2.COLOR_BGR2GRAY) if rect_bgr.ndim == 3 else rect_bgr
    blur = cv2.GaussianBlur(rg, (5, 5), 0)
    edges = cv2.Canny(blur, 40, 120)
    edges = cv2.dilate(edges, np.ones((3, 3), np.uint8), iterations=1)
    cnts, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    best: tuple[float, np.ndarray, float, float, str] | None = None
    for c in cnts:
        area = cv2.contourArea(c)
        if area < (60.0 * k) * (80.0 * k) or area > (198.0 * k) * (270.0 * k):
            continue
        peri = cv2.arcLength(c, True)
        approx = cv2.approxPolyDP(c, 0.015 * peri, True)
        if len(approx) == 4 and cv2.isContourConvex(approx):
            pts = approx.reshape(4, 2) / k
            q = _order_quad_points(pts)
            w_mm = 0.5 * (float(np.linalg.norm(q[1] - q[0])) + float(np.linalg.norm(q[2] - q[3])))
            h_mm = 0.5 * (float(np.linalg.norm(q[3] - q[0])) + float(np.linalg.norm(q[2] - q[1])))
            if 85.0 <= w_mm <= 192.0 and 110.0 <= h_mm <= 260.0:
                if best is None or area > best[0]:
                    best = (area, q, w_mm, h_mm, "printed_frame")

    # Fallback: detect bright white sheet quadrilateral against dark plotter bed
    if best is None:
        _, thr = cv2.threshold(blur, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        closed = cv2.morphologyEx(thr, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (9, 9)))
        cnts2, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for c in sorted(cnts2, key=cv2.contourArea, reverse=True)[:5]:
            area = cv2.contourArea(c)
            if area < (80.0 * k) * (100.0 * k):
                continue
            peri = cv2.arcLength(c, True)
            approx = cv2.approxPolyDP(c, 0.02 * peri, True)
            if len(approx) == 4 and cv2.isContourConvex(approx):
                q = _order_quad_points(approx.reshape(4, 2) / k)
                w_mm = 0.5 * (float(np.linalg.norm(q[1] - q[0])) + float(np.linalg.norm(q[2] - q[3])))
                h_mm = 0.5 * (float(np.linalg.norm(q[3] - q[0])) + float(np.linalg.norm(q[2] - q[1])))
                if 90.0 <= w_mm <= 212.0 and 120.0 <= h_mm <= 298.0:
                    best = (area, q, w_mm, h_mm, "paper_edge")
                    break

    if best is None:
        return None
    _, q, w_mm, h_mm, kind = best
    top_angle = float(np.degrees(np.arctan2(q[1][1] - q[0][1], q[1][0] - q[0][0])))
    cx = float(q[:, 0].mean())
    cy = float(q[:, 1].mean())
    return {
        "kind": kind,
        "quad_mm": [[round(float(p[0]), 2), round(float(p[1]), 2)] for p in q],
        "w_mm": round(w_mm, 2),
        "h_mm": round(h_mm, 2),
        "center_mm": [round(cx, 2), round(cy, 2)],
        "top_angle_deg": round(top_angle, 3),
        "bbox_mm": [round(float(q[:, 0].min()), 1), round(float(q[:, 1].min()), 1), round(float(q[:, 0].max()), 1), round(float(q[:, 1].max()), 1)],
    }


def solve_se2_from_quads(ref_quad_mm: list[list[float]], cur_quad_mm: list[list[float]]) -> dict[str, Any]:
    """Solve exact rigid SE(2) (tx, ty, theta_deg around ref center) mapping reference frame -> current frame."""
    q1 = np.array(ref_quad_mm, dtype=np.float64).reshape(4, 2)
    q2 = np.array(cur_quad_mm, dtype=np.float64).reshape(4, 2)
    c1 = q1.mean(axis=0)
    c2 = q2.mean(axis=0)
    Hcov = (q1 - c1).T @ (q2 - c2)
    U, _, Vt = np.linalg.svd(Hcov)
    R = Vt.T @ U.T
    if np.linalg.det(R) < 0:
        Vt[-1, :] *= -1.0
        R = Vt.T @ U.T
    theta_deg = float(np.degrees(np.arctan2(R[1, 0], R[0, 0])))
    # In layout_engine._apply_se2: nx = cx + dx*c - dy*s + tx -> with origin=(c1[0], c1[1]), tx = c2[0]-c1[0]!
    tx_mm = float(c2[0] - c1[0])
    ty_mm = float(c2[1] - c1[1])
    pred = (q1 - c1) @ R.T + c2
    errs = np.linalg.norm(pred - q2, axis=1)
    rms_mm = float(np.sqrt(np.mean(errs ** 2)))
    return {
        "tx_mm": round(tx_mm, 2),
        "ty_mm": round(ty_mm, 2),
        "theta_deg": round(theta_deg, 3),
        "origin_x_mm": round(float(c1[0]), 2),
        "origin_y_mm": round(float(c1[1]), 2),
        "corner_rms_mm": round(rms_mm, 3),
    }


def build_diy_subpage_from_rectified(
    rect_bgr: np.ndarray,
    *,
    px_per_mm: float = 4.0,
    env: MachineEnvelope,
    calibration_overlay: dict[str, Any] | None = None,
    page_index: int = 1,
    title: str = "",
    bg_preview_url: str = "",
    add_starter_block: bool = True,
) -> dict[str, Any]:
    """Build a clean, PPT-DIY-ready sub-page dict with its own 1:1 photo, opacity, and anchor frame."""
    gray = cv2.cvtColor(rect_bgr, cv2.COLOR_BGR2GRAY) if rect_bgr.ndim == 3 else rect_bgr
    rules = _detect_rules_and_grid(gray, px_per_mm)
    frame = detect_printed_frame_mm(rect_bgr, px_per_mm)
    pitch = float(rules["rule_pitch_mm"])
    em = round(max(4.4, min(5.4, pitch * 0.65)), 1)

    if frame is not None:
        fx0, fy0, fx1, fy1 = frame["bbox_mm"]
        sx0 = max(env.left_channel_x_max_mm + 2.0, fx0 + 3.0)
        sy0 = max(env.clip_y_page_min_mm + 2.0, fy0 + 4.0)
        sx1 = min(env.y_max_mm - 2.0, fx1 - 3.0)
        sy1 = min(-env.x_min_mm - 4.0, fy1 - 4.0)
    else:
        sx0 = max(env.left_channel_x_max_mm + 3.0, 22.0)
        sy0 = max(env.clip_y_page_min_mm + 4.0, 42.0)
        sx1 = min(env.y_max_mm - 4.0, 178.0)
        sy1 = min(-env.x_min_mm - 10.0, 240.0)

    blocks: list[dict[str, Any]] = []
    if add_starter_block and (sx1 - sx0) >= 24.0 and (sy1 - sy0) >= 18.0:
        blocks.append({
            "id": f"p{page_index}_blk_1",
            "kind": "text",
            "label": "书写区 1（可拖动或拉新框）",
            "x_mm": round(sx0, 1),
            "y_mm": round(sy0, 1),
            "w_mm": round(sx1 - sx0, 1),
            "h_mm": round(min(48.0, sy1 - sy0), 1),
            "font_size_mm": em,
            "line_pitch_mm": pitch,
            "char_spacing_mm": 0.0,
            "first_line_indent_mm": 0.0,
            "style_preset": "highschool_normal",
            "plot_mode": "write",
            "pen_layer": "pen_1_black",
            "z_mm": None,
            "content": "点击此处输入内容，或在画布上方点「+ 拖画写字框」对照半透明原纸自由拉框",
        })

    return {
        "page_index": int(page_index),
        "title": title or f"第 {page_index} 页",
        "bg_preview_url": bg_preview_url,
        "bg_opacity": 0.55,
        "anchor_frame_mm": frame,
        "rules_info": {
            "ruled_detected": rules["ruled_detected"],
            "grid_detected": rules["grid_detected"],
            "rule_pitch_mm": pitch,
            "rule_count": rules["rule_count"],
        },
        "locked_zones": [],
        "se2": None,
        "blocks": blocks,
    }


def _extract_frame_patch(rect_bgr: np.ndarray, frame: dict[str, Any] | None, px_per_mm: float) -> np.ndarray:
    gray = cv2.cvtColor(rect_bgr, cv2.COLOR_BGR2GRAY) if rect_bgr.ndim == 3 else rect_bgr
    if frame is not None and isinstance(frame.get("quad_mm"), list) and len(frame["quad_mm"]) == 4:
        src = np.array(frame["quad_mm"], dtype=np.float32) * float(px_per_mm)
        dst = np.array([[0, 0], [159, 0], [159, 199], [0, 199]], dtype=np.float32)
        M = cv2.getPerspectiveTransform(src, dst)
        patch = cv2.warpPerspective(gray, M, (160, 200))
    else:
        patch = cv2.resize(gray, (160, 200), interpolation=cv2.INTER_AREA)
    # High-pass printed ink mask (robust to lighting differences across photos)
    blur = cv2.GaussianBlur(patch, (15, 15), 0)
    hp = cv2.subtract(blur, patch)
    return hp.astype(np.float32)


def align_live_photo_to_layout(
    img_bgr: np.ndarray,
    layout: dict[str, Any],
    cfg: VisionConfig,
    runs_dir: Path,
    *,
    target_page_index: int | None = None,
    auto_match_page: bool = True,
    extra_bed_markers_mm: dict[str, list[float]] | None = None,
) -> dict[str, Any]:
    """Rectify a live clamped-paper photo via bed ArUco, match sub-page, and solve rigid SE(2)."""
    if img_bgr is None or img_bgr.size == 0:
        raise SafetyError("empty image supplied for live paper alignment")

    # Try strict 5-marker registration first, then rotation-invariant 4-marker, then local calibrated bed markers!
    rect, reg_info = rectify_to_bed(img_bgr, cfg)
    used_four_fallback = False
    if rect is None or not reg_info.get("registered"):
        cfg4 = copy.deepcopy(cfg)
        cfg4.allow_four_markers = True
        cfg4.min_markers = 4
        cfg4.camera_rotate_deg = 0
        rect, reg_info = rectify_to_bed(img_bgr, cfg4)
        used_four_fallback = bool(rect is not None and reg_info.get("registered") and int(reg_info.get("markers_matched") or 0) == 4)

    if (rect is None or not reg_info.get("registered")) and extra_bed_markers_mm:
        cfg_ext = copy.deepcopy(cfg)
        cfg_ext.bed_markers_mm = {int(k): (float(v[0]), float(v[1])) for k, v in extra_bed_markers_mm.items()}
        cfg_ext.camera_rotate_deg = 0
        cfg_ext.allow_four_markers = True
        cfg_ext.min_markers = 4
        rect_ext, reg_ext = rectify_to_bed(img_bgr, cfg_ext)
        if rect_ext is not None and reg_ext.get("registered"):
            rect, reg_info = rect_ext, reg_ext
            used_four_fallback = bool(int(reg_ext.get("markers_matched") or 0) == 4)
        elif int(reg_ext.get("markers_matched") or 0) > int(reg_info.get("markers_matched") or 0):
            reg_info = reg_ext

    # Also build annotated raw marker preview so user immediately sees which markers were detected/covered!
    raw_details = detect_aruco_details(img_bgr)
    matched_set = set(reg_info.get("matched_ids") or [])
    vis = img_bgr.copy()
    for mid, info_m in raw_details.items():
        pts = np.array(info_m["corners"], dtype=np.int32).reshape(-1, 1, 2)
        col = (34, 197, 94) if mid in matched_set else (245, 158, 11)
        cv2.polylines(vis, [pts], True, col, 3)
        cx, cy = int(info_m["center_px"][0]), int(info_m["center_px"][1])
        cv2.putText(vis, str(mid), (cx - 12, cy - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.7, col, 2)
    max_dim = max(vis.shape[:2])
    if max_dim > 1200:
        sc = 1200.0 / max_dim
        vis = cv2.resize(vis, (int(vis.shape[1] * sc), int(vis.shape[0] * sc)), interpolation=cv2.INTER_AREA)
    ok_enc, buf_vis = cv2.imencode(".jpg", vis, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
    marker_preview_name = f"align_markers_{int(time.time() * 1000)}.jpg"
    if ok_enc:
        (runs_dir / marker_preview_name).write_bytes(buf_vis.tobytes())
    marker_preview_url = f"/runs/{marker_preview_name}"

    if rect is None or not reg_info.get("registered"):
        n_matched = int(reg_info.get("markers_matched") or 0)
        n_det = int(reg_info.get("markers_detected") or 0)
        return {
            "ok": False,
            "aligned": False,
            "code": "INSUFFICIENT_BED_MARKERS",
            "error": (
                f"只识别到 {n_matched} 个已标定底板码（画面共检测到 {n_det} 个码，至少需要 4 个）。"
                "常见原因：白纸边缘往左/上滑动压住了底板小黑码，请把纸往内稍微挪开 3 mm 露出四周黑码后再拍。"
            ),
            "reg_info": reg_info,
            "marker_preview_url": marker_preview_url,
        }

    ts_ms = int(time.time() * 1000)
    aligned_fname = f"live_aligned_{ts_ms}.jpg"
    ok_r, buf_r = cv2.imencode(".jpg", rect, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
    if ok_r:
        (runs_dir / aligned_fname).write_bytes(buf_r.tobytes())
        (runs_dir / "latest_rectified.jpg").write_bytes(buf_r.tobytes())
    aligned_bg_url = f"/runs/{aligned_fname}"

    live_frame = detect_printed_frame_mm(rect, cfg.rectified_px_per_mm)
    pages = layout.get("pages") if isinstance(layout.get("pages"), list) else []
    page_scores: list[dict[str, Any]] = []
    live_patch = _extract_frame_patch(rect, live_frame, cfg.rectified_px_per_mm)

    for pg in pages:
        pidx = int(pg.get("page_index") or 1)
        bg_u = str(pg.get("bg_preview_url") or "")
        score = 0.0
        if bg_u.startswith("/runs/"):
            rel = bg_u[len("/runs/"):].split("?", 1)[0]
            ref_path = runs_dir / rel
            if ref_path.is_file():
                ref_img = cv2.imdecode(np.frombuffer(ref_path.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
                if ref_img is not None and ref_img.size > 0:
                    ref_patch = _extract_frame_patch(ref_img, pg.get("anchor_frame_mm"), cfg.rectified_px_per_mm)
                    a = live_patch - live_patch.mean()
                    b = ref_patch - ref_patch.mean()
                    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
                    if denom > 1e-6:
                        score = max(0.0, float(np.sum(a * b) / denom))
        page_scores.append({"page_index": pidx, "title": str(pg.get("title") or f"第 {pidx} 页"), "score": round(score, 3)})

    best_match = max(page_scores, key=lambda x: x["score"]) if page_scores else None
    chosen_idx = int(target_page_index) if target_page_index else (best_match["page_index"] if best_match else 1)
    if auto_match_page and best_match and best_match["score"] >= 0.35:
        chosen_idx = best_match["page_index"]

    ref_page = next((pg for pg in pages if int(pg.get("page_index") or 0) == chosen_idx), None)
    ref_frame = ref_page.get("anchor_frame_mm") if isinstance(ref_page, dict) else None

    se2: dict[str, Any] | None = None
    frame_note = ""
    if live_frame is not None and ref_frame is not None and ref_frame.get("quad_mm"):
        se2 = solve_se2_from_quads(ref_frame["quad_mm"], live_frame["quad_mm"])
        se2["aligned_bg_url"] = aligned_bg_url
        se2["matched_markers"] = reg_info.get("markers_matched")
        se2["bed_rms_mm"] = reg_info.get("error_mm")
        se2["source"] = f"bed_aruco+{live_frame['kind']}"
        frame_note = (
            f"已锁定纸面{('大黑框' if live_frame['kind'] == 'printed_frame' else '纸边')}，"
            f"偏转 {se2['theta_deg']:+.2f}°，偏移 Δx {se2['tx_mm']:+.1f} mm / Δy {se2['ty_mm']:+.1f} mm"
            f"（角点拟合 RMS {se2['corner_rms_mm']:.2f} mm）"
        )
    elif live_frame is not None:
        # No reference frame stored on template yet: store zero-delta SE(2) and offer live_frame as reference!
        se2 = {
            "tx_mm": 0.0,
            "ty_mm": 0.0,
            "theta_deg": 0.0,
            "origin_x_mm": live_frame["center_mm"][0],
            "origin_y_mm": live_frame["center_mm"][1],
            "corner_rms_mm": 0.0,
            "aligned_bg_url": aligned_bg_url,
            "matched_markers": reg_info.get("markers_matched"),
            "bed_rms_mm": reg_info.get("error_mm"),
            "source": "bed_aruco_only_no_ref_frame",
        }
        frame_note = "已完成底板 1:1 矫正并叠图；当前子页尚未建立参考黑框，已设为基准位（0° 偏移）。"
    else:
        se2 = {
            "tx_mm": 0.0,
            "ty_mm": 0.0,
            "theta_deg": 0.0,
            "origin_x_mm": 105.0,
            "origin_y_mm": 148.5,
            "corner_rms_mm": 0.0,
            "aligned_bg_url": aligned_bg_url,
            "matched_markers": reg_info.get("markers_matched"),
            "bed_rms_mm": reg_info.get("error_mm"),
            "source": "bed_aruco_only",
        }
        frame_note = "已完成底板 1:1 矫正并叠图（未检出明显外框，请对照半透明实拍底图确认位置）。"

    warnings: list[str] = []
    if used_four_fallback:
        warnings.append("仅识别到 4 个底板码（无冗余校验），建议把纸稍微居中以露出 ≥5 个底板码。")

    return {
        "ok": True,
        "aligned": True,
        "reg_info": reg_info,
        "live_frame_mm": live_frame,
        "se2": se2,
        "aligned_bg_url": aligned_bg_url,
        "marker_preview_url": marker_preview_url,
        "matched_page_index": chosen_idx,
        "recommended_page": best_match,
        "page_scores": page_scores,
        "summary": frame_note,
        "warnings": warnings,
    }
