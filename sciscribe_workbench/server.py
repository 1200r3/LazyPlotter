"""Local ThreadingHTTPServer for sciscribe-workbench v0.2 (127.0.0.1 only, token-protected).

Key v0.2 upgrades:
- Credentials (.workbench_token) stored strictly in state/.workbench_token (NEVER under /runs/).
- Hidden dotfiles blocked on /runs/ static handler.
- Slim GET /status (< 1 KB even after 100 jobs!); full history at GET /jobs & GET /jobs/{id}.
- Human-Native UI endpoints:
  - GET/PUT /profiles/machine, GET/PUT /profiles/vision, GET /ports (detected Windows COM ports)
  - GET/PUT/DELETE /layouts/{name}, POST /layouts/precheck, POST /layouts/to-batch
  - GET /sheets/{sheet_id}, POST /sheets/{sheet_id}/free-slot, DELETE /sheets/{sheet_id}
  - POST /verify-startup (live '?' verification for real hardware)
  - POST /run supports async=true to avoid 180s HTTP timeout on long runs!
"""
from __future__ import annotations

import argparse
import base64
import json
import secrets
import sys
import time
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .camera import (
    CameraError,
    CameraSource,
    IpWebcamSource,
    MockBedCameraSource,
    UsbCameraSource,
    build_camera_from_profile,
    save_image,
)
from .jobs import JobManager
from .layout_engine import (
    list_available_styles_and_fonts,
    precheck_layout,
    render_layout_preview_png,
    render_layout_vectors,
)
from .paper_template import (
    align_live_photo_to_layout,
    analyze_paper_and_build_template,
    build_diy_subpage_from_rectified,
    rectify_paper_image,
)
from .pdf_importer import import_pdf_to_layout
from .profiles import ProfileStore, list_paper_presets, machine_profile_to_envelope
from .safety import MachineEnvelope, SafetyError, compute_pen_swap_offset
from .serial_daemon import MockGrblTransport, RealGrblTransport, SerialDaemon, TransportError
from .stem_vector import list_stem_elements
from .vision_eval import (
    VisionConfig,
    annotate_snapshot,
    extract_paper_hints,
    recommend_z_from_job,
    rectify_to_bed,
    vision_config_from_profile,
)


def _resolve_static_dir() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        p = Path(sys._MEIPASS) / "sciscribe_workbench" / "static"  # type: ignore[attr-defined]
        if p.is_dir():
            return p
    return Path(__file__).resolve().parent / "static"


def _list_serial_ports() -> list[dict[str, str]]:
    try:
        from serial.tools import list_ports  # type: ignore
        return [{"device": p.device, "description": p.description or ""} for p in list_ports.comports()]
    except Exception:
        return []


