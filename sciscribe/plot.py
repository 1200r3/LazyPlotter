"""Hand-drawn single-line data plots: scatter + least-squares line.

A ```` ```plot ```` fenced block in the Markdown source describes the plot,
either as JSON or as ``key: value`` lines::

    ```plot
    title: 砝码质量 m 与读数 x 的关系
    x: m / kg
    y: x / mm
    data: 0.5, 1.26; 1.0, 2.51; 1.5, 3.79
    fit: linear          # linear (default) | none
    width: 110           # mm, optional (default 0.66 x text width)
    height: 62           # mm, optional
    eq: x = k m + b      # optional: variable names of the fitted equation
    ```

``data`` may also be given as one ``x, y`` pair per line after a bare
``data:`` line.

The fitted equation is written with the plot's own variables, never a
generic ``y``/``x`` that could mean something else on the axes: the names
come from the axis labels with their unit removed (``m / kg`` -> ``m``,
``$\\bar{x}$ (mm)`` -> ``\\bar{x}``, ``弹簧伸长量 Δl / mm`` -> ``Δl``; TeX
in ``$...$`` is kept), and fall back to ``y`` / ``x`` when a label is missing,
has no symbol or both would read the same.  ``eq:`` overrides them: its value
is the equation with ``k`` and ``b`` as placeholders - ``eq: \\bar{x} = k m + b``
or ``eq: F = k\\Delta l`` (the ``+ b`` is optional) - and only the two names
are taken from it (JSON: ``"eq": "..."``).

Numbers are written the way a careful student would: the slope and the
intercept keep as many significant figures as the measured y readings have
(as written in the source, 2..5, default 3), in plain decimals for
10^-2 <= |v| < 10^sig and as ``a x 10^n`` otherwise; R^2 has four decimals and
reads ``R^2 > 0.9999`` when it would round to 1.0000.  Labels never overlap one
another, the axes, the tick marks, the data crosses or the fitted line: tick
labels are thinned when they would touch, and the equation block goes to the
first free corner of the axes area (upper-left for a rising line).  An axis
title is never written right over a tick mark (a glyph stroke there reads as
the tick's continuation, ``m / kg`` used to put its slash on the "3" tick): the
frame keeps room for the x-axis title after the last tick, above the arrow.
Everything here is pure geometry in millimetres (y grows
downward, origin at the bottom-left corner of the plot frame); the layout
engine turns the labels into handwritten glyphs and the whole plot into one
layout line, so it flows through SVG/PDF/G-code/replay like any other ink.

The two axes are ruler lines that must meet at the origin.  The layout
engine emits them as strokes of their own role (``AXIS_ROLE``), and after the
style deformer's length jitter (which shortened a 100 mm axis by up to ~1 mm,
QA2) :func:`connect_plot_axes` puts their ends back: each axis runs
``AXIS_MIN_OVER``..``AXIS_MAX_OVER`` past the other at the origin and ends at
its arrow tip.
"""
from __future__ import annotations

import json
import math
import random
import re
import statistics
from dataclasses import dataclass, field


@dataclass
class PlotSpec:
    points: list[tuple[float, float]]
    title: str = ""
    xlabel: str = ""
    ylabel: str = ""
    fit: str = "linear"
    width: float | None = None
    height: float | None = None
    y_sig: int | None = None  # significant figures of the y readings as written (None: unknown)
    y_res: int | None = None  # exponent of their finest resolution ("1.27" -> -2, "3010" -> 1)
    eq_vars: tuple[str, str] | None = None  # (y name, x name) from an ``eq:`` line


@dataclass
class LineFit:
    k: float
    b: float
    r2: float
    n: int


@dataclass
class PlotGeometry:
    width: float
    height: float  # of the frame that contains everything (labels included)
    # strokes[0] / [1]: the x / y axis (drawn from the origin out), [2] / [3]: their arrow heads
    strokes: list[list[tuple[float, float]]] = field(default_factory=list)
    # (text, x, y_baseline, anchor 'l'|'c'|'r', size factor, is_math)
    labels: list[tuple[str, float, float, str, float, bool]] = field(default_factory=list)
    fit: LineFit | None = None


