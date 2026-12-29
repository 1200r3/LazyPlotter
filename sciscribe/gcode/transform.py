"""Page millimetres <-> machine millimetres.

Page space: origin top-left, x right, y down (the IR convention).

Machine space is described by the profile's ``coordinates`` block:

* ``page_origin = top_left``    -> machine (u, v) = (x, y) before swapping;
* ``page_origin = bottom_left`` -> machine (u, v) = (x, page_height - y);
* ``swap_xy = true``            -> X_machine = v, Y_machine = u
  (BtWriter: X_machine = Y_page, Y_machine = X_page);
* ``invert_x`` / ``invert_y``   -> mirror inside the mapped page extent.

Firmware direction masks (GRBL ``$3``) are **never** compensated here: the
firmware already handles physical motor direction.
"""
from __future__ import annotations

from dataclasses import dataclass

from ..geometry import Point


@dataclass(frozen=True)
class PageToMachine:
    page_width: float
    page_height: float
    origin: str = "top_left"
    swap_xy: bool = False
    invert_x: bool = False
    invert_y: bool = False
    offset_x: float = 0.0  # page-space offset added before mapping
    offset_y: float = 0.0

    @staticmethod
    def from_profile(coords: dict, page_width: float, page_height: float,
                     offset: tuple[float, float] = (0.0, 0.0)) -> "PageToMachine":
        origin = coords.get("page_origin", "top_left")
        if origin not in ("top_left", "bottom_left"):
            raise ValueError(f"unsupported page_origin {origin!r}")
        return PageToMachine(page_width, page_height, origin, bool(coords.get("swap_xy", False)),
                             bool(coords.get("invert_x", False)), bool(coords.get("invert_y", False)),
                             offset[0], offset[1])

    @property
    def machine_extent(self) -> tuple[float, float]:
        ew, eh = self.page_width, self.page_height
        return (eh, ew) if self.swap_xy else (ew, eh)

    def __call__(self, p: Point) -> Point:
        x, y = p[0] + self.offset_x, p[1] + self.offset_y
        u, v = x, y
        if self.origin == "bottom_left":
            v = self.page_height - y
        mx, my = (v, u) if self.swap_xy else (u, v)
        ex, ey = self.machine_extent
        if self.invert_x:
            mx = ex - mx
        if self.invert_y:
            my = ey - my
        return (mx, my)

    def inverse(self, m: Point) -> Point:
        mx, my = m
        ex, ey = self.machine_extent
        if self.invert_x:
            mx = ex - mx
        if self.invert_y:
            my = ey - my
        u, v = (my, mx) if self.swap_xy else (mx, my)
        x = u
        y = self.page_height - v if self.origin == "bottom_left" else v
        return (x - self.offset_x, y - self.offset_y)
