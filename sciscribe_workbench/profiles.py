"""Persistent human/agent profiles, sheet occupancy tracker, and .sciscribe.json layout store.

Directory layout under base_dir:
- config/machine_profile.json  : machine envelope, serial port, Z ceiling, clip keep-out
- config/vision_profile.json   : camera mode/URL/USB index, real bed marker mm coords, thresholds
- state/.workbench_token       : API token & server URL (strictly outside static /runs/)
- state/cli_session.json       : short-lived CLI helper cache (last job_id, hash, arm token)
- state/sheet_occupancy.json   : sheet_id -> written bounding boxes to prevent cross-batch overlap
- layouts/*.sciscribe.json     : human- and agent-editable STEM layout documents
"""
from __future__ import annotations

import copy
import json
import math
import time
from pathlib import Path
from typing import Any

from .safety import MachineEnvelope, PenProfile, SafetyError

DEFAULT_BED_MARKERS_MM: dict[int, tuple[float, float]] = {
    4: (10.0, 20.0),
    5: (200.0, 20.0),
    6: (200.0, 285.0),
    7: (10.0, 285.0),
    8: (200.0, 152.0),
    9: (10.0, 152.0),
    10: (105.0, 18.0),
    11: (105.0, 285.0),
}


def default_machine_profile() -> dict[str, Any]:
    """Generic public-safe machine defaults (machine-specific values live ONLY in local config/)."""
    return {
        "profile_version": "machine-v0.4.1",
        "machine_name": "Universal GRBL Plotter (Generic)",
        "serial_port": "",  # empty = safe Mock mode; configure real COM port locally only
        "baudrate": 115200,
        "x_min_mm": -270.0,
        "x_max_mm": 0.0,
        "y_min_mm": 0.0,
        "y_max_mm": 190.0,
        "clip_y_page_min_mm": 35.0,
        "clip_box_page_mm": [35.0, 0.0, 145.0, 35.0],
        "left_channel_x_max_mm": 15.0,
        "z_up_mm": 0.0,
        "z_max_mm": 8.5,
        "default_z_mm": 2.5,
        "z_approach_mm": 0.0,  # 0.0 = single-stage; set e.g. 5.4 in local config for 2-stage soft landing
        "z_approach_feed_mm_min": 240.0,
        "z_touch_feed_mm_min": 60.0,
        "z_lift_feed_mm_min": 400.0,
        "max_feed_mm_min": 3500.0,
        "default_feed_mm_min": 1200.0,
        "max_strokes_per_batch": 4000,
        "max_dwell_ms": 500,
        "wco_expected_mm": [0.0, 0.0, 0.0],
        "start_pos_tolerance_mm": 0.5,
        "end_pos_tolerance_mm": 0.5,
    }


def default_vision_profile() -> dict[str, Any]:
    """Generic public-safe vision defaults (personal LAN IP lives ONLY in local config/)."""
    return {
        "profile_version": "vision-v0.4.1",
        "camera_mode": "mock",  # "mock" | "ip_webcam" | "usb"
        "camera_url": "",  # configure local IP Webcam URL in config/vision_profile.json
        "usb_index": 0,
        "camera_rotate_deg": 0,  # 0 | 90 | 180 | 270 (clockwise rotation before ArUco/paper detection)
        "bed_markers_mm": {str(k): [v[0], v[1]] for k, v in DEFAULT_BED_MARKERS_MM.items()},
        "rectified_px_per_mm": 4.0,
        "page_w_mm": 210.0,
        "page_h_mm": 297.0,
        "min_markers": 5,  # >=5 provides redundant LOO homography error check
        "allow_four_markers": False,
        "max_reproj_mm": 1.8,
        "ink_diff_threshold": 20,
        "connected_coverage_min": 0.72,
        "max_gap_mm": 2.5,
        "local_bg_kernel_mm": 12.0,
        "camera_matrix": None,
        "dist_coeffs": None,
    }


def default_pen_profiles() -> dict[str, dict[str, Any]]:
    """Generic public-safe multi-pen profiles (machine-specific calibrated Z lives ONLY in local config/)."""
    return {
        "pen_1_black": PenProfile(
            pen_id="pen_1_black",
            label="0.5 mm 黑色中性笔 (Black Gel)",
            pen_type="gel",
            tip_mm=0.5,
            color="#1e293b",
            mount_height_mm=3.5,
            lead_extend_mm=0.0,
            z_up_mm=0.0,
            z_approach_mm=0.0,
            z_down_mm=2.5,
            z_max_mm=8.5,
            z_approach_feed_mm_min=240.0,
            z_touch_feed_mm_min=60.0,
            z_lift_feed_mm_min=400.0,
            feed_mm_min=1200.0,
            corner_feed_mm_min=900.0,
            lift_dwell_ms=60,
            offset_dx_mm=0.0,
            offset_dy_mm=0.0,
            pause_every_mm=0.0,
            min_segment_mm=0.12,
            min_hatch_spacing_mm=0.6,
        ).to_dict(),
        "pen_2_pencil": PenProfile(
            pen_id="pen_2_pencil",
            label="0.5 mm 弹性自动铅笔 (HB Pencil)",
            pen_type="pencil",
            tip_mm=0.5,
            color="#52525b",
            mount_height_mm=3.5,
            lead_extend_mm=1.2,
            z_up_mm=0.0,
            z_approach_mm=0.0,
            z_down_mm=2.3,
            z_max_mm=8.0,
            z_approach_feed_mm_min=220.0,
            z_touch_feed_mm_min=45.0,
            z_lift_feed_mm_min=360.0,
            feed_mm_min=850.0,
            corner_feed_mm_min=550.0,
            lift_dwell_ms=80,
            offset_dx_mm=0.0,
            offset_dy_mm=0.0,
            pause_every_mm=1200.0,
            min_segment_mm=0.20,
            min_hatch_spacing_mm=0.8,
        ).to_dict(),
    }


