"""Read-only Web Studio view of the machine capabilities (HW-010).

``GET /api/v1/machine/capabilities[?machine=KEY]`` -> :func:`capabilities_payload`.  The web layer only
forwards the request (``web/api.py`` ``machine_capabilities``); everything machine-specific is here.
Nothing is written and no controller (not even the mock) is opened.  Responses never contain local
paths: the sidecar is reported by file name only.
"""
from __future__ import annotations

from .capabilities import CapabilityError, find_sidecar, resolve_capabilities


def capabilities_payload(profile, on_error=None) -> dict:
    """JSON-able resolved capabilities of ``profile`` with their sources and validation problems.

    ``on_error(message)`` turns a malformed sidecar / profile section into the caller's error type
    (the web layer passes its contract error); default: raise :class:`CapabilityError`.
    """
    path = find_sidecar()
    try:
        res = resolve_capabilities(profile, path if path is not None else False)
    except CapabilityError as exc:
        msg = str(exc)
        if path is not None:
            msg = msg.replace(str(path), path.name)
        if on_error is None:
            raise CapabilityError(msg) from None
        raise on_error(f"machine capabilities are invalid: {msg}") from None
    return {"ok": True, "read_only": True, "machine": profile.key, "display_name": profile.display_name,
            "sidecar": path.name if path is not None else None, "sources": res.sources,
            "capabilities": res.caps.to_dict(), "problems": res.caps.validate(profile)}
