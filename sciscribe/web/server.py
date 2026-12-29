"""HTTP layer of the local Web Studio (UI-010): stdlib ``ThreadingHTTPServer``, no build step.

Routes (frozen contract ``contracts/web-api/README.md`` v1)::

    GET  /                       Studio page (sciscribe/web/static/index.html; built-in fallback if missing)
    GET  /static/<file>          Studio assets: whitelisted names inside the static directory only
    GET  /api/v1/meta            machines, pages, styles, CJK sources, export formats, version
    POST /api/v1/render          real pipeline -> SVG of one page + stats
    POST /api/v1/export          svg | pdf | gcode | ebb | gif | player (attachment + X-SciScribe-Stats)
    POST /api/v1/simulate        compile one page + G-code replay SVG (red dashed travel, black writing)
    GET  /api/v1/machine/status  mock controller state (mode "mock", write_locked true)
    GET  /api/v1/machine/capabilities  HW-010 addition: resolved machine capabilities (read-only)
    POST /api/v1/machine/probe   read-only query (? $G $$ / EBB V QP QM QS) on a fresh mock controller;
                                 every other request under /api/v1/machine/ is 403 HARDWARE_LOCKED

Security: binds 127.0.0.1 unless ``--lan`` (0.0.0.0); any non-loopback bind
address implies LAN mode.  Markdown <= 200 KB (413), request bodies <= 15 MB
(JSON API bodies <= 1 MB, 413), a body that does not arrive within
``request_timeout`` seconds -> 408.  Every 4xx/5xx is the contract envelope
``{"ok": false, "error": {"code", "message", "details"}}`` (no tracebacks, no
local paths; tracebacks go to the server console).  All responses carry
``X-Content-Type-Options: nosniff`` and ``Referrer-Policy: no-referrer``; HTML
pages a Content-Security-Policy (``default-src 'self'``, so the Studio uses no
inline scripts and no external resources); API responses ``Cache-Control: no-store``.

LAN mode (``--lan``, UI-020): a one-time token (``secrets.token_hex(16)``) is
accepted as ``?token=...``, as the ``X-SciScribe-Token`` header, or as the
``sciscribe_token`` cookie that the server sets (HttpOnly, SameSite=Strict)
after a valid ``?token=`` so that a page's own sub-resources and fetches work.
Paths starting with ``/cam``, ``/capture/``, ``/api/v1/capture/`` or
``/api/v1/templates`` require a valid token from every client; every other
path requires it from non-loopback clients (other devices on the LAN).
Without ``--lan`` no token is required (the server is not reachable from
other machines).  Token comparisons use ``hmac.compare_digest``.

UI-020 extension hook.  At start-up the server does::

    try:
        from ..capture.routes import ROUTES
    except ImportError:
        ROUTES = []

Each entry is ``(method, path, handler, is_prefix)``: ``handler(req)`` is
called for requests whose method matches and whose (percent-decoded) path is
``path`` (or starts with it when ``is_prefix``); built-in routes win.  It must
return ``(status: int, headers: dict[str, str], body: bytes)`` (headers may set
Content-Type, Content-Security-Policy, Cache-Control; error responses should
use the contract envelope).  ``req`` has the attributes ``method``, ``path``,
``query`` (``dict[str, str]``, first value of each key), ``headers`` (the
``http.server`` message object; ``req.headers.get(name)``), ``body`` (bytes,
already read and limited to 15 MB), ``client_ip``, ``lan`` (bool) and
``token_ok`` (bool).  A handler that raises becomes 500 INTERNAL_ERROR.

Template rendering (UI-020): a ``/api/v1/render`` (or export/simulate) request
with ``"template"`` (object or name) and ``"box_texts"`` (box id -> Markdown) is
built by ``sciscribe.capture.templates.build_template_document(template,
box_texts, settings) -> (DocumentIR, warnings)`` (a name is first loaded with
``load_template(name)``); without that module the request is 422.
"""
from __future__ import annotations

import hmac
import ipaddress
import json
import re
import secrets
import socket
import sys
import tempfile
import traceback
import urllib.parse
from dataclasses import dataclass
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .. import __version__
from . import api

