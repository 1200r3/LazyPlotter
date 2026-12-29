"""Fault-injection & full regression test suite for sciscribe-workbench v0.2.

Explicitly reproduces EVERY P0, P1, P2, Vision, Agent CLI, and Human-UI Layout/Settings
requirement from the GPT-6.3-Astra (xhigh) audit!
"""
from __future__ import annotations

import json
import math
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sciscribe_workbench.camera import MockBedCameraSource
from sciscribe_workbench.jobs import JobManager, build_batch_from_spec
from sciscribe_workbench.layout_engine import compile_layout_to_strokes, precheck_layout
from sciscribe_workbench.profiles import ProfileStore, default_lab_report_layout
from sciscribe_workbench.safety import (
    MachineEnvelope,
    SafetyError,
    issue_arm_token,
    lint_gcode_lines,
    segment_intersects_rect,
)
from sciscribe_workbench.serial_daemon import MockGrblTransport, SerialDaemon
from sciscribe_workbench.server import create_server
from sciscribe_workbench.vision_eval import VisionConfig, default_vision_config, evaluate_before_after


def test_p0_1_estop_and_immediate_reset_cannot_resume_old_job():
    env = MachineEnvelope.for_mock(z_max_mm=8.5)
    tr = MockGrblTransport(line_delay_s=0.0, stall_on_line=3)
    daemon = SerialDaemon(tr, env, ack_timeout_s=5.0, poll_slice_s=0.015)
    try:
        batch = build_batch_from_spec("j_race", {"job_type": "z_ladder", "z_levels_mm": [6.8, 7.0, 7.2]}, env)
        auth = issue_arm_token(batch.job_id, batch.payload_hash)
        daemon.arm(auth)
        out = {}

        t = threading.Thread(target=lambda: out.setdefault("res", daemon.run_batch_sync(batch, auth.token)))
        t.start()
        time.sleep(0.08)

        # Trigger ESTOP and immediately try to reset while old run is halting!
        daemon.trigger_estop("race test")
        try:
            daemon.reset_estop()
        except SafetyError:
            pass  # Expected while worker is still busy halting!

        t.join(timeout=2.0)
        assert not t.is_alive(), "old run hung after ESTOP"
        res = out["res"]
        assert res.ok is False and res.state == "ESTOP"
        assert res.sent_lines <= 3, f"old job kept sending after ESTOP+reset: sent={res.sent_lines}"
        assert b"!" in tr.raw_writes, "bare '!' MUST be written to serial wire on ESTOP"
        assert res.estop_wire_delivered is True
        # Now that worker finished exiting, reset_estop succeeds cleanly
        r = daemon.reset_estop()
        assert r["state"] == "IDLE" and r["reset"] is True
    finally:
        daemon.shutdown()


def test_p0_2_persistent_alarm_on_post_probe_latches_estop():
    env = MachineEnvelope.for_mock(z_max_mm=8.5)
    tr = MockGrblTransport(
        line_delay_s=0.0,
        post_probe_override="<Alarm|MPos:0.000,0.000,0.000|FS:0,0|WCO:0.000,0.000,0.000>",
    )
    daemon = SerialDaemon(tr, env, idle_wait_s=0.4)
    try:
        batch = build_batch_from_spec("j_alarm", {"job_type": "dry_frame"}, env)
        auth = issue_arm_token(batch.job_id, batch.payload_hash)
        daemon.arm(auth)
        res = daemon.run_batch_sync(batch, auth.token)
        assert res.ok is False, "persistent Alarm MUST NOT return ok=True"
        assert res.state == "ESTOP"
        assert daemon.status()["state"] == "ESTOP"
    finally:
        daemon.shutdown()


def test_p0_3_unverified_startup_and_bad_pre_probe_rejected():
    # Default MachineEnvelope has verified=False -> refuses compile!
    unverified_env = MachineEnvelope(z_max_mm=8.5)
    assert unverified_env.origin_verified is False
    try:
        build_batch_from_spec("j_unver", {"job_type": "dry_frame"}, unverified_env)
        raise AssertionError("unverified envelope must refuse compile")
    except SafetyError:
        pass

    # Empty pre-probe, non-zero WCO, and wrong start MPos MUST refuse with 0 motion lines sent!
    env = MachineEnvelope.for_mock(z_max_mm=8.5)
    for case_name, kwargs in [
        ("empty_probe", {"pre_probe_override": ""}),
        ("nonzero_wco", {"wco": (5.0, 0.0, 0.0)}),
        ("wrong_start_pos", {"initial_pos": (-20.0, 15.0, 0.0)}),
    ]:
        tr = MockGrblTransport(line_delay_s=0.0, **kwargs)
        daemon = SerialDaemon(tr, env)
        try:
            batch = build_batch_from_spec(f"j_{case_name}", {"job_type": "dry_frame"}, env)
            auth = issue_arm_token(batch.job_id, batch.payload_hash)
            daemon.arm(auth)
            res = daemon.run_batch_sync(batch, auth.token)
            assert res.ok is False and res.state == "ESTOP", f"{case_name} must fail"
            assert len(tr.sent_lines) == 0, f"{case_name} sent {len(tr.sent_lines)} lines!"
        finally:
            daemon.shutdown()


def test_p0_4_diagonal_clip_crossing_and_left_channel_pen_down():
    env = MachineEnvelope.for_mock(z_max_mm=8.5)
    # GPT exact repro: grid center (15, 35) seg_len=30 enters clip keep-out & left channel!
    try:
        build_batch_from_spec("j_clip_grid", {
            "job_type": "grid_matrix", "cols_x_mm": [15.0], "rows_y_mm": [35.0], "seg_len_mm": 30.0, "z_mm": 7.0,
        }, env)
        raise AssertionError("pen-down crossing left channel / clip keep-out must be rejected")
    except SafetyError:
        pass

    # Pen-down in left channel (x=10 <= 15) MUST be rejected!
    try:
        build_batch_from_spec("j_left_ch", {
            "job_type": "custom_strokes",
            "strokes": [{"id": "L1", "z_mm": 7.0, "points_page_mm": [[10.0, 60.0], [10.0, 90.0]]}],
        }, env)
        raise AssertionError("pen-down in left channel must be rejected")
    except SafetyError:
        pass

    # Valid batch starts from (0,0) -> (120, 60): travel MUST detour around clip keep-out and pass segment lint!
    batch = build_batch_from_spec("j_safe_detour", {
        "job_type": "custom_strokes",
        "strokes": [{"id": "S1", "z_mm": 7.0, "points_page_mm": [[120.0, 60.0], [150.0, 60.0]]}],
    }, env)
    lint_gcode_lines(batch.gcode_lines, env)
    # Verify raw diagonal G0 from (0,0) straight to (-60, 120) WOULD be caught by linter!
    assert segment_intersects_rect((0.0, 0.0), (120.0, 60.0), env.keepout_rect_page()) is True
    try:
        lint_gcode_lines(["G21", "G90", "G0 X-60.000 Y120.000"], env)
        raise AssertionError("diagonal G0 crossing clip keep-out must be caught by linter")
    except SafetyError:
        pass


def test_p0_6_worker_oserror_does_not_kill_thread_or_hang():
    env = MachineEnvelope.for_mock(z_max_mm=8.5)
    tr = MockGrblTransport(open_error=OSError("Access denied on COM3"))
    daemon = SerialDaemon(tr, env)
    try:
        batch = build_batch_from_spec("j_oserr", {"job_type": "dry_frame"}, env)
        auth = issue_arm_token(batch.job_id, batch.payload_hash)
        daemon.arm(auth)
        res = daemon.run_batch_sync(batch, auth.token)
        assert res.ok is False and res.state == "ESTOP"
        assert "OSError" in res.error
        assert daemon.is_worker_alive() is True, "worker thread must survive OSError!"
        assert daemon.status()["state"] == "ESTOP"
    finally:
        daemon.shutdown()


def test_p0_7_zero_markers_refuses_before_motion_zero_lines_sent():
    env = MachineEnvelope.for_mock(z_max_mm=8.5)
    tr = MockGrblTransport(line_delay_s=0.0)
    daemon = SerialDaemon(tr, env)
    cam = MockBedCameraSource(hide_markers=True)
    try:
        with tempfile.TemporaryDirectory() as td:
            jm = JobManager(daemon, cam, Path(td))
            # 1) require_registration=True -> 0 motion lines sent!
            dry = jm.dry_run({"job_type": "z_ladder", "z_levels_mm": [6.8, 7.0]})
            arm = jm.arm(dry["job_id"], dry["payload_hash"])
            res = jm.run(dry["job_id"], arm["token"], use_camera=True, require_registration=True)
            assert res["status"] == "PRECHECK_FAILED"
            assert res["motion_status"] == "SKIPPED_PRECHECK_FAILED"
            assert res["execution"]["sent_lines"] == 0
            assert len(tr.sent_lines) == 0, f"expected 0 lines sent when 0 markers, got {len(tr.sent_lines)}"

            # 2) require_registration=False -> runs marker-free phase-correlation cleanly (NO AssertionError!)
            dry2 = jm.dry_run({"job_type": "z_ladder", "z_levels_mm": [6.8, 7.0]})
            arm2 = jm.arm(dry2["job_id"], dry2["payload_hash"])
            res2 = jm.run(dry2["job_id"], arm2["token"], use_camera=True, require_registration=False)
            assert res2["execution"]["ok"] is True
            assert res2["vision"]["alignment_mode"] == "phase_correlate_uncalibrated"
            assert res2["vision"]["scored"] is False
    finally:
        daemon.shutdown()


def test_p0_8_forbid_real_serial_with_mock_camera():
    class FakeRealTransport(MockGrblTransport):
        is_mock = False

    env = MachineEnvelope.for_mock(z_max_mm=8.5)
    daemon = SerialDaemon(FakeRealTransport(), env)
    cam = MockBedCameraSource()
    try:
        with tempfile.TemporaryDirectory() as td:
            try:
                JobManager(daemon, cam, Path(td))
                raise AssertionError("real serial + mock camera must raise SafetyError")
            except SafetyError:
                pass
    finally:
        daemon.shutdown()


def test_p1_spec_validation_overlap_and_feed_quantization():
    env = MachineEnvelope.for_mock(z_max_mm=8.5)
    # Non-finite envelope rejected
    try:
        MachineEnvelope(z_max_mm=float("nan"))
        raise AssertionError("NaN z_max_mm must fail")
    except SafetyError:
        pass
    # Empty z_levels_mm rejected (must NOT fall back to default!)
    try:
        build_batch_from_spec("j1", {"job_type": "z_ladder", "z_levels_mm": []}, env)
        raise AssertionError("empty z_levels_mm must fail")
    except SafetyError:
        pass
    # Overlapping row_step_mm=2 rejected
    try:
        build_batch_from_spec("j2", {"job_type": "z_ladder", "z_levels_mm": [6.8, 7.0], "row_step_mm": 2.0}, env)
        raise AssertionError("overlapping row_step_mm must fail")
    except SafetyError:
        pass
    # Duplicate grid centres rejected
    try:
        build_batch_from_spec("j3", {"job_type": "grid_matrix", "cols_x_mm": [60.0, 60.0], "rows_y_mm": [80.0], "z_mm": 7.0}, env)
        raise AssertionError("duplicate grid centres must fail")
    except SafetyError:
        pass
    # Feed 0.25 (would quantize to F0) rejected!
    try:
        build_batch_from_spec("j4", {"job_type": "dry_frame", "feed_mm_min": 0.25}, env)
        raise AssertionError("feed=0.25 must fail")
    except SafetyError:
        pass
    # NaN TTL rejected!
    try:
        issue_arm_token("j5", "abc", ttl_seconds=float("nan"))
        raise AssertionError("NaN TTL must fail")
    except SafetyError:
        pass


