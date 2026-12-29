"""Machine capabilities (HW-010): homing, Z float window, bed fiducials, dry frame.

The existing ``machine_profile.json`` describes *how* to drive a machine (protocol, pen lift, feeds,
soft limits).  This module describes *what the machine can do and what has been measured on it*,
as small dataclasses with explicit units.  Hardware assumptions live here, not in ``layout/``,
``web/`` or ``cli.py``.

Sources, highest precedence first (merged field by field):

1. the optional sidecar file ``machine_capabilities.json`` (found like the other configs: CWD, repo
   root, packaged data), entry ``machines[<profile key>]``.  Absent -> nothing happens;
2. the optional ``capabilities`` section of the profile entry (community presets / user files);
3. conservative defaults derived from the profile (hover == pen_up_z, nothing measured, no fiducials,
   dry frame disabled).

A section given by a higher layer only replaces the fields it names; lists (``fiducials``) are
replaced whole.  Validation is done here (no jsonschema dependency); the JSON Schema
``sciscribe/data/machine_capabilities.schema.json`` documents the same fields and a test keeps the two
in agreement.

Axis convention for Z: "down" (towards the paper) is the direction from ``pen_up_z_mm`` to
``pen_down_z_mm`` of the profile.  On the probed BtWriter (up 0, down 5) a larger Z is lower; on the
Marlin presets (up 4, down 0.6) a smaller Z is lower.  All checks use :func:`z_down_sign`.

Homing is descriptive only: sciscribe never writes ``$H`` or ``G28`` into a job file
(``Homing.sciscribe_issues_homing`` is always ``False``).  If a machine has stock homing, the operator
or the local hardware side runs it from the controller, never sciscribe.
"""
from __future__ import annotations

import copy
import json
import math
import re
from dataclasses import MISSING, dataclass, field, fields
from pathlib import Path

from ..config import MachineProfile, find_config
from ..gcode.compiler import Envelope, SoftLimitError

SCHEMA_VERSION = "1.0.0"
SIDECAR_NAME = "machine_capabilities.json"
SCHEMA_FILE = Path(__file__).resolve().parent.parent / "data" / "machine_capabilities.schema.json"

HOMING_MODES = ("none", "manual_g92", "firmware_auto")
Z_SOURCES = ("hover", "pen_up")
SECTIONS = ("homing", "z_float_window", "bed_fiducials", "dry_frame")
SOURCE_LABELS = ("sidecar", "profile", "default")
# vision/markers.py detect_markers_cv2 uses ArUco DICT_4X4_50 ids 0..3 for the four page corners.
PAGE_MARKER_IDS = (0, 1, 2, 3)
PAGE_MARKER_DICTIONARY = "aruco_4x4_50"


class CapabilityError(ValueError):
    """Malformed capability data (unknown key, wrong type, unreadable sidecar ...)."""


def _f(default=MISSING, *, kind: str, unit: str | None = None, doc: str = "", nullable: bool = False,
       enum: tuple | None = None, const=MISSING, factory=None):
    """A dataclass field whose metadata drives parsing, validation messages and the schema test."""
    md = {"kind": kind, "unit": unit, "doc": doc, "nullable": nullable, "enum": enum}
    if const is not MISSING:
        md["const"] = const
    if factory is not None:
        return field(default_factory=factory, metadata=md)
    if default is MISSING:
        return field(metadata=md)
    return field(default=default, metadata=md)


# ---------------------------------------------------------------------------------------- sections
@dataclass
class Homing:
    """How the work origin is established.  Descriptive only: sciscribe never homes."""

    mode: str = _f("none", kind="string", enum=HOMING_MODES,
                   doc="none = operator places the carriage at the origin by hand; manual_g92 = operator jogs to "
                       "the paper corner and confirms, then the origin is set with G92 (probed BtWriter); "
                       "firmware_auto = the controller has stock homing, run by the operator / local side")
    repeatability_mm: float | None = _f(None, kind="number", unit="mm", nullable=True,
                                        doc="measured origin repeatability (P0); null until measured on the machine")
    repeatability_target_mm: float = _f(0.2, kind="number", unit="mm", doc="P0 acceptance target")
    measured_at: str | None = _f(None, kind="string", nullable=True, doc="ISO-8601 time of the P0 measurement")
    sciscribe_issues_homing: bool = _f(False, kind="boolean", const=False,
                                       doc="always false: sciscribe job files never contain $H or G28")


