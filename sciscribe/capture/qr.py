"""Pure-Python QR Code encoder (ISO/IEC 18004:2015) for the phone-capture link (UI-020).

* byte mode (UTF-8), error correction L / M / Q / H (default M);
* versions 1-10 (up to 213 bytes at level M - plenty for an
  ``http://192.168.x.y:port/cam?token=<32 hex>`` URL);
* Reed-Solomon error correction over GF(256) (field polynomial 0x11D);
* all eight data masks scored with the four penalty rules of 7.8.3; the
  format and version information is left out of the evaluation, as 7.8
  prescribes, and the lowest score wins (ties: lowest mask number);
* BCH(15, 5) format information and BCH(18, 6) version information (v >= 7).

Outputs: a module matrix (``True`` = dark), an SVG (one white ``<rect>`` and a
single ``<path>`` for all dark modules, ``shape-rendering="crispEdges"``), a
grayscale PNG through :class:`sciscribe.raster.Canvas` and a Unicode
half-block rendering for terminals.  Standard library only.
"""
from __future__ import annotations

from dataclasses import dataclass

EC_LEVELS = ("L", "M", "Q", "H")
_EC_FORMAT = {"L": 1, "M": 0, "Q": 3, "H": 2}  # 2-bit error correction indicator in the format information
MAX_VERSION = 10

# version -> level -> (EC codewords per block, [(number of blocks, data codewords per block), ...])
# ISO/IEC 18004:2015 Table 9.
_BLOCKS: dict[int, dict[str, tuple[int, list[tuple[int, int]]]]] = {
    1: {"L": (7, [(1, 19)]), "M": (10, [(1, 16)]), "Q": (13, [(1, 13)]), "H": (17, [(1, 9)])},
    2: {"L": (10, [(1, 34)]), "M": (16, [(1, 28)]), "Q": (22, [(1, 22)]), "H": (28, [(1, 16)])},
    3: {"L": (15, [(1, 55)]), "M": (26, [(1, 44)]), "Q": (18, [(2, 17)]), "H": (22, [(2, 13)])},
    4: {"L": (20, [(1, 80)]), "M": (18, [(2, 32)]), "Q": (26, [(2, 24)]), "H": (16, [(4, 9)])},
    5: {"L": (26, [(1, 108)]), "M": (24, [(2, 43)]), "Q": (18, [(2, 15), (2, 16)]),
        "H": (22, [(2, 11), (2, 12)])},
    6: {"L": (18, [(2, 68)]), "M": (16, [(4, 27)]), "Q": (24, [(4, 19)]), "H": (28, [(4, 15)])},
    7: {"L": (20, [(2, 78)]), "M": (18, [(4, 31)]), "Q": (18, [(2, 14), (4, 15)]),
        "H": (26, [(4, 13), (1, 14)])},
    8: {"L": (24, [(2, 97)]), "M": (22, [(2, 38), (2, 39)]), "Q": (22, [(4, 18), (2, 19)]),
        "H": (26, [(4, 14), (2, 15)])},
    9: {"L": (30, [(2, 116)]), "M": (22, [(3, 36), (2, 37)]), "Q": (20, [(4, 16), (4, 17)]),
        "H": (24, [(4, 12), (4, 13)])},
    10: {"L": (18, [(2, 68), (2, 69)]), "M": (26, [(4, 43), (1, 44)]), "Q": (24, [(6, 19), (2, 20)]),
         "H": (28, [(6, 15), (2, 16)])},
}
# alignment pattern centre coordinates (Annex E)
_ALIGN = {1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34], 7: [6, 22, 38],
          8: [6, 24, 42], 9: [6, 26, 46], 10: [6, 28, 50]}

# ----------------------------------------------------------------- GF(256)
_EXP = [0] * 512
_LOG = [0] * 256
_v = 1
for _i in range(255):
    _EXP[_i] = _v
    _LOG[_v] = _i
    _v <<= 1
    if _v & 0x100:
        _v ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]
del _i, _v


def gf_mul(a: int, b: int) -> int:
    return 0 if a == 0 or b == 0 else _EXP[_LOG[a] + _LOG[b]]


def rs_generator(n: int) -> list[int]:
    """Generator polynomial prod_{i<n} (x - a^i), coefficients highest degree first (leading 1)."""
    g = [1]
    for i in range(n):
        nxt = [0] * (len(g) + 1)
        for j, c in enumerate(g):
            nxt[j] ^= c
            nxt[j + 1] ^= gf_mul(c, _EXP[i])
        g = nxt
    return g