def test_p1_replay_preserves_before_jpg_and_arm_revocation_and_immutability():
    env = MachineEnvelope.for_mock(z_max_mm=8.5)
    tr = MockGrblTransport(line_delay_s=0.0)
    daemon = SerialDaemon(tr, env)
    cam = MockBedCameraSource()
    try:
        with tempfile.TemporaryDirectory() as td:
            jm = JobManager(daemon, cam, Path(td))
            d1 = jm.dry_run({"job_type": "dry_frame"})
            d2 = jm.dry_run({"job_type": "dry_frame"})
            # Immutable tuple G-code!
            assert isinstance(jm._batches[d1["job_id"]].gcode_lines, tuple)

            a1 = jm.arm(d1["job_id"], d1["payload_hash"])
            # Arming d2 MUST revoke d1!
            a2 = jm.arm(d2["job_id"], d2["payload_hash"])
            assert a2["revoked_job_id"] == d1["job_id"]
            assert jm.get_job(d1["job_id"])["status"] == "ARM_REVOKED"

            r2 = jm.run(d2["job_id"], a2["token"], use_camera=True)
            assert r2["execution"]["ok"] is True
            before_path = Path(td) / d2["job_id"] / "before.jpg"
            orig_bytes = before_path.read_bytes()

            # Replaying consumed token MUST fail BEFORE overwriting before.jpg!
            cam.add_ink_stroke([(40.0, 80.0), (120.0, 80.0)], thickness_px=4)
            try:
                jm.run(d2["job_id"], a2["token"], use_camera=True)
                raise AssertionError("replayed token must fail")
            except SafetyError:
                pass
            assert before_path.read_bytes() == orig_bytes, "replayed token overwrote before.jpg!"
    finally:
        daemon.shutdown()


def test_p1_vision_local_shadow_6mm_gap_four_marker_and_reverse_stroke():
    cfg = default_vision_config()
    cell = {
        "id": "Z1",
        "label": "Z=7.00mm",
        "z_mm": 7.0,
        "bbox_mm": [33.0, 53.0, 59.0, 59.0],
        "expected_strokes_mm": [
            {"label": "Z1_fwd", "points_mm": [(35.0, 55.0), (57.0, 55.0)]},
            {"label": "Z1_rev", "points_mm": [(57.0, 57.0), (35.0, 57.0)]},
        ],
    }

    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)

        # Attack 1: Only 4 markers (with 1 coordinate shifted 10mm) -> MUST reject (0 redundancy)!
        four_markers = {k: v for k, v in list(cfg.bed_markers_mm.items())[:4]}
        cam4 = MockBedCameraSource(markers_mm=four_markers)
        b4 = cam4.capture()
        bad_cfg = VisionConfig(bed_markers_mm={**four_markers, 4: (20.0, 20.0)}, min_markers=5)
        res4 = evaluate_before_after(b4, b4, [cell], bad_cfg, tdir / "diff4.jpg", require_registration=True)
        assert res4["registered"] is False and res4["scored"] is False

        # Attack 2: ZERO ink, strong local shadow right over stroke -> MUST NOT false-positive!
        cam_sh = MockBedCameraSource()
        before_sh = cam_sh.capture()
        cam_sh.add_shadow_patch(46.0, 56.0, 18.0, 12.0, factor=0.65)
        after_sh = cam_sh.capture()
        res_sh = evaluate_before_after(before_sh, after_sh, [cell], cfg, tdir / "diff_sh.jpg")
        assert res_sh["scored"] is True
        assert res_sh["cells"][0]["connected"] is False, f"local shadow caused false positive: {res_sh['cells'][0]}"

        # Attack 3: 22 mm line with 6 mm gap in the middle -> max_gap_mm > 2.5 -> MUST fail connected!
        cam_gap = MockBedCameraSource()
        before_gap = cam_gap.capture()
        # Forward has 6 mm gap (43..49 mm missing); reverse is full
        cam_gap.add_ink_stroke([(35.0, 55.0), (43.0, 55.0)], thickness_px=2)
        cam_gap.add_ink_stroke([(49.0, 55.0), (57.0, 55.0)], thickness_px=2)
        cam_gap.add_ink_stroke([(57.0, 57.0), (35.0, 57.0)], thickness_px=2)
        after_gap = cam_gap.capture()
        res_gap = evaluate_before_after(before_gap, after_gap, [cell], cfg, tdir / "diff_gap.jpg")
        assert res_gap["cells"][0]["max_gap_mm"] >= 4.0, f"expected >=4mm gap, got {res_gap['cells'][0]}"
        assert res_gap["cells"][0]["connected"] is False, "6mm gapped line must NOT be connected!"

        # Attack 4: Bidirectional cell with ONLY forward line written -> MUST fail connected!
        cam_one = MockBedCameraSource()
        before_one = cam_one.capture()
        cam_one.add_ink_stroke([(35.0, 55.0), (57.0, 55.0)], thickness_px=2)
        after_one = cam_one.capture()
        res_one = evaluate_before_after(before_one, after_one, [cell], cfg, tdir / "diff_one.jpg")
        assert res_one["cells"][0]["connected"] is False, "missing reverse stroke must fail cell!"

        # Positive control: BOTH strokes continuous -> PASS!
        cam_ok = MockBedCameraSource()
        before_ok = cam_ok.capture()
        cam_ok.add_ink_stroke([(35.0, 55.0), (57.0, 55.0)], thickness_px=2)
        cam_ok.add_ink_stroke([(57.0, 57.0), (35.0, 57.0)], thickness_px=2)
        after_ok = cam_ok.capture()
        res_ok = evaluate_before_after(before_ok, after_ok, [cell], cfg, tdir / "diff_ok.jpg")
        assert res_ok["scored"] is True and res_ok["redundancy"] == 4
        assert res_ok["cells"][0]["connected"] is True
        assert res_ok["cells"][0]["max_gap_mm"] <= 1.0


def test_agent_cli_compact_status_security_and_sheet_occupancy():
    with tempfile.TemporaryDirectory() as td:
        bdir = Path(td)
        httpd, ctx = create_server(host="127.0.0.1", port=0, base_dir=bdir, api_token="tok_v02_test")
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{httpd.server_port}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def call(method: str, path: str, body=None, token="tok_v02_test"):
            headers = {"X-Workbench-Token": token}
            data = json.dumps(body).encode("utf-8") if body is not None else None
            if data is not None:
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
            try:
                with opener.open(req, timeout=15.0) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode("utf-8"))

        try:
            # Security: token file is in state/ NOT runs/, and /runs/.workbench_token is blocked!
            assert (bdir / "state" / ".workbench_token").is_file()
            assert not (bdir / "runs" / ".workbench_token").exists()
            c_sec, _ = call("GET", "/runs/.workbench_token")
            assert c_sec in (403, 404)

            # Create 12 jobs and verify GET /status stays compact (< 4 KB instead of 45.8 KB!)
            for i in range(12):
                c, _ = call("POST", "/dry-run", {"job_type": "z_ladder", "z_levels_mm": [6.8, 7.0, 7.2]})
                assert c == 200
            c_st, st = call("GET", "/status")
            assert c_st == 200
            raw_status = json.dumps(st, ensure_ascii=False)
            assert len(raw_status) < 4000, f"GET /status bloated to {len(raw_status)} bytes!"

            # Sheet occupancy prevents overlapping second batch on same sheet_id + free-slot finds open space!
            c_d1, d1 = call("POST", "/dry-run", {
                "job_type": "z_ladder", "z_levels_mm": [6.8, 7.0], "x_start_mm": 35, "y_start_mm": 55, "sheet_id": "s1",
            })
            assert c_d1 == 200
            c_a1, a1 = call("POST", "/arm", {"job_id": d1["job"]["job_id"]})
            assert c_a1 == 200
            c_r1, r1 = call("POST", "/run", {"job_id": d1["job"]["job_id"], "arm_token": a1["token"], "use_camera": False})
            assert c_r1 == 200 and r1["ok"] is True

            # Same coordinates on s1 MUST be rejected!
            c_ov, ov = call("POST", "/dry-run", {
                "job_type": "z_ladder", "z_levels_mm": [6.9, 7.1], "x_start_mm": 35, "y_start_mm": 55, "sheet_id": "s1",
            })
            assert c_ov == 422 and ov["code"] == "SAFETY_REJECTED"

            # Free-slot returns a non-overlapping coordinate!
            c_fs, fs = call("POST", "/sheets/s1/free-slot", {"width_mm": 30, "height_mm": 30})
            assert c_fs == 200 and fs["ok"] is True and fs["slot"] is not None

            # CLI ergonomics: 1-line compact JSON, auto-hash arm, --confirm --wait async run, uniform JSON error!
            def run_cli(*cli_args: str) -> tuple[int, dict]:
                p = subprocess.run(
                    [sys.executable, "-m", "sciscribe_workbench.cli", "--url", base, "--token", "tok_v02_test", *cli_args],
                    cwd=str(ROOT), capture_output=True, text=True, timeout=20,
                )
                lines = [ln for ln in p.stdout.splitlines() if ln.strip()]
                assert len(lines) == 1, f"expected compact 1-line JSON, got: {p.stdout!r} stderr={p.stderr!r}"
                return p.returncode, json.loads(lines[0])

            rc_bad, bad = run_cli("dry-run", "--type", "z_ladder", "--z-levels", "not_a_number")
            assert rc_bad != 0 and bad["ok"] is False and bad["code"] == "CLI_ERROR"

            rc_d, cli_dry = run_cli("dry-run", "--type", "z_ladder", "--z-levels", "6.8,7.0", "--spec-json", '{"y_start_mm":100}')
            assert rc_d == 0 and cli_dry["ok"] is True
            jid = cli_dry["job_id"]

            rc_a, cli_arm = run_cli("arm", jid)
            assert rc_a == 0 and cli_arm["armed"] is True and cli_arm["token"].startswith("arm_")

            rc_r, cli_run = run_cli("run", jid, "--confirm", "--wait")
            assert rc_r == 0 and cli_run["ok"] is True
            assert cli_run["vision_summary"]["scored"] is True
            assert cli_run["vision_summary"]["connected_count"] == 2
        finally:
            httpd.shutdown()
            httpd.server_close()
            ctx.daemon.shutdown()


def test_human_native_layout_editor_and_profiles_api():
    with tempfile.TemporaryDirectory() as td:
        bdir = Path(td)
        httpd, ctx = create_server(host="127.0.0.1", port=0, base_dir=bdir, api_token="tok_ui_test")
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{httpd.server_port}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def call(method: str, path: str, body=None):
            headers = {"X-Workbench-Token": "tok_ui_test"}
            data = json.dumps(body).encode("utf-8") if body is not None else None
            if data is not None:
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
            with opener.open(req, timeout=10.0) as r:
                return r.status, json.loads(r.read().decode("utf-8"))

        try:
            # Verify static UI assets served cleanly
            with opener.open(base + "/", timeout=5.0) as r:
                html = r.read().decode("utf-8")
                assert "LazyPlotter" in html and "tok_ui_test" in html

            # Default layout precheck & compile honoring plot_mode (skip=0 strokes, guide_marks=4 corners)
            doc = default_lab_report_layout()
            c_put, res_put = call("PUT", "/layouts/my_lab_01", doc)
            assert c_put == 200 and res_put["precheck"]["ok"] is True

            # Move a write block into clip keep-out -> precheck catches CLIP_KEEPOUT error!
            bad_doc = default_lab_report_layout()
            bad_doc["blocks"][0]["y_mm"] = 10.0
            c_bad, res_bad = call("POST", "/layouts/precheck", {"layout": bad_doc})
            assert c_bad == 200 and res_bad["precheck"]["ok"] is False
            assert any(i["code"] == "CLIP_KEEPOUT" for i in res_bad["precheck"]["issues"])

            # Convert valid layout directly into safe Dry-Run batch (skip block omitted!)
            c_b, res_b = call("POST", "/layouts/to-batch", {"name": "my_lab_01"})
            assert c_b == 200 and res_b["ok"] is True
            cell_ids = [c["id"] for c in res_b["job"]["cells"]]
            assert "blk_fig_keepout" not in cell_ids, "plot_mode='skip' block must emit 0 strokes!"
            assert "blk_table_guide" in cell_ids, "plot_mode='guide_marks' must emit 4 corner ticks!"

            # Save human-edited machine profile -> active envelope updates live!
            c_pm, res_pm = call("PUT", "/profiles/machine", {"z_max_mm": 9.0, "default_z_mm": 7.1})
            assert c_pm == 200 and abs(res_pm["active_envelope"]["z_max_mm"] - 9.0) < 1e-6
        finally:
            httpd.shutdown()
            httpd.server_close()
            ctx.daemon.shutdown()


