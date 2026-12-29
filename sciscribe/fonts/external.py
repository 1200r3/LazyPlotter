"""Adapters for external single-line (and outline) fonts.

Every adapter returns a :class:`GlyphSet` normalised to the shared 1000-UPM,
y-down grid (baseline 820) so it drops straight into a :class:`FontStack`.

Supported:

* ``.jhf``   Hershey fonts (the classic plotter vector fonts);
* ``.svg``   SVG fonts (``<font><glyph unicode=".." d=".."/>``), e.g. the EMS /
             Hershey Text single-line families used by AxiDraw / Inkscape;
* ``.gfont`` KDraw / 奎享 writing-robot fonts: the real binary container
             (plain ``enjoy`` header + ZIP of big-endian float32 strokes with
             0x00/0x01 pen flags; encrypted variants are refused with
             :class:`UnsupportedEncryptedGFontError`) and sciscribe's older JSON
             stroke-font schema (documented in :func:`load_gfont_json`);
* ``.tfont`` the open indexed trajectory font (``TFONT\x01``, CNCDraw layout);
* ``.slfont`` sciscribe's indexed binary single-line font;
* ``graphics.txt`` / ``*.jsonl.gz`` makemeahanzi medians;
* ``.ttf/.otf/.ttc`` outline fonts, converted to centre-lines lazily per character.
"""
from __future__ import annotations

import io
import json
import math
import re
import struct
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from ..geometry import Point, flatten_cubic, flatten_quad
from .glyph import BASELINE, CAP_TOP, Glyph, GlyphSet, script_of


# ======================================================================= SVG path
_PATH_TOKEN = re.compile(r"[MmLlHhVvCcSsQqTtAaZz]|[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")


def parse_svg_path(d: str, tol: float = 2.0) -> list[list[Point]]:
    """SVG path data -> polylines (all commands; arcs are flattened)."""
    toks = _PATH_TOKEN.findall(d or "")
    out: list[list[Point]] = []
    cur: list[Point] | None = None
    x = y = sx = sy = 0.0
    last_c2 = None
    last_q = None
    cmd = ""
    i = 0

    def nums(n):
        nonlocal i
        vals = [float(t) for t in toks[i:i + n]]
        if len(vals) < n:
            raise ValueError(f"truncated path data near {' '.join(toks[i - 2:i + n])}")
        i += n
        return vals

    while i < len(toks):
        t = toks[i]
        if t.isalpha():
            cmd = t
            i += 1
            if cmd in "Zz":
                if cur:
                    cur.append((sx, sy))
                x, y = sx, sy
                cur = None
                last_c2 = last_q = None
                continue
        rel = cmd.islower()
        C = cmd.upper()
        if C == "M":
            px, py = nums(2)
            x, y = (x + px, y + py) if rel else (px, py)
            sx, sy = x, y
            cur = [(x, y)]
            out.append(cur)
            cmd = "l" if rel else "L"
            last_c2 = last_q = None
            continue
        if cur is None:
            cur = [(x, y)]
            out.append(cur)
        if C == "L":
            px, py = nums(2)
            x, y = (x + px, y + py) if rel else (px, py)
            cur.append((x, y))
            last_c2 = last_q = None
        elif C == "H":
            (px,) = nums(1)
            x = x + px if rel else px
            cur.append((x, y))
            last_c2 = last_q = None
        elif C == "V":
            (py,) = nums(1)
            y = y + py if rel else py
            cur.append((x, y))
            last_c2 = last_q = None
        elif C in "CS":
            if C == "C":
                a, b, c, e, f, g = nums(6)
                c1 = (x + a, y + b) if rel else (a, b)
            else:
                c, e, f, g = nums(4)
                c1 = (2 * x - last_c2[0], 2 * y - last_c2[1]) if last_c2 else (x, y)
            c2 = (x + c, y + e) if rel else (c, e)
            end = (x + f, y + g) if rel else (f, g)
            cur.extend(flatten_cubic((x, y), c1, c2, end, tol))
            last_c2 = c2
            last_q = None
            x, y = end
        elif C in "QT":
            if C == "Q":
                a, b, f, g = nums(4)
                q = (x + a, y + b) if rel else (a, b)
            else:
                f, g = nums(2)
                q = (2 * x - last_q[0], 2 * y - last_q[1]) if last_q else (x, y)
            end = (x + f, y + g) if rel else (f, g)
            cur.extend(flatten_quad((x, y), q, end, tol))
            last_q = q
            last_c2 = None
            x, y = end
        elif C == "A":
            rx, ry, rot, large, sweep, f, g = nums(7)
            end = (x + f, y + g) if rel else (f, g)
            cur.extend(_arc_points((x, y), end, rx, ry, rot, bool(large), bool(sweep), tol))
            x, y = end
            last_c2 = last_q = None
        else:
            raise ValueError(f"unsupported path command {cmd!r}")
    return [s for s in out if len(s) >= 2]