STATIC_DIR = Path(__file__).resolve().parent / "static"
DEFAULT_PORT = 8765
MAX_BODY_BYTES = api.MAX_UPLOAD_BYTES  # 15 MB (photo uploads, UI-020)
MAX_JSON_BYTES = 1024 * 1024  # JSON API bodies; the Markdown itself is capped at 200 KB
DRAIN_LIMIT = MAX_BODY_BYTES  # an oversized body up to this size is read and dropped so the client sees the 413
PROTECTED_PREFIXES = ("/cam", "/capture/", "/api/v1/capture/", "/api/v1/templates")
TOKEN_COOKIE = "sciscribe_token"
PAGE_CSP = "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'"
STATIC_TYPES = {
    ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml",
    ".png": "image/png", ".gif": "image/gif", ".ico": "image/x-icon", ".json": "application/json; charset=utf-8",
    ".webmanifest": "application/manifest+json", ".woff2": "font/woff2", ".txt": "text/plain; charset=utf-8",
}
_SEGMENT = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$")  # every static path segment: no dot-files, no '..'
FALLBACK_PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>sciscribe Web Studio</title>
<style>body{font:15px/1.6 system-ui,sans-serif;max-width:42em;margin:3em auto;padding:0 1em;color:#222}
code{background:#f2f2f2;padding:0 .3em}</style></head>
<body><h1>sciscribe Web Studio</h1>
<p>界面文件缺失：<code>sciscribe/web/static/index.html</code> 不在本安装中。
The Studio page is missing from this installation (sciscribe/web/static/index.html).</p>
<p>API 仍可用 / the API still works: <a href="/api/v1/meta">/api/v1/meta</a></p>
</body></html>
"""


@dataclass
class ExtensionRequest:
    """What a UI-020 route handler receives (see the module docstring)."""

    method: str
    path: str
    query: dict
    headers: object
    body: bytes
    client_ip: str
    lan: bool
    token_ok: bool


def load_extension_routes() -> list:
    try:
        from ..capture.routes import ROUTES
    except ImportError:
        ROUTES = []
    return list(ROUTES)


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def resolve_bind(host: str | None, lan: bool) -> tuple[str, bool]:
    """-> (bind address, lan mode): 127.0.0.1 by default, 0.0.0.0 with --lan; a non-loopback address implies LAN mode."""
    if not host:
        host = "0.0.0.0" if lan else "127.0.0.1"
    return host, bool(lan or not _is_loopback(host))


def envelope(code: str, message: str, details: dict | None = None) -> dict:
    return {"ok": False, "error": {"code": code, "message": message, "details": details or {}}}


class StudioServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, *, lan: bool, token: str | None, routes, static_dir, request_timeout: float,
                 quiet: bool):
        self.lan = lan
        self.token = token
        self.routes = list(routes)
        self.static_dir = Path(static_dir)
        self.request_timeout = float(request_timeout)
        self.quiet = quiet
        super().__init__(address, StudioHandler)

    @property
    def port(self) -> int:
        return self.server_address[1]


def make_server(host: str | None = "127.0.0.1", port: int = DEFAULT_PORT, *, lan: bool = False,
                token: str | None = None, routes=None, static_dir=None, request_timeout: float = 15.0,
                quiet: bool = True) -> StudioServer:
    """A ready (not yet serving) Studio server; ``port=0`` picks a free port (tests)."""
    host, lan = resolve_bind(host, lan)
    if lan and not token:
        token = secrets.token_hex(16)
    return StudioServer((host, int(port)), lan=lan, token=token if lan else None,
                        routes=load_extension_routes() if routes is None else routes,
                        static_dir=STATIC_DIR if static_dir is None else static_dir,
                        request_timeout=request_timeout, quiet=quiet)


class StudioHandler(BaseHTTPRequestHandler):
    server_version = "sciscribe-studio/" + __version__
    sys_version = ""
    _set_cookie: str | None = None

    # ------------------------------------------------------------------ plumbing
    def setup(self) -> None:
        self.timeout = self.server.request_timeout  # socket timeout for request line, headers and body
        super().setup()

    def version_string(self) -> str:
        return self.server_version  # no Python version in the Server header

    def log_message(self, format, *args) -> None:  # noqa: A002 - BaseHTTPRequestHandler's signature
        if not self.server.quiet:
            sys.stderr.write("%s - %s\n" % (self.address_string(), format % args))

    def send_error(self, code, message=None, explain=None) -> None:
        """http.server's own errors (bad request line, 414, 431, 501 ...) in the contract envelope."""
        if code in (413, 414, 431):
            err = "PAYLOAD_TOO_LARGE"
        elif code >= 500:
            err = "INTERNAL_ERROR"
        else:
            err = {401: "UNAUTHORIZED", 403: "HARDWARE_LOCKED"}.get(code, "INVALID_MARKDOWN")
        self.close_connection = True
        try:
            self._send_json(code, envelope(err, message or self.responses.get(code, ("error",))[0]))
        except OSError:
            pass

    def _send(self, status: int, body: bytes, ctype: str, headers: dict | None = None, *, page: bool = False,
              no_store: bool = False) -> None:
        hdrs = {k: v for k, v in (headers or {}).items()
                if not any(c in f"{k}{v}" for c in "\r\n")}  # no header injection from handlers
        if page and not any(k.lower() == "content-security-policy" for k in hdrs):
            hdrs["Content-Security-Policy"] = PAGE_CSP
        if no_store and not any(k.lower() == "cache-control" for k in hdrs):
            hdrs["Cache-Control"] = "no-store"
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if self._set_cookie:
            self.send_header("Set-Cookie", self._set_cookie)
        for k, v in hdrs.items():
            self.send_header(k, v)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, status: int, obj: dict, headers: dict | None = None) -> None:
        self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8",
                   headers, no_store=True)

    # ------------------------------------------------------------------ verbs
    def do_GET(self) -> None:  # noqa: N802 - http.server naming
        self._dispatch()

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch()

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch()

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch()

    def do_PATCH(self) -> None:  # noqa: N802
        self._dispatch()

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._dispatch()

    def _dispatch(self) -> None:
        self._set_cookie = None
        try:
            self._route()
        except api.ApiError as exc:
            self._send_json(exc.status, envelope(exc.code, exc.message, exc.details))
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:  # noqa: BLE001 - never leak a traceback or local paths to the client
            traceback.print_exc(file=sys.stderr)
            self.close_connection = True
            self._send_json(500, envelope("INTERNAL_ERROR", "internal error (details are in the server console)"))

    # ------------------------------------------------------------------ request parts
    def _read_body(self, limit: int) -> bytes:
        if self.headers.get("Transfer-Encoding", "identity").lower() != "identity":
            self.close_connection = True
            raise api.invalid("chunked request bodies are not supported: send Content-Length")
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n < 0:
            self.close_connection = True
            raise api.invalid("bad Content-Length")
        try:
            if n > limit:
                self.close_connection = True
                if n <= DRAIN_LIMIT:  # read and drop it, so the client is not reset before it sees the 413
                    left = n
                    while left > 0:
                        chunk = self.rfile.read(min(left, 1 << 16))
                        if not chunk:
                            break
                        left -= len(chunk)
                raise api.ApiError(413, "PAYLOAD_TOO_LARGE", f"request body is {n} bytes; the limit here is {limit} bytes",
                                   {"limit_bytes": limit, "bytes": n})
            data = self.rfile.read(n) if n else b""
        except (TimeoutError, socket.timeout):
            self.close_connection = True
            raise api.ApiError(408, "INVALID_MARKDOWN", f"request body not received within "
                               f"{self.server.request_timeout:g} s", {"timeout_s": self.server.request_timeout}) from None
        if len(data) < n:
            self.close_connection = True
            raise api.invalid("incomplete request body", expected_bytes=n, received_bytes=len(data))
        return data

    def _read_json(self) -> dict:
        data = self._read_body(MAX_JSON_BYTES)
        try:
            obj = json.loads(data.decode("utf-8")) if data else None
        except UnicodeDecodeError:
            raise api.invalid("request body is not UTF-8") from None
        except json.JSONDecodeError as exc:
            raise api.invalid(f"request body is not valid JSON ({exc.msg} at line {exc.lineno} column {exc.colno})") from None
        if not isinstance(obj, dict):
            raise api.invalid("request body must be a JSON object")
        return obj

    def _client_is_loopback(self) -> bool:
        return _is_loopback(self.client_address[0])

    def _token_ok(self, query: dict) -> bool:
        tok = self.server.token
        if not tok:
            return False
        want = tok.encode("utf-8")

        def same(v) -> bool:
            return isinstance(v, str) and bool(v) and hmac.compare_digest(v.encode("utf-8"), want)

        if same(query.get("token")):
            self._set_cookie = f"{TOKEN_COOKIE}={tok}; Path=/; HttpOnly; SameSite=Strict"
            return True
        if same(self.headers.get("X-SciScribe-Token")):
            return True
        try:
            jar = SimpleCookie(self.headers.get("Cookie") or "")
        except CookieError:
            return False
        morsel = jar.get(TOKEN_COOKIE)
        return morsel is not None and same(morsel.value)

    # ------------------------------------------------------------------ routing
    def _route(self) -> None:
        split = urllib.parse.urlsplit(self.path)
        path = re.sub(r"/{2,}", "/", urllib.parse.unquote(split.path))
        if not path.startswith("/") or "\x00" in path:
            raise api.invalid("bad request path")
        query = {k: v[0] for k, v in urllib.parse.parse_qs(split.query, keep_blank_values=True).items()}
        method = self.command
        token_ok = self._token_ok(query)
        if self.server.lan and not token_ok and (path.startswith(PROTECTED_PREFIXES) or not self._client_is_loopback()):
            raise api.ApiError(401, "UNAUTHORIZED", "this server runs in --lan mode: a valid one-time token is required "
                               "(open the URL with ?token=... printed by `sciscribe serve --lan`)")
        if self._builtin(method, path, query):
            return
        route, path_known = self._match_route(method, path)
        if route is not None:
            return self._run_extension(route[2], method, path, query, token_ok)
        if path_known:
            raise api.ApiError(405, "INVALID_MARKDOWN", f"method {method} not allowed on {path}")
        if path.startswith("/api/"):
            raise api.ApiError(404, "INVALID_MARKDOWN", "no such API endpoint", {"path": path[:200]})
        if method not in ("GET", "HEAD"):
            raise api.ApiError(405, "INVALID_MARKDOWN", f"method {method} not allowed here")
        self._static(path)

    def _builtin(self, method: str, path: str, query: dict) -> bool:
        if path == "/api/v1/meta":
            self._only(method, "GET", "HEAD")
            self._send_json(200, api.meta())
        elif path == "/api/v1/machine/status":
            self._only(method, "GET", "HEAD")
            self._send_json(200, api.machine_status(query))
        elif path == "/api/v1/machine/probe":
            self._only(method, "POST")
            self._send_json(200, api.machine_probe(self._read_json()))
        elif path == "/api/v1/machine/capabilities":  # HW-010, read-only
            self._only(method, "GET", "HEAD")
            self._send_json(200, api.machine_capabilities(query))
        elif path.startswith("/api/v1/machine/"):
            if method in ("GET", "HEAD"):
                raise api.ApiError(404, "INVALID_MARKDOWN", "no such machine endpoint", {"path": path[:200]})
            raise api.ApiError(403, "HARDWARE_LOCKED", "the Web Studio machine console is mock-only and write-locked: "
                               "no motion, pen, streaming, homing or settings requests", {"path": path[:200], "mode": "mock"})
        elif path == "/api/v1/render":
            self._only(method, "POST")
            self._send_json(200, api.render(self._read_json()))
        elif path == "/api/v1/simulate":
            self._only(method, "POST")
            self._send_json(200, api.simulate_job(self._read_json()))
        elif path == "/api/v1/export":
            self._only(method, "POST")
            body, headers = api.export(self._read_json())
            ctype = headers.pop("Content-Type")
            self._send(200, body, ctype, headers, no_store=True)
        else:
            return False
        return True

    @staticmethod
    def _only(method: str, *allowed: str) -> None:
        if method not in allowed:
            raise api.ApiError(405, "INVALID_MARKDOWN", f"use {' or '.join(allowed)} for this endpoint")

    def _match_route(self, method: str, path: str):
        known = False
        for route in self.server.routes:
            r_method, r_path, _handler, prefix = route
            if path == r_path or (prefix and path.startswith(r_path)):
                known = True
                if method == r_method or (method == "HEAD" and r_method == "GET"):
                    return route, True
        return None, known

    def _run_extension(self, handler, method: str, path: str, query: dict, token_ok: bool) -> None:
        body = self._read_body(MAX_BODY_BYTES) if method in ("POST", "PUT", "PATCH") else b""
        req = ExtensionRequest(method, path, query, self.headers, body, self.client_address[0], self.server.lan, token_ok)
        status, headers, payload = handler(req)
        headers = dict(headers or {})
        ctype = next((headers.pop(k) for k in list(headers) if k.lower() == "content-type"), "application/octet-stream")
        self._send(int(status), bytes(payload), ctype, headers, page=ctype.startswith("text/html"),
                   no_store=path.startswith("/api/"))

    def _static(self, path: str) -> None:
        root = self.server.static_dir
        if path in ("/", "/index.html"):
            index = root / "index.html"
            if index.is_file():
                return self._send(200, index.read_bytes(), STATIC_TYPES[".html"], {"Cache-Control": "no-cache"}, page=True)
            return self._send(200, FALLBACK_PAGE.encode("utf-8"), STATIC_TYPES[".html"], {"Cache-Control": "no-cache"},
                              page=True)
        rel = path[len("/static/"):] if path.startswith("/static/") else ""
        parts = rel.split("/")
        ctype = STATIC_TYPES.get(Path(parts[-1]).suffix.lower()) if rel else None
        if not rel or ctype is None or not all(_SEGMENT.match(p) for p in parts):
            raise api.ApiError(404, "INVALID_MARKDOWN", "not found")
        base = root.resolve()
        target = base.joinpath(*parts).resolve()
        try:
            target.relative_to(base)
        except ValueError:
            raise api.ApiError(404, "INVALID_MARKDOWN", "not found") from None
        if not target.is_file():
            raise api.ApiError(404, "INVALID_MARKDOWN", "not found")
        self._send(200, target.read_bytes(), ctype, {"Cache-Control": "no-cache"}, page=ctype.startswith("text/html"))


