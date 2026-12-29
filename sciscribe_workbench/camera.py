"""Camera capture sources (IP Webcam, USB UVC, and deterministic Mock) + quality checks.

v0.2 upgrades:
- Native UsbCameraSource (e.g. usb:0 via DirectShow on Windows) alongside IpWebcamSource.
- Explicit is_mock & source_type tags so real serial can NEVER silently pair with Mock camera.
- Frame quality & freshness diagnostics (resolution, Laplacian sharpness, luma, highlight clipping).
- Fault-injection helpers on MockBedCameraSource (shadow patches, gapped strokes) for regression tests.
"""
from __future__ import annotations

import time
import urllib.request
from pathlib import Path
from typing import Any, Protocol

import cv2
import numpy as np

from .profiles import DEFAULT_BED_MARKERS_MM


class CameraError(RuntimeError):
    """Raised when snapshot capture fails after retries."""


class CameraSource(Protocol):
    label: str
    is_mock: bool
    source_type: str

    def capture(self) -> np.ndarray: ...


def assess_frame_quality(img_bgr: np.ndarray) -> dict[str, Any]:
    """Compute basic optical quality metrics so Agent & Human spot blur/exposure problems early."""
    h, w = img_bgr.shape[:2]
    gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY) if img_bgr.ndim == 3 else img_bgr
    blur_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    mean_luma = float(gray.mean())
    clipped_white = float(np.mean(gray >= 252))
    clipped_black = float(np.mean(gray <= 5))
    warnings: list[str] = []
    if w < 640 or h < 480:
        warnings.append(f"low_resolution({w}x{h})")
    if blur_var < 25.0:
        warnings.append(f"blurry_frame(lap_var={blur_var:.1f})")
    if mean_luma < 50.0:
        warnings.append(f"underexposed(luma={mean_luma:.1f})")
    elif mean_luma > 246.0 and clipped_white > 0.65:
        warnings.append(f"overexposed(white={clipped_white:.2f})")
    return {
        "width": int(w),
        "height": int(h),
        "blur_laplacian_var": round(blur_var, 1),
        "mean_luma": round(mean_luma, 1),
        "clipped_white_ratio": round(clipped_white, 3),
        "clipped_black_ratio": round(clipped_black, 3),
        "warnings": warnings,
        "ok": len(warnings) == 0,
    }


class IpWebcamSource:
    """Fetches JPEG frames from Android IP Webcam (/shot.jpg) over local hotspot/LAN."""

    is_mock = False
    source_type = "ip_webcam"

    def __init__(self, url: str = "", *, timeout_s: float = 3.0, retries: int = 2):
        self.url = (url or "").strip()
        self.timeout_s = timeout_s
        self.retries = retries
        self.label = f"IpWebcam({self.url or 'unconfigured'})"

    def capture(self) -> np.ndarray:
        if not self.url:
            raise CameraError("IP Webcam camera_url is not configured (set it in config/vision_profile.json or UI Settings)")
        last_err: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                req = urllib.request.Request(self.url, headers={"Cache-Control": "no-cache"})
                with opener.open(req, timeout=self.timeout_s) as resp:
                    raw = resp.read()
                arr = np.frombuffer(raw, dtype=np.uint8)
                img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                if img is None or img.size == 0:
                    raise CameraError("received empty or corrupt JPEG from IP Webcam")
                return img
            except Exception as exc:
                last_err = exc
                if attempt < self.retries:
                    time.sleep(0.25)
        raise CameraError(f"failed to capture from {self.url}: {last_err}")


class UsbCameraSource:
    """Captures a fresh frame from a local USB / UVC webcam (e.g. usb:0)."""

    is_mock = False
    source_type = "usb"

    def __init__(self, device_index: int = 0, *, width: int = 1920, height: int = 1080, warmup_frames: int = 4):
        self.device_index = int(device_index)
        self.width = int(width)
        self.height = int(height)
        self.warmup_frames = max(1, int(warmup_frames))
        self.label = f"UsbCamera(index={self.device_index})"

    def capture(self) -> np.ndarray:
        backend = getattr(cv2, "CAP_DSHOW", 0)
        cap = cv2.VideoCapture(self.device_index, backend) if backend else cv2.VideoCapture(self.device_index)
        if not cap.isOpened():
            cap.release()
            cap = cv2.VideoCapture(self.device_index)
        if not cap.isOpened():
            cap.release()
            raise CameraError(f"failed to open USB camera index {self.device_index}")
        try:
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
            frame = None
            for _ in range(self.warmup_frames):
                ok, f = cap.read()
                if ok and f is not None and f.size > 0:
                    frame = f
            if frame is None:
                raise CameraError(f"USB camera {self.device_index} returned empty frame")
            return frame
        finally:
            cap.release()


