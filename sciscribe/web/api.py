"""Web Studio API operations (UI-010): request validation + calls into the real engine.

Every public function takes the decoded JSON request (a ``dict``) and returns a
JSON-able ``dict`` (exports: ``bytes`` plus response headers).  Problems are
raised as :class:`ApiError` carrying the HTTP status and one of the frozen
contract's error codes; :mod:`sciscribe.web.server` turns them into the
contract's error envelope.  ``INVALID_MARKDOWN`` doubles as the generic
"invalid request" code (bad JSON, wrong field types or values, unknown endpoint
or method, incomplete body) because the frozen contract has no separate one.

Previews and exports are produced by the same code paths as the CLI:
``pipeline.build_document`` -> ``render_svg`` / ``render_pdf`` /
``compile_page`` (G-code or EBB) / ``animate_page_region`` /
``build_player_html``; the simulation is ``gcode.simulate`` +
``render_sim_svg``.  Nothing here can reach real hardware: the machine console
only talks to fresh in-process mock controllers (``MockGrblSerial`` /
``MockEBBSerial``) and accepts read-only queries.
"""
from __future__ import annotations

import dataclasses
import importlib
import json
import math
import re
import threading
import time

from .. import __version__

MAX_TEXT_BYTES = 200 * 1024  # contract: one text input <= 200 KB
MAX_UPLOAD_BYTES = 15 * 1024 * 1024  # contract: one uploaded image <= 15 MB
EXPORT_FORMATS = ("svg", "pdf", "gcode", "ebb", "gif", "player")
BACKGROUNDS = ("ruled", "box", "blank")
MODES = ("realistic", "engineering")
EQ_NUMBERS = ("envs", "all", "off", "section")
ERROR_CODES = ("INVALID_MARKDOWN", "UNKNOWN_PROFILE", "BOUNDS_EXCEEDED", "PAYLOAD_TOO_LARGE", "UNAUTHORIZED",
               "HARDWARE_LOCKED", "INTERNAL_ERROR")
# style sliders -> StyleParams (variation_scale = StyleParams.scaled: every variation amplitude x k)
OVERRIDE_RANGES = {"h_tilt_deg": (-15.0, 15.0), "aspect": (0.5, 1.5), "variation_scale": (0.0, 3.0)}
READ_ONLY_QUERIES = {"grbl": ("?", "$G", "$$"), "ebb": ("V", "QP", "QM", "QS")}
EBB_DEFAULT_MACHINE = "axidraw_v3_a4_portrait_rotated"  # A4 portrait fits this EBB bed (the plain one is too short)
CAPTURE_TEMPLATES_MODULE = "sciscribe.capture.templates"  # UI-020 rectangle templates (optional)
MIME = {"svg": "image/svg+xml; charset=utf-8", "pdf": "application/pdf", "gcode": "text/x-gcode; charset=utf-8",
        "ebb": "text/plain; charset=utf-8", "gif": "image/gif", "player": "text/html; charset=utf-8"}
EXTENSION = {"svg": ".svg", "pdf": ".pdf", "gcode": ".gcode", "ebb": ".ebb", "gif": ".gif", "player": ".html"}

# The layout engine, the lazily filled glyph caches and the style deformer are
# pure Python with shared state: documents are built one at a time.
ENGINE_LOCK = threading.RLock()


class ApiError(Exception):
    """An HTTP error with a contract error code; becomes ``{"ok": false, "error": {...}}``."""

    def __init__(self, status: int, code: str, message: str, details: dict | None = None):
        if code not in ERROR_CODES:
            raise ValueError(f"not a contract error code: {code!r}")
        super().__init__(message)
        self.status, self.code, self.message, self.details = status, code, message, dict(details or {})


def invalid(message: str, **details) -> ApiError:
    return ApiError(400, "INVALID_MARKDOWN", message, details)


def unknown_profile(message: str, **details) -> ApiError:
    return ApiError(422, "UNKNOWN_PROFILE", message, details)


# ------------------------------------------------------------------ fields
def _opt_str(req: dict, name: str, allowed=None, *, unknown=invalid):
    v = req.get(name)
    if v is None or v == "":
        return None
    if not isinstance(v, str):
        raise invalid(f"field {name!r} must be a string", field=name)
    if allowed is not None and v not in allowed:
        raise unknown(f"unknown {name} {v!r}", field=name, allowed=list(allowed))
    return v