def reed_solomon(data: list[int], n: int) -> list[int]:
    """The ``n`` error correction codewords of one block (remainder of data(x) * x^n / g(x))."""
    gen = rs_generator(n)
    rem = [0] * n
    for d in data:
        factor = d ^ rem[0]
        rem = rem[1:] + [0]
        if factor:
            for j in range(n):
                rem[j] ^= gf_mul(gen[j + 1], factor)
    return rem


# -------------------------------------------------------- capacity, bits
def raw_modules(version: int) -> int:
    """Modules available for data + EC codewords (+ remainder bits) in a symbol of this version."""
    n = (16 * version + 128) * version + 64
    if version >= 2:
        na = version // 7 + 2
        n -= (25 * na - 10) * na - 55
        if version >= 7:
            n -= 36
    return n


def data_codewords(version: int, ec: str) -> int:
    return sum(b * d for b, d in _BLOCKS[version][ec][1])


def _count_bits(version: int) -> int:
    return 8 if version <= 9 else 16  # byte-mode character count indicator


def byte_capacity(version: int, ec: str) -> int:
    return (data_codewords(version, ec) * 8 - 4 - _count_bits(version)) // 8


def choose_version(n_bytes: int, ec: str = "M", min_version: int = 1) -> int:
    for v in range(max(1, min_version), MAX_VERSION + 1):
        if n_bytes <= byte_capacity(v, ec):
            return v
    raise ValueError(f"data too long for a version 1-{MAX_VERSION} QR code at level {ec}: {n_bytes} bytes "
                     f"(max {byte_capacity(MAX_VERSION, ec)})")


