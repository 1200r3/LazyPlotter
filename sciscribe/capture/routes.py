"""HTTP handlers of the phone-capture and template endpoints (UI-020), mounted by the Web Studio.

Protocol shared with :mod:`sciscribe.web` (contracts/web-api/README.md section 4)::

    ROUTES = [(method, path, handler, is_prefix), ...]
    handler(req) -> (status: int, headers: dict[str, str], body: bytes)

``req`` provides ``method``, ``path``, ``query`` (dict[str, str]), ``headers``
(mapping with ``.get``), ``body`` (bytes, already capped by the server),
``client_ip``, ``lan`` (bool) and ``token_ok`` (bool).  The server checks the
LAN token for ``/cam``, ``/api/v1/capture/*`` and ``/api/v1/templates*``
before calling a handler; the handlers do not repeat it.  Exact paths must be
matched before prefixes (``/api/v1/templates`` before ``/api/v1/templates/``).
Every 4xx/5xx body is the contract's error envelope; "not found" uses
``UNKNOWN_PROFILE`` (404), bad input ``INVALID_MARKDOWN`` (400/422), a missing
optional imaging stack ``INTERNAL_ERROR`` (503).
"""
from __future__ import annotations

import base64
import json
import re
from pathlib import Path

from .imageio import CaptureUnavailable, ImageDecodeError
from .rectify import MarkerError, rectify_photo
from .templates import TemplateError, TemplateNotFound, list_templates, load_template, save_template

STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_UPLOAD = 15 * 1024 * 1024
MAX_TEMPLATE_BODY = 1_000_000
_STATIC_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,80}$")
_MIME = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".mjs": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
         ".json": "application/json; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png",
         ".ico": "image/x-icon", ".webmanifest": "application/manifest+json"}

Response = tuple[int, dict, bytes]


def _json(status: int, obj) -> Response:
    return status, {"Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store"}, \
        json.dumps(obj, ensure_ascii=False).encode("utf-8")


def error(status: int, code: str, message: str, details: dict | None = None) -> Response:
    return _json(status, {"ok": False, "error": {"code": code, "message": message, "details": details or {}}})