@dataclass
class ZFloatWindow:
    """Pen-holder spring vs bed: where the pen hovers, touches and writes (Z machines only)."""

    hover_z_mm: float = _f(kind="number", unit="mm",
                           doc="Z for hovering (dry frame); must be strictly on the up side of contact_z_mm")
    contact_z_mm: float = _f(kind="number", unit="mm",
                             doc="Z where the pen tip first touches paper of paper_thickness_mm")
    window_shallow_z_mm: float = _f(kind="number", unit="mm",
                                    doc="end of the writing window nearest the paper surface (least pressure)")
    window_deep_z_mm: float = _f(kind="number", unit="mm",
                                 doc="end of the writing window furthest down (most spring compression allowed)")
    paper_thickness_mm: float | None = _f(None, kind="number", unit="mm", nullable=True,
                                          doc="paper thickness the window was measured with")
    spring_travel_mm: float | None = _f(None, kind="number", unit="mm", nullable=True,
                                        doc="usable compression travel of the pen-holder spring")
    measured_at: str | None = _f(None, kind="string", nullable=True, doc="ISO-8601 time of the P1 measurement")


@dataclass
class Fiducial:
    """One permanent bed marker, in machine (bed) coordinates."""

    id: int = _f(kind="integer", doc="marker id inside the dictionary")
    x_mm: float = _f(kind="number", unit="mm", doc="machine X of the marker centre")
    y_mm: float = _f(kind="number", unit="mm", doc="machine Y of the marker centre")


@dataclass
class BedFiducials:
    """Permanent bed fiducials for SE(2) rigid paper alignment (P2).  Empty by default."""

    dictionary: str = _f(PAGE_MARKER_DICTIONARY, kind="string", doc="marker family, e.g. aruco_4x4_50")
    marker_size_mm: float | None = _f(None, kind="number", unit="mm", nullable=True,
                                      doc="printed marker edge length")
    fiducials: list = _f(kind="array", factory=list, doc="list of {id, x_mm, y_mm}")
    min_count: int = _f(3, kind="integer", doc="markers that must be seen for a rigid fit (>= 2)")
    p95_target_mm: float = _f(1.0, kind="number", unit="mm", doc="95th-percentile alignment error target")
    measured_at: str | None = _f(None, kind="string", nullable=True, doc="ISO-8601 time the positions were measured")


@dataclass
class DryFrame:
    """Optional hover trace of the job's bounding box ("3 秒悬空走框")."""

    enabled: bool = _f(False, kind="boolean",
                       doc="front-ends may offer the frame automatically; `sciscribe dry-frame` works regardless")
    duration_s: float = _f(3.0, kind="number", unit="s", doc="target time for one lap of the frame")
    margin_mm: float = _f(2.0, kind="number", unit="mm", doc="added around the ink bounding box")
    z_source: str = _f("hover", kind="string", enum=Z_SOURCES,
                       doc="hover = z_float_window.hover_z_mm; pen_up = the profile pen_up_z_mm")
    max_feed_mm_min: float | None = _f(None, kind="number", unit="mm/min", nullable=True,
                                       doc="extra feed cap; the profile xy_travel_feed_mm_min always applies")


SECTION_TYPES = {"homing": Homing, "z_float_window": ZFloatWindow, "bed_fiducials": BedFiducials,
                 "dry_frame": DryFrame}


# ---------------------------------------------------------------------------------------- parsing
def _type_name(v) -> str:
    return "null" if v is None else type(v).__name__


