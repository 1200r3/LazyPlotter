"""Minimal, dependency-free OpenType reader: TTC/TTF/OTF, ``cmap`` (formats 4/12),
TrueType ``glyf`` outlines and CFF (incl. CID-keyed) Type 2 charstrings.

Only what the centre-line converter needs: Unicode -> glyph id -> closed
outline contours (flattened, font units, y up).
"""
from __future__ import annotations

import os
import struct
from pathlib import Path

from ..geometry import flatten_cubic, flatten_quad

Contour = list[tuple[float, float]]


def _u16(d, o):
    return struct.unpack_from(">H", d, o)[0]


def _s16(d, o):
    return struct.unpack_from(">h", d, o)[0]


def _u32(d, o):
    return struct.unpack_from(">I", d, o)[0]


class FontError(ValueError):
    pass


# ======================================================================== CFF
def _read_offset(d, o, size):
    v = 0
    for i in range(size):
        v = (v << 8) | d[o + i]
    return v


def _cff_index(d, pos):
    count = _u16(d, pos)
    if count == 0:
        return [], pos + 2
    osz = d[pos + 2]
    offs = [_read_offset(d, pos + 3 + i * osz, osz) for i in range(count + 1)]
    base = pos + 3 + (count + 1) * osz - 1
    return [(base + offs[i], base + offs[i + 1]) for i in range(count)], base + offs[-1]


def _cff_dict(d, start, end):
    out, ops, i = {}, [], start
    while i < end:
        b = d[i]
        if b <= 21:
            op = b
            i += 1
            if b == 12:
                op = 1200 + d[i]
                i += 1
            out[op] = ops
            ops = []
        elif b == 28:
            ops.append(_s16(d, i + 1))
            i += 3
        elif b == 29:
            ops.append(struct.unpack_from(">i", d, i + 1)[0])
            i += 5
        elif b == 30:
            s = ""
            i += 1
            done = False
            while not done:
                byte = d[i]
                i += 1
                for nib in (byte >> 4, byte & 15):
                    if nib == 0xF:
                        done = True
                        break
                    s += "0123456789.EE?-"[nib] if nib != 0xC else "E-"
            try:
                ops.append(float(s))
            except ValueError:
                ops.append(0.0)
        elif 32 <= b <= 246:
            ops.append(b - 139)
            i += 1
        elif 247 <= b <= 250:
            ops.append((b - 247) * 256 + d[i + 1] + 108)
            i += 2
        elif 251 <= b <= 254:
            ops.append(-(b - 251) * 256 - d[i + 1] - 108)
            i += 2
        else:
            i += 1
    return out


def _bias(n):
    return 107 if n < 1240 else (1131 if n < 33900 else 32768)


class CFF:
    def __init__(self, d: bytes, off: int):
        self.d = d
        hdr_size = d[off + 2]
        names, pos = _cff_index(d, off + hdr_size)
        tops, pos = _cff_index(d, pos)
        _strings, pos = _cff_index(d, pos)
        self.gsubrs, _ = _cff_index(d, pos)
        top = _cff_dict(d, *tops[0])
        self.charstrings, _ = _cff_index(d, off + top[17][0])
        self.fd_lsubrs: list = []
        self.fdselect = None
        if 1236 in top:  # CID-keyed: FDArray + FDSelect
            fds, _ = _cff_index(d, off + top[1236][0])
            for s, e in fds:
                fd = _cff_dict(d, s, e)
                self.fd_lsubrs.append(self._private_subrs(off, fd))
            self.fdselect = self._read_fdselect(off + top[1237][0], len(self.charstrings))
        else:
            self.fd_lsubrs.append(self._private_subrs(off, top))

    def _private_subrs(self, off, dct):
        if 18 not in dct:
            return []
        size, poff = dct[18]
        priv = _cff_dict(self.d, off + poff, off + poff + size)
        if 19 in priv:
            subrs, _ = _cff_index(self.d, off + poff + priv[19][0])
            return subrs
        return []

    def _read_fdselect(self, pos, n):
        fmt = self.d[pos]
        if fmt == 0:
            return list(self.d[pos + 1:pos + 1 + n])
        if fmt == 3:
            nr = _u16(self.d, pos + 1)
            sel = [0] * n
            for k in range(nr):
                first = _u16(self.d, pos + 3 + 3 * k)
                fd = self.d[pos + 5 + 3 * k]
                nxt = _u16(self.d, pos + 3 + 3 * (k + 1))
                for g in range(first, min(nxt, n)):
                    sel[g] = fd
            return sel
        raise FontError(f"unsupported FDSelect format {fmt}")

    def contours(self, gid: int, tol: float = 3.0) -> list[Contour]:
        lsubrs = self.fd_lsubrs[self.fdselect[gid] if self.fdselect else 0]
        cs = _T2(self.d, self.gsubrs, lsubrs, tol)
        s, e = self.charstrings[gid]
        cs.run(s, e)
        cs.close()
        return [c for c in cs.contours if len(c) >= 3]


