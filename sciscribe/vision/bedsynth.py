"""Synthetic bed photos for ALIGN-010 tests, the CLI smoke test and the evidence images.

Only generated images - never real photos.  The scene is drawn in the *view
frame*: the page-mm frame of the nominal sheet extended over the whole bed
(``x`` right, ``y`` down, as the printed text reads).  It is the machine frame
seen through :class:`~sciscribe.gcode.transform.PageToMachine` with zero
offset, so it is never mirrored and printed markers stay readable whatever
``swap_xy`` / ``invert_*`` the profile uses.

Chain for a point ``p`` on the paper::

    page mm --PageToMachine(offset)--> nominal machine mm --truth SE2--> actual machine mm
            --PageToMachine(0).inverse--> view mm --scale--> render px --camera homography--> photo px
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Sequence

from ..gcode.transform import PageToMachine
from ..raster import Canvas
from .bedmarkers import BED_IDS, PAGE_IDS, marker_polygons
from .bedalign import BedFiducial
from .homography import Mat, apply, find_homography, matmul
from .markers import Marker, PageLayout
from .se2 import SE2
from .synthetic import camera_homography, warp


def view_frame(coords: dict, page_size: tuple[float, float]) -> PageToMachine:
    """view mm -> machine mm (and ``.inverse`` machine -> view)."""
    return PageToMachine.from_profile(coords, float(page_size[0]), float(page_size[1]))


def default_fiducials(coords: dict, page_size: tuple[float, float] = (210.0, 297.0), n: int = 8,
                      margin_mm: float = 25.0, first_id: int = BED_IDS[0]) -> list[BedFiducial]:
    """``n`` (4..8) fiducials around the sheet, ``margin_mm`` outside its edges: corners first, then the
    middles of the long edges, then of the short edges.  Positions are returned in machine mm."""
    if not 4 <= n <= 8:
        raise ValueError("default_fiducials makes 4..8 fiducials")
    pw, ph = float(page_size[0]), float(page_size[1])
    m = margin_mm
    corners = [(-m, -m), (pw + m, -m), (pw + m, ph + m), (-m, ph + m)]
    long_mid = [(pw + m, ph / 2), (-m, ph / 2)] if ph >= pw else [(pw / 2, -m), (pw / 2, ph + m)]
    short_mid = [(pw / 2, -m), (pw / 2, ph + m)] if ph >= pw else [(pw + m, ph / 2), (-m, ph / 2)]
    view = (corners + long_mid + short_mid)[:n]
    xf0 = view_frame(coords, page_size)
    return [BedFiducial(first_id + k, *(round(c, 6) for c in xf0(v))) for k, v in enumerate(view)]


def placement(coords: dict, page_size: tuple[float, float], rotation_deg: float, shift_mm: tuple[float, float],
              offset: tuple[float, float] = (0.0, 0.0)) -> SE2:
    """A 'true' paper placement: turn by ``rotation_deg`` about the nominal page centre, then shift (machine mm)."""
    xf = PageToMachine.from_profile(coords, float(page_size[0]), float(page_size[1]), offset)
    return SE2.about(math.radians(rotation_deg), xf((page_size[0] / 2, page_size[1] / 2)), shift_mm)


def default_camera(width_px: int = 640, height_px: int = 800) -> Mat:
    """A mild perspective (view mm -> photo px) for injected detections without rendering."""
    quad = [(70.0, 60.0), (width_px - 50.0, 80.0), (width_px - 30.0, height_px - 40.0), (40.0, height_px - 70.0)]
    return find_homography([(-40.0, -40.0), (250.0, -40.0), (250.0, 337.0), (-40.0, 337.0)], quad, refine=False)


@dataclass
class BedScene:
    coords: dict
    page_size: tuple[float, float]
    fiducials: list[BedFiducial]
    truth: SE2 = field(default_factory=SE2.identity)
    offset: tuple[float, float] = (0.0, 0.0)
    layout: PageLayout | None = None
    bed_marker_mm: float = 16.0
    hide_page_ids: tuple[int, ...] = ()

    def __post_init__(self):
        if self.layout is None:
            self.layout = PageLayout(width=float(self.page_size[0]), height=float(self.page_size[1]))

    # -- frames
    def page_to_view(self, p) -> tuple[float, float]:
        xf = PageToMachine.from_profile(self.coords, float(self.page_size[0]), float(self.page_size[1]), self.offset)
        return view_frame(self.coords, self.page_size).inverse(self.truth.apply(xf(p)))

    def machine_to_view(self, m) -> tuple[float, float]:
        return view_frame(self.coords, self.page_size).inverse(m)

    def fiducial_angle(self, f: BedFiducial) -> float:
        """Stickers are glued at slightly different angles (deterministic per id)."""
        return math.radians(((f.id * 37) % 31) - 15)

    def page_ids(self) -> list[int]:
        return [i for i in PAGE_IDS if i not in self.hide_page_ids]

    # -- geometry
    def bed_corners_view(self, f: BedFiducial) -> list[tuple[float, float]]:
        cx, cy = self.machine_to_view((f.x_mm, f.y_mm))
        a, h = self.fiducial_angle(f), self.bed_marker_mm / 2
        c, s = math.cos(a), math.sin(a)
        return [(cx + c * x - s * y, cy + s * x + c * y) for x, y in ((-h, -h), (h, -h), (h, h), (-h, h))]

    def page_marker_corners_view(self, mid: int) -> list[tuple[float, float]]:
        return [self.page_to_view(q) for q in self.layout.marker_corners(mid)]

    def detections(self, H_view_to_px: Mat, noise_px: float = 0.0, seed: int = 0,
                   page_ids: Sequence[int] | None = None) -> list[Marker]:
        """Ideal detector output (optionally with Gaussian corner noise) - no rendering."""
        rng = random.Random(seed)

        def px(p):
            x, y = apply(H_view_to_px, p)
            if noise_px:
                x, y = x + rng.gauss(0, noise_px), y + rng.gauss(0, noise_px)
            return (x, y)

        out = [Marker(f.id, [px(p) for p in self.bed_corners_view(f)]) for f in self.fiducials]
        ids = self.page_ids() if page_ids is None else list(page_ids)
        out += [Marker(i, [px(p) for p in self.page_marker_corners_view(i)]) for i in ids]
        return sorted(out, key=lambda m: m.id)


@dataclass
class SyntheticBedPhoto:
    photo: Canvas
    H_view_to_px: Mat  # view mm -> photo px (continuous, pixel centres at +0.5)
    scene: BedScene


def _blur121(c: Canvas) -> Canvas:
    """Separable [1 2 1] / 4 blur (pure Python, edges clamped)."""
    W, H = c.width, c.height
    src = c.px
    tmp = bytearray(len(src))
    for y in range(H):
        row = y * W
        for x in range(W):
            a = src[row + (x - 1 if x else 0)]
            b = src[row + x]
            d = src[row + (x + 1 if x < W - 1 else x)]
            tmp[row + x] = (a + 2 * b + d + 2) >> 2
    out = Canvas(W, H)
    dst = out.px
    for y in range(H):
        up = (y - 1 if y else 0) * W
        row = y * W
        dn = (y + 1 if y < H - 1 else y) * W
        for x in range(W):
            dst[row + x] = (tmp[up + x] + 2 * tmp[row + x] + tmp[dn + x] + 2) >> 2
    return out


def render_bed_photo(scene: BedScene, *, render_px_per_mm: float = 3.0, photo_px: tuple[int, int] = (640, 800),
                     rotation_deg: float = 3.0, keystone: float = 0.12, bed_shade: int = 150, paper_shade: int = 248,
                     blur: bool = True, noise_sigma: float = 2.0, seed: int = 0) -> SyntheticBedPhoto:
    """Draw the scene top-down (anti-aliased), then view it through a tilted camera, blur and add noise."""
    k = float(render_px_per_mm)
    quiet = scene.bed_marker_mm / 4.0
    stickers = []
    for f in scene.fiducials:
        cx, cy = scene.machine_to_view((f.x_mm, f.y_mm))
        a, h = scene.fiducial_angle(f), scene.bed_marker_mm / 2 + quiet
        c, s = math.cos(a), math.sin(a)
        stickers.append([(cx + c * x - s * y, cy + s * x + c * y) for x, y in ((-h, -h), (h, -h), (h, h), (-h, h))])
    pw, ph = scene.page_size
    paper = [scene.page_to_view(p) for p in ((0, 0), (pw, 0), (pw, ph), (0, ph))]
    pts = [p for poly in stickers for p in poly] + paper
    x0 = min(p[0] for p in pts) - 12.0
    y0 = min(p[1] for p in pts) - 12.0
    x1 = max(p[0] for p in pts) + 12.0
    y1 = max(p[1] for p in pts) + 12.0
    W, H = int(math.ceil((x1 - x0) * k)), int(math.ceil((y1 - y0) * k))

    def to_px(poly):
        return [((x - x0) * k, (y - y0) * k) for x, y in poly]

    top = Canvas(W, H, bed_shade)
    top.fill_polygons([to_px(paper)], ink=paper_shade, supersample=4)
    lay = scene.layout
    cells = []
    for mid in scene.page_ids():
        ox, oy = lay.marker_origin(mid)
        for poly in marker_polygons(mid, (ox + lay.size / 2, oy + lay.size / 2), lay.size):
            cells.append(to_px([scene.page_to_view(p) for p in poly]))
    top.fill_polygons([to_px(s) for s in stickers], ink=252, supersample=4)
    for f in scene.fiducials:
        centre = scene.machine_to_view((f.x_mm, f.y_mm))
        cells += [to_px(poly) for poly in marker_polygons(f.id, centre, scene.bed_marker_mm, scene.fiducial_angle(f))]
    top.fill_polygons(cells, ink=12, supersample=4)

    Hcam = camera_homography(W, H, photo_px[0], photo_px[1], rotation_deg, keystone)
    photo = warp(top, Hcam, photo_px[0], photo_px[1], background=60)
    if blur:
        photo = _blur121(photo)
    if noise_sigma > 0:
        rng = random.Random(seed)
        px = photo.px
        for i in range(len(px)):
            v = px[i] + rng.gauss(0.0, noise_sigma)
            px[i] = 0 if v < 0 else (255 if v > 255 else int(v + 0.5))
    S = [[k, 0.0, -k * x0], [0.0, k, -k * y0], [0.0, 0.0, 1.0]]
    return SyntheticBedPhoto(photo, matmul(Hcam, S), scene)