def _coerce(f, v, where: str):
    md = f.metadata
    kind = md["kind"]
    if v is None:
        if md["nullable"]:
            return None
        raise CapabilityError(f"{where}: must not be null")
    if kind == "number":
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            raise CapabilityError(f"{where}: expected a finite number, got {_type_name(v)} {v!r}")
        v = float(v)
    elif kind == "integer":
        if isinstance(v, bool) or not isinstance(v, int):
            raise CapabilityError(f"{where}: expected an integer, got {_type_name(v)} {v!r}")
    elif kind == "string":
        if not isinstance(v, str):
            raise CapabilityError(f"{where}: expected a string, got {_type_name(v)} {v!r}")
    elif kind == "boolean":
        if not isinstance(v, bool):
            raise CapabilityError(f"{where}: expected true/false, got {_type_name(v)} {v!r}")
    elif kind == "array":
        if not isinstance(v, list):
            raise CapabilityError(f"{where}: expected a list, got {_type_name(v)}")
        v = [_parse(Fiducial, item, f"{where}[{i}]") for i, item in enumerate(v)]
    if md["enum"] is not None and v not in md["enum"]:
        raise CapabilityError(f"{where}: {v!r} is not one of {list(md['enum'])}")
    if "const" in md and v != md["const"]:
        raise CapabilityError(f"{where}: must be {json.dumps(md['const'])} "
                              f"(sciscribe never issues $H or G28; homing is run by the operator)")
    return v


def _parse(cls, data, where: str, base=None, strict: bool = False):
    """dict -> dataclass ``cls``.  Missing fields: an error when ``strict`` (complete document), else taken
    from ``base`` (overlay) or the field default."""
    if not isinstance(data, dict):
        raise CapabilityError(f"{where}: expected an object, got {_type_name(data)}")
    known = {f.name: f for f in fields(cls)}
    unknown = sorted(set(data) - set(known))
    if unknown:
        raise CapabilityError(f"{where}: unknown key(s) {unknown}; allowed: {sorted(known)}")
    kwargs = {}
    for name, f in known.items():
        if name in data:
            kwargs[name] = _coerce(f, data[name], f"{where}.{name}")
        elif strict:
            raise CapabilityError(f"{where}.{name} is required (a complete capabilities document lists every field)")
        elif base is not None:
            kwargs[name] = copy.deepcopy(getattr(base, name))
        elif f.default is MISSING and f.default_factory is MISSING:
            raise CapabilityError(f"{where}.{name} is required")
    return cls(**kwargs)


def _section_dict(obj) -> dict:
    out = {}
    for f in fields(obj):
        v = getattr(obj, f.name)
        out[f.name] = [_section_dict(x) for x in v] if f.metadata["kind"] == "array" else v
    return out


def _check_schema_version(v, where: str) -> str:
    if not isinstance(v, str) or not re.fullmatch(r"\d+\.\d+\.\d+", v):
        raise CapabilityError(f"{where}: schema_version must be a string like '1.0.0', got {v!r}")
    if v.split(".")[0] != SCHEMA_VERSION.split(".")[0]:
        raise CapabilityError(f"{where}: schema_version {v} is not supported (this sciscribe reads {SCHEMA_VERSION})")
    return v


# ---------------------------------------------------------------------------------------- profile helpers
def has_z_axis(profile: MachineProfile) -> bool:
    """Same decision as gcode.backends.backend_for: z_stepper pens on GRBL/Marlin move a Z axis."""
    return profile.protocol != "ebb" and profile.pen.get("type", "z_stepper") == "z_stepper"


def pen_z(profile: MachineProfile) -> tuple[float, float]:
    """(pen_up_z, pen_down_z) with the same fall-backs as the G-code back-ends."""
    pen = profile.pen
    if profile.protocol.startswith("marlin"):
        return float(pen.get("pen_up_z_mm", 5.0)), float(pen.get("pen_down_z_mm", 0.0))
    return float(pen.get("pen_up_z_mm", 0.0)), float(pen.get("pen_down_z_mm", 5.0))


