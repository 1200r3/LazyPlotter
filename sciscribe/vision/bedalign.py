"""Paper alignment from permanent bed fiducials: photo -> rigid SE(2) correction (ALIGN-010).

Model
-----
* N >= 4 **bed fiducials** are glued to the bed at known machine-mm positions
  (:class:`BedFiducial`, ids 4..15).  Their centres in the photo give a
  homography ``photo px -> bed/machine mm``.
* The paper carries the usual 4 **page markers** (ids 0..3) at known page-mm
  positions (:class:`~sciscribe.vision.markers.PageLayout`).  Their centres
  are mapped to machine mm through that homography (measured placement).
* The *nominal* placement is what the G-code assumes:
  ``page mm -> machine mm`` through :class:`~sciscribe.gcode.transform.PageToMachine`
  (profile ``coordinates`` + ``offset``).
* A rigid :class:`~sciscribe.vision.se2.SE2` (rotation + shift, no scale) maps
  nominal -> measured.  Applying it to every machine-space point of a job
  makes the ink land where the page layout wants it on the paper as it lies.

**Refuse, never guess.**  :func:`align_paper` returns ``status = "refused"``
with readable ``reasons`` when there are too few markers, the residuals are
too large, the correction is implausibly big, or the corrected page (or
content box) would leave the machine's soft-limit envelope.  An ``"ok"``
result never moves the checked region outside the soft limits; the
compiler's own pre-flight check still runs after any correction.

This module is read-only: it never talks to a serial port and never writes
G-code.  Detectors are plugins (:class:`MarkerDetector`, :func:`register_detector`).
"""
from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Protocol, Sequence, runtime_checkable

from ..config import MachineProfile
from ..gcode.compiler import Envelope, SoftLimitError
from ..gcode.transform import PageToMachine
from ..raster import Canvas
from .bedmarkers import BED_IDS, EXTENDED_CODES, PAGE_IDS, detect_markers_ext  # noqa: F401  (BED_IDS re-exported)
from .homography import apply, find_homography, reprojection_errors
from .markers import Marker, PageLayout, _hull
from .se2 import SE2, DegenerateError, fit_se2_robust, residual_stats

SCHEMA = "sciscribe.paper_alignment/1"
FIDUCIALS_SCHEMA = "sciscribe.bed_fiducials/1"
SCHEMA_FILE = Path(__file__).resolve().parent.parent / "data" / "paper_alignment.schema.json"
FIDUCIALS_SCHEMA_FILE = Path(__file__).resolve().parent.parent / "data" / "bed_fiducials.schema.json"


# ------------------------------------------------------------- bed fiducials
@dataclass(frozen=True)
class BedFiducial:
    """One permanent bed marker: its id and its centre in machine mm (G-code X/Y after the work zero)."""

    id: int
    x_mm: float
    y_mm: float

    def to_dict(self) -> dict:
        return {"id": self.id, "x_mm": self.x_mm, "y_mm": self.y_mm}

    @staticmethod
    def from_dict(d: dict) -> "BedFiducial":
        f = BedFiducial(int(d["id"]), float(d["x_mm"]), float(d["y_mm"]))
        if not (math.isfinite(f.x_mm) and math.isfinite(f.y_mm)):
            raise ValueError(f"fiducial {f.id}: position must be finite")
        return f


def validate_fiducials(fiducials: Sequence[BedFiducial]) -> None:
    ids = [f.id for f in fiducials]
    if len(set(ids)) != len(ids):
        raise ValueError(f"duplicate bed fiducial ids: {sorted(i for i in set(ids) if ids.count(i) > 1)}")
    bad = sorted(i for i in ids if i in PAGE_IDS)
    if bad:
        raise ValueError(f"bed fiducial ids {bad} clash with the page marker ids {list(PAGE_IDS)}")
    neg = sorted(i for i in ids if i < 0)
    if neg:
        raise ValueError(f"bed fiducial ids must be >= {len(PAGE_IDS)} (got {neg})")