class WorkbenchContext:
    def __init__(
        self,
        daemon: SerialDaemon,
        camera: CameraSource,
        base_dir: Path,
        runs_dir: Path,
        store: ProfileStore,
        *,
        api_token: str,
        vision_cfg: VisionConfig,
    ):
        self.daemon = daemon
        self.camera = camera
        self.base_dir = base_dir
        self.runs_dir = runs_dir
        self.store = store
        self.api_token = api_token
        self.vision_cfg = vision_cfg
        self.jobs = JobManager(daemon, camera, runs_dir, vision_cfg=vision_cfg, store=store)
        self.last_capture: dict[str, Any] | None = None
        self.last_rectified: dict[str, Any] | None = None

    def capture_rectified(self) -> dict[str, Any]:
        img = self.camera.capture()
        rect, reg_info = rectify_to_bed(img, self.vision_cfg)
        if rect is None or not reg_info.get("registered"):
            return {
                "ok": False,
                "registered": False,
                "reason": reg_info.get("reason") or "ArUco registration failed",
                "reg_info": reg_info,
            }
        out_path = self.runs_dir / "latest_rectified.jpg"
        save_image(out_path, rect, quality=90)
        hints = extract_paper_hints(rect, self.vision_cfg)
        info = {
            "ok": True,
            "registered": True,
            "captured_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "camera": self.camera.label,
            "preview_url": f"/runs/latest_rectified.jpg?t={int(time.time() * 1000)}",
            "reg_info": reg_info,
            "paper_hints": hints,
        }
        self.last_rectified = info
        return info

    def capture_snapshot(self) -> dict[str, Any]:
        img = self.camera.capture()
        out_path = self.runs_dir / "latest_snapshot.jpg"
        info = annotate_snapshot(img, self.vision_cfg, out_path, max_width=960)
        info["captured_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        info["camera"] = self.camera.label
        info["is_mock"] = self.camera.is_mock
        info["source_type"] = self.camera.source_type
        info["preview_url"] = f"/runs/latest_snapshot.jpg?t={int(time.time() * 1000)}"
        self.last_capture = info
        return info

    def reload_vision_profile(self, prof: dict[str, Any]) -> None:
        new_cfg = vision_config_from_profile(prof)
        new_cam = build_camera_from_profile(prof)
        self.jobs.set_camera_and_vision(new_cam, new_cfg)
        self.camera = new_cam
        self.vision_cfg = new_cfg


def make_handler(ctx: WorkbenchContext):
    static_dir = _resolve_static_dir()

    class Handler(BaseHTTPRequestHandler):
        server_version = "SciScribeWorkbench/0.2"

        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def _send_json(self, status: int, data: dict[str, Any]) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _send_bytes(self, status: int, ctype: str, raw: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self) -> bool:
            tok = self.headers.get("X-Workbench-Token", "")
            if secrets.compare_digest(tok, ctx.api_token):
                return True
            self._send_json(HTTPStatus.UNAUTHORIZED, {
                "ok": False, "code": "UNAUTHORIZED", "error": "missing or invalid X-Workbench-Token",
            })
            return False

        def _read_json(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length", "0") or "0")
            if n <= 0:
                return {}
            if n > 24_000_000:
                raise SafetyError("request body too large (> 24 MB)")
            raw = self.rfile.read(n)
            try:
                val = json.loads(raw.decode("utf-8"))
            except Exception as exc:
                raise SafetyError(f"invalid JSON body: {exc}") from exc
            if not isinstance(val, dict):
                raise SafetyError("JSON body must be an object")
            return val

        def _serve_static(self, filename: str, ctype: str, *, inject_token: bool = False) -> None:
            p = (static_dir / filename).resolve()
            try:
                p.relative_to(static_dir.resolve())
            except ValueError:
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "code": "FORBIDDEN", "error": "invalid asset"})
                return
            if not p.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "code": "NOT_FOUND", "error": "asset not found"})
                return
            if inject_token:
                text = p.read_text(encoding="utf-8").replace("__WORKBENCH_API_TOKEN_VALUE__", ctx.api_token)
                self._send_bytes(HTTPStatus.OK, ctype, text.encode("utf-8"))
            else:
                self._send_bytes(HTTPStatus.OK, ctype, p.read_bytes())

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/" or path == "/index.html":
                self._serve_static("index.html", "text/html; charset=utf-8", inject_token=True)
                return
            if path == "/static/app.js":
                self._serve_static("app.js", "application/javascript; charset=utf-8")
                return
            if path == "/static/styles.css":
                self._serve_static("styles.css", "text/css; charset=utf-8")
                return

            if path.startswith("/runs/"):
                rel = path[len("/runs/"):].lstrip("/")
                parts = Path(rel).parts
                if ".." in parts or any(pt.startswith(".") for pt in parts):
                    self._send_json(HTTPStatus.FORBIDDEN, {
                        "ok": False, "code": "FORBIDDEN", "error": "hidden or invalid path blocked",
                    })
                    return
                target = (ctx.runs_dir / rel).resolve()
                try:
                    target.relative_to(ctx.runs_dir.resolve())
                except ValueError:
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "code": "FORBIDDEN", "error": "path escapes runs_dir"})
                    return
                if not target.is_file():
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "code": "NOT_FOUND", "error": "file not found"})
                    return
                ext = target.suffix.lower()
                ctype = "image/jpeg" if ext in (".jpg", ".jpeg") else (
                    "image/png" if ext == ".png" else "text/plain; charset=utf-8"
                )
                self._send_bytes(HTTPStatus.OK, ctype, target.read_bytes())
                return

            if not self._check_auth():
                return

            if path == "/status":
                full = qs.get("full", ["0"])[0] in ("1", "true", "yes")
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "version": "0.7.0",
                    "data_source": {
                        "serial": "mock" if ctx.daemon.transport.is_mock else "real",
                        "camera": "mock" if ctx.camera.is_mock else ctx.camera.source_type,
                    },
                    "machine": ctx.daemon.status(compact=not full),
                    "camera": {
                        "label": ctx.camera.label,
                        "is_mock": ctx.camera.is_mock,
                        "source_type": ctx.camera.source_type,
                    },
                    "last_capture": ctx.last_capture if full else (
                        {
                            "captured_at": ctx.last_capture["captured_at"],
                            "markers_matched": ctx.last_capture["markers_matched"],
                            "registered": ctx.last_capture["registered"],
                            "preview_url": ctx.last_capture["preview_url"],
                        } if ctx.last_capture else None
                    ),
                    "recent_jobs": ctx.jobs.list_jobs(summary_only=not full, limit=8),
                })
                return

            if path == "/jobs":
                summary = qs.get("summary", ["0"])[0] in ("1", "true", "yes")
                limit = max(1, min(100, int(qs.get("limit", ["20"])[0])))
                self._send_json(HTTPStatus.OK, {"ok": True, "jobs": ctx.jobs.list_jobs(summary_only=summary, limit=limit)})
                return

            if path.startswith("/jobs/"):
                jid = path[len("/jobs/"):]
                summary = qs.get("summary", ["0"])[0] in ("1", "true", "yes")
                rec = ctx.jobs.get_job_summary(jid) if summary else ctx.jobs.get_job(jid)
                if rec is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "code": "NOT_FOUND", "error": f"job {jid!r} not found"})
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "job": rec})
                return

            if path == "/profiles":
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "machine": ctx.store.load_machine_profile(),
                    "vision": ctx.store.load_vision_profile(),
                    "pens": ctx.store.load_pen_profiles(),
                    "paper_presets": list_paper_presets(),
                    "stem_elements": list_stem_elements(),
                    "calibration_overlay": ctx.store.load_calibration_overlay(),
                    "active_envelope": ctx.daemon.env.to_dict(),
                    "serial_ports": _list_serial_ports(),
                })
                return

            if path == "/calibration-overlay":
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "calibration_overlay": ctx.store.load_calibration_overlay(),
                })
                return

            if path == "/profiles/pens":
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "pens": ctx.store.load_pen_profiles(),
                    "active_pen_id": ctx.daemon.active_pen_id,
                    "pen_swap_state": ctx.daemon.pen_swap_state,
                    "verification_epoch": ctx.daemon.verification_epoch,
                })
                return

            if path == "/paper-presets":
                self._send_json(HTTPStatus.OK, {"ok": True, "paper_presets": list_paper_presets()})
                return

            if path == "/stem-elements":
                self._send_json(HTTPStatus.OK, {"ok": True, "elements": list_stem_elements()})
                return

            if path == "/ports":
                self._send_json(HTTPStatus.OK, {"ok": True, "ports": _list_serial_ports()})
                return

            if path == "/layouts":
                self._send_json(HTTPStatus.OK, {"ok": True, "layouts": ctx.store.list_layouts()})
                return

            if path.startswith("/layouts/"):
                name = path[len("/layouts/"):]
                try:
                    doc = ctx.store.load_layout(name)
                    check = precheck_layout(doc, ctx.daemon.env)
                    self._send_json(HTTPStatus.OK, {"ok": True, "layout": doc, "precheck": check})
                except SafetyError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "code": "NOT_FOUND", "error": str(exc)})
                except Exception as exc:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "code": "INTERNAL_ERROR", "error": str(exc)})
                return

            if path.startswith("/sheets/"):
                sid = path[len("/sheets/"):]
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "sheet_id": sid,
                    "regions": ctx.store.get_sheet_regions(sid),
                })
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "code": "NOT_FOUND", "error": f"unknown endpoint {path}"})

        def do_PUT(self) -> None:
            if not self._check_auth():
                return
            path = urlparse(self.path).path
            try:
                body = self._read_json()

                if path == "/profiles/machine":
                    # Full transactional lock: load + merge + validate + persist + live apply ALL under daemon._lock!
                    def _build_locked() -> MachineEnvelope:
                        candidate = ctx.store.load_machine_profile()
                        candidate.update(body)
                        return machine_profile_to_envelope(candidate, is_mock=ctx.daemon.transport.is_mock)

                    saved = ctx.daemon.update_envelope_atomic(
                        _build_locked,
                        persist_fn=lambda: ctx.store.save_machine_profile(body),
                    )
                    self._send_json(HTTPStatus.OK, {
                        "ok": True,
                        "machine": saved,
                        "active_envelope": ctx.daemon.env.to_dict(),
                        "note": "Serial port changes take effect on next restart; envelope & Z limits applied immediately.",
                    })
                    return

                if path == "/profiles/vision":
                    # Lock against concurrent arm while validating & persisting vision profile
                    with ctx.daemon._lock:
                        ctx.daemon._expire_arm_locked()
                        if ctx.daemon._state in ("RUNNING", "ARMED") or ctx.daemon._worker_busy:
                            raise SafetyError(f"cannot update vision profile while state is {ctx.daemon._state}")
                        saved = ctx.store.save_vision_profile(body)
                        ctx.reload_vision_profile(saved)
                    self._send_json(HTTPStatus.OK, {
                        "ok": True,
                        "vision": saved,
                        "camera": {"label": ctx.camera.label, "is_mock": ctx.camera.is_mock, "source_type": ctx.camera.source_type},
                    })
                    return

                if path == "/profiles/pens":
                    with ctx.daemon._lock:
                        ctx.daemon._expire_arm_locked()
                        if ctx.daemon._state in ("RUNNING", "ARMED") or ctx.daemon._worker_busy:
                            raise SafetyError(f"cannot update pen profiles while state is {ctx.daemon._state}")
                        saved = ctx.store.save_pen_profiles(body)
                        ctx.daemon._verification_epoch += 1
                    self._send_json(HTTPStatus.OK, {
                        "ok": True,
                        "pens": saved,
                        "verification_epoch": ctx.daemon.verification_epoch,
                    })
                    return

                if path.startswith("/layouts/"):
                    name = path[len("/layouts/"):]
                    saved = ctx.store.save_layout(name, body)
                    check = precheck_layout(saved, ctx.daemon.env)
                    self._send_json(HTTPStatus.OK, {"ok": True, "layout": saved, "precheck": check})
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "code": "NOT_FOUND", "error": f"unknown endpoint {path}"})
            except SafetyError as exc:
                self._send_json(HTTPStatus.UNPROCESSABLE_ENTITY, {"ok": False, "code": "SAFETY_REJECTED", "error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "code": "INTERNAL_ERROR", "error": str(exc)})

        def do_DELETE(self) -> None:
            if not self._check_auth():
                return
            path = urlparse(self.path).path
            try:
                if path.startswith("/layouts/"):
                    name = path[len("/layouts/"):]
                    deleted = ctx.store.delete_layout(name)
                    self._send_json(HTTPStatus.OK, {"ok": True, "deleted": deleted, "name": name})
                    return
                if path.startswith("/sheets/"):
                    sid = path[len("/sheets/"):]
                    cleared = ctx.store.clear_sheet(sid)
                    self._send_json(HTTPStatus.OK, {"ok": True, "cleared": cleared, "sheet_id": sid})
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "code": "NOT_FOUND", "error": f"unknown endpoint {path}"})
            except SafetyError as exc:
                self._send_json(HTTPStatus.UNPROCESSABLE_ENTITY, {"ok": False, "code": "SAFETY_REJECTED", "error": str(exc)})

        def do_POST(self) -> None:
            if not self._check_auth():
                return
            path = urlparse(self.path).path
            try:
                body = self._read_json()

                if path == "/estop":
                    reason = str(body.get("reason") or "operator clicked ESTOP")
                    res = ctx.daemon.trigger_estop(reason)
                    ctx.jobs._sync_expired_arm()
                    self._send_json(HTTPStatus.OK, {"ok": True, **res})
                    return

                if path == "/reset-estop":
                    res = ctx.daemon.reset_estop()
                    self._send_json(HTTPStatus.OK, {"ok": True, **res})
                    return

                if path == "/disarm":
                    res = ctx.jobs.disarm()
                    self._send_json(HTTPStatus.OK, {"ok": True, **res})
                    return

                if path == "/probe":
                    line = ctx.daemon.probe_sync()
                    self._send_json(HTTPStatus.OK, {"ok": True, "probe": line, "state": ctx.daemon.status(compact=True)["state"]})
                    return

                if path == "/verify-startup":
                    res = ctx.daemon.confirm_startup_verified(
                        origin_confirmed=body.get("origin_confirmed", False),
                        z_ref_confirmed=body.get("z_ref_confirmed", False),
                        transform_confirmed=body.get("transform_confirmed", False),
                    )
                    self._send_json(HTTPStatus.OK, {"ok": True, **res})
                    return

                if path == "/capture":
                    info = ctx.capture_snapshot()
                    self._send_json(HTTPStatus.OK, {"ok": True, "capture": info})
                    return

                if path == "/capture-rectified":
                    info = ctx.capture_rectified()
                    self._send_json(HTTPStatus.OK, info)
                    return

                if path == "/calibration-overlay/apply-markers":
                    ov = ctx.store.load_calibration_overlay()
                    if not ov or not ov.get("real_bed_markers_mm"):
                        raise SafetyError("no local calibration_overlay.json with real_bed_markers_mm found")
                    updates: dict[str, Any] = {
                        "bed_markers_mm": ov["real_bed_markers_mm"],
                        "camera_rotate_deg": int(ov.get("camera_rotate_deg", 90)),
                    }
                    if body.get("switch_to_ip_webcam") is True:
                        updates["camera_mode"] = "ip_webcam"
                    with ctx.daemon._lock:
                        ctx.daemon._expire_arm_locked()
                        if ctx.daemon._state in ("RUNNING", "ARMED") or ctx.daemon._worker_busy:
                            raise SafetyError(f"cannot apply markers while state is {ctx.daemon._state}")
                        saved = ctx.store.save_vision_profile(updates)
                        ctx.reload_vision_profile(saved)
                    self._send_json(HTTPStatus.OK, {
                        "ok": True,
                        "vision": saved,
                        "markers_count": len(saved["bed_markers_mm"]),
                        "camera_rotate_deg": saved["camera_rotate_deg"],
                        "note": "已导入本机实测周边 ArUco 码与顺时针旋转参数（请结合实拍图复核纸边对齐）。",
                    })
                    return

                if path in ("/paper-template/from-camera", "/paper-template/from-image"):
                    import cv2
                    import numpy as np

                    if path == "/paper-template/from-camera":
                        img = ctx.camera.capture()
                    else:
                        b64 = str(body.get("image_base64") or "").strip()
                        if "," in b64 and b64.startswith("data:"):
                            b64 = b64.split(",", 1)[1]
                        if not b64:
                            raise SafetyError("image_base64 is required")
                        raw_bytes = base64.b64decode(b64)
                        img = cv2.imdecode(np.frombuffer(raw_bytes, np.uint8), cv2.IMREAD_COLOR)
                        if img is None or img.size == 0:
                            raise SafetyError("failed to decode uploaded image (use JPG or PNG)")

                    raw_name = str(body.get("name") or f"paper_tpl_{time.strftime('%m%d_%H%M')}").strip()
                    safe_name = "".join(c for c in raw_name if c.isalnum() or c in ("-", "_")) or f"paper_tpl_{uuid.uuid4().hex[:6]}"
                    allow_quad = body.get("allow_quad_fallback", True)
                    if not isinstance(allow_quad, bool):
                        raise SafetyError("allow_quad_fallback must be boolean")

                    ov_cal = ctx.store.load_calibration_overlay()
                    ext_markers = (ov_cal.get("real_bed_markers_mm") if isinstance(ov_cal, dict) else None)
                    rect, rect_info = rectify_paper_image(
                        img, ctx.vision_cfg, allow_quad_fallback=allow_quad, extra_bed_markers_mm=ext_markers,
                    )
                    bg_fname = f"template_{safe_name}_bg.jpg"
                    save_image(ctx.runs_dir / bg_fname, rect, quality=90)
                    save_image(ctx.runs_dir / "latest_rectified.jpg", rect, quality=90)
                    bg_url = f"/runs/{bg_fname}?t={int(time.time() * 1000)}"

                    res = analyze_paper_and_build_template(
                        rect,
                        px_per_mm=ctx.vision_cfg.rectified_px_per_mm,
                        env=ctx.daemon.env,
                        calibration_overlay=ctx.store.load_calibration_overlay(),
                        template_name=safe_name,
                        bg_preview_url=bg_url,
                    )
                    if body.get("save_layout", True):
                        res["layout"] = ctx.store.save_layout(safe_name, res["layout"])
                    res["rect_info"] = rect_info
                    res["bg_preview_url"] = bg_url
                    res["precheck"] = precheck_layout(res["layout"], ctx.daemon.env, page_index=1)
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path in ("/paper-template/add-subpage", "/paper-template/add-subpage-camera"):
                    import cv2
                    import numpy as np

                    if path == "/paper-template/add-subpage-camera":
                        img = ctx.camera.capture()
                    else:
                        b64 = str(body.get("image_base64") or "").strip()
                        if "," in b64 and b64.startswith("data:"):
                            b64 = b64.split(",", 1)[1]
                        if not b64:
                            raise SafetyError("image_base64 is required")
                        raw_bytes = base64.b64decode(b64)
                        img = cv2.imdecode(np.frombuffer(raw_bytes, np.uint8), cv2.IMREAD_COLOR)
                        if img is None or img.size == 0:
                            raise SafetyError("failed to decode uploaded image (use JPG or PNG)")

                    layout_doc = body.get("layout")
                    if not isinstance(layout_doc, dict):
                        lname = str(body.get("layout_name") or "").strip()
                        if not lname:
                            raise SafetyError("layout or layout_name is required")
                        layout_doc = ctx.store.load_layout(lname)

                    allow_quad = body.get("allow_quad_fallback", True)
                    ov_cal = ctx.store.load_calibration_overlay()
                    ext_markers = (ov_cal.get("real_bed_markers_mm") if isinstance(ov_cal, dict) else None)
                    rect, rect_info = rectify_paper_image(
                        img, ctx.vision_cfg, allow_quad_fallback=bool(allow_quad), extra_bed_markers_mm=ext_markers,
                    )
                    ts_ms = int(time.time() * 1000)
                    bg_fname = f"subpage_{ts_ms}_bg.jpg"
                    save_image(ctx.runs_dir / bg_fname, rect, quality=90)
                    save_image(ctx.runs_dir / "latest_rectified.jpg", rect, quality=90)
                    bg_url = f"/runs/{bg_fname}?t={ts_ms}"

                    if not isinstance(layout_doc.get("pages"), list) or not layout_doc["pages"]:
                        layout_doc["pages"] = [{
                            "page_index": 1,
                            "title": "第 1 页",
                            "blocks": list(layout_doc.get("blocks") or []),
                        }]
                        layout_doc.pop("blocks", None)
                        layout_doc["schema_version"] = "sciscribe-layout-v2"

                    replace_idx = body.get("replace_page_index")
                    sub_title = str(body.get("page_title") or "").strip()
                    add_starter = bool(body.get("add_starter_block", True))
                    if replace_idx is not None and 1 <= int(replace_idx) <= len(layout_doc["pages"]):
                        target_idx = int(replace_idx)
                        old_pg = layout_doc["pages"][target_idx - 1]
                        sub = build_diy_subpage_from_rectified(
                            rect,
                            px_per_mm=ctx.vision_cfg.rectified_px_per_mm,
                            env=ctx.daemon.env,
                            calibration_overlay=ctx.store.load_calibration_overlay(),
                            page_index=target_idx,
                            title=sub_title or str(old_pg.get("title") or f"第 {target_idx} 页"),
                            bg_preview_url=bg_url,
                            add_starter_block=False,
                        )
                        sub["blocks"] = list(old_pg.get("blocks") or [])
                        sub["locked_zones"] = list(old_pg.get("locked_zones") or [])
                        layout_doc["pages"][target_idx - 1] = sub
                    else:
                        target_idx = len(layout_doc["pages"]) + 1
                        sub = build_diy_subpage_from_rectified(
                            rect,
                            px_per_mm=ctx.vision_cfg.rectified_px_per_mm,
                            env=ctx.daemon.env,
                            calibration_overlay=ctx.store.load_calibration_overlay(),
                            page_index=target_idx,
                            title=sub_title or f"第 {target_idx} 页",
                            bg_preview_url=bg_url,
                            add_starter_block=add_starter,
                        )
                        layout_doc["pages"].append(sub)

                    save_name = str(body.get("layout_name") or layout_doc.get("name") or "").strip()
                    if body.get("save_layout", True) and save_name:
                        layout_doc = ctx.store.save_layout(save_name, layout_doc)

                    self._send_json(HTTPStatus.OK, {
                        "ok": True,
                        "page_index": target_idx,
                        "subpage": sub,
                        "layout": layout_doc,
                        "rect_info": rect_info,
                        "bg_preview_url": bg_url,
                        "precheck": precheck_layout(layout_doc, ctx.daemon.env, page_index=target_idx),
                    })
                    return

                if path in ("/paper-align/from-image", "/paper-align/from-camera"):
                    import cv2
                    import numpy as np

                    if path == "/paper-align/from-camera":
                        img = ctx.camera.capture()
                    else:
                        b64 = str(body.get("image_base64") or "").strip()
                        if "," in b64 and b64.startswith("data:"):
                            b64 = b64.split(",", 1)[1]
                        if not b64:
                            raise SafetyError("image_base64 is required")
                        raw_bytes = base64.b64decode(b64)
                        img = cv2.imdecode(np.frombuffer(raw_bytes, np.uint8), cv2.IMREAD_COLOR)
                        if img is None or img.size == 0:
                            raise SafetyError("failed to decode uploaded image (use JPG or PNG)")

                    layout_doc = body.get("layout")
                    if not isinstance(layout_doc, dict):
                        lname = str(body.get("layout_name") or "").strip()
                        layout_doc = ctx.store.load_layout(lname) if lname else {"pages": []}

                    ov_cal = ctx.store.load_calibration_overlay()
                    ext_markers = (ov_cal.get("real_bed_markers_mm") if isinstance(ov_cal, dict) else None)
                    res = align_live_photo_to_layout(
                        img,
                        layout_doc,
                        ctx.vision_cfg,
                        ctx.runs_dir,
                        target_page_index=int(body["page_index"]) if body.get("page_index") else None,
                        auto_match_page=bool(body.get("auto_match_page", True)),
                        extra_bed_markers_mm=ext_markers,
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/layouts/import-pdf":
                    b64 = str(body.get("pdf_base64") or "").strip()
                    if "," in b64 and b64.startswith("data:"):
                        b64 = b64.split(",", 1)[1]
                    if not b64:
                        raise SafetyError("pdf_base64 is required")
                    pdf_bytes = base64.b64decode(b64)
                    raw_name = str(body.get("name") or f"pdf_report_{time.strftime('%m%d_%H%M')}").strip()
                    safe_name = "".join(c for c in raw_name if c.isalnum() or c in ("-", "_")) or f"pdf_{uuid.uuid4().hex[:6]}"
                    paper_obj = body.get("paper")
                    if not isinstance(paper_obj, dict) and body.get("base_layout_name"):
                        paper_obj = ctx.store.load_layout(str(body["base_layout_name"])).get("paper")
                    res = import_pdf_to_layout(
                        pdf_bytes,
                        paper=paper_obj,
                        env=ctx.daemon.env,
                        calibration_overlay=ctx.store.load_calibration_overlay(),
                        mode=str(body.get("mode") or "reflow"),
                        pen_layer=str(body.get("pen_layer") or "pen_1_black"),
                        font_size_mm=float(body["font_size_mm"]) if body.get("font_size_mm") else None,
                        line_pitch_mm=float(body["line_pitch_mm"]) if body.get("line_pitch_mm") else None,
                        style_preset=str(body.get("style_preset") or "highschool_normal"),
                        max_pages=int(body.get("max_pages", 12)),
                        page_range=body.get("page_range"),
                        name=safe_name,
                        include_figure_boxes=bool(body.get("include_figure_boxes", True)),
                    )
                    if body.get("save_layout", True):
                        res["layout"] = ctx.store.save_layout(safe_name, res["layout"])
                    res["precheck"] = precheck_layout(res["layout"], ctx.daemon.env, page_index=1)
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/calibrate/recommend-z":
                    jid = str(body.get("job_id", ""))
                    rec = ctx.jobs.get_job(jid)
                    if rec is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "code": "NOT_FOUND", "error": f"job {jid!r} not found"})
                        return
                    self._send_json(HTTPStatus.OK, recommend_z_from_job(rec))
                    return

                if path == "/dry-run":
                    rec = ctx.jobs.dry_run(body)
                    self._send_json(HTTPStatus.OK, {"ok": True, "job": rec})
                    return

                if path == "/arm":
                    jid = str(body.get("job_id", ""))
                    phash = body.get("payload_hash")
                    ttl = body.get("ttl_seconds", 120.0)
                    res = ctx.jobs.arm(jid, str(phash) if phash else None, ttl_seconds=ttl)
                    self._send_json(HTTPStatus.OK, {"ok": True, **res})
                    return

                if path == "/run":
                    jid = str(body.get("job_id", ""))
                    tok = str(body.get("arm_token", ""))
                    # P0-3 v0.4.2: STRICT boolean checks on safety gates (reject null / "false"!)
                    for bname, bdef in (("use_camera", True), ("require_registration", True), ("async", False)):
                        if bname in body and not isinstance(body[bname], bool):
                            raise SafetyError(f"{bname} must be boolean (true/false), got {body[bname]!r}")
                    use_cam = body["use_camera"] if "use_camera" in body else True
                    req_reg = body["require_registration"] if "require_registration" in body else True
                    async_run = body["async"] if "async" in body else False
                    rec = ctx.jobs.run(
                        jid, tok,
                        use_camera=use_cam,
                        require_registration=req_reg,
                        async_run=async_run,
                    )
                    if rec.get("vision") and rec["vision"].get("preview"):
                        rec["vision"]["preview_url"] = f"/runs/{jid}/diff.jpg?t={int(time.time() * 1000)}"
                    ok = True if async_run else bool(rec.get("experiment_ok", (rec.get("execution") or {}).get("ok", False)))
                    self._send_json(HTTPStatus.OK, {
                        "ok": ok,
                        "motion_ok": rec.get("motion_ok"),
                        "vision_ok": rec.get("vision_ok"),
                        "quality_ok": rec.get("quality_ok"),
                        "experiment_ok": rec.get("experiment_ok"),
                        "async": async_run,
                        "job": rec,
                    })
                    return

                if path == "/pens/park-swap":
                    target_pen = body.get("target_pen_id")
                    if target_pen:
                        ctx.store.get_pen_profile(str(target_pen))  # strict existence check!
                    res = ctx.daemon.park_for_pen_swap(str(target_pen) if target_pen else None)
                    ctx.jobs._sync_expired_arm()
                    self._send_json(HTTPStatus.OK, {"ok": True, **res})
                    return

                if path == "/pens/confirm-swap":
                    pid = str(body.get("active_pen_id") or "")
                    ctx.store.get_pen_profile(pid)  # strict existence check (no fallback!)
                    res = ctx.daemon.confirm_pen_changed(
                        pid,
                        pen_mounted_confirmed=body.get("pen_mounted_confirmed", False),
                        z_rechecked_confirmed=body.get("z_rechecked_confirmed", False),
                    )
                    ctx.jobs._sync_expired_arm()
                    self._send_json(HTTPStatus.OK, {"ok": True, **res})
                    return

                if path == "/pens/compute-offset":
                    res = compute_pen_swap_offset(
                        body.get("ref_pts_mm") or [],
                        body.get("measured_pts_mm") or [],
                        max_divergence_mm=float(body.get("max_divergence_mm", 1.2)),
                    )
                    if res.get("ok") and body.get("apply_to_pen_id"):
                        pid = str(body["apply_to_pen_id"])
                        with ctx.daemon._lock:
                            ctx.daemon._expire_arm_locked()
                            if ctx.daemon._state in ("RUNNING", "ARMED") or ctx.daemon._worker_busy:
                                raise SafetyError(f"cannot apply offset while state is {ctx.daemon._state}")
                            ctx.store.save_pen_profiles({
                                pid: {"offset_dx_mm": res["offset_dx_mm"], "offset_dy_mm": res["offset_dy_mm"]}
                            })
                            ctx.daemon._verification_epoch += 1
                        res["applied_to_pen_id"] = pid
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/layouts/precheck":
                    doc = body.get("layout", body)
                    pidx = int(body.get("page_index", 1))
                    check = precheck_layout(doc, ctx.daemon.env, page_index=pidx)
                    self._send_json(HTTPStatus.OK, {"ok": True, "precheck": check})
                    return

                if path == "/layouts/render-vectors":
                    doc = body.get("layout", body)
                    pen_layer = body.get("pen_layer")
                    se2 = body.get("se2")
                    pidx = int(body.get("page_index", 1))
                    pen_prof = ctx.store.get_pen_profile(str(body["pen_id"])) if body.get("pen_id") else None
                    res = render_layout_vectors(
                        doc, ctx.daemon.env,
                        pen_layer_filter=pen_layer,
                        se2=se2,
                        page_index=pidx,
                        pen_profile=pen_prof,
                    )
                    slim_blocks = [
                        {k: v for k, v in b.items() if k != "polylines"}
                        for b in res["blocks"]
                    ]
                    self._send_json(HTTPStatus.OK, {
                        "ok": True,
                        "engine": res["engine"],
                        "page_index": res["page_index"],
                        "page_count": res["page_count"],
                        "precheck": res["precheck"],
                        "blocks": slim_blocks,
                    })
                    return

                if path == "/layouts/render-preview":
                    doc = body.get("layout", body)
                    pidx = int(body.get("page_index", 1))
                    bg = None
                    if body.get("use_rectified_bg"):
                        rp = ctx.runs_dir / "latest_rectified.jpg"
                        if rp.is_file():
                            import cv2
                            import numpy as np
                            bg = cv2.imdecode(np.frombuffer(rp.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
                    out_png = ctx.runs_dir / "latest_layout_preview.png"
                    info = render_layout_preview_png(
                        doc, ctx.daemon.env, out_png,
                        bg_img_bgr=bg, se2=body.get("se2"),
                        page_index=pidx, pen_layer_filter=body.get("pen_layer"),
                    )
                    info["preview_url"] = f"/runs/latest_layout_preview.png?t={int(time.time() * 1000)}"
                    self._send_json(HTTPStatus.OK, {"ok": True, **info})
                    return

                if path == "/layouts/to-batch":
                    doc = body.get("layout")
                    if not isinstance(doc, dict) and body.get("name"):
                        doc = ctx.store.load_layout(str(body["name"]))
                    ao_raw = body.get("allow_overlap", False)
                    if not isinstance(ao_raw, bool):
                        raise SafetyError(f"allow_overlap must be boolean, got {ao_raw!r}")
                    spec = {
                        "job_type": "layout_document",
                        "layout": doc,
                        "pen_layer": body.get("pen_layer"),
                        "pen_id": body.get("pen_id"),
                        "page_index": int(body.get("page_index", 1)),
                        "segment_index": body.get("segment_index"),
                        "se2": body.get("se2"),
                        "sheet_id": body.get("sheet_id", ""),
                        "allow_overlap": ao_raw,
                    }
                    rec = ctx.jobs.dry_run(spec)
                    self._send_json(HTTPStatus.OK, {"ok": True, "job": rec})
                    return

                if path.startswith("/sheets/") and path.endswith("/free-slot"):
                    sid = path[len("/sheets/"):-len("/free-slot")]
                    w_mm = float(body.get("width_mm", 30.0))
                    h_mm = float(body.get("height_mm", 35.0))
                    slot = ctx.store.find_free_slot(sid, w_mm, h_mm, ctx.daemon.env)
                    self._send_json(HTTPStatus.OK, {"ok": slot is not None, "sheet_id": sid, "slot": slot})
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "code": "NOT_FOUND", "error": f"unknown endpoint {path}"})
            except SafetyError as exc:
                self._send_json(HTTPStatus.UNPROCESSABLE_ENTITY, {"ok": False, "code": "SAFETY_REJECTED", "error": str(exc)})
            except (CameraError, TransportError) as exc:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "code": "DEVICE_ERROR", "error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "code": "INTERNAL_ERROR", "error": str(exc)})

    return Handler


