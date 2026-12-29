"""``sciscribe`` command-line interface."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .config import REPO_ROOT, list_machine_profiles, load_machine_profile


def _settings(args):
    from .pipeline import RenderSettings

    return RenderSettings(page=args.page, background=args.background, em=args.em, line_pitch=args.pitch,
                          style=getattr(args, "style", None), seed=getattr(args, "seed", None),
                          math=not getattr(args, "no_math", False), cjk=not getattr(args, "no_cjk", False),
                          fonts=list(getattr(args, "font", None) or []),
                          equation_numbering=getattr(args, "eq_numbers", None),
                          equation_section_level=getattr(args, "eq_section_level", None),
                          cjk_source=getattr(args, "cjk_source", None))


def _add_layout_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("input", help="Markdown file with $TeX$ math and \\ce{} chemistry")
    p.add_argument("--page", default="A4_lab", help="page preset (A4_lab, A4_default, A5_lab_pad, notebook_168x210)")
    p.add_argument("--background", choices=["ruled", "box", "blank"], default=None)
    p.add_argument("--em", type=float, default=None, help="font size: mm per 1000 font units")
    p.add_argument("--pitch", type=float, default=None, help="ruled line pitch in mm")
    p.add_argument("--style", default=None, help="style preset name (highschool_normal, neat_exam, rushed_lab, "
                   "compact_notes) or style spec JSON (enables handwriting deformation)")
    p.add_argument("--seed", type=int, default=None)
    p.add_argument("--no-math", action="store_true")
    p.add_argument("--no-cjk", action="store_true")
    p.add_argument("--cjk-source", choices=["auto", "makemeahanzi", "noto"], default=None,
                   help="Chinese glyphs: auto = Make Me a Hanzi stroke order, Noto skeletons for the rest (default); "
                        "makemeahanzi = stroke-order data only; noto = previous skeleton set only")
    p.add_argument("--eq-numbers", choices=["envs", "all", "off", "section"], default=None,
                   help="display equation numbers: envs = LaTeX (equation/align numbered, * not; default), "
                        "all = every display, off = only explicit \\tag, "
                        "section = like envs but (2.3) = 3rd equation of section 2 (see --eq-section-level)")
    p.add_argument("--eq-section-level", type=int, choices=range(1, 7), default=None, metavar="N",
                   help="with --eq-numbers section: Markdown heading level that starts a section "
                        "(default 2 = '##'; displays before the first such heading are (0.n))")
    p.add_argument("--font", action="append", default=[],
                   help="extra font (.slfont .gfont .tfont .jhf .svg .ttf/.otf/.ttc, sciscribe CJK .json, "
                        "makemeahanzi graphics*.txt or *.jsonl.gz); repeatable")


def _warn(doc, limit: int = 10) -> None:
    """Document warnings (unknown TeX commands, oversized formulas ...) -> stderr, at most ``limit``."""
    warns = doc.meta.get("warnings") or []
    for w in warns[:limit]:
        print(f"warning: {w}", file=sys.stderr)
    if len(warns) > limit:
        print(f"warning: ... and {len(warns) - limit} more warnings", file=sys.stderr)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")  # byte-identical G-code/SVG/HTML on every OS


def cmd_render(args) -> int:
    from .pipeline import build_from_file
    from .svg_renderer import render_svg

    doc, _engine = build_from_file(args.input, _settings(args))
    _warn(doc)
    if args.svg:
        _write(Path(args.svg), render_svg(doc, mode=args.mode, title=Path(args.input).stem))
        print(f"SVG  -> {args.svg} ({args.mode})")
    if args.pdf:
        from .pdf_renderer import write_pdf

        write_pdf(doc, args.pdf, mode=args.mode)
        print(f"PDF  -> {args.pdf}")
    if args.ir:
        _write(Path(args.ir), doc.to_json())
        print(f"IR   -> {args.ir}")
    from .fonts.sources import font_source_stats, format_font_report  # FONT-030: glyphs per font source
    print(format_font_report(font_source_stats(doc)))
    print(json.dumps(doc.stats(), ensure_ascii=False))
    if doc.meta.get("missing_chars"):
        miss = doc.meta["missing_chars"]
        print(f"warning: {len(miss)} distinct characters have no glyph (placeholders drawn): "
              + "".join(list(miss)[:40]), file=sys.stderr)
    return 0


def _gcode_paths(out: Path, n: int) -> list[Path]:
    return [out if i == 0 else out.with_name(f"{out.stem}_p{i + 1}{out.suffix}") for i in range(n)]


def cmd_gcode(args) -> int:
    from .gcode import CompileOptions, compile_page
    from .pipeline import build_from_file

    profile = load_machine_profile(args.profile, args.machine)
    doc, _ = build_from_file(args.input, _settings(args))
    _warn(doc)
    out = Path(args.output)
    offset = tuple(float(v) for v in args.offset.split(",")) if args.offset else (0.0, 0.0)
    from .gcode.postprocess import config_from_cli  # GEO-010
    opts = CompileOptions(order=args.order, title=Path(args.input).name, offset=offset,
                          postprocess=config_from_cli(profile, args.postprocess))
    for page, path in zip(doc.pages, _gcode_paths(out, len(doc.pages))):
        prog = compile_page(page, profile, opts)
        _write(path, prog.text)
        print(f"G-code page {page.number} -> {path}  {json.dumps(prog.stats)}")
    return 0


def cmd_send(args) -> int:
    from .mock_serial import MockGrblSerial
    from .serial_sender import GrblStreamer, StreamError, open_real_port

    profile = load_machine_profile(args.profile, args.machine)
    lines = Path(args.gcode).read_text(encoding="utf-8").splitlines()
    if profile.protocol == "ebb":
        return _send_ebb(args, profile, lines)
    if args.port:
        port = open_real_port(args.port, profile, i_understand=args.i_understand)
        print(f"streaming {len(lines)} lines to REAL port {args.port}")
    else:
        port = MockGrblSerial()
        print(f"streaming {len(lines)} lines to MOCK controller (no hardware touched)")
    try:
        rep = GrblStreamer(port, profile, sleep=(lambda s: None) if not args.port else __import__("time").sleep).stream(lines)
    except StreamError as exc:
        print(f"ABORTED: {exc}", file=sys.stderr)
        return 2
    finally:
        port.close()
    print(f"done: sent={rep.sent} ok={rep.acked} final_state={rep.final_state}")
    return 0


def _send_ebb(args, profile, lines) -> int:
    from .ebb_serial import EBBStreamer, MockEBBSerial, open_real_ebb_port
    from .serial_sender import StreamError

    if args.port:
        port = open_real_ebb_port(args.port, i_understand=args.i_understand)
        print(f"streaming {len(lines)} EBB commands to REAL port {args.port}")
    else:
        port = MockEBBSerial(kinematics=profile.section("ebb").get("kinematics", "corexy"))
        print(f"streaming {len(lines)} EBB commands to MOCK EiBotBoard (no hardware touched)")
    try:
        rep = EBBStreamer(port, profile, sleep=(lambda s: None) if not args.port else __import__("time").sleep).stream(lines)
    except StreamError as exc:
        print(f"ABORTED: {exc}", file=sys.stderr)
        return 2
    finally:
        port.close()
    print(f"done: sent={rep.sent} ok={rep.acked} final_state={rep.final_state}")
    return 0


def cmd_dryrun(args) -> int:
    from .gcode import asymmetric_l_dryrun

    profile = load_machine_profile(args.profile, args.machine)
    prog = asymmetric_l_dryrun(profile, args.right, args.down)
    _write(Path(args.output), prog.text)
    print(f"asymmetric L dry run -> {args.output}")
    return 0


def cmd_simulate(args) -> int:
    from .gcode import render_sim_svg, simulate

    profile = load_machine_profile(args.profile, args.machine)
    res = simulate(Path(args.gcode).read_text(encoding="utf-8"), profile)
    if args.output:
        _write(Path(args.output), render_sim_svg(res, profile, args.page_width, args.page_height,
                                                 title=f"replay of {Path(args.gcode).name}"))
        print(f"replay SVG -> {args.output}")
    print(json.dumps(res.summary()))
    for w in res.warnings[:10] + res.out_of_bounds[:10]:
        print("  !", w)
    return 1 if res.out_of_bounds else 0


def cmd_vision_selftest(args) -> int:
    from .vision.synthetic import selftest

    reports = [selftest(rotation_deg=r, keystone=k) for r, k in ((12.0, 0.16), (-25.0, 0.10), (3.0, 0.22))]
    ok = all(r["passed"] for r in reports)
    payload = {"summary": "4-marker homography self-test on synthetic skewed photos",
               "passed": ok, "max_error_mm": max(r["test_point_max_error_mm"] for r in reports), "runs": reports}
    if args.output:
        _write(Path(args.output), json.dumps(payload, indent=2))
        print(f"report -> {args.output}")
    print(json.dumps({k: payload[k] for k in ("passed", "max_error_mm")}))
    return 0 if ok else 1


def cmd_markers_sheet(args) -> int:
    from .vision import PageLayout, marker_sheet_svg

    _write(Path(args.output), marker_sheet_svg(PageLayout(size=args.size)))
    print(f"calibration sheet -> {args.output} (print at 100% scale)")
    return 0


def _load_gray(path):
    from .raster import Canvas

    src = Path(path)
    if src.suffix.lower() == ".png":
        return Canvas.load_png(src)
    import cv2  # type: ignore  # JPEG etc. need OpenCV (pure-Python path reads PNG only)

    import numpy as np  # cv2 depends on numpy

    # cv2.imread cannot open non-ASCII paths on Windows (the repo lives under 工作区): decode from bytes
    arr = cv2.imdecode(np.fromfile(str(src), dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    if arr is None:
        raise ValueError(f"cannot decode image {path}")
    img = Canvas(arr.shape[1], arr.shape[0])
    img.px = bytearray(arr.tobytes())
    return img


def _page(doc, n: int):
    """1-based ``--page-no`` lookup: a clear error instead of an IndexError (or 0 silently meaning the last page)."""
    if not 1 <= n <= len(doc.pages):
        raise SystemExit(f"error: --page-no {n} is out of range: the document has {len(doc.pages)} page(s)")
    return doc.pages[n - 1]


def cmd_compare_photo(args) -> int:
    import math

    from .pipeline import build_from_file
    from .vision import PageLayout, detect_markers, fit_page, rectify
    from .vision.compare import compare_photo_to_page, heatmap_svg, synthetic_written_photo

    layout = PageLayout(size=args.size)
    doc, _ = build_from_file(args.input, _settings(args))
    _warn(doc)
    page = _page(doc, args.page_no)
    k = args.px_per_mm
    profile = load_machine_profile(args.profile, args.machine)
    if args.synthetic:
        dx, dy, sx, sy, rot = (float(v) for v in args.synthetic.split(","))
        r = math.radians(rot)
        cx, cy = page.width / 2, page.height / 2
        a, b, d, e = sx * math.cos(r), -sy * math.sin(r), sx * math.sin(r), sy * math.cos(r)
        truth = [a, b, cx - a * cx - b * cy + dx, d, e, cy - d * cx - e * cy + dy]
        img = synthetic_written_photo(page, k, truth, layout, drop_every=60)
        print(f"synthetic written page: offset ({dx:+g}, {dy:+g}) mm, scale ({sx:g}, {sy:g}), rotation {rot:+g} deg")
    else:
        if not args.photo:
            raise SystemExit("--photo is required (or use --synthetic)")
        img = _load_gray(args.photo)
        if not args.rectified:
            fit = fit_page(detect_markers(img), layout)
            print(f"markers {[m.id for m in fit.markers]}, corner rms {fit.rms_mm:.3f} mm")
            img = rectify(img, fit, layout, k)
    res = compare_photo_to_page(img, page, k, layout, profile=profile)
    _write(Path(args.output), heatmap_svg(img, res, page, k, use_fit=args.after_fit,
                                          title=f"photo vs IR - {Path(args.input).name} p{args.page_no}"))
    summary = res.summary()
    if args.json:
        _write(Path(args.json), json.dumps(summary, indent=2, ensure_ascii=False))
    print(f"heat map -> {args.output}")
    print(json.dumps({k2: v for k2, v in summary.items() if k2 != "advice"}, ensure_ascii=False))
    for line in res.advice:
        print("  *", line)
    return 0


def cmd_rectify(args) -> int:
    from .vision import PageLayout, detect_markers, fit_page, rectify

    layout = PageLayout(size=args.size)
    img = _load_gray(args.photo)
    fit = fit_page(detect_markers(img), layout)
    out = rectify(img, fit, layout, args.px_per_mm)
    out.save_png(args.output)
    print(json.dumps({"markers": [m.id for m in fit.markers], "corner_rms_mm": round(fit.rms_mm, 3),
                      "output": args.output}))
    return 0


def cmd_player(args) -> int:
    from .pipeline import build_from_file
    from .player import build_player_html

    doc, _ = build_from_file(args.input, _settings(args))
    _warn(doc)
    _write(Path(args.output), build_player_html(doc, title=f"sciscribe replay - {Path(args.input).name}",
                                                write_speed=args.write_speed))
    print(f"offline replay player -> {args.output} (double-click to open)")
    return 0


def cmd_ztest(args) -> int:
    """Pen-less Z ladder: Z up -> 1 -> 2 -> ... -> pen_down -> up, pure Z moves within soft limits."""
    from .gcode.backends import backend_for, f3
    from .gcode.compiler import Envelope, lint_program

    profile = load_machine_profile(args.profile, args.machine)
    pen = profile.pen
    if pen.get("type") != "z_stepper":
        print("this machine has no Z-stepper pen lift (servo): nothing to test", file=sys.stderr)
        return 2
    env = Envelope.from_profile(profile)
    up, down = float(pen.get("pen_up_z_mm", 0.0)), float(pen.get("pen_down_z_mm", 5.0))
    feed = min(float(pen.get("z_feed_mm_min", 1000)), args.feed)
    step = args.step if down >= up else -args.step
    ladder, z = [], up
    while (z - down) * (1 if step > 0 else -1) < -1e-9:
        z = round(z + step, 3)
        ladder.append(min(z, down) if step > 0 else max(z, down))
    lines = [f"; sciscribe Z ladder test - {profile.display_name}",
             "; REMOVE THE PEN first; watch for mechanical interference. 2 s pause on every step.",
             f"; pen_up_z={up} pen_down_z={down}"] + backend_for(profile).header()
    lines.append(f"G1 Z{f3(up)} F{f3(feed)}")
    for zz in ladder:
        env.check_z(zz)
        lines += [f"G1 Z{f3(zz)} F{f3(feed)}", "G4 P2"]
    lines.append(f"G1 Z{f3(up)} F{f3(feed)}")
    probs = lint_program(lines, profile, backend_for(profile))
    if probs:
        raise SystemExit("unsafe: " + "; ".join(probs))
    _write(Path(args.output), "\n".join(lines) + "\n")
    print(f"Z ladder {up} -> {ladder} -> {up} written to {args.output}")
    return 0


def cmd_probe(args) -> int:
    """READ-ONLY probe: banner, '?', '$G', '$$'. Never moves the machine."""
    from .mock_serial import MockGrblSerial
    from .serial_sender import GrblStreamer, StreamError, open_real_port

    profile = load_machine_profile(args.profile, args.machine)
    port = open_real_port(args.port, profile, i_understand=args.i_understand) if args.port else MockGrblSerial()
    st = GrblStreamer(port, profile, require_idle=False,
                      sleep=(lambda s: None) if not args.port else __import__("time").sleep)
    try:
        state = st.handshake()
        print(f"banner OK, state: {state}")
        for q in ("$G", "$$"):
            st._write(q + "\n")
            while True:
                ln = st._wait_for(lambda x: True, 3.0, f"reply to {q}")
                print("  " + ln)
                if ln == "ok" or ln.startswith("error"):
                    break
    except StreamError as exc:
        print(f"probe failed: {exc}", file=sys.stderr)
        return 2
    finally:
        port.close()
    return 0


def cmd_demo(args) -> int:
    """Regenerate every showcase artefact into --out (all offline, a few seconds)."""
    from .gcode import CompileOptions, asymmetric_l_dryrun, compile_page, render_sim_svg, simulate
    from .fonts.symbols import symbols_grid_document
    from .pdf_renderer import write_pdf
    from .pipeline import RenderSettings, build_from_file
    from .player import build_player_html
    from .svg_renderer import render_svg
    from .vision import PageLayout, marker_sheet_svg
    from .vision.synthetic import selftest

    out = Path(args.out)
    src = Path(args.input) if args.input else REPO_ROOT / "benchmarks" / "sample_lab_report.md"
    profile = load_machine_profile(args.profile, args.machine)
    made = []

    def save(name, text):
        _write(out / name, text)
        made.append(name)

    plain, _ = build_from_file(src, RenderSettings())
    save("stage1_layout_proof.svg", render_svg(plain, "engineering", title="layout proof"))
    write_pdf(plain, out / "stage1_layout_proof.pdf", title="sciscribe layout proof")
    made.append("stage1_layout_proof.pdf")
    styled, _ = build_from_file(src, RenderSettings(style="default"))
    boxed, _ = build_from_file(src, RenderSettings(style="default", background="box"))
    save("stage2_mixed_report_engineering.svg", render_svg(styled, "engineering", title="engineering"))
    save("stage2_mixed_report_realistic.svg", render_svg(boxed, "realistic", title="realistic"))
    write_pdf(boxed, out / "stage2_mixed_report.pdf", mode="realistic", title="sciscribe mixed report")
    made.append("stage2_mixed_report.pdf")
    save("stage2_stem_symbols_grid.svg", render_svg(symbols_grid_document(), "engineering", title="symbols"))
    prog = compile_page(styled.pages[0], profile, CompileOptions(title=src.name))
    save("stage3_sample_report.gcode", prog.text)
    save("stage3_gcode_sim.svg", render_sim_svg(simulate(prog.text, profile), profile, title="replay"))
    save("stage3_asymmetric_L_dryrun.gcode", asymmetric_l_dryrun(profile).text)
    rep = selftest()
    save("stage3_vision_report.json", json.dumps(rep, indent=2))
    save("marker_sheet.svg", marker_sheet_svg(PageLayout()))
    save("demo_player.html", build_player_html(boxed, title=f"sciscribe replay - {src.name}"))
    if not args.no_gif:
        from .gif import animate_page_region, lines_region

        pg = styled.pages[0]
        if args.gif_region:
            region = tuple(float(v) for v in args.gif_region.split(","))
        else:  # title + first lines of page 1, cropped by their own ink (no line cut in half)
            pg, region = lines_region(pg, args.gif_lines)
        gif = animate_page_region(pg, region, px_per_mm=args.gif_px_per_mm, strokes_per_frame=args.gif_strokes_per_frame,
                                  delay_cs=args.gif_delay_cs)
        (out / "writing_demo.gif").write_bytes(gif)
        made.append(f"writing_demo.gif ({len(gif) // 1024} KiB, region {','.join(f'{v:g}' for v in region)} mm)")
    print(f"{len(made)} artefacts in {out}/:")
    for m in made:
        print("  -", m)
    print(json.dumps({"pages": len(styled.pages), "pen_downs_p1": prog.stats["pen_downs"],
                      "vision_max_error_mm": rep["test_point_max_error_mm"]}))
    return 0


def cmd_calibrate(args) -> int:
    from dataclasses import replace

    from .config import load_style_spec
    from .ir import DocumentIR
    from .layout.engine import page_preset
    from .pipeline import RenderSettings, build_document
    from .style.calibrate import QUESTIONS, Measurements, build_custom_spec, comparison_markdown, interactive, save_spec
    from .svg_renderer import render_svg

    given = {k: getattr(args, k) for k, _, _ in QUESTIONS if getattr(args, k) is not None}
    m = interactive() if (args.interactive or (not given and sys.stdin.isatty())) else Measurements(**given)
    spec = build_custom_spec(load_style_spec(args.base), m, name=args.name)
    save_spec(spec, args.output)
    print(f"custom style -> {args.output}  layout: {json.dumps(spec['layout_overrides'], ensure_ascii=False)}")
    if args.compare:
        pages = []
        for label, style in (("默认风格 Default style", "default"), ("你的风格 Your style", args.output)):
            doc, _ = build_document(comparison_markdown(label), RenderSettings(style=style, page="A4_lab"))
            p = doc.pages[0]
            bottom = max((pt[1] for s in p.strokes if s.kind == "ink" for pt in s.points), default=60.0)
            p.height = min(p.height, bottom + 14.0)
            p.strokes = [s for s in p.strokes if s.kind == "ink" or all(pt[1] <= p.height for pt in s.points)]
            pages.append(p)
        for i, p in enumerate(pages, 1):
            p.number = i
        _write(Path(args.compare), render_svg(DocumentIR(pages), "realistic", title="style calibration"))
        print(f"comparison sheet -> {args.compare}")
    del replace, page_preset
    return 0


def cmd_gif(args) -> int:
    from .gif import animate_page_region
    from .pipeline import build_from_file

    doc, _ = build_from_file(args.input, _settings(args))
    _warn(doc)
    page = _page(doc, args.page_no)
    region = tuple(float(v) for v in args.region.split(",")) if args.region else (0.0, 0.0, page.width, page.height)
    data = animate_page_region(page, region, px_per_mm=args.px_per_mm, strokes_per_frame=args.strokes_per_frame,
                               delay_cs=args.delay_cs)
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(data)
    print(f"animated GIF -> {out} ({len(data) // 1024} KiB)")
    return 0


def cmd_preview(args) -> int:
    from .pipeline import build_from_file
    from .raster import render_page_png

    doc, _ = build_from_file(args.input, _settings(args))
    _warn(doc)
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    pages = [args.page_no] if args.page_no else list(range(1, len(doc.pages) + 1))
    for n in pages:
        path = out if len(pages) == 1 else out.with_name(f"{out.stem}_p{n}{out.suffix}")
        render_page_png(_page(doc, n), path, px_per_mm=args.px_per_mm, pen_mm=0.42, realistic=args.realistic)
        print(f"PNG page {n} -> {path}")
    return 0


def cmd_fonts(args) -> int:
    from .fonts.sources import run_fonts_command  # FONT-030
    return run_fonts_command(args)


def cmd_style_compare(args) -> int:
    from .style.compare import run_style_compare
    return run_style_compare(args)


def cmd_serve(args) -> int:
    from .web.server import run_server
    return run_server(args.host, args.port, lan=args.lan, open_browser=args.open)


def cmd_profiles(args) -> int:
    active = load_machine_profile(args.profile).key
    for key, name in list_machine_profiles(args.profile).items():
        print(f"{'*' if key == active else ' '} {key:34s} {name}")
    return 0


def cmd_smoke(args) -> int:
    """Stage-0 end-to-end loop: benchmark -> IR -> SVG -> G-code -> mock serial."""
    from .gcode import CompileOptions, compile_page
    from .mock_serial import MockGrblSerial
    from .pipeline import RenderSettings, build_from_file
    from .serial_sender import GrblStreamer
    from .svg_renderer import render_svg

    out = Path(args.out)
    src = Path(args.input) if args.input else REPO_ROOT / "benchmarks" / "sample_lab_report.md"
    doc, _ = build_from_file(src, RenderSettings(math=False))
    _write(out / "stage0_smoke.svg", render_svg(doc, "engineering", title="sciscribe stage 0 smoke"))
    profile = load_machine_profile(args.profile, args.machine)
    prog = compile_page(doc.pages[0], profile, CompileOptions(title=src.name))
    _write(out / "stage0_smoke.gcode", prog.text)
    rep = GrblStreamer(MockGrblSerial(), profile, sleep=lambda s: None).stream(prog.lines)
    summary = {"ir": doc.stats(), "gcode": prog.stats, "mock_serial": {"sent": rep.sent, "ok": rep.acked,
                                                                        "final": rep.final_state}}
    _write(out / "stage0_smoke.json", json.dumps(summary, ensure_ascii=False, indent=2))
    print(json.dumps(summary, ensure_ascii=False))
    return 0


def cmd_symbols(args) -> int:
    from .fonts.symbols import symbols_grid_document
    from .svg_renderer import render_svg

    doc = symbols_grid_document(cols=args.cols)
    _write(Path(args.output), render_svg(doc, "engineering", title="sciscribe symbols"))
    print(f"{doc.meta['symbols']} symbols -> {args.output}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="sciscribe", description="general-purpose STEM handwriting-machine engine: "
                                 "Markdown + LaTeX + \\ce -> single-line vectors -> SVG/PDF/PNG/GIF/G-code/EBB")
    ap.add_argument("--version", action="version", version=f"sciscribe {__version__}")
    ap.add_argument("--profile", default=None, help="machine_profile.json path (default: ./ or repo root)")
    ap.add_argument("--machine", default=None, help="profile key (default: active_profile)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("render", help="layout a document and write SVG/PDF/IR")
    _add_layout_args(r)
    r.add_argument("--svg")
    r.add_argument("--pdf")
    r.add_argument("--ir")
    r.add_argument("--mode", choices=["engineering", "realistic"], default="engineering")
    r.set_defaults(func=cmd_render)

    g = sub.add_parser("gcode", help="compile a document to G-code (one file per page)")
    _add_layout_args(g)
    g.add_argument("-o", "--output", required=True)
    g.add_argument("--order", default="group-greedy", choices=["reading", "group-greedy", "greedy", "group-2opt"],
                   help="pen-up travel ordering; group-2opt = group-greedy + 2-opt/Or-opt per text line "
                        "(opt-in, shorter travel, same ink)")
    g.add_argument("--offset", default=None, metavar="DX,DY",
                   help="shift the page by DX,DY mm before mapping (e.g. the compensation compare-photo suggests)")
    g.add_argument("--postprocess", default=None, metavar="FILE.json|PASSES",
                   help="path post-processing (default: the profile's path_postprocess section, absent = off): "
                        "a JSON file, or passes dejitter,smooth,corners,short | all | none (docs/path_postprocess.md)")
    g.set_defaults(func=cmd_gcode)

    s = sub.add_parser("send", help="stream G-code (MOCK by default; real port needs --port and --i-understand)")
    s.add_argument("gcode")
    s.add_argument("--port", default=None, help="REAL serial port, e.g. COM3 (omit for the mock controller)")
    s.add_argument("--i-understand", action="store_true", help="confirm real hardware motion")
    s.set_defaults(func=cmd_send)

    d = sub.add_parser("dryrun-l", help="pen-less asymmetric L dry run (right 20 mm, down 10 mm)")
    d.add_argument("-o", "--output", required=True)
    d.add_argument("--right", type=float, default=20.0)
    d.add_argument("--down", type=float, default=10.0)
    d.set_defaults(func=cmd_dryrun)

    si = sub.add_parser("simulate", help="replay a G-code file: stats + SVG (black = writing, red dashed = travel)")
    si.add_argument("gcode")
    si.add_argument("-o", "--output", default=None)
    si.add_argument("--page-width", type=float, default=210.0)
    si.add_argument("--page-height", type=float, default=297.0)
    si.set_defaults(func=cmd_simulate)

    pl = sub.add_parser("player", help="single-file offline HTML stroke-by-stroke replay")
    _add_layout_args(pl)
    pl.add_argument("-o", "--output", default="outputs/demo_player.html")
    pl.add_argument("--write-speed", type=float, default=45.0, help="pen speed while writing (mm/s)")
    pl.set_defaults(func=cmd_player)

    pv = sub.add_parser("preview", help="PNG preview of the pages (pure Python rasteriser)")
    _add_layout_args(pv)
    pv.add_argument("-o", "--output", default="outputs/preview.png")
    pv.add_argument("--page-no", type=int, default=None)
    pv.add_argument("--px-per-mm", type=float, default=4.0)
    pv.add_argument("--realistic", action="store_true", help="filled gel-pen outlines instead of hairlines")
    pv.set_defaults(func=cmd_preview)

    gf = sub.add_parser("gif", help="animated GIF of a page (region) being handwritten - for README / social posts")
    _add_layout_args(gf)
    gf.add_argument("-o", "--output", default="outputs/writing.gif")
    gf.add_argument("--page-no", type=int, default=1)
    gf.add_argument("--region", default=None, help="x0,y0,x1,y1 in mm (default: whole page)")
    gf.add_argument("--px-per-mm", type=float, default=3.0)
    gf.add_argument("--strokes-per-frame", type=int, default=4)
    gf.add_argument("--delay-cs", type=int, default=6, help="frame delay in 1/100 s")
    gf.set_defaults(func=cmd_gif)

    vs = sub.add_parser("vision-selftest", help="synthetic skewed-photo test of the 4-marker homography (< 0.5 mm)")
    vs.add_argument("-o", "--output", default=None)
    vs.set_defaults(func=cmd_vision_selftest)

    ms = sub.add_parser("markers-sheet", help="printable A4 SVG with the 4 corner markers")
    ms.add_argument("-o", "--output", default="outputs/marker_sheet.svg")
    ms.add_argument("--size", type=float, default=18.0)
    ms.set_defaults(func=cmd_markers_sheet)

    rc = sub.add_parser("rectify", help="flatten a phone photo of a marker page (PNG; JPEG needs OpenCV)")
    rc.add_argument("photo")
    rc.add_argument("-o", "--output", required=True)
    rc.add_argument("--px-per-mm", type=float, default=4.0)
    rc.add_argument("--size", type=float, default=18.0)
    rc.set_defaults(func=cmd_rectify)

    cp = sub.add_parser("compare-photo", help="photo of a written page vs its IR: error heat map + calibration advice")
    _add_layout_args(cp)
    cp.add_argument("--photo", default=None, help="phone photo with the 4 markers (PNG; JPEG needs OpenCV)")
    cp.add_argument("--rectified", action="store_true", help="photo is already a top-down page image at --px-per-mm")
    cp.add_argument("--synthetic", default=None, metavar="DX,DY,SX,SY,ROT",
                    help="no photo: simulate a machine with this geometric error, e.g. 0.8,-0.5,1.012,0.993,0.4")
    cp.add_argument("--page-no", type=int, default=1)
    cp.add_argument("--px-per-mm", type=float, default=2.0)
    cp.add_argument("--size", type=float, default=18.0, help="marker edge length (mm)")
    cp.add_argument("--after-fit", action="store_true", help="colour by residual after removing the fitted affine")
    cp.add_argument("-o", "--output", default="outputs/photo_vs_ir.svg")
    cp.add_argument("--json", default=None, help="also write the report as JSON")
    cp.set_defaults(func=cmd_compare_photo)

    # ALIGN-010: bed photo -> rigid paper alignment (align.json).  Read-only: never moves the machine, never
    # writes G-code.  The arguments and the command body live in vision/align_cli.py; cli.py only registers.
    from .vision.align_cli import add_align_photo_parser

    add_align_photo_parser(sub)

    sv = sub.add_parser("serve", help="local Web Studio: live preview + 6-format export (http://127.0.0.1:8765)")
    sv.add_argument("--host", default=None, help="bind address (default 127.0.0.1; --lan binds 0.0.0.0)")
    sv.add_argument("--port", type=int, default=8765)
    sv.add_argument("--lan", action="store_true", help="LAN phone capture: bind 0.0.0.0, one-time token required")
    sv.add_argument("--open", action="store_true", help="open the Studio in the default browser")
    sv.set_defaults(func=cmd_serve)

    p = sub.add_parser("profiles", help="list machine profiles")
    p.set_defaults(func=cmd_profiles)

    sy = sub.add_parser("symbols-grid", help="overview sheet of the single-line STEM symbol library")
    sy.add_argument("-o", "--output", default="outputs/stage2_stem_symbols_grid.svg")
    sy.add_argument("--cols", type=int, default=8)
    sy.set_defaults(func=cmd_symbols)

    sc = sub.add_parser("style-compare", help="the same text in every built-in style preset, stacked in one PNG")
    sc.add_argument("-o", "--output", default="outputs/style_compare.png")
    sc.add_argument("--seed", type=int, default=7)
    sc.add_argument("--text", default=None, help="Markdown/TeX text (default: Chinese + fraction + root + chemistry)")
    sc.add_argument("--text-file", default=None)
    sc.add_argument("--styles", default=None, help="comma-separated preset names or style JSON files (default: all 4)")
    sc.add_argument("--px-per-mm", type=float, default=5.0)
    sc.add_argument("--font", action="append", default=[], help="extra font file (as for render); repeatable")
    sc.set_defaults(func=cmd_style_compare)

    fo = sub.add_parser("fonts", help="list the font sources (built-in, bundled, font directory, --font files)")
    fo.add_argument("--font", action="append", default=[], help="also describe this font file; repeatable")
    fo.add_argument("--json", action="store_true", help="machine-readable output")
    fo.set_defaults(func=cmd_fonts)

    ca = sub.add_parser("calibrate", help="30-character personal handwriting calibration -> custom style JSON")
    ca.add_argument("-o", "--output", default="my_style.json")
    ca.add_argument("--compare", default="outputs/calibration_compare.svg")
    ca.add_argument("--base", default=None, help="base style spec (default: style_spec_highschool.json)")
    ca.add_argument("--name", default="personal")
    ca.add_argument("--interactive", action="store_true")
    for key, prompt, _default in [("cjk_height_mm", "mean CJK height mm", 0), ("cjk_width_mm", "mean CJK width mm", 0),
                                  ("char_gap_mm", "mean gap mm", 0), ("line_pitch_mm", "line pitch mm", 0),
                                  ("latin_slant_deg", "Latin slant deg", 0), ("h_tilt_deg", "CJK horizontal tilt deg", 0),
                                  ("neatness", "0.5 neat .. 1.6 quick", 0)]:
        ca.add_argument("--" + key.replace("_", "-"), dest=key, type=float, default=None, help=prompt)
    ca.set_defaults(func=cmd_calibrate)

    zt = sub.add_parser("ztest", help="pen-less Z ladder test (pure Z moves, pause on each step)")
    zt.add_argument("-o", "--output", default="outputs/ztest_ladder.gcode")
    zt.add_argument("--step", type=float, default=1.0)
    zt.add_argument("--feed", type=float, default=600.0, help="slow Z feed for the test (mm/min)")
    zt.set_defaults(func=cmd_ztest)

    pr = sub.add_parser("probe", help="READ-ONLY controller probe: banner, ?, $G, $$ (mock unless --port)")
    pr.add_argument("--port", default=None)
    pr.add_argument("--i-understand", action="store_true")
    pr.set_defaults(func=cmd_probe)

    de = sub.add_parser("demo", help="regenerate all showcase outputs (SVG/PDF/G-code/replay/vision report)")
    de.add_argument("--input", default=None)
    de.add_argument("--out", default="outputs")
    de.add_argument("--no-gif", action="store_true", help="skip the animated GIF")
    de.add_argument("--gif-region", default=None, help="crop x0,y0,x1,y1 in mm (default: title + first lines of page 1)")
    de.add_argument("--gif-lines", type=int, default=7, help="text lines (title included) in the default crop")
    de.add_argument("--gif-px-per-mm", type=float, default=3.0)
    de.add_argument("--gif-strokes-per-frame", type=int, default=4, help="speed: strokes added per frame")
    de.add_argument("--gif-delay-cs", type=int, default=6, help="frame delay in 1/100 s")
    de.set_defaults(func=cmd_demo)

    sm = sub.add_parser("smoke", help="stage-0 end-to-end smoke test")
    sm.add_argument("--input", default=None)
    sm.add_argument("--out", default="outputs")
    sm.set_defaults(func=cmd_smoke)

    # HW-010: `dry-frame` (hover frame trace, writes a file only) and `capabilities` (read-only);
    # their arguments and bodies live in sciscribe/machine/commands.py, no hardware logic here.
    from .machine.commands import register as register_machine_commands
    register_machine_commands(sub)
    return ap


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # never crash on a GBK / cp1252 Windows console
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