def _number(v, name: str, lo=None, hi=None, integer: bool = False):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or (integer and not isinstance(v, int)):
        raise invalid(f"field {name!r} must be {'an integer' if integer else 'a number'}", field=name)
    if not math.isfinite(v) or (lo is not None and v < lo) or (hi is not None and v > hi):
        raise invalid(f"field {name!r} = {v!r} is outside [{lo}, {hi}]", field=name, min=lo, max=hi)
    return v


def check_text_size(n_bytes: int) -> None:
    if n_bytes > MAX_TEXT_BYTES:
        raise ApiError(413, "PAYLOAD_TOO_LARGE", f"text is {n_bytes} bytes; the limit is {MAX_TEXT_BYTES} bytes (200 KB)",
                       {"limit_bytes": MAX_TEXT_BYTES, "bytes": n_bytes})


@dataclasses.dataclass
class Job:
    settings: object  # pipeline.RenderSettings
    mode: str
    markdown: str | None
    template: object | None  # UI-020: template name or object
    box_texts: dict | None
    page_index: int | None
    title: str
    warnings: list


def _style_tweak(vals: dict):
    def tweak(p):
        if "variation_scale" in vals:
            p = p.scaled(vals["variation_scale"])
        upd = {k: vals[k] for k in ("h_tilt_deg", "aspect") if k in vals}
        return dataclasses.replace(p, **upd) if upd else p
    return tweak


def parse_job(req) -> Job:
    """Validate the shared render/export/simulate fields (contract section 3)."""
    from ..config import style_presets
    from ..fonts.cjk import CJK_SOURCES
    from ..layout.engine import PAGE_PRESETS
    from ..pipeline import RenderSettings

    if not isinstance(req, dict):
        raise invalid("request body must be a JSON object")
    warnings: list[str] = []
    template, box_texts, markdown = req.get("template"), None, None
    if template is not None:
        if not isinstance(template, (str, dict)) or template == "":
            raise invalid("field 'template' must be a template name or a template object", field="template")
        box_texts = req.get("box_texts") or {}
        if not isinstance(box_texts, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                                      for k, v in box_texts.items()):
            raise invalid("field 'box_texts' must map box ids to Markdown strings", field="box_texts")
        check_text_size(sum(len(v.encode("utf-8")) for v in box_texts.values()))
    else:
        markdown = req.get("markdown")
        if not isinstance(markdown, str):
            raise invalid("field 'markdown' (string) is required", field="markdown")
        check_text_size(len(markdown.encode("utf-8")))
    page = _opt_str(req, "page", tuple(PAGE_PRESETS), unknown=unknown_profile) or "A4_lab"
    background = _opt_str(req, "background", BACKGROUNDS)
    presets = style_presets()
    preset = _opt_str(req, "style_preset")
    if preset in ("none", "off"):
        preset = None
    elif preset is not None and preset not in presets:
        raise unknown_profile(f"unknown style preset {preset!r}", field="style_preset", allowed=list(presets))
    overrides = req.get("style_overrides") or {}
    if not isinstance(overrides, dict):
        raise invalid("field 'style_overrides' must be an object", field="style_overrides")
    seed = overrides.get("seed")
    seed = None if seed is None else int(_number(seed, "style_overrides.seed", -2 ** 63, 2 ** 63 - 1, integer=True))
    vals = {k: float(_number(overrides[k], f"style_overrides.{k}", lo, hi))
            for k, (lo, hi) in OVERRIDE_RANGES.items() if overrides.get(k) is not None}
    warnings += [f"ignored unknown style override {k!r}" for k in overrides if k != "seed" and k not in OVERRIDE_RANGES]
    if vals and preset is None:
        warnings.append("style_overrides ignored: no style_preset selected (undeformed glyphs)")
    cjk = _opt_str(req, "cjk_source", CJK_SOURCES)
    mode = _opt_str(req, "mode", MODES) or "realistic"
    eq = _opt_str(req, "eq_numbers", EQ_NUMBERS)
    level = req.get("eq_section_level")
    level = None if level is None else int(_number(level, "eq_section_level", 1, 6, integer=True))
    idx = req.get("page_index")
    idx = None if idx is None else int(_number(idx, "page_index", 0, 9999, integer=True))
    title = req.get("title") or "sciscribe"
    if not isinstance(title, str):
        raise invalid("field 'title' must be a string", field="title")
    extra = {"style_params": _style_tweak(vals)} if (preset and vals) else {}
    fonts = _request_fonts(req)
    settings = RenderSettings(page=page, background=background, style=preset, seed=seed, cjk_source=cjk,
                              equation_numbering=eq, equation_section_level=level, extra=extra, fonts=fonts)
    return Job(settings, mode, markdown, template, box_texts, idx, title[:120], warnings)