def parse_plot_spec(text: str) -> PlotSpec:
    """JSON (``{...}``) or ``key: value`` lines -> :class:`PlotSpec`."""
    src = text.strip()
    if src.startswith("{"):
        d = json.loads(src, parse_float=str, parse_int=str)  # keep "1.270" as written (precision)
        toks = [(str(x), str(y)) for x, y in d.get("data", d.get("points", []))]
        return PlotSpec([(float(x), float(y)) for x, y in toks], str(d.get("title", "")),
                        str(d.get("x", d.get("xlabel", ""))), str(d.get("y", d.get("ylabel", ""))),
                        str(d.get("fit", "linear")).lower(), _num(d.get("width")), _num(d.get("height")),
                        *_y_precision(y for _, y in toks), eq_vars=parse_eq_vars(d.get("eq")))
    kv: dict[str, str] = {}
    toks: list[tuple[str, str]] = []
    in_data = False
    for raw in src.splitlines():
        line = raw.split("#", 1)[0].strip() if not raw.strip().startswith("title") else raw.strip()
        if not line:
            continue
        key, sep, val = line.partition(":")
        k = key.strip().lower()
        if sep and k in ("title", "x", "y", "xlabel", "ylabel", "data", "points", "fit", "width", "height", "eq"):
            in_data = k in ("data", "points")
            if in_data:
                toks += _pair_tokens(val)
            else:
                kv[k] = val.strip()
            continue
        if in_data:
            toks += _pair_tokens(line)
    return PlotSpec([(float(x), float(y)) for x, y in toks], kv.get("title", ""), kv.get("x", kv.get("xlabel", "")),
                    kv.get("y", kv.get("ylabel", "")), kv.get("fit", "linear").lower(), _num(kv.get("width")),
                    _num(kv.get("height")), *_y_precision(y for _, y in toks), eq_vars=parse_eq_vars(kv.get("eq")))


_EQ_TEMPLATE = re.compile(r"^\s*(?P<y>.+?)\s*=\s*k\s*(?P<x>.+?)\s*(?:\+\s*b\s*)?$", re.S)
_CJK = re.compile(r"[\u2e80-\u9fff\uf900-\ufaff\uff00-\uffef]")
_FUNCS = ("lg", "ln", "log", "exp", "sin", "cos", "tan")


def parse_eq_vars(text) -> tuple[str, str] | None:
    """``"\\bar{x} = k m + b"`` -> ``("\\bar{x}", "m")``: the names of an ``eq:`` template (k, b: placeholders)."""
    if text in (None, ""):
        return None
    m = _EQ_TEMPLATE.match(str(text).strip().strip("$"))
    if not m:
        raise ValueError(f"plot 'eq:' must read like 'y = kx + b' (k and b as placeholders), got {text!r}")
    return m.group("y").strip(), m.group("x").strip()


def _unit_split(label: str) -> str:
    """The quantity part of an axis label: ``m / kg`` -> ``m``, ``x (mm)`` -> ``x``."""
    s = label.strip()
    depth, in_math, slashes = 0, False, []
    for i, c in enumerate(s):
        if c == "$":
            in_math = not in_math
        elif c in "{(（":
            depth += 1
        elif c in "})）":
            depth -= 1
        elif c == "/" and depth == 0 and not in_math:
            slashes.append(i)
    spaced = [i for i in slashes if s[i - 1:i] == " " and s[i + 1:i + 2] == " "]
    if spaced or slashes:  # "quantity / unit" (ISO); a spaced slash wins: "1/T / K^{-1}"
        s = s[:(spaced or slashes)[0]].strip()
    q = re.sub(r"\s*[(（\[［][^()（）\[\]［］]*[)）\]］]\s*$", "", s).strip()  # "x (mm)", "x（mm）"
    return s if q in _FUNCS else q  # "ln(U/V)" is no unit


def axis_symbol(label: str) -> str | None:
    """The variable an axis label names (TeX), or None: unit removed, the last ``$...$`` if any,
    else a short Latin/Greek name or the symbol after a Chinese word (``弹簧伸长量 Δl`` -> ``Δl``)."""
    s = _unit_split(label or "")
    maths = re.findall(r"\$([^$]+)\$", s)
    if maths:
        name = maths[-1].strip()
    elif _CJK.search(s):
        tail = s.split()[-1] if s.split() else ""
        name = tail if tail and not _CJK.search(tail) else ""
    else:
        name = s
    if not name or len(name) > 16 or any(c in name for c in "%&#$") or _CJK.search(name):
        return None
    return re.sub(rf"(?<![\\A-Za-z])({'|'.join(_FUNCS)})(?![A-Za-z])", r"\\\1", name)  # "lg I" -> \lg I


