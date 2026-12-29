"""``sciscribe align-photo``: argument definitions and command body (ALIGN-010).

``cli.py`` only registers this sub-command.  The command is **read-only**: it
reads a photo and a fiducial file, prints the rigid correction and writes
``align.json``.  It never opens a serial port, never moves the machine and
never writes G-code.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

DETECT_MAX_SIDE = 1600


def _pair(text: str, sep: str, what: str) -> tuple[float, float]:
    parts = text.lower().replace(" ", "").split(sep)
    if len(parts) != 2:
        raise ValueError(f"{what} must look like A{sep}B (got {text!r})")
    return float(parts[0]), float(parts[1])


def add_align_photo_parser(sub) -> argparse.ArgumentParser:
    p = sub.add_parser("align-photo", help="READ-ONLY: bed photo (bed fiducials + 4 page markers) -> rigid paper "
                       "rotation/shift (align.json); never moves the machine, never writes G-code")
    p.add_argument("photo", help="photo of the bed with the paper on it (PNG; JPEG needs OpenCV or Pillow)")
    p.add_argument("--fiducials", required=True, help="bed fiducial JSON (ids and centres in machine mm)")
    p.add_argument("--machine", default=argparse.SUPPRESS, help="profile key (default: active_profile)")
    p.add_argument("--page-size", default="210x297", help="paper W x H in mm (default 210x297)")
    p.add_argument("-o", "--output", default=None, help="write the result as JSON (align.json)")
    p.add_argument("--offset", default=None, metavar="DX,DY", help="the page offset the G-code compile uses (mm)")
    p.add_argument("--content-box", default=None, metavar="X0,Y0,X1,Y1",
                   help="page-mm box that bounds all ink; its corrected corners must stay inside the soft limits "
                        "(default: the whole page)")
    p.add_argument("--marker-size", type=float, default=18.0, help="page marker edge length (mm)")
    p.add_argument("--inset", type=float, default=8.0, help="page edge to marker distance (mm)")
    p.add_argument("--detector", default="auto", help="marker detector plugin: auto, sciscribe, aruco (if installed)")
    p.add_argument("--target-p95", type=float, default=None, help="paper-fit p95 limit in mm (default 1.0)")
    p.add_argument("--max-rotation", type=float, default=None, help="refuse above this rotation in deg (default 5)")
    p.add_argument("--max-shift", type=float, default=None,
                   help="refuse above this page-centre shift in mm (default 20)")
    p.set_defaults(func=cmd_align_photo)
    return p


def cmd_align_photo(args) -> int:
    """Exit codes: 0 = ok, 1 = refused (align.json still written), 2 = bad input."""
    from ..capture.imageio import decode_gray, downscale
    from ..config import load_machine_profile
    from .bedalign import AlignLimits, align_paper, detect_all, load_fiducials
    from .bedmarkers import PAGE_IDS
    from .markers import PageLayout

    try:
        profile = load_machine_profile(args.profile, getattr(args, "machine", None))
        fiducials = load_fiducials(Path(args.fiducials))
        pw, ph = _pair(args.page_size, "x", "--page-size")
        offset = _pair(args.offset, ",", "--offset") if args.offset else (0.0, 0.0)
        box = [float(v) for v in args.content_box.split(",")] if args.content_box else None
        over = {k: v for k, v in (("target_p95_mm", args.target_p95), ("max_rotation_deg", args.max_rotation),
                                  ("max_shift_mm", args.max_shift)) if v is not None}
        limits = AlignLimits(**over)
        layout = PageLayout(width=pw, height=ph, size=args.marker_size, inset=args.inset)
        canvas, info = decode_gray(Path(args.photo).read_bytes(), max_side=DETECT_MAX_SIDE)
        canvas, _ = downscale(canvas, DETECT_MAX_SIDE)
        wanted = list(PAGE_IDS) + [f.id for f in fiducials]
        markers, detector = detect_all(canvas, args.detector, wanted)
        result = align_paper(markers, fiducials, layout, profile, page_size=(pw, ph), offset=offset, limits=limits,
                             content_box=box)
    except (OSError, ValueError, KeyError, RuntimeError) as exc:  # ImageDecodeError / CaptureUnavailable included
        print(f"error: {exc}", file=sys.stderr)
        return 2
    result.detector = detector
    print(f"photo {info['image_px'][0]}x{info['image_px'][1]} px (detected at {canvas.width}x{canvas.height}), "
          f"detector {detector}, markers {[m.id for m in markers]}")
    for line in result.summary_lines():
        print("  " + line)
    if args.output:
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result.to_dict(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"alignment -> {out}")
    print("read-only: nothing was sent to the machine and no G-code was written")
    return 0 if result.ok else 1