# ---------------------------------------------------------------- static
FALLBACK_CAM = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>sciscribe 拍纸</title>
<style>body{font-family:system-ui,sans-serif;margin:0;padding:18px;background:#f6f5f0;color:#222}
label{display:block;padding:18px;border-radius:12px;background:#1f6feb;color:#fff;text-align:center;font-size:18px}
input{display:none}#out{margin-top:16px;font-size:14px;white-space:pre-wrap}img{max-width:100%;margin-top:10px}</style>
</head><body>
<h2>sciscribe 拍纸上传</h2>
<p>把带四个角标的纸平放拍全，四个角标都要在画面里。</p>
<label>拍照 / 选择照片<input id="f" type="file" accept="image/*" capture="environment"></label>
<div id="out"></div><img id="img" alt="">
<script>
const token = new URLSearchParams(location.search).get("token") || "";
const out = document.getElementById("out");
document.getElementById("f").addEventListener("change", async (ev) => {
  const file = ev.target.files[0]; if (!file) return;
  out.textContent = "处理中…";
  try {
    const bmp = await createImageBitmap(file);
    const k = Math.min(1, 1600 / Math.max(bmp.width, bmp.height));
    const c = document.createElement("canvas");
    c.width = Math.round(bmp.width * k); c.height = Math.round(bmp.height * k);
    c.getContext("2d").drawImage(bmp, 0, 0, c.width, c.height);
    const png = await new Promise((ok) => c.toBlob(ok, "image/png"));
    const fd = new FormData(); fd.append("image", png, "photo.png");
    const r = await fetch("/api/v1/capture/upload", {method: "POST", body: fd, headers: {"X-SciScribe-Token": token}});
    const j = await r.json();
    if (!j.ok) { out.textContent = "失败：" + j.error.message; return; }
    out.textContent = "已拉平：角标 " + j.markers_found.join(",") + "，重投影误差 " + j.reprojection_error_mm + " mm";
    document.getElementById("img").src = "data:image/png;base64," + j.preview_png;
  } catch (e) { out.textContent = "失败：" + e; }
});
</script></body></html>
"""


def _static(name: str) -> Response:
    """Whitelisted file of capture/static/ (plain names only: no separators, no '..')."""
    not_found = error(404, "UNKNOWN_PROFILE", f"no such capture asset: {name[:80]!r}")
    if not _STATIC_NAME.match(name) or ".." in name:
        return not_found
    suffix = Path(name).suffix.lower()
    if suffix not in _MIME:
        return not_found
    base = STATIC_DIR.resolve()
    path = (base / name).resolve()
    if path.parent != base or not path.is_file():
        return not_found
    return 200, {"Content-Type": _MIME[suffix], "Cache-Control": "no-cache"}, path.read_bytes()


def cam_page(req) -> Response:
    status, headers, body = _static("cam.html")
    if status == 200:
        return status, headers, body
    return 200, {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-cache"}, FALLBACK_CAM.encode("utf-8")


def capture_static(req) -> Response:
    prefix = "/capture/static/"
    name = req.path[len(prefix):] if req.path.startswith(prefix) else ""
    return _static(name)


# ---------------------------------------------------------- multipart
def _header_params(value: str) -> tuple[str, dict]:
    parts = [p.strip() for p in value.split(";")]
    params = {}
    for p in parts[1:]:
        if "=" in p:
            k, v = p.split("=", 1)
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] == '"':
                v = v[1:-1]
            params[k.strip().lower()] = v
    return parts[0].lower(), params


def parse_multipart(body: bytes, content_type: str) -> dict[str, list[tuple[dict, bytes]]]:
    """RFC 7578 multipart/form-data -> {field name: [(part headers, content), ...]} (no cgi module)."""
    ctype, params = _header_params(content_type or "")
    boundary = params.get("boundary")
    if ctype != "multipart/form-data" or not boundary:
        raise ValueError("expected multipart/form-data with a boundary")
    delim = b"--" + boundary.encode("latin-1")
    fields: dict[str, list[tuple[dict, bytes]]] = {}
    chunks = body.split(delim)
    if len(chunks) < 3:
        raise ValueError("malformed multipart body")
    for chunk in chunks[1:]:
        if chunk.startswith(b"--"):
            break  # closing delimiter
        if chunk.startswith(b"\r\n"):
            chunk = chunk[2:]
        head, sep, content = chunk.partition(b"\r\n\r\n")
        if not sep:
            raise ValueError("malformed multipart part (no header/body separator)")
        if content.endswith(b"\r\n"):
            content = content[:-2]
        headers = {}
        for line in head.decode("utf-8", "replace").split("\r\n"):
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        _disp, dparams = _header_params(headers.get("content-disposition", ""))
        name = dparams.get("name")
        if name is None:
            continue
        headers["filename"] = dparams.get("filename", "")
        fields.setdefault(name, []).append((headers, content))
    return fields


def _image_from_request(req) -> tuple[bytes, dict]:
    ctype = (req.headers.get("Content-Type") or req.headers.get("content-type") or "").strip()
    form: dict[str, str] = {}
    if ctype.lower().startswith("multipart/form-data"):
        fields = parse_multipart(req.body, ctype)
        for name, parts in fields.items():
            if name != "image" and parts and not parts[0][0].get("filename"):
                form[name] = parts[0][1].decode("utf-8", "replace").strip()
        parts = fields.get("image") or [p for ps in fields.values() for p in ps if p[0].get("filename")]
        if not parts:
            raise ValueError("no image part (form field 'image')")
        return parts[0][1], form
    return req.body, form


def _float_param(value, default: float, what: str) -> float:
    if value in (None, ""):
        return default
    try:
        v = float(value)
    except ValueError:
        raise ValueError(f"{what} must be a number") from None
    if v != v or v in (float("inf"), float("-inf")):
        raise ValueError(f"{what} must be finite")
    return v


def upload(req) -> Response:
    if len(req.body) > MAX_UPLOAD:
        return error(413, "PAYLOAD_TOO_LARGE", f"image larger than {MAX_UPLOAD // (1024 * 1024)} MB")
    try:
        image, form = _image_from_request(req)
        params = dict(form)
        params.update({k: v for k, v in (req.query or {}).items() if v not in (None, "")})
        page = params.get("page_mm", "210x297")
        m = re.fullmatch(r"\s*([\d.]+)\s*[x×*,]\s*([\d.]+)\s*", str(page))
        if not m:
            raise ValueError("page_mm must look like 210x297")
        page_mm = (float(m.group(1)), float(m.group(2)))
        marker = _float_param(params.get("marker_mm"), 18.0, "marker_mm")
        inset = _float_param(params.get("inset_mm"), 8.0, "inset_mm")
    except ValueError as exc:
        return error(400, "INVALID_MARKDOWN", str(exc))
    if not image:
        return error(400, "INVALID_MARKDOWN", "empty upload")
    if len(image) > MAX_UPLOAD:
        return error(413, "PAYLOAD_TOO_LARGE", f"image larger than {MAX_UPLOAD // (1024 * 1024)} MB")
    try:
        res = rectify_photo(image, page_mm, marker_mm=marker, inset_mm=inset)
    except CaptureUnavailable as exc:
        return error(503, "INTERNAL_ERROR", str(exc), {"install": 'pip install "sciscribe[vision]"'})
    except MarkerError as exc:
        return error(422, "INVALID_MARKDOWN", str(exc), {"markers_found": exc.found})
    except (ImageDecodeError, ValueError) as exc:
        return error(400, "INVALID_MARKDOWN", str(exc))
    res = dict(res)
    res["preview_png"] = base64.b64encode(res["preview_png"]).decode("ascii")
    res["ok"] = True
    return _json(200, res)


# ------------------------------------------------------------ templates
def templates_index(req) -> Response:
    return _json(200, {"ok": True, "templates": list_templates()})


def template_get(req) -> Response:
    name = req.path[len("/api/v1/templates/"):]
    if not name:
        return templates_index(req)
    try:
        return _json(200, {"ok": True, "template": load_template(name)})
    except TemplateNotFound as exc:
        return error(404, "UNKNOWN_PROFILE", str(exc))
    except TemplateError as exc:
        return error(400, "INVALID_MARKDOWN", str(exc))


def template_save(req) -> Response:
    if len(req.body) > MAX_TEMPLATE_BODY:
        return error(413, "PAYLOAD_TOO_LARGE", f"template larger than {MAX_TEMPLATE_BODY} bytes")
    try:
        data = json.loads(req.body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return error(400, "INVALID_MARKDOWN", f"body is not JSON: {exc}")
    if isinstance(data, dict) and isinstance(data.get("template"), dict):
        data = data["template"]
    try:
        path = save_template(data)
        saved = load_template(path.stem)
    except TemplateError as exc:
        return error(400, "INVALID_MARKDOWN", str(exc))
    return _json(200, {"ok": True, "saved": True, "template": saved})


ROUTES = [
    ("GET", "/cam", cam_page, False),
    ("GET", "/capture/static/", capture_static, True),
    ("POST", "/api/v1/capture/upload", upload, False),
    ("GET", "/api/v1/templates", templates_index, False),
    ("GET", "/api/v1/templates/", template_get, True),
    ("POST", "/api/v1/templates", template_save, False),
]