def fit_variables(spec: "PlotSpec") -> tuple[str, str]:
    """(dependent, independent) variable names of the fitted equation (see the module doc)."""
    if spec.eq_vars:
        return spec.eq_vars
    yv, xv = axis_symbol(spec.ylabel) or "y", axis_symbol(spec.xlabel) or "x"
    return ("y", "x") if yv == xv else (yv, xv)


def _num(v) -> float | None:
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _pair_tokens(s: str) -> list[tuple[str, str]]:
    """``x, y`` pairs as the source wrote them (strings), so their precision is known."""
    out = []
    for chunk in s.replace("；", ";").split(";"):
        nums = [t for t in chunk.replace("，", ",").replace("(", " ").replace(")", " ").replace(",", " ").split() if t]
        for i in range(0, len(nums) - 1, 2):
            float(nums[i]), float(nums[i + 1])  # ValueError on anything that is not a number
            out.append((nums[i], nums[i + 1]))
    return out


def _pairs(s: str) -> list[tuple[float, float]]:
    return [(float(x), float(y)) for x, y in _pair_tokens(s)]


def precision(token: str) -> tuple[int, int] | None:
    """(significant figures, exponent of the last digit) of a number as written:
    "1.27" -> (3, -2), "0.500" -> (3, -3), "3010" -> (3, 1), "2.5e3" -> (2, 2); None for 0."""
    mant, _, ex = token.strip().lstrip("+-").lower().partition("e")
    whole, dot, frac = mant.partition(".")
    if not (whole + frac).isdigit() or (ex and not ex.lstrip("+-").isdigit()):
        return None
    digits = (whole + frac).lstrip("0")
    if not digits:
        return None  # a zero says nothing about the precision
    e = int(ex) if ex else 0
    if dot:
        return len(digits), e - len(frac)
    core = digits.rstrip("0") or digits[0]  # trailing zeros of an integer: not significant
    return len(core), e + len(digits) - len(core)


def _y_precision(tokens) -> tuple[int | None, int | None]:
    """(median significant figures, finest last-digit exponent) of the y readings."""
    ps = [q for q in (precision(t) for t in tokens) if q]
    if not ps:
        return None, None
    return statistics.median_low([n for n, _ in ps]), min(r for _, r in ps)


def coef_sig(spec: PlotSpec) -> int:
    """Significant figures for the fitted slope / intercept: those of the y readings (2..5, default 3)."""
    return max(2, min(5, spec.y_sig)) if spec.y_sig else 3


def fit_equation(fit: "LineFit", spec: PlotSpec) -> str:
    """``y = k x + b`` as TeX, in the plot's own variables (:func:`fit_variables`): both with the
    readings' significant figures, and the intercept never finer than one digit below the readings'
    last digit (an intercept that rounds to zero there is left out: it is zero within the precision
    of the data)."""
    sig = coef_sig(spec)
    yv, xv = fit_variables(spec)
    if re.match(r"[\d.+\-−]", xv) or "/" in xv:  # "1/T": keep the product readable
        xv = f"({xv})"
    elif xv[:1] in "IlOo":  # a handwritten I / l / O after the digits would read as one more digit
        xv = "\\," + xv
    eq = f"{yv} = {fmt_coef(fit.k, sig)}{xv}"
    b = fit.b
    if spec.y_res is not None:
        b = round(b, -(spec.y_res - 1))
        if b:
            sig = min(sig, math.floor(math.log10(abs(b))) - (spec.y_res - 1) + 1)
    return eq if b == 0 else f"{eq} {'-' if b < 0 else '+'} {fmt_coef(abs(b), sig)}"


def fit_line(points) -> LineFit:
    """Ordinary least squares y = k x + b (mean-centred sums), with R^2."""
    n = len(points)
    if n < 2:
        raise ValueError("a linear fit needs at least two points")
    mx = sum(x for x, _ in points) / n
    my = sum(y for _, y in points) / n
    sxx = sum((x - mx) ** 2 for x, _ in points)
    sxy = sum((x - mx) * (y - my) for x, y in points)
    syy = sum((y - my) ** 2 for _, y in points)
    if sxx == 0:
        raise ValueError("all x values are equal; the slope is undefined")
    k = sxy / sxx
    b = my - k * mx
    ss_res = sum((y - (k * x + b)) ** 2 for x, y in points)
    r2 = 1.0 - ss_res / syy if syy > 0 else 1.0
    return LineFit(k, b, r2, n)