def z_down_sign(profile: MachineProfile) -> float:
    """+1 if a larger Z is lower (towards the paper), -1 otherwise."""
    up, down = pen_z(profile)
    return 1.0 if down >= up else -1.0


def depth(z: float, profile: MachineProfile) -> float:
    """Signed distance of ``z`` below pen_up_z (positive = towards the paper)."""
    return (z - pen_z(profile)[0]) * z_down_sign(profile)


def default_homing_mode(profile: MachineProfile) -> str:
    coords = profile.coords
    if "g92" in str(coords.get("auto_set_zero_mode", "")).lower():
        return "manual_g92"
    return "firmware_auto" if coords.get("homing_enabled") else "none"


# ---------------------------------------------------------------------------------------- aggregate
@dataclass
class MachineCapabilities:
    """Everything sciscribe knows about one machine's capabilities (one profile key)."""

    profile_key: str = _f(kind="string", doc="machine profile key these capabilities belong to")
    homing: Homing = _f(kind="object", factory=Homing)
    z_float_window: ZFloatWindow | None = _f(None, kind="object", nullable=True,
                                             doc="null on machines without a Z pen lift (servo, EBB)")
    bed_fiducials: BedFiducials = _f(kind="object", factory=BedFiducials)
    dry_frame: DryFrame = _f(kind="object", factory=DryFrame)
    schema_version: str = _f(SCHEMA_VERSION, kind="string")

    # -- serialisation --------------------------------------------------------------------------
    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "profile_key": self.profile_key,
            "homing": _section_dict(self.homing),
            "z_float_window": None if self.z_float_window is None else _section_dict(self.z_float_window),
            "bed_fiducials": _section_dict(self.bed_fiducials),
            "dry_frame": _section_dict(self.dry_frame),
        }

    @staticmethod
    def from_dict(data: dict, base: "MachineCapabilities | None" = None,
                  where: str = "capabilities") -> "MachineCapabilities":
        """Parse a full document (``to_dict()`` output).  With ``base`` missing keys come from it."""
        if not isinstance(data, dict):
            raise CapabilityError(f"{where}: expected an object, got {_type_name(data)}")
        allowed = ("schema_version", "profile_key") + SECTIONS
        unknown = sorted(set(data) - set(allowed))
        if unknown:
            raise CapabilityError(f"{where}: unknown key(s) {unknown}; allowed: {list(allowed)}")
        if base is None:
            missing = [k for k in allowed if k not in data]
            if missing:
                raise CapabilityError(f"{where}: missing key(s) {missing} (pass base= to merge a partial document)")
        version = _check_schema_version(data.get("schema_version", SCHEMA_VERSION), f"{where}.schema_version")
        key = data["profile_key"] if "profile_key" in data else base.profile_key
        if not isinstance(key, str) or not key:
            raise CapabilityError(f"{where}.profile_key: expected a non-empty string, got {key!r}")
        if base is not None:
            caps = _overlay(base, {k: data[k] for k in SECTIONS if k in data}, where)
            caps.profile_key, caps.schema_version = key, version
            return caps
        window = data["z_float_window"]
        return MachineCapabilities(
            profile_key=key,
            homing=_parse(Homing, data["homing"], f"{where}.homing", strict=True),
            z_float_window=None if window is None else _parse(ZFloatWindow, window, f"{where}.z_float_window",
                                                              strict=True),
            bed_fiducials=_parse(BedFiducials, data["bed_fiducials"], f"{where}.bed_fiducials", strict=True),
            dry_frame=_parse(DryFrame, data["dry_frame"], f"{where}.dry_frame", strict=True),
            schema_version=version)

    @staticmethod
    def from_profile(profile: MachineProfile, sidecar=None) -> "MachineCapabilities":
        """Resolved capabilities for ``profile`` (see :func:`resolve_capabilities` for ``sidecar``)."""
        return resolve_capabilities(profile, sidecar).caps

    @staticmethod
    def defaults(profile: MachineProfile) -> "MachineCapabilities":
        """Conservative defaults derived from the profile alone: nothing is measured yet."""
        window = None
        if has_z_axis(profile):
            up, down = pen_z(profile)
            window = ZFloatWindow(hover_z_mm=up, contact_z_mm=down, window_shallow_z_mm=down, window_deep_z_mm=down)
        return MachineCapabilities(profile.key, Homing(mode=default_homing_mode(profile)), window,
                                   BedFiducials(), DryFrame())

    # -- validation -----------------------------------------------------------------------------
    def validate(self, profile: MachineProfile) -> list[str]:
        """Problems that make these capabilities unusable with ``profile`` (empty list == OK)."""
        p: list[str] = []
        if self.profile_key != profile.key:
            p.append(f"profile_key {self.profile_key!r} does not match the machine profile {profile.key!r}")
        coords = profile.coords
        h = self.homing
        if h.sciscribe_issues_homing:
            p.append("homing.sciscribe_issues_homing must be false: sciscribe never issues $H or G28")
        if h.mode == "firmware_auto" and not coords.get("homing_enabled"):
            p.append("homing.mode is firmware_auto but the profile says homing_enabled=false")
        if h.repeatability_mm is not None and h.repeatability_mm < 0:
            p.append(f"homing.repeatability_mm must be >= 0, got {h.repeatability_mm}")
        if h.repeatability_target_mm <= 0:
            p.append(f"homing.repeatability_target_mm must be > 0, got {h.repeatability_target_mm}")
        try:
            env = Envelope.from_profile(profile)
        except SoftLimitError as exc:
            p.append(str(exc))
            env = None
        p += self._validate_z(profile, env)
        p += self._validate_fiducials(env)
        d = self.dry_frame
        if not 0 < d.duration_s <= 120:
            p.append(f"dry_frame.duration_s must be in (0, 120] s, got {d.duration_s}")
        if d.margin_mm < 0:
            p.append(f"dry_frame.margin_mm must be >= 0, got {d.margin_mm}")
        if d.max_feed_mm_min is not None and d.max_feed_mm_min <= 0:
            p.append(f"dry_frame.max_feed_mm_min must be > 0, got {d.max_feed_mm_min}")
        return p

    def _validate_z(self, profile: MachineProfile, env) -> list[str]:
        w = self.z_float_window
        if not has_z_axis(profile):
            return [] if w is None else [f"z_float_window is set but profile {profile.key!r} has no Z pen lift "
                                         f"(pen type {profile.pen.get('type')!r}, protocol {profile.protocol!r})"]
        if w is None:
            return [f"z_float_window is null but profile {profile.key!r} lifts the pen with a Z axis"]
        p: list[str] = []
        up, down = pen_z(profile)
        if env is not None:
            for name in ("hover_z_mm", "contact_z_mm", "window_shallow_z_mm", "window_deep_z_mm"):
                try:
                    env.check_z(getattr(w, name))
                except SoftLimitError as exc:
                    p.append(f"z_float_window.{name}: {exc}")
        dh, dc = depth(w.hover_z_mm, profile), depth(w.contact_z_mm, profile)
        ds, dd = depth(w.window_shallow_z_mm, profile), depth(w.window_deep_z_mm, profile)
        down_txt = "larger Z" if z_down_sign(profile) > 0 else "smaller Z"
        if not dh < dc:
            p.append(f"z_float_window.hover_z_mm {w.hover_z_mm} must be strictly above contact_z_mm {w.contact_z_mm} "
                     f"(down = {down_txt} on this machine): the pen would touch the paper")
        if dh > 0 and w.measured_at is None:
            p.append(f"z_float_window.hover_z_mm {w.hover_z_mm} is below pen_up_z_mm {up} but the window was never "
                     "measured (measured_at is null): measure contact_z_mm first (P1)")
        if not dc <= ds:
            p.append(f"z_float_window.window_shallow_z_mm {w.window_shallow_z_mm} lies above contact_z_mm "
                     f"{w.contact_z_mm}: the pen would not touch the paper there")
        if not ds <= dd:
            p.append(f"z_float_window.window_shallow_z_mm {w.window_shallow_z_mm} lies below window_deep_z_mm "
                     f"{w.window_deep_z_mm}")
        if not ds - 1e-9 <= depth(down, profile) <= dd + 1e-9:
            p.append(f"profile pen_down_z_mm {down} is outside the writing window "
                     f"[{w.window_shallow_z_mm}, {w.window_deep_z_mm}]")
        if w.spring_travel_mm is not None:
            if w.spring_travel_mm < 0:
                p.append(f"z_float_window.spring_travel_mm must be >= 0, got {w.spring_travel_mm}")
            elif dd - dc > w.spring_travel_mm + 1e-9:
                p.append(f"z_float_window.window_deep_z_mm {w.window_deep_z_mm} is {dd - dc:.3f} mm past contact, "
                         f"more than spring_travel_mm {w.spring_travel_mm}")
        if w.paper_thickness_mm is not None and w.paper_thickness_mm < 0:
            p.append(f"z_float_window.paper_thickness_mm must be >= 0, got {w.paper_thickness_mm}")
        return p

    def _validate_fiducials(self, env) -> list[str]:
        b = self.bed_fiducials
        p: list[str] = []
        if b.min_count < 2:
            p.append(f"bed_fiducials.min_count must be >= 2 for an SE(2) rigid fit, got {b.min_count}")
        if b.p95_target_mm <= 0:
            p.append(f"bed_fiducials.p95_target_mm must be > 0, got {b.p95_target_mm}")
        if b.marker_size_mm is not None and b.marker_size_mm <= 0:
            p.append(f"bed_fiducials.marker_size_mm must be > 0, got {b.marker_size_mm}")
        if b.fiducials and len(b.fiducials) < b.min_count:
            p.append(f"bed_fiducials: {len(b.fiducials)} fiducial(s) listed, fewer than min_count {b.min_count}")
        m = re.search(r"_(\d+)$", b.dictionary)
        size = int(m.group(1)) if m else None
        seen: set[int] = set()
        for i, fd in enumerate(b.fiducials):
            where = f"bed_fiducials.fiducials[{i}] (id {fd.id})"
            if fd.id in seen:
                p.append(f"{where}: duplicate id")
            seen.add(fd.id)
            if fd.id < 0 or (size is not None and fd.id >= size):
                p.append(f"{where}: id outside the dictionary {b.dictionary!r}")
            if b.dictionary == PAGE_MARKER_DICTIONARY and fd.id in PAGE_MARKER_IDS:
                p.append(f"{where}: ids {PAGE_MARKER_IDS[0]}..{PAGE_MARKER_IDS[-1]} are the page corner markers "
                         "(vision/markers.py); use other ids for the bed")
            if env is not None:
                try:
                    env.check_xy((fd.x_mm, fd.y_mm), where)
                except SoftLimitError as exc:
                    p.append(str(exc))
        return p