def load_fiducials(source) -> list[BedFiducial]:
    """Fiducials from a JSON file path, a JSON string, a dict ``{"fiducials": [...]}`` or a plain list.

    File format (``sciscribe.bed_fiducials/1``, see ``data/bed_fiducials.schema.json``)::

        {"schema": "sciscribe.bed_fiducials/1", "machine": "btwriter_grbl_esp32_zstepper",
         "fiducials": [{"id": 4, "x_mm": -25.0, "y_mm": -25.0}, ...]}
    """
    data = source
    if isinstance(source, Path) or (isinstance(source, str) and not source.lstrip().startswith(("{", "["))):
        data = json.loads(Path(source).read_text(encoding="utf-8"))
    elif isinstance(source, str):
        data = json.loads(source)
    if isinstance(data, dict):
        schema = data.get("schema", FIDUCIALS_SCHEMA)
        if schema != FIDUCIALS_SCHEMA:
            raise ValueError(f"unsupported fiducial file schema {schema!r} (expected {FIDUCIALS_SCHEMA!r})")
        data = data.get("fiducials")
    if not isinstance(data, list):
        raise ValueError("fiducial data must be a list or an object with a 'fiducials' list")
    out = [BedFiducial.from_dict(d) for d in data]
    validate_fiducials(out)
    if len(out) < 4:
        raise ValueError(f"a fiducial file needs >= 4 bed fiducials (has {len(out)}); 6-8 are recommended")
    return out


def fiducials_to_dict(fiducials: Sequence[BedFiducial], machine: str | None = None) -> dict:
    d = {"schema": FIDUCIALS_SCHEMA, "fiducials": [f.to_dict() for f in fiducials]}
    if machine:
        d["machine"] = machine
    return d


# ----------------------------------------------------------- detector plugins
@runtime_checkable
class MarkerDetector(Protocol):
    """Plugin interface: ``detect(canvas) -> [Marker]`` with corners in canvas px (TL TR BR BL)."""

    name: str

    def detect(self, canvas: Canvas) -> list[Marker]: ...


class PurePythonDetector:
    """The built-in detector (no dependencies) with the extended code book: page ids 0..3, bed ids 4..15."""

    name = "sciscribe"

    def __init__(self, codes: dict[int, str] | None = None):
        self.codes = dict(EXTENDED_CODES if codes is None else codes)

    def detect(self, canvas: Canvas) -> list[Marker]:
        return detect_markers_ext(canvas, self.codes)


class ArucoDetector:  # pragma: no cover - needs opencv-contrib (cv2.aruco)
    """Real ArUco ``DICT_4X4_50`` markers (any id 0..49) through OpenCV; registered only when importable."""

    name = "aruco"

    def detect(self, canvas: Canvas) -> list[Marker]:
        import cv2  # type: ignore
        import numpy as np  # type: ignore

        arr = np.frombuffer(bytes(canvas.px), dtype=np.uint8).reshape(canvas.height, canvas.width)
        dic = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50)
        if hasattr(cv2.aruco, "ArucoDetector"):
            corners, ids, _ = cv2.aruco.ArucoDetector(dic, cv2.aruco.DetectorParameters()).detectMarkers(arr)
        else:
            corners, ids, _ = cv2.aruco.detectMarkers(arr, dic)
        out = []
        if ids is not None:
            for cs, mid in zip(corners, ids.flatten()):
                # OpenCV corners are pixel-index based; sciscribe uses pixel centres at +0.5
                out.append(Marker(int(mid), [(float(x) + 0.5, float(y) + 0.5) for x, y in cs.reshape(4, 2)], 0))
        return sorted(out, key=lambda m: m.id)


_DETECTORS: dict[str, MarkerDetector] = {}
_ARUCO_OK: bool | None = None


def register_detector(detector: MarkerDetector, *, replace: bool = False) -> None:
    """Add a detector plugin.  ``detector.name`` must be a non-empty string and unique unless ``replace``."""
    name = getattr(detector, "name", None)
    if not isinstance(name, str) or not name or name == "auto":
        raise ValueError("a detector needs a non-empty string attribute 'name' (and 'auto' is reserved)")
    if not callable(getattr(detector, "detect", None)):
        raise TypeError(f"detector {name!r} has no detect(canvas) method")
    if name in _DETECTORS and not replace:
        raise ValueError(f"detector {name!r} is already registered (pass replace=True)")
    _DETECTORS[name] = detector