class _T2:
    """Type 2 charstring interpreter (outline only; hints are skipped)."""

    def __init__(self, d, gsubrs, lsubrs, tol):
        self.d, self.gsubrs, self.lsubrs, self.tol = d, gsubrs, lsubrs, tol
        self.stack: list[float] = []
        self.x = self.y = 0.0
        self.nstems = 0
        self.width_done = False
        self.contours: list[Contour] = []
        self.cur: Contour | None = None
        self.depth = 0
        self.ended = False

    def close(self):
        if self.cur and len(self.cur) > 1:
            self.contours.append(self.cur)
        self.cur = None

    def move(self, dx, dy):
        self.close()
        self.x += dx
        self.y += dy
        self.cur = [(self.x, self.y)]

    def line(self, dx, dy):
        self.x += dx
        self.y += dy
        if self.cur is None:
            self.cur = [(self.x - dx, self.y - dy)]
        self.cur.append((self.x, self.y))

    def curve(self, a, b, c, d, e, f):
        p0 = (self.x, self.y)
        p1 = (p0[0] + a, p0[1] + b)
        p2 = (p1[0] + c, p1[1] + d)
        p3 = (p2[0] + e, p2[1] + f)
        if self.cur is None:
            self.cur = [p0]
        self.cur.extend(flatten_cubic(p0, p1, p2, p3, self.tol))
        self.x, self.y = p3

    def _width(self, expected_even: bool):
        if not self.width_done:
            if (len(self.stack) % 2 == 1) == expected_even:
                self.stack.pop(0)
            self.width_done = True

    def run(self, start, end):
        d = self.d
        i = start
        self.depth += 1
        if self.depth > 12:
            raise FontError("subroutine nesting too deep")
        st = self.stack
        while i < end:
            b = d[i]
            if b >= 32 or b == 28:
                if b == 28:
                    st.append(_s16(d, i + 1))
                    i += 3
                elif b <= 246:
                    st.append(b - 139)
                    i += 1
                elif b <= 250:
                    st.append((b - 247) * 256 + d[i + 1] + 108)
                    i += 2
                elif b <= 254:
                    st.append(-(b - 251) * 256 - d[i + 1] - 108)
                    i += 2
                else:
                    st.append(struct.unpack_from(">i", d, i + 1)[0] / 65536.0)
                    i += 5
                continue
            i += 1
            if b in (1, 3, 18, 23):  # stem hints
                self._width(True)
                self.nstems += len(st) // 2
                st.clear()
            elif b in (19, 20):  # hintmask / cntrmask
                self._width(True)
                self.nstems += len(st) // 2
                st.clear()
                i += (self.nstems + 7) // 8
            elif b == 21:
                if not self.width_done:
                    if len(st) > 2:
                        st.pop(0)
                    self.width_done = True
                self.move(st[0], st[1])
                st.clear()
            elif b == 22:
                if not self.width_done:
                    if len(st) > 1:
                        st.pop(0)
                    self.width_done = True
                self.move(st[0], 0)
                st.clear()
            elif b == 4:
                if not self.width_done:
                    if len(st) > 1:
                        st.pop(0)
                    self.width_done = True
                self.move(0, st[0])
                st.clear()
            elif b == 5:
                for k in range(0, len(st) - 1, 2):
                    self.line(st[k], st[k + 1])
                st.clear()
            elif b in (6, 7):
                horiz = b == 6
                for v in st:
                    self.line(v, 0) if horiz else self.line(0, v)
                    horiz = not horiz
                st.clear()
            elif b == 8:
                for k in range(0, len(st) - 5, 6):
                    self.curve(*st[k:k + 6])
                st.clear()
            elif b == 24:  # rcurveline
                k = 0
                while len(st) - k >= 8:
                    self.curve(*st[k:k + 6])
                    k += 6
                self.line(st[k], st[k + 1])
                st.clear()
            elif b == 25:  # rlinecurve
                k = 0
                while len(st) - k >= 8:
                    self.line(st[k], st[k + 1])
                    k += 2
                self.curve(*st[k:k + 6])
                st.clear()
            elif b == 26:  # vvcurveto
                k = 0
                dx1 = 0.0
                if len(st) % 4 == 1:
                    dx1 = st[0]
                    k = 1
                while k + 3 < len(st):
                    self.curve(dx1, st[k], st[k + 1], st[k + 2], 0, st[k + 3])
                    dx1 = 0.0
                    k += 4
                st.clear()
            elif b == 27:  # hhcurveto
                k = 0
                dy1 = 0.0
                if len(st) % 4 == 1:
                    dy1 = st[0]
                    k = 1
                while k + 3 < len(st):
                    self.curve(st[k], dy1, st[k + 1], st[k + 2], st[k + 3], 0)
                    dy1 = 0.0
                    k += 4
                st.clear()
            elif b in (30, 31):  # vhcurveto / hvcurveto
                vert = b == 30
                k = 0
                n = len(st)
                while n - k >= 4:
                    last = (n - k) == 5
                    if vert:
                        self.curve(0, st[k], st[k + 1], st[k + 2], st[k + 3], st[k + 4] if last else 0)
                    else:
                        self.curve(st[k], 0, st[k + 1], st[k + 2], st[k + 4] if last else 0, st[k + 3])
                    k += 5 if last else 4
                    vert = not vert
                st.clear()
            elif b == 10 or b == 29:  # callsubr / callgsubr
                subrs = self.lsubrs if b == 10 else self.gsubrs
                idx = int(st.pop()) + _bias(len(subrs))
                s, e = subrs[idx]
                self.run(s, e)
                if self.ended:
                    break
            elif b == 11:  # return
                break
            elif b == 14:  # endchar
                if not self.width_done:
                    if len(st) in (1, 5):
                        st.pop(0)
                    self.width_done = True
                st.clear()
                self.close()
                self.ended = True
                break
            elif b == 12:
                b2 = d[i]
                i += 1
                if b2 == 35:  # flex
                    self.curve(*st[0:6])
                    self.curve(*st[6:12])
                elif b2 == 34:  # hflex
                    dx1, dx2, dy2, dx3, dx4, dx5, dx6 = st[:7]
                    self.curve(dx1, 0, dx2, dy2, dx3, 0)
                    self.curve(dx4, 0, dx5, -dy2, dx6, 0)
                elif b2 == 36:  # hflex1
                    dx1, dy1, dx2, dy2, dx3, dx4, dx5, dy5, dx6 = st[:9]
                    self.curve(dx1, dy1, dx2, dy2, dx3, 0)
                    self.curve(dx4, 0, dx5, dy5, dx6, -(dy1 + dy2 + dy5))
                elif b2 == 37:  # flex1
                    a = st[:11]
                    dx = a[0] + a[2] + a[4] + a[6] + a[8]
                    dy = a[1] + a[3] + a[5] + a[7] + a[9]
                    self.curve(a[0], a[1], a[2], a[3], a[4], a[5])
                    if abs(dx) > abs(dy):
                        self.curve(a[6], a[7], a[8], a[9], a[10], -dy)
                    else:
                        self.curve(a[6], a[7], a[8], a[9], -dx, a[10])
                st.clear()
            else:
                st.clear()
        self.depth -= 1


