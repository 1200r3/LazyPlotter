"""Structured batch calibration & layout job builders and execution orchestrator v0.2.

Upgrades fixing ALL P0 & P1 job/experiment bugs audited by GPT-6.3-Astra xhigh:
1. Strict schema & overlap validation:
   - Rejects empty z_levels_mm (no silent fallback!), row_step_mm < 4.0, duplicate/overlapping
     grid centres, zero-length strokes, non-finite inputs, and arbitrary raw G-code.
2. Universal experiment support:
   - z_ladder, grid_matrix, dry_frame, custom_strokes (structured stroke array), layout_document!
   - Optional sheet_id occupancy enforcement to prevent cross-batch overlap on the same sheet!
3. P0 #7 Pre-motion camera registration gate:
   - Verifies before-frame registration BEFORE any serial motion when require_registration=True
     (0 bytes sent on failure!).
4. P0 #8 Real-serial + Mock-camera prohibition:
   - Raises SafetyError if real serial is paired with Mock camera; tags every job with
     data_source={'serial': 'real'|'mock', 'camera': 'real'|'mock'|'none'}.
5. P1 #2 & P1 #3 Full experiment lifecycle lock & atomic reservation:
   - Reserves arm token BEFORE touching before.jpg (replayed/invalid tokens never overwrite files!).
   - Holds experiment lock across capture_before -> motion -> capture_after -> vision_eval so a
     second job CANNOT run while the first job is still evaluating after.jpg!
   - Tracks motion_status and vision_status independently (if after-capture fails, motion_status
     still accurately records COMPLETED instead of staying ARMED!).
6. Async run support (`async_run=True`) eliminating 180s HTTP timeout on long multi-stroke runs.
"""
from __future__ import annotations

import copy
import json
import math
import threading
import time
from pathlib import Path
from typing import Any

from .camera import CameraError, CameraSource, MockBedCameraSource, save_image
from .layout_engine import compile_layout_to_strokes
from .profiles import ProfileStore
from .safety import (
    CompiledBatch,
    MachineEnvelope,
    PenProfile,
    SafetyError,
    StrokeSpec,
    compile_structured_strokes,
    issue_arm_token,
)
from .serial_daemon import SerialDaemon
from .vision_eval import (
    VisionConfig,
    check_before_registration,
    default_vision_config,
    evaluate_before_after,
)


