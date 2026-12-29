"""Pluggable font sources (FONT-030): the single entry point to every glyph provider.

Typesetting, math, chemistry labels, the style tools and the Web Studio get
their glyphs from a :class:`~sciscribe.fonts.glyph.FontStack` built by
:func:`resolve_font_stack` - nothing else assembles a stack, and no caller
assumes a particular built-in font::

    stack = resolve_font_stack(settings)           # RenderSettings: cjk, cjk_source, fonts
    stack = resolve_font_stack(fonts=["my.gfont"])  # keywords work too

Priority (first match wins)::

    external files (``--font`` / Studio ``fonts``), in the order given
    -> default providers: built-in Latin, built-in STEM symbols,
       Chinese (Make Me a Hanzi stroke order, then the Noto skeleton set)

The built-in single-line font, the stroke-order data and the skeleton set
are only the out-of-the-box *default configuration*: external single-line or
outline fonts (``.jhf .svg .gfont .tfont .slfont .ttf .otf .ttc``, Make Me a
Hanzi ``graphics.txt`` / ``*.jsonl.gz``, ``sciscribe.cjk_strokes/1`` JSON)
override them glyph by glyph, and :func:`register_default_provider` can add or
replace default providers.

Provenance: every glyph carries ``Glyph.source``.  Glyphs of external files
are re-tagged with their source id (``file:<file name>``) so two files can
never be confused; built-in tags map to the sources below
(:func:`source_for_tag`).  The layout records the tag on every placed
:class:`~sciscribe.ir.GlyphInstance`, and :func:`font_source_stats` reports
how many glyphs each source drew and how many were missing.

Current stack: while a :class:`~sciscribe.layout.engine.LayoutEngine` lays a
document out it activates its stack with :func:`using_font_stack`; code that
draws text outside the engine's own glyph path (``\\struct`` atom labels in
:mod:`sciscribe.chemistry.skeletal`) asks :func:`label_glyph`.  The current
stack lives in a :class:`contextvars.ContextVar`, so threads (the Web Studio
is a threading HTTP server) never see each other's stack; outside a layout it
is ``None`` and the built-in Latin set is used, exactly as before FONT-030.

Font directory (Web Studio): only files directly inside ``$SCISCRIBE_FONT_DIR``
(default ``~/.sciscribe/fonts``) are offered, by id, never by path - see
:func:`font_dir_sources`, :func:`resolve_font_ids` and :func:`save_font_file`.
"""
from __future__ import annotations

import contextlib
import contextvars
import os
import re
import threading
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Iterable

from .glyph import FontStack, Glyph, GlyphSet, script_of

BUILTIN = "builtin"    # 内置：本项目自带，MIT
BUNDLED = "bundled"    # 随附第三方数据：独立许可，单独目录
EXTERNAL = "external"  # 外部文件：用户提供
CATEGORY_LABELS = {BUILTIN: "内置", BUNDLED: "随附第三方数据", EXTERNAL: "外部文件"}

FONT_DIR_ENV = "SCISCRIBE_FONT_DIR"
MAX_FONT_FILE_BYTES = 64 * 1024 * 1024  # files in the font directory (CJK .ttc fonts reach ~30 MB)
MAX_UPLOAD_BYTES = 15 * 1024 * 1024     # one uploaded font (same limit as the Studio's photo upload)
MAX_DIR_ENTRIES = 200                   # font files listed from the font directory
MAX_REQUEST_FONTS = 8                   # external fonts one render request may stack
MAX_NAME = 120


# ======================================================================= formats
@dataclass(frozen=True)
class FontFormat:
    key: str          # ".jhf", ".jsonl.gz", "graphics.txt" ...
    name: str
    kind: str         # single-line | outline | medians | skeleton
    note: str = ""

    def to_dict(self) -> dict:
        return {"key": self.key, "name": self.name, "kind": self.kind, "note": self.note}