def _arc_points(p0, p1, rx, ry, phi_deg, large, sweep, tol):
    """SVG endpoint arc -> points (W3C implementation notes F.6.5)."""
    if rx == 0 or ry == 0 or p0 == p1:
        return [p1]
    phi = math.radians(phi_deg)
    cp, sp = math.cos(phi), math.sin(phi)
    dx, dy = (p0[0] - p1[0]) / 2, (p0[1] - p1[1]) / 2
    x1 = cp * dx + sp * dy
    y1 = -sp * dx + cp * dy
    rx, ry = abs(rx), abs(ry)
    lam = (x1 * x1) / (rx * rx) + (y1 * y1) / (ry * ry)
    if lam > 1:
        s = math.sqrt(lam)
        rx, ry = rx * s, ry * s
    num = rx * rx * ry * ry - rx * rx * y1 * y1 - ry * ry * x1 * x1
    den = rx * rx * y1 * y1 + ry * ry * x1 * x1
    coef = math.sqrt(max(0.0, num / den)) if den else 0.0
    if large == sweep:
        coef = -coef
    cx1, cy1 = coef * rx * y1 / ry, -coef * ry * x1 / rx
    cx = cp * cx1 - sp * cy1 + (p0[0] + p1[0]) / 2
    cy = sp * cx1 + cp * cy1 + (p0[1] + p1[1]) / 2

    def ang(u, v):
        a = math.atan2(u[0] * v[1] - u[1] * v[0], u[0] * v[0] + u[1] * v[1])
        return a

    t1 = ang((1, 0), ((x1 - cx1) / rx, (y1 - cy1) / ry))
    dt = ang(((x1 - cx1) / rx, (y1 - cy1) / ry), ((-x1 - cx1) / rx, (-y1 - cy1) / ry))
    if not sweep and dt > 0:
        dt -= 2 * math.pi
    elif sweep and dt < 0:
        dt += 2 * math.pi
    n = max(4, int(abs(dt) * max(rx, ry) / max(tol, 1e-3) ** 0.5 / 4) + 4)
    pts = []
    for k in range(1, n + 1):
        t = t1 + dt * k / n
        px, py = rx * math.cos(t), ry * math.sin(t)
        pts.append((cp * px - sp * py + cx, sp * px + cp * py + cy))
    return pts


# ======================================================================= Hershey
def load_hershey_jhf(path, first_char: int = 32, cap_rows: tuple[int, int] = (-12, 9)) -> GlyphSet:
    """Hershey ``.jhf``: glyphs in ASCII order from ``first_char``; ' R' = pen up."""
    lines = Path(path).read_text(encoding="latin-1").splitlines()
    records = []
    i = 0
    while i < len(lines):
        rec = lines[i]
        i += 1
        if len(rec) < 8 or not rec[5:8].strip().isdigit():
            continue
        n = int(rec[5:8])
        while len(rec) < 8 + 2 * n and i < len(lines):  # records wrap at 72 columns
            rec += lines[i]
            i += 1
        records.append(rec)
    top, base = cap_rows
    k = (BASELINE - CAP_TOP) / float(base - top)
    gs = GlyphSet(f"hershey:{Path(path).stem}")
    for idx, rec in enumerate(records):
        n = int(rec[5:8])
        data = rec[8:8 + 2 * n]
        left, right = ord(data[0]) - ord("R"), ord(data[1]) - ord("R")
        strokes, cur = [], []
        for j in range(2, len(data) - 1, 2):
            pair = data[j:j + 2]
            if pair == " R":
                if len(cur) >= 2:
                    strokes.append(cur)
                cur = []
                continue
            hx, hy = ord(pair[0]) - ord("R"), ord(pair[1]) - ord("R")
            cur.append(((hx - left) * k, BASELINE + (hy - base) * k))
        if len(cur) >= 2:
            strokes.append(cur)
        ch = chr(first_char + idx)
        gs.add(Glyph(ch, (right - left) * k, strokes, script=script_of(ch), source=gs.name))
    return gs