def _overlay(base: MachineCapabilities, data, where: str) -> MachineCapabilities:
    """Apply a partial ``{section: {field: value}}`` overlay on ``base`` (returns a new object)."""
    check_overlay(data, where)
    out = copy.deepcopy(base)
    for name in SECTIONS:
        if name not in data:
            continue
        value = data[name]
        if name == "z_float_window" and value is None:
            out.z_float_window = None
            continue
        setattr(out, name, _parse(SECTION_TYPES[name], value, f"{where}.{name}", getattr(base, name)))
    return out


# ---------------------------------------------------------------------------------------- resolution
@dataclass
class ResolvedCapabilities:
    caps: MachineCapabilities
    sources: dict  # section -> "sidecar" | "profile" | "default"
    sidecar_path: Path | None = None  # the sidecar file that was read (None: none found / not used)
    sidecar_machines: tuple = ()  # every profile key the sidecar has an entry for


def find_sidecar() -> Path | None:
    """The optional ``machine_capabilities.json``: CWD, repo root, packaged data; None if absent."""
    try:
        return find_config(SIDECAR_NAME)
    except FileNotFoundError:
        return None


def load_sidecar(path) -> dict:
    path = Path(path)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        raise CapabilityError(f"capabilities file not found: {path}") from None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CapabilityError(f"{path}: cannot read capabilities JSON: {exc}") from None
    return check_sidecar(data, str(path))