SUPPORTED_FORMATS: tuple[FontFormat, ...] = (
    FontFormat(".jhf", "Hershey JHF", "single-line", "classic plotter vector fonts"),
    FontFormat(".svg", "SVG font", "single-line",
               "<font><glyph d=...>; EMS / Hershey Text families (AxiDraw, Inkscape)"),
    FontFormat(".gfont", "KDraw / 奎享 gfont", "single-line",
               "plain 'enjoy' container (encrypted v5-v9 files are refused, never decrypted); legacy sciscribe JSON"),
    FontFormat(".tfont", "TFONT trajectory font", "single-line", "open indexed binary (CNCDraw layout)"),
    FontFormat(".slfont", "sciscribe slfont", "single-line", "indexed binary, O(1) glyph access"),
    FontFormat(".ttf", "TrueType", "outline", "converted to centre-lines on demand"),
    FontFormat(".otf", "OpenType (CFF)", "outline", "converted to centre-lines on demand"),
    FontFormat(".ttc", "TrueType collection", "outline", "first face; converted to centre-lines on demand"),
    FontFormat("graphics.txt", "Make Me a Hanzi graphics.txt", "medians", "stroke order + direction (medians)"),
    FontFormat(".jsonl.gz", "Make Me a Hanzi medians pack", "medians", "gzip JSON lines, like the bundled pack"),
    FontFormat(".json", "sciscribe.cjk_strokes/1", "skeleton", "CJK centre-line JSON (tools/build_demo_cjk.py)"),
)
PLANNED_FORMATS: tuple[FontFormat, ...] = (
    FontFormat(".shx", "AutoCAD SHX shape font", "single-line", "planned"),
    FontFormat(".chr", "Borland CHR stroke font", "single-line", "planned"),
    FontFormat(".woff", "WOFF / WOFF2", "outline", "planned (zlib / brotli unwrap, then like .ttf/.otf)"),
    FontFormat("otf-svg", "OpenType-SVG single-line", "single-line",
               "planned: open-path SVG glyphs (e.g. Relief SingleLine)"),
)
PLANNED_FEATURES = (
    "per-source scale / baseline / advance calibration",
    "per-script routing (use a source only for Latin, CJK, symbols ...)",
    "Studio font upload (server-side validator ready: save_font_file; endpoint awaits the contract amendment)",
)
UPLOAD_EXTENSIONS = (".jhf", ".svg", ".gfont", ".tfont", ".slfont", ".ttf", ".otf", ".ttc")


def format_of(name: str) -> FontFormat | None:
    """The supported format of a file name (same dispatch as ``external.load_external_font``), or None."""
    low = name.lower()
    by_key = {f.key: f for f in SUPPORTED_FORMATS}
    if name.endswith(".jsonl.gz"):
        return by_key[".jsonl.gz"]
    ext = os.path.splitext(low)[1]
    if ext in by_key:
        return by_key[ext]
    if name.startswith("graphics") and ext == ".txt":
        return by_key["graphics.txt"]
    return None


def font_formats() -> dict:
    """``{"supported": [...], "planned": [...], "planned_features": [...]}`` (Studio ``meta.font_formats``)."""
    return {"supported": [f.to_dict() for f in SUPPORTED_FORMATS],
            "planned": [f.to_dict() for f in PLANNED_FORMATS],
            "planned_features": list(PLANNED_FEATURES)}


# ======================================================================= sources
@dataclass
class FontSource:
    """One glyph provider: built-in, bundled third-party data, or an external file."""

    id: str
    name: str
    category: str                   # builtin | bundled | external
    format: str
    license: str = ""
    path: str | None = None         # repo-relative for built-in / bundled data; the real path for files
    scripts: tuple[str, ...] = ()   # writing systems covered (glyph.script_of categories)
    tags: tuple[str, ...] = ()      # Glyph.source values it stamps ("prefix*" = startswith)
    note: str = ""
    available: bool = True
    error: str | None = None
    counter: Callable[[], int | None] | None = field(default=None, repr=False, compare=False)
    _count: int | None = field(default=None, repr=False, compare=False)
    _counted: bool = field(default=False, repr=False, compare=False)

    def glyph_count(self) -> int | None:
        """Number of glyphs (computed lazily, cached; None when unknown or unreadable)."""
        if not self._counted:
            self._counted = True
            try:
                self._count = self.counter() if self.counter else None
            except Exception as exc:  # noqa: BLE001 - a broken file must not break a listing
                self._count, self.error = None, short_error(exc)
        return self._count

    def matches(self, tag: str) -> bool:
        return any(tag.startswith(t[:-1]) if t.endswith("*") else tag == t for t in self.tags)

    def to_dict(self, count: bool = True) -> dict:
        """Public description: no local paths (file sources show their file name only)."""
        d = {"id": self.id, "name": self.name, "category": self.category,
             "category_label": CATEGORY_LABELS.get(self.category, self.category), "format": self.format,
             "license": self.license, "scripts": list(self.scripts), "available": self.available}
        if self.category != EXTERNAL and self.path:
            d["path"] = self.path
        if self.category == EXTERNAL and self.path:
            d["file"] = Path(self.path).name
        if count:
            d["glyphs"] = self.glyph_count()
        if self.note:
            d["note"] = self.note
        if self.error:
            d["error"] = self.error
        return d