# ======================================================================= SVG fonts
def load_svg_font(path) -> GlyphSet:
    tree = ET.parse(path)
    root = tree.getroot()
    ns = {"svg": "http://www.w3.org/2000/svg"}
    font = root.find(".//svg:font", ns)
    if font is None:
        font = root.find(".//font")
    if font is None:
        raise ValueError(f"{path}: no <font> element")
    face = font.find("svg:font-face", ns)
    if face is None:
        face = font.find("font-face")
    upm = float(face.get("units-per-em", 1000)) if face is not None else 1000.0
    ascent = float(face.get("ascent", 0.8 * upm)) if face is not None else 0.8 * upm
    cap = float(face.get("cap-height", 0.7 * upm)) if face is not None else 0.7 * upm
    default_adv = float(font.get("horiz-adv-x", upm / 2))
    k = (BASELINE - CAP_TOP) / cap if cap else 1000.0 / upm
    gs = GlyphSet(f"svgfont:{Path(path).stem}")
    for el in list(font.findall("svg:glyph", ns)) + list(font.findall("glyph")):
        uni = el.get("unicode")
        if not uni or len(uni) != 1:
            continue
        adv = float(el.get("horiz-adv-x", default_adv)) * k
        polys = parse_svg_path(el.get("d", ""))
        strokes = [[(x * k, BASELINE - y * k) for x, y in s] for s in polys]  # font space is y-up
        gs.add(Glyph(uni, adv, strokes, script=script_of(uni), source=gs.name))
    del ascent
    return gs


# ======================================================================= .gfont
class UnsupportedEncryptedGFontError(ValueError):
    """A .gfont whose container header is encrypted (KDraw v5-v9) or whose
    glyph area is not a plain ZIP.  sciscribe never tries to decrypt these."""


GFONT_MAGIC = b"enjoy"
GFONT_PLAIN_VERSION = 3
# Scale of the binary format: rendered size is proportional to data range / X
# (the header's u16 "scale reference").  The reverse-engineering notes in
# ZLF0621/kdraw-gfont-tools fit makemeahanzi medians to gfont data at X = 650 as
# gx = 0.4715 (hx - 512), gy = -0.4587 (hy - 512) - 213.5 (y down, character
# centre y ~ -160); in sciscribe units that is ~1.764 units per gfont unit.
GFONT_X_REF = 650.0
GFONT_K_REF = 1.764
GFONT_CENTRE_Y = -160.0
_BOX_C = 500.0  # centre of the 1000-unit glyph box (CJK box 80..920)
GFONT_MAX_ENTRY_BYTES = 4 * 1024 * 1024  # one glyph record; real ones are a few KB


def load_gfont(path) -> GlyphSet:
    """Load a ``.gfont``: the binary KDraw container, or the legacy JSON schema
    (chosen by content - a JSON file starts with ``{``)."""
    data = Path(path).read_bytes()
    if data.lstrip(b"\xef\xbb\xbf \t\r\n")[:1] == b"{":
        return load_gfont_json(path, data)
    return load_gfont_binary(path, data)