PAPER_PRESETS: dict[str, dict[str, Any]] = {
    "lab_report_a4": {
        "preset": "lab_report_a4",
        "label": "通用 A4 横线实验报告纸（8 mm 行距）",
        "width_mm": 210.0,
        "height_mm": 297.0,
        "margin_left_mm": 20.0,
        "margin_right_mm": 25.0,
        "margin_top_mm": 42.0,
        "margin_bottom_mm": 30.0,
        "rule_pitch_mm": 8.0,
        "grid_pitch_mm": 0.0,
        "show_rules": True,
        "show_grid": False,
        "hole_keepout_x_max_mm": 0.0,
        "locked_zones": [
            {"id": "teacher_grade", "label": "教师评分/签名栏（锁定禁写）", "rect_mm": [148.0, 248.0, 185.0, 266.0]},
        ],
    },
    "millimeter_grid_a4": {
        "preset": "millimeter_grid_a4",
        "label": "A4 毫米坐标纸（5 mm / 10 mm 网格）",
        "width_mm": 210.0,
        "height_mm": 297.0,
        "margin_left_mm": 20.0,
        "margin_right_mm": 25.0,
        "margin_top_mm": 40.0,
        "margin_bottom_mm": 30.0,
        "rule_pitch_mm": 10.0,
        "grid_pitch_mm": 5.0,
        "show_rules": False,
        "show_grid": True,
        "hole_keepout_x_max_mm": 0.0,
        "locked_zones": [],
    },
    "looseleaf_a4_left_holes": {
        "preset": "looseleaf_a4_left_holes",
        "label": "A4 左侧装订孔活页纸（左 26 mm 避孔）",
        "width_mm": 210.0,
        "height_mm": 297.0,
        "margin_left_mm": 28.0,
        "margin_right_mm": 25.0,
        "margin_top_mm": 42.0,
        "margin_bottom_mm": 30.0,
        "rule_pitch_mm": 8.0,
        "grid_pitch_mm": 0.0,
        "show_rules": True,
        "show_grid": False,
        "hole_keepout_x_max_mm": 26.0,
        "locked_zones": [],
    },
    "blank_a4": {
        "preset": "blank_a4",
        "label": "空白 A4 散页纸",
        "width_mm": 210.0,
        "height_mm": 297.0,
        "margin_left_mm": 20.0,
        "margin_right_mm": 25.0,
        "margin_top_mm": 40.0,
        "margin_bottom_mm": 30.0,
        "rule_pitch_mm": 8.0,
        "grid_pitch_mm": 0.0,
        "show_rules": False,
        "show_grid": False,
        "hole_keepout_x_max_mm": 0.0,
        "locked_zones": [],
    },
}


def list_paper_presets() -> list[dict[str, Any]]:
    return [copy.deepcopy(v) for v in PAPER_PRESETS.values()]