def short_error(exc: BaseException) -> str:
    msg = str(exc).split("\n")[0]
    msg = re.sub(r"(?:[A-Za-z]:)?[\\/][^\s'\"]*[\\/]([^\\/\s'\"]+)", r"\1", msg)  # never leak directories
    return f"{type(exc).__name__}: {msg}"[:200]


def _latin_count():
    from .latin import latin_set

    return len(latin_set())


def _supsub_count() -> int:
    from .supsub import supsub_set

    return glyph_count_of(supsub_set())


def _symbol_count():
    from .symbols import load_symbol_table

    return len(load_symbol_table()["symbols"])


def _hanzi_count():
    from .cjk import hanzi_cjk_set

    gs = hanzi_cjk_set()
    return None if gs is None else int(gs.meta.get("count", 0)) or None


def _demo_count():
    from .cjk import demo_cjk_set

    gs = demo_cjk_set()
    return None if gs is None else len(gs)


def builtin_sources() -> list[FontSource]:
    """The default configuration (built-in + bundled), highest priority first."""
    from .cjk import DEMO_NAME, HANZI_PACK, _data_candidates, hanzi_data_candidates

    hz = any(p.is_file() for p in hanzi_data_candidates())  # (no parsing: listing must stay cheap)
    demo = any(p.is_file() for p in _data_candidates())
    return [
        FontSource("builtin-latin", "sciscribe 内置单线拉丁字母与数字 / built-in single-line Latin", BUILTIN,
                   "pathdsl", "MIT", "src/sciscribe/fonts/latin.py", ("latin", "digit", "punct"),
                   ("builtin-latin",), "hand-authored student print hand", counter=_latin_count),
        FontSource("stem-symbols", "sciscribe 内置 STEM 符号库 / built-in STEM symbols", BUILTIN, "json",
                   "MIT", "src/sciscribe/fonts/stem_symbols.json", ("symbol", "greek", "cjk_punct"),
                   ("stem-symbols",), "math, physics and chemistry symbols, Greek, full-width punctuation",
                   counter=_symbol_count),
        FontSource("unicode-supsub", "Unicode 上标/下标数字 / superscript and subscript digits", BUILTIN,
                   "generated", "MIT", "src/sciscribe/fonts/supsub.py", ("digit",), ("unicode-supsub",),
                   "² ³ ⁻ ₂ ... built from the Latin digits at 0.62", counter=_supsub_count),
        FontSource("makemeahanzi", "Make Me a Hanzi 笔顺中线 / stroke-order medians", BUNDLED,
                   "makemeahanzi-medians (.jsonl.gz)", "Arphic-1999 (APL)",
                   f"src/sciscribe/data/third_party/makemeahanzi/{HANZI_PACK}", ("cjk",), ("makemeahanzi",),
                   "default Chinese source: real stroke order and direction", available=hz,
                   counter=_hanzi_count),
        FontSource("noto-skeleton", "Noto Sans CJK 骨架（演示集）/ Noto CJK skeletons", BUNDLED,
                   "sciscribe.cjk_strokes/1 (.json)", "OFL-1.1", f"src/sciscribe/data/{DEMO_NAME}",
                   ("cjk", "cjk_punct"), ("centre-lines*",),
                   "centre-lines of Noto Sans CJK; fallback for characters the stroke-order data lacks",
                   available=demo, counter=_demo_count),
    ]