# ===================================================================== sfnt
class OpenTypeFont:
    def __init__(self, path, index: int = 0):
        self.path = Path(path)
        d = self.path.read_bytes()
        self.d = d
        base = 0
        if d[:4] == b"ttcf":
            n = _u32(d, 8)
            if index >= n:
                raise FontError(f"font index {index} out of range (collection has {n})")
            base = _u32(d, 12 + 4 * index)
        ntab = _u16(d, base + 4)
        self.tables = {}
        for k in range(ntab):
            rec = base + 12 + 16 * k
            tag = d[rec:rec + 4].decode("latin-1")
            self.tables[tag] = (_u32(d, rec + 8), _u32(d, rec + 12))
        if "head" not in self.tables or "cmap" not in self.tables:
            raise FontError("missing head/cmap table")
        h = self.tables["head"][0]
        self.upm = _u16(d, h + 18)
        self.loc_format = _s16(d, h + 50)
        self.num_glyphs = _u16(d, self.tables["maxp"][0] + 4) if "maxp" in self.tables else 0
        self._cmap = self._parse_cmap()
        self.cff = CFF(d, self.tables["CFF "][0]) if "CFF " in self.tables else None
        if self.cff is None and "glyf" not in self.tables:
            raise FontError("font has neither glyf nor CFF outlines")
        self.ascender, self.descender = 0.88 * self.upm, -0.12 * self.upm
        if "OS/2" in self.tables:
            o2 = self.tables["OS/2"][0]
            ta, td = _s16(d, o2 + 68), _s16(d, o2 + 70)
            if ta > 0 and td <= 0 and abs((ta - td) - self.upm) <= 0.02 * self.upm:
                self.ascender, self.descender = ta, td
        self.name = self.path.name

    # ------------------------------------------------------------------ cmap
    def _parse_cmap(self) -> dict[int, int]:
        d = self.d
        c = self.tables["cmap"][0]
        n = _u16(d, c + 2)
        best = None
        for k in range(n):
            pid, eid, off = _u16(d, c + 4 + 8 * k), _u16(d, c + 6 + 8 * k), _u32(d, c + 8 + 8 * k)
            fmt = _u16(d, c + off)
            score = {(3, 10, 12): 4, (0, 4, 12): 3, (0, 6, 12): 3, (3, 1, 4): 2, (0, 3, 4): 1}.get((pid, eid, fmt), 0)
            if fmt in (4, 12) and (best is None or score > best[0]):
                best = (score, c + off, fmt)
        if best is None:
            raise FontError("no usable cmap subtable")
        _, p, fmt = best
        out: dict[int, int] = {}
        if fmt == 12:
            ng = _u32(d, p + 12)
            for g in range(ng):
                s, e, sg = struct.unpack_from(">III", d, p + 16 + 12 * g)
                for cp in range(s, e + 1):
                    out[cp] = sg + cp - s
        else:
            segx2 = _u16(d, p + 6)
            seg = segx2 // 2
            ends = p + 14
            starts = ends + segx2 + 2
            deltas = starts + segx2
            ranges = deltas + segx2
            for k in range(seg):
                e, s = _u16(d, ends + 2 * k), _u16(d, starts + 2 * k)
                delta, ro = _s16(d, deltas + 2 * k), _u16(d, ranges + 2 * k)
                for cp in range(s, e + 1):
                    if cp == 0xFFFF:
                        continue
                    if ro == 0:
                        gid = (cp + delta) & 0xFFFF
                    else:
                        gid = _u16(d, ranges + 2 * k + ro + 2 * (cp - s))
                        if gid:
                            gid = (gid + delta) & 0xFFFF
                    if gid:
                        out[cp] = gid
        return out

    def glyph_id(self, ch: str) -> int | None:
        return self._cmap.get(ord(ch))

    def has(self, ch: str) -> bool:
        return ord(ch) in self._cmap

    # ---------------------------------------------------------------- glyphs
    def contours(self, gid: int, tol: float = 3.0) -> list[Contour]:
        if self.cff is not None:
            return self.cff.contours(gid, tol)
        return self._glyf_contours(gid, tol, 0)

    def _glyf_contours(self, gid: int, tol: float, depth: int) -> list[Contour]:
        d = self.d
        loca = self.tables["loca"][0]
        glyf = self.tables["glyf"][0]
        if self.loc_format == 0:
            a, b = _u16(d, loca + 2 * gid) * 2, _u16(d, loca + 2 * gid + 2) * 2
        else:
            a, b = _u32(d, loca + 4 * gid), _u32(d, loca + 4 * gid + 4)
        if a == b:
            return []
        p = glyf + a
        nc = _s16(d, p)
        if nc < 0:
            return self._composite(p + 10, tol, depth)
        ends = [_u16(d, p + 10 + 2 * k) for k in range(nc)]
        npts = ends[-1] + 1 if ends else 0
        q = p + 10 + 2 * nc
        q += 2 + _u16(d, q)
        flags = []
        while len(flags) < npts:
            f = d[q]
            q += 1
            flags.append(f)
            if f & 8:
                r = d[q]
                q += 1
                flags.extend([f] * r)
        xs, ys = [], []
        v = 0
        for f in flags:
            if f & 2:
                dv = d[q]
                q += 1
                v += dv if f & 16 else -dv
            elif not f & 16:
                v += _s16(d, q)
                q += 2
            xs.append(v)
        v = 0
        for f in flags:
            if f & 4:
                dv = d[q]
                q += 1
                v += dv if f & 32 else -dv
            elif not f & 32:
                v += _s16(d, q)
                q += 2
            ys.append(v)
        out = []
        start = 0
        for e in ends:
            pts = [((xs[k], ys[k]), bool(flags[k] & 1)) for k in range(start, e + 1)]
            start = e + 1
            out.append(_quad_contour(pts, tol))
        return [c for c in out if len(c) >= 3]

    def _composite(self, p: int, tol: float, depth: int) -> list[Contour]:
        if depth > 8:
            return []
        d = self.d
        out = []
        while True:
            flags, gi = _u16(d, p), _u16(d, p + 2)
            p += 4
            if flags & 1:
                dx, dy = _s16(d, p), _s16(d, p + 2)
                p += 4
            else:
                dx, dy = struct.unpack_from(">bb", d, p)
                p += 2
            a, b, c, e = 1.0, 0.0, 0.0, 1.0
            if flags & 8:
                a = e = _s16(d, p) / 16384
                p += 2
            elif flags & 0x40:
                a, e = _s16(d, p) / 16384, _s16(d, p + 2) / 16384
                p += 4
            elif flags & 0x80:
                a, b, c, e = (_s16(d, p + 2 * k) / 16384 for k in range(4))
                p += 8
            for cont in self._glyf_contours(gi, tol, depth + 1):
                out.append([(a * x + c * y + dx, b * x + e * y + dy) for x, y in cont])
            if not flags & 0x20:
                break
        return out