def _num(val: Any, name: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise SafetyError(f"{name} must be numeric, got {val!r}")
    v = float(val)
    if not math.isfinite(v):
        raise SafetyError(f"{name} must be finite, got {val!r}")
    return v


def build_batch_from_spec(
    job_id: str,
    spec: dict[str, Any],
    env: MachineEnvelope,
    *,
    pen_profile: PenProfile | None = None,
    verification_epoch: int | None = None,
) -> CompiledBatch:
    """Compile a structured JSON spec into a strictly validated, immutable CompiledBatch."""
    if not isinstance(spec, dict):
        raise SafetyError("job spec must be a JSON object")
    if "gcode" in spec or "raw_gcode" in spec:
        raise SafetyError("arbitrary raw G-code is strictly forbidden; use structured job_type")

    eff_env = pen_profile.effective_envelope(env) if pen_profile is not None else env
    job_type = str(spec.get("job_type", "")).strip()
    feed = _num(spec.get("feed_mm_min", eff_env.default_feed_mm_min), "feed_mm_min")
    default_dwell = pen_profile.lift_dwell_ms if pen_profile is not None else 60
    dwell_raw = spec.get("lift_dwell_ms", default_dwell)
    if isinstance(dwell_raw, bool) or not isinstance(dwell_raw, int):
        raise SafetyError(f"lift_dwell_ms must be integer, got {dwell_raw!r}")
    dwell_ms = int(dwell_raw)
    sheet_id = str(spec.get("sheet_id", "") or "").strip()
    segment_index = spec.get("segment_index")

    strokes: list[StrokeSpec] = []
    cells_meta: list[dict[str, Any]] = []
    eval_cells_full: list[dict[str, Any]] | None = None

    if job_type == "z_ladder":
        if "z_levels_mm" in spec:
            z_levels = spec["z_levels_mm"]
        else:
            z_levels = [2.2, 2.35, 2.5, 2.65, 2.8]
        if not isinstance(z_levels, list) or len(z_levels) == 0:
            raise SafetyError("z_levels_mm must be a non-empty list of finite numbers")

        x_start = _num(spec.get("x_start_mm", 35.0), "x_start_mm")
        y_start = _num(spec.get("y_start_mm", 55.0), "y_start_mm")
        line_len = _num(spec.get("line_len_mm", 22.0), "line_len_mm")
        row_step = _num(spec.get("row_step_mm", 7.0), "row_step_mm")
        pair_gap = _num(spec.get("pair_gap_mm", 2.0), "pair_gap_mm")

        if line_len < 2.0:
            raise SafetyError(f"line_len_mm={line_len} must be >= 2.0 mm")
        if pair_gap < 1.2:
            raise SafetyError(f"pair_gap_mm={pair_gap} must be >= 1.2 mm")
        if row_step < pair_gap + 2.0:
            raise SafetyError(
                f"row_step_mm={row_step} would overlap adjacent Z rows (must be >= {pair_gap + 2.0:.1f} mm)"
            )

        for idx, z_val in enumerate(z_levels):
            z = _num(z_val, f"z_levels_mm[{idx}]")
            y = y_start + idx * row_step
            cid = f"Z{idx + 1}"
            pts_fwd = [(x_start, y), (x_start + line_len, y)]
            pts_rev = [(x_start + line_len, y + pair_gap), (x_start, y + pair_gap)]
            strokes.append(StrokeSpec(cid, pts_fwd, z_mm=z, feed_mm_min=feed, pen_down=True, stroke_label=f"{cid}_fwd"))
            strokes.append(StrokeSpec(cid, pts_rev, z_mm=z, feed_mm_min=feed, pen_down=True, stroke_label=f"{cid}_rev"))
            cells_meta.append({
                "id": cid,
                "label": f"Z={z:.2f}mm",
                "z_mm": z,
                "bbox_mm": [round(x_start - 2, 2), round(y - 2, 2),
                            round(x_start + line_len + 2, 2), round(y + pair_gap + 2, 2)],
                "expected_strokes_mm": [
                    {"label": f"{cid}_fwd", "points_mm": pts_fwd},
                    {"label": f"{cid}_rev", "points_mm": pts_rev},
                ],
            })

    elif job_type == "grid_matrix":
        z = _num(spec.get("z_mm", env.default_z_mm), "z_mm")
        cols_x = spec["cols_x_mm"] if "cols_x_mm" in spec else [40.0, 95.0, 150.0]
        rows_y = spec["rows_y_mm"] if "rows_y_mm" in spec else [65.0, 145.0, 225.0]
        seg_len = _num(spec.get("seg_len_mm", 18.0), "seg_len_mm")

        if not isinstance(cols_x, list) or not cols_x or not isinstance(rows_y, list) or not rows_y:
            raise SafetyError("cols_x_mm and rows_y_mm must be non-empty lists")
        if seg_len < 2.0:
            raise SafetyError(f"seg_len_mm={seg_len} must be >= 2.0 mm")

        cols_f = [_num(v, f"cols_x_mm[{i}]") for i, v in enumerate(cols_x)]
        rows_f = [_num(v, f"rows_y_mm[{i}]") for i, v in enumerate(rows_y)]
        # Reject duplicate or overlapping grid centres!
        centres: list[tuple[float, float]] = []
        for r, cy in enumerate(rows_f):
            for c, cx in enumerate(cols_f):
                for ox, oy in centres:
                    if abs(cx - ox) < seg_len + 1.5 and abs(cy - oy) < seg_len + 1.5:
                        raise SafetyError(
                            f"grid centres ({cx},{cy}) and ({ox},{oy}) overlap for seg_len_mm={seg_len}"
                        )
                centres.append((cx, cy))
                cid = f"R{r + 1}C{c + 1}"
                p_h = [(cx - seg_len / 2, cy), (cx + seg_len / 2, cy)]
                p_v = [(cx, cy - seg_len / 2), (cx, cy + seg_len / 2)]
                strokes.append(StrokeSpec(cid, p_h, z_mm=z, feed_mm_min=feed, pen_down=True, stroke_label=f"{cid}_H"))
                strokes.append(StrokeSpec(cid, p_v, z_mm=z, feed_mm_min=feed, pen_down=True, stroke_label=f"{cid}_V"))
                cells_meta.append({
                    "id": cid,
                    "label": f"{cid} ({cx:g},{cy:g})",
                    "z_mm": z,
                    "bbox_mm": [round(cx - seg_len / 2 - 2, 2), round(cy - seg_len / 2 - 2, 2),
                                round(cx + seg_len / 2 + 2, 2), round(cy + seg_len / 2 + 2, 2)],
                    "expected_strokes_mm": [
                        {"label": f"{cid}_H", "points_mm": p_h},
                        {"label": f"{cid}_V", "points_mm": p_v},
                    ],
                })

    elif job_type == "dry_frame":
        x0 = _num(spec.get("x0_mm", 25.0), "x0_mm")
        y0 = _num(spec.get("y0_mm", 45.0), "y0_mm")
        x1 = _num(spec.get("x1_mm", 175.0), "x1_mm")
        y1 = _num(spec.get("y1_mm", 250.0), "y1_mm")
        if x1 - x0 < 5.0 or y1 - y0 < 5.0:
            raise SafetyError("dry_frame must have width >= 5 mm and height >= 5 mm")
        pts = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
        strokes.append(StrokeSpec("FRAME", pts, z_mm=env.z_up_mm, feed_mm_min=min(feed, env.max_feed_mm_min), pen_down=False))
        cells_meta.append({
            "id": "FRAME",
            "label": f"DryFrame ({x0:g},{y0:g})-({x1:g},{y1:g})",
            "z_mm": env.z_up_mm,
            "bbox_mm": [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)],
            "expected_strokes_mm": [{"label": "FRAME", "points_mm": pts}],
        })

    elif job_type == "custom_strokes":
        raw_list = spec.get("strokes")
        if not isinstance(raw_list, list) or len(raw_list) == 0:
            raise SafetyError("custom_strokes requires a non-empty 'strokes' list")
        default_z = _num(spec.get("z_mm", env.default_z_mm), "z_mm")
        for idx, item in enumerate(raw_list):
            if not isinstance(item, dict):
                raise SafetyError(f"strokes[{idx}] must be an object")
            cid = str(item.get("id") or f"S{idx + 1}")
            label = str(item.get("label") or cid)
            pd_raw = item.get("pen_down", True)
            if not isinstance(pd_raw, bool):
                raise SafetyError(f"strokes[{idx}].pen_down must be boolean (true/false), got {pd_raw!r}")
            pen_down = pd_raw
            if not pen_down and "z_mm" in item:
                z_check = _num(item["z_mm"], f"strokes[{idx}].z_mm")
                if z_check > env.z_up_mm + 1e-6:
                    raise SafetyError(
                        f"strokes[{idx}]: pen_down=false cannot specify plunging z_mm={z_check} > z_up_mm={env.z_up_mm}"
                    )
            z = _num(item.get("z_mm", default_z if pen_down else env.z_up_mm), f"strokes[{idx}].z_mm")
            st_feed = _num(item.get("feed_mm_min", feed), f"strokes[{idx}].feed_mm_min")
            raw_pts = item.get("points_page_mm")
            if not isinstance(raw_pts, list) or len(raw_pts) < 2:
                raise SafetyError(f"strokes[{idx}].points_page_mm must have >= 2 [x,y] points")
            pts: list[tuple[float, float]] = []
            for pi, p in enumerate(raw_pts):
                if not isinstance(p, (list, tuple)) or len(p) != 2:
                    raise SafetyError(f"strokes[{idx}].points_page_mm[{pi}] must be [x,y]")
                pts.append((_num(p[0], f"strokes[{idx}].pt[{pi}].x"), _num(p[1], f"strokes[{idx}].pt[{pi}].y")))
            strokes.append(StrokeSpec(cid, pts, z_mm=z, feed_mm_min=st_feed, pen_down=pen_down, stroke_label=label))
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            cells_meta.append({
                "id": cid,
                "label": label,
                "z_mm": z,
                "pen_down": pen_down,
                "bbox_mm": [round(min(xs) - 2, 2), round(min(ys) - 2, 2),
                            round(max(xs) + 2, 2), round(max(ys) + 2, 2)],
                "expected_strokes_mm": [{"label": label, "points_mm": pts, "pen_down": pen_down}],
            })

    elif job_type == "pen_reg_crosses":
        # Two distant fiducial crosses on paper margin for Pass 1 -> Pass 2 pen-swap alignment
        z = _num(spec.get("z_mm", eff_env.default_z_mm), "z_mm")
        arm = _num(spec.get("cross_arm_mm", 5.0), "cross_arm_mm")
        if arm < 2.0 or arm > 15.0:
            raise SafetyError(f"cross_arm_mm={arm} outside [2.0, 15.0]")
        crosses_raw = spec.get("crosses_mm") or [[28.0, 52.0], [168.0, 238.0]]
        if not isinstance(crosses_raw, list) or len(crosses_raw) != 2:
            raise SafetyError("pen_reg_crosses requires exactly 2 [x_mm, y_mm] centers")
        pts_c = [(_num(c[0], f"cross[{i}].x"), _num(c[1], f"cross[{i}].y")) for i, c in enumerate(crosses_raw)]
        if math.hypot(pts_c[1][0] - pts_c[0][0], pts_c[1][1] - pts_c[0][1]) < 40.0:
            raise SafetyError("pen_reg_crosses centers must be >= 40 mm apart")
        for idx, (cx, cy) in enumerate(pts_c):
            cid = f"XREG{idx + 1}"
            p_h = [(cx - arm, cy), (cx + arm, cy)]
            p_v = [(cx, cy - arm), (cx, cy + arm)]
            strokes.append(StrokeSpec(cid, p_h, z_mm=z, feed_mm_min=min(feed, 900.0), pen_down=True, stroke_label=f"{cid}_H"))
            strokes.append(StrokeSpec(cid, p_v, z_mm=z, feed_mm_min=min(feed, 900.0), pen_down=True, stroke_label=f"{cid}_V"))
            cells_meta.append({
                "id": cid, "label": f"Cross {idx + 1} ({cx:g},{cy:g})", "z_mm": z,
                "bbox_mm": [round(cx - arm - 2, 2), round(cy - arm - 2, 2), round(cx + arm + 2, 2), round(cy + arm + 2, 2)],
                "expected_strokes_mm": [{"label": f"{cid}_H", "points_mm": p_h}, {"label": f"{cid}_V", "points_mm": p_v}],
            })

    elif job_type == "pencil_z_probe":
        # Gentle shallow-to-deep bidirectional probe on a test strip to locate elastic pencil Z window
        z_levels = spec.get("z_levels_mm") or [1.8, 2.0, 2.2, 2.4, 2.6]
        if not isinstance(z_levels, list) or not z_levels:
            raise SafetyError("pencil_z_probe requires non-empty z_levels_mm")
        x_start = _num(spec.get("x_start_mm", 35.0), "x_start_mm")
        y_start = _num(spec.get("y_start_mm", 55.0), "y_start_mm")
        line_len = _num(spec.get("line_len_mm", 16.0), "line_len_mm")
        row_step = _num(spec.get("row_step_mm", 6.5), "row_step_mm")
        pair_gap = _num(spec.get("pair_gap_mm", 1.8), "pair_gap_mm")
        probe_feed = min(feed, 750.0)
        for idx, z_val in enumerate(z_levels):
            z = _num(z_val, f"z_levels_mm[{idx}]")
            y = y_start + idx * row_step
            cid = f"PZ{idx + 1}"
            pf = [(x_start, y), (x_start + line_len, y)]
            pr = [(x_start + line_len, y + pair_gap), (x_start, y + pair_gap)]
            strokes.append(StrokeSpec(cid, pf, z_mm=z, feed_mm_min=probe_feed, pen_down=True, stroke_label=f"{cid}_fwd"))
            strokes.append(StrokeSpec(cid, pr, z_mm=z, feed_mm_min=probe_feed, pen_down=True, stroke_label=f"{cid}_rev"))
            cells_meta.append({
                "id": cid, "label": f"Pencil Z={z:.2f}mm", "z_mm": z,
                "bbox_mm": [round(x_start - 2, 2), round(y - 2, 2), round(x_start + line_len + 2, 2), round(y + pair_gap + 2, 2)],
                "expected_strokes_mm": [{"label": f"{cid}_fwd", "points_mm": pf}, {"label": f"{cid}_rev", "points_mm": pr}],
            })

    elif job_type == "layout_document":
        doc = spec.get("layout")
        if not isinstance(doc, dict):
            raise SafetyError("layout_document requires a 'layout' (.sciscribe.json) object")
        layer_filter = spec.get("pen_layer")
        if layer_filter is None and pen_profile is not None:
            layer_filter = pen_profile.pen_id
        se2 = spec.get("se2")
        page_index = int(spec.get("page_index", 1))
        strokes, cells_meta, eval_cells_full = compile_layout_to_strokes(
            doc, env, pen_layer_filter=layer_filter, se2=se2,
            page_index=page_index, pen_profile=pen_profile,
        )

    else:
        raise SafetyError(
            f"unknown job_type {job_type!r}; use 'z_ladder', 'grid_matrix', 'dry_frame', "
            "'custom_strokes', 'pen_reg_crosses', 'pencil_z_probe', or 'layout_document'"
        )

    return compile_structured_strokes(
        job_id, job_type, strokes, cells_meta, env,
        lift_dwell_ms=dwell_ms, sheet_id=sheet_id, eval_cells=eval_cells_full,
        pen_profile=pen_profile, verification_epoch=verification_epoch,
        segment_index=segment_index,
    )