# glyphs the engine constructs itself (not from a font file)
GENERATED_SOURCES = (
    FontSource("organic", "键线式生成器 / \\struct skeletal formulas", BUILTIN, "generated", "MIT",
               "src/sciscribe/chemistry/skeletal.py", ("symbol",), ("organic",),
               "atom labels drawn from the current font stack"),
    FontSource("mathtex", "数学构件 / constructed math marks", BUILTIN, "generated", "MIT",
               "src/sciscribe/mathtex/typeset.py", ("symbol",), ("mathtex:*",)),
)


def source_for_tag(tag: str) -> FontSource:
    """The source a ``Glyph.source`` tag belongs to (unknown tags get an ``unknown`` stub)."""
    tag = tag or ""
    for src in builtin_sources() + list(GENERATED_SOURCES):
        if src.matches(tag):
            return src
    if tag.startswith("file:"):
        name = tag[5:].split("#", 1)[0]
        fmt = format_of(name)
        return FontSource(tag, name, EXTERNAL, fmt.key if fmt else "?", "user-supplied", None,
                          tags=(tag,), note="external font file")
    return FontSource(tag or "unknown", tag or "unknown", "unknown", "?", "", tags=(tag,))


# ======================================================================= external files
class SourcedGlyphSet(GlyphSet):
    """An external glyph set whose glyphs all carry ``Glyph.source == source.id``."""

    def __init__(self, inner: GlyphSet, source: FontSource):
        super().__init__(inner.name, loader=self._load)
        self.inner = inner
        self.source = source
        self.meta = dict(getattr(inner, "meta", None) or {}, source_id=source.id)
        if getattr(inner, "available", None) is not None:
            self.available = inner.available

    def _load(self, ch: str) -> Glyph | None:
        g = self.inner.get(ch)
        return None if g is None else replace(g, source=self.source.id)

    def chars(self) -> list[str]:
        avail = getattr(self.inner, "available", None)
        return sorted(avail) if avail is not None else self.inner.chars()


def glyph_count_of(gs: GlyphSet) -> int | None:
    inner = getattr(gs, "inner", gs)
    avail = getattr(inner, "available", None)
    if avail is not None:
        return len(avail)
    meta = getattr(inner, "meta", None) or {}
    for key in ("glyphs", "count"):
        if isinstance(meta.get(key), int):
            return meta[key]
    return len(inner) or None


def scripts_of(gs: GlyphSet) -> tuple[str, ...]:
    """Writing systems covered by a glyph set whose characters are known (most glyphs first)."""
    inner = getattr(gs, "inner", gs)
    avail = getattr(inner, "available", None)
    chars = avail if avail is not None else inner.chars()
    if not chars:
        meta = getattr(inner, "meta", None) or {}
        return tuple(meta.get("scripts", ()))
    return tuple(k for k, _ in Counter(script_of(c) for c in chars).most_common())


def file_source(path, source_id: str | None = None) -> FontSource:
    """Describe an external font file (nothing is parsed until a count is asked for)."""
    p = Path(path)
    fmt = format_of(p.name)
    sid = source_id or f"file:{p.name}"
    src = FontSource(sid, p.name, EXTERNAL, fmt.key if fmt else "?", "user-supplied (see the font's own licence)",
                     str(p), tags=(sid,), note=fmt.name if fmt else "unsupported format",
                     available=fmt is not None and p.is_file())

    def count():
        gs = _cached_load(p)
        src.scripts = scripts_of(gs)
        return glyph_count_of(gs)

    src.counter = count
    return src


_LOAD_CACHE: dict = {}
_LOAD_LOCK = threading.Lock()


def _cached_load(p: Path) -> GlyphSet:
    """Parsed font file, cached by (path, mtime, size) - the Studio lists the same directory often."""
    from .external import load_external_font

    st = p.stat()
    key = (str(p.resolve()), st.st_mtime_ns, st.st_size)
    with _LOAD_LOCK:
        hit = _LOAD_CACHE.get(key)
    if hit is None:
        hit = load_external_font(p)
        with _LOAD_LOCK:
            if len(_LOAD_CACHE) > 32:
                _LOAD_CACHE.clear()
            _LOAD_CACHE[key] = hit
    return hit