def default_physics_mechanics_dual_pen_layout() -> dict[str, Any]:
    """v0.5 Route A two-page dual-pen showcase: 大物实验 (Page 1) + 材料力学梁受力/剪力弯矩图 (Page 2)."""
    return {
        "schema_version": "sciscribe-layout-v2",
        "name": "physics_mechanics_dual_pen",
        "title": "大物与力学双笔综合实验报告（黑笔正文 + 铅笔画图）",
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "paper": copy.deepcopy(PAPER_PRESETS["lab_report_a4"]),
        "defaults": {
            "font_size_mm": 5.4,
            "line_pitch_mm": 8.0,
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
                "title": "第 1 页：大物杨氏模量实验（原理、装置、三线表与拟合图）",
                "blocks": [
                    {
                        "id": "p1_title",
                        "kind": "text",
                        "label": "实验标题",
                        "x_mm": 22.0,
                        "y_mm": 40.0,
                        "w_mm": 156.0,
                        "h_mm": 12.0,
                        "font_size_mm": 6.2,
                        "line_pitch_mm": 8.5,
                        "style_preset": "neat_exam",
                        "plot_mode": "write",
                        "pen_layer": "pen_1_black",
                        "z_mm": None,
                        "content": "实验三：光杠杆拉伸法测金属丝杨氏弹性模量",
                    },
                    {
                        "id": "p1_principle",
                        "kind": "text",
                        "label": "实验原理（黑笔）",
                        "x_mm": 22.0,
                        "y_mm": 54.0,
                        "w_mm": 88.0,
                        "h_mm": 52.0,
                        "font_size_mm": 5.0,
                        "line_pitch_mm": 7.8,
                        "style_preset": "highschool_normal",
                        "plot_mode": "write",
                        "pen_layer": "pen_1_black",
                        "z_mm": None,
                        "content": "一、实验原理\n由光杠杆放大原理得：\n$$E = \\frac{8 F L D}{\\pi d^2 b \\Delta n}$$\n逐差法处理 $\\Delta n$ 与拉力 $F$。",
                    },
                    {
                        "id": "p1_apparatus",
                        "kind": "stem_diagram",
                        "label": "光杠杆与拉伸装置（铅笔）",
                        "x_mm": 114.0,
                        "y_mm": 54.0,
                        "w_mm": 64.0,
                        "h_mm": 52.0,
                        "plot_mode": "pen_layer",
                        "pen_layer": "pen_2_pencil",
                        "z_mm": None,
                        "content": "图1 光杠杆拉伸法光路示意图",
                        "diagram": {
                            "title": "光杠杆示意",
                            "hand_sketch": 0.25,
                            "elements": [
                                {"type": "stand", "x": 18, "y": 46, "w": 22, "h": 34},
                                {"type": "spring", "x0": 18, "y0": 12, "x1": 18, "y1": 29, "coils": 5},
                                {"type": "mass_block", "x": 18, "y": 33, "w": 10, "h": 8, "label": "m"},
                                {"type": "mirror", "x": 32, "y": 24, "h": 14, "angle_deg": 18, "label": "M"},
                                {"type": "screen", "x": 56, "y": 24, "h": 28, "label": "标尺"},
                                {"type": "ray", "x0": 54, "y0": 16, "x1": 33, "y1": 24},
                                {"type": "ray", "x0": 33, "y0": 24, "x1": 54, "y1": 34},
                            ],
                        },
                    },
                    {
                        "id": "p1_table",
                        "kind": "data_table",
                        "label": "表1 原始数据三线表（铅笔）",
                        "x_mm": 22.0,
                        "y_mm": 110.0,
                        "w_mm": 156.0,
                        "h_mm": 48.0,
                        "font_size_mm": 4.2,
                        "plot_mode": "pen_layer",
                        "pen_layer": "pen_2_pencil",
                        "z_mm": None,
                        "content": "表1 砝码质量与标尺读数记录",
                        "table": {
                            "style": "three_line",
                            "headers": ["序号", "m/kg", "n增/mm", "n减/mm", "n均/mm"],
                            "rows": [
                                ["1", "1.0", "12.4", "12.6", "12.5"],
                                ["2", "2.0", "24.8", "25.0", "24.9"],
                                ["3", "3.0", "37.2", "37.6", "37.4"],
                                ["4", "4.0", "49.7", "49.9", "49.8"],
                                ["5", "5.0", "62.1", "62.5", "62.3"],
                            ],
                        },
                    },
                    {
                        "id": "p1_plot",
                        "kind": "data_plot",
                        "label": "图2 线性拟合图（铅笔）",
                        "x_mm": 22.0,
                        "y_mm": 164.0,
                        "w_mm": 122.0,
                        "h_mm": 78.0,
                        "font_size_mm": 4.0,
                        "plot_mode": "pen_layer",
                        "pen_layer": "pen_2_pencil",
                        "z_mm": None,
                        "content": "Δn-m 最小二乘线性拟合图",
                        "plot": {
                            "title": "n-m Linear Fit",
                            "x_label": "m / kg",
                            "y_label": "n / mm",
                            "x_values": [1.0, 2.0, 3.0, 4.0, 5.0],
                            "y_values": [12.5, 24.9, 37.4, 49.8, 62.3],
                            "y_err": [0.8, 0.8, 0.9, 0.8, 0.9],
                            "fit_mode": "linear",
                            "marker": "odot",
                            "grid": True,
                            "show_fit_eq": True,
                        },
                    },
                ],
            },
            {
                "page_index": 2,
                "title": "第 2 页：材料力学梁受力图、剪力弯矩图与误差讨论",
                "blocks": [
                    {
                        "id": "p2_beam",
                        "kind": "beam_diagram",
                        "label": "图3 简支梁受力与剪力弯矩图（铅笔）",
                        "x_mm": 22.0,
                        "y_mm": 44.0,
                        "w_mm": 156.0,
                        "h_mm": 116.0,
                        "font_size_mm": 4.0,
                        "plot_mode": "pen_layer",
                        "pen_layer": "pen_2_pencil",
                        "z_mm": None,
                        "content": "简支梁 FBD + Fs + M 矢量图",
                        "beam": {
                            "length_m": 4.0,
                            "supports": [
                                {"type": "pin", "pos_m": 0.0, "label": "A"},
                                {"type": "roller", "pos_m": 4.0, "label": "B"},
                            ],
                            "loads": [
                                {"type": "udl", "start_m": 0.0, "end_m": 2.0, "q_kn_m": 4.0, "label": "q=4kN/m"},
                                {"type": "point", "pos_m": 3.0, "mag_kn": 6.0, "label": "F=6kN"},
                            ],
                            "show_fbd": True,
                            "show_shear": True,
                            "show_moment": True,
                            "hatch_spacing_mm": 3.2,
                        },
                    },
                    {
                        "id": "p2_analysis",
                        "kind": "text",
                        "label": "力学校核与误差分析（黑笔）",
                        "x_mm": 22.0,
                        "y_mm": 168.0,
                        "w_mm": 156.0,
                        "h_mm": 72.0,
                        "font_size_mm": 5.2,
                        "line_pitch_mm": 8.2,
                        "style_preset": "highschool_normal",
                        "plot_mode": "write",
                        "pen_layer": "pen_1_black",
                        "z_mm": None,
                        "content": "二、力学计算与实验结论\n1. 由静力平衡求得支座反力 $R_A = 7.5\\text{ kN}$，$R_B = 6.5\\text{ kN}$。\n2. 剪力过零点位于 $x = 1.875\\text{ m}$，对应最大弯矩 $M_{\\max} = 7.03\\text{ kN}\\cdot\\text{m}$。\n3. 铅笔双遍绘制与黑笔正文对齐误差小于 $0.5\\text{ mm}$。",
                    },
                ],
            },
        ],
    }