def _request_fonts(req: dict) -> list:
    """FONT-030 (additive, optional): ``"fonts": ["file:<name>", ...]`` - ids from ``meta.font_sources``.

    Only files directly inside the server's font directory can be named (never a path); built-in ids
    are accepted and ignored.  Each file is parsed here so a broken font is a clear 422, not a 500."""
    from ..fonts.sources import FontIdError, load_font_file, resolve_font_ids, short_error

    ids = req.get("fonts")
    if ids is None or ids == []:
        return []
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise invalid("field 'fonts' must be a list of font source ids (see meta.font_sources)", field="fonts")
    try:
        paths = resolve_font_ids(ids)
    except FontIdError as exc:
        raise unknown_profile(str(exc), field="fonts") from None
    for path in paths:
        try:
            load_font_file(path)
        except Exception as exc:  # noqa: BLE001 - any parser error of a user's file -> 422 with a short reason
            raise unknown_profile(f"font file:{path.name} cannot be used: {short_error(exc)}", field="fonts") from None
    return [str(p) for p in paths]


def _capture_templates():
    """The optional UI-020 template module (tests monkeypatch this function or the module name)."""
    try:
        return importlib.import_module(CAPTURE_TEMPLATES_MODULE)
    except ImportError:
        raise unknown_profile("template rendering needs the UI-020 capture module (sciscribe.capture.templates), "
                              "which is not available in this installation", field="template") from None


def build(job: Job):
    """-> (DocumentIR, warnings): the real pipeline, or the UI-020 template builder."""
    from ..pipeline import build_document

    if job.template is not None:
        mod = _capture_templates()
        tpl = job.template
        if isinstance(tpl, str):
            try:
                tpl = mod.load_template(tpl)
            except (FileNotFoundError, KeyError, LookupError):
                raise unknown_profile(f"unknown template {job.template!r}", field="template") from None
            except ValueError as exc:
                raise invalid(f"invalid template: {exc}", field="template") from None
        try:
            doc, warns = mod.build_template_document(tpl, job.box_texts, job.settings)
        except (KeyError, ValueError, TypeError) as exc:
            raise invalid(f"invalid template or box texts: {exc}", field="template") from None
        warnings = [str(w) for w in (warns or [])]
    else:
        doc, engine = build_document(job.markdown, job.settings)
        warnings = list(engine.warnings)
        typesetter = getattr(getattr(engine, "math_builder", None), "__self__", None)
        warnings += [w for w in getattr(typesetter, "warnings", []) if w not in warnings]
    missing = doc.meta.get("missing_chars") or {}
    if missing:
        warnings.append(f"{len(missing)} distinct characters have no glyph (placeholders drawn): "
                        + "".join(list(missing)[:40]))
    return doc, job.warnings + warnings


def _page_index(job: Job, doc) -> int:
    n = len(doc.pages)
    idx = job.page_index or 0
    if n and idx >= n:
        raise invalid(f"page_index {idx} out of range: the document has {n} page(s)", field="page_index", pages=n)
    return idx


def _subdoc(doc, indices):
    from ..ir import DocumentIR

    if not doc.pages:
        return doc
    return DocumentIR([doc.pages[i] for i in indices], dict(doc.meta))


def _stats(doc, warnings) -> dict:
    from ..fonts.sources import font_source_stats

    st = doc.stats()
    return {"glyphs": st["glyphs"], "missing_glyphs": st["missing_glyphs"], "strokes": st["ink_strokes"],
            "ink_length_mm": st["ink_length_mm"], "warnings": warnings,
            "font_sources": font_source_stats(doc)}  # FONT-030 addition: glyphs drawn per font source