def create_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8790,
    serial_port: str | None = None,
    camera_url: str | None = None,
    usb_camera: int | None = None,
    base_dir: Path | None = None,
    runs_dir: Path | None = None,
    api_token: str | None = None,
    z_max_mm: float | None = None,
    transport_override=None,
    camera_override=None,
    env_override: MachineEnvelope | None = None,
    vision_cfg_override: VisionConfig | None = None,
) -> tuple[ThreadingHTTPServer, WorkbenchContext]:
    if host not in ("127.0.0.1", "localhost"):
        raise SafetyError("sciscribe-workbench binds ONLY to 127.0.0.1 for hardware safety")

    bdir = base_dir or (runs_dir.parent if runs_dir is not None else Path(__file__).resolve().parent.parent)
    rdir = runs_dir or (bdir / "runs")
    rdir.mkdir(parents=True, exist_ok=True)
    store = ProfileStore(bdir)

    m_prof = store.load_machine_profile()
    v_prof = store.load_vision_profile()
    if z_max_mm is not None:
        m_prof["z_max_mm"] = z_max_mm

    eff_serial_port = serial_port if serial_port is not None else (m_prof.get("serial_port") or None)
    if transport_override is not None:
        transport = transport_override
    elif eff_serial_port:
        transport = RealGrblTransport(eff_serial_port, baudrate=int(m_prof.get("baudrate", 115200)))
    else:
        transport = MockGrblTransport()

    env = env_override if env_override is not None else machine_profile_to_envelope(m_prof, is_mock=transport.is_mock)

    if camera_override is not None:
        camera = camera_override
    elif camera_url:
        camera = IpWebcamSource(camera_url)
    elif usb_camera is not None:
        camera = UsbCameraSource(usb_camera)
    else:
        camera = build_camera_from_profile(v_prof)

    # P0 #8: Enforce real-serial + mock-camera prohibition at server construction!
    if (not transport.is_mock) and camera.is_mock:
        raise SafetyError(
            "real serial port cannot start with Mock camera; configure --camera-url, --usb-camera, "
            "or update config/vision_profile.json"
        )

    v_cfg = vision_cfg_override if vision_cfg_override is not None else vision_config_from_profile(v_prof)
    token = api_token or secrets.token_hex(16)
    daemon = SerialDaemon(transport, env)
    ctx = WorkbenchContext(daemon, camera, bdir, rdir, store, api_token=token, vision_cfg=v_cfg)
    httpd = ThreadingHTTPServer((host, port), make_handler(ctx))

    # Write token strictly inside state/.workbench_token (OUTSIDE static /runs/!)
    store.token_file.write_text(json.dumps({
        "url": f"http://127.0.0.1:{httpd.server_port}",
        "token": ctx.api_token,
        "serial": ctx.daemon.transport.name,
        "camera": ctx.camera.label,
    }, indent=2), encoding="utf-8")
    return httpd, ctx


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="sciscribe-workbench v0.2 local server (127.0.0.1 only)")
    ap.add_argument("--port-http", type=int, default=8790, help="Local HTTP port (default 8790)")
    ap.add_argument("--port", dest="serial_port", default=None, help="Real serial port e.g. COM3 (omit for Mock/profile)")
    ap.add_argument("--camera-url", default=None, help="IP Webcam URL e.g. http://<phone-ip>:8080/shot.jpg")
    ap.add_argument("--usb-camera", type=int, default=None, help="USB camera index e.g. 0")
    ap.add_argument("--z-max", type=float, default=None, help="Override hard Z depth ceiling in mm")
    ap.add_argument("--token", default=None, help="Fixed API token (optional)")
    args = ap.parse_args(argv)

    base_dir = Path(__file__).resolve().parent.parent
    httpd, ctx = create_server(
        host="127.0.0.1",
        port=args.port_http,
        serial_port=args.serial_port,
        camera_url=args.camera_url,
        usb_camera=args.usb_camera,
        base_dir=base_dir,
        api_token=args.token,
        z_max_mm=args.z_max,
    )

    print(f"sciscribe-workbench v0.2 running on http://127.0.0.1:{httpd.server_port}")
    print(f"  Serial : {ctx.daemon.transport.name} (mock={ctx.daemon.transport.is_mock})")
    print(f"  Camera : {ctx.camera.label}")
    print(f"  Token  : stored in {ctx.store.token_file}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        ctx.daemon.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
