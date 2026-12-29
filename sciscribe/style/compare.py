"""Side-by-side comparison of the built-in handwriting style presets (``sciscribe style-compare``).

The same text is laid out and deformed once per preset, each block is rasterised
with the pure-Python renderer, labelled in the project's own single-line font and
stacked into one PNG (no Pillow needed).
"""
from __future__ import annotations

from pathlib import Path

STYLE_COMPARE_TEXT = (
    "由胡克定律可得杨氏模量 $E=\\frac{4mgL}{\\pi d^2 \\Delta L}$，测量结果的合成不确定度为 "
    "$u_C=\\sqrt{u_A^2+u_B^2}$。\n\n"
    "$$\\ce{2KMnO4 + 5H2O2 + 3H2SO4 -> K2SO4 + 2MnSO4 + 5O2 ^ + 8H2O}$$\n"
)


def _label_strokes(text: str, x: float, y: float, size_mm: float, fonts) -> list:
    """Single-line strokes of a label (page mm, baseline at ``y``) in the project's own fonts."""
    from ..fonts.glyph import BASELINE, UPM

    k = size_mm / UPM
    out = []
    for ch in text:
        if ch == " ":
            x += 0.3 * size_mm
            continue
        g, _missing = fonts.glyph(ch)
        out += [[(x + u * k, y + (v - BASELINE) * k) for u, v in st] for st in g.strokes]
        x += g.advance * k
    return out


def render_style_canvas(text: str = STYLE_COMPARE_TEXT, styles=None, seed: int = 7, px_per_mm: float = 5.0,
                        page: str = "A4_lab", fonts=()):
    """One raster canvas: the same text written in each style preset, stacked with a label per style.

    ``fonts``: external font files (FONT-030) used for the text and the labels, highest priority first."""
    from ..config import load_json, resolve_style, style_presets
    from ..fonts.sources import resolve_font_stack
    from ..pipeline import RenderSettings, build_document
    from ..raster import Canvas, render_region_png

    names = list(styles) if styles else list(style_presets())
    font_files = list(fonts or ())
    label_fonts = resolve_font_stack(fonts=font_files)  # the labels use the same font entry point
    blocks = []
    for name in names:
        doc, _ = build_document(text, RenderSettings(page=page, style=name, seed=seed, fonts=font_files))
        pg = doc.pages[0]
        pts = [q for st in pg.strokes if st.kind == "ink" for q in st.points]
        x0, x1 = min(q[0] for q in pts) - 3.0, max(q[0] for q in pts) + 3.0
        y0, y1 = min(q[1] for q in pts) - 3.0, max(q[1] for q in pts) + 3.0
        body = render_region_png(pg, None, (x0, y0, x1, y1), px_per_mm=px_per_mm, pen_mm=0.42, realistic=True)
        spec = load_json(resolve_style(name))
        label = f"{name}  {spec.get('display_name', '')}".rstrip()
        head = Canvas(body.width, int(round(9.0 * px_per_mm)))
        for st in _label_strokes(label, 3.0, 7.0, 5.0, label_fonts):
            head.polyline([(u * px_per_mm, v * px_per_mm) for u, v in st], max(1.0, 0.3 * px_per_mm), 0)
        blocks.append((head, body))
    gap = int(round(4.0 * px_per_mm))
    W = max(b.width for h, b in blocks)
    H = sum(h.height + b.height for h, b in blocks) + gap * (len(blocks) + 1)
    out = Canvas(W, H)
    y = gap
    for head, body in blocks:
        for part in (head, body):
            for row in range(part.height):
                out.px[(y + row) * W:(y + row) * W + part.width] = part.px[row * part.width:(row + 1) * part.width]
            y += part.height
        for xx in range(W):  # thin separator between styles
            out.set(xx, y + gap // 2, 215)
        y += gap
    return out


def render_style_compare(text: str = STYLE_COMPARE_TEXT, styles=None, seed: int = 7, px_per_mm: float = 5.0,
                         page: str = "A4_lab", fonts=()) -> bytes:
    """The comparison as PNG bytes (deterministic for a given text, style list, seed and fonts)."""
    return render_style_canvas(text, styles, seed=seed, px_per_mm=px_per_mm, page=page, fonts=fonts).to_png_bytes()


def write_style_compare(path, text: str = STYLE_COMPARE_TEXT, styles=None, seed: int = 7, px_per_mm: float = 5.0,
                        page: str = "A4_lab", fonts=()):
    """Render the comparison and save it as a PNG at ``path``; returns the canvas."""
    canvas = render_style_canvas(text, styles, seed=seed, px_per_mm=px_per_mm, page=page, fonts=fonts)
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.save_png(out)
    return canvas


def run_style_compare(args) -> int:
    """``sciscribe style-compare`` (argparse namespace from cli.py)."""
    styles = [s.strip() for s in args.styles.split(",") if s.strip()] if args.styles else None
    text = Path(args.text_file).read_text(encoding="utf-8") if args.text_file else (args.text or STYLE_COMPARE_TEXT)
    canvas = write_style_compare(args.output, text, styles, seed=args.seed, px_per_mm=args.px_per_mm,
                                 fonts=getattr(args, "font", None) or ())
    print(f"style comparison ({canvas.width} x {canvas.height} px) -> {Path(args.output)}")
    return 0
