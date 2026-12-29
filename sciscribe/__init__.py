"""sciscribe - single-line vector typesetting for STEM handwriting and pen plotters.

One millimetre-accurate single-line VectorIR feeds every output:
realistic handwriting SVG/PDF (no hardware needed) and GRBL/Marlin G-code.
"""
__version__ = "0.1.0"

from .ir import DocumentIR, GlyphInstance, PageIR, Stroke  # noqa: E402,F401