def load_font_file(path, source_id: str | None = None) -> SourcedGlyphSet:
    """Load one external font file as a re-tagged glyph set (raises like ``load_external_font``)."""
    p = Path(path)
    src = file_source(p, source_id)
    gs = _cached_load(p)  # parsed once per (path, mtime, size): the Studio re-renders on every edit
    src.counter = lambda: glyph_count_of(gs)
    return SourcedGlyphSet(gs, src)


# ======================================================================= the stack
@dataclass
class StackOptions:
    cjk: bool = True
    cjk_source: str | None = None
    symbols: bool = True


def _latin_provider(opts: StackOptions) -> list[GlyphSet]:
    from .latin import latin_set

    return [latin_set()]


def _symbol_provider(opts: StackOptions) -> list[GlyphSet]:
    if not opts.symbols:
        return []
    from .symbols import symbol_set

    return [symbol_set()]


def _supsub_provider(opts: StackOptions) -> list[GlyphSet]:
    from .supsub import supsub_set  # QA5 M5: cm² 10⁻³ H₂O - after the symbol table, which wins

    return [supsub_set()]


def _cjk_provider(opts: StackOptions) -> list[GlyphSet]:
    if not opts.cjk:
        return []
    from .cjk import cjk_glyph_sets

    return cjk_glyph_sets(opts.cjk_source)


_PROVIDERS: list[tuple[str, Callable[[StackOptions], list[GlyphSet]]]] = [
    ("latin", _latin_provider), ("symbols", _symbol_provider), ("supsub", _supsub_provider), ("cjk", _cjk_provider)]


def default_providers() -> list[str]:
    return [name for name, _ in _PROVIDERS]


def register_default_provider(name: str, factory: Callable[[StackOptions], list[GlyphSet]],
                              before: str | None = None, replace_existing: bool = False) -> None:
    """Add (or with ``replace_existing`` swap) a provider of the default configuration.

    ``factory(StackOptions) -> [GlyphSet, ...]``; ``before`` = name of the provider it goes in front of
    (default: the end, i.e. lowest priority)."""
    names = default_providers()
    if name in names:
        if not replace_existing:
            raise ValueError(f"default font provider {name!r} already registered")
        _PROVIDERS[names.index(name)] = (name, factory)
        return
    idx = names.index(before) if before in names else len(_PROVIDERS)
    _PROVIDERS.insert(idx, (name, factory))


def unregister_default_provider(name: str) -> None:
    _PROVIDERS[:] = [(n, f) for n, f in _PROVIDERS if n != name]


def resolve_font_stack(settings=None, *, cjk: bool | None = None, cjk_source: str | None = None,
                       fonts: Iterable | None = None, symbols: bool = True) -> FontStack:
    """THE way to get a font stack.  ``settings`` (a ``RenderSettings`` or anything with ``cjk``,
    ``cjk_source`` and ``fonts`` attributes) and/or keywords; keywords win.

    External ``fonts`` (paths) come first, in the given order, then the default providers."""
    if settings is not None:
        cjk = getattr(settings, "cjk", True) if cjk is None else cjk
        cjk_source = cjk_source or getattr(settings, "cjk_source", None)
        fonts = getattr(settings, "fonts", None) if fonts is None else fonts
    opts = StackOptions(cjk=True if cjk is None else bool(cjk), cjk_source=cjk_source, symbols=bool(symbols))
    stack = FontStack()
    for _name, factory in list(_PROVIDERS):
        for gs in factory(opts):
            stack.add(gs)
    seen: Counter = Counter()
    loaded = []
    for path in list(fonts or ()):
        if isinstance(path, GlyphSet):  # an already loaded set (plugins, tests)
            loaded.append(path)
            continue
        name = Path(path).name
        seen[name] += 1
        sid = f"file:{name}" + (f"#{seen[name]}" if seen[name] > 1 else "")
        loaded.append(load_font_file(path, sid))
    for gs in reversed(loaded):
        stack.add(gs, first=True)
    return stack