def check_sidecar(data, where: str = SIDECAR_NAME) -> dict:
    if not isinstance(data, dict):
        raise CapabilityError(f"{where}: expected a JSON object, got {_type_name(data)}")
    unknown = sorted(set(data) - {"schema_version", "note", "machines"})
    if unknown:
        raise CapabilityError(f"{where}: unknown key(s) {unknown}; allowed: ['machines', 'note', 'schema_version']")
    if "schema_version" not in data:
        raise CapabilityError(f"{where}: schema_version is required")
    _check_schema_version(data["schema_version"], f"{where}: schema_version")
    if "note" in data and not isinstance(data["note"], str):
        raise CapabilityError(f"{where}: note must be a string")
    machines = data.get("machines")
    if not isinstance(machines, dict):
        raise CapabilityError(f"{where}: 'machines' must be an object keyed by machine profile key")
    for key, entry in machines.items():  # every entry, not only the active machine's: typos surface early
        check_overlay(entry, f"{where}: machines[{key!r}]")
    return data


def check_overlay(data, where: str) -> None:
    """Shape check of a partial overlay (known sections and keys, right types) without merging it."""
    if not isinstance(data, dict):
        raise CapabilityError(f"{where}: expected an object with {list(SECTIONS)}, got {_type_name(data)}")
    unknown = sorted(set(data) - set(SECTIONS))
    if unknown:
        raise CapabilityError(f"{where}: unknown section(s) {unknown}; allowed: {list(SECTIONS)}")
    for name, value in data.items():
        if name == "z_float_window" and value is None:
            continue
        cls = SECTION_TYPES[name]
        if not isinstance(value, dict):
            raise CapabilityError(f"{where}.{name}: expected an object, got {_type_name(value)}")
        known = {f.name: f for f in fields(cls)}
        bad = sorted(set(value) - set(known))
        if bad:
            raise CapabilityError(f"{where}.{name}: unknown key(s) {bad}; allowed: {sorted(known)}")
        for k, v in value.items():
            _coerce(known[k], v, f"{where}.{name}.{k}")