class MockBedCameraSource:
    """Synthetic overhead bed camera with 8 permanent ArUco DICT_4X4_50 markers (ID 4..11)."""

    is_mock = True
    source_type = "mock"
    DEFAULT_MARKERS_MM = DEFAULT_BED_MARKERS_MM

    def __init__(self, px_per_mm: float = 4.0, *, hide_markers: bool = False,
                 markers_mm: dict[int, tuple[float, float]] | None = None):
        self.px_per_mm = px_per_mm
        self.hide_markers = hide_markers
        self.markers_mm = dict(markers_mm or self.DEFAULT_MARKERS_MM)
        self.label = "MockBedCamera(8xArUco)"
        self._ink_polylines: list[tuple[list[tuple[float, float]], int]] = []
        self._shadows: list[tuple[float, float, float, float, float]] = []  # cx, cy, rx, ry, darken_factor
        self._base = self._render_base()

    def _render_base(self) -> np.ndarray:
        w, h = int(round(210 * self.px_per_mm)), int(round(297 * self.px_per_mm))
        img = np.full((h, w, 3), 238, dtype=np.uint8)
        x0, y0 = int(18 * self.px_per_mm), int(35 * self.px_per_mm)
        x1, y1 = int(192 * self.px_per_mm), int(272 * self.px_per_mm)
        cv2.rectangle(img, (x0, y0), (x1, y1), (252, 252, 252), -1)
        cv2.rectangle(img, (x0, y0), (x1, y1), (205, 205, 205), 1)
        if not self.hide_markers:
            dic = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50)
            msz = int(round(14.0 * self.px_per_mm))
            for mid, (cx, cy) in self.markers_mm.items():
                m_img = cv2.aruco.generateImageMarker(dic, mid, msz)
                mx0 = int(round(cx * self.px_per_mm - msz / 2))
                my0 = int(round(cy * self.px_per_mm - msz / 2))
                q = int(round(2.0 * self.px_per_mm))
                cv2.rectangle(img, (mx0 - q, my0 - q), (mx0 + msz + q, my0 + msz + q), (255, 255, 255), -1)
                if 0 <= my0 and my0 + msz <= h and 0 <= mx0 and mx0 + msz <= w:
                    img[my0:my0 + msz, mx0:mx0 + msz] = cv2.cvtColor(m_img, cv2.COLOR_GRAY2BGR)
        return img

    def clear_ink(self) -> None:
        self._ink_polylines.clear()
        self._shadows.clear()

    def add_ink_stroke(self, points_page_mm: list[tuple[float, float]], thickness_px: int = 2) -> None:
        self._ink_polylines.append((list(points_page_mm), thickness_px))

    def add_shadow_patch(self, cx_mm: float, cy_mm: float, rx_mm: float, ry_mm: float, factor: float = 0.72) -> None:
        """Inject a realistic soft local shadow (for testing local illumination immunity)."""
        self._shadows.append((cx_mm, cy_mm, rx_mm, ry_mm, factor))

    def capture(self) -> np.ndarray:
        frame = self._base.copy()
        for pts, thick in self._ink_polylines:
            px_pts = np.array([(int(round(x * self.px_per_mm)), int(round(y * self.px_per_mm)))
                               for x, y in pts], dtype=np.int32)
            if len(px_pts) >= 2:
                cv2.polylines(frame, [px_pts], False, (28, 28, 34), thickness=thick, lineType=cv2.LINE_AA)
        if self._shadows:
            h, w = frame.shape[:2]
            yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
            illum = np.ones((h, w), dtype=np.float32)
            for cx, cy, rx, ry, factor in self._shadows:
                dist2 = ((xx - cx * self.px_per_mm) / max(rx * self.px_per_mm, 1.0)) ** 2 + \
                        ((yy - cy * self.px_per_mm) / max(ry * self.px_per_mm, 1.0)) ** 2
                weight = np.exp(-0.5 * dist2)
                illum *= (1.0 - (1.0 - factor) * weight)
            frame = np.clip(frame.astype(np.float32) * illum[:, :, None], 0, 255).astype(np.uint8)
        return frame


def build_camera_from_profile(vision_prof: dict[str, Any]) -> CameraSource:
    mode = str(vision_prof.get("camera_mode", "mock")).lower()
    if mode == "ip_webcam":
        return IpWebcamSource(str(vision_prof.get("camera_url") or ""))
    if mode == "usb":
        return UsbCameraSource(int(vision_prof.get("usb_index", 0)))
    markers = {int(k): (float(v[0]), float(v[1])) for k, v in (vision_prof.get("bed_markers_mm") or {}).items()}
    return MockBedCameraSource(markers_mm=markers)


def save_image(path: Path, img: np.ndarray, *, quality: int = 88) -> None:
    """Chinese-path-safe image writer on Windows."""
    path.parent.mkdir(parents=True, exist_ok=True)
    ext = path.suffix.lower() or ".jpg"
    params = [cv2.IMWRITE_JPEG_QUALITY, quality] if ext in (".jpg", ".jpeg") else []
    ok, enc = cv2.imencode(ext, img, params)
    if not ok:
        raise CameraError(f"failed to encode image {path}")
    path.write_bytes(enc.tobytes())
