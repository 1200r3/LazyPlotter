"""Decode uploaded photos to a grayscale :class:`~sciscribe.raster.Canvas` (UI-020).

* PNG (8/16-bit; grey, RGB, palette, grey+alpha, RGBA; non-interlaced) is
  decoded in pure Python - the zero-dependency path.  With "上传前缩小"
  ticked (the default) the phone page ``/cam`` re-encodes the camera
  picture as a PNG with a 1600 px long edge (``static/cam.js``), so a
  plain ``pip install sciscribe`` can rectify phone photos; unticked, it
  sends the original file (usually JPEG / HEIC).
* JPEG / WebP / HEIC / GIF / BMP and interlaced PNG need OpenCV
  (``pip install "sciscribe[vision]"``) or Pillow; without either,
  :class:`CaptureUnavailable` is raised.

Images are refused above :data:`MAX_PIXELS` before anything is
decompressed (decompression bombs).
"""
from __future__ import annotations

import math
import struct
import zlib

from ..raster import Canvas

MAX_PIXELS = 40_000_000  # 40 MP: larger than any phone camera, small enough to refuse bombs
_PNG_SIG = b"\x89PNG\r\n\x1a\n"


class CaptureUnavailable(RuntimeError):
    """The optional imaging stack (numpy + OpenCV, or Pillow) needed for this input is not installed."""


class ImageDecodeError(ValueError):
    """The upload is not a readable image (or is too large)."""


class _NeedsLibrary(Exception):
    pass


def sniff(data: bytes) -> str | None:
    if data[:8] == _PNG_SIG:
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[4:8] == b"ftyp" and data[8:12] in (b"heic", b"heix", b"hevc", b"heim", b"heis", b"mif1", b"msf1", b"avif"):
        return "heic"
    if data[:2] == b"BM":
        return "bmp"
    return None