def test_v03_real_sciscribe_vector_handwriting_and_png_preview():
    with tempfile.TemporaryDirectory() as td:
        bdir = Path(td)
        httpd, ctx = create_server(host="127.0.0.1", port=0, base_dir=bdir, api_token="tok_v03")
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{httpd.server_port}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def call(method: str, path: str, body=None):
            headers = {"X-Workbench-Token": "tok_v03"}
            data = json.dumps(body).encode("utf-8") if body is not None else None
            if data is not None:
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
            with opener.open(req, timeout=20.0) as r:
                return r.status, json.loads(r.read().decode("utf-8"))

        try:
            doc = default_lab_report_layout()
            c_v, vec = call("POST", "/layouts/render-vectors", {"layout": doc})
            assert c_v == 200 and vec["ok"] is True
            assert vec["engine"] == "sciscribe", f"expected real sciscribe engine, got {vec['engine']}"
            assert vec["precheck"]["total_strokes"] > 80, f"expected rich real strokes, got {vec['precheck']['total_strokes']}"
            bmap = {b["block_id"]: b for b in vec["blocks"]}
            assert bmap["blk_fig_keepout"]["stroke_count"] == 0, "skip block must emit 0 strokes"
            assert bmap["blk_table_guide"]["stroke_count"] == 4, "guide_marks must emit 4 corner ticks"
            assert bmap["blk_principle"]["path_d"].startswith("M"), "write block must emit SVG vector path_d"

            # Render VLM-ready PNG preview
            c_p, prev = call("POST", "/layouts/render-preview", {"layout": doc})
            assert c_p == 200 and Path(prev["preview_path"]).is_file()

            # Compile real vector handwriting to safe GRBL G-code batch
            c_b, bat = call("POST", "/layouts/to-batch", {"layout": doc})
            assert c_b == 200 and bat["job"]["stats"]["strokes"] > 80
            assert bat["job"]["stats"]["soft_limit_violations"] == 0
        finally:
            httpd.shutdown()
            httpd.server_close()
            ctx.daemon.shutdown()


def test_v03_rectified_capture_and_z_advisor():
    with tempfile.TemporaryDirectory() as td:
        bdir = Path(td)
        httpd, ctx = create_server(host="127.0.0.1", port=0, base_dir=bdir, api_token="tok_z")
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{httpd.server_port}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def call(method: str, path: str, body=None):
            headers = {"X-Workbench-Token": "tok_z"}
            data = json.dumps(body).encode("utf-8") if body is not None else None
            if data is not None:
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
            with opener.open(req, timeout=20.0) as r:
                return r.status, json.loads(r.read().decode("utf-8"))

        try:
            c_r, rec = call("POST", "/capture-rectified", {})
            assert c_r == 200 and rec["registered"] is True
            assert (bdir / "runs" / "latest_rectified.jpg").is_file()

            # Run a z_ladder and test recommend-z advisor!
            _, d = call("POST", "/dry-run", {"job_type": "z_ladder", "z_levels_mm": [6.8, 7.0, 7.2]})
            jid = d["job"]["job_id"]
            _, a = call("POST", "/arm", {"job_id": jid})
            _, r = call("POST", "/run", {"job_id": jid, "arm_token": a["token"], "use_camera": True})
            assert r["ok"] is True
            c_z, rz = call("POST", "/calibrate/recommend-z", {"job_id": jid})
            assert c_z == 200 and rz["ok"] is True
            assert 6.8 <= rz["recommended_z_mm"] <= 7.2
        finally:
            httpd.shutdown()
            httpd.server_close()
            ctx.daemon.shutdown()


def test_v03_readonly_mcp_server_protocol():
    from sciscribe_workbench.mcp_server import LayoutMcpHandler

    with tempfile.TemporaryDirectory() as td:
        h = LayoutMcpHandler(Path(td))
        init = h.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert init and init["result"]["serverInfo"]["name"] == "sciscribe-workbench-layout-mcp"

        tl = h.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        names = [tool["name"] for tool in tl["result"]["tools"]]
        # Hard safety check: ZERO serial/motion/run tools in MCP!
        for forbidden in ("run", "arm", "serial", "estop", "probe", "execute", "motion"):
            assert not any(forbidden in n.split("_") for n in names), f"forbidden hardware tool leaked to MCP: {names}"
        assert "render_layout_preview_png" in names and "compile_layout_dryrun" in names

        # Render PNG preview & offline dryrun via MCP
        r_png = h.handle_request({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "render_layout_preview_png", "arguments": {"name": "default_lab_report"}},
        })
        payload = json.loads(r_png["result"]["content"][0]["text"])
        assert payload["ok"] is True and payload["engine"] == "sciscribe"
        assert Path(payload["preview_path"]).is_file()

        r_dry = h.handle_request({
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "compile_layout_dryrun", "arguments": {"name": "default_lab_report"}},
        })
        dry_payload = json.loads(r_dry["result"]["content"][0]["text"])
        assert dry_payload["ok"] is True and Path(dry_payload["gcode_file"]).is_file()
        assert dry_payload["stats"]["strokes"] > 80

        # Same-second second compile MUST use distinct UUID file (never overwrite!)
        r_dry2 = h.handle_request({
            "jsonrpc": "2.0", "id": 5, "method": "tools/call",
            "params": {"name": "compile_layout_dryrun", "arguments": {"name": "default_lab_report"}},
        })
        dry2 = json.loads(r_dry2["result"]["content"][0]["text"])
        assert dry2["gcode_file"] != dry_payload["gcode_file"]


def test_v04_p0_pen_down_false_plunge_and_string_bool_blocked():
    env = MachineEnvelope.for_mock(z_max_mm=8.5)
    # GPT exact repro: pen_down=false with z_mm=7.0 in left channel MUST be blocked!
    try:
        build_batch_from_spec("j_pd1", {
            "job_type": "custom_strokes",
            "strokes": [{"pen_down": False, "z_mm": 7.0, "points_page_mm": [[10, 65], [35, 65]]}],
        }, env)
        raise AssertionError("pen_down=False with z_mm=7.0 must fail")
    except SafetyError:
        pass

    # String "false" MUST be rejected as non-boolean!
    try:
        build_batch_from_spec("j_pd2", {
            "job_type": "custom_strokes",
            "strokes": [{"pen_down": "false", "z_mm": 0.0, "points_page_mm": [[25, 65], [55, 65]]}],
        }, env)
        raise AssertionError("string pen_down='false' must fail")
    except SafetyError:
        pass

    # Raw G-code attempting Z plunge while standing in left channel (page x=10 -> machine Y=10) caught by linter!
    try:
        lint_gcode_lines(["G21", "G90", "G0 X-65.000 Y10.000", "G1 Z7.000 F1200", "G1 Z0.000 F1200"], env)
        raise AssertionError("Z plunge in left channel must be caught by linter")
    except SafetyError:
        pass


def test_v04_p0_missing_or_corrupt_wco_and_verify_startup_invalidation():
    env = MachineEnvelope.for_mock(z_max_mm=8.5)
    for tag, probe in [
        ("missing_wco", "<Idle|MPos:0.000,0.000,0.000|FS:0,0>"),
        ("corrupt_wco", "<Idle|MPos:0.000,0.000,0.000|WCO:bad,0,0>"),
    ]:
        tr = MockGrblTransport(line_delay_s=0.0, pre_probe_override=probe)
        daemon = SerialDaemon(tr, env)
        try:
            batch = build_batch_from_spec(f"j_{tag}", {"job_type": "dry_frame"}, env)
            auth = issue_arm_token(batch.job_id, batch.payload_hash)
            daemon.arm(auth)
            res = daemon.run_batch_sync(batch, auth.token)
            assert res.ok is False and res.state == "ESTOP", f"{tag} must be rejected"
            assert len(tr.sent_lines) == 0, f"{tag} sent {len(tr.sent_lines)} lines!"
        finally:
            daemon.shutdown()

    # Real-serial verify-startup rejects empty flags & invalidates on Z change!
    class FakeRealTr(MockGrblTransport):
        is_mock = False

    real_env = MachineEnvelope(z_max_mm=8.5)
    daemon = SerialDaemon(FakeRealTr(), real_env)
    try:
        try:
            daemon.confirm_startup_verified()
            raise AssertionError("empty confirm_startup_verified must fail")
        except SafetyError:
            pass
        ok_v = daemon.confirm_startup_verified(origin_confirmed=True, z_ref_confirmed=True, transform_confirmed=True)
        assert ok_v["verified"] is True and daemon.env.origin_verified is True
        # Changing z_max_mm on real hardware MUST invalidate verification!
        daemon.update_envelope(daemon.env.with_verified(origin=True, z_ref=True, transform=True))
        changed = MachineEnvelope(z_max_mm=9.0, origin_verified=True, z_ref_verified=True, transform_verified=True)
        daemon.update_envelope(changed)
        assert daemon.env.origin_verified is False, "critical Z change must invalidate real-serial verification!"
    finally:
        daemon.shutdown()


def test_v04_p0_fast_estop_during_post_probe_and_dynamic_timeout():
    env = MachineEnvelope.for_mock(z_max_mm=8.5)
    # Silent post-probe (returns "") -> ESTOP must preempt in < 200ms (was 852ms!)
    tr = MockGrblTransport(line_delay_s=0.0, post_probe_override="")
    daemon = SerialDaemon(tr, env, idle_wait_s=5.0, poll_slice_s=0.015)
    try:
        batch = build_batch_from_spec("j_fast_es", {"job_type": "dry_frame"}, env)
        auth = issue_arm_token(batch.job_id, batch.payload_hash)
        daemon.arm(auth)
        out = {}
        t = threading.Thread(target=lambda: out.setdefault("res", daemon.run_batch_sync(batch, auth.token)))
        t.start()
        time.sleep(0.12)
        t0 = time.monotonic()
        daemon.trigger_estop("fast post-probe estop")
        t.join(timeout=1.5)
        dt = time.monotonic() - t0
        assert not t.is_alive() and dt < 0.35, f"post-probe ESTOP too slow: {dt:.3f}s"
        assert b"!" in tr.raw_writes and out["res"].estop_wire_delivered is True

        # Dynamic timeout for default 741-stroke report MUST exceed its estimated duration!
        doc = default_lab_report_layout()
        rep_batch = build_batch_from_spec("j_big", {"job_type": "layout_document", "layout": doc}, env)
        eff_to = daemon._effective_job_timeout(rep_batch)
        assert eff_to > rep_batch.stats["estimated_seconds"] * 2.0, f"dynamic timeout too small: {eff_to}"
    finally:
        daemon.shutdown()