def resolve_capabilities(profile: MachineProfile, sidecar=None) -> ResolvedCapabilities:
    """Resolve the capabilities of ``profile``.

    ``sidecar``: ``None`` = search ``machine_capabilities.json`` (CWD, repo root, packaged data; absent is
    fine); ``False`` = ignore any sidecar; a path = read that file (must exist); a dict = sidecar content.
    Raises :class:`CapabilityError` for malformed data (never for a missing optional sidecar).
    """
    caps = MachineCapabilities.defaults(profile)
    sources = {name: "default" for name in SECTIONS}
    section = profile.data.get("capabilities")
    if section is not None:
        where = f"profile {profile.key!r} capabilities"
        caps = _overlay(caps, section, where)
        sources.update({name: "profile" for name in SECTIONS if name in section})
    path = None
    data = None
    if sidecar is None:
        path = find_sidecar()
        data = load_sidecar(path) if path is not None else None
    elif sidecar is False:
        data = None
    elif isinstance(sidecar, dict):
        data = check_sidecar(sidecar, "<sidecar dict>")
    else:
        path = Path(sidecar)
        data = load_sidecar(path)
    machines: tuple = ()
    if data is not None:
        machines = tuple(sorted(data["machines"]))
        entry = data["machines"].get(profile.key)
        if entry is not None:
            caps = _overlay(caps, entry, f"{path or '<sidecar dict>'}: machines[{profile.key!r}]")
            sources.update({name: "sidecar" for name in SECTIONS if name in entry})
    return ResolvedCapabilities(caps, sources, path, machines)


def load_schema() -> dict:
    with open(SCHEMA_FILE, "r", encoding="utf-8") as fh:
        return json.load(fh)