# ------------------------------------------------------------------ PNG
def _unfilter(raw: bytes, h: int, stride: int, bpp: int) -> bytearray:
    out = bytearray(h * stride)
    prev = bytearray(stride)
    pos = 0
    for y in range(h):
        ft = raw[pos]
        line = bytearray(raw[pos + 1:pos + 1 + stride])
        pos += 1 + stride
        if ft == 1:  # Sub
            for x in range(bpp, stride):
                line[x] = (line[x] + line[x - bpp]) & 255
        elif ft == 2:  # Up
            line = bytearray((a + b) & 255 for a, b in zip(line, prev))
        elif ft == 3:  # Average
            for x in range(bpp):
                line[x] = (line[x] + (prev[x] >> 1)) & 255
            for x in range(bpp, stride):
                line[x] = (line[x] + ((line[x - bpp] + prev[x]) >> 1)) & 255
        elif ft == 4:  # Paeth
            for x in range(bpp):
                line[x] = (line[x] + prev[x]) & 255
            for x in range(bpp, stride):
                a, b, c = line[x - bpp], prev[x], prev[x - bpp]
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[x] = (line[x] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        elif ft != 0:
            raise ImageDecodeError(f"corrupt PNG: unknown filter type {ft} in row {y}")
        out[y * stride:(y + 1) * stride] = line
        prev = line
    return out


def _unpack_bits(buf: bytearray, w: int, h: int, depth: int, stride: int) -> bytearray:
    out = bytearray(w * h)
    per = 8 // depth
    mask = (1 << depth) - 1
    i = 0
    for y in range(h):
        row = buf[y * stride:(y + 1) * stride]
        for x in range(w):
            byte = row[x // per]
            shift = 8 - depth * (x % per + 1)
            out[i] = (byte >> shift) & mask
            i += 1
    return out


def _composite_on_white(gray: bytes, alpha: bytes) -> bytes:
    return bytes((g * a + 255 * (255 - a) + 127) // 255 for g, a in zip(gray, alpha))


def _rgb_to_gray(r: bytes, g: bytes, b: bytes) -> bytes:
    return bytes((299 * x + 587 * y + 114 * z + 500) // 1000 for x, y, z in zip(r, g, b))


def decode_png_gray(data: bytes) -> Canvas:
    """Pure-Python PNG -> grayscale Canvas (alpha composited onto white paper)."""
    if data[:8] != _PNG_SIG:
        raise ImageDecodeError("not a PNG")
    pos = 8
    w = h = depth = ctype = interlace = None
    palette = b""
    trns = b""
    idat = []
    while pos + 8 <= len(data):
        n = struct.unpack(">I", data[pos:pos + 4])[0]
        tag = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + n]
        pos += 12 + n
        if tag == b"IHDR":
            w, h, depth, ctype, _comp, _filt, interlace = struct.unpack(">IIBBBBB", body)
            if w <= 0 or h <= 0 or w * h > MAX_PIXELS:
                raise ImageDecodeError(f"PNG of {w} x {h} px exceeds the {MAX_PIXELS // 1_000_000} MP limit")
        elif tag == b"PLTE":
            palette = body
        elif tag == b"tRNS":
            trns = body
        elif tag == b"IDAT":
            idat.append(body)
        elif tag == b"IEND":
            break
    if w is None or not idat:
        raise ImageDecodeError("corrupt PNG (no IHDR/IDAT)")
    if interlace:
        raise _NeedsLibrary("interlaced PNG")
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(ctype)
    if channels is None or depth not in (1, 2, 4, 8, 16) or (depth < 8 and ctype not in (0, 3)) \
            or (depth == 16 and ctype == 3):
        raise ImageDecodeError(f"unsupported PNG colour type {ctype} / bit depth {depth}")
    bits = channels * depth
    stride = (w * bits + 7) // 8
    expected = (stride + 1) * h
    try:
        dec = zlib.decompressobj()
        raw = dec.decompress(b"".join(idat), expected + 1)
    except zlib.error as exc:
        raise ImageDecodeError(f"corrupt PNG data: {exc}") from None
    if len(raw) < expected:
        raise ImageDecodeError("truncated PNG data")
    buf = _unfilter(raw, h, stride, max(1, bits // 8))
    if depth == 16:
        buf = buf[0::2]  # most significant byte of every sample
    elif depth < 8:
        buf = _unpack_bits(buf, w, h, depth, stride)
        if ctype == 0:
            scale = 255 // ((1 << depth) - 1)
            buf = bytearray(v * scale for v in buf)
    if ctype == 0:
        gray = bytes(buf)
    elif ctype == 2:
        gray = _rgb_to_gray(buf[0::3], buf[1::3], buf[2::3])
    elif ctype == 3:
        n_pal = len(palette) // 3
        table = bytearray(255 for _ in range(256))
        for i in range(n_pal):
            r, g, b = palette[3 * i:3 * i + 3]
            v = (299 * r + 587 * g + 114 * b + 500) // 1000
            a = trns[i] if i < len(trns) else 255
            table[i] = (v * a + 255 * (255 - a) + 127) // 255
        gray = bytes(buf).translate(bytes(table))
    elif ctype == 4:
        g, a = bytes(buf[0::2]), bytes(buf[1::2])
        gray = g if min(a) == 255 else _composite_on_white(g, a)
    else:  # RGBA
        g = _rgb_to_gray(buf[0::4], buf[1::4], buf[2::4])
        a = bytes(buf[3::4])
        gray = g if min(a) == 255 else _composite_on_white(g, a)
    c = Canvas(1, 1)
    c.width, c.height, c.px = w, h, bytearray(gray)
    return c


# ------------------------------------------------------- optional libraries
def _cv2():
    try:
        import cv2  # type: ignore
        import numpy  # type: ignore
    except ImportError:
        return None, None
    return cv2, numpy


def _decode_cv2(data: bytes, cv2, np, max_side: int | None):
    arr = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    if arr is None:
        raise ImageDecodeError("OpenCV could not decode the image")
    h, w = arr.shape[:2]
    if w * h > MAX_PIXELS:
        raise ImageDecodeError(f"image of {w} x {h} px exceeds the {MAX_PIXELS // 1_000_000} MP limit")
    scale = 1.0
    if max_side and max(w, h) > max_side:
        scale = max(w, h) / float(max_side)
        nw, nh = max(1, int(round(w / scale))), max(1, int(round(h / scale)))
        arr = cv2.resize(arr, (nw, nh), interpolation=cv2.INTER_AREA)
        scale = w / float(nw)
    c = Canvas(1, 1)
    c.height, c.width = arr.shape[:2]
    c.px = bytearray(arr.tobytes())
    return c, (w, h), scale


def _decode_pillow(data: bytes):
    try:
        from PIL import Image  # type: ignore
    except ImportError:
        return None
    import io

    try:
        img = Image.open(io.BytesIO(data))
        w, h = img.size
        if w * h > MAX_PIXELS:
            raise ImageDecodeError(f"image of {w} x {h} px exceeds the {MAX_PIXELS // 1_000_000} MP limit")
        img = img.convert("L")
    except ImageDecodeError:
        raise
    except Exception as exc:  # noqa: BLE001 - Pillow raises many types
        raise ImageDecodeError(f"Pillow could not decode the image: {exc}") from None
    c = Canvas(1, 1)
    c.width, c.height = img.size
    c.px = bytearray(img.tobytes())
    return c


def decode_gray(data: bytes, max_side: int | None = None) -> tuple[Canvas, dict]:
    """Upload bytes -> (grayscale Canvas, info).

    ``info``: ``decoder`` (png | opencv | pillow), ``format``, ``image_px``
    (original size) and ``scale`` (original px per canvas px; OpenCV already
    shrinks to ``max_side``, the pure-Python paths return full size)."""
    kind = sniff(data)
    if kind is None:
        raise ImageDecodeError("not an image (PNG or JPEG expected)")
    if kind == "png":
        try:
            c = decode_png_gray(data)
            return c, {"decoder": "png", "format": "png", "image_px": [c.width, c.height], "scale": 1.0}
        except _NeedsLibrary:
            pass
    cv2, np = _cv2()
    if cv2 is not None:
        c, (w, h), scale = _decode_cv2(data, cv2, np, max_side)
        return c, {"decoder": "opencv", "format": kind, "image_px": [w, h], "scale": scale}
    c = _decode_pillow(data)
    if c is not None:
        return c, {"decoder": "pillow", "format": kind, "image_px": [c.width, c.height], "scale": 1.0}
    what = "interlaced PNG" if kind == "png" else kind.upper()
    raise CaptureUnavailable(
        f"{what} photos need OpenCV or Pillow: pip install \"sciscribe[vision]\" (OpenCV) or pip install pillow; "
        "or tick '上传前缩小' on the phone page /cam, which then uploads a PNG the standard library decodes")


def downscale(c: Canvas, max_side: int) -> tuple[Canvas, int]:
    """Integer decimation (row/column slicing, C speed) so the longest side is <= ``max_side``.

    Returns (canvas, factor); a canvas pixel i covers original pixel factor * i."""
    if max(c.width, c.height) <= max_side:
        return c, 1
    f = int(math.ceil(max(c.width, c.height) / float(max_side)))
    W = c.width
    rows = [c.px[y * W:(y + 1) * W:f] for y in range(0, c.height, f)]
    out = Canvas(1, 1)
    out.width, out.height = len(rows[0]), len(rows)
    out.px = bytearray(b"".join(rows))
    return out, f