def test_v04_p0_z_recommender_rejects_failed_middle_and_estop():
    from sciscribe_workbench.vision_eval import recommend_z_from_job

    # GPT exact repro: 6.8 pass, 6.9 FAIL, 7.0 pass -> MUST NOT recommend 6.9!
    non_mono_job = {
        "job_type": "z_ladder",
        "status": "COMPLETED",
        "motion_status": "COMPLETED",
        "data_source": {"serial": "real", "camera": "ip_webcam"},
        "vision": {
            "scored": True,
            "cells": [
                {"id": "Z1", "z_mm": 6.8, "connected": True, "min_stroke_coverage": 0.95},
                {"id": "Z2", "z_mm": 6.9, "connected": False, "min_stroke_coverage": 0.20},
                {"id": "Z3", "z_mm": 7.0, "connected": True, "min_stroke_coverage": 0.98},
            ],
        },
    }
    rec = recommend_z_from_job(non_mono_job)
    assert rec["ok"] is False and rec["code"] == "NON_MONOTONIC_Z", f"must reject non-monotonic Z: {rec}"

    # ESTOP job or grid_matrix MUST be refused!
    estop_job = {**non_mono_job, "status": "ESTOP", "motion_status": "ESTOP"}
    assert recommend_z_from_job(estop_job)["ok"] is False
    grid_job = {**non_mono_job, "job_type": "grid_matrix"}
    assert recommend_z_from_job(grid_job)["ok"] is False


def test_v04_vision_adversarial_hard_shadow_midline_nonuniform_and_full_page():
    import cv2
    import numpy as np

    cfg = default_vision_config()
    cell = {
        "id": "Z1", "label": "Z=7.0", "z_mm": 7.0, "bbox_mm": [33.0, 53.0, 59.0, 59.0],
        "expected_strokes_mm": [
            {"label": "Z1_fwd", "points_mm": [(35.0, 55.0), (57.0, 55.0)]},
            {"label": "Z1_rev", "points_mm": [(57.0, 57.0), (35.0, 57.0)]},
        ],
    }
    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)
        # Adversarial 1: 6.5 mm wide HARD-EDGE shadow rectangle (0 ink!) -> MUST NOT false-positive!
        cam = MockBedCameraSource()
        b_img = cam.capture()
        a_img = b_img.copy()
        k = cam.px_per_mm
        cv2.rectangle(a_img, (int(33 * k), int(52.5 * k)), (int(60 * k), int(59.0 * k)), (165, 165, 165), -1)
        res_hard = evaluate_before_after(b_img, a_img, [cell], cfg, tdir / "hard_sh.jpg")
        assert res_hard["cells"][0]["connected"] is False, f"6.5mm hard shadow false positive: {res_hard['cells'][0]}"

        # Adversarial 2: ONE single line midway between fwd(55) and rev(57) at y=56.0 -> MUST NOT pass both!
        cam_mid = MockBedCameraSource()
        b_mid = cam_mid.capture()
        cam_mid.add_ink_stroke([(35.0, 56.0), (57.0, 56.0)], thickness_px=2)
        a_mid = cam_mid.capture()
        res_mid = evaluate_before_after(b_mid, a_mid, [cell], cfg, tdir / "mid.jpg")
        assert res_mid["cells"][0]["connected"] is False, f"single midline satisfied both strokes: {res_mid['cells'][0]}"

        # Adversarial 3: Non-uniformly clustered polyline vertices with 6mm gap -> MUST still detect >=4.5mm gap!
        dense_pts = [(35.0 + i * 0.4, 55.0) for i in range(21)] + [(57.0, 55.0)]
        cell_nu = {
            "id": "NU", "label": "NU", "z_mm": 7.0, "bbox_mm": [33.0, 53.0, 59.0, 57.0],
            "expected_strokes_mm": [{"label": "nu_1", "points_mm": dense_pts}],
        }
        cam_nu = MockBedCameraSource()
        b_nu = cam_nu.capture()
        cam_nu.add_ink_stroke([(35.0, 55.0), (43.0, 55.0)], thickness_px=2)
        cam_nu.add_ink_stroke([(49.0, 55.0), (57.0, 55.0)], thickness_px=2)
        a_nu = cam_nu.capture()
        res_nu = evaluate_before_after(b_nu, a_nu, [cell_nu], cfg, tdir / "nu.jpg")
        assert res_nu["cells"][0]["max_gap_mm"] >= 4.5 and res_nu["cells"][0]["connected"] is False, res_nu["cells"][0]

        # Adversarial 4: Full-page default report evaluates 100% of strokes (not 28/741!)
        env = MachineEnvelope.for_mock(z_max_mm=8.5)
        batch = build_batch_from_spec("j_full", {"job_type": "layout_document", "layout": default_lab_report_layout()}, env)
        total_eval = sum(len(c["expected_strokes_mm"]) for c in batch.eval_cells)
        assert total_eval == batch.stats["strokes"] and total_eval > 500, f"only {total_eval}/{batch.stats['strokes']} evaluated!"


def test_v04_p1_atomic_sheet_overlap_profile_rollback_se2_and_cli_semantics():
    with tempfile.TemporaryDirectory() as td:
        bdir = Path(td)
        httpd, ctx = create_server(host="127.0.0.1", port=0, base_dir=bdir, api_token="tok_v04")
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{httpd.server_port}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def call(method: str, path: str, body=None):
            headers = {"X-Workbench-Token": "tok_v04"}
            data = json.dumps(body).encode("utf-8") if body is not None else None
            if data is not None:
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
            try:
                with opener.open(req, timeout=15.0) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode("utf-8"))

        try:
            # 1) Pre-compile TWO overlapping dry-runs on same sheet_id -> 1st runs, 2nd BLOCKED at run time!
            _, d1 = call("POST", "/dry-run", {"job_type": "z_ladder", "z_levels_mm": [6.8], "sheet_id": "sh_atom"})
            _, d2 = call("POST", "/dry-run", {"job_type": "z_ladder", "z_levels_mm": [7.0], "sheet_id": "sh_atom"})
            _, a1 = call("POST", "/arm", {"job_id": d1["job"]["job_id"]})
            c1, r1 = call("POST", "/run", {"job_id": d1["job"]["job_id"], "arm_token": a1["token"], "use_camera": False})
            assert c1 == 200 and r1["ok"] is True

            _, a2 = call("POST", "/arm", {"job_id": d2["job"]["job_id"]})
            # 2) While ARMED, PUT /profiles/machine MUST return 422 AND NOT mutate disk config!
            orig_prof = json.loads((bdir / "config" / "machine_profile.json").read_text(encoding="utf-8"))
            c_m, _ = call("PUT", "/profiles/machine", {"z_max_mm": 9.3})
            assert c_m == 422
            after_prof = json.loads((bdir / "config" / "machine_profile.json").read_text(encoding="utf-8"))
            assert after_prof["z_max_mm"] == orig_prof["z_max_mm"], "422 mutated machine_profile.json on disk!"

            # Running d2 MUST fail at run time due to atomic sheet occupancy check!
            c2, r2 = call("POST", "/run", {"job_id": d2["job"]["job_id"], "arm_token": a2["token"], "use_camera": False})
            assert c2 == 422 and r2["code"] == "SAFETY_REJECTED"

            # 3) SE(2) offset actually shifts compiled G-code coordinates!
            doc = default_lab_report_layout()
            _, b0 = call("POST", "/layouts/to-batch", {"layout": doc})
            _, b5 = call("POST", "/layouts/to-batch", {"layout": doc, "se2": {"tx_mm": 5.0, "ty_mm": 0.0, "theta_deg": 0.0}})
            assert b0["job"]["payload_hash"] != b5["job"]["payload_hash"]
            assert abs(b5["job"]["stats"]["machine_y_range"][1] - b0["job"]["stats"]["machine_y_range"][1] - 5.0) < 0.2

            # 4) Clean public POST /disarm recovers from overlap conflict -> update default_z_mm -> grid_matrix uses 6.85!
            c_dis, dis = call("POST", "/disarm", {})
            assert c_dis == 200 and dis["state"] == "IDLE"
            c_u, _ = call("PUT", "/profiles/machine", {"default_z_mm": 6.85})
            assert c_u == 200
            _, dg = call("POST", "/dry-run", {"job_type": "grid_matrix", "cols_x_mm": [50.0], "rows_y_mm": [70.0]})
            assert abs(dg["job"]["cells"][0]["z_mm"] - 6.85) < 1e-6
        finally:
            httpd.shutdown()
            httpd.server_close()
            ctx.daemon.shutdown()


def test_v041_p0_strict_zero_wco_prevents_limit_penetration():
    # Non-zero expected WCO rejected at envelope construction!
    try:
        MachineEnvelope.for_mock(wco_expected_mm=(0.0, 0.0, 1.0))
        raise AssertionError("non-zero wco_expected_mm must be rejected")
    except SafetyError:
        pass

    env = MachineEnvelope.for_mock(z_max_mm=8.5)
    # Even +0.2 mm WCO drift MUST be rejected with 0 lines sent!
    for wco_val in [(0.0, 0.0, 0.2), (0.0, 0.2, 0.0)]:
        tr = MockGrblTransport(line_delay_s=0.0, wco=wco_val)
        daemon = SerialDaemon(tr, env)
        try:
            batch = build_batch_from_spec("j_wco", {"job_type": "dry_frame"}, env)
            auth = issue_arm_token(batch.job_id, batch.payload_hash)
            daemon.arm(auth)
            res = daemon.run_batch_sync(batch, auth.token)
            assert res.ok is False and res.state == "ESTOP"
            assert len(tr.sent_lines) == 0, f"WCO {wco_val} sent {len(tr.sent_lines)} lines!"
        finally:
            daemon.shutdown()


def test_v041_p0_hold_substate_0_vs_1_and_estop_all_states_invalidate():
    from sciscribe_workbench.serial_daemon import parse_grbl_status

    p0 = parse_grbl_status("<Hold:0|MPos:0,0,0>")
    p1 = parse_grbl_status("<Hold:1|MPos:0,0,0>")
    assert p0 is not None and p0.full_state == "Hold:0" and p0.substate == "0"
    assert p1 is not None and p1.full_state == "Hold:1" and p1.substate == "1"

    class Hold1Transport(MockGrblTransport):
        is_mock = False
        def write_raw(self, data: bytes) -> int:
            if data == b"!":
                self.raw_writes.append(data)
                self.state = "Hold:1"  # still decelerating!
                return 1
            return super().write_raw(data)

    # Hold:1 MUST report controller_hold_confirmed=False!
    tr1 = Hold1Transport(line_delay_s=0.0, stall_on_line=2)
    env = MachineEnvelope(z_max_mm=8.5)
    daemon = SerialDaemon(tr1, env, poll_slice_s=0.015)
    try:
        daemon.confirm_startup_verified(origin_confirmed=True, z_ref_confirmed=True, transform_confirmed=True)
        # Trigger ESTOP while IDLE -> MUST invalidate verification immediately!
        daemon.trigger_estop("idle estop")
        assert daemon.env.origin_verified is False, "IDLE ESTOP must invalidate verification!"
        daemon.reset_estop()

        # Re-verify, arm, then ESTOP while ARMED -> MUST invalidate verification!
        daemon.confirm_startup_verified(origin_confirmed=True, z_ref_confirmed=True, transform_confirmed=True)
        batch = build_batch_from_spec("j_h1", {"job_type": "dry_frame"}, daemon.env)
        auth = issue_arm_token(batch.job_id, batch.payload_hash)
        daemon.arm(auth)
        daemon.trigger_estop("armed estop")
        assert daemon.env.origin_verified is False, "ARMED ESTOP must invalidate verification!"
        daemon.reset_estop()

        # Re-verify & run stalled job -> Hold:1 MUST report controller_hold_confirmed=False!
        daemon.confirm_startup_verified(origin_confirmed=True, z_ref_confirmed=True, transform_confirmed=True)
        batch2 = build_batch_from_spec("j_h2", {"job_type": "dry_frame"}, daemon.env)
        auth2 = issue_arm_token(batch2.job_id, batch2.payload_hash)
        daemon.arm(auth2)
        out = {}
        t = threading.Thread(target=lambda: out.setdefault("res", daemon.run_batch_sync(batch2, auth2.token)))
        t.start()
        time.sleep(0.08)
        daemon.trigger_estop("test hold1")
        t.join(timeout=2.0)
        assert out["res"].estop_wire_delivered is True
        assert out["res"].controller_hold_confirmed is False, "Hold:1 must NOT confirm hold completed!"
    finally:
        daemon.shutdown()


