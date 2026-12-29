"""Agent-Native & Human-Friendly HTTP JSON CLI for sciscribe-workbench v0.2.

Ergonomics upgrades (addressing all 5 Agent UX findings from GPT-6.3-Astra xhigh):
1. Default compact 1-line JSON stdout; optional --pretty, --full, --fields k1,k2.
2. Zero raw Python tracebacks: every invalid argument, file error, or HTTP error prints
   machine-readable JSON {"ok": false, "code": "...", "error": "..."} on stdout!
3. Smooth 3-stage safety workflow without tedious manual hash/token copy-paste:
   - cli dry-run --spec experiment.json   (caches job_id -> payload_hash)
   - cli arm <job_id>                     (auto-reads frozen payload_hash; --hash optional)
   - cli run <job_id> --confirm [--wait]  (auto-reads short-lived arm_token; --arm-token optional)
   - cli job <job_id> [--summary]
4. Async polling with --wait eliminates 180s HTTP timeout on long multi-stroke runs.
5. Token format ('arm_<hex>') + named flags prevent '-' flag collisions in argparse.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


class _JsonArgParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError(message)


def _state_dir() -> Path:
    d = Path(__file__).resolve().parent.parent / "state"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _load_conn(base_url: str | None, token: str | None) -> tuple[str, str]:
    tok_file = _state_dir() / ".workbench_token"
    saved: dict[str, Any] = {}
    if tok_file.is_file():
        try:
            saved = json.loads(tok_file.read_text(encoding="utf-8"))
        except Exception:
            saved = {}
    url = (base_url or saved.get("url") or "http://127.0.0.1:8790").rstrip("/")
    tok = token or saved.get("token") or ""
    return url, tok


def _load_session() -> dict[str, Any]:
    p = _state_dir() / "cli_session.json"
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {"jobs": {}}


def _save_session(sess: dict[str, Any]) -> None:
    p = _state_dir() / "cli_session.json"
    p.write_text(json.dumps(sess, ensure_ascii=False, indent=2), encoding="utf-8")


def _req(method: str, url: str, token: str, payload: dict[str, Any] | None = None,
         timeout_s: float = 60.0) -> tuple[int, dict[str, Any]]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    headers = {"X-Workbench-Token": token}
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            return err.code, json.loads(raw)
        except Exception:
            return err.code, {"ok": False, "code": f"HTTP_{err.code}", "error": raw}
    except Exception as exc:
        return 0, {"ok": False, "code": "CONNECTION_ERROR", "error": str(exc)}


def _filter_fields(data: dict[str, Any], fields_csv: str | None) -> dict[str, Any]:
    if not fields_csv:
        return data
    keys = [k.strip() for k in fields_csv.split(",") if k.strip()]
    return {k: data[k] for k in keys if k in data}


def _emit(data: dict[str, Any], *, pretty: bool = False, fields: str | None = None) -> None:
    out = _filter_fields(data, fields)
    if pretty:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(out, ensure_ascii=False, separators=(",", ":")))


def _parse_float_list(raw: str, name: str) -> list[float]:
    vals: list[float] = []
    for part in raw.split(","):
        s = part.strip()
        if not s:
            continue
        try:
            vals.append(float(s))
        except ValueError as exc:
            raise ValueError(f"invalid float in {name}: {s!r}") from exc
    if not vals:
        raise ValueError(f"{name} produced an empty list")
    return vals


def main(argv: list[str] | None = None) -> int:
    ap = _JsonArgParser(prog="sciscribe-workbench-cli", description="Agent-native JSON CLI for sciscribe-workbench v0.2")
    ap.add_argument("--url", default=None, help="Workbench URL (default from state/.workbench_token)")
    ap.add_argument("--token", default=None, help="API token (default from state/.workbench_token)")
    ap.add_argument("--pretty", action="store_true", help="Pretty-print multi-line JSON")
    ap.add_argument("--full", action="store_true", help="Request full detail where supported")
    ap.add_argument("--fields", default=None, help="Comma-separated top-level keys to keep in stdout")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status")
    sub.add_parser("probe")
    p_vs = sub.add_parser("verify-startup")
    p_vs.add_argument("--confirm-origin", action="store_true")
    p_vs.add_argument("--confirm-z", action="store_true")
    p_vs.add_argument("--confirm-transform", action="store_true")
    sub.add_parser("capture")
    sub.add_parser("reset-estop")
    sub.add_parser("disarm")
    sub.add_parser("pens")

    p_park = sub.add_parser("park-swap")
    p_park.add_argument("--target-pen", default=None)

    p_cswap = sub.add_parser("confirm-swap")
    p_cswap.add_argument("--pen", required=True, help="Active mounted pen_id e.g. pen_2_pencil")
    p_cswap.add_argument("--confirm-mounted", action="store_true")
    p_cswap.add_argument("--confirm-z", action="store_true")

    p_es = sub.add_parser("estop")
    p_es.add_argument("--reason", default="CLI operator ESTOP")

    p_job = sub.add_parser("job")
    p_job.add_argument("job_id")
    p_job.add_argument("--summary", action="store_true")

    p_slot = sub.add_parser("free-slot")
    p_slot.add_argument("sheet_id")
    p_slot.add_argument("--width", type=float, default=30.0)
    p_slot.add_argument("--height", type=float, default=35.0)

    p_dry = sub.add_parser("dry-run")
    p_dry.add_argument("--spec", default=None, help="Path to structured JSON spec file")
    p_dry.add_argument("--type", dest="job_type", default=None,
                       choices=["z_ladder", "grid_matrix", "dry_frame", "custom_strokes",
                                "pen_reg_crosses", "pencil_z_probe", "layout_document"])
    p_dry.add_argument("--z-levels", default=None, help="Comma-separated Z mm e.g. 2.2,2.4,2.6")
    p_dry.add_argument("--z", type=float, default=None, help="Z mm for grid_matrix/custom_strokes")
    p_dry.add_argument("--feed", type=float, default=None, help="Override write feed mm/min (defaults to pen/machine profile)")
    p_dry.add_argument("--pen", dest="pen_id", default=None, help="Bind batch strictly to pen_id e.g. pen_1_black or pen_2_pencil")
    p_dry.add_argument("--page", dest="page_index", type=int, default=None, help="1-indexed page number for layout_document")
    p_dry.add_argument("--segment", dest="segment_index", type=int, default=None, help="1-indexed lead-advance segment")
    p_dry.add_argument("--sheet-id", default=None)
    p_dry.add_argument("--spec-json", default=None, help="Inline JSON overrides")

    p_arm = sub.add_parser("arm")
    p_arm.add_argument("job_id")
    p_arm.add_argument("payload_hash", nargs="?", default=None, help="Optional frozen hash (auto-read if omitted)")
    p_arm.add_argument("--hash", dest="payload_hash_flag", default=None)
    p_arm.add_argument("--ttl", type=float, default=120.0)

    p_run = sub.add_parser("run")
    p_run.add_argument("job_id")
    p_run.add_argument("arm_token_pos", nargs="?", default=None, help="Optional arm token (auto-read with --confirm)")
    p_run.add_argument("--arm-token", default=None, help="Explicit arm token")
    p_run.add_argument("--confirm", action="store_true", help="Confirm execution using cached short-lived arm token")
    p_run.add_argument("--wait", action="store_true", help="Submit async and poll until completion (no 180s timeout)")
    p_run.add_argument("--no-camera", action="store_true")
    p_run.add_argument("--no-require-reg", action="store_true")
    p_run.add_argument("--require-scored", action="store_true", help="Fail (exit 1) if vision did not produce scored cells")

    pretty = "--pretty" in (argv if argv is not None else sys.argv[1:])
    try:
        args = ap.parse_args(argv)
    except ValueError as exc:
        _emit({"ok": False, "code": "INVALID_ARGS", "error": str(exc)}, pretty=pretty)
        return 2
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0

    base, tok = _load_conn(args.url, args.token)
    sess = _load_session()

    try:
        if args.cmd == "status":
            q = "?full=1" if args.full else ""
            code, res = _req("GET", f"{base}/status{q}", tok)
        elif args.cmd == "probe":
            code, res = _req("POST", f"{base}/probe", tok, {})
        elif args.cmd == "verify-startup":
            code, res = _req("POST", f"{base}/verify-startup", tok, {
                "origin_confirmed": bool(args.confirm_origin),
                "z_ref_confirmed": bool(args.confirm_z),
                "transform_confirmed": bool(args.confirm_transform),
            })
        elif args.cmd == "capture":
            code, res = _req("POST", f"{base}/capture", tok, {})
        elif args.cmd == "estop":
            code, res = _req("POST", f"{base}/estop", tok, {"reason": args.reason})
        elif args.cmd == "reset-estop":
            code, res = _req("POST", f"{base}/reset-estop", tok, {})
        elif args.cmd == "disarm":
            code, res = _req("POST", f"{base}/disarm", tok, {})
        elif args.cmd == "pens":
            code, res = _req("GET", f"{base}/profiles/pens", tok)
        elif args.cmd == "park-swap":
            code, res = _req("POST", f"{base}/pens/park-swap", tok, {"target_pen_id": args.target_pen})
        elif args.cmd == "confirm-swap":
            code, res = _req("POST", f"{base}/pens/confirm-swap", tok, {
                "active_pen_id": args.pen,
                "pen_mounted_confirmed": bool(args.confirm_mounted),
                "z_rechecked_confirmed": bool(args.confirm_z),
            })
        elif args.cmd == "job":
            q = "?summary=1" if (args.summary and not args.full) else ""
            code, res = _req("GET", f"{base}/jobs/{args.job_id}{q}", tok)
        elif args.cmd == "free-slot":
            code, res = _req("POST", f"{base}/sheets/{args.sheet_id}/free-slot", tok, {
                "width_mm": args.width, "height_mm": args.height,
            })
        elif args.cmd == "dry-run":
            spec: dict[str, Any] = {}
            if args.spec:
                sp = Path(args.spec)
                if not sp.is_file():
                    raise ValueError(f"spec file not found: {args.spec}")
                spec = json.loads(sp.read_text(encoding="utf-8"))
            if args.job_type:
                spec["job_type"] = args.job_type
            if args.feed is not None:
                spec["feed_mm_min"] = args.feed
            if args.z_levels is not None:
                spec["z_levels_mm"] = _parse_float_list(args.z_levels, "--z-levels")
            if args.z is not None:
                spec["z_mm"] = args.z
            if args.pen_id:
                spec["pen_id"] = args.pen_id
            if args.page_index is not None:
                spec["page_index"] = args.page_index
            if args.segment_index is not None:
                spec["segment_index"] = args.segment_index
            if args.sheet_id:
                spec["sheet_id"] = args.sheet_id
            if args.spec_json:
                spec.update(json.loads(args.spec_json))
            if not spec.get("job_type"):
                raise ValueError("specify --type or provide job_type in --spec file")
            code, res = _req("POST", f"{base}/dry-run", tok, spec)
            if 200 <= code < 300 and res.get("ok") and "job" in res:
                jid = res["job"]["job_id"]
                sess.setdefault("jobs", {})[jid] = {"payload_hash": res["job"]["payload_hash"]}
                _save_session(sess)
                if not args.full:
                    j = res["job"]
                    res = {
                        "ok": True,
                        "job_id": j["job_id"],
                        "job_type": j["job_type"],
                        "payload_hash": j["payload_hash"],
                        "stats": j["stats"],
                        "gcode_file": j["gcode_file"],
                    }
        elif args.cmd == "arm":
            phash = args.payload_hash_flag or args.payload_hash
            if not phash:
                phash = (sess.get("jobs", {}).get(args.job_id) or {}).get("payload_hash")
            if not phash:
                c_j, r_j = _req("GET", f"{base}/jobs/{args.job_id}", tok)
                if 200 <= c_j < 300 and r_j.get("ok"):
                    phash = r_j["job"]["payload_hash"]
            if not phash:
                raise ValueError(f"could not resolve payload_hash for {args.job_id}; pass --hash")
            code, res = _req("POST", f"{base}/arm", tok, {
                "job_id": args.job_id, "payload_hash": phash, "ttl_seconds": args.ttl,
            })
            if 200 <= code < 300 and res.get("ok") and res.get("token"):
                sess.setdefault("jobs", {}).setdefault(args.job_id, {})["arm_token"] = res["token"]
                _save_session(sess)
        elif args.cmd == "run":
            if args.require_scored and args.no_camera:
                raise ValueError("--require-scored cannot be combined with --no-camera (refused before motion)")
            arm_tok = args.arm_token or args.arm_token_pos
            if not arm_tok:
                if not args.confirm:
                    raise ValueError("pass --confirm (to use cached arm token) or --arm-token <token>")
                arm_tok = (sess.get("jobs", {}).get(args.job_id) or {}).get("arm_token")
            if not arm_tok:
                raise ValueError(f"no cached arm token for {args.job_id}; run 'cli arm {args.job_id}' first")
            payload = {
                "job_id": args.job_id,
                "arm_token": arm_tok,
                "use_camera": not args.no_camera,
                "require_registration": not args.no_require_reg,
                "async": bool(args.wait),
            }
            code, res = _req("POST", f"{base}/run", tok, payload, timeout_s=120.0)
            if args.wait and 200 <= code < 300 and res.get("ok"):
                # Poll job until terminal state
                while True:
                    time.sleep(0.25)
                    code, poll = _req("GET", f"{base}/jobs/{args.job_id}", tok, timeout_s=15.0)
                    if not (200 <= code < 300) or not poll.get("ok"):
                        res = poll
                        break
                    st = poll["job"]["status"]
                    if st not in ("RUNNING", "ARMED", "DRY_RUN_OK"):
                        j = poll["job"]
                        res = {
                            "ok": bool(j.get("experiment_ok", (j.get("execution") or {}).get("ok", False))),
                            "motion_ok": j.get("motion_ok"),
                            "vision_ok": j.get("vision_ok"),
                            "experiment_ok": j.get("experiment_ok"),
                            "job": j,
                        }
                        break
            if isinstance(res.get("job"), dict):
                j = res["job"]
                vis = j.get("vision") or {}
                exp_ok = bool(j.get("experiment_ok", res.get("ok", False)))
                if args.require_scored and not vis.get("scored"):
                    exp_ok = False
                if not args.full:
                    res = {
                        "ok": exp_ok,
                        "motion_ok": j.get("motion_ok"),
                        "vision_ok": j.get("vision_ok"),
                        "quality_ok": j.get("quality_ok"),
                        "experiment_ok": exp_ok,
                        "job_id": j["job_id"],
                        "status": j["status"],
                        "motion_status": j.get("motion_status"),
                        "vision_status": j.get("vision_status"),
                        "data_source": j.get("data_source"),
                        "profile_versions": j.get("profile_versions"),
                        "execution": j.get("execution"),
                        "vision_summary": {
                            "scored": vis.get("scored"),
                            "registered": vis.get("registered"),
                            "markers": vis.get("markers"),
                            "error_mm": vis.get("error_mm"),
                            "connected_count": vis.get("connected_count"),
                            "total_cells": vis.get("total_cells"),
                            "preview": vis.get("preview"),
                            "reason": vis.get("reason"),
                        } if vis else None,
                    }
                else:
                    res["ok"] = exp_ok
        else:
            raise ValueError(f"unknown command {args.cmd!r}")
    except Exception as exc:
        _emit({"ok": False, "code": "CLI_ERROR", "error": str(exc)}, pretty=args.pretty)
        return 2

    _emit(res, pretty=args.pretty, fields=args.fields)
    return 0 if 200 <= code < 300 and res.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
