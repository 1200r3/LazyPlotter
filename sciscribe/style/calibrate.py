"""30-character personal handwriting calibration.

Workflow: write :data:`CALIBRATION_TEXT` (30 common lab-report characters)
on ruled paper with your usual pen, measure a few averages with a ruler (or
estimate them from a photo), feed them to :func:`build_custom_spec` / the
``sciscribe calibrate`` wizard, and get

* a custom style JSON (same schema as ``style_spec_highschool.json``) whose
  deformation habit matches your slant / tilt / proportions, plus a
  ``layout_overrides`` block (em size, CJK cell, line pitch) that the layout
  engine applies automatically when the style is used;
* a comparison sheet rendering the same sample with the default and your style.
"""
from __future__ import annotations

import copy
import json
from dataclasses import asdict, dataclass

CALIBRATION_TEXT = "实验测量电阻误差不确定度结果分析计算公式数据记录原理目的器材"
assert len(CALIBRATION_TEXT) == 30

QUESTIONS = [
    ("cjk_height_mm", "平均汉字高度 average CJK character height (mm)", 5.7),
    ("cjk_width_mm", "平均汉字宽度 average CJK character width (mm)", 5.2),
    ("char_gap_mm", "相邻汉字平均间隙 average gap between characters (mm)", 0.8),
    ("line_pitch_mm", "行距 line pitch (mm)", 9.0),
    ("latin_slant_deg", "英文/数字竖画右倾角 slant of Latin/digit verticals (deg, + = right)", 6.0),
    ("h_tilt_deg", "汉字横画上扬角 rise of CJK horizontal strokes (deg)", 3.5),
    ("neatness", "潦草程度 messiness 0.5 (neat) .. 1.0 (default) .. 1.6 (quick)", 1.0),
]

# measured on the bundled skeleton glyphs: mean ink height / em and mean ink width / em
_CJK_INK_HEIGHT_PER_EM = 0.735
_CJK_INK_WIDTH_PER_EM = 0.735


@dataclass
class Measurements:
    cjk_height_mm: float = 5.7
    cjk_width_mm: float = 5.2
    char_gap_mm: float = 0.8
    line_pitch_mm: float = 9.0
    latin_slant_deg: float = 6.0
    h_tilt_deg: float = 3.5
    neatness: float = 1.0

    def validate(self) -> list[str]:
        problems = []
        if not 2.0 <= self.cjk_height_mm <= 15.0:
            problems.append("character height should be 2-15 mm")
        if not 0.5 <= self.cjk_width_mm / max(self.cjk_height_mm, 1e-6) <= 1.4:
            problems.append("width/height ratio should be 0.5-1.4")
        if not 0.0 <= self.char_gap_mm <= 6.0:
            problems.append("gap should be 0-6 mm")
        if self.line_pitch_mm < self.cjk_height_mm * 1.15:
            problems.append("line pitch must be at least 1.15x the character height")
        if not -20 <= self.latin_slant_deg <= 30:
            problems.append("slant should be between -20 and 30 deg")
        if not -10 <= self.h_tilt_deg <= 12:
            problems.append("tilt should be between -10 and 12 deg")
        if not 0.2 <= self.neatness <= 2.5:
            problems.append("messiness should be 0.2-2.5")
        return problems


JITTER_KEYS = {
    "per_glyph_variation": ("width_scale_jitter", "height_scale_jitter", "rotation_deg_jitter", "center_of_mass_shift_ratio"),
    "radical_and_component": ("substructure_spacing_jitter", "stroke_group_scale_jitter"),
    "per_stroke_variation": ("length_jitter", "endpoint_offset_ratio", "subtle_bow_curvature_ratio", "overshoot_exit_ratio"),
    "line_and_layout_flow": ("char_spacing_jitter_ratio", "baseline_wave_amplitude_ratio", "left_margin_drift_mm"),
}


def build_custom_spec(base: dict, m: Measurements, name: str = "personal") -> dict:
    problems = m.validate()
    if problems:
        raise ValueError("; ".join(problems))
    spec = copy.deepcopy(base)
    aspect = m.cjk_width_mm / m.cjk_height_mm
    em = m.cjk_height_mm / _CJK_INK_HEIGHT_PER_EM
    ink_w = _CJK_INK_WIDTH_PER_EM * em * aspect
    spec["preset_name"] = name
    spec["description"] = (f"Personal style calibrated from the 30-character sample ({CALIBRATION_TEXT}); "
                           f"derived from {base.get('preset_name', 'base')}.")
    tr = spec.setdefault("observed_student_traits", {})
    tr["cjk_compact_aspect_ratio"] = round(aspect, 3)
    tr["cjk_char_spacing_ratio"] = round(m.char_gap_mm / max(ink_w, 1e-6), 3)
    tr["cjk_horizontal_upward_tilt_deg"] = m.h_tilt_deg
    tr["latin_digit_italic_lean_deg"] = m.latin_slant_deg
    L = spec.setdefault("layered_deformation_params", {})
    g = L.setdefault("global_habit", {})
    g["horizontal_stroke_tilt_deg"] = m.h_tilt_deg
    g["overall_aspect_ratio"] = round(aspect, 3)
    L.setdefault("latin_digit_harmonization", {})["match_cjk_slant_deg"] = m.latin_slant_deg
    for sec, keys in JITTER_KEYS.items():
        blk = L.setdefault(sec, {})
        for k in keys:
            if k in blk:
                blk[k] = round(float(blk[k]) * m.neatness, 4)
    # ink_w is the *deformed* width (the deformer applies the aspect as an x-scale), so the cell is ink + gap
    spec["layout_overrides"] = {
        "em": round(em, 3),
        "line_pitch": m.line_pitch_mm,
        "cjk_advance": round(min(1.2, max(0.6, (ink_w + m.char_gap_mm) / em)), 3),
        "note": f"em={em:.2f} mm gives {m.cjk_height_mm} mm CJK ink; cell = ink width + gap",
    }
    spec["calibration_measurements"] = asdict(m)
    return spec


def comparison_markdown(label: str) -> str:
    return (f"## {label}\n\n{CALIBRATION_TEXT}\n\n"
            "测量结果：$R = (797.56 \\pm 0.003)\\,\\Omega$，相对误差 $\\Delta = \\frac{797.56 - 800}{800} \\approx -0.30\\%$\n")


def interactive(ask=input, say=print) -> Measurements:
    say("sciscribe 30 字风格校准 / 30-character style calibration")
    say(f"请用平时的笔在横线纸上写这 30 个字 / write these 30 characters on ruled paper:\n  {CALIBRATION_TEXT}")
    say("然后用尺子量平均值，直接回车 = 使用默认值 / measure averages, press Enter to keep the default.\n")
    vals = {}
    for key, prompt, default in QUESTIONS:
        while True:
            raw = ask(f"{prompt} [{default}]: ").strip()
            if not raw:
                vals[key] = default
                break
            try:
                vals[key] = float(raw)
                break
            except ValueError:
                say("  请输入数字 / please enter a number")
    return Measurements(**vals)


def save_spec(spec: dict, path) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as fh:  # LF on every OS
        json.dump(spec, fh, ensure_ascii=False, indent=2)