def describe_stack(stack: FontStack) -> list[FontSource]:
    """The sources of a stack's glyph sets, in priority order (overlays of generated glyphs skipped)."""
    from .cjk import demo_cjk_set, hanzi_cjk_set
    from .latin import latin_set
    from .symbols import symbol_set

    builtin = {s.id: s for s in builtin_sources()}
    from .supsub import supsub_set

    ident = {id(latin_set()): "builtin-latin", id(symbol_set()): "stem-symbols", id(supsub_set()): "unicode-supsub"}
    for gs, sid in ((hanzi_cjk_set(), "makemeahanzi"), (demo_cjk_set(), "noto-skeleton")):
        if gs is not None:
            ident[id(gs)] = sid
    out = []
    for gs in stack.sets:
        if getattr(gs, "overlay", None):
            continue
        if isinstance(gs, SourcedGlyphSet):
            out.append(gs.source)
        elif id(gs) in ident:
            out.append(builtin[ident[id(gs)]])
        else:
            out.append(FontSource(f"set:{gs.name}", gs.name, "plugin", "glyph-set",
                                  counter=lambda g=gs: glyph_count_of(g)))
    return out


# ======================================================================= current stack (context)
_ACTIVE: contextvars.ContextVar = contextvars.ContextVar("sciscribe_active_font_stack", default=None)


def active_font_stack() -> FontStack | None:
    """The stack of the layout running in this thread / context (None outside a layout)."""
    return _ACTIVE.get()


@contextlib.contextmanager
def using_font_stack(stack: FontStack | None):
    """Make ``stack`` the current one for the duration of the block (contextvars: per thread)."""
    token = _ACTIVE.set(stack)
    try:
        yield stack
    finally:
        _ACTIVE.reset(token)


def label_glyph(ch: str) -> Glyph | None:
    """Glyph for text drawn outside the engine's glyph path (``\\struct`` atom labels): the current
    stack's glyph, else the built-in Latin one (the behaviour before FONT-030)."""
    from .latin import latin_set

    stack = active_font_stack()
    if stack is not None:
        g = stack.lookup(ch)
        if g is not None and g.source != "placeholder":
            return g
    return latin_set().get(ch)


def uses_builtin_latin(stack: FontStack | None) -> bool:
    """True when the built-in Latin set is the first real glyph set of ``stack`` (the default
    configuration): label glyphs then are the built-in ones and shared caches stay valid."""
    if stack is None:
        return True
    from .latin import latin_set

    lat = latin_set()
    for gs in stack.sets:
        if gs is lat:
            return True
        if not getattr(gs, "overlay", None):
            return False
    return False


_OVERLAY_LOCK = threading.Lock()


def generated_overlay(stack: FontStack, kind: str = "organic") -> GlyphSet:
    """A per-stack glyph set (first in ``stack``) for glyphs generated from that stack's own fonts,
    e.g. ``\\struct`` drawings whose atom labels come from an external font.  It dies with the stack,
    so glyphs drawn with one document's fonts never leak into another document."""
    with _OVERLAY_LOCK:
        for gs in stack.sets:
            if getattr(gs, "overlay", None) == kind:
                return gs
        gs = GlyphSet(f"{kind}:overlay")
        gs.overlay = kind
        stack.add(gs, first=True)
        return gs


# ======================================================================= statistics
def font_source_stats(doc) -> dict:
    """``{"used": [{id, name, category, license, glyphs}, ...], "missing": {"glyphs", "chars"}}``:
    how many placed glyphs each source drew (most first) and what was missing."""
    used: Counter = Counter()
    missing: Counter = Counter()
    for page in doc.pages:
        for g in page.glyphs:
            if g.missing:
                missing[g.char] += 1
            else:
                used[getattr(g, "source", "") or "unknown"] += 1
    by_id: dict[str, dict] = {}
    for tag, n in used.most_common():
        src = source_for_tag(tag)
        entry = by_id.get(src.id)
        if entry is None:
            entry = by_id[src.id] = {"id": src.id, "name": src.name, "category": src.category,
                                     "license": src.license, "glyphs": 0}
        entry["glyphs"] += n
    rows = sorted(by_id.values(), key=lambda e: (-e["glyphs"], e["id"]))
    return {"used": rows, "missing": {"glyphs": sum(missing.values()), "chars": "".join(missing)}}


