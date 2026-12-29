"""CLI sub-commands of the machine capability module (HW-010).

``cli.build_parser`` only calls :func:`register`; argument definitions and command bodies live here so
that no hardware assumption lands in ``cli.py``.  Both commands are offline: ``dry-frame`` writes a
G-code file and sends nothing, ``capabilities`` only reads.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REFUSED_EXIT = 2


def register(sub) -> None:
    """Add ``dry-frame`` and ``capabilities`` to the ``sciscribe`` sub-parsers."""
    from ..cli import _add_layout_args

    d = sub.add_parser("dry-frame", help="hover dry frame: trace the job's bounding box once with the pen up "
                       "(about 3 s; writes a G-code file, sends nothing)")
    _add_layout_args(d)
    d.add_argument("-o", "--output", required=True)
    d.add_argument("--machine", default=argparse.SUPPRESS, help="profile key (same as the global --machine)")
    d.add_argument("--page-no", type=int, default=1, help="1-based page whose ink box is traced (default 1)")
    d.add_argument("--duration", type=float, default=None,
                   help="seconds for one lap (default: dry_frame.duration_s = 3; the travel feed caps the speed)")
    d.add_argument("--margin", type=float, default=None,
                   help="mm added around the ink box (default: dry_frame.margin_mm = 2)")
    d.add_argument("--offset", default=None, metavar="DX,DY", help="same page shift as `gcode --offset`")
    d.add_argument("--capabilities", default=None, metavar="FILE",
                   help="capabilities sidecar to use (default: optional machine_capabilities.json in ./, "
                        "the repo root or the package data)")
    d.set_defaults(func=cmd_dry_frame)

    c = sub.add_parser("capabilities", help="read-only: resolved machine capabilities (homing, Z float window, "
                       "bed fiducials, dry frame), where each came from, validation problems")
    c.add_argument("--machine", default=argparse.SUPPRESS, help="profile key (same as the global --machine)")
    c.add_argument("--json", action="store_true", help="machine-readable output")
    c.add_argument("--capabilities", default=None, metavar="FILE",
                   help="capabilities sidecar to use (default: search machine_capabilities.json; optional)")
    c.set_defaults(func=cmd_capabilities)


def _offset(text):
    if not text:
        return (0.0, 0.0)
    try:
        dx, dy = (float(v) for v in text.split(","))
    except ValueError:
        raise SystemExit(f"error: --offset expects DX,DY in mm, got {text!r}") from None
    return dx, dy


def cmd_dry_frame(args) -> int:
    from ..cli import _page, _settings, _warn, _write
    from ..config import load_machine_profile
    from ..gcode.compiler import SafetyLintError, SoftLimitError
    from ..pipeline import build_from_file
    from .capabilities import CapabilityError, resolve_capabilities
    from .dry_frame import DryFrameError, dry_frame_program

    profile = load_machine_profile(args.profile, args.machine)
    offset = _offset(args.offset)
    try:
        caps = resolve_capabilities(profile, args.capabilities).caps
        doc, _ = build_from_file(args.input, _settings(args))
        _warn(doc)
        page = _page(doc, args.page_no)
        prog = dry_frame_program(page, profile, caps, offset=offset, duration_s=args.duration,
                                 margin_mm=args.margin, title=Path(args.input).name)
    except (SoftLimitError, SafetyLintError, CapabilityError, DryFrameError) as exc:
        print(f"dry frame REFUSED: {exc}", file=sys.stderr)
        return REFUSED_EXIT
    _write(Path(args.output), prog.text)
    st = prog.stats
    print(f"dry frame page {page.number} -> {args.output}  {json.dumps(st)}")
    if st["duration_capped"]:
        print(f"note: one lap needs {st['frame_seconds']} s at the feed cap {st['feed_cap_mm_min']:g} mm/min "
              f"(asked {st['target_seconds']} s)", file=sys.stderr)
    print("nothing was sent. Check the paper, then stream it like any job (`sciscribe send` is MOCK unless --port).")
    return 0


def _describe(caps, profile) -> list[str]:
    h, w, b, d = caps.homing, caps.z_float_window, caps.bed_fiducials, caps.dry_frame
    rep = "unmeasured" if h.repeatability_mm is None else f"{h.repeatability_mm:g} mm"
    out = {"homing": f"mode={h.mode}  repeatability {rep} (target <= {h.repeatability_target_mm:g} mm)  "
                     "sciscribe never issues $H/G28"}
    if w is None:
        out["z_float_window"] = "n/a (no Z pen lift)"
    else:
        from .capabilities import pen_z, z_down_sign

        up, down = pen_z(profile)
        meas = f"measured {w.measured_at}" if w.measured_at else "unmeasured"
        out["z_float_window"] = (f"hover Z{w.hover_z_mm:g}  contact Z{w.contact_z_mm:g}  window "
                                 f"Z{w.window_shallow_z_mm:g}..Z{w.window_deep_z_mm:g}  (pen_up Z{up:g}, pen_down "
                                 f"Z{down:g}, down = {'+' if z_down_sign(profile) > 0 else '-'}Z)  {meas}")
    out["bed_fiducials"] = (f"{b.dictionary}  {len(b.fiducials)} fiducial(s)  min {b.min_count} for a rigid fit  "
                            f"p95 target {b.p95_target_mm:g} mm")
    cap = profile.motion.get("xy_travel_feed_mm_min", 4000)
    if d.max_feed_mm_min is not None:
        cap = min(float(cap), d.max_feed_mm_min)
    out["dry_frame"] = (f"{'enabled' if d.enabled else 'disabled'} for front-ends  {d.duration_s:g} s  margin "
                        f"{d.margin_mm:g} mm  z={d.z_source}  feed cap {cap:g} mm/min")
    return out


def cmd_capabilities(args) -> int:
    from ..config import load_machine_profile
    from .capabilities import SECTIONS, CapabilityError, resolve_capabilities

    profile = load_machine_profile(args.profile, args.machine)
    try:
        res = resolve_capabilities(profile, args.capabilities)
    except CapabilityError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return REFUSED_EXIT
    problems = res.caps.validate(profile)
    if args.json:
        print(json.dumps({"profile": profile.key, "sidecar": str(res.sidecar_path) if res.sidecar_path else None,
                          "sources": res.sources, "capabilities": res.caps.to_dict(), "problems": problems},
                         ensure_ascii=False, indent=2))
        return 1 if problems else 0
    print(f"machine capabilities - {profile.key} ({profile.display_name})")
    if res.sidecar_path:
        others = [k for k in res.sidecar_machines if k != profile.key]
        print(f"sidecar: {res.sidecar_path}" + (f" (also lists: {', '.join(others)})" if others else ""))
    else:
        print("sidecar: none (machine_capabilities.json is optional; searched ./, repo root, package data)")
    desc = _describe(res.caps, profile)
    for name in SECTIONS:
        print(f"  {name:15s} [{res.sources[name]:7s}] {desc[name]}")
    if problems:
        print(f"validation: {len(problems)} problem(s)")
        for p in problems:
            print(f"  - {p}")
        return 1
    print("validation: OK")
    return 0