def nice_ticks(lo: float, hi: float, target: int = 5) -> list[float]:
    """Round tick values (1/2/5 x 10^n) covering [lo, hi]."""
    if hi <= lo:
        hi = lo + 1.0
    raw = (hi - lo) / max(1, target)
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    k = math.floor(lo / step + 1e-9)
    ticks = []
    while True:
        t = round(k * step, 12)
        ticks.append(t)
        if t >= hi - 1e-12:
            return ticks
        k += 1


def fmt_tick(v: float, ticks: list[float]) -> str:
    step = ticks[1] - ticks[0] if len(ticks) > 1 else 1.0
    dec = max(0, -int(math.floor(math.log10(step) + 1e-9))) if step < 1 else 0
    if step == 2.5 * 10 ** math.floor(math.log10(step)) and step < 10:
        dec += 1
    s = f"{v:.{dec}f}"
    return "0" if float(s) == 0 else s


def fmt_coef(v: float, sig: int = 3) -> str:
    """``v`` with ``sig`` significant figures (trailing zeros kept): plain decimals when that
    needs no invented integer zeros and at most 4 decimals (2.54, 0.0467, 0.005, 123), otherwise
    TeX ``a\\times10^{n}`` (4.67\\times10^{-3}, 1.23\\times10^{3})."""
    if v == 0 or not math.isfinite(v):
        return "0" if v == 0 else str(v)
    sig = max(1, sig)
    e = math.floor(math.log10(abs(v)))
    if abs(round(v, sig - 1 - e)) >= 10 ** (e + 1):  # 9.996 -> 10.0: one more integer digit
        e += 1
    if e < sig and sig - 1 - e <= 4:
        return f"{v:.{max(0, sig - 1 - e)}f}"
    m = v / 10 ** e
    return f"{m:.{sig - 1}f}\\times10^{{{e}}}"


def fmt_r2(r2: float) -> str:
    """R^2 with four decimals; ``R^2 > 0.9999`` when that would round to 1.0000 (only an exact fit is 1)."""
    if r2 >= 1.0:
        return "R^2 = 1"
    if round(r2, 4) >= 1.0:
        return "R^2 > 0.9999"
    return f"R^2 = {r2:.4f}"


LABEL_CLEAR = 0.8  # mm kept free around the equation block (plot strokes and other labels)
TITLE_CLEAR = 0.4  # ... around axis titles
TICK_CLEAR = 0.8   # mm an axis title keeps sideways from a tick mark it would sit right over ...
TICK_GAP = 2.0     # ... when its ink comes closer than this above the tick (it would read as one stroke)
XLABEL_ROOM = 0.25  # the frame keeps room after the last tick for an x-axis title up to this x frame width
AXIS_ROLE = "plot_axis"  # stroke role of the two axes (the rest of the plot is "plot")


def _estimate_label(text: str, size: float, is_math: bool, em: float) -> tuple[float, float, float]:
    """(width, ascent, descent) in mm of a label when no font measure is given."""
    plain = re.sub(r"[{}^_\\]", "", re.sub(r"\\[A-Za-z]+", "x", text))
    w = sum(1.0 if ord(c) > 0x2E7F else 0.3 if c == " " else 0.55 for c in plain)
    return w * size * em, 0.78 * size * em, 0.22 * size * em