def _quad_contour(pts, tol) -> Contour:
    """TrueType quadratic on/off-curve points -> flattened polygon."""
    if not pts:
        return []
    n = len(pts)
    # start from an on-curve point (or a synthetic midpoint)
    k0 = next((k for k, (_, on) in enumerate(pts) if on), None)
    if k0 is None:
        a, b = pts[0][0], pts[1][0]
        start = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
        seq = pts + [(start, True)]
    else:
        seq = pts[k0:] + pts[:k0] + [pts[k0]]
        start = pts[k0][0]
    out = [start]
    cur = start
    ctrl = None
    for pt, on in seq[1:]:
        if on:
            if ctrl is None:
                out.append(pt)
            else:
                out.extend(flatten_quad(cur, ctrl, pt, tol))
                ctrl = None
            cur = pt
        else:
            if ctrl is not None:
                mid = ((ctrl[0] + pt[0]) / 2, (ctrl[1] + pt[1]) / 2)
                out.extend(flatten_quad(cur, ctrl, mid, tol))
                cur = mid
            ctrl = pt
    if ctrl is not None:
        out.extend(flatten_quad(cur, ctrl, start, tol))
    del n
    return out


def find_system_cjk_fonts() -> list[Path]:
    """Common locations of CJK fonts on Linux / Windows / macOS (sans first)."""
    win_fonts = Path(os.environ.get("WINDIR") or os.environ.get("SystemRoot") or "C:/Windows") / "Fonts"
    cands = [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
        # Windows: %WINDIR%\Fonts (not always on C:)
        win_fonts / "msyh.ttc", win_fonts / "simhei.ttf", win_fonts / "simsun.ttc",
        "/System/Library/Fonts/PingFang.ttc", "/System/Library/Fonts/STHeiti Light.ttc",
        "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
    ]
    return [Path(p) for p in cands if Path(p).is_file()]