def test_v041_real_com3_32_frame_periodic_wco_polling():
    # Simulates real BtWriter COM3: WCO ONLY appears on frames #8, #18, #28!
    class PeriodicWcoTransport(MockGrblTransport):
        is_mock = False
        def __init__(self):
            super().__init__(line_delay_s=0.0)
            self._q_num = 0
        def write_raw(self, data: bytes) -> int:
            if data == b"?":
                self._q_num += 1
                self.raw_writes.append(data)
                x, y, z = self.pos
                if self._q_num in (8, 18, 28):
                    self._resp_q.put(f"<{self.state}|MPos:{x:.3f},{y:.3f},{z:.3f}|FS:0,0|WCO:0.000,0.000,0.000>")
                else:
                    self._resp_q.put(f"<{self.state}|MPos:{x:.3f},{y:.3f},{z:.3f}|FS:0,0>")
                return 1
            return super().write_raw(data)

    tr = PeriodicWcoTransport()
    daemon = SerialDaemon(tr, MachineEnvelope(z_max_mm=8.5))
    try:
        v = daemon.confirm_startup_verified(origin_confirmed=True, z_ref_confirmed=True, transform_confirmed=True)
        assert v["verified"] is True and tr._q_num == 8
        batch = build_batch_from_spec("j_wco10", {"job_type": "dry_frame"}, daemon.env)
        auth = issue_arm_token(batch.job_id, batch.payload_hash)
        daemon.arm(auth)
        res = daemon.run_batch_sync(batch, auth.token)
        assert res.ok is True and tr._q_num >= 18
    finally:
        daemon.shutdown()


def test_v041_two_stage_soft_pen_landing_gcode():
    env = MachineEnvelope.for_mock(
        z_max_mm=8.5, default_z_mm=7.0,
        z_approach_mm=5.4, z_approach_feed_mm_min=240.0,
        z_touch_feed_mm_min=60.0, z_lift_feed_mm_min=400.0,
        default_feed_mm_min=1200.0,
    )
    batch = build_batch_from_spec("j_2stage", {
        "job_type": "custom_strokes",
        "strokes": [{"id": "S1", "z_mm": 7.0, "points_page_mm": [[40, 80], [70, 80]]}],
    }, env)
    joined = "\n".join(batch.gcode_lines)
    assert "G1 Z5.400 F240" in joined, f"missing stage-1 approach: {joined}"
    assert "G1 Z7.000 F60" in joined, f"missing stage-2 soft touch: {joined}"
    assert "G1 Z0.000 F400" in joined, f"missing controlled lift: {joined}"
    assert "F1200" in joined


def test_v041_document_mode_741_strokes_passes_and_z_repeat_aggregation():
    from sciscribe_workbench.vision_eval import recommend_z_from_job

    # 1) Full 741-stroke Mock default lab report in document mode MUST pass 4/4 cells!
    env = MachineEnvelope.for_mock(z_max_mm=8.5, default_z_mm=7.0)
    tr = MockGrblTransport(line_delay_s=0.0)
    daemon = SerialDaemon(tr, env)
    cam = MockBedCameraSource()
    try:
        with tempfile.TemporaryDirectory() as td:
            jm = JobManager(daemon, cam, Path(td))
            dry = jm.dry_run({"job_type": "layout_document", "layout": default_lab_report_layout()})
            arm = jm.arm(dry["job_id"], dry["payload_hash"])
            res = jm.run(dry["job_id"], arm["token"], use_camera=True, require_registration=True)
            assert res["experiment_ok"] is True
            assert res["vision"]["eval_mode"] == "document"
            assert res["vision"]["connected_count"] == res["vision"]["total_cells"]
            assert res["quality_ok"] is True

            # 2) Pure pen-up custom stroke MUST NOT draw mock ink!
            cam.clear_ink()
            d_up = jm.dry_run({
                "job_type": "custom_strokes",
                "strokes": [{"id": "UP1", "pen_down": False, "z_mm": 0.0, "points_page_mm": [[40, 80], [70, 80]]}],
            })
            a_up = jm.arm(d_up["job_id"], d_up["payload_hash"])
            r_up = jm.run(d_up["job_id"], a_up["token"], use_camera=True, require_registration=True)
            assert r_up["vision"]["cells"][0]["connected"] is False, "pen_down=False simulated ink!"
    finally:
        daemon.shutdown()

    # 3) Repeated Z level (7.0 pass + 7.0 fail) MUST NOT recommend 7.0!
    rep_job = {
        "job_type": "z_ladder", "status": "COMPLETED", "motion_status": "COMPLETED",
        "data_source": {"serial": "real", "camera": "ip_webcam"},
        "vision": {"scored": True, "cells": [
            {"id": "Z1", "z_mm": 7.0, "connected": True, "min_stroke_coverage": 0.96},
            {"id": "Z2", "z_mm": 7.0, "connected": False, "min_stroke_coverage": 0.30},
        ]},
    }
    assert recommend_z_from_job(rep_job)["ok"] is False


def test_v041_p1_disarm_vision_lock_cli_mutex_and_mcp_ping():
    from sciscribe_workbench.mcp_server import LayoutMcpHandler

    with tempfile.TemporaryDirectory() as td:
        bdir = Path(td)
        # MCP ping returns empty result dict
        mh = LayoutMcpHandler(bdir)
        assert mh.handle_request({"jsonrpc": "2.0", "id": 99, "method": "ping", "params": {}}) == {
            "jsonrpc": "2.0", "id": 99, "result": {},
        }

        httpd, ctx = create_server(host="127.0.0.1", port=0, base_dir=bdir, api_token="tok_v041")
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{httpd.server_port}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def call(method: str, path: str, body=None):
            headers = {"X-Workbench-Token": "tok_v041"}
            data = json.dumps(body).encode("utf-8") if body is not None else None
            if data is not None:
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
            try:
                with opener.open(req, timeout=15.0) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode("utf-8"))

        try:
            # allow_overlap="false" string MUST be rejected!
            c_ao, _ = call("POST", "/dry-run", {"job_type": "dry_frame", "allow_overlap": "false"})
            assert c_ao == 422

            # While ARMED, PUT /profiles/vision MUST be rejected (422)!
            _, d = call("POST", "/dry-run", {"job_type": "dry_frame"})
            _, a = call("POST", "/arm", {"job_id": d["job"]["job_id"]})
            c_v, _ = call("PUT", "/profiles/vision", {"ink_diff_threshold": 30})
            assert c_v == 422

            # CLI --require-scored + --no-camera MUST be rejected BEFORE motion!
            p = subprocess.run(
                [sys.executable, "-m", "sciscribe_workbench.cli", "--url", base, "--token", "tok_v041",
                 "run", d["job"]["job_id"], "--arm-token", a["token"], "--no-camera", "--require-scored"],
                cwd=str(ROOT), capture_output=True, text=True, timeout=15,
            )
            assert p.returncode != 0
            out = json.loads(p.stdout.strip())
            assert out["ok"] is False and out["code"] == "CLI_ERROR"
            # Verify 0 lines sent (daemon still ARMED!)
            _, st = call("GET", "/status")
            assert st["machine"]["state"] == "ARMED"
        finally:
            httpd.shutdown()
            httpd.server_close()
            ctx.daemon.shutdown()


def test_v042_p0_verification_epoch_blocks_estop_race():
    class SlowCloseRealTr(MockGrblTransport):
        is_mock = False
        def close(self) -> None:
            time.sleep(0.18)
            super().close()

    tr = SlowCloseRealTr(line_delay_s=0.0)
    daemon = SerialDaemon(tr, MachineEnvelope(z_max_mm=8.5))
    err_box: dict[str, Exception] = {}

    def _run_verify():
        try:
            daemon.confirm_startup_verified(origin_confirmed=True, z_ref_confirmed=True, transform_confirmed=True)
        except Exception as exc:
            err_box["exc"] = exc

    try:
        t = threading.Thread(target=_run_verify)
        t.start()
        time.sleep(0.05)  # probe already got Idle+WCO; now trigger ESTOP before close() returns!
        daemon.trigger_estop("race during verify-startup")
        t.join(timeout=2.0)
        assert "exc" in err_box and isinstance(err_box["exc"], SafetyError), f"stale verify resurrected! {err_box}"
        assert daemon.env.origin_verified is False, "verification MUST remain False after concurrent ESTOP!"
    finally:
        daemon.shutdown()


def test_v042_p0_exact_wco_parser_rejects_trailing_garbage_duplicate_and_005():
    from sciscribe_workbench.serial_daemon import parse_grbl_status

    assert parse_grbl_status("<Idle|MPos:0,0,0|WCO:0,0,0bad>") is None
    assert parse_grbl_status("<Idle|MPos:0,0,0|WCO:0,0,0|WCO:0,0,1>") is None
    assert parse_grbl_status("<Idle|MPos:0,0,0|MPos:1,0,0|WCO:0,0,0>") is None

    # Even WCO Z=+0.005 mm MUST be rejected (strict exact zero!)
    env = MachineEnvelope.for_mock(z_max_mm=8.5)
    tr = MockGrblTransport(line_delay_s=0.0, wco=(0.0, 0.0, 0.005))
    daemon = SerialDaemon(tr, env)
    try:
        batch = build_batch_from_spec("j_w005", {"job_type": "dry_frame"}, env)
        auth = issue_arm_token(batch.job_id, batch.payload_hash)
        daemon.arm(auth)
        res = daemon.run_batch_sync(batch, auth.token)
        assert res.ok is False and len(tr.sent_lines) == 0
    finally:
        daemon.shutdown()


def test_v042_p0_strict_safety_booleans_and_public_defaults_and_corrupt_occupancy():
    from sciscribe_workbench.camera import build_camera_from_profile
    from sciscribe_workbench.profiles import default_vision_profile

    # Public defaults MUST have zero personal LAN IP and zero hardcoded Z=7.0!
    assert default_vision_profile()["camera_url"] == ""
    cam_ip = build_camera_from_profile({"camera_mode": "ip_webcam", "camera_url": ""})
    assert "192.168." not in cam_ip.label

    env_pub = MachineEnvelope.for_mock(z_max_mm=8.5, default_z_mm=2.5)
    b_pub = build_batch_from_spec("j_pub", {"job_type": "layout_document", "layout": default_lab_report_layout()}, env_pub)
    assert all(abs(c["z_mm"] - 2.5) < 1e-6 for c in b_pub.cells), "default layout leaked hardcoded Z != machine default!"

    # SE(2) +35mm shift MUST be caught in precheck!
    bad_se2_doc = {**default_lab_report_layout(), "se2": {"tx_mm": 35.0, "ty_mm": 0.0, "theta_deg": 0.0}}
    chk = precheck_layout(bad_se2_doc, env_pub)
    assert chk["ok"] is False and any(i["code"] == "OUT_OF_BOUNDS" for i in chk["issues"])

    with tempfile.TemporaryDirectory() as td:
        bdir = Path(td)
        httpd, ctx = create_server(host="127.0.0.1", port=0, base_dir=bdir, api_token="tok_v042")
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{httpd.server_port}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def call(method: str, path: str, body=None):
            headers = {"X-Workbench-Token": "tok_v042"}
            data = json.dumps(body).encode("utf-8") if body is not None else None
            if data is not None:
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
            try:
                with opener.open(req, timeout=15.0) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode("utf-8"))

        try:
            # P0-3: allow_four_markers="false" string rejected (422)
            c_afm, _ = call("PUT", "/profiles/vision", {"allow_four_markers": "false"})
            assert c_afm == 422

            # P0-3: use_camera=null and require_registration=null rejected (422)
            _, d = call("POST", "/dry-run", {"job_type": "dry_frame"})
            _, a = call("POST", "/arm", {"job_id": d["job"]["job_id"]})
            c_uc, _ = call("POST", "/run", {"job_id": d["job"]["job_id"], "arm_token": a["token"], "use_camera": None})
            assert c_uc == 422
            c_rr, _ = call("POST", "/run", {"job_id": d["job"]["job_id"], "arm_token": a["token"], "require_registration": None})
            assert c_rr == 422

            # Corrupt sheet_occupancy.json MUST refuse dry-run on sheet_id (422), never silently bypass!
            (bdir / "state" / "sheet_occupancy.json").write_text("{corrupt", encoding="utf-8")
            c_cor, _ = call("POST", "/dry-run", {"job_type": "z_ladder", "z_levels_mm": [2.5], "sheet_id": "s_cor"})
            assert c_cor == 422

            # v0.4.3: Concurrent PUT /profiles/machine (speed vs z_max=7.3) MUST NEVER split disk vs runtime z_max!
            call("POST", "/disarm", {})
            results: list[tuple[int, dict]] = []
            def _put(payload):
                results.append(call("PUT", "/profiles/machine", payload))
            t_a = threading.Thread(target=_put, args=({"default_feed_mm_min": 1100.0},))
            t_b = threading.Thread(target=_put, args=({"z_max_mm": 7.3},))
            t_a.start(); t_b.start(); t_a.join(); t_b.join()
            assert all(code == 200 for code, _ in results)
            disk_zmax = json.loads((bdir / "config" / "machine_profile.json").read_text(encoding="utf-8"))["z_max_mm"]
            assert abs(disk_zmax - 7.3) < 1e-6 and abs(ctx.daemon.env.z_max_mm - 7.3) < 1e-6, (
                f"concurrent PUT split state! disk={disk_zmax}, runtime={ctx.daemon.env.z_max_mm}"
            )
            # And Z=8.0 MUST be rejected after z_max dropped to 7.3!
            c_z8, _ = call("POST", "/dry-run", {"job_type": "z_ladder", "z_levels_mm": [8.0]})
            assert c_z8 == 422
        finally:
            httpd.shutdown()
            httpd.server_close()
            ctx.daemon.shutdown()


