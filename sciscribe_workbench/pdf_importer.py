"""PDF-to-Layout Multi-Page Importer for sciscribe-workbench (v0.6).

Converts any digital/text PDF (lab report draft, homework solution, lecture notes) directly into
a multi-page `.sciscribe.json` document snapped to the active paper template & conservative ROI:
- Mode 'reflow'   (Recommended): Extracts clean paragraphs/headings & figure slots, automatically
  wraps and paginates onto the real paper's horizontal rules inside safe bounds!
- Mode 'preserve' : Maps each PDF page's text blocks and embedded image rectangles proportionally
  into the current paper's safe writable rectangle (text -> write, images -> skip/guide_marks).

Uses `pymupdf` (fitz) when available, with automatic fallback to `pypdf`.
"""
from __future__ import annotations

import copy
import re
import time
from typing import Any

from .profiles import PAPER_PRESETS
from .safety import MachineEnvelope, SafetyError


def _clean_text(raw: str) -> str:
    txt = raw.replace("\r\n", "\n").replace("\r", "\n")
    lines = [ln.strip() for ln in txt.split("\n")]
    out_paras: list[str] = []
    buf: list[str] = []
    for ln in lines:
        if not ln:
            if buf:
                out_paras.append("".join(buf))
                buf = []
            continue
        is_list_start = bool(re.match(r"^(?:[一二三四五六七八九十]+[、.]|\d+[.、)）]|[（(]\d+[)）]|[-•*])\s*", ln))
        if is_list_start and buf:
            out_paras.append("".join(buf))
            buf = [ln]
        else:
            if buf and buf[-1] and buf[-1][-1].isascii() and ln[0].isascii():
                buf.append(" " + ln)
            else:
                buf.append(ln)
    if buf:
        out_paras.append("".join(buf))
    return "\n".join(out_paras).strip()


def _parse_page_range(page_range: str | None, total_pages: int, max_pages: int) -> list[int]:
    if not page_range or not str(page_range).strip():
        return list(range(min(total_pages, max_pages)))
    chosen: list[int] = []
    for part in str(page_range).split(","):
        s = part.strip()
        if not s:
            continue
        if "-" in s:
            a_s, b_s = s.split("-", 1)
            a, b = int(a_s.strip()), int(b_s.strip())
            if a < 1 or b < a:
                raise SafetyError(f"invalid page range {s!r}")
            for p in range(a, min(b, total_pages) + 1):
                chosen.append(p - 1)
        else:
            p = int(s)
            if 1 <= p <= total_pages:
                chosen.append(p - 1)
    dedup = sorted(set(chosen))[:max_pages]
    if not dedup:
        raise SafetyError(f"page_range {page_range!r} matched 0 pages (PDF has {total_pages} pages)")
    return dedup