# ------------------------------------------------------------------ meta
def meta() -> dict:
    from ..config import list_machine_profiles, load_json, load_machine_profile, style_presets
    from ..fonts.cjk import CJK_SOURCES
    from ..layout.engine import PAGE_PRESETS

    machines = list_machine_profiles()
    try:
        default_machine = load_machine_profile().key
    except (KeyError, OSError, ValueError):
        default_machine = next(iter(machines), None)
    styles = style_presets()
    names = {}
    for key, path in styles.items():
        try:
            names[key] = load_json(path).get("display_name", key)
        except (OSError, ValueError):
            names[key] = key
    return {
        "ok": True,
        "version": __version__,
        "pages": list(PAGE_PRESETS),
        "machines": list(machines),
        "styles": list(styles),
        "cjk_sources": list(CJK_SOURCES),
        "export_formats": list(EXPORT_FORMATS),
        # additions to the frozen example (backward compatible):
        "default_machine": default_machine,
        "machine_names": machines,
        "style_names": names,
        "page_sizes_mm": {k: [v.width, v.height] for k, v in PAGE_PRESETS.items()},
        "backgrounds": list(BACKGROUNDS),
        "modes": list(MODES),
        "eq_numbers": list(EQ_NUMBERS),
        "style_override_ranges": {k: list(v) for k, v in OVERRIDE_RANGES.items()},
        "limits": {"markdown_bytes": MAX_TEXT_BYTES, "upload_bytes": MAX_UPLOAD_BYTES},
        "machine_console": {"mode": "mock", "write_locked": True},
        # FONT-030 additions (optional for clients): pluggable font sources
        **font_meta(),
    }


def font_meta() -> dict:
    """``font_sources`` (font directory files first, then the default configuration), ``font_formats``,
    ``font_dir`` (a label, never a local path) and ``font_upload`` (reserved: not enabled in v1)."""
    from ..fonts.sources import (MAX_UPLOAD_BYTES as FONT_UPLOAD_BYTES, UPLOAD_EXTENSIONS, builtin_sources,
                                 font_dir_label, font_dir_sources, font_formats)

    srcs = font_dir_sources() + builtin_sources()
    return {"font_sources": [s.to_dict() for s in srcs], "font_formats": font_formats(),
            "font_dir": font_dir_label(),
            "font_upload": {"enabled": False, "max_bytes": FONT_UPLOAD_BYTES, "extensions": list(UPLOAD_EXTENSIONS),
                            "note": "copy font files into the font directory, then reload; upload endpoint proposed"}}


# ------------------------------------------------------------------ render
def render(req) -> dict:
    from ..svg_renderer import render_svg

    job = parse_job(req)
    with ENGINE_LOCK:
        doc, warnings = build(job)
        idx = _page_index(job, doc)
        svg = render_svg(_subdoc(doc, [idx]), mode=job.mode)
    page = doc.pages[idx] if doc.pages else None
    return {"ok": True, "pages": len(doc.pages), "page_index": idx,
            "page_size_mm": [page.width, page.height] if page else None,
            "svg": svg, "stats": _stats(doc, warnings)}


# ------------------------------------------------------------------ machines
def machine_profile(req: dict, fmt: str | None = None):
    """The requested machine (default: the active profile; EBB export: the A4 AxiDraw preset)."""
    from ..config import list_machine_profiles, load_machine_profile

    machines = list_machine_profiles()
    key = _opt_str(req, "machine", tuple(machines), unknown=unknown_profile)
    if key is None and fmt == "ebb":
        ebb = [k for k in machines if load_machine_profile(None, k).protocol == "ebb"]
        key = EBB_DEFAULT_MACHINE if EBB_DEFAULT_MACHINE in ebb else (ebb[0] if ebb else None)
    profile = load_machine_profile(None, key)
    if fmt == "ebb" and profile.protocol != "ebb":
        raise unknown_profile(f"machine {profile.key!r} speaks {profile.protocol}, not EBB: choose an EBB (AxiDraw) "
                              "machine for format 'ebb'", field="machine")
    if fmt == "gcode" and profile.protocol == "ebb":
        raise unknown_profile(f"machine {profile.key!r} is an EBB (AxiDraw) machine: use format 'ebb'", field="machine")
    return profile


