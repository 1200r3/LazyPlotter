"""Zero-dependency Read-Only / Layout-Layer MCP Server (JSON-RPC 2.0 over stdio).

HARD SAFETY BOUNDARY:
- Exposes ONLY layout CRUD, geometric & real-vector precheck, visual PNG preview rendering
  (so VLM Agents visually inspect their own layout!), style/font discovery, and offline
  dry-run G-code compilation.
- NEVER opens serial ports, NEVER transmits G-code, NEVER moves physical hardware!
"""
from __future__ import annotations

import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from .jobs import build_batch_from_spec
from .layout_engine import (
    list_available_styles_and_fonts,
    render_layout_preview_png,
    render_layout_vectors,
)
from .paper_template import analyze_paper_and_build_template, rectify_paper_image
from .pdf_importer import import_pdf_to_layout
from .profiles import ProfileStore, list_paper_presets, machine_profile_to_envelope
from .stem_vector import list_stem_elements
from .vision_eval import vision_config_from_profile


TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_layouts",
        "description": "List all saved .sciscribe.json layout documents shared with the Human Layout Editor.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_layout",
        "description": "Read a saved .sciscribe.json layout document along with its deterministic geometric precheck.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Layout name without .sciscribe.json suffix"}},
            "required": ["name"],
        },
    },
    {
        "name": "save_layout",
        "description": "Create or update a .sciscribe.json layout document (immediately editable by humans in SciScribeWorkbench.exe).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "layout": {"type": "object", "description": "Full .sciscribe.json object with paper, defaults, and blocks[]"},
            },
            "required": ["name", "layout"],
        },
    },
    {
        "name": "precheck_layout",
        "description": "Run real sciscribe + STEM vector layout + deterministic geometric precheck (clip keep-out, locked zones, bed bounds, overlap, true vector overflow).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Saved layout name (optional if layout object supplied)"},
                "layout": {"type": "object", "description": "Inline .sciscribe.json object (optional if name supplied)"},
                "page_index": {"type": "integer", "default": 1, "description": "1-indexed page number for multi-page documents"},
            },
        },
    },
    {
        "name": "render_layout_preview_png",
        "description": "Render real sciscribe handwriting + two-color pencil STEM diagrams (plots, tables, beam FBD/Fs/M, apparatus) into a crisp PNG so a vision-capable Agent can visually verify its own layout!",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "layout": {"type": "object"},
                "page_index": {"type": "integer", "default": 1},
                "pen_layer": {"type": "string", "description": "Optional pen_layer filter e.g. pen_1_black or pen_2_pencil"},
                "use_rectified_bg": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "list_styles_and_fonts",
        "description": "List available handwriting styles and confirm pluggable font-stack configuration.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_pen_profiles",
        "description": "List configured multi-pen profiles (pen_1_black, pen_2_pencil, etc.) with Z windows, speeds, and lead-wear budgets (read-only).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_paper_presets",
        "description": "List built-in paper templates (A4 lab report with locked teacher grading box, millimeter grid paper, loose-leaf with left binding holes, blank A4).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_stem_elements",
        "description": "List declarative single-line physics & mechanical-engineering elements supported by kind='stem_diagram' blocks.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "extract_template_from_photo",
        "description": "Rectify a real lab report sheet photo (ArUco 1:1 or automatic 4-corner paper warp), detect printed rules/tables, and generate a ready-to-edit .sciscribe.json paper template (read-only/offline).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_path": {"type": "string", "description": "Local path to JPG/PNG photo of a real lab report sheet"},
                "name": {"type": "string", "default": "scanned_lab_report"},
                "save_layout": {"type": "boolean", "default": True},
            },
            "required": ["image_path"],
        },
    },
    {
        "name": "import_pdf_to_layout",
        "description": "Import a digital PDF file into a multi-page .sciscribe.json layout aligned to a paper template and conservative machine ROI (read-only/offline; ZERO serial motion).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pdf_path": {"type": "string", "description": "Local path to PDF file"},
                "name": {"type": "string", "default": "pdf_imported_report"},
                "mode": {"type": "string", "enum": ["reflow", "preserve"], "default": "reflow"},
                "base_layout_name": {"type": "string", "description": "Optional saved paper template layout name to inherit paper rules/safe box"},
                "page_range": {"type": "string", "description": "Optional 1-indexed page range e.g. '1-3'"},
                "save_layout": {"type": "boolean", "default": True},
            },
            "required": ["pdf_path"],
        },
    },
    {
        "name": "compile_layout_dryrun",
        "description": "Offline safety-linted dry-run G-code compiler for one page & pen pass of a .sciscribe.json layout (writes batch.gcode + stats; ZERO serial/hardware motion).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "layout": {"type": "object"},
                "page_index": {"type": "integer", "default": 1},
                "pen_id": {"type": "string", "description": "Optional strict pen_id e.g. pen_1_black or pen_2_pencil"},
                "pen_layer": {"type": "string", "description": "Optional pen_layer filter"},
                "segment_index": {"type": "integer", "description": "Optional 1-indexed lead-budget segment"},
            },
        },
    },
]