def format_font_report(stats: dict) -> str:
    """One line for the CLI: ``fonts: makemeahanzi 120, builtin-latin 40; missing 0``."""
    used = ", ".join(f"{e['id']} {e['glyphs']}" for e in stats["used"]) or "-"
    miss = stats["missing"]
    tail = f" ({miss['chars'][:20]})" if miss["glyphs"] else ""
    return f"fonts: {used}; missing {miss['glyphs']}{tail}"


# ======================================================================= font directory (Studio)
_BAD_NAME = re.compile(r"[\x00-\x1f\x7f/\\:*?\"<>|]")


def font_dir() -> Path:
    """``$SCISCRIBE_FONT_DIR``, else ``~/.sciscribe/fonts`` (like ``~/.sciscribe/templates``)."""
    env = os.environ.get(FONT_DIR_ENV)
    return Path(env).expanduser() if env else Path.home() / ".sciscribe" / "fonts"


def font_dir_label() -> str:
    """Where the font directory is, without revealing a local path (for the Studio)."""
    return f"${FONT_DIR_ENV}" if os.environ.get(FONT_DIR_ENV) else "~/.sciscribe/fonts"


def _forbidden_dir(d: Path) -> bool:
    """The font directory may never be (inside) the repository's private ``refs/``."""
    from ..config import REPO_ROOT

    try:
        rd = d.resolve()
    except OSError:
        return True
    for refs in (REPO_ROOT / "refs", REPO_ROOT.parent / "refs"):
        try:
            rd.relative_to(refs.resolve())
            return True
        except (ValueError, OSError):
            continue
    return False


def valid_font_name(name) -> bool:
    """A bare file name of a supported format: no directories, no hidden files, no control characters."""
    return (isinstance(name, str) and 0 < len(name) <= MAX_NAME and not name.startswith(".")
            and not _BAD_NAME.search(name) and name not in (".", "..") and ".." not in name
            and name.strip() == name and format_of(name) is not None)


