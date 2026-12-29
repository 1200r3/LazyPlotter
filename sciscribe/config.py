"""Loading of ``machine_profile.json`` and ``style_spec_*.json``."""
from __future__ import annotations

import copy
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_DIR.parent.parent


def find_config(name: str) -> Path:
    """Locate a config file: CWD, then repo root, then packaged defaults."""
    for base in (Path.cwd(), REPO_ROOT, PACKAGE_DIR / "data"):
        p = base / name
        if p.is_file():
            return p
    raise FileNotFoundError(name)


def load_json(path) -> dict:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


@dataclass
class MachineProfile:
    key: str
    data: dict
    pages: list = field(default_factory=list)

    # convenience accessors ------------------------------------------------
    def section(self, name: str) -> dict:
        return self.data.get(name, {})

    @property
    def display_name(self) -> str:
        return self.data.get("display_name", self.key)

    @property
    def protocol(self) -> str:
        return self.data.get("protocol", "grbl_1.1")

    @property
    def coords(self) -> dict:
        return self.section("coordinates")

    @property
    def pen(self) -> dict:
        return self.section("pen_control")

    @property
    def motion(self) -> dict:
        return self.section("motion")

    @property
    def limits(self) -> dict:
        return self.section("limits")

    @property
    def connection(self) -> dict:
        return self.section("connection")

    @property
    def forbid_homing(self) -> bool:
        return bool(self.coords.get("forbid_homing_command", True))

    def with_overrides(self, **sections) -> "MachineProfile":
        data = copy.deepcopy(self.data)
        for sec, vals in sections.items():
            data.setdefault(sec, {}).update(vals)
        return MachineProfile(self.key, data, self.pages)


COMMUNITY_PRESETS = REPO_ROOT / "profiles" / "community_presets.json"


def _all_profiles(data: dict) -> dict:
    """machine_profile.json profiles first, then community presets (never overriding)."""
    profiles = dict(data.get("profiles", {}))
    for cand in (COMMUNITY_PRESETS, PACKAGE_DIR / "data" / "community_presets.json"):
        if cand.is_file():
            for k, v in load_json(cand).get("profiles", {}).items():
                profiles.setdefault(k, v)
            break
    return profiles


def load_machine_profile(path=None, key: str | None = None) -> MachineProfile:
    path = Path(path) if path else find_config("machine_profile.json")
    data = load_json(path)
    key = key or os.environ.get("SCISCRIBE_MACHINE") or data.get("active_profile")
    profiles = _all_profiles(data)
    if key not in profiles:
        raise KeyError(f"machine profile {key!r} not found; available: {sorted(profiles)}")
    return MachineProfile(key, profiles[key], data.get("user_page_presets_from_kenjoy", []))


def list_machine_profiles(path=None) -> dict[str, str]:
    path = Path(path) if path else find_config("machine_profile.json")
    data = load_json(path)
    return {k: v.get("display_name", k) for k, v in _all_profiles(data).items()}


def load_style_spec(path=None) -> dict:
    path = Path(resolve_style(path)) if path else find_config("style_spec_highschool.json")
    return load_json(path)


# Built-in handwriting style presets (same 5-layer pipeline, different habits/amplitudes).
STYLE_PRESET_DIR = PACKAGE_DIR / "data" / "styles"
STYLE_PRESETS = ("highschool_normal", "neat_exam", "rushed_lab", "compact_notes")


def style_presets() -> dict[str, Path]:
    """Preset name -> packaged JSON file, in the canonical order."""
    found = {p.stem: p for p in sorted(STYLE_PRESET_DIR.glob("*.json"))}
    ordered = {k: found.pop(k) for k in STYLE_PRESETS if k in found}
    ordered.update(found)
    return ordered


def resolve_style(style):
    """A preset name (``neat_exam`` ...) -> its packaged JSON path; anything else unchanged.

    An existing file of the same name in the working directory wins, so users
    can still pass their own ``neat_exam`` file; ``default`` / ``highschool`` /
    True keep meaning the (user-editable) style_spec_highschool.json."""
    if isinstance(style, str) and style not in ("default", "highschool") and not Path(style).is_file():
        key = style[:-5] if style.endswith(".json") else style
        path = style_presets().get(key)
        if path is not None:
            return str(path)
    return style