def _envelope(profile) -> dict:
    from ..gcode import Envelope

    env = Envelope.from_profile(profile)
    return {"x_mm": env.x_max, "y_mm": env.y_max, "z_min_mm": env.z_min, "z_max_mm": env.z_max, "guard_mm": env.guard}


def count_oob(page, profile, offset=(0.0, 0.0)) -> int:
    """Ink points of ``page`` that map outside the machine's soft limits."""
    from ..gcode import Envelope, PageToMachine

    xf = PageToMachine.from_profile(profile.coords, page.width, page.height, offset)
    env = Envelope.from_profile(profile)
    n = 0
    for s in page.ink():
        for p in s.points:
            x, y = xf(p)
            if not (env.x_min - env.eps <= x <= env.x_max + env.eps and env.y_min - env.eps <= y <= env.y_max + env.eps):
                n += 1
    return n


def _compile(page, profile, title: str, page_no: int):
    from ..gcode import CompileOptions, SoftLimitError, compile_page

    try:
        return compile_page(page, profile, CompileOptions(title=title))
    except SoftLimitError as exc:
        details = {"machine": profile.key, "page": page_no, "oob_points": count_oob(page, profile),
                   "soft_limits_mm": _envelope(profile), "first_violation": str(exc)}
        raise ApiError(422, "BOUNDS_EXCEEDED", f"page {page_no} leaves the soft limits of {profile.display_name}; "
                       "nothing was exported", details) from None


def _machine_stats(doc, indices, profile, title: str) -> dict:
    """estimated_seconds / pen_downs / oob_points of the exported pages on ``profile``."""
    from ..gcode import CompileOptions, SoftLimitError, compile_page

    est = 0.0
    downs = 0
    oob = 0
    for i in indices:
        page = doc.pages[i]
        try:
            prog = compile_page(page, profile, CompileOptions(title=title))
        except SoftLimitError:
            oob += count_oob(page, profile)
            continue
        est += prog.stats["estimated_seconds"]
        downs += prog.stats["pen_downs"]
    if oob:
        return {"estimated_seconds": None, "pen_downs": None, "oob_points": oob}
    return {"estimated_seconds": round(est, 1), "pen_downs": downs, "oob_points": 0}


def safe_filename(name, ext: str = "") -> str:
    """Whitelisted ASCII file name (letters, digits, ``._-``; no path parts) + ``ext``.

    A known export extension the user typed is dropped first, so ``ext`` is
    never doubled; an empty result becomes ``sciscribe``."""
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", name if isinstance(name, str) else "")
    base = re.sub(r"\.{2,}", ".", base).strip("._-")[:64]
    for known in sorted(set(EXTENSION.values()), key=len, reverse=True):
        if base.lower().endswith(known):
            base = base[: -len(known)].rstrip("._-")
            break
    return (base or "sciscribe") + ext


def _gif_region(page, margin: float = 3.0):
    if not any(s.points for s in page.ink()):
        return (0.0, 0.0, page.width, page.height)
    x0, y0, x1, y1 = page.ink_bbox()
    return (max(0.0, x0 - margin), max(0.0, y0 - margin), min(page.width, x1 + margin), min(page.height, y1 + margin))


