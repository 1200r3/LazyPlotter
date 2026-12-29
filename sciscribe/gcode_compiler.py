"""Backwards-compatible facade: ``from sciscribe.gcode_compiler import compile_page``."""
from .gcode import *  # noqa: F401,F403
from .gcode import compile_document, compile_page  # noqa: F401
