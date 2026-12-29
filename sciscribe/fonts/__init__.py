"""Single-line font system: one 1000-UPM grid for every script."""
from __future__ import annotations

from .glyph import (  # noqa: F401
    ASC_TOP,
    AXIS,
    BASELINE,
    CAP_TOP,
    CJK_BOTTOM,
    CJK_TOP,
    DESC_BOTTOM,
    DIGIT_TOP,
    UPM,
    XHEIGHT_TOP,
    FontStack,
    Glyph,
    GlyphSet,
    missing_glyph,
    script_of,
)
from .latin import latin_set  # noqa: F401


def default_font_stack(include_cjk: bool = True, include_symbols: bool = True,
                       cjk_source: str | None = None) -> FontStack:
    """The out-of-the-box configuration: built-in Latin + STEM symbols + Chinese (Make Me a Hanzi
    stroke order first, bundled Noto skeletons as fallback; ``cjk_source`` / ``SCISCRIBE_CJK_SOURCE``
    = auto | makemeahanzi | noto).  Same as :func:`sciscribe.fonts.sources.resolve_font_stack`
    without external fonts - new code should call that (FONT-030)."""
    from .sources import resolve_font_stack

    return resolve_font_stack(cjk=include_cjk, cjk_source=cjk_source, symbols=include_symbols)