def unregister_detector(name: str) -> None:
    _DETECTORS.pop(name, None)


def _aruco_available() -> bool:
    global _ARUCO_OK
    if _ARUCO_OK is None:
        try:
            import cv2  # type: ignore  # noqa: F401

            _ARUCO_OK = hasattr(cv2, "aruco")
        except Exception:  # noqa: BLE001 - ImportError or a broken OpenCV install
            _ARUCO_OK = False
        if _ARUCO_OK and "aruco" not in _DETECTORS:  # pragma: no cover - needs cv2.aruco
            register_detector(ArucoDetector())
    return _ARUCO_OK


def available_detectors() -> list[str]:
    """Names of the usable detectors: always ``sciscribe``; ``aruco`` only if ``cv2.aruco`` imports."""
    _aruco_available()
    return list(_DETECTORS)


def get_detector(name: str) -> MarkerDetector:
    _aruco_available()
    if name not in _DETECTORS:
        raise KeyError(f"unknown marker detector {name!r}; available: {available_detectors()}")
    return _DETECTORS[name]


register_detector(PurePythonDetector())


def detect_all(canvas: Canvas, detector: str = "auto", wanted: Sequence[int] = ()) -> tuple[list[Marker], str]:
    """Run one detector, or with ``"auto"`` every available one and keep the run that finds the most
    ``wanted`` ids (ties: the earlier registered).  Returns ``(markers, detector name)``."""
    names = available_detectors() if detector == "auto" else [detector]
    want = set(wanted)
    best: tuple[list[Marker], str] | None = None
    for name in names:
        found = get_detector(name).detect(canvas)
        if best is None or sum(m.id in want for m in found) > sum(m.id in want for m in best[0]):
            best = (found, name)
        if want and want <= {m.id for m in best[0]}:
            break
    return best if best is not None else ([], detector)


def marker_centre(m: Marker) -> tuple[float, float]:
    """Intersection of the two diagonals: a projective invariant, so it is the true centre's image."""
    (x1, y1), (x2, y2), (x3, y3), (x4, y4) = m.corners
    d1x, d1y, d2x, d2y = x3 - x1, y3 - y1, x4 - x2, y4 - y2
    den = d1x * d2y - d1y * d2x
    if abs(den) < 1e-12:
        return (sum(p[0] for p in m.corners) / 4, sum(p[1] for p in m.corners) / 4)
    t = ((x2 - x1) * d2y - (y2 - y1) * d2x) / den
    return (x1 + t * d1x, y1 + t * d1y)


# ------------------------------------------------------------------ results
@dataclass(frozen=True)
class AlignLimits:
    """Thresholds of :func:`align_paper` (mm / degrees).  Breaking any of them refuses the alignment."""

    min_bed_fiducials: int = 4
    min_page_markers: int = 3
    target_p95_mm: float = 1.0  # paper fit: p95 of the inlier page-marker centre residuals
    bed_p95_mm: float = 1.0  # bed homography: p95 of the fiducial-centre residuals
    inlier_mm: float = 1.5  # a page marker whose centre is farther than this from the fit is rejected
    max_rotation_deg: float = 5.0
    max_shift_mm: float = 20.0  # displacement of the page centre
    min_fiducial_spread_mm: float = 30.0  # fiducials must not be (nearly) collinear

    def __post_init__(self):
        if self.min_bed_fiducials < 4:
            raise ValueError("a homography needs >= 4 bed fiducials")
        if not 2 <= self.min_page_markers <= len(PAGE_IDS):
            raise ValueError(f"min_page_markers must be 2..{len(PAGE_IDS)}")
        for f in fields(self):
            v = getattr(self, f.name)
            if not (isinstance(v, (int, float)) and math.isfinite(v) and v > 0):
                raise ValueError(f"AlignLimits.{f.name} must be a positive number (got {v!r})")

    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_dict(d: dict) -> "AlignLimits":
        known = {f.name: f for f in fields(AlignLimits)}
        unknown = sorted(set(d) - set(known))
        if unknown:
            raise ValueError(f"unknown AlignLimits fields: {unknown}")
        return AlignLimits(**{k: (int(v) if known[k].type in ("int", int) else float(v)) for k, v in d.items()})