def default_lab_report_layout() -> dict[str, Any]:
    return {
        "schema_version": "sciscribe-layout-v1",
        "name": "default_lab_report",
        "title": "大学物理实验报告（示例模板）",
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "paper": {
            "preset": "lab_report_a4",
            "width_mm": 210.0,
            "height_mm": 297.0,
            "margin_left_mm": 20.0,
            "margin_right_mm": 25.0,
            "margin_top_mm": 42.0,
            "margin_bottom_mm": 30.0,
            "rule_pitch_mm": 8.0,
            "show_rules": True,
        },
        "defaults": {
            "font_size_mm": 5.6,
            "line_pitch_mm": 8.0,
            "char_spacing_mm": 0.0,
            "style_preset": "highschool_normal",
            "seed": 42,
            "z_mm": None,  # inherit active machine profile default_z_mm (never hardcode device Z!)
            "feed_mm_min": None,
            "external_fonts": [],
        },
        "blocks": [
            {
                "id": "blk_title",
                "kind": "text",
                "label": "实验标题",
                "x_mm": 22.0,
                "y_mm": 40.0,
                "w_mm": 156.0,
                "h_mm": 16.0,
                "font_size_mm": 6.4,
                "line_pitch_mm": 9.0,
                "char_spacing_mm": 0.0,
                "style_preset": "neat_exam",
                "plot_mode": "write",
                "pen_layer": "pen_1_black",
                "z_mm": None,
                "content": "实验三：用拉伸法测金属丝的杨氏弹性模量",
            },
            {
                "id": "blk_principle",
                "kind": "text",
                "label": "实验原理与公式",
                "x_mm": 22.0,
                "y_mm": 60.0,
                "w_mm": 94.0,
                "h_mm": 70.0,
                "font_size_mm": 5.4,
                "line_pitch_mm": 8.5,
                "char_spacing_mm": 0.0,
                "style_preset": "highschool_normal",
                "plot_mode": "write",
                "pen_layer": "pen_1_black",
                "z_mm": None,
                "content": "一、实验原理\n金属丝受力 $F$ 伸长 $\\Delta L$，由光杠杆放大得：\n$$E = \\frac{8 F L D}{\\pi d^2 b \\Delta n}$$\n其中 $L$ 为原长，$d$ 为直径。",
            },
            {
                "id": "blk_fig_keepout",
                "kind": "figure_keepout",
                "label": "光杠杆示意图（留白手绘区）",
                "x_mm": 120.0,
                "y_mm": 60.0,
                "w_mm": 58.0,
                "h_mm": 70.0,
                "font_size_mm": 4.8,
                "line_pitch_mm": 7.0,
                "char_spacing_mm": 0.0,
                "style_preset": "neat_exam",
                "plot_mode": "skip",
                "pen_layer": "pencil_manual",
                "z_mm": None,
                "content": "图1 光杠杆原理示意图（机器跳过不落笔，后期铅笔手绘）",
            },
            {
                "id": "blk_table_guide",
                "kind": "guide_box",
                "label": "数据记录表（仅点四角定位）",
                "x_mm": 22.0,
                "y_mm": 136.0,
                "w_mm": 156.0,
                "h_mm": 42.0,
                "font_size_mm": 5.0,
                "line_pitch_mm": 8.0,
                "char_spacing_mm": 0.0,
                "style_preset": "neat_exam",
                "plot_mode": "guide_marks",
                "pen_layer": "pen_1_black",
                "z_mm": None,
                "content": "表1 砝码质量 m 与望远镜读数 n 记录区",
            },
            {
                "id": "blk_conclusion",
                "kind": "text",
                "label": "误差分析与结论",
                "x_mm": 22.0,
                "y_mm": 186.0,
                "w_mm": 156.0,
                "h_mm": 62.0,
                "font_size_mm": 5.4,
                "line_pitch_mm": 8.5,
                "char_spacing_mm": 0.0,
                "style_preset": "highschool_normal",
                "plot_mode": "write",
                "pen_layer": "pen_1_black",
                "z_mm": None,
                "content": "二、实验结果与误差讨论\n1. 测得钢丝杨氏模量 $E = (2.01 \\pm 0.04) \\times 10^{11}\\text{ Pa}$，标定水样 $\\text{H}_2\\text{O}$ 恒温 $20\\text{ }^\\circ\\text{C}$。\n2. 直径 $d$ 以平方项进入分母，是主要不确定度来源。",
            },
        ],
    }