def plot_geometry(spec: PlotSpec, width: float, height: float, em: float, seed: int = 0,
                  measure=None, title_width: float | None = None, _eq_band: float = 0.0) -> PlotGeometry:
    """Lay the plot out in a ``width x height`` mm frame (origin bottom-left, y down).

    ``measure(text, size, is_math) -> (width, ascent, descent)`` in mm (the layout engine passes its
    real glyph metrics) places the labels; without it their size is estimated.  ``title_width``: the
    widest the title may be, centred on the frame (default: the frame width).  When no corner of the
    axes area is free for the equation block, the frame grows by a band under the tick labels and
    the block goes there (``_eq_band`` is that internal second pass); ``PlotGeometry.height`` is the
    final frame height."""
    if len(spec.points) < 1:
        raise ValueError("plot block has no data points")

    def metrics(text, size, is_math):
        return measure(text, size, is_math) if measure else _estimate_label(text, size, is_math, em)

    rng = random.Random(seed)
    g = PlotGeometry(width, height)
    xs = [p[0] for p in spec.points]
    ys = [p[1] for p in spec.points]
    if spec.fit != "none" and len(spec.points) >= 2:
        g.fit = fit_line(spec.points)
    xlo, xhi = min(0.0, min(xs)), max(xs)
    ylo, yhi = min(0.0, min(ys)), max(ys)
    if g.fit:  # make room for the fitted line over the data span
        for x in (xlo, xhi):
            y = g.fit.k * x + g.fit.b
            ylo, yhi = min(ylo, y), max(yhi, y)
    xt, yt = nice_ticks(xlo, xhi), nice_ticks(ylo, yhi)
    fs = 0.62  # tick label size factor (of em)
    lab_h = fs * em * 0.75
    left = 0.6 * em * max(len(fmt_tick(v, yt)) for v in yt) * fs + 2.2
    bottom = lab_h + 3.4 + _eq_band  # tick labels under the x axis (and the equation band)
    top = 1.6 * em if spec.title else 0.5 * em  # title / arrow head room
    right = 0.9 * em
    if spec.xlabel:  # room for the x-axis title between the last tick (at 92 % of the axes) and the frame edge
        xl_w = metrics(spec.xlabel, 0.72, False)[0]
        if xl_w <= XLABEL_ROOM * width:
            right = max(right, (TICK_CLEAR + xl_w + 0.3 - 0.08 * (width - left)) / 0.92)
    t_size, t_x = 0.82, (left + width - right) / 2  # title: over the axes, within title_width
    if spec.title:
        room = max(width, title_width or width)
        lo_x, hi_x = (width - room) / 2 + 0.5, (width + room) / 2 - 0.5
        tw = metrics(spec.title, 0.82, False)[0]
        t_size = min(0.82, 0.82 * (hi_x - lo_x) / max(tw, 1e-9))
        tw *= t_size / 0.82
        t_x = min(max(t_x, lo_x + tw / 2), hi_x - tw / 2)
        if spec.ylabel:  # the y-axis title sits under the title row at the left
            y_right = left + 2.0 + metrics(spec.ylabel, 0.72, False)[0] + 1.5
            if t_x - tw / 2 < y_right:
                if y_right + tw <= hi_x:
                    t_x = y_right + tw / 2  # move right of it
                else:
                    top += 0.8 * em  # or give the title a row of its own
    ax0, ay0 = left, -bottom                    # origin of the axes (y down: negative is up)
    aw, ah = width - left - right, height - bottom - top
    if aw <= 10 or ah <= 10:
        raise ValueError("plot frame too small")
    sx = aw / (xt[-1] - xt[0]) * 0.92
    sy = ah / (yt[-1] - yt[0]) * 0.92

    def P(x, y):
        return (ax0 + (x - xt[0]) * sx, ay0 - (y - yt[0]) * sy)

    def wobble(p0, p1, over=0.5):
        """A ruler line with a tiny, deterministic wobble and overshoot at both ends."""
        (x0, y0), (x1, y1) = p0, p1
        L = math.hypot(x1 - x0, y1 - y0) or 1.0
        ux, uy = (x1 - x0) / L, (y1 - y0) / L
        o0, o1 = over * (0.6 + 0.4 * rng.random()), over * (0.6 + 0.4 * rng.random())
        mid = 0.15 * rng.uniform(-1, 1)
        return [(x0 - ux * o0, y0 - uy * o0), ((x0 + x1) / 2 - uy * mid, (y0 + y1) / 2 + ux * mid),
                (x1 + ux * o1, y1 + uy * o1)]

    x_end = ax0 + aw + 0.6 * right
    y_end = ay0 - ah - 0.3 * top
    g.strokes.append(wobble((ax0, ay0), (x_end, ay0), 0.3))          # x axis
    g.strokes.append(wobble((ax0, ay0), (ax0, y_end), 0.3))          # y axis
    a = 1.6
    g.strokes.append([(x_end - a, ay0 - a * 0.45), (x_end + 0.3, ay0), (x_end - a, ay0 + a * 0.45)])
    g.strokes.append([(ax0 - a * 0.45, y_end + a), (ax0, y_end - 0.3), (ax0 + a * 0.45, y_end + a)])
    tick = 1.0
    both_zero = xt[0] == 0 and yt[0] == 0
    xlabels: list[tuple[str, float, float, str]] = []  # tick labels: (text, x, baseline, anchor)
    ylabels: list[tuple[str, float, float, str]] = []
    for v in xt:
        X, _ = P(v, yt[0])
        if v != xt[0]:
            g.strokes.append([(X, ay0), (X, ay0 - tick)])
        if v == xt[0] and both_zero:  # one "0" at the origin, as by hand
            xlabels.append(("0", ax0 - 1.2, ay0 + 1.2 + lab_h, "r"))
            continue
        xlabels.append((fmt_tick(v, xt), X, ay0 + 1.2 + lab_h, "c"))
    for v in yt:
        _, Y = P(xt[0], v)
        if v != yt[0]:
            g.strokes.append([(ax0, Y), (ax0 + tick, Y)])
        if v == yt[0] and both_zero:
            continue
        ylabels.append((fmt_tick(v, yt), ax0 - 1.2, Y + lab_h / 2, "r"))
    r = 0.9  # scatter crosses
    # A point on an axis (e.g. x = 0) would merge with the axis line: it also gets an arc round its cross,
    # on the inner side only, so the axis closes it into a "D" (a quarter at the origin) and the tick
    # labels outside the axes stay clear.  Angles in the y-down frame: -90 deg points up.
    ring = 1.6
    for x, y in spec.points:
        X, Y = P(x, y)
        g.strokes.append([(X - r, Y - r), (X + r, Y + r)])
        g.strokes.append([(X - r, Y + r), (X + r, Y - r)])
        on_y, on_x = X - ax0 <= r + 0.3, ay0 - Y <= r + 0.3
        if on_y or on_x:
            a0, a1 = (-90, 0) if on_y and on_x else (-90, 90) if on_y else (-180, 0)
            g.strokes.append([(X + ring * math.cos(math.radians(a)), Y + ring * math.sin(math.radians(a)))
                              for a in range(a0, a1 + 1, 9)])
    eq = r2 = ""
    if g.fit:
        f = g.fit
        span = max(xs) - min(xs)
        x0, x1 = min(xs) - 0.06 * span, max(xs) + 0.06 * span
        x0 = max(x0, xt[0])
        p0, p1 = P(x0, f.k * x0 + f.b), P(x1, f.k * x1 + f.b)
        g.strokes.append(wobble(p0, p1, 0.0))
        eq, r2 = fit_equation(f, spec), fmt_r2(f.r2)

    # ---- labels: measured boxes, no label on another label or on the plot's ink
    def lbox(text, x, y, anchor, size, is_math):
        w, asc, desc = metrics(text, size, is_math)
        bx = x - (w if anchor == "r" else w / 2 if anchor == "c" else 0.0)
        return (bx, y - asc, bx + w, y + desc)

    def overlap(p, q, gap=0.0):
        return p[0] - gap < q[2] and q[0] - gap < p[2] and p[1] - gap < q[3] and q[1] - gap < p[3]

    ink: list[tuple[float, float]] = []  # every plot stroke sampled at <= 0.5 mm
    for st in g.strokes:
        for (u0, v0), (u1, v1) in zip(st, st[1:]):
            n = max(1, int(math.hypot(u1 - u0, v1 - v0) / 0.5))
            ink += [(u0 + (u1 - u0) * i / n, v0 + (v1 - v0) * i / n) for i in range(n + 1)]
    boxes: list[tuple[float, float, float, float]] = []

    def hits(b, clear):
        """Collision score of box ``b``: ink samples inside it, labels it touches, leaving the frame."""
        x0_, y0_, x1_, y1_ = b[0] - clear, b[1] - clear, b[2] + clear, b[3] + clear
        n = sum(1 for u, v in ink if x0_ <= u <= x1_ and y0_ <= v <= y1_)
        n += 100 * sum(1 for q in boxes if overlap(b, q, clear))
        return n + 1000 * (b[0] < 0 or b[2] > width or b[1] < -height or b[3] > 0)

    def add(text, x, y, anchor, size, is_math):
        boxes.append(lbox(text, x, y, anchor, size, is_math))
        g.labels.append((text, x, y, anchor, size, is_math))

    for labels in (xlabels, ylabels):  # every tick label, or every 2nd / 5th / 10th if neighbours touch
        for stride in (1, 2, 5, 10):
            kept = labels[::stride]
            bs = [lbox(t, x, y, a, fs, False) for t, x, y, a in kept]
            if not any(overlap(q0, q1, 0.8) for q0, q1 in zip(bs, bs[1:])):
                break
        for t, x, y, a in kept:
            add(t, x, y, a, fs, False)
    if spec.ylabel:  # next to the arrow head of the y axis
        add(spec.ylabel, ax0 + 2.0, y_end + 0.2 * em, "l", 0.72, False)
    if spec.title:
        add(spec.title, t_x, -height + 0.95 * em, "c", t_size, False)
    if spec.xlabel:  # above the x axis at its right end, descenders clear of the tick marks
        _w, asc, desc = metrics(spec.xlabel, 0.72, False)
        base = ay0 - tick - 0.6 - desc
        rows = [base - k * (asc + desc + 0.6) for k in range(4)]
        tick_x = [P(v, yt[0])[0] for v in xt[1:]]
        after = tick_x[-1] + TICK_CLEAR if tick_x else ax0 + aw  # right of the last tick, over the arrow
        cands = [(ax0 + aw, rows[0], "r"), (after, rows[0], "l")]
        cands += [(ax0 + aw, y, "r") for y in rows[1:]] + [(after, y, "l") for y in rows[1:]]

        def title_cost(i):
            b = lbox(spec.xlabel, *cands[i], 0.72, False)
            over_tick = b[3] > ay0 - tick - TICK_GAP and any(b[0] - TICK_CLEAR < X < b[2] + TICK_CLEAR
                                                              for X in tick_x)
            return hits(b, TITLE_CLEAR) + 50 * over_tick, i

        k = min(range(len(cands)), key=title_cost)
        add(spec.xlabel, *cands[k], 0.72, False)
    if eq:  # the equation block: the first free corner of the axes area
        e_size = 0.78
        (w1, a1, d1), (w2, a2, d2) = metrics(eq, e_size, True), metrics(r2, e_size, True)
        if _eq_band and max(w1, w2) > width - ax0 - 0.5:  # a narrow plot: the band block fits the frame
            e_size *= (width - ax0 - 0.5) / max(w1, w2)
            (w1, a1, d1), (w2, a2, d2) = metrics(eq, e_size, True), metrics(r2, e_size, True)
        d = max(1.05 * em * e_size / 0.78, d1 + a2 + 0.6)  # baseline to baseline
        top_y, bot_y = ay0 - ah + 0.15 * em, ay0 - tick - 0.8
        xl, xr = ax0 + max(2.5, 0.04 * aw), ax0 + aw - 0.5
        corners = [("tl", xl, top_y), ("br", xr, bot_y), ("tr", xr, top_y), ("bl", xl, bot_y)]
        if g.fit.k < 0:  # a falling line leaves the upper-right and lower-left corners free
            corners = [corners[2], corners[3], corners[0], corners[1]]
        cands = corners + [(c, x, y + k * 0.5 * em * (1 if c[0] == "t" else -1))
                           for c, x, y in corners for k in (1, 2, 3)]
        if _eq_band:  # the band reserved under the tick labels, aligned with the y axis
            cands.insert(0, ("tl", ax0, ay0 + 1.2 + lab_h + 0.25 * fs * em + 1.0))

        def block(c, x, y):
            b1 = y + a1 if c[0] == "t" else y - d2 - d
            anchor = "l" if c[1] == "l" else "r"
            return [(eq, x, b1, anchor), (r2, x, b1 + d, anchor)]

        def cost(i):
            bs = [lbox(t, x, y, a, e_size, True) for t, x, y, a in block(*cands[i])]
            return hits((min(q[0] for q in bs), min(q[1] for q in bs), max(q[2] for q in bs),
                         max(q[3] for q in bs)), LABEL_CLEAR)

        costs = [cost(i) for i in range(len(cands))]
        best = costs.index(min(costs))
        if costs[best] and not _eq_band:  # nowhere free inside: a band under the tick labels
            band = a1 + d + d2 + 0.25 * fs * em + 2.0
            return plot_geometry(spec, width, height + band, em, seed, measure, title_width, _eq_band=band)
        for t, x, y, a in block(*cands[best]):
            add(t, x, y, a, e_size, True)
    return g