def encode_data(data: bytes, version: int, ec: str) -> list[int]:
    """Byte-mode bit stream -> padded data codewords (mode, count, data, terminator, 0xEC/0x11 pads)."""
    cap = data_codewords(version, ec) * 8
    bits: list[int] = []

    def put(value: int, n: int) -> None:
        bits.extend((value >> (n - 1 - i)) & 1 for i in range(n))

    put(0b0100, 4)
    put(len(data), _count_bits(version))
    for b in data:
        put(b, 8)
    if len(bits) > cap:
        raise ValueError(f"{len(data)} bytes do not fit version {version}-{ec}")
    bits.extend([0] * min(4, cap - len(bits)))  # terminator
    bits.extend([0] * (-len(bits) % 8))
    out = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    pad = (0xEC, 0x11)
    while len(out) < cap // 8:
        out.append(pad[(len(out) - len(bits) // 8) % 2])
    return out


def split_blocks(codewords: list[int], version: int, ec: str) -> list[list[int]]:
    blocks, pos = [], 0
    for count, size in _BLOCKS[version][ec][1]:
        for _ in range(count):
            blocks.append(codewords[pos:pos + size])
            pos += size
    return blocks


def final_codewords(codewords: list[int], version: int, ec: str) -> list[int]:
    """Data blocks + their EC blocks, interleaved column by column (7.6)."""
    n_ec = _BLOCKS[version][ec][0]
    blocks = split_blocks(codewords, version, ec)
    ecc = [reed_solomon(b, n_ec) for b in blocks]
    out = []
    for i in range(max(len(b) for b in blocks)):
        out.extend(b[i] for b in blocks if i < len(b))
    for i in range(n_ec):
        out.extend(e[i] for e in ecc)
    return out


def format_bits(ec: str, mask: int) -> int:
    """15-bit format information: 2 EC bits + 3 mask bits, BCH(15,5) (0x537), XOR 0x5412."""
    data = _EC_FORMAT[ec] << 3 | mask
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    return (data << 10 | rem) ^ 0x5412


def version_bits(version: int) -> int:
    """18-bit version information: 6 version bits + BCH(18,6) remainder (0x1F25)."""
    rem = version
    for _ in range(12):
        rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
    return version << 12 | rem


# -------------------------------------------------------------- matrix
MASKS = (
    lambda i, j: (i + j) % 2 == 0,
    lambda i, j: i % 2 == 0,
    lambda i, j: j % 3 == 0,
    lambda i, j: (i + j) % 3 == 0,
    lambda i, j: (i // 2 + j // 3) % 2 == 0,
    lambda i, j: (i * j) % 2 + (i * j) % 3 == 0,
    lambda i, j: ((i * j) % 2 + (i * j) % 3) % 2 == 0,
    lambda i, j: ((i + j) % 2 + (i * j) % 3) % 2 == 0,
)  # i = row, j = column


class _Grid:
    def __init__(self, version: int):
        self.version = version
        self.size = 17 + 4 * version
        n = self.size
        self.dark = [[False] * n for _ in range(n)]
        self.func = [[False] * n for _ in range(n)]
        self.reserved: list[tuple[int, int]] = []  # (row, col) of format/version/dark-module cells

    def set(self, r: int, c: int, dark: bool) -> None:
        self.dark[r][c] = dark
        self.func[r][c] = True

    def reserve(self, r: int, c: int) -> None:
        self.set(r, c, False)
        self.reserved.append((r, c))

    def draw_function_patterns(self) -> None:
        n = self.size
        for k in range(n):  # timing patterns
            self.set(6, k, k % 2 == 0)
            self.set(k, 6, k % 2 == 0)
        for cr, cc in ((3, 3), (3, n - 4), (n - 4, 3)):  # finders + separators
            for dr in range(-4, 5):
                for dc in range(-4, 5):
                    r, c = cr + dr, cc + dc
                    if 0 <= r < n and 0 <= c < n:
                        self.set(r, c, max(abs(dr), abs(dc)) not in (2, 4))
        pos = _ALIGN[self.version]
        last = len(pos) - 1
        for a, ar in enumerate(pos):
            for b, ac in enumerate(pos):
                if (a, b) in ((0, 0), (0, last), (last, 0)):
                    continue
                for dr in range(-2, 3):
                    for dc in range(-2, 3):
                        self.set(ar + dr, ac + dc, max(abs(dr), abs(dc)) != 1)
        # format information areas (both copies) and the dark module: reserved, light while masking
        for k in range(9):
            if k != 6:
                self.reserve(8, k)
                self.reserve(k, 8)
        for k in range(8):
            self.reserve(8, n - 1 - k)
            self.reserve(n - 1 - k, 8)
        if self.version >= 7:
            for k in range(18):
                a, b = n - 11 + k % 3, k // 3
                self.reserve(a, b)
                self.reserve(b, a)

    def place(self, codewords: list[int]) -> None:
        """Zig-zag placement, two columns at a time, right to left, skipping the vertical timing column."""
        n = self.size
        total = len(codewords) * 8
        i = 0
        right = n - 1
        while right >= 1:
            if right == 6:
                right = 5
            upward = ((right + 1) & 2) == 0
            for vert in range(n):
                r = n - 1 - vert if upward else vert
                for dc in (0, 1):
                    c = right - dc
                    if not self.func[r][c]:
                        if i < total:
                            self.dark[r][c] = (codewords[i >> 3] >> (7 - (i & 7))) & 1 == 1
                            i += 1
                        else:
                            self.dark[r][c] = False  # remainder bits
            right -= 2
        if i != total:  # pragma: no cover - table error
            raise AssertionError(f"placed {i} of {total} bits")

    def masked(self, mask: int) -> list[list[bool]]:
        fn = MASKS[mask]
        n = self.size
        return [[self.dark[r][c] ^ (not self.func[r][c] and fn(r, c)) for c in range(n)] for r in range(n)]

    def draw_format_and_version(self, m: list[list[bool]], ec: str, mask: int) -> None:
        n = self.size
        bits = format_bits(ec, mask)

        def bit(k: int) -> bool:
            return (bits >> k) & 1 == 1

        # first copy, around the top-left finder (x = column, y = row)
        for k in range(6):
            m[k][8] = bit(k)
        m[7][8] = bit(6)
        m[8][8] = bit(7)
        m[8][7] = bit(8)
        for k in range(9, 15):
            m[8][14 - k] = bit(k)
        # second copy, split between the top-right and bottom-left finders
        for k in range(8):
            m[8][n - 1 - k] = bit(k)
        for k in range(8, 15):
            m[n - 15 + k][8] = bit(k)
        m[n - 8][8] = True  # the dark module
        if self.version >= 7:
            vb = version_bits(self.version)
            for k in range(18):
                d = (vb >> k) & 1 == 1
                a, b = n - 11 + k % 3, k // 3
                m[a][b] = d
                m[b][a] = d


def penalty(m: list[list[bool]]) -> int:
    """ISO/IEC 18004:2015 7.8.3 penalty score (N1 runs, N2 2x2 blocks, N3 finder-like, N4 balance)."""
    n = len(m)
    score = 0
    cols = [[m[r][c] for r in range(n)] for c in range(n)]
    pattern = (True, False, True, True, True, False, True)
    for line in list(m) + cols:
        # N1: runs of >= 5 same-coloured modules
        run = 1
        for k in range(1, n):
            if line[k] == line[k - 1]:
                run += 1
            else:
                if run >= 5:
                    score += run - 2
                run = 1
        if run >= 5:
            score += run - 2
        # N3: 1:1:3:1:1 with 4 light modules (or the quiet zone) on at least one side
        k = 0
        while k <= n - 7:
            if tuple(line[k:k + 7]) == pattern:
                before = line[max(0, k - 4):k]
                after = line[k + 7:k + 11]
                if not any(before) or not any(after):
                    score += 40
                    k += 7
                else:
                    k += 4
            else:
                k += 1
    # N2: 2x2 blocks of one colour
    for r in range(n - 1):
        a, b = m[r], m[r + 1]
        for c in range(n - 1):
            if a[c] == a[c + 1] == b[c] == b[c + 1]:
                score += 3
    # N4: dark proportion, 10 points per full 5 % away from 50 %
    percent = sum(sum(row) for row in m) / (n * n)
    score += 10 * int(abs(percent * 100 - 50) / 5)
    return score


@dataclass
class QRCode:
    version: int
    ec: str
    mask: int
    matrix: list[list[bool]]  # [row][column], True = dark

    @property
    def size(self) -> int:
        return len(self.matrix)


def qr_encode(data: str | bytes, ec: str = "M", version: int | None = None, mask: int | None = None) -> QRCode:
    """Encode ``data`` (str -> UTF-8) in byte mode; smallest version >= ``version`` that fits."""
    ec = ec.upper()
    if ec not in EC_LEVELS:
        raise ValueError(f"error correction level must be one of {EC_LEVELS}, not {ec!r}")
    if version is not None and not 1 <= version <= MAX_VERSION:
        raise ValueError(f"version must be 1..{MAX_VERSION}")
    if mask is not None and mask not in range(8):
        raise ValueError("mask must be 0..7")
    raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    v = choose_version(len(raw), ec, version or 1)
    cw = final_codewords(encode_data(raw, v, ec), v, ec)
    grid = _Grid(v)
    grid.draw_function_patterns()
    grid.place(cw)
    if mask is None:
        scores = [penalty(grid.masked(k)) for k in range(8)]  # reserved cells stay light while scoring
        mask = scores.index(min(scores))
    m = grid.masked(mask)
    grid.draw_format_and_version(m, ec, mask)
    return QRCode(v, ec, mask, m)


def qr_matrix(data: str | bytes, ec: str = "M") -> list[list[bool]]:
    return qr_encode(data, ec).matrix


def qr_svg(data: str | bytes, module: float = 4, quiet: int = 4, ec: str = "M") -> str:
    """Standalone SVG: white background + one path (horizontal runs of dark modules)."""
    m = qr_encode(data, ec).matrix
    n = len(m)
    full = n + 2 * quiet
    parts = []
    for r, row in enumerate(m):
        c = 0
        while c < n:
            if row[c]:
                start = c
                while c < n and row[c]:
                    c += 1
                parts.append(f"M{start + quiet} {r + quiet}h{c - start}v1h-{c - start}z")
            else:
                c += 1
    px = full * module
    return (f"<svg xmlns='http://www.w3.org/2000/svg' width='{px:g}' height='{px:g}' viewBox='0 0 {full} {full}' "
            f"shape-rendering='crispEdges'><rect width='{full}' height='{full}' fill='#fff'/>"
            f"<path fill='#000' d='{''.join(parts)}'/></svg>")


def qr_canvas(data: str | bytes, module: int = 4, quiet: int = 4, ec: str = "M"):
    from ..raster import Canvas

    m = qr_encode(data, ec).matrix
    n = len(m)
    module = max(1, int(module))
    W = (n + 2 * quiet) * module
    c = Canvas(W, W, 255)
    for r, row in enumerate(m):
        line = bytearray()
        for d in row:
            line.extend((b"\x00" if d else b"\xff") * module)
        y0 = (r + quiet) * module
        x0 = quiet * module
        for dy in range(module):
            start = (y0 + dy) * W + x0
            c.px[start:start + len(line)] = line
    return c


def qr_png(data: str | bytes, module: int = 4, quiet: int = 4, ec: str = "M") -> bytes:
    return qr_canvas(data, module, quiet, ec).to_png_bytes()


def qr_terminal(data: str | bytes, quiet: int = 2, ec: str = "M", invert: bool = True) -> str:
    """Two module rows per text line with Unicode half blocks.

    ``invert=True`` (default) draws *light* modules as blocks, which reads
    correctly on the usual dark terminal background."""
    m = qr_encode(data, ec).matrix
    n = len(m)
    full = n + 2 * quiet

    def light(r: int, c: int) -> bool:
        rr, cc = r - quiet, c - quiet
        return not (0 <= rr < n and 0 <= cc < n and m[rr][cc])

    lines = []
    for r in range(0, full, 2):
        chars = []
        for c in range(full):
            top = light(r, c) if invert else not light(r, c)
            bot = (light(r + 1, c) if invert else not light(r + 1, c)) if r + 1 < full else not invert
            chars.append("█" if top and bot else "▀" if top else "▄" if bot else " ")
        lines.append("".join(chars))
    return "\n".join(lines)