def gfont_header(data: bytes) -> dict:
    """Parse the plain container header; returns its fields and ``zip_offset``.

    Layout (big endian), as documented by the KDraw reverse-engineering notes::

        [u32 version (3 = plain) | u32 ?]          8-byte file header (optional here)
        "enjoy" | u32 n | n x (u16 len, utf-8)     name / author / description / ""
        u16 X (scale reference) | u16 0 | u16 glyph count | u16 0
        u32 previews | previews x (u16 cp, u32 M, M x f32, u32 N, N x u8)
        ZIP archive (one entry per character, see :func:`decode_gfont_entry`)

    Anything else (the TEA-encrypted v5-v9 headers in particular) raises
    :class:`UnsupportedEncryptedGFontError`."""
    pos, version = 0, None
    if data[:5] != GFONT_MAGIC:
        if len(data) >= 13 and data[8:13] == GFONT_MAGIC:
            version = struct.unpack_from(">I", data, 0)[0]
            pos = 8
        else:
            ver = struct.unpack_from(">I", data, 0)[0] if len(data) >= 4 else None
            raise UnsupportedEncryptedGFontError(
                f"encrypted or unknown .gfont header (version field {ver}); only plain 'enjoy' fonts are "
                "supported - export the font unencrypted, or convert it to .tfont / .slfont")
    try:
        pos += 5
        (n,) = struct.unpack_from(">I", data, pos)
        pos += 4
        if n > 64:
            raise ValueError(f"implausible .gfont header string count {n}")
        strings = []
        for _ in range(n):
            (ln,) = struct.unpack_from(">H", data, pos)
            strings.append(data[pos + 2:pos + 2 + ln].decode("utf-8", "replace"))
            pos += 2 + ln
        x_ref, _z0, count, _z1 = struct.unpack_from(">HHHH", data, pos)
        pos += 8
        (npre,) = struct.unpack_from(">I", data, pos)
        pos += 4
        for _ in range(npre):
            (m,) = struct.unpack_from(">I", data, pos + 2)
            pos += 6 + 4 * m
            (k,) = struct.unpack_from(">I", data, pos)
            pos += 4 + k
    except struct.error as exc:
        raise ValueError(f"truncated .gfont header: {exc}") from None
    zip_at = pos if data[pos:pos + 4] == b"PK\x03\x04" else data.find(b"PK\x03\x04", pos)
    if zip_at < 0:
        raise UnsupportedEncryptedGFontError("no plain ZIP glyph area after the .gfont header")
    names = (strings + ["", "", ""])[:3]
    return {"version": version, "name": names[0], "author": names[1], "description": names[2],
            "x_ref": x_ref or GFONT_X_REF, "count": count, "previews": npre, "zip_offset": zip_at}


def _gfont_entry_char(name: str) -> str | None:
    try:
        if "_" in name:  # non-BMP: Java-style "high_low" surrogate code units
            hi, lo = (int(v) for v in name.split("_", 1))
            return chr(0x10000 + ((hi - 0xD800) << 10) + (lo - 0xDC00))
        return chr(int(name))
    except (ValueError, OverflowError):
        return None


def decode_gfont_entry(raw: bytes) -> tuple[int, list[list[tuple[float, float]]]]:
    """One ZIP entry: u16 cp | u16 0 | u16 C | C x f32 (x, y alternating, y down) | u32 N | N x u8 flags
    (0x00 = lift the pen and start a new stroke at this point, 0x01 = draw to this point)."""
    try:
        cp, _zero, c = struct.unpack_from(">HHH", raw, 0)
        vals = struct.unpack_from(f">{c}f", raw, 6)
        (n,) = struct.unpack_from(">I", raw, 6 + 4 * c)
    except struct.error as exc:
        raise ValueError(f"truncated .gfont glyph record: {exc}") from None
    flags = raw[10 + 4 * c:10 + 4 * c + n]
    if c % 2 or n != c // 2 or len(flags) != n:
        raise ValueError(f"inconsistent .gfont glyph record: {c} floats, {n} flags")
    strokes: list[list[tuple[float, float]]] = []
    for i, f in enumerate(flags):
        pt = (float(vals[2 * i]), float(vals[2 * i + 1]))
        if f == 0 or not strokes:
            strokes.append([pt])
        else:
            strokes[-1].append(pt)
    return cp, strokes