# ------------------------------------------------------------------ export
def export(req) -> tuple[bytes, dict]:
    """-> (body, headers) for one of the six formats (contract ``POST /api/v1/export``)."""
    from ..gif import animate_page_region
    from ..pdf_renderer import render_pdf
    from ..player import build_player_html
    from ..svg_renderer import render_svg

    if not isinstance(req, dict):
        raise invalid("request body must be a JSON object")
    fmt = _opt_str(req, "format", EXPORT_FORMATS)
    if fmt is None:
        raise invalid("field 'format' is required", field="format", allowed=list(EXPORT_FORMATS))
    job = parse_job(req)
    profile = machine_profile(req, fmt)
    gif_ppm = req.get("gif_px_per_mm")
    gif_ppm = 2.0 if gif_ppm is None else float(_number(gif_ppm, "gif_px_per_mm", 0.5, 6.0))
    with ENGINE_LOCK:
        doc, warnings = build(job)
        if job.page_index is not None or fmt in ("gcode", "ebb", "gif"):
            indices = [_page_index(job, doc)] if doc.pages else []
        else:
            indices = list(range(len(doc.pages)))
        suffix = f"_p{indices[0] + 1}" if (len(indices) == 1 and len(doc.pages) > 1) else ""
        sub = _subdoc(doc, indices)
        if fmt in ("gcode", "ebb"):
            if not indices:
                raise invalid("the document has no pages to compile")
            prog = _compile(doc.pages[indices[0]], profile, job.title, indices[0] + 1)
            body = prog.text.encode("utf-8")
            mstats = {"estimated_seconds": prog.stats["estimated_seconds"], "pen_downs": prog.stats["pen_downs"],
                      "oob_points": 0, "near_edge_points": prog.stats.get("near_edge_points", 0),
                      "lines": prog.stats.get("lines")}
        else:
            if fmt == "svg":
                body = render_svg(sub, mode=job.mode, title=job.title).encode("utf-8")
            elif fmt == "pdf":
                body = render_pdf(sub, mode=job.mode, title=job.title)
            elif fmt == "player":
                body = build_player_html(sub, title=f"sciscribe replay - {job.title}").encode("utf-8")
            else:  # gif: the inked part of one page, writing order
                page = doc.pages[indices[0]] if indices else None
                if page is None:
                    raise invalid("the document has no pages to animate")
                body = animate_page_region(page, _gif_region(page), px_per_mm=gif_ppm, strokes_per_frame=4,
                                           max_frames=200)
            mstats = _machine_stats(doc, indices, profile, job.title)
    fname = safe_filename(req.get("filename") or job.title) + suffix + EXTENSION[fmt]
    stats = {"format": fmt, "machine": profile.key, "pages": len(indices), "bytes": len(body), **mstats,
             "warnings": len(warnings)}
    headers = {"Content-Type": MIME[fmt], "Content-Disposition": f'attachment; filename="{fname}"',
               "X-SciScribe-Stats": json.dumps(stats, separators=(",", ":"))}
    return body, headers


# ------------------------------------------------------------------ simulate
def simulate_job(req) -> dict:
    """Compile one page for the machine and replay it (contract ``POST /api/v1/simulate``)."""
    from ..gcode import render_sim_svg, simulate

    job = parse_job(req)
    profile = machine_profile(req)
    with ENGINE_LOCK:
        doc, warnings = build(job)
        if not doc.pages:
            raise invalid("the document has no pages to simulate")
        idx = _page_index(job, doc)
        page = doc.pages[idx]
        t0 = time.perf_counter()
        prog = _compile(page, profile, job.title, idx + 1)
        res = simulate(prog.text, profile)
        planner_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        svg = render_sim_svg(res, profile, page.width, page.height,
                             title=f"{job.title} - page {idx + 1} dry run")
    env = _envelope(profile)
    env.update({"bbox_machine": [round(v, 2) for v in res.bbox], "near_edge_points": prog.stats.get("near_edge_points", 0),
                "out_of_bounds": len(res.out_of_bounds)})
    return {"ok": True, "svg": svg, "pages": len(doc.pages), "page_index": idx, "machine": profile.key,
            "planner_ms": planner_ms, "stats": res.summary(), "gcode_stats": prog.stats, "envelope": env,
            "warnings": warnings + res.warnings[:20]}


# ------------------------------------------------------------------ machine console (mock only)
class _Clock:
    """Deterministic clock for the mock handshake: timeouts elapse instantly, never busy-wait."""

    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, dt: float) -> None:
        self.t += max(dt, 0.001)


_REAL_PORT_FIELDS = ("port", "real", "real_port", "i_understand", "unlock", "write")


def _refuse_real_port(req: dict) -> None:
    hits = [k for k in _REAL_PORT_FIELDS if req.get(k)]
    if hits:
        raise ApiError(403, "HARDWARE_LOCKED", "real serial ports are disabled in the Web Studio (mock controller only); "
                       "use the CLI with --port and --i-understand for real hardware", {"fields": hits, "mode": "mock"})