def test_v050_pen_profiles_strict_interlocks_and_swap_epoch():
    from sciscribe_workbench.profiles import ProfileStore, default_pen_profiles
    from sciscribe_workbench.safety import compute_pen_swap_offset

    # Public defaults MUST have zero hardcoded personal Z=7.0!
    pub_pens = default_pen_profiles()
    assert "pen_1_black" in pub_pens and "pen_2_pencil" in pub_pens
    assert pub_pens["pen_1_black"]["z_down_mm"] < 5.0
    assert pub_pens["pen_2_pencil"]["z_down_mm"] < 5.0

    with tempfile.TemporaryDirectory() as td:
        store = ProfileStore(Path(td))
        # Missing pen_id MUST raise SafetyError (ZERO silent fallback!)
        try:
            store.get_pen_profile("pen_nonexistent")
            assert False, "missing pen_id silently fell back!"
        except SafetyError:
            pass

        # Two-cross pen swap offset: clean alignment passes, crooked mount (>1.2 mm divergence) refused!
        ok_off = compute_pen_swap_offset([[28.0, 52.0], [168.0, 238.0]], [[28.4, 51.7], [168.5, 237.6]])
        assert ok_off["ok"] is True and abs(ok_off["offset_dx_mm"] - (-0.45)) < 0.05
        bad_off = compute_pen_swap_offset([[28.0, 52.0], [168.0, 238.0]], [[28.0, 52.0], [170.5, 238.0]])
        assert bad_off["ok"] is False and bad_off["re_clamp_required"] is True

        # Effective Z ceiling takes min(machine, pen) & authorization CANNOT cross pen swap!
        env = MachineEnvelope.for_mock(z_max_mm=6.0, default_z_mm=2.5)
        tr = MockGrblTransport(line_delay_s=0.0)
        daemon = SerialDaemon(tr, env)
        cam = MockBedCameraSource()
        try:
            jm = JobManager(daemon, cam, Path(td) / "runs", store=store)
            store.save_pen_profiles({"pen_2_pencil": {"z_down_mm": 2.2, "z_max_mm": 5.0, "pause_every_mm": 40.0}})
            p2 = store.get_pen_profile("pen_2_pencil")
            assert p2.effective_envelope(env).z_max_mm == 5.0

            # Dry-run & arm for pen_1_black
            d1 = jm.dry_run({"job_type": "pen_reg_crosses", "pen_id": "pen_1_black"})
            a1 = jm.arm(d1["job_id"], d1["payload_hash"])

            # Park for pen swap MUST revoke arm & block re-arming while WAIT_PEN_SWAP!
            pk = daemon.park_for_pen_swap("pen_2_pencil")
            assert pk["parked"] is True and pk["revoked_job_id"] == d1["job_id"]
            try:
                jm.arm(d1["job_id"], d1["payload_hash"])
                assert False, "arm succeeded during WAIT_PEN_SWAP!"
            except SafetyError:
                pass

            # Confirm pen changed to pen_2_pencil -> old pen_1_black batch MUST STILL be rejected!
            cf = daemon.confirm_pen_changed("pen_2_pencil", pen_mounted_confirmed=True, z_rechecked_confirmed=True)
            assert cf["confirmed"] is True and cf["active_pen_id"] == "pen_2_pencil"
            try:
                jm.run(d1["job_id"], a1["token"], use_camera=False)
                assert False, "old black-pen token ran after swapping to pencil!"
            except SafetyError:
                pass

            # New pencil_z_probe for pen_2_pencil with pause_every_mm=40 splits cleanly into segments!
            dp = jm.dry_run({"job_type": "pencil_z_probe", "pen_id": "pen_2_pencil", "z_levels_mm": [1.8, 2.0, 2.2]})
            assert dp["stats"]["pen_id"] == "pen_2_pencil"
            assert dp["stats"]["total_segments"] >= 2
            dp_seg1 = jm.dry_run({
                "job_type": "pencil_z_probe", "pen_id": "pen_2_pencil",
                "z_levels_mm": [1.8, 2.0, 2.2], "segment_index": 1,
            })
            assert dp_seg1["stats"]["segment_index"] == 1
            assert dp_seg1["stats"]["strokes"] < dp["stats"]["strokes"]
        finally:
            daemon.shutdown()


def test_v050_stem_vector_plot_table_beam_and_apparatus():
    from sciscribe_workbench.stem_vector import (
        list_stem_elements,
        render_beam_diagram_block,
        render_data_plot_block,
        render_data_table_block,
        render_stem_diagram_block,
    )

    assert len(list_stem_elements()) >= 18

    # 1) Physics linear-fit data plot
    p_polys, p_meta = render_data_plot_block({
        "x_mm": 22, "y_mm": 160, "w_mm": 120, "h_mm": 75,
        "plot": {
            "title": "n-m Fit", "x_label": "m/kg", "y_label": "n/mm",
            "x_values": [1, 2, 3, 4, 5], "y_values": [12.5, 24.9, 37.4, 49.8, 62.3],
            "y_err": [0.5, 0.5, 0.5, 0.5, 0.5], "fit_mode": "linear", "marker": "odot", "grid": True,
        },
    }, {})
    assert len(p_polys) >= 20
    assert abs(p_meta["plot_stats"]["slope"] - 12.45) < 0.05
    assert p_meta["plot_stats"]["r2"] > 0.999

    # 2) Three-line data table
    t_polys, _ = render_data_table_block({
        "x_mm": 22, "y_mm": 110, "w_mm": 150, "h_mm": 44,
        "table": {"style": "three_line", "headers": ["序号", "m/kg", "n/mm"], "rows": [["1", "1.0", "12.5"], ["2", "2.0", "24.9"]]},
    }, {})
    assert len(t_polys) >= 10

    # 3) Mechanics of Materials beam solver (UDL 4kN/m on [0,2] + 6kN at x=3, L=4 -> RA=7.5, RB=6.5, Mmax=7.031)
    b_polys, b_meta = render_beam_diagram_block({
        "x_mm": 22, "y_mm": 44, "w_mm": 156, "h_mm": 116,
        "beam": {
            "length_m": 4.0,
            "supports": [{"type": "pin", "pos_m": 0.0, "label": "A"}, {"type": "roller", "pos_m": 4.0, "label": "B"}],
            "loads": [
                {"type": "udl", "start_m": 0.0, "end_m": 2.0, "q_kn_m": 4.0, "label": "q=4kN/m"},
                {"type": "point", "pos_m": 3.0, "mag_kn": 6.0, "label": "F=6kN"},
            ],
        },
    }, {})
    assert len(b_polys) >= 35
    mech = b_meta["mechanics"]
    assert abs(mech["reactions"][0]["fy_kn"] - 7.5) < 1e-2
    assert abs(mech["reactions"][1]["fy_kn"] - 6.5) < 1e-2
    assert abs(mech["max_abs_moment_knm"] - 7.031) < 0.05
    assert any(abs(xz - 1.875) < 0.02 for xz in mech["zero_shear_x_m"])

    # 4) Physics & Mechanics apparatus diagram
    d_polys, _ = render_stem_diagram_block({
        "x_mm": 114, "y_mm": 54, "w_mm": 64, "h_mm": 52,
        "diagram": {
            "title": "四杆与光路", "hand_sketch": 0.2,
            "elements": [
                {"type": "convex_lens", "x": 16, "y": 25, "h": 18, "label": "L"},
                {"type": "fixed_pivot", "x": 38, "y": 40, "label": "A"},
                {"type": "gear", "x": 50, "y": 24, "r": 7, "label": "Z1"},
                {"type": "dimension", "x0": 16, "y0": 44, "x1": 50, "y1": 44, "offset": 4, "label": "34"},
            ],
        },
    }, {})
    assert len(d_polys) >= 15


def test_v050_multipage_paper_presets_locked_zones_and_dual_pen_passes():
    from sciscribe_workbench.layout_engine import compile_layout_to_strokes, render_layout_preview_png, render_layout_vectors
    from sciscribe_workbench.profiles import (
        PAPER_PRESETS,
        default_pen_profiles,
        default_physics_mechanics_dual_pen_layout,
        validate_pen_profile,
    )

    env = MachineEnvelope.for_mock(z_max_mm=8.5, default_z_mm=2.5)
    doc = default_physics_mechanics_dual_pen_layout()
    p1 = render_layout_vectors(doc, env, page_index=1)
    p2 = render_layout_vectors(doc, env, page_index=2)
    assert p1["ok"] is True and p1["page_count"] == 2 and p1["precheck"]["total_strokes"] > 80
    assert p2["ok"] is True and p2["page_index"] == 2 and p2["precheck"]["total_strokes"] > 60
    assert "pen_1_black" in p1["precheck"]["pen_layers"]
    assert "pen_2_pencil" in p1["precheck"]["pen_layers"]

    # Separate Pass 1 (black) and Pass 2 (pencil) cleanly!
    pens = default_pen_profiles()
    pen_black = validate_pen_profile("pen_1_black", pens["pen_1_black"])
    pen_pencil = validate_pen_profile("pen_2_pencil", pens["pen_2_pencil"])
    st_p1, _, _ = compile_layout_to_strokes(doc, env, page_index=1, pen_layer_filter="pen_1_black", pen_profile=pen_black)
    st_p2, _, _ = compile_layout_to_strokes(doc, env, page_index=1, pen_layer_filter="pen_2_pencil", pen_profile=pen_pencil)
    assert len(st_p1) > 10 and len(st_p2) > 30
    assert all(abs(s.z_mm - pen_black.z_down_mm) < 1e-6 for s in st_p1)
    assert all(abs(s.z_mm - pen_pencil.z_down_mm) < 1e-6 for s in st_p2)

    # Locked teacher-grading zone & loose-leaf binding holes MUST raise hard errors!
    bad_locked = {
        "paper": PAPER_PRESETS["lab_report_a4"],
        "blocks": [{"id": "b1", "kind": "text", "label": "侵入评分栏", "x_mm": 150, "y_mm": 250, "w_mm": 30, "h_mm": 12, "plot_mode": "write", "content": "test"}],
    }
    chk_lz = precheck_layout(bad_locked, env)
    assert chk_lz["ok"] is False and any(i["code"] == "LOCKED_ZONE" for i in chk_lz["issues"])

    bad_holes = {
        "paper": PAPER_PRESETS["looseleaf_a4_left_holes"],
        "blocks": [{"id": "b2", "kind": "text", "label": "侵入装订孔", "x_mm": 18, "y_mm": 60, "w_mm": 40, "h_mm": 16, "plot_mode": "write", "content": "test"}],
    }
    chk_h = precheck_layout(bad_holes, env)
    assert chk_h["ok"] is False and any(i["code"] == "HOLE_KEEPOUT" for i in chk_h["issues"])

    # Two-color PNG preview works for both pages!
    with tempfile.TemporaryDirectory() as td:
        out1 = Path(td) / "p1.png"
        out2 = Path(td) / "p2.png"
        r1 = render_layout_preview_png(doc, env, out1, page_index=1)
        r2 = render_layout_preview_png(doc, env, out2, page_index=2)
        assert out1.is_file() and out1.stat().st_size > 10000 and r1["page_index"] == 1
        assert out2.is_file() and out2.stat().st_size > 10000 and r2["page_index"] == 2