def load_gfont_binary(path, data: bytes | None = None) -> GlyphSet:
    """Real (unencrypted) KDraw ``.gfont``; glyphs decode lazily from the ZIP.

    Coordinates are normalised with the header's X so that a font calibrated
    for KDraw renders at the size of sciscribe's own CJK set: the gfont
    character centre (0, -160) goes to the centre of the 1000-unit box.  Latin,
    digits and symbols get a proportional advance (ink width + 2 x 60 units)."""
    data = Path(path).read_bytes() if data is None else data
    hdr = gfont_header(data)
    try:
        zf = zipfile.ZipFile(io.BytesIO(data[hdr["zip_offset"]:]))
    except zipfile.BadZipFile as exc:
        raise UnsupportedEncryptedGFontError(f"glyph area is not a readable ZIP: {exc}") from None
    entries = {}
    for info in zf.infolist():
        ch = _gfont_entry_char(Path(info.filename).name)
        if ch is not None:
            entries[ch] = info
    k = GFONT_K_REF * GFONT_X_REF / float(hdr["x_ref"])
    name = hdr["name"] or Path(path).stem

    def loader(ch: str):
        info = entries.get(ch)
        if info is None or info.file_size > GFONT_MAX_ENTRY_BYTES:  # FONT-030: no zip bombs from uploads
            return None
        _cp, raw_strokes = decode_gfont_entry(zf.read(info))
        strokes = [[(_BOX_C + x * k, _BOX_C + (y - GFONT_CENTRE_Y) * k) for x, y in s] for s in raw_strokes]
        strokes = [s for s in strokes if len(s) >= 2]
        scr = script_of(ch)
        adv = 1000.0
        if strokes and scr not in ("cjk", "cjk_punct"):
            xs = [x for s in strokes for x, _ in s]
            shift = 60.0 - min(xs)
            strokes = [[(x + shift, y) for x, y in s] for s in strokes]
            adv = max(xs) - min(xs) + 120.0
        return Glyph(ch, adv, strokes, script=scr, source=f"gfont:{name}")

    gs = GlyphSet(f"gfont:{name}", loader=loader)
    gs.meta = {key: v for key, v in hdr.items() if key != "zip_offset"} | {"glyphs": len(entries)}
    gs.available = sorted(entries)
    return gs


def save_gfont_binary(glyph_set: GlyphSet, path, name: str = "sciscribe", chars=None, x_ref: int = 650,
                      author: str = "sciscribe", description: str = "") -> int:
    """Write a plain (unencrypted, version 3) KDraw ``.gfont``: the inverse of
    :func:`load_gfont_binary`.  Returns the number of glyphs written."""
    k = GFONT_K_REF * GFONT_X_REF / float(x_ref)
    chars = list(chars) if chars is not None else glyph_set.chars()
    buf = io.BytesIO()
    count = 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for ch in chars:
            g = glyph_set.get(ch)
            if g is None or not g.strokes:
                continue
            vals: list[float] = []
            flags = bytearray()
            for s in g.strokes:
                for i, (x, y) in enumerate(s):
                    vals += [(x - _BOX_C) / k, (y - _BOX_C) / k + GFONT_CENTRE_Y]
                    flags.append(0 if i == 0 else 1)
            cp = ord(ch)
            rec = struct.pack(">HHH", cp if cp <= 0xFFFF else 0, 0, len(vals)) + struct.pack(f">{len(vals)}f", *vals)
            rec += struct.pack(">I", len(flags)) + bytes(flags)
            if cp > 0xFFFF:
                fname = f"{0xD800 + ((cp - 0x10000) >> 10)}_{0xDC00 + ((cp - 0x10000) & 0x3FF)}"
            else:
                fname = str(cp)
            zf.writestr(fname, rec)
            count += 1
    head = struct.pack(">II", GFONT_PLAIN_VERSION, 0x30) + GFONT_MAGIC + struct.pack(">I", 4)
    for text in (name, author, description, ""):
        b = text.encode("utf-8")
        head += struct.pack(">H", len(b)) + b
    head += struct.pack(">HHHH", int(x_ref), 0, min(count, 0xFFFF), 0) + struct.pack(">I", 0)
    Path(path).write_bytes(head + buf.getvalue())
    return count