class LayoutMcpHandler:
    def __init__(self, base_dir: Path):
        self.base_dir = base_dir
        self.store = ProfileStore(base_dir)
        self.runs_dir = base_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)

    def _env_for_dryrun(self):
        # Offline preview/dry-run uses configured machine bounds with verified=True for offline lint only
        return machine_profile_to_envelope(self.store.load_machine_profile(), is_mock=True)

    def _resolve_doc(self, args: dict[str, Any]) -> dict[str, Any]:
        if isinstance(args.get("layout"), dict):
            return args["layout"]
        if args.get("name"):
            return self.store.load_layout(str(args["name"]))
        raise ValueError("provide either 'name' or 'layout'")

    def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        env = self._env_for_dryrun()
        if name == "list_layouts":
            return {"ok": True, "layouts": self.store.list_layouts()}
        if name == "get_layout":
            doc = self.store.load_layout(str(args["name"]))
            pre = render_layout_vectors(doc, env)["precheck"]
            return {"ok": True, "layout": doc, "precheck": pre}
        if name == "save_layout":
            saved = self.store.save_layout(str(args["name"]), args["layout"])
            pre = render_layout_vectors(saved, env)["precheck"]
            return {"ok": True, "name": saved["name"], "precheck": pre}
        if name == "precheck_layout":
            doc = self._resolve_doc(args)
            res = render_layout_vectors(doc, env, page_index=int(args.get("page_index", 1)))
            return {"ok": res["ok"], "engine": res["engine"], "page_index": res["page_index"], "page_count": res["page_count"], "precheck": res["precheck"]}
        if name == "render_layout_preview_png":
            doc = self._resolve_doc(args)
            bg = None
            if args.get("use_rectified_bg"):
                rect_path = self.runs_dir / "latest_rectified.jpg"
                if rect_path.is_file():
                    import cv2
                    import numpy as np
                    bg = cv2.imdecode(np.frombuffer(rect_path.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
            out_png = self.runs_dir / f"mcp_preview_{uuid.uuid4().hex[:12]}.png"
            info = render_layout_preview_png(
                doc, env, out_png, bg_img_bgr=bg,
                page_index=int(args.get("page_index", 1)),
                pen_layer_filter=args.get("pen_layer"),
            )
            return {"ok": True, **info}
        if name == "list_styles_and_fonts":
            return {"ok": True, **list_available_styles_and_fonts()}
        if name == "list_pen_profiles":
            return {"ok": True, "pens": self.store.load_pen_profiles()}
        if name == "list_paper_presets":
            return {"ok": True, "paper_presets": list_paper_presets()}
        if name == "list_stem_elements":
            return {"ok": True, "elements": list_stem_elements()}
        if name == "extract_template_from_photo":
            import cv2
            import numpy as np
            from .camera import save_image

            ip = Path(str(args["image_path"]))
            if not ip.is_file():
                raise ValueError(f"image_path not found: {ip}")
            img = cv2.imdecode(np.frombuffer(ip.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
            if img is None:
                raise ValueError(f"failed to decode image: {ip}")
            vcfg = vision_config_from_profile(self.store.load_vision_profile())
            rect, rect_info = rectify_paper_image(img, vcfg, allow_quad_fallback=True)
            tname = str(args.get("name") or "scanned_lab_report")
            bg_path = self.runs_dir / f"template_{tname}_bg.jpg"
            save_image(bg_path, rect, quality=90)
            res = analyze_paper_and_build_template(
                rect, px_per_mm=vcfg.rectified_px_per_mm, env=env,
                calibration_overlay=self.store.load_calibration_overlay(),
                template_name=tname, bg_preview_url=f"/runs/{bg_path.name}",
            )
            if args.get("save_layout", True):
                res["layout"] = self.store.save_layout(tname, res["layout"])
            return {"ok": True, "name": res["layout"]["name"], "rect_info": rect_info, "analysis": res["analysis"], "bg_path": str(bg_path)}
        if name == "import_pdf_to_layout":
            pp = Path(str(args["pdf_path"]))
            if not pp.is_file():
                raise ValueError(f"pdf_path not found: {pp}")
            paper_obj = None
            if args.get("base_layout_name"):
                paper_obj = self.store.load_layout(str(args["base_layout_name"])).get("paper")
            tname = str(args.get("name") or pp.stem)
            res = import_pdf_to_layout(
                pp.read_bytes(), paper=paper_obj, env=env,
                calibration_overlay=self.store.load_calibration_overlay(),
                mode=str(args.get("mode") or "reflow"),
                page_range=args.get("page_range"),
                name=tname,
            )
            if args.get("save_layout", True):
                res["layout"] = self.store.save_layout(tname, res["layout"])
            return {
                "ok": True, "name": res["layout"]["name"], "engine": res["engine"],
                "output_pages": res["output_pages"], "extracted_chars": res["extracted_chars"],
                "detected_images": res["detected_images"], "safe_box_mm": res["safe_box_mm"],
            }
        if name == "compile_layout_dryrun":
            doc = self._resolve_doc(args)
            jid = f"mcp_dry_{uuid.uuid4().hex[:12]}"
            pen_prof = self.store.get_pen_profile(str(args["pen_id"])) if args.get("pen_id") else None
            batch = build_batch_from_spec(jid, {
                "job_type": "layout_document",
                "layout": doc,
                "page_index": int(args.get("page_index", 1)),
                "pen_layer": args.get("pen_layer"),
                "segment_index": args.get("segment_index"),
            }, env, pen_profile=pen_prof)
            out_dir = self.runs_dir / jid
            out_dir.mkdir(parents=True, exist_ok=True)
            gcode_path = out_dir / "batch.gcode"
            gcode_path.write_text("\n".join(batch.gcode_lines) + "\n", encoding="utf-8", newline="\n")
            return {
                "ok": True,
                "job_id": jid,
                "pen_id": pen_prof.pen_id if pen_prof else None,
                "payload_hash": batch.payload_hash,
                "gcode_file": str(gcode_path),
                "stats": batch.stats,
                "note": "Offline dry-run only; ZERO serial transmission. Open SciScribeWorkbench.exe or armed CLI to run.",
            }
        raise ValueError(f"unknown tool: {name}")

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any] | None:
        rid = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}

        if method == "notifications/initialized":
            return None
        if method == "ping":
            return {"jsonrpc": "2.0", "id": rid, "result": {}}
        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "sciscribe-workbench-layout-mcp", "version": "0.6.0"},
                },
            }
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}}
        if method == "tools/call":
            tname = str(params.get("name", ""))
            targs = params.get("arguments") or {}
            try:
                res = self.call_tool(tname, targs)
                return {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}],
                        "isError": False,
                    },
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)}],
                        "isError": True,
                    },
                }
        return {
            "jsonrpc": "2.0",
            "id": rid,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def main() -> int:
    base_dir = Path(__file__).resolve().parent.parent
    handler = LayoutMcpHandler(base_dir)
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception as exc:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue
        resp = handler.handle_request(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