def _protocol(profile) -> str:
    return "ebb" if profile.protocol == "ebb" else "grbl"


def _mock_session(profile):
    """Fresh mock controller + streamer after the handshake -> (port, streamer, banner/state)."""
    clk = _Clock()
    if _protocol(profile) == "ebb":
        from ..ebb_serial import EBBStreamer, MockEBBSerial

        port = MockEBBSerial(kinematics=profile.section("ebb").get("kinematics", "corexy"))
        st = EBBStreamer(port, profile, clock=clk, sleep=clk.sleep)
        return port, st, st.handshake()
    from ..mock_serial import MockGrblSerial
    from ..serial_sender import GrblStreamer

    port = MockGrblSerial()
    st = GrblStreamer(port, profile, require_idle=False, clock=clk, sleep=clk.sleep)
    return port, st, st.handshake()


def _query(profile, st, cmd: str) -> list[str]:
    if _protocol(profile) == "ebb":
        st._write(cmd)
        if cmd == "V":
            return [st._wait(lambda s: "EBB" in s.upper(), 3.0, "EBB version")]
        if cmd == "QM":
            return [st._wait(lambda s: s.startswith("QM"), 3.0, "motor status")]
        out = []
        while len(out) < 20:
            ln = st._wait(lambda s: True, 3.0, f"reply to {cmd}")
            out.append(ln)
            if ln == "OK" or ln.startswith("!"):
                break
        return out
    if cmd == "?":
        st._write("?")
        return [st._wait_for(lambda ln: ln.startswith("<"), 3.0, "status report")]
    st._write(cmd + "\n")
    out = []
    while len(out) < 200:
        ln = st._wait_for(lambda x: True, 3.0, f"reply to {cmd}")
        out.append(ln)
        if ln == "ok" or ln.startswith("error"):
            break
    return out


def machine_status(req: dict) -> dict:
    profile = machine_profile(req)
    port, st, state = _mock_session(profile)
    try:
        status = _query(profile, st, "QM" if _protocol(profile) == "ebb" else "?")[0]
    finally:
        port.close()
    if _protocol(profile) == "ebb":  # handshake returned the version string; QM,0,0,0,0 = nothing moving
        banner, state = state, ("Idle" if status.startswith("QM,0,") else "Run")
    else:
        banner = None
    return {"ok": True, "mode": "mock", "write_locked": True, "real_port_enabled": False,
            "machine": profile.key, "display_name": profile.display_name, "protocol": profile.protocol,
            "controller": type(port).__name__, "state": state, "banner": banner, "status_line": status,
            "soft_limits_mm": _envelope(profile), "allowed_queries": list(READ_ONLY_QUERIES[_protocol(profile)])}


def machine_capabilities(req: dict) -> dict:
    """GET /api/v1/machine/capabilities (HW-010, read-only): built by sciscribe.machine.web."""
    from ..machine.web import capabilities_payload

    return capabilities_payload(machine_profile(req), on_error=unknown_profile)


def machine_probe(req) -> dict:
    """Read-only query against a fresh mock controller; anything else is 403 HARDWARE_LOCKED."""
    if not isinstance(req, dict):
        raise invalid("request body must be a JSON object")
    _refuse_real_port(req)
    cmd = req.get("command", "?")
    if not isinstance(cmd, str):
        raise invalid("field 'command' must be a string", field="command")
    profile = machine_profile(req)
    allowed = READ_ONLY_QUERIES[_protocol(profile)]
    norm = cmd.strip().upper()
    if norm not in allowed or any(c in cmd.strip() for c in "\r\n"):
        raise ApiError(403, "HARDWARE_LOCKED", f"{cmd.strip()[:40]!r} is not a read-only query: the Web Studio "
                       f"machine console is write-locked (allowed: {' '.join(allowed)})",
                       {"command": cmd.strip()[:40], "allowed": list(allowed), "mode": "mock"})
    port, st, _ = _mock_session(profile)
    try:
        reply = _query(profile, st, norm)
    finally:
        port.close()
    return {"ok": True, "mode": "mock", "write_locked": True, "machine": profile.key,
            "controller": type(port).__name__, "command": norm, "reply": reply}