# ---------------------------------------------------------------- after the style jitter
AXIS_MIN_OVER = 0.25  # mm each axis runs past the other at the origin, at least ...
AXIS_MAX_OVER = 0.8   # ... and at most (the table rules' overshoot)
ARROW_SHORT = 0.3     # mm an axis may stop short of its arrow tip ...
ARROW_PAST = 0.15     # ... or run past it


def _along(pts, t: float, axis: int) -> float:
    """The other coordinate of polyline ``pts`` where coordinate ``axis`` is ``t`` (ends extrapolated)."""
    o = 1 - axis
    for a, b in zip(pts, pts[1:]):
        lo, hi = sorted((a[axis], b[axis]))
        if lo <= t <= hi and hi > lo:
            return a[o] + (t - a[axis]) / (b[axis] - a[axis]) * (b[o] - a[o])
    i = min(range(len(pts)), key=lambda k: abs(pts[k][axis] - t))
    a, b = pts[i], pts[i + 1] if i + 1 < len(pts) else pts[i - 1]
    if abs(b[axis] - a[axis]) < 1e-9:
        return a[o]
    return a[o] + (t - a[axis]) / (b[axis] - a[axis]) * (b[o] - a[o])


def _shift_end(pts: list, i: int, axis: int, delta: float) -> list:
    """Move end ``i`` (0 or -1) of a polyline along its own end segment until its coordinate ``axis``
    has changed by ``delta`` (outward or inward; trimming past a vertex drops that vertex)."""
    pts = list(pts)
    while abs(delta) > 1e-12:
        end, nb = pts[i], pts[1] if i == 0 else pts[-2]
        d = (end[0] - nb[0], end[1] - nb[1])
        if abs(d[axis]) < 1e-9:
            break
        t = delta / d[axis]
        if t > -0.95 or len(pts) <= 2:
            t = max(t, -0.95)
            pts[i] = (end[0] + d[0] * t, end[1] + d[1] * t)
            break
        delta -= nb[axis] - end[axis]
        pts.pop(i)
    return pts