def _finite_float(val: Any, name: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise SafetyError(f"{name} must be numeric, got {val!r}")
    v = float(val)
    if not math.isfinite(v):
        raise SafetyError(f"{name} must be finite, got {val!r}")
    return v


def machine_profile_to_envelope(prof: dict[str, Any], *, is_mock: bool) -> MachineEnvelope:
    """Validate and convert machine_profile dict into a strict MachineEnvelope."""
    clip_raw = prof.get("clip_box_page_mm", [35.0, 0.0, 145.0, 35.0])
    if not isinstance(clip_raw, (list, tuple)) or len(clip_raw) != 4:
        raise SafetyError("clip_box_page_mm must be a 4-element [x0, y0, x1, y1] list")
    clip_box = tuple(_finite_float(v, f"clip_box_page_mm[{i}]") for i, v in enumerate(clip_raw))
    wco_raw = prof.get("wco_expected_mm", [0.0, 0.0, 0.0])
    if not isinstance(wco_raw, (list, tuple)) or len(wco_raw) != 3:
        raise SafetyError("wco_expected_mm must be a 3-element [x, y, z] list")
    wco_expected = tuple(_finite_float(v, f"wco_expected_mm[{i}]") for i, v in enumerate(wco_raw))

    return MachineEnvelope(
        x_min_mm=_finite_float(prof.get("x_min_mm", -270.0), "x_min_mm"),
        x_max_mm=_finite_float(prof.get("x_max_mm", 0.0), "x_max_mm"),
        y_min_mm=_finite_float(prof.get("y_min_mm", 0.0), "y_min_mm"),
        y_max_mm=_finite_float(prof.get("y_max_mm", 190.0), "y_max_mm"),
        clip_y_page_min_mm=_finite_float(prof.get("clip_y_page_min_mm", 35.0), "clip_y_page_min_mm"),
        clip_box_page_mm=clip_box,  # type: ignore[arg-type]
        left_channel_x_max_mm=_finite_float(prof.get("left_channel_x_max_mm", 15.0), "left_channel_x_max_mm"),
        z_up_mm=_finite_float(prof.get("z_up_mm", 0.0), "z_up_mm"),
        z_max_mm=_finite_float(prof.get("z_max_mm", 8.5), "z_max_mm"),
        default_z_mm=_finite_float(prof.get("default_z_mm", 2.5), "default_z_mm"),
        z_approach_mm=_finite_float(prof.get("z_approach_mm", 0.0), "z_approach_mm"),
        z_approach_feed_mm_min=_finite_float(prof.get("z_approach_feed_mm_min", 240.0), "z_approach_feed_mm_min"),
        z_touch_feed_mm_min=_finite_float(prof.get("z_touch_feed_mm_min", 60.0), "z_touch_feed_mm_min"),
        z_lift_feed_mm_min=_finite_float(prof.get("z_lift_feed_mm_min", 400.0), "z_lift_feed_mm_min"),
        max_feed_mm_min=_finite_float(prof.get("max_feed_mm_min", 3500.0), "max_feed_mm_min"),
        default_feed_mm_min=_finite_float(prof.get("default_feed_mm_min", 1200.0), "default_feed_mm_min"),
        max_strokes_per_batch=int(prof.get("max_strokes_per_batch", 4000)),
        max_dwell_ms=int(prof.get("max_dwell_ms", 500)),
        origin_verified=is_mock,
        z_ref_verified=is_mock,
        transform_verified=is_mock,
        profile_version=str(prof.get("profile_version", "machine-v0.2")),
        wco_expected_mm=wco_expected,  # type: ignore[arg-type]
        start_pos_tolerance_mm=_finite_float(prof.get("start_pos_tolerance_mm", 0.5), "start_pos_tolerance_mm"),
        end_pos_tolerance_mm=_finite_float(prof.get("end_pos_tolerance_mm", 0.5), "end_pos_tolerance_mm"),
    )


def validate_vision_profile(prof: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(default_vision_profile())
    out.update(prof)
    mode = str(out.get("camera_mode", "mock")).strip().lower()
    if mode not in ("mock", "ip_webcam", "usb"):
        raise SafetyError(f"camera_mode must be 'mock', 'ip_webcam', or 'usb', got {mode!r}")
    out["camera_mode"] = mode
    out["usb_index"] = int(out.get("usb_index", 0))
    if out["usb_index"] < 0 or out["usb_index"] > 16:
        raise SafetyError("usb_index must be in [0, 16]")
    rot = int(out.get("camera_rotate_deg", 0))
    if rot not in (0, 90, 180, 270):
        raise SafetyError(f"camera_rotate_deg must be 0, 90, 180, or 270, got {rot!r}")
    out["camera_rotate_deg"] = rot
    markers_raw = out.get("bed_markers_mm") or {}
    if not isinstance(markers_raw, dict) or len(markers_raw) < 4:
        raise SafetyError("bed_markers_mm must contain at least 4 markers")
    clean_markers: dict[str, list[float]] = {}
    for k, v in markers_raw.items():
        mid = int(k)
        if not isinstance(v, (list, tuple)) or len(v) != 2:
            raise SafetyError(f"bed marker {mid} must be [x_mm, y_mm]")
        mx = _finite_float(v[0], f"marker[{mid}].x")
        my = _finite_float(v[1], f"marker[{mid}].y")
        clean_markers[str(mid)] = [round(mx, 3), round(my, 3)]
    out["bed_markers_mm"] = clean_markers
    out["rectified_px_per_mm"] = _finite_float(out.get("rectified_px_per_mm", 4.0), "rectified_px_per_mm")
    if out["rectified_px_per_mm"] < 1.0 or out["rectified_px_per_mm"] > 12.0:
        raise SafetyError("rectified_px_per_mm must be in [1.0, 12.0]")
    out["min_markers"] = int(out.get("min_markers", 5))
    if out["min_markers"] < 4 or out["min_markers"] > len(clean_markers):
        raise SafetyError(f"min_markers must be in [4, {len(clean_markers)}]")
    afm = out.get("allow_four_markers", False)
    if not isinstance(afm, bool):
        raise SafetyError(f"allow_four_markers must be boolean (true/false), got {afm!r}")
    out["allow_four_markers"] = afm
    out["max_reproj_mm"] = _finite_float(out.get("max_reproj_mm", 1.8), "max_reproj_mm")
    if out["max_reproj_mm"] <= 0 or out["max_reproj_mm"] > 10.0:
        raise SafetyError("max_reproj_mm must be in (0, 10.0]")
    out["ink_diff_threshold"] = int(out.get("ink_diff_threshold", 20))
    if out["ink_diff_threshold"] < 5 or out["ink_diff_threshold"] > 120:
        raise SafetyError("ink_diff_threshold must be in [5, 120]")
    out["connected_coverage_min"] = _finite_float(out.get("connected_coverage_min", 0.72), "connected_coverage_min")
    if not (0.1 <= out["connected_coverage_min"] <= 1.0):
        raise SafetyError("connected_coverage_min must be in [0.1, 1.0]")
    out["max_gap_mm"] = _finite_float(out.get("max_gap_mm", 2.5), "max_gap_mm")
    if not (0.3 <= out["max_gap_mm"] <= 20.0):
        raise SafetyError("max_gap_mm must be in [0.3, 20.0]")
    out["local_bg_kernel_mm"] = _finite_float(out.get("local_bg_kernel_mm", 12.0), "local_bg_kernel_mm")
    if not (3.0 <= out["local_bg_kernel_mm"] <= 40.0):
        raise SafetyError("local_bg_kernel_mm must be in [3.0, 40.0]")
    return out


def validate_pen_profile(pen_id: str, raw: dict[str, Any]) -> PenProfile:
    if not isinstance(raw, dict):
        raise SafetyError(f"pen profile {pen_id!r} must be an object")
    defaults = default_pen_profiles().get(pen_id) or PenProfile(pen_id=pen_id).to_dict()
    merged = copy.deepcopy(defaults)
    merged.update(raw)
    merged["pen_id"] = str(pen_id).strip()
    return PenProfile(
        pen_id=merged["pen_id"],
        label=str(merged.get("label") or merged["pen_id"]),
        pen_type=str(merged.get("pen_type") or "gel"),
        tip_mm=_finite_float(merged.get("tip_mm", 0.5), "tip_mm"),
        color=str(merged.get("color") or "#1e293b"),
        mount_height_mm=_finite_float(merged.get("mount_height_mm", 3.5), "mount_height_mm"),
        lead_extend_mm=_finite_float(merged.get("lead_extend_mm", 0.0), "lead_extend_mm"),
        z_up_mm=_finite_float(merged.get("z_up_mm", 0.0), "z_up_mm"),
        z_approach_mm=_finite_float(merged.get("z_approach_mm", 0.0), "z_approach_mm"),
        z_down_mm=_finite_float(merged.get("z_down_mm", 2.5), "z_down_mm"),
        z_max_mm=_finite_float(merged.get("z_max_mm", 8.5), "z_max_mm"),
        z_approach_feed_mm_min=_finite_float(merged.get("z_approach_feed_mm_min", 240.0), "z_approach_feed_mm_min"),
        z_touch_feed_mm_min=_finite_float(merged.get("z_touch_feed_mm_min", 60.0), "z_touch_feed_mm_min"),
        z_lift_feed_mm_min=_finite_float(merged.get("z_lift_feed_mm_min", 400.0), "z_lift_feed_mm_min"),
        feed_mm_min=_finite_float(merged.get("feed_mm_min", 1200.0), "feed_mm_min"),
        corner_feed_mm_min=_finite_float(merged.get("corner_feed_mm_min", 900.0), "corner_feed_mm_min"),
        lift_dwell_ms=int(merged.get("lift_dwell_ms", 60)),
        offset_dx_mm=_finite_float(merged.get("offset_dx_mm", 0.0), "offset_dx_mm"),
        offset_dy_mm=_finite_float(merged.get("offset_dy_mm", 0.0), "offset_dy_mm"),
        pause_every_mm=_finite_float(merged.get("pause_every_mm", 0.0), "pause_every_mm"),
        min_segment_mm=_finite_float(merged.get("min_segment_mm", 0.12), "min_segment_mm"),
        min_hatch_spacing_mm=_finite_float(merged.get("min_hatch_spacing_mm", 0.6), "min_hatch_spacing_mm"),
        profile_version=str(merged.get("profile_version") or "pen-v0.5"),
    )


def validate_pen_profiles_map(raw_map: dict[str, Any]) -> dict[str, dict[str, Any]]:
    if not isinstance(raw_map, dict) or not raw_map:
        raise SafetyError("pen_profiles must be a non-empty object mapping pen_id -> profile")
    out: dict[str, dict[str, Any]] = {}
    for pid, pval in raw_map.items():
        prof = validate_pen_profile(str(pid), pval)
        out[prof.pen_id] = prof.to_dict()
    return out


class ProfileStore:
    """Manages config/, state/, and layouts/ cleanly under base_dir."""

    def __init__(self, base_dir: Path):
        self.base_dir = base_dir
        self.config_dir = base_dir / "config"
        self.state_dir = base_dir / "state"
        self.layouts_dir = base_dir / "layouts"
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.layouts_dir.mkdir(parents=True, exist_ok=True)

        self.machine_file = self.config_dir / "machine_profile.json"
        self.vision_file = self.config_dir / "vision_profile.json"
        self.pens_file = self.config_dir / "pen_profiles.json"
        self.calibration_overlay_file = self.config_dir / "calibration_overlay.json"
        self.token_file = self.state_dir / ".workbench_token"
        self.cli_session_file = self.state_dir / "cli_session.json"
        self.occupancy_file = self.state_dir / "sheet_occupancy.json"

        self._ensure_defaults()

    def _ensure_defaults(self) -> None:
        if not self.machine_file.is_file():
            self.machine_file.write_text(
                json.dumps(default_machine_profile(), ensure_ascii=False, indent=2), encoding="utf-8"
            )
        if not self.vision_file.is_file():
            self.vision_file.write_text(
                json.dumps(default_vision_profile(), ensure_ascii=False, indent=2), encoding="utf-8"
            )
        if not self.pens_file.is_file():
            self.pens_file.write_text(
                json.dumps(default_pen_profiles(), ensure_ascii=False, indent=2), encoding="utf-8"
            )
        default_layout = self.layouts_dir / "default_lab_report.sciscribe.json"
        if not any(self.layouts_dir.glob("*.sciscribe.json")):
            default_layout.write_text(
                json.dumps(default_lab_report_layout(), ensure_ascii=False, indent=2), encoding="utf-8"
            )
        dual_pen_layout = self.layouts_dir / "physics_mechanics_dual_pen.sciscribe.json"
        if not dual_pen_layout.is_file():
            dual_pen_layout.write_text(
                json.dumps(default_physics_mechanics_dual_pen_layout(), ensure_ascii=False, indent=2), encoding="utf-8"
            )

    def load_pen_profiles(self) -> dict[str, dict[str, Any]]:
        if not self.pens_file.is_file():
            return default_pen_profiles()
        try:
            loaded = json.loads(self.pens_file.read_text(encoding="utf-8"))
        except Exception as exc:
            raise SafetyError(f"pen_profiles.json is corrupt ({exc}); fix config/pen_profiles.json") from exc
        return validate_pen_profiles_map(loaded)

    def get_pen_profile(self, pen_id: str) -> PenProfile:
        """Strictly resolve pen_id; NEVER silently fall back to another pen!"""
        pid = str(pen_id or "").strip()
        if not pid:
            raise SafetyError("pen_id is required")
        profiles = self.load_pen_profiles()
        if pid not in profiles:
            raise SafetyError(f"unknown pen_id {pid!r} (available: {sorted(profiles.keys())}); no fallback allowed")
        return validate_pen_profile(pid, profiles[pid])

    def save_pen_profiles(self, updates: dict[str, Any]) -> dict[str, dict[str, Any]]:
        if not isinstance(updates, dict) or not updates:
            raise SafetyError("pen_profiles update payload must be a non-empty object")
        cur = self.load_pen_profiles()
        for pid, pval in updates.items():
            if not isinstance(pval, dict):
                raise SafetyError(f"pen profile {pid!r} must be an object")
            merged = copy.deepcopy(cur.get(str(pid), {}))
            merged.update(pval)
            cur[str(pid)] = validate_pen_profile(str(pid), merged).to_dict()
        validated = validate_pen_profiles_map(cur)
        self.pens_file.write_text(json.dumps(validated, ensure_ascii=False, indent=2), encoding="utf-8")
        return validated

    def load_calibration_overlay(self) -> dict[str, Any] | None:
        if not self.calibration_overlay_file.is_file():
            return None
        try:
            data = json.loads(self.calibration_overlay_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def save_calibration_overlay(self, overlay: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(overlay, dict):
            raise SafetyError("calibration overlay must be a JSON object")
        out = copy.deepcopy(overlay)
        out["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        self.calibration_overlay_file.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        return out

    def load_machine_profile(self) -> dict[str, Any]:
        base = default_machine_profile()
        if self.machine_file.is_file():
            try:
                loaded = json.loads(self.machine_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    base.update(loaded)
            except Exception:
                pass
        # Validate via envelope builder
        machine_profile_to_envelope(base, is_mock=True)
        return base

    def save_machine_profile(self, updates: dict[str, Any]) -> dict[str, Any]:
        cur = self.load_machine_profile()
        cur.update(updates)
        # Bump version timestamp on update for traceability
        cur["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        machine_profile_to_envelope(cur, is_mock=True)
        self.machine_file.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
        return cur

    def load_vision_profile(self) -> dict[str, Any]:
        base = default_vision_profile()
        if self.vision_file.is_file():
            try:
                loaded = json.loads(self.vision_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    base.update(loaded)
            except Exception:
                pass
        return validate_vision_profile(base)

    def save_vision_profile(self, updates: dict[str, Any]) -> dict[str, Any]:
        cur = self.load_vision_profile()
        cur.update(updates)
        cur["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        validated = validate_vision_profile(cur)
        self.vision_file.write_text(json.dumps(validated, ensure_ascii=False, indent=2), encoding="utf-8")
        return validated

    # ---------------------------------------------------- Sheet Occupancy Store
    def load_occupancy(self) -> dict[str, list[dict[str, Any]]]:
        if not self.occupancy_file.is_file():
            return {}
        try:
            data = json.loads(self.occupancy_file.read_text(encoding="utf-8"))
        except Exception as exc:
            raise SafetyError(f"sheet_occupancy.json is corrupt ({exc}); refuse to bypass sheet protection") from exc
        if not isinstance(data, dict):
            raise SafetyError("sheet_occupancy.json has invalid structure; refuse to bypass sheet protection")
        return data

    def save_occupancy(self, data: dict[str, list[dict[str, Any]]]) -> None:
        tmp = self.occupancy_file.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.occupancy_file)

    def get_sheet_regions(self, sheet_id: str) -> list[dict[str, Any]]:
        return list(self.load_occupancy().get(sheet_id, []))

    def check_sheet_overlap(self, sheet_id: str, bboxes_mm: list[list[float]], margin_mm: float = 1.5) -> dict[str, Any] | None:
        existing = self.get_sheet_regions(sheet_id)
        for rec in existing:
            ex0, ey0, ex1, ey1 = rec["bbox_mm"]
            for bx0, by0, bx1, by1 in bboxes_mm:
                if (bx0 < ex1 + margin_mm and bx1 + margin_mm > ex0 and
                        by0 < ey1 + margin_mm and by1 + margin_mm > ey0):
                    return rec
        return None

    def record_sheet_regions(self, sheet_id: str, job_id: str, bboxes_mm: list[list[float]]) -> None:
        if not sheet_id or not bboxes_mm:
            return
        data = self.load_occupancy()
        lst = data.setdefault(sheet_id, [])
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        for bb in bboxes_mm:
            lst.append({"job_id": job_id, "bbox_mm": [round(float(v), 2) for v in bb], "recorded_at": ts})
        self.save_occupancy(data)

    def clear_sheet(self, sheet_id: str) -> bool:
        data = self.load_occupancy()
        if sheet_id in data:
            del data[sheet_id]
            self.save_occupancy(data)
            return True
        return False

    def find_free_slot(
        self,
        sheet_id: str,
        width_mm: float,
        height_mm: float,
        env: MachineEnvelope,
        *,
        step_mm: float = 5.0,
        margin_mm: float = 4.0,
    ) -> dict[str, Any] | None:
        """Deterministically scan the writable paper region for the first unoccupied rectangle."""
        x_lo = max(env.left_channel_x_max_mm + 5.0, 22.0)
        x_hi = min(env.y_max_mm - 5.0, 182.0) - width_mm
        y_lo = max(env.clip_y_page_min_mm + 5.0, 42.0)
        y_hi = min(-env.x_min_mm - 8.0, 260.0) - height_mm
        if x_hi < x_lo or y_hi < y_lo:
            return None
        y = y_lo
        while y <= y_hi + 1e-6:
            x = x_lo
            while x <= x_hi + 1e-6:
                cand = [round(x, 2), round(y, 2), round(x + width_mm, 2), round(y + height_mm, 2)]
                if self.check_sheet_overlap(sheet_id, [cand], margin_mm=margin_mm) is None:
                    return {"x_mm": cand[0], "y_mm": cand[1], "bbox_mm": cand}
                x += step_mm
            y += step_mm
        return None

    # ------------------------------------------------- .sciscribe.json Layouts
    @staticmethod
    def _safe_layout_name(name: str) -> str:
        clean = "".join(c for c in name.strip() if c.isalnum() or c in ("-", "_"))
        if not clean:
            raise SafetyError("layout name must contain alphanumeric, '-' or '_' characters")
        return clean

    def list_layouts(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for p in sorted(self.layouts_dir.glob("*.sciscribe.json")):
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
                pages = doc.get("pages")
                if isinstance(pages, list) and pages:
                    page_count = len(pages)
                    blk_count = sum(len(pg.get("blocks") or []) for pg in pages if isinstance(pg, dict))
                else:
                    page_count = 1
                    blk_count = len(doc.get("blocks", []))
                out.append({
                    "name": p.name[:-len(".sciscribe.json")],
                    "title": doc.get("title", p.stem),
                    "pages": page_count,
                    "blocks": blk_count,
                    "updated_at": doc.get("updated_at", ""),
                    "file": str(p),
                })
            except Exception:
                continue
        return out

    def load_layout(self, name: str) -> dict[str, Any]:
        safe = self._safe_layout_name(name)
        p = self.layouts_dir / f"{safe}.sciscribe.json"
        if not p.is_file():
            raise SafetyError(f"layout {safe!r} not found")
        return json.loads(p.read_text(encoding="utf-8"))

    def save_layout(self, name: str, doc: dict[str, Any]) -> dict[str, Any]:
        safe = self._safe_layout_name(name)
        if not isinstance(doc, dict):
            raise SafetyError("layout document must be an object")
        has_blocks = isinstance(doc.get("blocks"), list)
        has_pages = isinstance(doc.get("pages"), list) and len(doc.get("pages", [])) > 0
        if not (has_blocks or has_pages):
            raise SafetyError("layout document must contain a 'blocks' list or a non-empty 'pages' list")
        doc = copy.deepcopy(doc)
        doc["schema_version"] = doc.get("schema_version") or ("sciscribe-layout-v2" if has_pages else "sciscribe-layout-v1")
        doc["name"] = safe
        doc["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        p = self.layouts_dir / f"{safe}.sciscribe.json"
        p.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
        return doc

    def delete_layout(self, name: str) -> bool:
        safe = self._safe_layout_name(name)
        p = self.layouts_dir / f"{safe}.sciscribe.json"
        if p.is_file():
            p.unlink()
            return True
        return False