def extract_pdf_structure(
    pdf_bytes: bytes,
    *,
    max_pages: int = 12,
    page_range: str | None = None,
) -> dict[str, Any]:
    if not pdf_bytes or len(pdf_bytes) < 8:
        raise SafetyError("empty or invalid PDF payload")

    try:
        import pymupdf  # type: ignore

        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
        try:
            total = len(doc)
            indices = _parse_page_range(page_range, total, max_pages)
            pages_out: list[dict[str, Any]] = []
            for pno in indices:
                pg = doc[pno]
                pw, ph = float(pg.rect.width), float(pg.rect.height)
                pdict = pg.get_text("dict")
                tblocks: list[dict[str, Any]] = []
                for blk in pdict.get("blocks") or []:
                    btype = blk.get("type", 0)
                    bbox = blk.get("bbox") or [0, 0, pw, ph]
                    if btype == 0:
                        line_texts: list[str] = []
                        sizes: list[float] = []
                        for ln in blk.get("lines") or []:
                            spans = ln.get("spans") or []
                            txt = "".join(str(sp.get("text") or "") for sp in spans).strip()
                            if txt:
                                line_texts.append(txt)
                            for sp in spans:
                                sz = float(sp.get("size") or 0.0)
                                if sz > 0:
                                    sizes.append(sz)
                        cleaned = _clean_text("\n".join(line_texts))
                        if cleaned:
                            tblocks.append({
                                "bbox_norm": [
                                    round(float(bbox[0]) / max(pw, 1.0), 4),
                                    round(float(bbox[1]) / max(ph, 1.0), 4),
                                    round(float(bbox[2]) / max(pw, 1.0), 4),
                                    round(float(bbox[3]) / max(ph, 1.0), 4),
                                ],
                                "text": cleaned,
                                "font_pt": round(sum(sizes) / len(sizes), 1) if sizes else 11.0,
                            })
                img_boxes: list[list[float]] = []
                for img_info in pg.get_images(full=True):
                    xref = img_info[0]
                    for r in pg.get_image_rects(xref):
                        w_frac = float(r.width) / max(pw, 1.0)
                        h_frac = float(r.height) / max(ph, 1.0)
                        if w_frac < 0.06 or h_frac < 0.04:
                            continue
                        nb = [
                            round(max(0.0, float(r.x0) / max(pw, 1.0)), 4),
                            round(max(0.0, float(r.y0) / max(ph, 1.0)), 4),
                            round(min(1.0, float(r.x1) / max(pw, 1.0)), 4),
                            round(min(1.0, float(r.y1) / max(ph, 1.0)), 4),
                        ]
                        img_boxes.append(nb)
                tblocks.sort(key=lambda b: (b["bbox_norm"][1], b["bbox_norm"][0]))
                pages_out.append({
                    "pdf_page": pno + 1,
                    "width_pt": round(pw, 1),
                    "height_pt": round(ph, 1),
                    "text_blocks": tblocks,
                    "image_boxes": img_boxes,
                })
            return {"engine": "pymupdf", "total_pdf_pages": total, "pages": pages_out}
        finally:
            doc.close()
    except ImportError:
        pass

    try:
        import io
        from pypdf import PdfReader  # type: ignore

        reader = PdfReader(io.BytesIO(pdf_bytes))
        total = len(reader.pages)
        indices = _parse_page_range(page_range, total, max_pages)
        pages_out = []
        for pno in indices:
            raw_t = reader.pages[pno].extract_text() or ""
            cleaned = _clean_text(raw_t)
            tblocks = [{"bbox_norm": [0.1, 0.1, 0.9, 0.9], "text": cleaned, "font_pt": 11.0}] if cleaned else []
            pages_out.append({
                "pdf_page": pno + 1, "width_pt": 595.0, "height_pt": 842.0,
                "text_blocks": tblocks, "image_boxes": [],
            })
        return {"engine": "pypdf", "total_pdf_pages": total, "pages": pages_out}
    except Exception as exc:
        raise SafetyError(f"PDF parsing failed (install pymupdf or pypdf): {exc}") from exc


def _resolve_safe_box(
    paper: dict[str, Any],
    env: MachineEnvelope | None,
    calibration_overlay: dict[str, Any] | None,
) -> tuple[float, float, float, float]:
    if env is not None:
        x0 = max(env.left_channel_x_max_mm + 2.0, float(paper.get("margin_left_mm", 20.0)))
        y0 = max(env.clip_y_page_min_mm + 4.0, float(paper.get("margin_top_mm", 42.0)))
        x1 = min(env.y_max_mm - 3.0, 210.0 - float(paper.get("margin_right_mm", 25.0)))
        y1 = min(-env.x_min_mm - 8.0, 297.0 - float(paper.get("margin_bottom_mm", 30.0)))
    else:
        x0, y0, x1, y1 = 20.0, 42.0, 175.0, 245.0

    if isinstance(paper.get("safe_box_mm"), list) and len(paper["safe_box_mm"]) == 4:
        sx0, sy0, sx1, sy1 = [float(v) for v in paper["safe_box_mm"]]
        x0, y0, x1, y1 = max(x0, sx0), max(y0, sy0), min(x1, sx1), min(y1, sy1)
    elif calibration_overlay and isinstance(calibration_overlay.get("initial_ink_roi_page"), list):
        rx0, ry0, rx1, ry1 = [float(v) for v in calibration_overlay["initial_ink_roi_page"]]
        x0, y0, x1, y1 = max(x0, rx0 + 1.0), max(y0, ry0 + 2.0), min(x1, rx1 - 1.0), min(y1, ry1 - 2.0)

    hole_x = float(paper.get("hole_keepout_x_max_mm") or 0.0)
    if hole_x > 0:
        x0 = max(x0, hole_x + 2.0)

    for lz in paper.get("locked_zones") or []:
        lr = lz.get("rect_mm") if isinstance(lz, dict) else None
        if isinstance(lr, (list, tuple)) and len(lr) == 4 and float(lr[1]) > 190.0:
            y1 = min(y1, float(lr[1]) - 3.0)

    if x1 - x0 < 30.0 or y1 - y0 < 30.0:
        raise SafetyError(f"paper safe writable box too small: [{x0:.1f},{y0:.1f},{x1:.1f},{y1:.1f}]")
    return (round(x0, 1), round(y0, 1), round(x1, 1), round(y1, 1))