def _dir_files(directory: Path):
    if _forbidden_dir(directory) or not directory.is_dir():
        return []
    base = directory.resolve()
    out = []
    try:
        entries = sorted(base.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    for p in entries:
        if len(out) >= MAX_DIR_ENTRIES:
            break
        try:
            if p.is_symlink() or not p.is_file() or not valid_font_name(p.name):
                continue
            if p.stat().st_size > MAX_FONT_FILE_BYTES:
                continue
        except OSError:
            continue
        out.append(p)
    return out


def font_dir_sources(directory=None, count: bool = False) -> list[FontSource]:
    """Font files directly inside the font directory (never recursive, never symlinks), as sources
    with ids ``file:<name>``."""
    d = Path(directory) if directory is not None else font_dir()
    srcs = [file_source(p) for p in _dir_files(d)]
    if count:
        for s in srcs:
            s.glyph_count()
    return srcs


class FontIdError(LookupError):
    """A requested font id is not a file of the font directory."""


def resolve_font_ids(ids, directory=None) -> list[Path]:
    """Studio ``fonts`` ids -> paths inside the font directory.  Built-in ids are accepted and
    ignored (they are always in the stack); anything else raises :class:`FontIdError`."""
    if ids is None:
        return []
    if not isinstance(ids, (list, tuple)) or not all(isinstance(i, str) for i in ids):
        raise FontIdError("fonts must be a list of font source ids")
    if len(ids) > MAX_REQUEST_FONTS:
        raise FontIdError(f"at most {MAX_REQUEST_FONTS} fonts per request")
    builtin = {s.id for s in builtin_sources()}
    d = Path(directory) if directory is not None else font_dir()
    files = {p.name: p for p in _dir_files(d)}
    out: list[Path] = []
    for fid in ids:
        if fid in builtin:
            continue
        name = fid[5:] if fid.startswith("file:") else None
        p = files.get(name) if name and valid_font_name(name) else None
        if p is None:
            raise FontIdError(f"unknown font {fid[:80]!r}: not a built-in source or a file of the font directory")
        rp = p.resolve()
        if rp.parent != d.resolve():  # belt and braces: the whitelist above already forbids separators
            raise FontIdError(f"font {fid[:80]!r} escapes the font directory")
        if rp not in out:
            out.append(rp)
    return out


def sanitize_font_name(name: str) -> str:
    """Upload file name -> a safe bare name (letters, digits, CJK, ``._-``) keeping a supported extension."""
    base = Path(str(name or "").replace("\\", "/")).name
    base = re.sub(r"[^\w.\-]+", "_", base, flags=re.UNICODE)
    base = re.sub(r"\.{2,}", ".", base).strip("._-")
    low = base.lower()
    ext = next((e for e in UPLOAD_EXTENSIONS if low.endswith(e)), None)
    if ext is None:
        raise ValueError(f"unsupported font file type; allowed: {' '.join(UPLOAD_EXTENSIONS)}")
    stem = base[: -len(ext)].strip("._-")[:80] or "font"
    return stem + ext


def save_font_file(name: str, data: bytes, directory=None, replace_existing: bool = False) -> FontSource:
    """Validate and store an uploaded font in the font directory (the upload endpoint's back end).

    Size <= 15 MB, extension whitelist, sanitised bare name, the content must parse as that format
    (a few glyphs are decoded), written atomically; an existing file is only replaced on request."""
    from .external import load_external_font

    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ValueError("empty font file")
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError(f"font file is {len(data)} bytes; the limit is {MAX_UPLOAD_BYTES} bytes (15 MB)")
    safe = sanitize_font_name(name)
    d = Path(directory) if directory is not None else font_dir()
    if _forbidden_dir(d):
        raise ValueError("the font directory may not be inside refs/")
    d.mkdir(parents=True, exist_ok=True)
    base = d.resolve()
    target = (base / safe).resolve()
    if target.parent != base:
        raise ValueError("font name escapes the font directory")
    if target.exists() and not replace_existing:
        raise FileExistsError(f"font {safe!r} already exists")
    tmp = base / f".upload-{os.getpid()}-{threading.get_ident()}{Path(safe).suffix}"
    try:
        tmp.write_bytes(bytes(data))
        gs = load_external_font(tmp)  # parses the container / header
        probe = list(getattr(gs, "available", None) or gs.chars() or [])[:3] or ["A", "a", "0", "中"]
        for ch in probe:
            gs.get(ch)  # decode a few glyphs: corrupt glyph data fails here, not at render time
        os.replace(tmp, target)
    except Exception:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    return file_source(target)


# ======================================================================= CLI
def list_font_sources(font_files: Iterable = (), directory=None, count: bool = True) -> list[FontSource]:
    """Everything a render could use: ``--font`` files, the font directory, the default configuration."""
    seen: Counter = Counter()
    files = []
    for path in font_files or ():
        name = Path(path).name
        seen[name] += 1
        files.append(file_source(path, f"file:{name}" + (f"#{seen[name]}" if seen[name] > 1 else "")))
    out = files + font_dir_sources(directory) + builtin_sources()
    if count:
        for s in out:
            s.glyph_count()
    return out


def run_fonts_command(args) -> int:
    """``sciscribe fonts [--font FILE ...] [--json]``."""
    import json

    srcs = list_font_sources(getattr(args, "font", None) or ())
    if getattr(args, "json", False):
        print(json.dumps({"font_dir": font_dir_label(), "sources": [s.to_dict() for s in srcs],
                          "font_formats": font_formats()}, ensure_ascii=False, indent=1))
        return 0
    print("font sources, highest priority first (external files > default configuration):")
    for s in srcs:
        n = s.glyph_count()
        where = Path(s.path).name if (s.category == EXTERNAL and s.path) else (s.path or "")
        flag = "" if s.available and not s.error else f"  [{s.error or 'not available'}]"
        print(f"  {s.id:<22} {CATEGORY_LABELS.get(s.category, s.category):<8} {s.format:<34} "
              f"{'?' if n is None else n:>6} glyphs  {s.license}  {where}{flag}")
    print(f"font directory: {font_dir_label()} ({len(font_dir_sources())} font files)")
    print("supported formats: " + " ".join(f.key for f in SUPPORTED_FORMATS))
    print("planned formats:   " + " ".join(f.key for f in PLANNED_FORMATS))
    return 0
