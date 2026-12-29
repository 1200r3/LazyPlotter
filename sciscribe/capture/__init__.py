"""Phone capture and rectangle-template printing (UI-020).

* :mod:`.qr` - pure-Python QR encoder (SVG / PNG / terminal) for the LAN link;
* :mod:`.imageio` - upload decoding (pure-Python PNG; JPEG etc. via optional OpenCV/Pillow);
* :mod:`.rectify` - 4-marker phone photo -> top-down page image + reprojection error;
* :mod:`.templates` - rectangle templates and typesetting text into their boxes;
* :mod:`.routes` - the ``/cam``, ``/api/v1/capture/*`` and ``/api/v1/templates`` handlers
  (``ROUTES``) mounted by the Web Studio server.
"""
from .imageio import CaptureUnavailable, ImageDecodeError  # noqa: F401
from .qr import qr_encode, qr_matrix, qr_png, qr_svg, qr_terminal  # noqa: F401
from .rectify import MarkerError, rectify_photo  # noqa: F401
from .templates import (  # noqa: F401
    TemplateError,
    TemplateNotFound,
    build_template_document,
    list_templates,
    load_template,
    resolve_template,
    save_template,
    validate_template,
)