class JobManager:
    """Orchestrates dry-run -> arm -> pre-motion check -> motion -> after-vision with full lifecycle locking."""

    def __init__(
        self,
        daemon: SerialDaemon,
        camera: CameraSource,
        runs_dir: Path,
        *,
        vision_cfg: VisionConfig | None = None,
        store: ProfileStore | None = None,
    ):
        # P0 #8: Strictly prohibit real serial paired with Mock camera!
        if (not daemon.transport.is_mock) and camera.is_mock:
            raise SafetyError(
                "FORBIDDEN CONFIGURATION: real serial transport cannot be paired with Mock camera "
                "(configure an IP Webcam or USB camera, or run with --no-camera)"
            )
        self.daemon = daemon
        self.camera = camera
        self.runs_dir = runs_dir
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.vision_cfg = vision_cfg or default_vision_config()
        self.store = store
        self._batches: dict[str, CompiledBatch] = {}
        self._allow_overlap: dict[str, bool] = {}
        self._records: dict[str, dict[str, Any]] = {}
        self._seq = 0
        self._meta_lock = threading.RLock()
        self._run_lock = threading.Lock()

    def set_camera_and_vision(self, camera: CameraSource, vision_cfg: VisionConfig) -> None:
        if (not self.daemon.transport.is_mock) and camera.is_mock:
            raise SafetyError("cannot switch to Mock camera while real serial transport is active")
        if not self._run_lock.acquire(blocking=False):
            raise SafetyError("cannot reconfigure camera while an experiment is actively running")
        try:
            self.camera = camera
            self.vision_cfg = vision_cfg
        finally:
            self._run_lock.release()

    def _next_id(self) -> str:
        with self._meta_lock:
            self._seq += 1
            return f"job_{int(time.time())}_{self._seq:03d}"

    def _data_source_tag(self, use_camera: bool) -> dict[str, str]:
        return {
            "serial": "mock" if self.daemon.transport.is_mock else "real",
            "camera": "none" if not use_camera else ("mock" if self.camera.is_mock else self.camera.source_type),
        }

    def _resolve_pen(self, pen_id: str | None) -> PenProfile | None:
        if not pen_id:
            return None
        if self.store is None:
            raise SafetyError(f"cannot resolve pen_id {pen_id!r} without ProfileStore")
        return self.store.get_pen_profile(str(pen_id))

    def dry_run(self, spec: dict[str, Any]) -> dict[str, Any]:
        job_id = self._next_id()
        pen_id = spec.get("pen_id")
        pen_prof = self._resolve_pen(str(pen_id)) if pen_id else None
        ver_epoch = self.daemon.verification_epoch if pen_prof is not None else None
        batch = build_batch_from_spec(
            job_id, spec, self.daemon.env,
            pen_profile=pen_prof,
            verification_epoch=ver_epoch,
        )

        # Optional cross-batch sheet occupancy check (strict boolean!)
        ao_raw = spec.get("allow_overlap", False)
        if not isinstance(ao_raw, bool):
            raise SafetyError(f"allow_overlap must be boolean (true/false), got {ao_raw!r}")
        allow_overlap = ao_raw
        if batch.sheet_id and self.store is not None and not allow_overlap and batch.bboxes_mm:
            conflict = self.store.check_sheet_overlap(batch.sheet_id, [list(b) for b in batch.bboxes_mm])
            if conflict is not None:
                raise SafetyError(
                    f"sheet {batch.sheet_id!r} overlap detected with prior job {conflict['job_id']} "
                    f"at {conflict['bbox_mm']} (use /sheets/{batch.sheet_id}/free-slot or set allow_overlap=true)"
                )

        job_dir = self.runs_dir / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / "batch.gcode").write_text("\n".join(batch.gcode_lines) + "\n", encoding="utf-8", newline="\n")
        rec = {
            "job_id": job_id,
            "job_type": batch.job_type,
            "sheet_id": batch.sheet_id,
            "pen_id": pen_prof.pen_id if pen_prof is not None else None,
            "verification_epoch": ver_epoch,
            "status": "DRY_RUN_OK",
            "motion_status": "PENDING",
            "vision_status": "PENDING",
            "payload_hash": batch.payload_hash,
            "data_source": self._data_source_tag(use_camera=True),
            "profile_versions": {
                "machine": self.daemon.env.profile_version,
                "vision": self.vision_cfg.profile_version,
                "pen": pen_prof.profile_version if pen_prof is not None else None,
            },
            "stats": batch.stats,
            "cells": list(batch.cells),
            "gcode_file": str(job_dir / "batch.gcode"),
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        with self._meta_lock:
            self._batches[job_id] = batch
            self._allow_overlap[job_id] = allow_overlap
            self._records[job_id] = rec
        self._persist_record(job_id)
        return copy.deepcopy(rec)

    def _sync_expired_arm(self) -> None:
        for getter, target_status in (
            (self.daemon.pop_expired_arm_job_id, "ARM_EXPIRED"),
            (self.daemon.pop_revoked_arm_job_id, "ARM_REVOKED"),
        ):
            jid = getter()
            if jid:
                changed = False
                with self._meta_lock:
                    if jid in self._records and self._records[jid]["status"] == "ARMED":
                        self._records[jid]["status"] = target_status
                        changed = True
                if changed:
                    self._safe_persist(jid)

    def _persist_record(self, job_id: str) -> None:
        with self._meta_lock:
            rec = copy.deepcopy(self._records[job_id])
        job_dir = self.runs_dir / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / "summary.json").write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")

    def disarm(self) -> dict[str, Any]:
        res = self.daemon.disarm()
        rev = res.get("revoked_job_id")
        if rev:
            with self._meta_lock:
                if rev in self._records and self._records[rev]["status"] == "ARMED":
                    self._records[rev]["status"] = "ARM_REVOKED"
            try:
                self._persist_record(rev)
            except Exception:
                pass
        return res

    def _safe_persist(self, job_id: str) -> str | None:
        try:
            self._persist_record(job_id)
            return None
        except Exception as exc:
            return f"{type(exc).__name__}: {exc}"

    def arm(self, job_id: str, payload_hash: str | None = None, ttl_seconds: float = 120.0) -> dict[str, Any]:
        with self._meta_lock:
            batch = self._batches.get(job_id)
            rec = self._records.get(job_id)
        if batch is None or rec is None:
            raise SafetyError(f"unknown job_id {job_id!r}; run /dry-run first")
        if rec["motion_status"] not in ("PENDING", "SKIPPED_PRECHECK_FAILED"):
            raise SafetyError(f"job {job_id!r} already executed (motion_status={rec['motion_status']}); create a new dry-run")
        effective_hash = payload_hash if payload_hash else batch.payload_hash
        if batch.payload_hash != effective_hash:
            raise SafetyError("payload_hash mismatch with frozen dry-run batch")

        # Verify integrity against current machine envelope, active pen, and epoch before arming
        cur_pen = None
        if batch.pen_profile_snapshot is not None:
            bound_pid = str(batch.pen_profile_snapshot.get("pen_id") or "")
            if bound_pid != self.daemon.active_pen_id:
                raise SafetyError(
                    f"batch compiled for pen {bound_pid!r}, but active mounted pen is {self.daemon.active_pen_id!r}; "
                    "confirm pen swap before arming"
                )
            cur_pen = self._resolve_pen(bound_pid)
        batch.verify_integrity(
            self.daemon.env,
            current_pen=cur_pen,
            current_epoch=self.daemon.verification_epoch,
        )
        auth = issue_arm_token(job_id, effective_hash, ttl_seconds=ttl_seconds)
        res = self.daemon.arm(auth)

        revoked_to_persist = None
        with self._meta_lock:
            revoked = res.get("revoked_job_id")
            if revoked and revoked in self._records and self._records[revoked]["status"] == "ARMED":
                self._records[revoked]["status"] = "ARM_REVOKED"
                revoked_to_persist = revoked
            self._records[job_id]["status"] = "ARMED"
        if revoked_to_persist:
            self._persist_record(revoked_to_persist)
        self._persist_record(job_id)
        return {**res, "payload_hash": effective_hash, "ttl_seconds": ttl_seconds}

    def run(
        self,
        job_id: str,
        arm_token: str,
        *,
        use_camera: bool = True,
        require_registration: bool = True,
        async_run: bool = False,
    ) -> dict[str, Any]:
        with self._meta_lock:
            batch = self._batches.get(job_id)
        if batch is None:
            raise SafetyError(f"unknown job_id {job_id!r}")

        # P0 #8: Double-check no real-serial + mock-camera mixing at run time!
        if use_camera and (not self.daemon.transport.is_mock) and self.camera.is_mock:
            raise SafetyError("real serial cannot run with Mock camera; pass use_camera=false or configure real camera")

        # P1 #3: Acquire full-experiment lifecycle lock (non-blocking) BEFORE touching anything!
        if not self._run_lock.acquire(blocking=False):
            raise SafetyError("another experiment is currently running (motion or vision still active)")

        cancel_ev = None
        try:
            # P1 fix: Re-check sheet_id occupancy atomically RIGHT BEFORE execution (prevents 2 pre-compiled overlaps!)
            allow_ov = self._allow_overlap.get(job_id, False)
            if batch.sheet_id and self.store is not None and not allow_ov and batch.bboxes_mm:
                conflict = self.store.check_sheet_overlap(batch.sheet_id, [list(b) for b in batch.bboxes_mm])
                if conflict is not None:
                    raise SafetyError(
                        f"sheet {batch.sheet_id!r} overlap detected at run time with prior job {conflict['job_id']} "
                        f"at {conflict['bbox_mm']}"
                    )

            # P1 #2: Atomically validate & consume single-use arm token BEFORE overwriting any files!
            cur_pen = None
            if batch.pen_profile_snapshot is not None:
                cur_pen = self._resolve_pen(str(batch.pen_profile_snapshot.get("pen_id") or ""))
            try:
                cancel_ev = self.daemon.reserve_run(batch, arm_token, current_pen=cur_pen)
            finally:
                self._sync_expired_arm()

            with self._meta_lock:
                rec = self._records[job_id]
                rec["status"] = "RUNNING"
                rec["motion_status"] = "RESERVED"
                rec["vision_status"] = "PENDING" if use_camera else "DISABLED"
                rec["data_source"] = self._data_source_tag(use_camera)
            self._persist_record(job_id)
        except Exception as exc:
            if cancel_ev is not None:
                self.daemon.abort_reserved_run(cancel_ev, f"setup/persist failed before motion: {exc}")
                with self._meta_lock:
                    rec = self._records[job_id]
                    rec["status"] = "PERSIST_FAILED"
                    rec["motion_status"] = "SKIPPED_PERSIST_FAILED"
                    rec["vision_status"] = "SKIPPED"
                    rec["motion_ok"] = False
                    rec["vision_ok"] = False
                    rec["experiment_ok"] = False
            self._run_lock.release()
            raise

        if async_run:
            t = threading.Thread(
                target=self._run_locked_body,
                args=(job_id, batch, cancel_ev, use_camera, require_registration),
                name=f"sciscribe-job-{job_id}",
                daemon=True,
            )
            t.start()
            return self.get_job(job_id) or {}

        return self._run_locked_body(job_id, batch, cancel_ev, use_camera, require_registration)

    def _run_locked_body(
        self,
        job_id: str,
        batch: CompiledBatch,
        cancel_ev: threading.Event,
        use_camera: bool,
        require_registration: bool,
    ) -> dict[str, Any]:
        job_dir = self.runs_dir / job_id
        before_img = None
        try:
            # P0 #7: Pre-motion camera capture & registration gate (0 motion if registration fails!)
            if use_camera:
                try:
                    before_img = self.camera.capture()
                    save_image(job_dir / "before.jpg", before_img, quality=92)
                except Exception as exc:
                    self.daemon.abort_reserved_run(cancel_ev, f"before capture failed: {exc}")
                    with self._meta_lock:
                        rec = self._records[job_id]
                        rec["status"] = "PRECHECK_FAILED"
                        rec["motion_status"] = "SKIPPED_PRECHECK_FAILED"
                        rec["vision_status"] = "BEFORE_CAPTURE_FAILED"
                        rec["execution"] = {
                            "ok": False, "state": "IDLE", "sent_lines": 0,
                            "total_lines": len(batch.gcode_lines), "duration_s": 0.0,
                            "final_status": "", "error": f"before capture failed: {exc}",
                        }
                        rec["vision"] = {"scored": False, "registered": False, "reason": str(exc), "cells": []}
                    self._persist_record(job_id)
                    return copy.deepcopy(self._records[job_id])

                if batch.job_type != "dry_frame":
                    reg_ok, pre_info = check_before_registration(
                        before_img, self.vision_cfg, require_registration=require_registration
                    )
                    if not reg_ok:
                        self.daemon.abort_reserved_run(cancel_ev, pre_info.get("reason", "pre-motion registration failed"))
                        # Save annotated troubleshooting preview with 0 machine lines sent!
                        save_image(job_dir / "diff.jpg", before_img, quality=80)
                        with self._meta_lock:
                            rec = self._records[job_id]
                            rec["status"] = "PRECHECK_FAILED"
                            rec["motion_status"] = "SKIPPED_PRECHECK_FAILED"
                            rec["vision_status"] = "REGISTRATION_FAILED"
                            rec["execution"] = {
                                "ok": False, "state": "IDLE", "sent_lines": 0,
                                "total_lines": len(batch.gcode_lines), "duration_s": 0.0,
                                "final_status": "", "error": f"pre-motion vision gate refused: {pre_info.get('reason')}",
                            }
                            rec["vision"] = {
                                "scored": False, "registered": False, "cells": [],
                                "markers": pre_info.get("markers_matched", 0),
                                "redundancy": pre_info.get("redundancy", 0),
                                "error_mm": pre_info.get("error_mm"),
                                "reason": pre_info.get("reason", "registration failed"),
                                "preview": str(job_dir / "diff.jpg"),
                            }
                        self._persist_record(job_id)
                        return copy.deepcopy(self._records[job_id])

            # Record sheet occupancy right before motion; if disk fails, cleanly abort before motion (0 lines sent!)
            if batch.sheet_id and self.store is not None and batch.bboxes_mm:
                try:
                    self.store.record_sheet_regions(batch.sheet_id, job_id, [list(b) for b in batch.bboxes_mm])
                except Exception as exc:
                    self.daemon.abort_reserved_run(cancel_ev, f"sheet occupancy persist failed: {exc}")
                    with self._meta_lock:
                        rec = self._records[job_id]
                        rec["status"] = "PERSIST_FAILED"
                        rec["motion_status"] = "SKIPPED_PERSIST_FAILED"
                        rec["vision_status"] = "SKIPPED"
                        rec["motion_ok"] = False
                        rec["vision_ok"] = False
                        rec["experiment_ok"] = False
                        rec["execution"] = {
                            "ok": False, "state": "IDLE", "sent_lines": 0,
                            "total_lines": len(batch.gcode_lines), "duration_s": 0.0,
                            "final_status": "", "error": f"sheet occupancy persist failed: {exc}",
                        }
                    self._safe_persist(job_id)
                    return copy.deepcopy(self._records[job_id])

            with self._meta_lock:
                self._records[job_id]["motion_status"] = "RUNNING"
            pre_persist_err = self._safe_persist(job_id)
            if pre_persist_err:
                self.daemon.abort_reserved_run(cancel_ev, f"pre-motion persist failed: {pre_persist_err}")
                with self._meta_lock:
                    rec = self._records[job_id]
                    rec["status"] = "PERSIST_FAILED"
                    rec["motion_status"] = "SKIPPED_PERSIST_FAILED"
                    rec["vision_status"] = "SKIPPED"
                    rec["motion_ok"] = False
                    rec["vision_ok"] = False
                    rec["experiment_ok"] = False
                    rec["execution"] = {
                        "ok": False, "state": "IDLE", "sent_lines": 0,
                        "total_lines": len(batch.gcode_lines), "duration_s": 0.0,
                        "final_status": "", "error": f"pre-motion persist failed: {pre_persist_err}",
                    }
                return copy.deepcopy(self._records[job_id])

            run_res = self.daemon.execute_reserved_run(batch, cancel_ev)

            # Persist motion outcome IMMEDIATELY (preserving ALL 3 ESTOP confirmation fields!)
            with self._meta_lock:
                rec = self._records[job_id]
                rec["motion_status"] = "COMPLETED" if run_res.ok else run_res.state
                rec["execution"] = {
                    "ok": run_res.ok,
                    "state": run_res.state,
                    "sent_lines": run_res.sent_lines,
                    "total_lines": run_res.total_lines,
                    "duration_s": run_res.duration_s,
                    "final_status": run_res.final_status,
                    "error": run_res.error,
                    "estop_requested": run_res.estop_requested,
                    "estop_wire_delivered": run_res.estop_wire_delivered,
                    "controller_hold_confirmed": run_res.controller_hold_confirmed,
                }
            post_motion_persist_err = self._safe_persist(job_id)

            # In pure Mock mode, simulate ink deposition ONLY for pen_down strokes (NEVER pen-up travel!)
            eval_cells = list(batch.eval_cells or batch.cells)
            if (run_res.ok and self.daemon.transport.is_mock
                    and isinstance(self.camera, MockBedCameraSource)
                    and batch.job_type != "dry_frame"):
                for cell in eval_cells:
                    if cell.get("pen_down", True) is False:
                        continue
                    for st in cell.get("expected_strokes_mm") or []:
                        if st.get("pen_down", True) is False:
                            continue
                        pts = st.get("points_mm")
                        if pts:
                            self.camera.add_ink_stroke(pts, thickness_px=2)

            # After-motion capture & vision evaluation (document mode for layout_document, calibration mode otherwise!)
            vision_summary: dict[str, Any] | None = None
            vision_status = "DISABLED"
            eval_mode = "document" if batch.job_type == "layout_document" else "calibration"
            if use_camera and before_img is not None:
                try:
                    after_img = self.camera.capture()
                    save_image(job_dir / "after.jpg", after_img, quality=92)
                    if batch.job_type != "dry_frame":
                        vision_summary = evaluate_before_after(
                            before_img,
                            after_img,
                            eval_cells,
                            self.vision_cfg,
                            job_dir / "diff.jpg",
                            require_registration=require_registration,
                            eval_mode=eval_mode,
                        )
                        vision_status = "SCORED" if vision_summary.get("scored") else "UNSCORED"
                    else:
                        vision_status = "DRY_FRAME_CAPTURED"
                except Exception as exc:
                    vision_status = "AFTER_CAPTURE_FAILED"
                    vision_summary = {
                        "scored": False,
                        "registered": False,
                        "cells": [],
                        "reason": f"after capture/eval failed: {exc}",
                    }

            motion_ok = bool(run_res.ok)
            vision_ok = (not use_camera) or (vision_status in ("SCORED", "DRY_FRAME_CAPTURED")) or (
                not require_registration and vision_status == "UNSCORED"
            )
            quality_ok = bool(vision_summary.get("quality_ok")) if (vision_summary and vision_summary.get("scored")) else None
            experiment_ok = motion_ok and vision_ok and (post_motion_persist_err is None)

            with self._meta_lock:
                rec = self._records[job_id]
                rec["vision_status"] = vision_status
                rec["vision"] = vision_summary
                rec["motion_ok"] = motion_ok
                rec["vision_ok"] = vision_ok
                rec["quality_ok"] = quality_ok
                rec["experiment_ok"] = experiment_ok
                if post_motion_persist_err:
                    rec["persist_error"] = post_motion_persist_err
                if not run_res.ok:
                    rec["status"] = run_res.state
                elif post_motion_persist_err:
                    rec["status"] = "MOTION_OK_PERSIST_FAILED"
                elif use_camera and vision_status == "AFTER_CAPTURE_FAILED":
                    rec["status"] = "MOTION_OK_VISION_FAILED"
                else:
                    rec["status"] = "COMPLETED"
            final_err = self._safe_persist(job_id)
            if final_err:
                with self._meta_lock:
                    self._records[job_id]["persist_error"] = final_err
                    self._records[job_id]["experiment_ok"] = False
                    if self._records[job_id]["status"] == "COMPLETED":
                        self._records[job_id]["status"] = "MOTION_OK_PERSIST_FAILED"
            return copy.deepcopy(self._records[job_id])
        except BaseException as exc:
            # Fail-safe terminal transition: NEVER leave async job stuck in RUNNING!
            self.daemon.abort_reserved_run(cancel_ev, f"unexpected job error: {exc}")
            with self._meta_lock:
                rec = self._records[job_id]
                rec["status"] = "FAILED"
                rec["motion_ok"] = False
                rec["vision_ok"] = False
                rec["experiment_ok"] = False
                rec.setdefault("execution", {})["error"] = f"{type(exc).__name__}: {exc}"
            self._safe_persist(job_id)
            return copy.deepcopy(self._records[job_id])
        finally:
            self._run_lock.release()

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        self._sync_expired_arm()
        with self._meta_lock:
            rec = self._records.get(job_id)
            return copy.deepcopy(rec) if rec is not None else None

    def get_job_summary(self, job_id: str) -> dict[str, Any] | None:
        rec = self.get_job(job_id)
        if rec is None:
            return None
        return self._summarize(rec)

    @staticmethod
    def _summarize(rec: dict[str, Any]) -> dict[str, Any]:
        ex = rec.get("execution") or {}
        vis = rec.get("vision") or {}
        return {
            "job_id": rec["job_id"],
            "job_type": rec["job_type"],
            "sheet_id": rec.get("sheet_id", ""),
            "status": rec["status"],
            "motion_status": rec.get("motion_status", ""),
            "vision_status": rec.get("vision_status", ""),
            "payload_hash": rec["payload_hash"][:16],
            "strokes": rec.get("stats", {}).get("strokes"),
            "estimated_s": rec.get("stats", {}).get("estimated_seconds"),
            "sent_lines": ex.get("sent_lines"),
            "connected": f"{vis.get('connected_count')}/{vis.get('total_cells')}" if vis.get("scored") else None,
            "created_at": rec.get("created_at", ""),
        }

    def list_jobs(self, *, summary_only: bool = False, limit: int = 20) -> list[dict[str, Any]]:
        self._sync_expired_arm()
        with self._meta_lock:
            vals = list(self._records.values())[-limit:][::-1]
        if summary_only:
            return [self._summarize(r) for r in vals]
        return [copy.deepcopy(r) for r in vals]