@dataclass
class PaperAlignment:
    """Result of :func:`align_paper` (JSON: :meth:`to_dict`, schema ``data/paper_alignment.schema.json``).

    ``se2`` maps **nominal machine mm -> measured machine mm** and is meant to be
    applied to every machine-space point of a job *before* the pre-flight
    soft-limit check.  It may be present on a refused result (for diagnosis);
    :meth:`correct_points` refuses to use it then."""

    status: str
    reasons: list[str]
    warnings: list[str]
    se2: SE2 | None
    bed_residuals: dict
    paper_residuals: dict
    marker_residuals: list[dict]
    bed_ids_used: list[int]
    bed_ids_missing: list[int]
    page_ids_used: list[int]
    page_ids_rejected: list[int]
    page_ids_missing: list[int]
    ignored_ids: list[int]
    page_shift_mm: float | None
    max_corner_shift_mm: float | None
    checked_box_mm: list[float]
    corrected_corners_mm: list[list[float]]
    envelope_mm: dict | None
    page_size_mm: list[float]
    offset_mm: list[float]
    machine: str
    limits: dict
    homography_px_to_mm: list[list[float]] | None
    detector: str | None = None
    schema: str = SCHEMA

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def correct_points(self, points: Sequence[Sequence[float]]) -> list[tuple[float, float]]:
        """Nominal machine points -> corrected machine points.  Raises on a refused alignment."""
        if not self.ok or self.se2 is None:
            raise RuntimeError("alignment was refused - do not correct: " + "; ".join(self.reasons))
        return self.se2.apply_all(points)

    def to_dict(self) -> dict:
        d = {f.name: getattr(self, f.name) for f in fields(self)}
        d["se2"] = self.se2.to_dict() if self.se2 is not None else None
        return json.loads(json.dumps(d))  # deep copy with plain JSON types (tuples -> lists)

    @staticmethod
    def from_dict(d: dict) -> "PaperAlignment":
        if d.get("schema") != SCHEMA:
            raise ValueError(f"unsupported paper alignment schema {d.get('schema')!r} (expected {SCHEMA!r})")
        names = [f.name for f in fields(PaperAlignment)]
        missing = [n for n in names if n not in d]
        unknown = sorted(set(d) - set(names))
        if missing or unknown:
            raise ValueError(f"paper alignment JSON: missing {missing}, unknown {unknown}")
        if d["status"] not in ("ok", "refused"):
            raise ValueError(f"status must be 'ok' or 'refused' (got {d['status']!r})")
        kw = dict(d)
        kw["se2"] = SE2.from_dict(d["se2"]) if d["se2"] is not None else None
        return PaperAlignment(**kw)

    def summary_lines(self) -> list[str]:
        """Short human-readable report (used by the CLI)."""
        out = [f"status: {self.status}"]
        if self.se2 is not None:
            out.append(f"transform (nominal -> measured, machine frame): rotation {self.se2.theta_deg:+.3f} deg, "
                       f"tx {self.se2.tx_mm:+.3f} mm, ty {self.se2.ty_mm:+.3f} mm")
        if self.page_shift_mm is not None:
            out.append(f"page centre moves {self.page_shift_mm:.2f} mm, worst checked corner "
                       f"{self.max_corner_shift_mm:.2f} mm")
        for label, st in (("bed homography", self.bed_residuals), ("paper fit", self.paper_residuals)):
            if st.get("n"):
                out.append(f"{label}: n={st['n']} rms {st['rms']:.3f} mm, p95 {st['p95']:.3f} mm, "
                           f"max {st['max']:.3f} mm")
        out.append(f"bed fiducials used {self.bed_ids_used} missing {self.bed_ids_missing}; page markers used "
                   f"{self.page_ids_used} rejected {self.page_ids_rejected} missing {self.page_ids_missing}")
        out += [f"refused: {r}" for r in self.reasons]
        out += [f"warning: {w}" for w in self.warnings]
        return out