def _estimate_wrapped_lines(text: str, box_w_mm: float, em_mm: float) -> int:
    usable_w = max(12.0, box_w_mm - 3.0)
    total = 0
    for para in text.split("\n"):
        if not para.strip():
            total += 1
            continue
        w_acc = 0.0
        lines = 1
        for ch in para:
            cw = em_mm * (0.58 if ord(ch) < 128 else 1.08)
            if w_acc + cw > usable_w and w_acc > 0:
                lines += 1
                w_acc = cw
            else:
                w_acc += cw
        total += lines
    return max(1, total)


def import_pdf_to_layout(
    pdf_bytes: bytes,
    *,
    paper: dict[str, Any] | None = None,
    env: MachineEnvelope | None = None,
    calibration_overlay: dict[str, Any] | None = None,
    mode: str = "reflow",
    pen_layer: str = "pen_1_black",
    font_size_mm: float | None = None,
    line_pitch_mm: float | None = None,
    style_preset: str = "highschool_normal",
    max_pages: int = 12,
    page_range: str | None = None,
    name: str = "pdf_imported_report",
    include_figure_boxes: bool = True,
) -> dict[str, Any]:
    mode_l = str(mode or "reflow").strip().lower()
    if mode_l not in ("reflow", "preserve"):
        raise SafetyError(f"mode must be 'reflow' or 'preserve', got {mode!r}")

    eff_paper = copy.deepcopy(paper) if isinstance(paper, dict) else copy.deepcopy(PAPER_PRESETS["lab_report_a4"])
    safe_x0, safe_y0, safe_x1, safe_y1 = _resolve_safe_box(eff_paper, env, calibration_overlay)
    safe_w = safe_x1 - safe_x0
    safe_h = safe_y1 - safe_y0

    pitch = float(line_pitch_mm or eff_paper.get("rule_pitch_mm") or 8.0)
    pitch = max(5.5, min(14.0, pitch))
    em = float(font_size_mm or round(max(4.0, min(5.6, pitch * 0.65)), 1))
    em = max(3.2, min(7.0, em))

    extracted = extract_pdf_structure(pdf_bytes, max_pages=max_pages, page_range=page_range)
    pdf_pages = extracted["pages"]
    warnings: list[str] = []
    total_chars = 0
    total_images = sum(len(p["image_boxes"]) for p in pdf_pages)
    out_pages: list[dict[str, Any]] = []

    if mode_l == "reflow":
        items: list[dict[str, Any]] = []
        for pg in pdf_pages:
            med_pt = sorted([b["font_pt"] for b in pg["text_blocks"]])[len(pg["text_blocks"]) // 2] if pg["text_blocks"] else 11.0
            for tb in pg["text_blocks"]:
                for para in tb["text"].split("\n"):
                    p_str = para.strip()
                    if not p_str:
                        continue
                    is_heading = (tb["font_pt"] >= med_pt + 2.0 and len(p_str) <= 36)
                    items.append({"type": "text", "text": p_str, "heading": is_heading})
                    total_chars += len(p_str.replace(" ", ""))
            if include_figure_boxes:
                for idx_im, ib in enumerate(pg["image_boxes"]):
                    fig_h = round(max(26.0, min(68.0, (ib[3] - ib[1]) * safe_h * 0.85)), 1)
                    fig_w = round(max(45.0, min(safe_w, (ib[2] - ib[0]) * safe_w * 1.1)), 1)
                    items.append({
                        "type": "figure",
                        "label": f"PDF 第{pg['pdf_page']}页 插图 #{idx_im + 1}（留白手绘）",
                        "w_mm": fig_w, "h_mm": fig_h,
                    })

        if not items:
            warnings.append("PDF 未提取到可选中文本（可能是纯扫描图片型 PDF，请先 OCR 或用留白框手绘）。")
            items.append({"type": "text", "text": "（未从 PDF 提取到文本，请手动输入或使用 OCR 后重试）", "heading": False})

        rule_ys = [y for y in (eff_paper.get("detected_rule_ys_mm") or []) if safe_y0 + 1.5 <= y <= safe_y1 - 2.0]
        first_y = round(max(safe_y0, (rule_ys[0] - em - 0.8) if rule_ys else safe_y0), 1)
        cur_blocks: list[dict[str, Any]] = []
        cur_y = first_y
        blk_seq = 0

        def _flush_page() -> None:
            nonlocal cur_blocks, cur_y
            if cur_blocks:
                pnum = len(out_pages) + 1
                out_pages.append({"page_index": pnum, "title": f"第 {pnum} 页（PDF 智能重排）", "blocks": cur_blocks})
            cur_blocks = []
            cur_y = first_y

        def _flush_text_buf(buf_lines: list[str], y_start: float, h_mm: float, is_head: bool) -> None:
            nonlocal blk_seq
            if not buf_lines:
                return
            blk_seq += 1
            cur_blocks.append({
                "id": f"pdf_txt_{blk_seq}",
                "kind": "text",
                "label": f"标题 #{blk_seq}" if is_head else f"正文块 #{blk_seq}",
                "x_mm": safe_x0,
                "y_mm": round(y_start, 1),
                "w_mm": round(safe_w, 1),
                "h_mm": round(min(h_mm, safe_y1 - y_start), 1),
                "font_size_mm": round(min(em + 0.6, 6.2), 1) if is_head else em,
                "line_pitch_mm": pitch,
                "char_spacing_mm": 0.0,
                "style_preset": "neat_exam" if is_head else style_preset,
                "plot_mode": "write",
                "pen_layer": pen_layer,
                "z_mm": None,
                "content": "\n".join(buf_lines),
            })

        text_buf: list[str] = []
        buf_y0 = cur_y
        buf_h = 0.0
        for item in items:
            if item["type"] == "figure":
                if text_buf:
                    _flush_text_buf(text_buf, buf_y0, buf_h + 2.0, False)
                    text_buf = []
                    cur_y = buf_y0 + buf_h + 3.0
                    buf_h = 0.0
                fh = float(item["h_mm"])
                if cur_y + fh > safe_y1:
                    _flush_page()
                blk_seq += 1
                cur_blocks.append({
                    "id": f"pdf_fig_{blk_seq}",
                    "kind": "figure_keepout",
                    "label": item["label"],
                    "x_mm": round(safe_x0 + (safe_w - float(item["w_mm"])) * 0.5, 1),
                    "y_mm": round(cur_y, 1),
                    "w_mm": round(float(item["w_mm"]), 1),
                    "h_mm": round(min(fh, safe_y1 - cur_y), 1),
                    "font_size_mm": 4.4,
                    "line_pitch_mm": pitch,
                    "style_preset": "neat_exam",
                    "plot_mode": "skip",
                    "pen_layer": "pencil_manual",
                    "z_mm": None,
                    "content": item["label"],
                })
                cur_y += fh + 3.0
                buf_y0 = cur_y
                continue

            p_text = item["text"]
            n_lines = _estimate_wrapped_lines(p_text, safe_w, em)
            need_h = n_lines * pitch
            if item["heading"]:
                if text_buf:
                    _flush_text_buf(text_buf, buf_y0, buf_h + 1.5, False)
                    text_buf = []
                    cur_y = buf_y0 + buf_h + 2.5
                    buf_h = 0.0
                if cur_y + need_h + pitch > safe_y1:
                    _flush_page()
                _flush_text_buf([p_text], cur_y, need_h + 2.0, True)
                cur_y += need_h + 2.5
                buf_y0 = cur_y
                continue

            if not text_buf:
                buf_y0 = cur_y
                buf_h = 0.0

            if buf_y0 + buf_h + need_h > safe_y1 - 1.0:
                if text_buf:
                    _flush_text_buf(text_buf, buf_y0, buf_h + 1.5, False)
                    text_buf = []
                    buf_h = 0.0
                    _flush_page()
                    buf_y0 = cur_y
                if buf_y0 + need_h > safe_y1 - 1.0:
                    max_lines_pg = max(3, int((safe_y1 - buf_y0 - 2.0) / pitch))
                    approx_chars_pg = max(40, int(max_lines_pg * (safe_w / max(em, 1.0)) * 0.78))
                    pos = 0
                    while pos < len(p_text):
                        chunk = p_text[pos:pos + approx_chars_pg]
                        ch_h = _estimate_wrapped_lines(chunk, safe_w, em) * pitch
                        _flush_text_buf([chunk], buf_y0, min(ch_h + 2.0, safe_y1 - buf_y0), False)
                        pos += approx_chars_pg
                        if pos < len(p_text):
                            _flush_page()
                            buf_y0 = cur_y
                        else:
                            cur_y = min(safe_y1, buf_y0 + ch_h + 2.0)
                            buf_y0 = cur_y
                    continue

            text_buf.append(p_text)
            buf_h += need_h

        if text_buf:
            _flush_text_buf(text_buf, buf_y0, buf_h + 2.0, False)
        _flush_page()

    else:
        blk_seq = 0
        for pg in pdf_pages:
            pblocks: list[dict[str, Any]] = []
            all_boxes = [b["bbox_norm"] for b in pg["text_blocks"]] + list(pg["image_boxes"])
            if all_boxes:
                u0 = min(b[0] for b in all_boxes)
                v0 = min(b[1] for b in all_boxes)
                u1 = max(b[2] for b in all_boxes)
                v1 = max(b[3] for b in all_boxes)
            else:
                u0, v0, u1, v1 = 0.08, 0.08, 0.92, 0.92
            du = max(u1 - u0, 0.25)
            dv = max(v1 - v0, 0.25)

            for tb in pg["text_blocks"]:
                blk_seq += 1
                nb = tb["bbox_norm"]
                bx0 = safe_x0 + (nb[0] - u0) / du * safe_w
                by0 = safe_y0 + (nb[1] - v0) / dv * safe_h
                bw = max(18.0, (nb[2] - nb[0]) / du * safe_w)
                bh = max(pitch + 2.0, (nb[3] - nb[1]) / dv * safe_h)
                bw = min(bw, safe_x1 - bx0)
                bh = min(bh, safe_y1 - by0)
                if bw < 14.0 or bh < 8.0:
                    continue
                total_chars += len(tb["text"].replace(" ", "").replace("\n", ""))
                pblocks.append({
                    "id": f"pdf_p{pg['pdf_page']}_t{blk_seq}",
                    "kind": "text",
                    "label": f"P{pg['pdf_page']} 文本 #{blk_seq}",
                    "x_mm": round(bx0, 1),
                    "y_mm": round(by0, 1),
                    "w_mm": round(bw, 1),
                    "h_mm": round(bh, 1),
                    "font_size_mm": em,
                    "line_pitch_mm": pitch,
                    "char_spacing_mm": 0.0,
                    "style_preset": style_preset,
                    "plot_mode": "write",
                    "pen_layer": pen_layer,
                    "z_mm": None,
                    "content": tb["text"],
                })
            if include_figure_boxes:
                for idx_im, ib in enumerate(pg["image_boxes"]):
                    blk_seq += 1
                    bx0 = safe_x0 + (ib[0] - u0) / du * safe_w
                    by0 = safe_y0 + (ib[1] - v0) / dv * safe_h
                    bw = min(max(18.0, (ib[2] - ib[0]) / du * safe_w), safe_x1 - bx0)
                    bh = min(max(14.0, (ib[3] - ib[1]) / dv * safe_h), safe_y1 - by0)
                    if bw < 12.0 or bh < 10.0:
                        continue
                    pblocks.append({
                        "id": f"pdf_p{pg['pdf_page']}_fig{idx_im + 1}",
                        "kind": "figure_keepout",
                        "label": f"P{pg['pdf_page']} 原图留白 #{idx_im + 1}",
                        "x_mm": round(bx0, 1),
                        "y_mm": round(by0, 1),
                        "w_mm": round(bw, 1),
                        "h_mm": round(bh, 1),
                        "font_size_mm": 4.2,
                        "line_pitch_mm": pitch,
                        "style_preset": "neat_exam",
                        "plot_mode": "skip",
                        "pen_layer": "pencil_manual",
                        "z_mm": None,
                        "content": f"PDF 第 {pg['pdf_page']} 页插图区域（留白手绘）",
                    })
            out_pages.append({
                "page_index": len(out_pages) + 1,
                "title": f"第 {len(out_pages) + 1} 页（原 PDF 第 {pg['pdf_page']} 页版面）",
                "blocks": pblocks,
            })

    if not out_pages:
        out_pages.append({"page_index": 1, "title": "第 1 页", "blocks": []})

    layout = {
        "schema_version": "sciscribe-layout-v2",
        "name": name,
        "title": f"PDF 导入排版 ({name}, {len(out_pages)} 页)",
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "paper": eff_paper,
        "defaults": {
            "font_size_mm": em,
            "line_pitch_mm": pitch,
            "char_spacing_mm": 0.0,
            "style_preset": style_preset,
            "seed": 42,
            "z_mm": None,
            "feed_mm_min": None,
            "external_fonts": [],
        },
        "pages": out_pages,
    }

    return {
        "ok": True,
        "engine": extracted["engine"],
        "mode": mode_l,
        "pdf_pages_total": extracted["total_pdf_pages"],
        "pdf_pages_imported": len(pdf_pages),
        "output_pages": len(out_pages),
        "extracted_chars": total_chars,
        "detected_images": total_images,
        "safe_box_mm": [safe_x0, safe_y0, safe_x1, safe_y1],
        "warnings": warnings,
        "layout": layout,
    }