def test_v050_http_cli_mcp_dual_pen_end_to_end():
    from sciscribe_workbench.mcp_server import LayoutMcpHandler

    with tempfile.TemporaryDirectory() as td:
        bdir = Path(td)
        # Read-only MCP v0.5 tools (ZERO serial/motion tools!)
        mh = LayoutMcpHandler(bdir)
        tools_resp = mh.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        tnames = {t["name"] for t in tools_resp["result"]["tools"]}
        assert {"list_pen_profiles", "list_paper_presets", "list_stem_elements"} <= tnames
        assert not any(k in tnames for k in ("run", "arm", "serial", "move", "park_swap"))
        r_dry = mh.call_tool("compile_layout_dryrun", {
            "name": "physics_mechanics_dual_pen", "page_index": 2, "pen_id": "pen_2_pencil",
        })
        assert r_dry["ok"] is True and r_dry["pen_id"] == "pen_2_pencil" and r_dry["stats"]["strokes"] > 30

        httpd, ctx = create_server(host="127.0.0.1", port=0, base_dir=bdir, api_token="tok_v050")
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{httpd.server_port}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def call(method: str, path: str, body=None):
            headers = {"X-Workbench-Token": "tok_v050"}
            data = json.dumps(body).encode("utf-8") if body is not None else None
            if data is not None:
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
            try:
                with opener.open(req, timeout=15.0) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode("utf-8"))

        try:
            c, st = call("GET", "/status")
            assert c == 200 and st["version"] == "0.7.0" and st["machine"]["active_pen_id"] == "pen_1_black"

            # Dual-pen full HTTP workflow: Pass 1 (black) -> park-swap -> confirm-swap (pencil) -> compute-offset -> Pass 2 (pencil)
            c, d1 = call("POST", "/layouts/to-batch", {"name": "physics_mechanics_dual_pen", "page_index": 1, "pen_id": "pen_1_black"})
            assert c == 200 and d1["job"]["pen_id"] == "pen_1_black"
            c, a1 = call("POST", "/arm", {"job_id": d1["job"]["job_id"]})
            assert c == 200
            c, r1 = call("POST", "/run", {"job_id": d1["job"]["job_id"], "arm_token": a1["token"], "use_camera": False})
            assert c == 200 and r1["motion_ok"] is True

            c, pk = call("POST", "/pens/park-swap", {"target_pen_id": "pen_2_pencil"})
            assert c == 200 and pk["parked"] is True
            c, cf = call("POST", "/pens/confirm-swap", {
                "active_pen_id": "pen_2_pencil", "pen_mounted_confirmed": True, "z_rechecked_confirmed": True,
            })
            assert c == 200 and cf["active_pen_id"] == "pen_2_pencil"

            c, off = call("POST", "/pens/compute-offset", {
                "ref_pts_mm": [[28.0, 52.0], [168.0, 238.0]],
                "measured_pts_mm": [[28.2, 51.9], [168.3, 237.8]],
                "apply_to_pen_id": "pen_2_pencil",
            })
            assert c == 200 and off["ok"] is True and off["applied_to_pen_id"] == "pen_2_pencil"

            c, d2 = call("POST", "/layouts/to-batch", {"name": "physics_mechanics_dual_pen", "page_index": 2, "pen_id": "pen_2_pencil"})
            assert c == 200 and d2["job"]["pen_id"] == "pen_2_pencil"
            c, a2 = call("POST", "/arm", {"job_id": d2["job"]["job_id"]})
            assert c == 200
            c, r2 = call("POST", "/run", {"job_id": d2["job"]["job_id"], "arm_token": a2["token"], "use_camera": False})
            assert c == 200 and r2["motion_ok"] is True
        finally:
            httpd.shutdown()
            httpd.server_close()
            ctx.daemon.shutdown()


def _make_synthetic_ruled_report_img(px_per_mm: float = 4.0):
    """Create a synthetic A4 ruled lab report sheet with 8 mm rules, a printed table, and a grade box."""
    import cv2
    import numpy as np

    k = px_per_mm
    w_px, h_px = int(round(210 * k)), int(round(297 * k))
    img = np.full((h_px, w_px, 3), 248, dtype=np.uint8)
    # 8 mm horizontal rules from y=50..234 mm
    y = 50.0
    while y <= 234.0:
        cv2.line(img, (int(20 * k), int(y * k)), (int(180 * k), int(y * k)), (165, 165, 175), 2)
        y += 8.0
    # Printed data table box at y=118..154 mm
    cv2.rectangle(img, (int(24 * k), int(118 * k)), (int(166 * k), int(154 * k)), (90, 90, 95), 2)
    for col_x in (60, 100, 135):
        cv2.line(img, (int(col_x * k), int(118 * k)), (int(col_x * k), int(154 * k)), (90, 90, 95), 2)
    # Bottom-right teacher grading box
    cv2.rectangle(img, (int(138 * k), int(236 * k)), (int(182 * k), int(264 * k)), (85, 85, 95), 2)
    return img


def _make_sample_pdf_bytes() -> bytes:
    import cv2
    import numpy as np
    import pymupdf  # type: ignore

    doc = pymupdf.open()
    pg = doc.new_page(width=595, height=842)
    pg.insert_text((72, 90), "Physics Lab Report: Young Modulus", fontsize=16)
    pg.insert_text((72, 135), "1. Principle: Measure wire elongation dL under load F using optical lever.", fontsize=11)
    pg.insert_text((72, 165), "2. Results: Measured E = 2.01e11 Pa with relative uncertainty 2.0%.", fontsize=11)
    # Embed a small synthetic diagram image so PDF image-box detection is verified!
    img = np.full((120, 200, 3), 240, dtype=np.uint8)
    cv2.rectangle(img, (15, 15), (185, 105), (40, 40, 40), 3)
    ok, png_buf = cv2.imencode(".png", img)
    assert ok
    pg.insert_image(pymupdf.Rect(120, 240, 460, 440), stream=png_buf.tobytes())
    raw = doc.tobytes()
    doc.close()
    return raw


def test_v060_camera_rotation_and_photo_to_template_pipeline():
    import cv2
    import numpy as np
    from sciscribe_workbench.paper_template import analyze_paper_and_build_template, rectify_paper_image
    from sciscribe_workbench.vision_eval import VisionConfig, default_vision_config

    env = MachineEnvelope.for_mock(z_max_mm=8.5, default_z_mm=2.5)
    # 1) Camera rotation 90° CW fixes landscape ArUco bed frame!
    cam = MockBedCameraSource()
    upright = cam.capture()
    landscape = cv2.rotate(upright, cv2.ROTATE_90_COUNTERCLOCKWISE)
    cfg = default_vision_config()
    cfg.camera_rotate_deg = 90
    rect, rinfo = rectify_paper_image(landscape, cfg, allow_quad_fallback=False)
    assert rinfo["registered_to_bed"] is True and rect.shape[1] == 840

    # 2) Handheld photo (white sheet on dark desk, NO ArUco markers) -> paper_quad_warp + rule & box detection!
    sheet = _make_synthetic_ruled_report_img(4.0)
    desk = np.full((1400, 1100, 3), 38, dtype=np.uint8)
    desk[106:106 + sheet.shape[0], 130:130 + sheet.shape[1]] = sheet
    cfg_no_rot = VisionConfig(bed_markers_mm=cfg.bed_markers_mm, camera_rotate_deg=0)
    rect_q, qinfo = rectify_paper_image(desk, cfg_no_rot, allow_quad_fallback=True)
    assert qinfo["rectification_mode"] == "paper_quad_warp"

    fake_ov = {"initial_ink_roi_page": [16.0, 40.0, 170.0, 235.0]}
    tpl = analyze_paper_and_build_template(
        rect_q, px_per_mm=4.0, env=env, calibration_overlay=fake_ov, template_name="real_sheet_test",
    )
    assert tpl["analysis"]["ruled_detected"] is True
    assert abs(tpl["analysis"]["rule_pitch_mm"] - 8.0) <= 0.6
    assert len(tpl["paper"]["locked_zones"]) >= 1
    chk = precheck_layout(tpl["layout"], env, page_index=1)
    assert chk["ok"] is True, f"auto-generated template failed precheck: {chk}"


def test_v060_pdf_to_layout_reflow_and_preserve_end_to_end():
    from sciscribe_workbench.pdf_importer import import_pdf_to_layout

    env = MachineEnvelope.for_mock(z_max_mm=8.5, default_z_mm=2.5)
    pdf_bytes = _make_sample_pdf_bytes()
    ov = {"initial_ink_roi_page": [16.0, 40.0, 170.0, 235.0]}

    # Mode 1: reflow into conservative ROI + figure keepout box
    r_reflow = import_pdf_to_layout(pdf_bytes, env=env, calibration_overlay=ov, mode="reflow", name="pdf_reflow_test")
    assert r_reflow["ok"] is True and r_reflow["extracted_chars"] > 40 and r_reflow["detected_images"] >= 1
    chk1 = precheck_layout(r_reflow["layout"], env, page_index=1)
    assert chk1["ok"] is True, f"PDF reflow failed precheck: {chk1}"
    # Compile straight into safe linted G-code!
    batch = build_batch_from_spec("j_pdf1", {"job_type": "layout_document", "layout": r_reflow["layout"], "page_index": 1}, env)
    assert batch.stats["strokes"] > 30 and batch.stats["soft_limit_violations"] == 0

    # Mode 2: preserve original PDF block geometry
    r_pres = import_pdf_to_layout(pdf_bytes, env=env, calibration_overlay=ov, mode="preserve", name="pdf_pres_test")
    assert r_pres["ok"] is True and r_pres["output_pages"] == 1
    chk2 = precheck_layout(r_pres["layout"], env, page_index=1)
    assert chk2["ok"] is True, f"PDF preserve failed precheck: {chk2}"