# -------------------------------------------------------------- alignment
def _spread_minor_mm(pts: Sequence[tuple[float, float]]) -> float:
    """Standard deviation along the weakest direction (0 for collinear points)."""
    n = len(pts)
    mx = sum(p[0] for p in pts) / n
    my = sum(p[1] for p in pts) / n
    sxx = sum((p[0] - mx) ** 2 for p in pts) / n
    syy = sum((p[1] - my) ** 2 for p in pts) / n
    sxy = sum((p[0] - mx) * (p[1] - my) for p in pts) / n
    tr, det = sxx + syy, sxx * syy - sxy * sxy
    lam = tr / 2 - math.sqrt(max(0.0, tr * tr / 4 - det))
    return math.sqrt(max(0.0, lam))


def _inside_convex(p, hull) -> bool:
    if len(hull) < 3:
        return False
    sign = 0
    for i in range(len(hull)):
        a, b = hull[i], hull[(i + 1) % len(hull)]
        cr = (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0])
        if abs(cr) < 1e-12:
            continue
        s = 1 if cr > 0 else -1
        if sign and s != sign:
            return False
        sign = s
    return True


def _r(v: float, nd: int = 6) -> float:
    return float(round(v, nd))


def _rstats(st: dict) -> dict:
    return {k: (v if v is None or k == "n" else _r(v)) for k, v in st.items()}


