"""High-level, one-call pipeline used by the CLI, the demo and the tests."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .config import MachineProfile, load_machine_profile
from .ir import DocumentIR
from .layout.engine import LayoutEngine, PageSpec, page_preset


@dataclass
class RenderSettings:
    page: str = "A4_lab"
    background: str | None = None  # override: ruled | box | blank
    em: float | None = None
    line_pitch: float | None = None
    style: str | None = None  # style spec JSON path or preset name (highschool_normal, neat_exam, rushed_lab, compact_notes); None = no deformation
    seed: int | None = None
    math: bool = True
    cjk: bool = True
    cjk_source: str | None = None  # auto | makemeahanzi | noto (None: $SCISCRIBE_CJK_SOURCE or auto)
    fonts: list = field(default_factory=list)  # external font files, highest priority first
    extra: dict = field(default_factory=dict)
    equation_numbering: str | None = None  # envs | all | off | section
    equation_section_level: int | None = None  # section numbering: heading level that starts a section (2 = ##)

    def page_spec(self) -> PageSpec:
        overrides = {}
        if self.background:
            overrides["background"] = self.background
        if self.equation_numbering:
            overrides["equation_numbering"] = self.equation_numbering
        if self.equation_section_level:
            overrides["equation_section_level"] = int(self.equation_section_level)
        if self.em:
            overrides["em"] = self.em
        if self.line_pitch:
            overrides["line_pitch"] = self.line_pitch
        return page_preset(self.page, **overrides)


def _math_builder(fonts):
    try:
        from .mathtex import MathTypesetter
    except ImportError:  # stage 0: no math engine yet
        return None
    return MathTypesetter(fonts).build


def build_document(markdown: str, settings: RenderSettings | None = None) -> tuple[DocumentIR, LayoutEngine]:
    settings = settings or RenderSettings()
    from .fonts.sources import resolve_font_stack

    fonts = resolve_font_stack(settings)  # FONT-030: external fonts first, then the default configuration
    builder = _math_builder(fonts) if settings.math else None
    spec = settings.page_spec()
    from .config import resolve_style

    style = resolve_style(settings.style)  # preset names (neat_exam ...) -> packaged JSON
    if style and style not in ("default", "highschool", True):
        from dataclasses import replace

        from .config import load_json

        lo = load_json(style).get("layout_overrides", {})
        upd = {k: float(lo[k]) for k in ("em", "line_pitch", "cjk_advance") if k in lo}
        if settings.em:
            upd.pop("em", None)
        if settings.line_pitch:
            upd.pop("line_pitch", None)
        spec = replace(spec, **upd)
    engine = LayoutEngine(fonts, spec, builder)
    doc = engine.layout_markdown(markdown)
    doc.meta["missing_chars"] = dict(sorted(fonts.missing.items(), key=lambda kv: -kv[1]))
    doc.meta["warnings"] = list(engine.warnings)
    if style:
        try:
            from .style.deformer import StyleDeformer
        except ImportError:  # stage 0/1: style engine not yet available
            doc.meta.setdefault("warnings", []).append("style engine unavailable; rendered without deformation")
        else:
            deformer = StyleDeformer.from_file(style, seed=settings.seed)
            tweak = settings.extra.get("style_params")  # optional callable(StyleParams) -> StyleParams (Web Studio sliders)
            if callable(tweak):
                deformer.p = tweak(deformer.p)
            deformer.apply(doc)
            doc.meta["style"] = str(settings.style)
            from .plot import connect_plot_axes  # QA2: the plot axes still meet after the jitter
            connect_plot_axes(doc)
    return doc, engine


def build_from_file(path, settings: RenderSettings | None = None) -> tuple[DocumentIR, LayoutEngine]:
    text = Path(path).read_text(encoding="utf-8")
    doc, engine = build_document(text, settings)
    doc.meta["source"] = Path(path).name
    return doc, engine


def machine(profile_path=None, key: str | None = None) -> MachineProfile:
    return load_machine_profile(profile_path, key)