# ---------------------------------------------------------------------- CLI entry
def lan_ip() -> str:
    """This computer's LAN address (UDP connect sends no packet; it only selects the outgoing interface)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def write_lan_qr(url: str):
    """QR code SVG of ``url`` in the temp directory (needs the UI-020 ``sciscribe.capture.qr``; else None)."""
    try:
        from ..capture.qr import qr_svg
    except ImportError:
        return None
    path = Path(tempfile.gettempdir()) / "sciscribe_lan_qr.svg"
    path.write_text(qr_svg(url), encoding="utf-8", newline="\n")
    return path


def run_server(host: str | None = None, port: int = DEFAULT_PORT, *, lan: bool = False,
               open_browser: bool = False) -> int:
    """``sciscribe serve``: serve until Ctrl+C."""
    try:
        srv = make_server(host, port, lan=lan, quiet=True)
    except OSError as exc:
        print(f"cannot start the Web Studio on {host or '127.0.0.1'}:{port}: {exc.strerror or exc}", file=sys.stderr)
        return 2
    bind, real_port = srv.server_address[0], srv.port
    shown = "127.0.0.1" if (bind in ("0.0.0.0", "") or _is_loopback(bind)) else bind
    url = f"http://{shown}:{real_port}/"
    print(f"sciscribe Web Studio {__version__} (machine console: MOCK, read-only)")
    if srv.lan:
        url += f"?token={srv.token}"
        cam = f"http://{lan_ip() if bind in ('0.0.0.0', '') else bind}:{real_port}/cam?token={srv.token}"
        print(f"  LAN mode on {bind}:{real_port} - a one-time token is required")
        print(f"  Studio (this computer): {url}")
        print(f"  Phone camera page:      {cam}")
        qr = write_lan_qr(cam)
        if qr:
            print(f"  QR code for the phone:  {qr}")
    else:
        print(f"  Studio: {url}")
    print("  Ctrl+C to stop", flush=True)
    if open_browser:
        import webbrowser

        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        srv.server_close()
    return 0