# ======================================================================= .tfont
TFONT_MAGIC = b"TFONT\x01"


def load_tfont(path) -> GlyphSet:
    """Open indexed trajectory font (big endian)::

        "TFONT\\x01" | u16 units_per_em | u8 flags (bit0: y down) | u16 len, name utf-8
        u32 count | count x (u32 codepoint, u32 absolute offset, u32 length)   sorted by codepoint
        glyph: i16 advance | u16 strokes | per stroke: u16 n, n x (i16 x, i16 y)

    Glyphs decode on demand.  y-down fonts are taken with the origin at the
    top-left of the em square, y-up fonts with the origin on the baseline."""
    data = Path(path).read_bytes()
    if data[:5] != TFONT_MAGIC[:5]:
        raise ValueError(f"{path}: not a .tfont file")
    try:
        upm, flags, nlen = struct.unpack_from(">HBH", data, 6)
        name = data[11:11 + nlen].decode("utf-8", "replace") or Path(path).stem
        (count,) = struct.unpack_from(">I", data, 11 + nlen)
        index = {}
        base = 15 + nlen
        for i in range(count):
            cp, off, ln = struct.unpack_from(">III", data, base + 12 * i)
            index[chr(cp)] = (off, ln)
    except (struct.error, ValueError) as exc:
        raise ValueError(f"{path}: corrupt .tfont header: {exc}") from None
    k = 1000.0 / float(upm or 1000)
    y_down = bool(flags & 1)

    def loader(ch: str):
        ent = index.get(ch)
        if ent is None:
            return None
        off, _ln = ent
        adv, ns = struct.unpack_from(">hH", data, off)
        p = off + 4
        strokes = []
        for _ in range(ns):
            (npt,) = struct.unpack_from(">H", data, p)
            pts = struct.unpack_from(f">{2 * npt}h", data, p + 2)
            p += 2 + 4 * npt
            if y_down:
                strokes.append([(pts[i] * k, pts[i + 1] * k) for i in range(0, len(pts), 2)])
            else:
                strokes.append([(pts[i] * k, BASELINE - pts[i + 1] * k) for i in range(0, len(pts), 2)])
        strokes = [s for s in strokes if len(s) >= 2]
        advance = adv * k if adv > 0 else 1000.0
        return Glyph(ch, advance, strokes, script=script_of(ch), source=f"tfont:{name}")

    gs = GlyphSet(f"tfont:{name}", loader=loader)
    gs.meta = {"name": name, "units_per_em": upm, "y_down": y_down, "glyphs": count}
    gs.available = sorted(index)
    return gs


def save_tfont(glyph_set: GlyphSet, path, name: str = "sciscribe", chars=None) -> int:
    """Write ``.tfont`` (1000 units per em, y down, sciscribe's grid as is)."""
    chars = sorted(set(chars if chars is not None else glyph_set.chars()), key=ord)
    blocks = []
    for ch in chars:
        g = glyph_set.get(ch)
        if g is None:
            continue
        b = bytearray(struct.pack(">hH", int(round(g.advance)), len(g.strokes)))
        for s in g.strokes:
            b += struct.pack(">H", len(s))
            for x, y in s:
                b += struct.pack(">hh", max(-32768, min(32767, int(round(x)))), max(-32768, min(32767, int(round(y)))))
        blocks.append((ord(ch), bytes(b)))
    nb = name.encode("utf-8")
    head = TFONT_MAGIC + struct.pack(">HBH", 1000, 1, len(nb)) + nb + struct.pack(">I", len(blocks))
    off = len(head) + 12 * len(blocks)
    index = bytearray()
    for cp, b in blocks:
        index += struct.pack(">III", cp, off, len(b))
        off += len(b)
    Path(path).write_bytes(head + bytes(index) + b"".join(b for _, b in blocks))
    return len(blocks)