def align_paper(markers_px: Sequence[Marker], bed_fiducials: Sequence[BedFiducial], page_layout: PageLayout | None,
                profile: MachineProfile, *, page_size: tuple[float, float], offset: tuple[float, float] = (0.0, 0.0),
                limits: AlignLimits | None = None, content_box: Sequence[float] | None = None) -> PaperAlignment:
    """Detected markers (photo px) + bed fiducials (machine mm) -> :class:`PaperAlignment`.

    ``page_layout`` says where the 4 page markers are printed (``None``: the
    default 18 mm markers 8 mm from the edge of a ``page_size`` sheet).
    ``offset`` is the same page-space offset the G-code compile uses.
    ``content_box`` (page mm ``x0, y0, x1, y1``; default: the whole page) is
    the region whose corrected corners must stay inside the soft limits - pass
    the box that bounds all ink when the page itself fills the envelope.

    Raises ``ValueError`` only for invalid *configuration* (duplicate or
    clashing ids, bad sizes); every photo-dependent problem gives a refused
    result with reasons."""
    limits = limits or AlignLimits()
    validate_fiducials(bed_fiducials)
    pw, ph = float(page_size[0]), float(page_size[1])
    if not (math.isfinite(pw) and math.isfinite(ph) and pw > 0 and ph > 0):
        raise ValueError(f"bad page size {page_size}")
    layout = page_layout or PageLayout(width=pw, height=ph)
    if abs(layout.width - pw) > 1e-6 or abs(layout.height - ph) > 1e-6:
        raise ValueError(f"page layout is {layout.width} x {layout.height} mm but page_size is {pw} x {ph} mm")
    ox, oy = float(offset[0]), float(offset[1])
    if not (math.isfinite(ox) and math.isfinite(oy)):
        raise ValueError(f"bad offset {offset}")
    box = [0.0, 0.0, pw, ph] if content_box is None else [float(v) for v in content_box]
    if len(box) != 4 or not all(math.isfinite(v) for v in box) or box[0] >= box[2] or box[1] >= box[3]:
        raise ValueError(f"content box must be x0,y0,x1,y1 with x0 < x1 and y0 < y1 (got {content_box})")

    reasons: list[str] = []
    warnings: list[str] = []
    fid = {f.id: f for f in bed_fiducials}
    counts: dict[int, int] = {}
    for m in markers_px:
        counts[m.id] = counts.get(m.id, 0) + 1
    dups = sorted(i for i, n in counts.items() if n > 1)
    if dups:
        reasons.append(f"marker ids {dups} were detected more than once - the photo is ambiguous")
    bed = sorted((m for m in markers_px if m.id in fid and counts[m.id] == 1), key=lambda m: m.id)
    page = sorted((m for m in markers_px if m.id in PAGE_IDS and counts[m.id] == 1), key=lambda m: m.id)
    ignored = sorted({m.id for m in markers_px if m.id not in fid and m.id not in PAGE_IDS})
    try:
        env = Envelope.from_profile(profile)
        env_d = {"x_min": env.x_min, "x_max": env.x_max, "y_min": env.y_min, "y_max": env.y_max}
    except SoftLimitError as exc:
        env, env_d = None, None
        reasons.append(str(exc))
    xf = PageToMachine.from_profile(profile.coords, pw, ph, (ox, oy))

    res = PaperAlignment(
        status="refused", reasons=reasons, warnings=warnings, se2=None,
        bed_residuals=residual_stats([]), paper_residuals=residual_stats([]), marker_residuals=[],
        bed_ids_used=[m.id for m in bed], bed_ids_missing=sorted(set(fid) - {m.id for m in bed}),
        page_ids_used=[], page_ids_rejected=[], page_ids_missing=sorted(set(PAGE_IDS) - {m.id for m in page}),
        ignored_ids=ignored, page_shift_mm=None, max_corner_shift_mm=None, checked_box_mm=box,
        corrected_corners_mm=[], envelope_mm=env_d, page_size_mm=[pw, ph], offset_mm=[ox, oy],
        machine=profile.key, limits=limits.to_dict(), homography_px_to_mm=None)

    # 1. photo px -> machine mm from the bed fiducial centres
    if len(bed) < limits.min_bed_fiducials:
        reasons.append(f"found {len(bed)} of {len(fid)} bed fiducials {[m.id for m in bed]}; need >= "
                       f"{limits.min_bed_fiducials} (missing {res.bed_ids_missing})")
        return res
    src = [marker_centre(m) for m in bed]
    dst = [(fid[m.id].x_mm, fid[m.id].y_mm) for m in bed]
    spread = _spread_minor_mm(dst)
    if spread < limits.min_fiducial_spread_mm:
        reasons.append(f"the bed fiducials {[m.id for m in bed]} are nearly collinear (spread {spread:.1f} mm < "
                       f"{limits.min_fiducial_spread_mm:g} mm); glue them all around the bed")
        return res
    try:
        H = find_homography(src, dst)
        bed_err = reprojection_errors(H, src, dst)
        if not all(math.isfinite(e) for e in bed_err):
            raise ValueError("non-finite reprojection")
    except (ValueError, ZeroDivisionError) as exc:
        reasons.append(f"bed homography failed: {exc}")
        return res
    res.homography_px_to_mm = [[float(f"{v:.12g}") for v in row] for row in H]
    res.bed_residuals = _rstats(residual_stats(bed_err))
    res.marker_residuals = [{"id": m.id, "kind": "bed", "residual_mm": _r(e), "inlier": True}
                            for m, e in zip(bed, bed_err)]
    if len(bed) == 4:
        warnings.append("only 4 bed fiducials: the homography has no redundancy, so its residuals are 0 by "
                        "construction and a moved fiducial cannot be noticed; glue 6-8")
    if res.bed_residuals["p95"] > limits.bed_p95_mm:
        worst = max(zip(bed_err, (m.id for m in bed)))
        reasons.append(f"bed homography p95 {res.bed_residuals['p95']:.3f} mm > {limits.bed_p95_mm:g} mm (worst: "
                       f"fiducial {worst[1]}, {worst[0]:.2f} mm) - a fiducial moved, its position is wrong in the "
                       "file, or the bed is not flat")

    # 2. page markers -> machine mm, nominal page -> machine mm, rigid fit
    if len(page) < limits.min_page_markers:
        reasons.append(f"found {len(page)} of 4 page markers {[m.id for m in page]}; need >= "
                       f"{limits.min_page_markers} (missing {res.page_ids_missing})")
        return res
    # Marker *centres* (diagonal intersections), not corners: a threshold that is not exactly mid-grey grows or
    # shrinks the detected dark square, which moves every corner outwards / inwards but leaves the centre put.
    hull = _hull(src)
    nominal, measured, groups = [], [], []
    for m in page:
        mx, my = layout.marker_origin(m.id)
        nominal.append(xf((mx + layout.size / 2, my + layout.size / 2)))
        measured.append(apply(H, marker_centre(m)))
        groups.append(m.id)
        if not _inside_convex(marker_centre(m), hull):
            warnings.append(f"page marker {m.id} lies outside the bed fiducials' hull in the photo: its position "
                            "is extrapolated (less accurate); place fiducials around the whole paper")
    try:
        rf = fit_se2_robust(nominal, measured, inlier_mm=limits.inlier_mm, min_inliers=limits.min_page_markers,
                            groups=groups)
    except DegenerateError as exc:
        reasons.append(f"paper fit failed: {exc}")
        return res
    # every check below uses exactly the (rounded) transform that is stored and would be applied
    T = res.se2 = SE2(_r(rf.se2.theta_rad, 12), _r(rf.se2.tx_mm, 9), _r(rf.se2.ty_mm, 9))
    res.page_ids_used = sorted(rf.inlier_groups)
    res.page_ids_rejected = sorted(rf.outlier_groups)
    res.paper_residuals = _rstats(rf.stats)
    for m, e in zip(page, rf.residuals):
        res.marker_residuals.append({"id": m.id, "kind": "page", "residual_mm": _r(e),
                                     "inlier": m.id in rf.inlier_groups})
    if not rf.ok:
        reasons.append(f"only {len(rf.inlier_groups)} page markers {res.page_ids_used} agree within "
                       f"{limits.inlier_mm:g} mm (rejected {res.page_ids_rejected}); need >= {limits.min_page_markers} "
                       "- the paper may be curled, or a marker is damaged")
    elif res.page_ids_rejected:
        warnings.append(f"page markers {res.page_ids_rejected} disagree with the others by more than "
                        f"{limits.inlier_mm:g} mm and were ignored")
    p95 = res.paper_residuals["p95"]
    if p95 is not None and p95 > limits.target_p95_mm:
        reasons.append(f"paper fit p95 {p95:.3f} mm > target {limits.target_p95_mm:g} mm - the sheet is not flat, "
                       "the photo is blurred, or the page markers are printed at the wrong scale")
    if abs(T.theta_deg) > limits.max_rotation_deg:
        reasons.append(f"rotation {T.theta_deg:+.2f} deg exceeds +-{limits.max_rotation_deg:g} deg - straighten the "
                       "paper instead of correcting it")
    centre = xf((pw / 2, ph / 2))
    res.page_shift_mm = _r(T.displacement(centre))
    if res.page_shift_mm > limits.max_shift_mm:
        reasons.append(f"page centre moves {res.page_shift_mm:.1f} mm > {limits.max_shift_mm:g} mm - re-place the "
                       "paper instead of correcting it")
    corners = [xf(p) for p in ((box[0], box[1]), (box[2], box[1]), (box[2], box[3]), (box[0], box[3]))]
    moved = T.apply_all(corners)
    res.corrected_corners_mm = [[_r(x), _r(y)] for x, y in moved]
    res.max_corner_shift_mm = _r(max(math.hypot(a[0] - b[0], a[1] - b[1]) for a, b in zip(corners, moved)))
    if env is not None:
        outside = []
        for k, q in enumerate(moved):
            try:
                env.check_xy(q, f"corrected corner {k}")
            except SoftLimitError as exc:
                outside.append(str(exc))
        if outside:
            what = "page" if content_box is None else "content box"
            reasons.append(f"the corrected {what} leaves the soft-limit envelope: " + "; ".join(outside))
    if not reasons:
        res.status = "ok"
    return res