def test_v060_http_and_mcp_photo_template_pdf_and_overlay():
    import base64
    import cv2
    from sciscribe_workbench.mcp_server import LayoutMcpHandler

    pdf_bytes = _make_sample_pdf_bytes()
    sheet = _make_synthetic_ruled_report_img(4.0)
    ok_jpg, jpg_buf = cv2.imencode(".jpg", sheet)
    assert ok_jpg

    with tempfile.TemporaryDirectory() as td:
        bdir = Path(td)
        # Write local sample overlay + PDF + photo to test MCP & HTTP
        (bdir / "sample.pdf").write_bytes(pdf_bytes)
        (bdir / "sample_sheet.jpg").write_bytes(jpg_buf.tobytes())

        mh = LayoutMcpHandler(bdir)
        tools_resp = mh.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        tnames = {t["name"] for t in tools_resp["result"]["tools"]}
        assert {"extract_template_from_photo", "import_pdf_to_layout"} <= tnames
        assert not any(k in tnames for k in ("run", "arm", "serial", "move"))

        m_tpl = mh.call_tool("extract_template_from_photo", {"image_path": str(bdir / "sample_sheet.jpg"), "name": "mcp_sheet"})
        assert m_tpl["ok"] is True and m_tpl["analysis"]["ruled_detected"] is True
        m_pdf = mh.call_tool("import_pdf_to_layout", {"pdf_path": str(bdir / "sample.pdf"), "name": "mcp_pdf", "base_layout_name": "mcp_sheet"})
        assert m_pdf["ok"] is True and m_pdf["output_pages"] >= 1

        httpd, ctx = create_server(host="127.0.0.1", port=0, base_dir=bdir, api_token="tok_v060")
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{httpd.server_port}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def call(method: str, path: str, body=None):
            headers = {"X-Workbench-Token": "tok_v060"}
            data = json.dumps(body).encode("utf-8") if body is not None else None
            if data is not None:
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
            try:
                with opener.open(req, timeout=20.0) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode("utf-8"))

        try:
            c, t_cam = call("POST", "/paper-template/from-camera", {"name": "cam_tpl"})
            assert c == 200 and t_cam["ok"] is True and t_cam["rect_info"]["registered_to_bed"] is True

            c, t_img = call("POST", "/paper-template/from-image", {
                "name": "img_tpl", "image_base64": base64.b64encode(jpg_buf.tobytes()).decode("ascii"),
            })
            assert c == 200 and t_img["analysis"]["ruled_detected"] is True

            c, p_imp = call("POST", "/layouts/import-pdf", {
                "name": "http_pdf", "mode": "reflow", "base_layout_name": "img_tpl",
                "pdf_base64": base64.b64encode(pdf_bytes).decode("ascii"),
            })
            assert c == 200 and p_imp["ok"] is True and p_imp["precheck"]["ok"] is True
        finally:
            httpd.shutdown()
            httpd.server_close()
            ctx.daemon.shutdown()


def test_v070_token_injection_subpage_pack_indent_and_live_se2_alignment():
    import base64
    import cv2
    import numpy as np
    from sciscribe_workbench.layout_engine import render_layout_vectors
    from sciscribe_workbench.paper_template import detect_printed_frame_mm, solve_se2_from_quads

    # 1) Token injection in index.html MUST NOT double-replace window.__WORKBENCH_TOKEN__!
    with tempfile.TemporaryDirectory() as td:
        bdir = Path(td)
        httpd, ctx = create_server(host="127.0.0.1", port=0, base_dir=bdir, api_token="9f1a_tok_v070")
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{httpd.server_port}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def call(method: str, path: str, body=None):
            headers = {"X-Workbench-Token": "9f1a_tok_v070"}
            data = json.dumps(body).encode("utf-8") if body is not None else None
            if data is not None:
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
            try:
                with opener.open(req, timeout=20.0) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode("utf-8"))

        try:
            with opener.open(base + "/", timeout=10.0) as r:
                html_txt = r.read().decode("utf-8")
            assert 'window.__WORKBENCH_TOKEN__ = "9f1a_tok_v070";' in html_txt, "Token double-replacement regression!"
            assert 'window.9f1a_tok_v070' not in html_txt

            c_st, st = call("GET", "/status")
            assert c_st == 200 and st["version"] == "0.7.0"

            # 2) First-line inline-after-label indent shifts line 1 right while line 2 stays at left edge!
            doc_indent = {
                "schema_version": "sciscribe-layout-v2",
                "name": "indent_test",
                "paper": {"width_mm": 210, "height_mm": 297, "locked_zones": []},
                "defaults": {"font_size_mm": 5.2, "line_pitch_mm": 8.0, "style_preset": "none", "seed": 1},
                "pages": [{
                    "page_index": 1, "title": "P1", "locked_zones": [], "se2": None,
                    "blocks": [
                        {
                            "id": "b0", "kind": "text", "label": "no_indent",
                            "x_mm": 24.0, "y_mm": 50.0, "w_mm": 120.0, "h_mm": 40.0,
                            "font_size_mm": 5.2, "line_pitch_mm": 8.0, "first_line_indent_mm": 0.0,
                            "plot_mode": "write", "pen_layer": "pen_1_black",
                            "content": "实验目的测定金属丝杨氏弹性模量并学习逐差法处理数据",
                        },
                        {
                            "id": "b1", "kind": "text", "label": "with_indent",
                            "x_mm": 24.0, "y_mm": 100.0, "w_mm": 120.0, "h_mm": 40.0,
                            "font_size_mm": 5.2, "line_pitch_mm": 8.0, "first_line_indent_mm": 26.0,
                            "plot_mode": "write", "pen_layer": "pen_1_black",
                            "content": "实验目的测定金属丝杨氏弹性模量并学习逐差法处理数据",
                        },
                    ],
                }],
            }
            c_v, rv = call("POST", "/layouts/render-vectors", {"layout": doc_indent, "page_index": 1})
            assert c_v == 200 and rv["ok"] is True and rv["blocks"][0]["path_d"] and rv["blocks"][1]["path_d"]
            rv_local = render_layout_vectors(doc_indent, ctx.daemon.env, page_index=1)
            p0 = rv_local["blocks"][0]["polylines"]
            p1 = rv_local["blocks"][1]["polylines"]
            line1_x0 = min(pt[0] for s in p0 for pt in s if pt[1] < 58.0)
            line1_x1 = min(pt[0] for s in p1 for pt in s if pt[1] < 108.0)
            assert line1_x1 - line1_x0 >= 22.0, f"first_line_indent_mm did not shift line 1: {line1_x0} vs {line1_x1}"
            line2_x1 = min(pt[0] for s in p1 for pt in s if pt[1] > 108.0)
            assert line2_x1 < line1_x1 - 18.0, f"line 2 failed to return to left margin: {line2_x1} vs {line1_x1}"

            # 3) Synthetic printed-frame + subpage pack + tilted live photo SE(2) alignment!
            def _make_bed_with_frame(shift_x=0.0, shift_y=0.0, rot_deg=0.0):
                cam = MockBedCameraSource()
                img = cam.capture()
                # Draw crisp black printed outer frame on the canonical Mock bed (4 px/mm)
                k = 4.0
                q = np.array([[30.0, 46.0], [178.0, 46.0], [178.0, 232.0], [30.0, 232.0]], dtype=np.float64)
                c = q.mean(axis=0)
                rad = np.radians(rot_deg)
                R = np.array([[np.cos(rad), -np.sin(rad)], [np.sin(rad), np.cos(rad)]])
                qt = (q - c) @ R.T + c + np.array([shift_x, shift_y])
                cv2.polylines(img, [(qt * k).astype(np.int32).reshape(-1, 1, 2)], True, (25, 25, 25), 3)
                ok_e, buf = cv2.imencode(".jpg", img)
                assert ok_e
                return img, base64.b64encode(buf.tobytes()).decode("ascii")

            img_ref, b64_ref = _make_bed_with_frame(0.0, 0.0, 0.0)
            f_ref = detect_printed_frame_mm(img_ref, 4.0)
            assert f_ref is not None and abs(f_ref["w_mm"] - 148.0) < 2.5

            c_sub, sub_res = call("POST", "/paper-template/add-subpage", {
                "layout": doc_indent, "layout_name": "pack_v070",
                "image_base64": b64_ref, "page_title": "第 2 页 · 实拍子模版",
            })
            assert c_sub == 200 and sub_res["ok"] is True and sub_res["page_index"] == 2
            assert sub_res["subpage"]["bg_preview_url"].startswith("/runs/")
            assert sub_res["subpage"]["anchor_frame_mm"] is not None

            # Now simulate placing paper shifted (+4.0, -3.0 mm) and tilted (+2.5 deg)!
            _, b64_tilt = _make_bed_with_frame(4.0, -3.0, 2.5)
            c_al, al_res = call("POST", "/paper-align/from-image", {
                "layout": sub_res["layout"], "page_index": 2, "auto_match_page": False,
                "image_base64": b64_tilt,
            })
            assert c_al == 200 and al_res["aligned"] is True
            se2 = al_res["se2"]
            assert abs(se2["tx_mm"] - 4.0) < 0.8 and abs(se2["ty_mm"] - (-3.0)) < 0.8
            assert abs(se2["theta_deg"] - 2.5) < 0.4, f"unexpected SE(2): {se2}"

            # Test pure rigid SE(2) helper accuracy
            s_exact = solve_se2_from_quads([[0, 0], [100, 0], [100, 100], [0, 100]], [[5, -2], [105, -2], [105, 98], [5, 98]])
            assert abs(s_exact["tx_mm"] - 5.0) < 1e-3 and abs(s_exact["ty_mm"] + 2.0) < 1e-3 and abs(s_exact["theta_deg"]) < 1e-3
        finally:
            httpd.shutdown()
            httpd.server_close()
            ctx.daemon.shutdown()


if __name__ == "__main__":
    tests = [
        test_p0_1_estop_and_immediate_reset_cannot_resume_old_job,
        test_p0_2_persistent_alarm_on_post_probe_latches_estop,
        test_p0_3_unverified_startup_and_bad_pre_probe_rejected,
        test_p0_4_diagonal_clip_crossing_and_left_channel_pen_down,
        test_p0_6_worker_oserror_does_not_kill_thread_or_hang,
        test_p0_7_zero_markers_refuses_before_motion_zero_lines_sent,
        test_p0_8_forbid_real_serial_with_mock_camera,
        test_p1_spec_validation_overlap_and_feed_quantization,
        test_p1_replay_preserves_before_jpg_and_arm_revocation_and_immutability,
        test_p1_vision_local_shadow_6mm_gap_four_marker_and_reverse_stroke,
        test_agent_cli_compact_status_security_and_sheet_occupancy,
        test_human_native_layout_editor_and_profiles_api,
        test_v03_real_sciscribe_vector_handwriting_and_png_preview,
        test_v03_rectified_capture_and_z_advisor,
        test_v03_readonly_mcp_server_protocol,
        test_v04_p0_pen_down_false_plunge_and_string_bool_blocked,
        test_v04_p0_missing_or_corrupt_wco_and_verify_startup_invalidation,
        test_v04_p0_fast_estop_during_post_probe_and_dynamic_timeout,
        test_v04_p0_z_recommender_rejects_failed_middle_and_estop,
        test_v04_vision_adversarial_hard_shadow_midline_nonuniform_and_full_page,
        test_v04_p1_atomic_sheet_overlap_profile_rollback_se2_and_cli_semantics,
        test_v041_p0_strict_zero_wco_prevents_limit_penetration,
        test_v041_p0_hold_substate_0_vs_1_and_estop_all_states_invalidate,
        test_v041_real_com3_32_frame_periodic_wco_polling,
        test_v041_two_stage_soft_pen_landing_gcode,
        test_v041_document_mode_741_strokes_passes_and_z_repeat_aggregation,
        test_v041_p1_disarm_vision_lock_cli_mutex_and_mcp_ping,
        test_v042_p0_verification_epoch_blocks_estop_race,
        test_v042_p0_exact_wco_parser_rejects_trailing_garbage_duplicate_and_005,
        test_v042_p0_strict_safety_booleans_and_public_defaults_and_corrupt_occupancy,
        test_v050_pen_profiles_strict_interlocks_and_swap_epoch,
        test_v050_stem_vector_plot_table_beam_and_apparatus,
        test_v050_multipage_paper_presets_locked_zones_and_dual_pen_passes,
        test_v050_http_cli_mcp_dual_pen_end_to_end,
        test_v060_camera_rotation_and_photo_to_template_pipeline,
        test_v060_pdf_to_layout_reflow_and_preserve_end_to_end,
        test_v060_http_and_mcp_photo_template_pdf_and_overlay,
        test_v070_token_injection_subpage_pack_indent_and_live_se2_alignment,
    ]
    for fn in tests:
        fn()
        print(f"PASS {fn.__name__}")
    print(f"==== {len(tests)} passed, 0 failed ====")
