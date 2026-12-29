"""Local Web Studio (UI-010): ``sciscribe serve``.

Zero build step, standard library only: :mod:`sciscribe.web.server` is a
``ThreadingHTTPServer`` that serves the single-page Studio from
``sciscribe/web/static/`` and the frozen REST API of
``contracts/web-api/README.md`` (``/api/v1/...``); :mod:`sciscribe.web.api`
validates requests and calls the real engine (layout, style deformer, SVG/PDF,
G-code/EBB compiler, simulator, GIF, replay player).  The machine console only
ever talks to the in-process mock controllers.
"""
from .server import make_server, run_server  # noqa: F401