# ----------------------------------------------------------------- legacy JSON
def load_gfont_json(path, data: bytes | None = None) -> GlyphSet:
    """sciscribe's legacy JSON single-line font.  Accepted schema (lenient)::

        {"format": "gfont", "name": "...", "upm": 1000, "y_up": false,
         "baseline": 820,                       # y of the baseline in font units
         "cap_height": 650,                     # optional, used for scaling
         "glyphs": {"A": {"adv": 560, "strokes": [[[x, y], ...], ...]}, ...}}

    ``strokes`` may also be flat lists ``[x0, y0, x1, y1, ...]``.
    """
    data = json.loads((Path(path).read_bytes() if data is None else data).decode("utf-8-sig"))
    if data.get("format", "gfont") not in ("gfont", "sciscribe-gfont"):
        raise ValueError(f"{path}: not a gfont file")
    upm = float(data.get("upm", 1000))
    y_up = bool(data.get("y_up", False))
    base = float(data.get("baseline", 0 if y_up else 0.82 * upm))
    cap = data.get("cap_height")
    k = (BASELINE - CAP_TOP) / float(cap) if cap else 1000.0 / upm
    gs = GlyphSet(f"gfont:{data.get('name', Path(path).stem)}")
    for ch, g in data.get("glyphs", {}).items():
        strokes = []
        for s in g.get("strokes", []):
            pts = s if (s and isinstance(s[0], (list, tuple))) else [(s[i], s[i + 1]) for i in range(0, len(s) - 1, 2)]
            if y_up:
                strokes.append([(float(x) * k, BASELINE - (float(y) - base) * k) for x, y in pts])
            else:
                strokes.append([(float(x) * k, BASELINE + (float(y) - base) * k) for x, y in pts])
        gs.add(Glyph(ch, float(g.get("adv", upm / 2)) * k, [s for s in strokes if len(s) >= 2],
                     script=script_of(ch), source=gs.name))
    return gs


def save_gfont(glyph_set: GlyphSet, path, name: str = "sciscribe") -> None:
    data = {"format": "gfont", "name": name, "upm": 1000, "y_up": False, "baseline": BASELINE,
            "cap_height": BASELINE - CAP_TOP,
            "glyphs": {ch: {"adv": round(glyph_set.get(ch).advance, 2),
                            "strokes": [[[round(x, 1), round(y, 1)] for x, y in s] for s in glyph_set.get(ch).strokes]}
                       for ch in glyph_set.chars()}}
    Path(path).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


# ======================================================================= outlines
def outline_font_set(path, index: int = 0) -> GlyphSet:
    """Lazily converted outline font (TTF/OTF/TTC) -> centre-line glyphs on demand."""
    from .centerline import outline_to_centerlines
    from .opentype import OpenTypeFont

    font = OpenTypeFont(path, index)

    def loader(ch: str):
        gid = font.glyph_id(ch)
        if gid is None:
            return None
        strokes, _ = outline_to_centerlines(font.contours(gid), font.upm, font.ascender)
        return Glyph(ch, 1000.0, strokes, script=script_of(ch), source=f"centerline:{font.name}")

    gs = GlyphSet(f"centerline:{font.name}", loader=loader)
    gs.available = sorted(chr(cp) for cp in font._cmap if 0 < cp <= 0x10FFFF)  # FONT-030: coverage listing
    return gs


def load_external_font(path) -> GlyphSet:
    p = Path(path)
    ext = p.suffix.lower()
    if ext == ".jhf":
        return load_hershey_jhf(p)
    if ext == ".svg":
        return load_svg_font(p)
    if ext == ".gfont":
        return load_gfont(p)
    if ext == ".tfont":
        return load_tfont(p)
    if ext == ".slfont":
        from .cjk import SlFont

        return SlFont(p).glyph_set()
    if ext == ".json":
        from .cjk import load_cjk_json

        return load_cjk_json(p)
    if ext in (".ttf", ".otf", ".ttc"):
        return outline_font_set(p)
    if (p.name.startswith("graphics") and ext == ".txt") or p.name.endswith(".jsonl.gz"):
        from .cjk import MakeMeAHanziLoader

        return MakeMeAHanziLoader(p).glyph_set()
    raise ValueError(f"unsupported font file {p.name!r}")