def _clamp(v: float, lo: float, hi: float) -> float:
    return min(hi, max(lo, v))


def connect_plot_axes(doc) -> None:
    """Put the ends of every plot's axes back after the style deformation (see the module doc).

    The axes of one plot are the two ``AXIS_ROLE`` strokes sharing a ``(line, atom)`` - x axis
    first, drawn from the origin to the right, then the y axis, drawn from the origin up - and
    their arrow heads are the first two ``"plot"`` strokes of that group.  An end is moved along
    its own end segment, so the axis stays straight."""
    for page in doc.pages:
        groups: dict = {}
        for s in page.strokes:
            if s.kind == "ink" and s.role in (AXIS_ROLE, "plot") and len(s.points) >= 2:
                groups.setdefault((s.line, s.atom), []).append(s)
        for strokes in groups.values():
            axes = [s for s in strokes if s.role == AXIS_ROLE]
            heads = [s for s in strokes if s.role != AXIS_ROLE][:2]
            if len(axes) != 2:
                continue
            X, Y = list(axes[0].points), list(axes[1].points)
            if not (abs(X[-1][0] - X[0][0]) > abs(X[-1][1] - X[0][1])
                    and abs(Y[-1][1] - Y[0][1]) > abs(Y[-1][0] - Y[0][0])):
                continue
            over = _along(Y, X[0][1], 1) - X[0][0]  # the x axis starts this far left of the y axis
            X = _shift_end(X, 0, 0, over - _clamp(over, AXIS_MIN_OVER, AXIS_MAX_OVER))
            over = Y[0][1] - _along(X, Y[0][0], 0)  # the y axis starts this far below the x axis
            Y = _shift_end(Y, 0, 1, _clamp(over, AXIS_MIN_OVER, AXIS_MAX_OVER) - over)
            if len(heads) == 2:
                tip = max(heads[0].points, key=lambda q: q[0])
                if abs(tip[1] - X[-1][1]) < 1.5 and abs(tip[0] - X[-1][0]) < 4.0:
                    past = X[-1][0] - tip[0]
                    X = _shift_end(X, -1, 0, _clamp(past, -ARROW_SHORT, ARROW_PAST) - past)
                tip = min(heads[1].points, key=lambda q: q[1])
                if abs(tip[0] - Y[-1][0]) < 1.5 and abs(tip[1] - Y[-1][1]) < 4.0:
                    past = tip[1] - Y[-1][1]
                    Y = _shift_end(Y, -1, 1, past - _clamp(past, -ARROW_SHORT, ARROW_PAST))
            axes[0].points, axes[1].points = X, Y
