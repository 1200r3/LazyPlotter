(() => {
  const TOKEN = window.__WORKBENCH_TOKEN__ || "";
  let currentLayout = null;
  let currentPageIndex = 1;
  let selectedBlockId = null;
  let activeJobId = null;
  let activeJobHash = null;
  let activeArmToken = null;
  let penProfiles = {};
  let paperPresets = {};
  let calibrationOverlay = null;
  let activeEnvelope = {
    x_min_mm: -270, x_max_mm: 0, y_min_mm: 0, y_max_mm: 190,
    clip_y_page_min_mm: 35, left_channel_x_max_mm: 15, z_max_mm: 8.5,
  };
  let latestCameraUrl = "";
  let latestRectifiedUrl = "";
  let bedMarkers = {};
  let dragState = null;
  let drawTool = "select"; // "select" | "draw-write" | "draw-plot" | "draw-lock"
  let drawPreviewRect = null;
  let lastAlignResult = null;
  let vectorCache = {}; // block_id -> { path_d, originX, originY, stroke_count, plot_stats, mechanics_summary }
  let vectorTimer = null;
  let recommendedZVal = null;

  function ensurePagesArray() {
    if (!currentLayout) return [];
    if (!Array.isArray(currentLayout.pages) || !currentLayout.pages.length) {
      currentLayout.pages = [{
        page_index: 1,
        title: currentLayout.title || "第 1 页",
        bg_preview_url: currentLayout.paper?.template_bg_url || "",
        bg_opacity: 0.55,
        anchor_frame_mm: null,
        locked_zones: [],
        se2: currentLayout.se2 || null,
        blocks: currentLayout.blocks || [],
      }];
      delete currentLayout.blocks;
      currentLayout.schema_version = "sciscribe-layout-v2";
    }
    return currentLayout.pages;
  }

  function getActivePageObj() {
    if (!currentLayout) return null;
    const pages = ensurePagesArray();
    const idx = Math.max(1, Math.min(pages.length, currentPageIndex)) - 1;
    return pages[idx] || null;
  }

  function getPageCount() {
    if (!currentLayout) return 1;
    return Array.isArray(currentLayout.pages) && currentLayout.pages.length > 0 ? currentLayout.pages.length : 1;
  }

  function getActiveBlocks() {
    if (!currentLayout) return [];
    if (Array.isArray(currentLayout.pages) && currentLayout.pages.length > 0) {
      const idx = Math.max(1, Math.min(currentLayout.pages.length, currentPageIndex)) - 1;
      currentLayout.pages[idx].blocks = currentLayout.pages[idx].blocks || [];
      return currentLayout.pages[idx].blocks;
    }
    currentLayout.blocks = currentLayout.blocks || [];
    return currentLayout.blocks;
  }

  function setActiveBlocks(arr) {
    if (!currentLayout) return;
    if (Array.isArray(currentLayout.pages) && currentLayout.pages.length > 0) {
      const idx = Math.max(1, Math.min(currentLayout.pages.length, currentPageIndex)) - 1;
      currentLayout.pages[idx].blocks = arr;
    } else {
      currentLayout.blocks = arr;
    }
  }

  function updatePageControls() {
    const cnt = getPageCount();
    currentPageIndex = Math.max(1, Math.min(cnt, currentPageIndex));
    if ($("pageIndicator")) $("pageIndicator").textContent = `第 ${currentPageIndex} / ${cnt} 页`;
    if ($("btnPrevPage")) $("btnPrevPage").disabled = currentPageIndex <= 1;
    if ($("btnNextPage")) $("btnNextPage").disabled = currentPageIndex >= cnt;
  }

  // 40-step Undo / Redo history stack for effortless human editing!
  const undoStack = [];
  const redoStack = [];
  const MAX_HISTORY = 40;

  const $ = (id) => document.getElementById(id);

  function toast(msg, isErr = false) {
    const el = $("toast");
    el.textContent = msg;
    el.className = "toast show" + (isErr ? " err" : "");
    clearTimeout(el._timer);
    el._timer = setTimeout(() => el.classList.remove("show"), 3200);
  }

  function logJson(obj) {
    $("logBox").textContent = JSON.stringify(obj, null, 2);
  }

  async function api(method, path, body = null) {
    const opts = { method, headers: { "X-Workbench-Token": TOKEN } };
    if (body !== null) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const resp = await fetch(path, opts);
    const data = await resp.json();
    if (!resp.ok || data.ok === false) {
      throw new Error(data.error || `HTTP ${resp.status}`);
    }
    return data;
  }

  // ==================== HISTORY (UNDO / REDO) ====================
  function updateHistoryButtons() {
    $("btnUndo").disabled = undoStack.length === 0;
    $("btnRedo").disabled = redoStack.length === 0;
  }

  function pushHistory() {
    if (!currentLayout) return;
    undoStack.push(JSON.stringify({ layout: currentLayout, sel: selectedBlockId }));
    if (undoStack.length > MAX_HISTORY) undoStack.shift();
    redoStack.length = 0;
    updateHistoryButtons();
  }

  function doUndo() {
    if (!undoStack.length || !currentLayout) return;
    redoStack.push(JSON.stringify({ layout: currentLayout, sel: selectedBlockId }));
    const prev = JSON.parse(undoStack.pop());
    currentLayout = prev.layout;
    selectedBlockId = prev.sel;
    updateHistoryButtons();
    renderEditor();
    runLayoutPrecheck();
    toast("已撤销");
  }

  function doRedo() {
    if (!redoStack.length || !currentLayout) return;
    undoStack.push(JSON.stringify({ layout: currentLayout, sel: selectedBlockId }));
    const nxt = JSON.parse(redoStack.pop());
    currentLayout = nxt.layout;
    selectedBlockId = nxt.sel;
    updateHistoryButtons();
    renderEditor();
    runLayoutPrecheck();
    toast("已重做");
  }

  $("btnUndo").addEventListener("click", doUndo);
  $("btnRedo").addEventListener("click", doRedo);

  // ==================== TABS ====================
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".view").forEach((v) => v.classList.remove("active"));
      btn.classList.add("active");
      $("tab-" + btn.dataset.tab).classList.add("active");
    });
  });

  // ==================== STATUS & TOP BAR ====================
  async function refreshStatus() {
    try {
      const data = await api("GET", "/status");
      const m = data.machine;
      const modePill = $("modePill");
      modePill.textContent = m.is_mock ? "MOCK 安全仿真" : `REAL 真机 (${m.transport})`;
      modePill.className = "pill " + (m.is_mock ? "mock" : "real");

      const sp = $("statePill");
      sp.textContent = m.state + (m.estop_reason ? ` · ${m.estop_reason}` : "");
      sp.className = "pill " + m.state.toLowerCase();

      if ($("penPill")) {
        const pid = m.active_pen_id || "pen_1_black";
        const sw = m.pen_swap_state || "READY";
        $("penPill").textContent = `Pen: ${pid}${sw !== "READY" ? " (换笔中)" : ""}`;
      }
      if ($("penSwapStatusText")) {
        $("penSwapStatusText").textContent = `当前笔档：${m.active_pen_id || "pen_1_black"} · 状态：${m.pen_swap_state || "READY"} · Epoch #${m.verification_epoch ?? 0}`;
      }

      $("camPill").textContent = `Camera: ${data.camera.source_type}`;
      if (data.last_capture && data.last_capture.preview_url) {
        latestCameraUrl = data.last_capture.preview_url;
      }

      const tbody = $("recentJobsBody");
      tbody.innerHTML = "";
      (data.recent_jobs || []).forEach((j) => {
        const tr = document.createElement("tr");
        tr.innerHTML = `
          <td style="font-family:monospace;">${j.job_id}</td>
          <td>${j.job_type}</td>
          <td>${j.motion_status || j.status}</td>
          <td>${j.vision_status || "-"}</td>
          <td>${j.connected || "-"}</td>`;
        tr.style.cursor = "pointer";
        tr.addEventListener("click", () => inspectJob(j.job_id));
        tbody.appendChild(tr);
      });
    } catch (e) { console.error(e); }
  }

  async function inspectJob(jobId) {
    try {
      const res = await api("GET", `/jobs/${jobId}`);
      logJson(res.job);
      renderVisionResult(res.job);
    } catch (e) { toast(e.message, true); }
  }

  $("btnProbe").addEventListener("click", async () => {
    try {
      const res = await api("POST", "/probe", {});
      logJson(res);
      toast(`探测返回: ${res.probe || "(空)"}`);
      refreshStatus();
    } catch (e) { toast(e.message, true); }
  });

  $("btnEstop").addEventListener("click", async () => {
    try {
      const res = await api("POST", "/estop", { reason: "UI 操作员点击急停" });
      logJson(res);
      toast("已发送暂停指令 '!' 并锁存 ESTOP！请先确认机械已静止。", true);
      refreshStatus();
    } catch (e) { toast(e.message, true); }
  });

  $("btnResetEstop").addEventListener("click", async () => {
    try {
      const res = await api("POST", "/reset-estop", {});
      logJson(res);
      toast("ESTOP 已复位为 IDLE");
      refreshStatus();
    } catch (e) { toast(e.message, true); }
  });

  // ==================== HUMAN-NATIVE LAYOUT EDITOR ====================
  async function loadLayoutList(selectName = null) {
    const res = await api("GET", "/layouts");
    const sel = $("layoutSelect");
    sel.innerHTML = "";
    (res.layouts || []).forEach((item) => {
      const opt = document.createElement("option");
      opt.value = item.name;
      opt.textContent = `${item.name} (${item.blocks} 块)`;
      sel.appendChild(opt);
    });
    const target = selectName || (res.layouts[0] && res.layouts[0].name);
    if (target) {
      sel.value = target;
      await loadLayout(target);
    }
  }

  async function loadLayout(name) {
    const res = await api("GET", `/layouts/${encodeURIComponent(name)}`);
    currentLayout = res.layout;
    currentPageIndex = 1;
    undoStack.length = 0;
    redoStack.length = 0;
    updateHistoryButtons();
    syncInputsFromLayout(name);
    const blks = getActiveBlocks();
    selectedBlockId = blks[0] ? blks[0].id : null;
    updatePageControls();
    renderEditor();
    await runLayoutPrecheck(true);
  }

  function syncInputsFromLayout(fallbackName = "untitled") {
    $("layoutName").value = currentLayout.name || fallbackName;
    $("layoutTitle").value = currentLayout.title || "";
    const def = currentLayout.defaults || {};
    $("defFontSize").value = def.font_size_mm ?? 5.6;
    $("defLinePitch").value = def.line_pitch_mm ?? 8.0;
    $("defZ").value = def.z_mm === null || def.z_mm === undefined ? "" : def.z_mm;
    $("defZ").placeholder = `继承机台默认 (${activeEnvelope.default_z_mm ?? 2.5} mm)`;
    const pap = currentLayout.paper || {};
    $("paperRulePitch").value = pap.rule_pitch_mm ?? 8.0;
    $("chkShowRules").checked = pap.show_rules !== false;
    if (pap.template_bg_url) {
      latestRectifiedUrl = pap.template_bg_url;
      if ($("chkShowCameraBg")) $("chkShowCameraBg").checked = true;
    }
    if ($("paperPresetSelect") && pap.preset) {
      if (![...$("paperPresetSelect").options].some((o) => o.value === pap.preset)) {
        const opt = document.createElement("option");
        opt.value = pap.preset;
        opt.textContent = pap.label || pap.preset;
        $("paperPresetSelect").appendChild(opt);
      }
      $("paperPresetSelect").value = pap.preset;
    }
  }

  function getSelectedBlock() {
    if (!currentLayout || !selectedBlockId) return null;
    return getActiveBlocks().find((b) => b.id === selectedBlockId) || null;
  }

  function renderBlockList() {
    const list = $("blockList");
    list.innerHTML = "";
    const blocks = getActiveBlocks();
    $("blockCount").textContent = String(blocks.length);
    const modeLabel = { write: "写字", skip: "留白", guide_marks: "定位", pen_layer: "换笔" };
    const kindIcon = { data_plot: "📈", data_table: "📊", beam_diagram: "📐", stem_diagram: "🔬" };
    blocks.forEach((b) => {
      const div = document.createElement("div");
      div.className = "block-item" + (b.id === selectedBlockId ? " selected" : "");
      const ico = kindIcon[b.kind] || ((b.pen_layer || "").includes("pencil") ? "✏️" : "🖋️");
      div.innerHTML = `
        <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:150px;">${ico} ${b.label || b.id}</span>
        <span class="mode-tag mode-${b.plot_mode || "write"}">${modeLabel[b.plot_mode] || b.plot_mode}</span>`;
      div.addEventListener("click", () => {
        selectedBlockId = b.id;
        renderEditor();
      });
      list.appendChild(div);
    });
  }

  function _stemFieldKey(kind) {
    return { data_plot: "plot", data_table: "table", beam_diagram: "beam", stem_diagram: "diagram" }[kind] || null;
  }

  function renderInspector() {
    const blk = getSelectedBlock();
    if (!blk) {
      $("noSelectionHint").style.display = "block";
      $("inspectorForm").style.display = "none";
      return;
    }
    $("noSelectionHint").style.display = "none";
    $("inspectorForm").style.display = "flex";
    $("blkLabel").value = blk.label || "";
    const pm = blk.plot_mode || "write";
    $("blkPlotMode").value = pm;
    document.querySelectorAll("#modeSegGroup .seg-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.mode === pm);
    });
    const penSel = $("blkPenLayer");
    const penVal = blk.pen_layer || "pen_1_black";
    if (![...penSel.options].some((o) => o.value === penVal)) {
      const opt = document.createElement("option");
      opt.value = penVal;
      opt.textContent = penVal;
      penSel.appendChild(opt);
    }
    penSel.value = penVal;
    $("blkX").value = Number(blk.x_mm).toFixed(1);
    $("blkY").value = Number(blk.y_mm).toFixed(1);
    $("blkW").value = Number(blk.w_mm).toFixed(1);
    $("blkH").value = Number(blk.h_mm).toFixed(1);
    $("blkFont").value = blk.font_size_mm ?? (currentLayout.defaults?.font_size_mm || 5.6);
    $("blkPitch").value = blk.line_pitch_mm ?? (currentLayout.defaults?.line_pitch_mm || 8.0);
    $("blkSpacing").value = blk.char_spacing_mm ?? 0.0;
    const indentMm = Math.max(0, Number(blk.first_line_indent_mm || 0));
    if ($("blkFirstIndent")) $("blkFirstIndent").value = String(Math.round(indentMm));
    if ($("blkFirstIndentVal")) $("blkFirstIndentVal").textContent = `${Math.round(indentMm)} mm`;
    const styleMap = { natural: "highschool_normal", neat: "neat_exam", fast: "rushed_lab", compact: "compact_notes" };
    $("blkStyle").value = styleMap[blk.style_preset] || blk.style_preset || "highschool_normal";
    $("blkZ").value = blk.z_mm === null || blk.z_mm === undefined ? "" : blk.z_mm;
    $("blkContent").value = blk.content || "";

    const skey = _stemFieldKey(blk.kind);
    if (skey && $("stemSpecGroup")) {
      $("stemSpecGroup").style.display = "flex";
      $("stemSpecLabel").textContent = `矢量模块参数 [${blk.kind}.${skey}] JSON`;
      $("blkStemJson").value = JSON.stringify(blk[skey] || {}, null, 2);
      const vc = vectorCache[blk.id];
      let hint = "";
      if (vc && vc.plot_stats && vc.plot_stats.slope !== undefined) {
        hint = `线性拟合：k=${vc.plot_stats.slope}, b=${vc.plot_stats.intercept}, R²=${vc.plot_stats.r2}`;
      } else if (vc && vc.mechanics_summary) {
        const ms = vc.mechanics_summary;
        const rStr = (ms.reactions || []).map((r) => `R_${r.label}=${r.fy_kn}kN`).join(", ");
        hint = `静力解：${rStr} · |Fs|_max=${ms.max_abs_shear_kn}kN · |M|_max=${ms.max_abs_moment_knm}kN·m`;
      }
      $("stemStatsHint").textContent = hint;
    } else if ($("stemSpecGroup")) {
      $("stemSpecGroup").style.display = "none";
    }
  }

  function svgEl(tag, attrs = {}, text = null) {
    const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
    Object.entries(attrs).forEach(([k, v]) => el.setAttribute(k, String(v)));
    if (text !== null) el.textContent = text;
    return el;
  }

  function isInClipKeepout(b) {
    if ((b.plot_mode || "write") === "skip") return false;
    const clipY = activeEnvelope.clip_y_page_min_mm || 35;
    const leftCh = activeEnvelope.left_channel_x_max_mm || 15;
    const safeX1 = activeEnvelope.y_max_mm || 190;
    const safeY1 = -(activeEnvelope.x_min_mm || -270);
    return b.y_mm < clipY || b.x_mm <= leftCh || (b.x_mm + b.w_mm) > safeX1 || (b.y_mm + b.h_mm) > safeY1;
  }

  function renderCanvas() {
    if (!currentLayout) return;
    const svg = $("pageSvg");
    const zoom = parseFloat($("zoomRange").value) || 2.6;
    svg.setAttribute("width", String(Math.round(210 * zoom)));
    svg.setAttribute("height", String(Math.round(297 * zoom)));
    svg.innerHTML = "";

    const defs = svgEl("defs");
    const patClip = svgEl("pattern", { id: "patClip", width: 4, height: 4, patternUnits: "userSpaceOnUse", patternTransform: "rotate(45)" });
    patClip.appendChild(svgEl("line", { x1: 0, y1: 0, x2: 0, y2: 4, stroke: "#ef4444", "stroke-width": 1.1, opacity: 0.45 }));
    defs.appendChild(patClip);

    const patSkip = svgEl("pattern", { id: "patSkip", width: 4, height: 4, patternUnits: "userSpaceOnUse", patternTransform: "rotate(-45)" });
    patSkip.appendChild(svgEl("line", { x1: 0, y1: 0, x2: 0, y2: 4, stroke: "#f59e0b", "stroke-width": 0.8, opacity: 0.35 }));
    defs.appendChild(patSkip);
    svg.appendChild(defs);

    const pg = getActivePageObj();
    const pap = currentLayout.paper || {};
    const activeSe2 = (pg && pg.se2) || currentLayout.se2 || null;
    const activeBgUrl = (activeSe2 && activeSe2.aligned_bg_url) || (pg && pg.bg_preview_url) || pap.template_bg_url || latestRectifiedUrl || latestCameraUrl;
    const bgOpacity = $("bgOpacityRange") ? (parseFloat($("bgOpacityRange").value) / 100.0) : 0.55;
    if ($("bgOpacityVal")) $("bgOpacityVal").textContent = `${Math.round(bgOpacity * 100)}%`;

    if ($("chkShowCameraBg") && $("chkShowCameraBg").checked && activeBgUrl) {
      svg.appendChild(svgEl("image", {
        href: activeBgUrl, x: 0, y: 0, width: 210, height: 297,
        preserveAspectRatio: "none", opacity: bgOpacity.toFixed(2),
      }));
    }

    // 10mm subtle grid + ruler numbers
    for (let x = 10; x < 210; x += 10) {
      svg.appendChild(svgEl("line", { x1: x, y1: 0, x2: x, y2: 297, stroke: "#f1f5f9", "stroke-width": 0.25 }));
      if (x % 20 === 0) {
        svg.appendChild(svgEl("text", { x: x + 0.6, y: 3.5, fill: "#94a3b8", "font-size": 2.4 }, String(x)));
      }
    }
    for (let y = 10; y < 297; y += 10) {
      svg.appendChild(svgEl("line", { x1: 0, y1: y, x2: 210, y2: y, stroke: "#f1f5f9", "stroke-width": 0.25 }));
      if (y % 20 === 0) {
        svg.appendChild(svgEl("text", { x: 1.0, y: y - 0.5, fill: "#94a3b8", "font-size": 2.4 }, String(y)));
      }
    }

    // Paper report horizontal rules / millimeter grid / locked zones / binding holes
    if (pap.show_grid) {
      const gp = Math.max(2, parseFloat(pap.grid_pitch_mm) || 5.0);
      for (let gx = 20; gx <= 185; gx += gp) {
        svg.appendChild(svgEl("line", { x1: gx, y1: 40, x2: gx, y2: 265, stroke: (gx - 20) % 10 === 0 ? "#86efac" : "#dcfce7", "stroke-width": 0.28 }));
      }
      for (let gy = 40; gy <= 265; gy += gp) {
        svg.appendChild(svgEl("line", { x1: 20, y1: gy, x2: 185, y2: gy, stroke: (gy - 40) % 10 === 0 ? "#86efac" : "#dcfce7", "stroke-width": 0.28 }));
      }
    } else if (pap.show_rules) {
      const detYs = Array.isArray(pap.detected_rule_ys_mm) && pap.detected_rule_ys_mm.length >= 4 ? pap.detected_rule_ys_mm : null;
      if (detYs) {
        detYs.forEach((y) => {
          svg.appendChild(svgEl("line", { x1: 18, y1: y, x2: 185, y2: y, stroke: "#94a3b8", "stroke-width": 0.28, "stroke-dasharray": "2,1" }));
        });
      } else {
        const pitch = Math.max(4, parseFloat(pap.rule_pitch_mm) || 8.0);
        for (let y = 46; y <= 262; y += pitch) {
          svg.appendChild(svgEl("line", { x1: 20, y1: y, x2: 185, y2: y, stroke: "#cbd5e1", "stroke-width": 0.25 }));
        }
      }
    }
    if (pap.hole_keepout_x_max_mm > 0) {
      svg.appendChild(svgEl("rect", {
        x: 0, y: 0, width: pap.hole_keepout_x_max_mm, height: 297,
        fill: "rgba(168,85,247,0.10)", stroke: "#a855f7", "stroke-width": 0.35, "stroke-dasharray": "2,1.5",
      }));
    }
    const allLocked = [...(pap.locked_zones || []), ...((pg && pg.locked_zones) || [])];
    allLocked.forEach((lz) => {
      const r = lz && lz.rect_mm;
      if (Array.isArray(r) && r.length === 4) {
        svg.appendChild(svgEl("rect", {
          x: r[0], y: r[1], width: r[2] - r[0], height: r[3] - r[1],
          fill: "rgba(225,29,72,0.10)", stroke: "#e11d48", "stroke-width": 0.45, "stroke-dasharray": "2,1.5",
        }));
        svg.appendChild(svgEl("text", { x: r[0] + 1.5, y: r[1] + 4.5, fill: "#be123c", "font-size": 2.6, "font-weight": 700 }, lz.label || "锁定禁写"));
      }
    });

    // Anchor / live detected printed outer frame highlight (emerald dashed box)
    const liveFrame = (lastAlignResult && lastAlignResult.aligned && lastAlignResult.matched_page_index === currentPageIndex && lastAlignResult.live_frame_mm) || (pg && pg.anchor_frame_mm);
    if (liveFrame && Array.isArray(liveFrame.quad_mm) && liveFrame.quad_mm.length === 4) {
      const ptsStr = liveFrame.quad_mm.map((p) => `${Number(p[0]).toFixed(1)},${Number(p[1]).toFixed(1)}`).join(" ");
      svg.appendChild(svgEl("polygon", {
        points: ptsStr, fill: "none", stroke: "#10b981", "stroke-width": 0.65, "stroke-dasharray": "3,2", opacity: 0.85,
      }));
    }

    const clipY = activeEnvelope.clip_y_page_min_mm || 35;
    const leftCh = activeEnvelope.left_channel_x_max_mm || 15;
    svg.appendChild(svgEl("rect", {
      x: leftCh, y: 0, width: 210 - leftCh, height: clipY,
      fill: "url(#patClip)", stroke: "#ef4444", "stroke-width": 0.4, "stroke-dasharray": "2,1.5",
    }));
    svg.appendChild(svgEl("text", { x: 108, y: 18, "text-anchor": "middle", fill: "#b91c1c", "font-size": 4.0, "font-weight": 700 },
      `顶部燕尾夹禁区 (Y < ${clipY} mm，禁止落笔)`));

    svg.appendChild(svgEl("rect", {
      x: 0, y: 0, width: leftCh, height: 270,
      fill: "rgba(148,163,184,0.12)", stroke: "#94a3b8", "stroke-width": 0.3, "stroke-dasharray": "1.5,1.5",
    }));

    const safeX1 = activeEnvelope.y_max_mm || 190;
    const safeY1 = -(activeEnvelope.x_min_mm || -270);
    svg.appendChild(svgEl("rect", {
      x: leftCh + 1, y: clipY, width: safeX1 - leftCh - 2, height: safeY1 - clipY - 1,
      fill: "none", stroke: "#22c55e", "stroke-width": 0.45, "stroke-dasharray": "3,2",
    }));

    // Optional local layered calibration overlay (offline local preview: board edges, printed grid, conservative ROI)
    if (calibrationOverlay && $("chkShowCalibOverlay") && $("chkShowCalibOverlay").checked) {
      const drawPoly = (pts, stroke, dash, labelTxt) => {
        if (!Array.isArray(pts) || pts.length < 3) return;
        const pStr = pts.map((p) => `${Number(p[0]).toFixed(1)},${Number(p[1]).toFixed(1)}`).join(" ");
        svg.appendChild(svgEl("polygon", { points: pStr, fill: "none", stroke, "stroke-width": 0.4, "stroke-dasharray": dash, opacity: 0.72 }));
        if (labelTxt) {
          svg.appendChild(svgEl("text", { x: Math.max(2, Number(pts[0][0]) + 1), y: Math.max(6, Number(pts[3][1]) - 1.5), fill: stroke, "font-size": 2.4 }, labelTxt));
        }
      };
      drawPoly(calibrationOverlay.printed_grid_quad_mm, "#64748b", "1.5,1.5", "底板印刷网格框");
      drawPoly(calibrationOverlay.board_visible_quad_mm, "#d97706", "3,1.5", "裸板外观边(非承载边)");

      const roi = calibrationOverlay.initial_ink_roi_page;
      if (Array.isArray(roi) && roi.length === 4) {
        svg.appendChild(svgEl("rect", {
          x: roi[0], y: roi[1], width: roi[2] - roi[0], height: roi[3] - roi[1],
          fill: "rgba(6,182,212,0.03)", stroke: "#0891b2", "stroke-width": 0.55, "stroke-dasharray": "4,2",
        }));
        svg.appendChild(svgEl("text", { x: roi[2] - 1, y: roi[1] + 3.2, "text-anchor": "end", fill: "#0e7490", "font-size": 2.6, "font-weight": 700 },
          `保守试排区 X:${roi[0]}..${roi[2]} Y:${roi[1]}..${roi[3]} mm`));
      }
      (calibrationOverlay.observations || []).forEach((ob) => {
        svg.appendChild(svgEl("circle", {
          cx: ob.cx_mm, cy: ob.cy_mm, r: ob.pass ? 1.15 : 1.45,
          fill: ob.pass ? "rgba(34,197,94,0.42)" : "rgba(249,115,22,0.68)",
          stroke: ob.pass ? "#15803d" : "#c2410c", "stroke-width": 0.25,
        }));
      });
    }

    Object.entries(bedMarkers).forEach(([mid, xy]) => {
      const [mx, my] = xy;
      svg.appendChild(svgEl("rect", { x: mx - 4, y: my - 4, width: 8, height: 8, fill: "#0f172a", opacity: 0.68, rx: 0.8 }));
      svg.appendChild(svgEl("text", { x: mx, y: my + 1.3, "text-anchor": "middle", fill: "#f8fafc", "font-size": 2.9, "font-weight": 700 }, String(mid)));
    });

    svg.classList.toggle("draw-cursor", drawTool !== "select");

    // Click blank page to deselect OR start PPT drag-to-draw box!
    svg.onmousedown = (ev) => {
      if (drawTool !== "select") {
        ev.preventDefault();
        const pt = svgPoint(ev);
        dragState = { mode: "draw-new", tool: drawTool, startPt: pt, moved: false };
        drawPreviewRect = { x: pt.x, y: pt.y, w: 0, h: 0 };
        return;
      }
      if (selectedBlockId !== null) {
        selectedBlockId = null;
        renderEditor();
      }
    };

    const hasLiveSe2 = activeSe2 && (Math.abs(Number(activeSe2.tx_mm || 0)) > 0.01 || Math.abs(Number(activeSe2.ty_mm || 0)) > 0.01 || Math.abs(Number(activeSe2.theta_deg || 0)) > 0.01);
    const se2BoxTransform = hasLiveSe2
      ? `translate(${Number(activeSe2.tx_mm || 0).toFixed(2)}, ${Number(activeSe2.ty_mm || 0).toFixed(2)}) rotate(${Number(activeSe2.theta_deg || 0).toFixed(3)}, ${Number(activeSe2.origin_x_mm ?? 105).toFixed(2)}, ${Number(activeSe2.origin_y_mm ?? 148.5).toFixed(2)})`
      : "";

    const modeBadge = { write: "写字", skip: "留白手绘", guide_marks: "四角定位", pen_layer: "换笔" };

    getActiveBlocks().forEach((b) => {
      const isSel = b.id === selectedBlockId;
      const mode = b.plot_mode || "write";
      const isPencil = String(b.pen_layer || "").includes("pencil");
      const badBounds = isInClipKeepout(b);
      const colors = isPencil && mode !== "skip"
        ? { stroke: "#52525b", fill: "rgba(113,113,122,0.08)", text: "#3f3f46" }
        : ({
          write: { stroke: "#4f46e5", fill: "rgba(79,70,229,0.06)", text: "#3730a3" },
          skip: { stroke: "#d97706", fill: "url(#patSkip)", text: "#92400e" },
          guide_marks: { stroke: "#7c3aed", fill: "rgba(139,92,246,0.07)", text: "#5b21b6" },
          pen_layer: { stroke: "#059669", fill: "rgba(16,185,129,0.07)", text: "#065f46" },
        }[mode] || { stroke: "#4f46e5", fill: "rgba(79,70,229,0.06)", text: "#3730a3" });

      const g = svgEl("g", { "data-bid": b.id, style: drawTool === "select" ? "cursor:move;" : "cursor:crosshair;" });
      const boxGroup = se2BoxTransform ? svgEl("g", { transform: se2BoxTransform }) : g;

      boxGroup.appendChild(svgEl("rect", {
        x: b.x_mm, y: b.y_mm, width: b.w_mm, height: b.h_mm,
        fill: badBounds ? "rgba(239,68,68,0.14)" : colors.fill,
        stroke: badBounds ? "#e11d48" : (isSel ? "#4f46e5" : colors.stroke),
        "stroke-width": isSel ? 0.95 : 0.55,
        "stroke-dasharray": mode === "guide_marks" ? "2.5,1.5" : (mode === "skip" ? "3,1.5" : ""),
        rx: 0.8,
      }));

      boxGroup.appendChild(svgEl("text", {
        x: b.x_mm + 1, y: Math.max(4, b.y_mm - 1.1),
        fill: badBounds ? "#e11d48" : (isSel ? "#4f46e5" : colors.text),
        "font-size": 2.9, "font-weight": 700,
      }, `${b.label || b.id} [${modeBadge[mode] || mode}]${badBounds ? " ⚠越界" : ""}`));

      // Visual first-line start guide line when inline-after-label indent > 0!
      const indentVal = Math.max(0, Number(b.first_line_indent_mm || 0));
      if (isSel && indentVal > 0.5 && mode !== "skip") {
        const ix = Math.min(b.x_mm + b.w_mm - 4, b.x_mm + 1.2 + indentVal);
        const lh = Math.min(b.h_mm, Number(b.line_pitch_mm || 8.0) + 1.0);
        boxGroup.appendChild(svgEl("rect", {
          x: b.x_mm + 0.3, y: b.y_mm + 0.3, width: Math.max(1, ix - b.x_mm - 0.3), height: lh,
          fill: "rgba(99,102,241,0.12)", stroke: "none",
        }));
        boxGroup.appendChild(svgEl("line", {
          x1: ix, y1: b.y_mm, x2: ix, y2: b.y_mm + lh,
          stroke: "#4f46e5", "stroke-width": 0.6, "stroke-dasharray": "1.5,1",
        }));
        boxGroup.appendChild(svgEl("text", {
          x: ix + 0.8, y: b.y_mm + 3.2, fill: "#4f46e5", "font-size": 2.3, "font-weight": 700,
        }, `首行起点 +${Math.round(indentVal)}mm`));
      }

      if (mode === "guide_marks") {
        const t = Math.min(3.5, b.w_mm * 0.2, b.h_mm * 0.2);
        [
          `M ${b.x_mm} ${b.y_mm + t} L ${b.x_mm} ${b.y_mm} L ${b.x_mm + t} ${b.y_mm}`,
          `M ${b.x_mm + b.w_mm - t} ${b.y_mm} L ${b.x_mm + b.w_mm} ${b.y_mm} L ${b.x_mm + b.w_mm} ${b.y_mm + t}`,
          `M ${b.x_mm + b.w_mm} ${b.y_mm + b.h_mm - t} L ${b.x_mm + b.w_mm} ${b.y_mm + b.h_mm} L ${b.x_mm + b.w_mm - t} ${b.y_mm + b.h_mm}`,
          `M ${b.x_mm + t} ${b.y_mm + b.h_mm} L ${b.x_mm} ${b.y_mm + b.h_mm} L ${b.x_mm} ${b.y_mm + b.h_mm - t}`,
        ].forEach((d) => boxGroup.appendChild(svgEl("path", { d, fill: "none", stroke: "#6d28d9", "stroke-width": 0.9 })));
      }

      if (boxGroup !== g) g.appendChild(boxGroup);

      // Real sciscribe / STEM vector preview (already includes eff_se2 from backend!)
      const vec = vectorCache[b.id];
      const showRealVec = $("chkRealVectors") && $("chkRealVectors").checked && vec && vec.path_d && (mode === "write" || mode === "pen_layer");
      if (showRealVec) {
        const dx = b.x_mm - vec.originX;
        const dy = b.y_mm - vec.originY;
        const strokeCol = isPencil ? "#52525b" : (mode === "pen_layer" ? "#047857" : "#0f172a");
        const pathAttrs = {
          d: vec.path_d,
          fill: "none",
          stroke: strokeCol,
          "stroke-width": isPencil ? 0.36 : 0.42,
          "stroke-linecap": "round",
          "stroke-linejoin": "round",
        };
        if (Math.abs(dx) > 0.01 || Math.abs(dy) > 0.01) {
          pathAttrs.transform = `translate(${dx.toFixed(2)}, ${dy.toFixed(2)})`;
        }
        g.appendChild(svgEl("path", pathAttrs));
      } else {
        const em = Math.max(2.2, parseFloat(b.font_size_mm) || currentLayout.defaults?.font_size_mm || 5.4);
        const pitch = Math.max(em + 1.0, parseFloat(b.line_pitch_mm) || currentLayout.defaults?.line_pitch_mm || 8.0);
        const text = String(b.content || "");
        const maxChars = Math.max(4, Math.floor((b.w_mm - 3) / (em * 0.85)));
        const lines = [];
        text.split("\n").forEach((para) => {
          if (!para) { lines.push(""); return; }
          for (let i = 0; i < para.length; i += maxChars) lines.push(para.slice(i, i + maxChars));
        });
        let ty = b.y_mm + em * 0.85 + 1.0;
        lines.forEach((ln, li) => {
          if (ty > b.y_mm + b.h_mm - 0.8) return;
          const xStart = b.x_mm + 1.5 + (li === 0 ? indentVal : 0);
          boxGroup.appendChild(svgEl("text", {
            x: xStart, y: ty, fill: mode === "skip" ? "#92400e" : "#1e293b",
            "font-size": em * 0.72, "font-family": "KaiTi, STKaiti, Microsoft YaHei, serif",
          }, ln));
          ty += pitch;
        });
      }

      // Select & drag move (disabled while in PPT draw mode so you can draw over/near blocks cleanly)
      g.addEventListener("mousedown", (ev) => {
        if (drawTool !== "select") return;
        ev.stopPropagation();
        selectedBlockId = b.id;
        renderBlockList();
        renderInspector();
        const pt = svgPoint(ev);
        dragState = { mode: "move", block: b, startPt: pt, origX: b.x_mm, origY: b.y_mm, moved: false };
        renderCanvas();
      });

      // Double-click directly focuses text editor!
      g.addEventListener("dblclick", (ev) => {
        if (drawTool !== "select") return;
        ev.stopPropagation();
        selectedBlockId = b.id;
        renderEditor();
        $("blkContent").focus();
        $("blkContent").select();
      });

      // Multi-handle resize controls on selected block
      if (isSel && drawTool === "select") {
        const makeHandle = (x, y, modeStr, cursor) => {
          const h = svgEl("rect", {
            x: x - 1.8, y: y - 1.8, width: 3.6, height: 3.6, rx: 0.7,
            fill: "#4f46e5", stroke: "#ffffff", "stroke-width": 0.45, style: `cursor:${cursor};`,
          });
          h.addEventListener("mousedown", (ev) => {
            ev.stopPropagation();
            const pt = svgPoint(ev);
            dragState = {
              mode: modeStr, block: b, startPt: pt,
              origX: b.x_mm, origY: b.y_mm, origW: b.w_mm, origH: b.h_mm, moved: false,
            };
          });
          return h;
        };
        boxGroup.appendChild(makeHandle(b.x_mm + b.w_mm, b.y_mm + b.h_mm, "resize-se", "nwse-resize"));
        boxGroup.appendChild(makeHandle(b.x_mm + b.w_mm, b.y_mm + b.h_mm / 2, "resize-e", "ew-resize"));
        boxGroup.appendChild(makeHandle(b.x_mm + b.w_mm / 2, b.y_mm + b.h_mm, "resize-s", "ns-resize"));

        if (dragState && dragState.block === b) {
          const hudText = `X:${b.x_mm.toFixed(1)}  Y:${b.y_mm.toFixed(1)}  W:${b.w_mm.toFixed(1)}×H:${b.h_mm.toFixed(1)} mm`;
          const hudY = Math.min(291, b.y_mm + b.h_mm + 5.5);
          boxGroup.appendChild(svgEl("rect", {
            x: b.x_mm, y: hudY - 3.6, width: 52, height: 4.8, rx: 1, fill: "#0f172a", opacity: 0.88,
          }));
          boxGroup.appendChild(svgEl("text", { x: b.x_mm + 1.5, y: hudY, fill: "#f8fafc", "font-size": 2.7, "font-family": "Consolas, monospace" }, hudText));
        }
      }

      svg.appendChild(g);
    });

    // Live rubber-band preview rectangle while drawing a new PPT box!
    if (drawPreviewRect && drawPreviewRect.w >= 1 && drawPreviewRect.h >= 1) {
      const isLock = drawTool === "draw-lock";
      svg.appendChild(svgEl("rect", {
        x: drawPreviewRect.x, y: drawPreviewRect.y, width: drawPreviewRect.w, height: drawPreviewRect.h,
        fill: isLock ? "rgba(225,29,72,0.14)" : "rgba(79,70,229,0.12)",
        stroke: isLock ? "#e11d48" : "#4f46e5",
        "stroke-width": 0.9, "stroke-dasharray": "3,1.5", rx: 0.8,
      }));
      svg.appendChild(svgEl("text", {
        x: drawPreviewRect.x + 1.5, y: Math.max(4, drawPreviewRect.y - 1.2),
        fill: isLock ? "#e11d48" : "#4f46e5", "font-size": 3.0, "font-weight": 700,
      }, `${drawPreviewRect.w.toFixed(0)} × ${drawPreviewRect.h.toFixed(0)} mm`));
    }
  }

  function svgPoint(ev) {
    const svg = $("pageSvg");
    const rect = svg.getBoundingClientRect();
    return {
      x: ((ev.clientX - rect.left) / rect.width) * 210.0,
      y: ((ev.clientY - rect.top) / rect.height) * 297.0,
    };
  }

  window.addEventListener("mousemove", (ev) => {
    if (!dragState) return;
    const pt = svgPoint(ev);
    const snap = $("chkSnapGrid").checked;
    const roundVal = (v) => (snap ? Math.round(v) : Math.round(v * 2) / 2);

    if (dragState.mode === "draw-new") {
      dragState.moved = true;
      const x0 = Math.max(0, Math.min(209, roundVal(Math.min(dragState.startPt.x, pt.x))));
      const y0 = Math.max(0, Math.min(296, roundVal(Math.min(dragState.startPt.y, pt.y))));
      const x1 = Math.max(0, Math.min(209, roundVal(Math.max(dragState.startPt.x, pt.x))));
      const y1 = Math.max(0, Math.min(296, roundVal(Math.max(dragState.startPt.y, pt.y))));
      drawPreviewRect = { x: x0, y: y0, w: x1 - x0, h: y1 - y0 };
      renderCanvas();
      return;
    }

    if (!dragState.moved) {
      pushHistory();
      dragState.moved = true;
    }
    const b = dragState.block;
    const dx = pt.x - dragState.startPt.x;
    const dy = pt.y - dragState.startPt.y;

    if (dragState.mode === "move") {
      b.x_mm = Math.max(0, Math.min(208 - b.w_mm, roundVal(dragState.origX + dx)));
      b.y_mm = Math.max(0, Math.min(294 - b.h_mm, roundVal(dragState.origY + dy)));
    } else if (dragState.mode === "resize-se") {
      b.w_mm = Math.max(12, Math.min(208 - b.x_mm, roundVal(dragState.origW + dx)));
      b.h_mm = Math.max(8, Math.min(295 - b.y_mm, roundVal(dragState.origH + dy)));
    } else if (dragState.mode === "resize-e") {
      b.w_mm = Math.max(12, Math.min(208 - b.x_mm, roundVal(dragState.origW + dx)));
    } else if (dragState.mode === "resize-s") {
      b.h_mm = Math.max(8, Math.min(295 - b.y_mm, roundVal(dragState.origH + dy)));
    }
    renderCanvas();
    renderInspector();
  });

  window.addEventListener("mouseup", () => {
    if (!dragState) return;
    if (dragState.mode === "draw-new") {
      const tool = dragState.tool;
      const r = drawPreviewRect;
      dragState = null;
      drawPreviewRect = null;
      if (r && r.w >= 10 && r.h >= 8 && currentLayout) {
        pushHistory();
        if (tool === "draw-lock") {
          const pg = getActivePageObj();
          if (pg) {
            pg.locked_zones = pg.locked_zones || [];
            pg.locked_zones.push({
              id: "lock_" + Date.now().toString(36).slice(-4),
              label: `自定义禁写区 #${pg.locked_zones.length + 1}`,
              rect_mm: [r.x, r.y, r.x + r.w, r.y + r.h],
            });
            toast("已在本页画出一个红框禁写区（绝不落笔）！");
          }
        } else if (tool === "draw-plot") {
          const id = "blk_" + Date.now().toString(36).slice(-4);
          getActiveBlocks().push({
            id, kind: "data_plot", label: "DIY 坐标拟合图（铅笔）",
            x_mm: r.x, y_mm: r.y, w_mm: r.w, h_mm: r.h,
            font_size_mm: 3.6, line_pitch_mm: 8.0, char_spacing_mm: 0.0,
            style_preset: "highschool_normal", plot_mode: "pen_layer", pen_layer: "pen_2_pencil",
            z_mm: null, content: "实验数据拟合图",
            plot: {
              title: "Data Fit", x_label: "x", y_label: "y",
              x_values: [1, 2, 3, 4, 5], y_values: [2.0, 4.1, 5.9, 8.0, 10.1],
              fit_mode: "linear", marker: "odot", grid: true, show_fit_eq: true,
            },
          });
          selectedBlockId = id;
          toast("已拉出图表框！可在右侧修改数据或切为三线表/梁图。");
        } else {
          const id = "blk_" + Date.now().toString(36).slice(-4);
          getActiveBlocks().push({
            id, kind: "text", label: `写字框 ${getActiveBlocks().length + 1}`,
            x_mm: r.x, y_mm: r.y, w_mm: r.w, h_mm: r.h,
            font_size_mm: currentLayout.defaults?.font_size_mm || 5.4,
            line_pitch_mm: currentLayout.defaults?.line_pitch_mm || 8.0,
            char_spacing_mm: 0.0, first_line_indent_mm: 0.0,
            style_preset: "highschool_normal", plot_mode: "write", pen_layer: "pen_1_black",
            z_mm: null, content: "在这里输入要写的内容...",
          });
          selectedBlockId = id;
          setTimeout(() => { if ($("blkContent")) { $("blkContent").focus(); $("blkContent").select(); } }, 60);
          toast("已拉出写字框！直接输入文字，若紧跟印刷标题后可拖动右侧「首行起笔缩进」。");
        }
        setDrawTool("select");
        renderEditor();
        runLayoutPrecheck(true);
      } else {
        renderCanvas();
      }
      return;
    }
    const wasMoved = dragState.moved;
    dragState = null;
    renderCanvas();
    if (wasMoved) runLayoutPrecheck();
  });

  // Ctrl + Mouse Wheel smooth zoom on canvas!
  $("canvasStage").addEventListener("wheel", (ev) => {
    if (!ev.ctrlKey) return;
    ev.preventDefault();
    const cur = parseFloat($("zoomRange").value) || 2.6;
    const nxt = Math.max(1.8, Math.min(4.4, cur + (ev.deltaY < 0 ? 0.2 : -0.2)));
    $("zoomRange").value = nxt.toFixed(1);
    renderCanvas();
  }, { passive: false });

  // PPT-style Keyboard Shortcuts!
  window.addEventListener("keydown", (ev) => {
    if (!$("tab-editor").classList.contains("active")) return;
    const tag = (document.activeElement && document.activeElement.tagName || "").toUpperCase();
    const editingText = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";

    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "s") {
      ev.preventDefault();
      $("btnSaveLayout").click();
      return;
    }
    if (editingText) return;

    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "z") {
      ev.preventDefault();
      if (ev.shiftKey) doRedo(); else doUndo();
      return;
    }
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "y") {
      ev.preventDefault();
      doRedo();
      return;
    }
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "d") {
      ev.preventDefault();
      $("btnDupBlock").click();
      return;
    }
    if (ev.key === "Escape") {
      selectedBlockId = null;
      renderEditor();
      return;
    }
    const b = getSelectedBlock();
    if (!b) return;
    if (ev.key === "Delete" || ev.key === "Backspace") {
      ev.preventDefault();
      $("btnDelBlock").click();
      return;
    }
    const step = ev.shiftKey ? 5.0 : (ev.altKey ? 0.5 : 1.0);
    if (["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(ev.key)) {
      ev.preventDefault();
      pushHistory();
      if (ev.key === "ArrowLeft") b.x_mm = Math.max(0, b.x_mm - step);
      if (ev.key === "ArrowRight") b.x_mm = Math.min(208 - b.w_mm, b.x_mm + step);
      if (ev.key === "ArrowUp") b.y_mm = Math.max(0, b.y_mm - step);
      if (ev.key === "ArrowDown") b.y_mm = Math.min(294 - b.h_mm, b.y_mm + step);
      renderEditor();
      runLayoutPrecheck();
    }
  });

  function setDrawTool(tool) {
    drawTool = tool;
    document.querySelectorAll("#drawToolStrip .tool-btn").forEach((btn) => {
      const active = btn.dataset.tool === tool;
      btn.classList.toggle("active", active && tool !== "draw-lock");
      btn.classList.toggle("active-lock", active && tool === "draw-lock");
    });
    renderCanvas();
  }

  document.querySelectorAll("#drawToolStrip .tool-btn").forEach((btn) => {
    btn.addEventListener("click", () => setDrawTool(btn.dataset.tool));
  });

  function renderSubpageList() {
    const el = $("subpageList");
    if (!el || !currentLayout) return;
    const pages = ensurePagesArray();
    el.innerHTML = "";
    pages.forEach((pg, idx) => {
      const pno = idx + 1;
      pg.page_index = pno;
      const isCur = pno === currentPageIndex;
      const div = document.createElement("div");
      div.className = "subpage-card" + (isCur ? " active" : "");
      const hasBg = Boolean(pg.bg_preview_url);
      const hasSe2 = Boolean(pg.se2 && (Math.abs(pg.se2.theta_deg || 0) > 0.01 || Math.abs(pg.se2.tx_mm || 0) > 0.01 || pg.se2.aligned_bg_url));
      const badgeHtml = hasSe2
        ? `<span class="badge-soft ok">已纠偏 ${(pg.se2.theta_deg || 0).toFixed(1)}°</span>`
        : (hasBg ? `<span class="badge-soft indigo">有原纸底图</span>` : `<span class="badge-soft">空白页</span>`);
      div.innerHTML = `
        <div class="subpage-top">
          <span class="subpage-title">${pg.title || `第 ${pno} 页`}</span>
          ${badgeHtml}
        </div>
        <div class="subpage-meta">
          <span>${(pg.blocks || []).length} 个线框</span>
          <span>
            <a href="javascript:void(0)" class="sp-ren" style="color:var(--accent);text-decoration:none;margin-right:6px;">改名</a>
            ${pages.length > 1 ? `<a href="javascript:void(0)" class="sp-del" style="color:var(--danger);text-decoration:none;">删页</a>` : ""}
          </span>
        </div>`;
      div.addEventListener("click", () => {
        currentPageIndex = pno;
        const pageOp = pg.bg_opacity !== undefined ? Math.round(Number(pg.bg_opacity) * 100) : 55;
        if ($("bgOpacityRange")) $("bgOpacityRange").value = String(pageOp);
        selectedBlockId = (pg.blocks && pg.blocks[0]) ? pg.blocks[0].id : null;
        updatePageControls();
        renderEditor();
        runLayoutPrecheck(true);
      });
      div.querySelector(".sp-ren").addEventListener("click", (ev) => {
        ev.stopPropagation();
        const nextTitle = window.prompt("修改本子页名称：", pg.title || `第 ${pno} 页`);
        if (nextTitle !== null && nextTitle.trim()) {
          pushHistory();
          pg.title = nextTitle.trim();
          renderSubpageList();
        }
      });
      const delBtn = div.querySelector(".sp-del");
      if (delBtn) {
        delBtn.addEventListener("click", (ev) => {
          ev.stopPropagation();
          if (pages.length <= 1) return;
          pushHistory();
          pages.splice(idx, 1);
          pages.forEach((p, i) => { p.page_index = i + 1; });
          currentPageIndex = Math.max(1, Math.min(pages.length, currentPageIndex));
          selectedBlockId = getActiveBlocks()[0]?.id || null;
          updatePageControls();
          renderEditor();
          runLayoutPrecheck(true);
        });
      }
      el.appendChild(div);
    });
  }

  function renderLockedZonesList() {
    const sec = $("lockedZonesSection");
    const list = $("lockedZonesList");
    if (!sec || !list || !currentLayout) return;
    const pg = getActivePageObj();
    const zones = (pg && pg.locked_zones) || [];
    if (!zones.length) {
      sec.style.display = "none";
      return;
    }
    sec.style.display = "block";
    list.innerHTML = "";
    zones.forEach((z, idx) => {
      const row = document.createElement("div");
      row.className = "between";
      row.style.cssText = "font-size:11.5px;padding:4px 7px;background:#fff1f2;border:1px solid #fecdd3;border-radius:7px;color:#9f1239;";
      row.innerHTML = `<span>🚫 ${z.label || "禁写区"}</span><button class="small danger-outline" style="padding:2px 6px;">删</button>`;
      row.querySelector("button").addEventListener("click", () => {
        pushHistory();
        zones.splice(idx, 1);
        renderEditor();
        runLayoutPrecheck(true);
      });
      list.appendChild(row);
    });
  }

  function renderLiveAlignBox() {
    const box = $("liveAlignBox");
    if (!box) return;
    const pg = getActivePageObj();
    if (lastAlignResult && !lastAlignResult.aligned) {
      box.className = "align-box err";
      box.innerHTML = `
        <div><b>❌ 对位未完成：</b>${lastAlignResult.error || "底板码数量不足"}</div>
        ${lastAlignResult.marker_preview_url ? `<a href="${lastAlignResult.marker_preview_url}" target="_blank" style="color:var(--danger);font-weight:700;">🔍 查看底板码识别标注图</a>` : ""}`;
      return;
    }
    const se2 = pg && pg.se2;
    if (se2 && se2.aligned_bg_url) {
      const warnTxt = (lastAlignResult && lastAlignResult.warnings && lastAlignResult.warnings.length)
        ? `<div style="color:#b45309;">⚠️ ${lastAlignResult.warnings[0]}</div>` : "";
      const matchHint = (lastAlignResult && lastAlignResult.recommended_page && lastAlignResult.recommended_page.page_index !== currentPageIndex && lastAlignResult.recommended_page.score >= 0.25)
        ? `<button id="btnJumpMatchedPage" class="small primary">切换到最像的「${lastAlignResult.recommended_page.title}」</button>` : "";
      box.className = "align-box ok";
      box.innerHTML = `
        <div><b>✓ 本次纸位已自动纠偏</b></div>
        <div>底板码：${se2.matched_markers ?? "-"} 个（误差 ${se2.bed_rms_mm ?? "-"} mm）</div>
        <div>偏转 <b>${Number(se2.theta_deg || 0).toFixed(2)}°</b> · 偏移 Δx ${Number(se2.tx_mm || 0).toFixed(1)} / Δy ${Number(se2.ty_mm || 0).toFixed(1)} mm</div>
        ${warnTxt}
        <div class="row">
          ${matchHint}
          <button id="btnClearLiveAlign" class="small">清除本次纠偏</button>
        </div>`;
      const jmp = $("btnJumpMatchedPage");
      if (jmp) {
        jmp.addEventListener("click", () => {
          currentPageIndex = lastAlignResult.recommended_page.page_index;
          const targetPg = getActivePageObj();
          if (targetPg) targetPg.se2 = lastAlignResult.se2;
          updatePageControls();
          renderEditor();
          runLayoutPrecheck(true);
        });
      }
      const clr = $("btnClearLiveAlign");
      if (clr) {
        clr.addEventListener("click", () => {
          if (pg) pg.se2 = null;
          lastAlignResult = null;
          renderEditor();
          runLayoutPrecheck(true);
          toast("已清除本次实拍纠偏，切回模版原始坐标");
        });
      }
      return;
    }
    box.className = "align-box";
    box.innerHTML = "<span>尚未进行本次实拍对位。夹好纸后点上方「拍照/传实拍对齐」，歪着放也能自动跟着纠偏写正。</span>";
  }

  function renderEditor() {
    renderSubpageList();
    renderLiveAlignBox();
    renderLockedZonesList();
    renderBlockList();
    renderInspector();
    renderCanvas();
  }

  function renderPrecheck(check) {
    if (!check) return;
    const sum = $("precheckSummary");
    const engTag = check.engine === "sciscribe" ? "真实矢量引擎" : "基础预览";
    const strokeInfo = check.total_strokes != null ? ` · ${check.total_strokes} 笔 (${check.total_ink_mm || 0}mm)` : "";
    if (check.ok && check.warning_count === 0) {
      sum.innerHTML = `<span class="ok-txt">✅ 预检通过 (${engTag})</span> · 写字 ${check.block_counts.write || 0} / 留白 ${check.block_counts.skip || 0} / 定位 ${check.block_counts.guide_marks || 0}${strokeInfo}`;
    } else {
      sum.innerHTML = `<span class="${check.ok ? "" : "bad-txt"}">${check.ok ? "⚠️ 有提醒" : "❌ 存在越界/禁区错误"} (${engTag})</span> · 错误 ${check.error_count} / 提醒 ${check.warning_count}${strokeInfo}`;
    }
    const list = $("precheckIssues");
    list.innerHTML = "";
    (check.issues || []).forEach((it) => {
      const div = document.createElement("div");
      div.className = "issue " + it.severity;
      div.textContent = `[${it.code}] ${it.message}`;
      list.appendChild(div);
    });
  }

  function syncGlobalFields() {
    if (!currentLayout) return;
    currentLayout.name = $("layoutName").value.trim() || "untitled";
    currentLayout.title = $("layoutTitle").value;
    currentLayout.defaults = currentLayout.defaults || {};
    currentLayout.defaults.font_size_mm = parseFloat($("defFontSize").value) || 5.6;
    currentLayout.defaults.line_pitch_mm = parseFloat($("defLinePitch").value) || 8.0;
    const zInput = $("defZ").value.trim();
    currentLayout.defaults.z_mm = zInput === "" ? null : parseFloat(zInput);
    currentLayout.paper = currentLayout.paper || { width_mm: 210, height_mm: 297 };
    currentLayout.paper.rule_pitch_mm = parseFloat($("paperRulePitch").value) || 8.0;
    currentLayout.paper.show_rules = $("chkShowRules").checked;
  }

  async function runLayoutPrecheck(immediate = false) {
    if (!currentLayout) return;
    syncGlobalFields();
    const runNow = async () => {
      try {
        const res = await api("POST", "/layouts/render-vectors", { layout: currentLayout, page_index: currentPageIndex });
        const bmap = {};
        getActiveBlocks().forEach((b) => { bmap[b.id] = b; });
        const nextCache = {};
        (res.blocks || []).forEach((bv) => {
          const orig = bmap[bv.block_id];
          nextCache[bv.block_id] = {
            path_d: bv.path_d || "",
            originX: orig ? orig.x_mm : 0,
            originY: orig ? orig.y_mm : 0,
            stroke_count: bv.stroke_count || 0,
            plot_stats: bv.plot_stats || null,
            mechanics_summary: bv.mechanics_summary || null,
          };
        });
        vectorCache = nextCache;
        renderPrecheck(res.precheck);
        renderInspector();
        renderCanvas();
      } catch (e) { console.error(e); }
    };
    clearTimeout(vectorTimer);
    if (immediate) await runNow();
    else vectorTimer = setTimeout(runNow, 220);
  }

  // Quick Alignment & Smart Helpers
  $("btnAlignLeft").addEventListener("click", () => {
    const b = getSelectedBlock();
    if (!b) return toast("请先选中一个区块", true);
    pushHistory();
    b.x_mm = 22.0;
    renderEditor();
    runLayoutPrecheck();
  });

  $("btnAlignCenter").addEventListener("click", () => {
    const b = getSelectedBlock();
    if (!b) return toast("请先选中一个区块", true);
    pushHistory();
    const left = (activeEnvelope.left_channel_x_max_mm || 15) + 5;
    const right = (activeEnvelope.y_max_mm || 190) - 5;
    b.x_mm = Math.round(((left + right) / 2 - b.w_mm / 2) * 2) / 2;
    renderEditor();
    runLayoutPrecheck();
  });

  $("btnAlignFullW").addEventListener("click", () => {
    const b = getSelectedBlock();
    if (!b) return toast("请先选中一个区块", true);
    pushHistory();
    b.x_mm = 22.0;
    b.w_mm = Math.min(162.0, (activeEnvelope.y_max_mm || 190) - 26.0);
    renderEditor();
    runLayoutPrecheck();
  });

  $("btnSnapRule").addEventListener("click", () => {
    const b = getSelectedBlock();
    if (!b) return toast("请先选中一个区块", true);
    pushHistory();
    const pitch = Math.max(4.0, parseFloat($("paperRulePitch").value) || 8.0);
    const em = parseFloat(b.font_size_mm) || 4.2;
    // Align first baseline (y_mm + em + 1.0) cleanly onto nearest report rule line (46 + k*pitch)
    const firstBase = b.y_mm + em + 1.0;
    const k = Math.max(0, Math.round((firstBase - 46.0) / pitch));
    const targetBase = 46.0 + k * pitch;
    b.y_mm = Math.max(36.0, Math.round((targetBase - em - 1.0) * 10) / 10);
    b.line_pitch_mm = pitch;
    renderEditor();
    runLayoutPrecheck();
    toast(`已将区块基线与行距对齐到 ${pitch} mm 纸张横线！`);
  });

  $("btnAvoidSkip").addEventListener("click", () => {
    const b = getSelectedBlock();
    if (!b || !currentLayout) return toast("请先选中一个文字区块", true);
    const skips = (currentLayout.blocks || []).filter((s) => s.id !== b.id && s.plot_mode === "skip");
    let adjusted = false;
    for (const sk of skips) {
      const yOver = b.y_mm < sk.y_mm + sk.h_mm && b.y_mm + b.h_mm > sk.y_mm;
      const xOver = b.x_mm < sk.x_mm + sk.w_mm && b.x_mm + b.w_mm > sk.x_mm;
      if (yOver && xOver) {
        pushHistory();
        if (b.x_mm < sk.x_mm) {
          b.w_mm = Math.max(20, Math.round((sk.x_mm - b.x_mm - 4.0) * 2) / 2);
        } else {
          const newX = Math.round((sk.x_mm + sk.w_mm + 4.0) * 2) / 2;
          b.w_mm = Math.max(20, Math.round((b.x_mm + b.w_mm - newX) * 2) / 2);
          b.x_mm = newX;
        }
        adjusted = true;
        break;
      }
    }
    if (adjusted) {
      renderEditor();
      runLayoutPrecheck();
      toast("已自动收缩宽度避让旁边的留白手绘框！");
    } else {
      toast("当前区块未与任何留白手绘框重叠");
    }
  });

  // Multi-page controls & Paper presets
  $("btnPrevPage").addEventListener("click", () => {
    if (currentPageIndex > 1) {
      currentPageIndex -= 1;
      selectedBlockId = getActiveBlocks()[0]?.id || null;
      updatePageControls();
      renderEditor();
      runLayoutPrecheck(true);
    }
  });
  $("btnNextPage").addEventListener("click", () => {
    if (currentPageIndex < getPageCount()) {
      currentPageIndex += 1;
      selectedBlockId = getActiveBlocks()[0]?.id || null;
      updatePageControls();
      renderEditor();
      runLayoutPrecheck(true);
    }
  });
  $("btnAddPage").addEventListener("click", () => {
    if (!currentLayout) return;
    pushHistory();
    if (!Array.isArray(currentLayout.pages) || !currentLayout.pages.length) {
      currentLayout.pages = [{ page_index: 1, title: currentLayout.title || "第 1 页", blocks: currentLayout.blocks || [] }];
      delete currentLayout.blocks;
      currentLayout.schema_version = "sciscribe-layout-v2";
    }
    const nextIdx = currentLayout.pages.length + 1;
    currentLayout.pages.push({ page_index: nextIdx, title: `第 ${nextIdx} 页`, blocks: [] });
    currentPageIndex = nextIdx;
    selectedBlockId = null;
    updatePageControls();
    renderEditor();
    runLayoutPrecheck(true);
    toast(`已新增第 ${nextIdx} 页`);
  });

  $("paperPresetSelect").addEventListener("change", () => {
    if (!currentLayout) return;
    const p = paperPresets[$("paperPresetSelect").value];
    if (!p) return;
    pushHistory();
    currentLayout.paper = JSON.parse(JSON.stringify(p));
    syncInputsFromLayout(currentLayout.name);
    renderCanvas();
    runLayoutPrecheck(true);
    toast(`已套用纸张模板：${p.label}`);
  });

  // One-click Layout Templates
  $("btnTplDualPen").addEventListener("click", () => {
    pushHistory();
    loadLayout("physics_mechanics_dual_pen");
  });
  $("btnTplLab").addEventListener("click", () => {
    pushHistory();
    loadLayout("default_lab_report");
  });

  $("btnTplLined").addEventListener("click", () => {
    if (!currentLayout) return;
    pushHistory();
    currentLayout.title = "全页横线实验报告";
    currentLayout.paper = { ...(currentLayout.paper || {}), show_rules: true, rule_pitch_mm: 8.0 };
    currentLayout.blocks = [
      {
        id: "blk_h1", kind: "text", label: "报告标题", x_mm: 22, y_mm: 40, w_mm: 160, h_mm: 14,
        font_size_mm: 5.0, line_pitch_mm: 8.0, char_spacing_mm: 0.4, style_preset: "neat",
        plot_mode: "write", pen_layer: "pen_1_black", z_mm: null, content: "实验名称：________________",
      },
      {
        id: "blk_body", kind: "text", label: "正文书写区（对齐 8mm 横线）", x_mm: 22, y_mm: 56, w_mm: 160, h_mm: 196,
        font_size_mm: 4.2, line_pitch_mm: 8.0, char_spacing_mm: 0.35, style_preset: "natural",
        plot_mode: "write", pen_layer: "pen_1_black", z_mm: null,
        content: "一、实验目的\n1. 掌握基本物理量的测量方法与误差分析。\n\n二、实验步骤与记录\n按实验讲义要求依次记录各组数据并计算均值与标准差。",
      },
    ];
    selectedBlockId = "blk_body";
    syncInputsFromLayout(currentLayout.name);
    renderEditor();
    runLayoutPrecheck();
    toast("已切换为全页横线报告模板");
  });

  $("btnTplBlank").addEventListener("click", () => {
    if (!currentLayout) return;
    pushHistory();
    currentLayout.title = "空白 A4 自由排版";
    currentLayout.paper = { ...(currentLayout.paper || {}), show_rules: false };
    currentLayout.blocks = [];
    selectedBlockId = null;
    syncInputsFromLayout(currentLayout.name);
    renderEditor();
    runLayoutPrecheck();
    toast("已清空为空白 A4 画布，可点击左侧添加区块");
  });

  // Inspector bindings
  document.querySelectorAll("#modeSegGroup .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const b = getSelectedBlock();
      if (!b) return;
      pushHistory();
      b.plot_mode = btn.dataset.mode;
      renderEditor();
      runLayoutPrecheck();
    });
  });

  document.querySelectorAll(".font-preset").forEach((btn) => {
    btn.addEventListener("click", () => {
      const b = getSelectedBlock();
      if (!b) return;
      pushHistory();
      b.font_size_mm = parseFloat(btn.dataset.em);
      b.line_pitch_mm = parseFloat(btn.dataset.pitch);
      renderEditor();
      runLayoutPrecheck();
    });
  });

  const bindIns = (id, fn) => $(id).addEventListener("input", () => {
    const b = getSelectedBlock();
    if (!b) return;
    fn(b);
    renderEditor();
    runLayoutPrecheck(false);
  });
  bindIns("blkLabel", (b) => (b.label = $("blkLabel").value));
  bindIns("blkPlotMode", (b) => (b.plot_mode = $("blkPlotMode").value));
  bindIns("blkPenLayer", (b) => (b.pen_layer = $("blkPenLayer").value));
  bindIns("blkX", (b) => (b.x_mm = parseFloat($("blkX").value) || 0));
  bindIns("blkY", (b) => (b.y_mm = parseFloat($("blkY").value) || 0));
  bindIns("blkW", (b) => (b.w_mm = Math.max(8, parseFloat($("blkW").value) || 10)));
  bindIns("blkH", (b) => (b.h_mm = Math.max(6, parseFloat($("blkH").value) || 10)));
  bindIns("blkFont", (b) => (b.font_size_mm = parseFloat($("blkFont").value) || 4.2));
  bindIns("blkPitch", (b) => (b.line_pitch_mm = parseFloat($("blkPitch").value) || 8.0));
  bindIns("blkSpacing", (b) => (b.char_spacing_mm = parseFloat($("blkSpacing").value) || 0.35));
  bindIns("blkStyle", (b) => (b.style_preset = $("blkStyle").value));
  bindIns("blkZ", (b) => (b.z_mm = $("blkZ").value.trim() === "" ? null : parseFloat($("blkZ").value)));
  bindIns("blkContent", (b) => (b.content = $("blkContent").value));
  if ($("blkFirstIndent")) {
    $("blkFirstIndent").addEventListener("input", () => {
      const b = getSelectedBlock();
      if (!b) return;
      b.first_line_indent_mm = parseFloat($("blkFirstIndent").value) || 0;
      if ($("blkFirstIndentVal")) $("blkFirstIndentVal").textContent = `${Math.round(b.first_line_indent_mm)} mm`;
      renderCanvas();
      runLayoutPrecheck(false);
    });
  }
  document.querySelectorAll(".indent-preset").forEach((btn) => {
    btn.addEventListener("click", () => {
      const b = getSelectedBlock();
      if (!b) return;
      pushHistory();
      b.first_line_indent_mm = parseFloat(btn.dataset.indent) || 0;
      renderEditor();
      runLayoutPrecheck(true);
    });
  });

  if ($("bgOpacityRange")) {
    $("bgOpacityRange").addEventListener("input", () => {
      const pg = getActivePageObj();
      if (pg) pg.bg_opacity = (parseFloat($("bgOpacityRange").value) || 55) / 100.0;
      renderCanvas();
    });
  }

  if ($("btnClearPageLocks")) {
    $("btnClearPageLocks").addEventListener("click", () => {
      const pg = getActivePageObj();
      if (!pg) return;
      pushHistory();
      pg.locked_zones = [];
      renderEditor();
      runLayoutPrecheck(true);
    });
  }

  if ($("btnNewPack")) {
    $("btnNewPack").addEventListener("click", () => {
      const pname = window.prompt("输入新套模版名称（英文/数字/下划线，如 my_lab_report）：", `pack_${Date.now().toString(36).slice(-4)}`);
      if (!pname || !pname.trim()) return;
      const safe = pname.trim().replace(/[^A-Za-z0-9_-]/g, "_") || "my_pack";
      pushHistory();
      currentLayout = {
        schema_version: "sciscribe-layout-v2",
        name: safe,
        title: `自定义实验报告套模版 (${safe})`,
        paper: {
          preset: "blank_a4", label: "自定义实拍套模版", width_mm: 210, height_mm: 297,
          margin_left_mm: 20, margin_right_mm: 25, margin_top_mm: 40, margin_bottom_mm: 30,
          rule_pitch_mm: 8.0, show_rules: false, show_grid: false, hole_keepout_x_max_mm: 0.0, locked_zones: [],
        },
        defaults: { font_size_mm: 5.4, line_pitch_mm: 8.0, char_spacing_mm: 0.0, style_preset: "highschool_normal", seed: 42, z_mm: null, feed_mm_min: null, external_fonts: [] },
        pages: [{ page_index: 1, title: "第 1 页", bg_preview_url: "", bg_opacity: 0.55, anchor_frame_mm: null, locked_zones: [], se2: null, blocks: [] }],
      };
      currentPageIndex = 1;
      selectedBlockId = null;
      lastAlignResult = null;
      syncInputsFromLayout(safe);
      updatePageControls();
      renderEditor();
      runLayoutPrecheck(true);
      toast(`已新建套模版「${safe}」，点击左侧「传图加子页」或「换本页原照」开始 DIY！`);
    });
  }

  async function _handleAddOrReplaceSubpage(endpoint, payload, isReplace) {
    try {
      toast(isReplace ? "正在拉直原纸并替换当前子页底图..." : "正在拉直空白纸并添加为新子页...");
      const res = await api("POST", endpoint, payload);
      pushHistory();
      currentLayout = res.layout;
      currentPageIndex = res.page_index || 1;
      $("chkShowCameraBg").checked = true;
      if ($("bgOpacityRange")) $("bgOpacityRange").value = "55";
      selectedBlockId = getActiveBlocks()[0]?.id || null;
      syncInputsFromLayout(currentLayout.name);
      updatePageControls();
      renderEditor();
      await runLayoutPrecheck(true);
      await loadLayoutList(currentLayout.name);
      const rMode = (res.rect_info && res.rect_info.rectification_mode) || "ok";
      toast(`${isReplace ? "已替换本页原纸底图" : `已新增第 ${currentPageIndex} 页子模版`}！（矫正方式：${rMode}）`);
    } catch (e) { toast(e.message, true); }
  }

  if ($("btnAddSubpageCam")) {
    $("btnAddSubpageCam").addEventListener("click", () => {
      syncGlobalFields();
      _handleAddOrReplaceSubpage("/paper-template/add-subpage-camera", {
        layout: currentLayout, layout_name: currentLayout?.name || "", save_layout: true, allow_quad_fallback: true,
      }, false);
    });
  }
  if ($("inputAddSubpageFile")) {
    $("inputAddSubpageFile").addEventListener("change", (ev) => {
      const f = ev.target.files[0];
      if (!f) return;
      const reader = new FileReader();
      reader.onload = async () => {
        syncGlobalFields();
        const labelGuess = f.name.replace(/\.[^.]+$/, "");
        await _handleAddOrReplaceSubpage("/paper-template/add-subpage", {
          layout: currentLayout, layout_name: currentLayout?.name || "",
          image_base64: String(reader.result),
          page_title: `第 ${getPageCount() + 1} 页 (${labelGuess.slice(0, 12)})`,
          save_layout: true, allow_quad_fallback: true,
        }, false);
        ev.target.value = "";
      };
      reader.readAsDataURL(f);
    });
  }
  if ($("inputReplaceSubpageFile")) {
    $("inputReplaceSubpageFile").addEventListener("change", (ev) => {
      const f = ev.target.files[0];
      if (!f) return;
      const reader = new FileReader();
      reader.onload = async () => {
        syncGlobalFields();
        await _handleAddOrReplaceSubpage("/paper-template/add-subpage", {
          layout: currentLayout, layout_name: currentLayout?.name || "",
          image_base64: String(reader.result),
          replace_page_index: currentPageIndex,
          save_layout: true, allow_quad_fallback: true,
        }, true);
        ev.target.value = "";
      };
      reader.readAsDataURL(f);
    });
  }

  async function _handleLiveAlign(endpoint, payload) {
    try {
      toast("正在识别底板 ArUco 码与纸面外框，计算本次偏转纠偏...");
      const res = await fetch(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Workbench-Token": TOKEN },
        body: JSON.stringify(payload),
      }).then((r) => r.json());
      lastAlignResult = res;
      if (!res.aligned) {
        renderLiveAlignBox();
        toast(res.error || "对位失败：底板码数量不足", true);
        return;
      }
      if (res.matched_page_index && res.matched_page_index !== currentPageIndex) {
        currentPageIndex = res.matched_page_index;
      }
      const pg = getActivePageObj();
      if (pg) {
        pg.se2 = res.se2;
        if (!pg.anchor_frame_mm && res.live_frame_mm) {
          pg.anchor_frame_mm = res.live_frame_mm;
        }
      }
      $("chkShowCameraBg").checked = true;
      updatePageControls();
      renderEditor();
      await runLayoutPrecheck(true);
      toast(`本次纸位已纠偏！${res.summary || ""}`);
    } catch (e) { toast(e.message, true); }
  }

  if ($("btnLiveAlignCam")) {
    $("btnLiveAlignCam").addEventListener("click", () => {
      syncGlobalFields();
      _handleLiveAlign("/paper-align/from-camera", { layout: currentLayout, page_index: currentPageIndex, auto_match_page: true });
    });
  }
  if ($("inputLiveAlignFile")) {
    $("inputLiveAlignFile").addEventListener("change", (ev) => {
      const f = ev.target.files[0];
      if (!f) return;
      const reader = new FileReader();
      reader.onload = async () => {
        syncGlobalFields();
        await _handleLiveAlign("/paper-align/from-image", {
          layout: currentLayout, page_index: currentPageIndex, auto_match_page: true,
          image_base64: String(reader.result),
        });
        ev.target.value = "";
      };
      reader.readAsDataURL(f);
    });
  }

  ["defFontSize", "defLinePitch", "defZ", "paperRulePitch", "chkShowRules", "chkShowCameraBg", "chkShowCalibOverlay", "chkRealVectors", "zoomRange"].forEach((id) => {
    if ($(id)) $(id).addEventListener("input", () => { syncGlobalFields(); renderCanvas(); if (id === "defFontSize" || id === "defLinePitch") runLayoutPrecheck(false); });
  });

  // ==================== EXPERIENCE 1: PHOTO-TO-TEMPLATE ====================
  async function _applyGeneratedTemplate(res) {
    pushHistory();
    currentLayout = res.layout;
    currentPageIndex = 1;
    latestRectifiedUrl = res.bg_preview_url || latestRectifiedUrl;
    $("chkShowCameraBg").checked = true;
    syncInputsFromLayout(currentLayout.name);
    const blks = getActiveBlocks();
    selectedBlockId = blks[0] ? blks[0].id : null;
    updatePageControls();
    renderEditor();
    await runLayoutPrecheck(true);
    await loadLayoutList(currentLayout.name);
    const a = res.analysis || {};
    const rInfo = res.rect_info || {};
    const ruleTxt = a.ruled_detected ? `识别到 ${a.rule_count} 条横线（行距 ${a.rule_pitch_mm} mm）` : "未检测到明显横线（按空白页生成）";
    toast(`模板「${currentLayout.name}」已生成！${ruleTxt} · 矫正方式：${rInfo.rectification_mode || "ok"}`);
  }

  $("btnScanPaperCam").addEventListener("click", async () => {
    try {
      toast("正在拍纸并自动提取横线/框线生成模板...");
      const res = await api("POST", "/paper-template/from-camera", { allow_quad_fallback: true, save_layout: true });
      await _applyGeneratedTemplate(res);
    } catch (e) { toast(e.message, true); }
  });

  $("inputScanPaperFile").addEventListener("change", (ev) => {
    const f = ev.target.files[0];
    if (!f) return;
    const reader = new FileReader();
    reader.onload = async () => {
      try {
        toast("正在拉直上传的实验报告纸照片并分析版面...");
        const baseName = f.name.replace(/\.[^.]+$/, "").replace(/[^A-Za-z0-9_-]/g, "_") || "paper_tpl";
        const res = await api("POST", "/paper-template/from-image", {
          name: `tpl_${baseName}`,
          image_base64: String(reader.result),
          allow_quad_fallback: true,
          save_layout: true,
        });
        await _applyGeneratedTemplate(res);
      } catch (e) { toast(e.message, true); }
      ev.target.value = "";
    };
    reader.readAsDataURL(f);
  });

  // ==================== EXPERIENCE 2: PDF-TO-LAYOUT ====================
  $("inputImportPdf").addEventListener("change", (ev) => {
    const f = ev.target.files[0];
    if (!f) return;
    const reader = new FileReader();
    reader.onload = async () => {
      try {
        syncGlobalFields();
        toast("正在解析 PDF 并套入当前实验报告纸排版...");
        const baseName = f.name.replace(/\.pdf$/i, "").replace(/[^A-Za-z0-9_-]/g, "_") || "pdf_report";
        const res = await api("POST", "/layouts/import-pdf", {
          name: `pdf_${baseName}`,
          pdf_base64: String(reader.result),
          mode: $("pdfImportMode") ? $("pdfImportMode").value : "reflow",
          page_range: $("pdfPageRange") ? $("pdfPageRange").value.trim() : "",
          paper: currentLayout ? currentLayout.paper : null,
          font_size_mm: parseFloat($("defFontSize").value) || null,
          line_pitch_mm: parseFloat($("defLinePitch").value) || null,
          save_layout: true,
        });
        pushHistory();
        currentLayout = res.layout;
        currentPageIndex = 1;
        syncInputsFromLayout(currentLayout.name);
        const blks = getActiveBlocks();
        selectedBlockId = blks[0] ? blks[0].id : null;
        updatePageControls();
        renderEditor();
        await runLayoutPrecheck(true);
        await loadLayoutList(currentLayout.name);
        const warnTxt = (res.warnings || []).length ? `（提示：${res.warnings[0]}）` : "";
        toast(`PDF 导入成功！${res.pdf_pages_imported} 页 PDF → ${res.output_pages} 页可写排版（${res.extracted_chars} 字，${res.detected_images} 图）${warnTxt}`);
      } catch (e) { toast(e.message, true); }
      ev.target.value = "";
    };
    reader.readAsDataURL(f);
  });

  $("btnCaptureRectBg").addEventListener("click", async () => {
    try {
      const res = await api("POST", "/capture-rectified", {});
      if (!res.registered) {
        toast(`1:1 矫正失败：${res.reason}`, true);
        return;
      }
      latestRectifiedUrl = res.preview_url;
      $("chkShowCameraBg").checked = true;
      let extra = "";
      if (res.paper_hints && res.paper_hints.ruled_detected && res.paper_hints.estimated_rule_pitch_mm) {
        $("paperRulePitch").value = res.paper_hints.estimated_rule_pitch_mm;
        syncGlobalFields();
        extra = `，已自动识别纸张横线间距 ${res.paper_hints.estimated_rule_pitch_mm} mm！`;
      }
      renderCanvas();
      toast(`已拍纸并 1:1 ArUco 矫正叠到底图（误差 ${res.reg_info.error_mm} mm）${extra}`);
    } catch (e) { toast(e.message, true); }
  });

  function addBlock(mode, label, content, w = 85, h = 36, extra = {}) {
    if (!currentLayout) return;
    pushHistory();
    const blks = getActiveBlocks();
    const id = "blk_" + Date.now().toString(36).slice(-4);
    const offset = (blks.length % 6) * 5;
    const blk = {
      id, kind: extra.kind || (mode === "skip" ? "figure_keepout" : (mode === "guide_marks" ? "guide_box" : "text")),
      label, x_mm: 24 + offset, y_mm: 48 + offset, w_mm: w, h_mm: h,
      font_size_mm: extra.font_size_mm || currentLayout.defaults?.font_size_mm || 4.8,
      line_pitch_mm: currentLayout.defaults?.line_pitch_mm || 8.0,
      char_spacing_mm: 0.0, style_preset: "highschool_normal",
      plot_mode: mode, pen_layer: extra.pen_layer || (mode === "pen_layer" ? "pen_2_pencil" : "pen_1_black"),
      z_mm: null, content,
      ...extra,
    };
    blks.push(blk);
    selectedBlockId = id;
    renderEditor();
    runLayoutPrecheck(true);
  }

  $("btnAddWrite").addEventListener("click", () => addBlock("write", "新文字/公式块", "在此输入实验内容或公式，例如 $U = I R$"));
  $("btnAddPlot").addEventListener("click", () => addBlock("pen_layer", "大物坐标拟合图（铅笔）", "最小二乘线性拟合图", 118, 74, {
    kind: "data_plot", pen_layer: "pen_2_pencil", font_size_mm: 3.6,
    plot: {
      title: "U-I Curve", x_label: "I / mA", y_label: "U / V",
      x_values: [1, 2, 3, 4, 5], y_values: [2.0, 4.1, 5.9, 8.0, 10.1],
      y_err: [0.3, 0.3, 0.3, 0.4, 0.4], fit_mode: "linear", marker: "odot", grid: true, show_fit_eq: true,
    },
  }));
  $("btnAddTable").addEventListener("click", () => addBlock("pen_layer", "实验数据三线表（铅笔）", "三线数据表", 150, 42, {
    kind: "data_table", pen_layer: "pen_2_pencil", font_size_mm: 4.0,
    table: {
      style: "three_line",
      headers: ["序号", "m/kg", "L/mm", "ΔL/mm"],
      rows: [["1", "1.0", "100.2", "0.2"], ["2", "2.0", "100.5", "0.5"], ["3", "3.0", "100.7", "0.7"]],
    },
  }));
  $("btnAddBeam").addEventListener("click", () => addBlock("pen_layer", "材料力学梁受力/Fs/M图（铅笔）", "简支梁受力与剪力弯矩图", 152, 108, {
    kind: "beam_diagram", pen_layer: "pen_2_pencil", font_size_mm: 3.6,
    beam: {
      length_m: 4.0,
      supports: [{ type: "pin", pos_m: 0.0, label: "A" }, { type: "roller", pos_m: 4.0, label: "B" }],
      loads: [{ type: "udl", start_m: 0.0, end_m: 2.0, q_kn_m: 4.0, label: "q=4kN/m" }, { type: "point", pos_m: 3.0, mag_kn: 6.0, label: "F=6kN" }],
      show_fbd: true, show_shear: true, show_moment: true, hatch_spacing_mm: 3.2,
    },
  }));
  $("btnAddDiagram").addEventListener("click", () => addBlock("pen_layer", "大物/机械元件图（铅笔）", "单线矢量实验装置/机构简图", 66, 52, {
    kind: "stem_diagram", pen_layer: "pen_2_pencil", font_size_mm: 3.4,
    diagram: {
      title: "四杆机构简图", hand_sketch: 0.15,
      elements: [
        { type: "fixed_pivot", x: 12, y: 40, label: "A" },
        { type: "fixed_pivot", x: 52, y: 40, label: "D" },
        { type: "revolute_joint", x: 20, y: 20, label: "B" },
        { type: "revolute_joint", x: 46, y: 16, label: "C" },
        { type: "link", x0: 12, y0: 40, x1: 20, y1: 20, label: "L1" },
        { type: "link", x0: 20, y0: 20, x1: 46, y1: 16, label: "L2" },
        { type: "link", x0: 46, y0: 16, x1: 52, y1: 40, label: "L3" },
      ],
    },
  }));
  $("btnAddSkip").addEventListener("click", () => addBlock("skip", "插图留白避让区", "机器跳过不落笔，留给手绘插图", 60, 52, { pen_layer: "pencil_manual" }));
  $("btnAddGuide").addEventListener("click", () => addBlock("guide_marks", "四角定位框", "机器仅在四角轻点 L 形定位点，方便尺子对齐", 72, 42));
  $("btnAddLayer").addEventListener("click", () => addBlock("pen_layer", "换笔批注/强调块", "换铅笔或彩笔后单独落笔的标注内容", 80, 26));

  $("btnApplyStemJson").addEventListener("click", () => {
    const b = getSelectedBlock();
    if (!b) return;
    const skey = _stemFieldKey(b.kind);
    if (!skey) return;
    try {
      const parsed = JSON.parse($("blkStemJson").value);
      pushHistory();
      b[skey] = parsed;
      runLayoutPrecheck(true);
      toast("矢量参数已更新并重绘！");
    } catch (e) { toast(`JSON 语法错误：${e.message}`, true); }
  });

  $("btnDupBlock").addEventListener("click", () => {
    const b = getSelectedBlock();
    if (!b) return;
    pushHistory();
    const copy = JSON.parse(JSON.stringify(b));
    copy.id = "blk_" + Date.now().toString(36).slice(-4);
    copy.label = (copy.label || "") + " 副本";
    copy.x_mm = Math.min(185 - copy.w_mm, copy.x_mm + 6);
    copy.y_mm = Math.min(260 - copy.h_mm, copy.y_mm + 6);
    getActiveBlocks().push(copy);
    selectedBlockId = copy.id;
    renderEditor();
    runLayoutPrecheck();
  });

  $("btnDelBlock").addEventListener("click", () => {
    if (!currentLayout || !selectedBlockId) return;
    pushHistory();
    const nxt = getActiveBlocks().filter((b) => b.id !== selectedBlockId);
    setActiveBlocks(nxt);
    selectedBlockId = nxt[0] ? nxt[0].id : null;
    renderEditor();
    runLayoutPrecheck();
  });

  $("btnLoadLayout").addEventListener("click", () => loadLayout($("layoutSelect").value));
  $("btnPrecheckLayout").addEventListener("click", () => runLayoutPrecheck(true));

  $("btnSaveLayout").addEventListener("click", async () => {
    try {
      syncGlobalFields();
      const name = currentLayout.name;
      const res = await api("PUT", `/layouts/${encodeURIComponent(name)}`, currentLayout);
      renderPrecheck(res.precheck);
      toast(`已保存 layouts/${name}.sciscribe.json（Agent 可直接读取！）`);
      await loadLayoutList(name);
    } catch (e) { toast(e.message, true); }
  });

  $("btnExportJson").addEventListener("click", () => {
    if (!currentLayout) return;
    syncGlobalFields();
    const blob = new Blob([JSON.stringify(currentLayout, null, 2)], { type: "application/json" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `${currentLayout.name || "layout"}.sciscribe.json`;
    a.click();
  });

  $("inputImportJson").addEventListener("change", (ev) => {
    const f = ev.target.files[0];
    if (!f) return;
    const reader = new FileReader();
    reader.onload = () => {
      try {
        const doc = JSON.parse(String(reader.result));
        const hasBlocks = Array.isArray(doc.blocks);
        const hasPages = Array.isArray(doc.pages) && doc.pages.length > 0;
        if (!hasBlocks && !hasPages) throw new Error("无效的 .sciscribe.json（缺少 blocks 或 pages）");
        pushHistory();
        currentLayout = doc;
        currentPageIndex = 1;
        syncInputsFromLayout(f.name.replace(/\.sciscribe\.json$|\.json$/i, ""));
        const blks = getActiveBlocks();
        selectedBlockId = blks[0] ? blks[0].id : null;
        updatePageControls();
        renderEditor();
        runLayoutPrecheck(true);
        toast("已导入 JSON 文档，记得按 Ctrl+S 保存！");
      } catch (e) { toast(e.message, true); }
    };
    reader.readAsText(f);
  });

  $("btnSendLayoutToDryRun").addEventListener("click", async () => {
    try {
      syncGlobalFields();
      const penId = $("sendPassPen") ? $("sendPassPen").value : "";
      const body = { layout: currentLayout, page_index: currentPageIndex };
      if (penId) {
        body.pen_id = penId;
        body.pen_layer = penId;
      }
      const res = await api("POST", "/layouts/to-batch", body);
      setActiveDryRun(res.job);
      logJson(res.job);
      const pTag = penId ? ` [笔档 ${penId}]` : "";
      toast(`第 ${currentPageIndex} 页${pTag} 已编译为安全批次 ${res.job.job_id}（${res.job.stats.strokes} 笔）`);
      document.querySelector('.tab-btn[data-tab="calib"]').click();
      refreshStatus();
    } catch (e) { toast(e.message, true); }
  });

  // ==================== CALIBRATION & VISION WORKBENCH ====================
  $("jobType").addEventListener("change", () => {
    const t = $("jobType").value;
    $("specFieldsZLadder").style.display = (t === "z_ladder" || t === "pencil_z_probe") ? "grid" : "none";
    $("specFieldsGrid").style.display = t === "grid_matrix" ? "grid" : "none";
    $("specFieldsFrame").style.display = t === "dry_frame" ? "grid" : "none";
    $("specFieldsCustom").style.display = t === "custom_strokes" ? "flex" : "none";
  });

  function setActiveDryRun(job) {
    activeJobId = job.job_id;
    activeJobHash = job.payload_hash;
    activeArmToken = null;
    $("btnArm").disabled = false;
    $("btnRun").disabled = true;
    $("activeJobInfo").innerHTML =
      `已预演 <b>${job.job_id}</b> (${job.job_type}) · ${job.stats.strokes} 笔 / ${job.stats.lines} 行 / 预计 ${job.stats.estimated_seconds}s · 哈希 <code>${job.payload_hash.slice(0, 12)}</code>`;
  }

  $("btnFreeSlot").addEventListener("click", async () => {
    const sid = $("sheetId").value.trim() || "sheet_default";
    $("sheetId").value = sid;
    try {
      const res = await api("POST", `/sheets/${encodeURIComponent(sid)}/free-slot`, { width_mm: 30, height_mm: 40 });
      if (res.slot) {
        $("zStartX").value = res.slot.x_mm;
        $("zStartY").value = res.slot.y_mm;
        toast(`已自动定位到 ${sid} 的空白区域 (${res.slot.x_mm}, ${res.slot.y_mm}) mm`);
      } else {
        toast(`${sid} 纸面已满，请换新纸或修改 sheet_id`, true);
      }
    } catch (e) { toast(e.message, true); }
  });

  $("btnDryRun").addEventListener("click", async () => {
    try {
      const t = $("jobType").value;
      const spec = { job_type: t };
      const pid = $("jobPenId") ? $("jobPenId").value : "";
      if (pid) spec.pen_id = pid;
      const feedRaw = $("jobFeed").value.trim();
      if (feedRaw !== "") spec.feed_mm_min = parseFloat(feedRaw);
      const sid = $("sheetId").value.trim();
      if (sid) spec.sheet_id = sid;
      if (t === "z_ladder" || t === "pencil_z_probe") {
        const zList = $("zLevels").value.split(",").map((s) => parseFloat(s.trim())).filter((v) => !Number.isNaN(v));
        if (zList.length > 0) spec.z_levels_mm = zList;
        spec.x_start_mm = parseFloat($("zStartX").value);
        spec.y_start_mm = parseFloat($("zStartY").value);
        spec.line_len_mm = parseFloat($("zLineLen").value);
        spec.row_step_mm = parseFloat($("zRowStep").value);
      } else if (t === "grid_matrix") {
        const gzRaw = $("gridZ").value.trim();
        if (gzRaw !== "") spec.z_mm = parseFloat(gzRaw);
        spec.seg_len_mm = parseFloat($("gridSeg").value);
        spec.cols_x_mm = $("gridCols").value.split(",").map((s) => parseFloat(s.trim()));
        spec.rows_y_mm = $("gridRows").value.split(",").map((s) => parseFloat(s.trim()));
      } else if (t === "dry_frame") {
        spec.x0_mm = parseFloat($("frX0").value);
        spec.y0_mm = parseFloat($("frY0").value);
        spec.x1_mm = parseFloat($("frX1").value);
        spec.y1_mm = parseFloat($("frY1").value);
      } else if (t === "custom_strokes") {
        spec.strokes = JSON.parse($("customStrokesJson").value);
      }
      const res = await api("POST", "/dry-run", spec);
      setActiveDryRun(res.job);
      logJson(res.job);
      toast(`Dry-Run 安全检查通过：${res.job.job_id}`);
      refreshStatus();
    } catch (e) { toast(e.message, true); }
  });

  $("btnArm").addEventListener("click", async () => {
    if (!activeJobId) return;
    try {
      const res = await api("POST", "/arm", { job_id: activeJobId, payload_hash: activeJobHash, ttl_seconds: 120 });
      activeArmToken = res.token;
      $("btnRun").disabled = false;
      logJson(res);
      toast("已授权 Arm (有效 120s)，可点击“执行 Run”");
      refreshStatus();
    } catch (e) { toast(e.message, true); }
  });

  $("btnRun").addEventListener("click", async () => {
    if (!activeJobId || !activeArmToken) return;
    try {
      $("btnRun").disabled = true;
      const res = await api("POST", "/run", {
        job_id: activeJobId,
        arm_token: activeArmToken,
        use_camera: $("chkUseCam").checked,
        require_registration: $("chkReqReg").checked,
      });
      activeArmToken = null;
      logJson(res.job);
      renderVisionResult(res.job);
      toast(`执行完成：状态=${res.job.status}`);
      refreshStatus();
    } catch (e) {
      toast(e.message, true);
      refreshStatus();
    }
  });

  function renderVisionResult(job) {
    const v = job.vision;
    const tbody = $("visionCellsBody");
    tbody.innerHTML = "";
    if (!v) {
      $("visionSummary").textContent = `任务 ${job.job_id} 未启用视觉评分（motion=${job.motion_status}）`;
      $("diffImg").style.display = "none";
      return;
    }
    $("visionSummary").innerHTML = v.scored
      ? `<span class="ok-txt">✅ 视觉评分完成</span> · 标点 ${v.markers} (冗余 ${v.redundancy}) · RMS ${v.error_mm}mm / LOO ${v.loo_max_error_mm}mm · 连通 <b>${v.connected_count}/${v.total_cells}</b>`
      : `<span class="bad-txt">⚠️ 未通过完整评分</span> · ${v.reason || v.alignment_mode}`;
    if (v.preview_url || v.preview) {
      $("diffImg").src = v.preview_url || `/runs/${job.job_id}/diff.jpg?t=${Date.now()}`;
      $("diffImg").style.display = "block";
    }
    (v.cells || []).forEach((c) => {
      const tr = document.createElement("tr");
      tr.innerHTML = `
        <td>${c.label || c.id}</td>
        <td>${c.z_mm ?? "-"}</td>
        <td>${Math.round((c.min_stroke_coverage ?? c.coverage) * 100)}%</td>
        <td>${c.max_gap_mm ?? "-"}</td>
        <td>${c.line_width_mm ?? "-"}</td>
        <td class="${c.connected ? "ok-txt" : "bad-txt"}">${c.connected ? "连通 PASS" : "断墨 FAIL"}</td>`;
      tbody.appendChild(tr);
    });
    const recBar = $("zRecommendBar");
    if (job.job_type === "z_ladder" && v.scored) {
      api("POST", "/calibrate/recommend-z", { job_id: job.job_id }).then((rec) => {
        if (rec.ok && rec.recommended_z_mm != null) {
          recommendedZVal = rec.recommended_z_mm;
          $("zRecommendText").textContent = `🎯 ${rec.rationale}`;
          recBar.style.display = "flex";
        } else {
          recBar.style.display = "none";
        }
      }).catch(() => { recBar.style.display = "none"; });
    } else {
      recBar.style.display = "none";
    }
  }

  $("btnApplyRecZ").addEventListener("click", async () => {
    if (recommendedZVal == null) return;
    try {
      await api("PUT", "/profiles/machine", { default_z_mm: recommendedZVal });
      $("cfgZDef").value = recommendedZVal;
      $("defZ").value = recommendedZVal;
      $("gridZ").value = recommendedZVal;
      toast(`已将推荐落笔深度 Z=${recommendedZVal} mm 保存到机台配置！`);
    } catch (e) { toast(e.message, true); }
  });

  $("btnCapture").addEventListener("click", async () => {
    try {
      const res = await api("POST", "/capture", {});
      const c = res.capture;
      latestCameraUrl = c.preview_url;
      $("captureImg").src = c.preview_url;
      $("captureMeta").innerHTML =
        `分辨率 ${c.resolution.join("×")} · 清晰度 ${c.quality.blur_laplacian_var} · ArUco 匹配 <b>${c.markers_matched}</b> 个 (${c.matched_ids.join(",")}) · 冗余 ${c.redundancy} · 误差 ${c.error_mm ?? "-"}mm · ${c.ready_for_vision_eval ? '<span class="ok-txt">可评分</span>' : '<span class="bad-txt">' + (c.reason || "未就绪") + "</span>"}`;
      logJson(c);
      if ($("chkShowCameraBg").checked) renderCanvas();
    } catch (e) { toast(e.message, true); }
  });

  // ==================== SETTINGS PANEL ====================
  function renderMarkersTable(markersObj) {
    const tbody = $("markersTableBody");
    tbody.innerHTML = "";
    Object.entries(markersObj || {}).sort((a, b) => Number(a[0]) - Number(b[0])).forEach(([mid, xy]) => {
      appendMarkerRow(mid, xy[0], xy[1]);
    });
  }

  function appendMarkerRow(mid = "", x = 10, y = 20) {
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <td><input class="mk-id" type="number" value="${mid}" style="width:72px;" /></td>
      <td><input class="mk-x" type="number" step="0.1" value="${x}" style="width:90px;" /></td>
      <td><input class="mk-y" type="number" step="0.1" value="${y}" style="width:90px;" /></td>
      <td><button class="small mk-del">删除</button></td>`;
    tr.querySelector(".mk-del").addEventListener("click", () => tr.remove());
    $("markersTableBody").appendChild(tr);
  }

  $("btnAddMarkerRow").addEventListener("click", () => appendMarkerRow("", 10, 20));

  async function loadProfiles() {
    const res = await api("GET", "/profiles");
    const m = res.machine;
    const v = res.vision;
    activeEnvelope = res.active_envelope || activeEnvelope;
    bedMarkers = v.bed_markers_mm || {};
    penProfiles = res.pens || {};
    calibrationOverlay = res.calibration_overlay || null;
    paperPresets = {};
    (res.paper_presets || []).forEach((p) => { paperPresets[p.preset] = p; });
    fillPenCfgForm($("cfgPenSelect") ? $("cfgPenSelect").value : "pen_1_black");

    $("cfgMachineName").value = m.machine_name || "";
    const portSel = $("cfgSerialPort");
    portSel.innerHTML = `<option value="">（留空 — 安全仿真 Mock 模式）</option>`;
    (res.serial_ports || []).forEach((p) => {
      const opt = document.createElement("option");
      opt.value = p.device;
      opt.textContent = `${p.device} — ${p.description}`;
      portSel.appendChild(opt);
    });
    if (m.serial_port && ![...portSel.options].some((o) => o.value === m.serial_port)) {
      const opt = document.createElement("option");
      opt.value = m.serial_port;
      opt.textContent = `${m.serial_port}（已配置）`;
      portSel.appendChild(opt);
    }
    portSel.value = m.serial_port || "";
    $("cfgBaudrate").value = m.baudrate;
    $("cfgZMax").value = m.z_max_mm;
    $("cfgZDef").value = m.default_z_mm;
    $("cfgMaxFeed").value = m.max_feed_mm_min;
    $("cfgClipY").value = m.clip_y_page_min_mm;
    $("cfgXMin").value = m.x_min_mm;
    $("cfgXMax").value = m.x_max_mm;
    $("cfgYMin").value = m.y_min_mm;
    $("cfgYMax").value = m.y_max_mm;
    $("defZ").placeholder = `继承机台默认 (${m.default_z_mm} mm)`;
    $("gridZ").placeholder = `继承机台默认 (${m.default_z_mm} mm)`;
    $("jobFeed").placeholder = `继承机台默认 (${m.default_feed_mm_min} mm/min)`;
    if ($("zLevels").value.trim() === "") {
      const z0 = Number(m.default_z_mm) || 2.5;
      const zmax = Number(m.z_max_mm) || 8.5;
      const levels = [z0 - 0.2, z0, Math.min(zmax, z0 + 0.2)].map((v) => Math.max(0.2, Math.round(v * 100) / 100));
      $("zLevels").placeholder = `例如 ${levels.join(", ")}`;
    }

    $("cfgCamMode").value = v.camera_mode || "mock";
    $("cfgUsbIndex").value = v.usb_index ?? 0;
    if ($("cfgCamRotate")) $("cfgCamRotate").value = String(v.camera_rotate_deg ?? 0);
    $("cfgCamUrl").value = v.camera_url || "";
    $("cfgMinMarkers").value = v.min_markers ?? 5;
    $("cfgMaxReproj").value = v.max_reproj_mm ?? 1.8;
    $("cfgMaxGap").value = v.max_gap_mm ?? 2.5;
    $("cfgInkThresh").value = v.ink_diff_threshold ?? 20;
    renderMarkersTable(v.bed_markers_mm);
    renderCanvas();
  }

  $("btnSaveMachineCfg").addEventListener("click", async () => {
    try {
      const body = {
        machine_name: $("cfgMachineName").value,
        serial_port: $("cfgSerialPort").value,
        baudrate: parseInt($("cfgBaudrate").value, 10),
        z_max_mm: parseFloat($("cfgZMax").value),
        default_z_mm: parseFloat($("cfgZDef").value),
        max_feed_mm_min: parseFloat($("cfgMaxFeed").value),
        clip_y_page_min_mm: parseFloat($("cfgClipY").value),
        x_min_mm: parseFloat($("cfgXMin").value),
        x_max_mm: parseFloat($("cfgXMax").value),
        y_min_mm: parseFloat($("cfgYMin").value),
        y_max_mm: parseFloat($("cfgYMax").value),
      };
      const res = await api("PUT", "/profiles/machine", body);
      activeEnvelope = res.active_envelope;
      renderCanvas();
      toast("机台配置已保存并生效！");
    } catch (e) { toast(e.message, true); }
  });

  $("btnSaveVisionCfg").addEventListener("click", async () => {
    try {
      const markers = {};
      $("markersTableBody").querySelectorAll("tr").forEach((tr) => {
        const id = tr.querySelector(".mk-id").value.trim();
        const x = parseFloat(tr.querySelector(".mk-x").value);
        const y = parseFloat(tr.querySelector(".mk-y").value);
        if (id !== "" && !Number.isNaN(x) && !Number.isNaN(y)) markers[id] = [x, y];
      });
      const body = {
        camera_mode: $("cfgCamMode").value,
        usb_index: parseInt($("cfgUsbIndex").value, 10) || 0,
        camera_rotate_deg: $("cfgCamRotate") ? (parseInt($("cfgCamRotate").value, 10) || 0) : 0,
        camera_url: $("cfgCamUrl").value.trim(),
        min_markers: parseInt($("cfgMinMarkers").value, 10) || 5,
        max_reproj_mm: parseFloat($("cfgMaxReproj").value) || 1.8,
        max_gap_mm: parseFloat($("cfgMaxGap").value) || 2.5,
        ink_diff_threshold: parseInt($("cfgInkThresh").value, 10) || 20,
        bed_markers_mm: markers,
      };
      const res = await api("PUT", "/profiles/vision", body);
      bedMarkers = res.vision.bed_markers_mm;
      renderCanvas();
      refreshStatus();
      toast(`视觉配置已保存，当前相机：${res.camera.label}`);
    } catch (e) { toast(e.message, true); }
  });

  if ($("btnApply1224Markers")) {
    $("btnApply1224Markers").addEventListener("click", async () => {
      try {
        const res = await api("POST", "/calibration-overlay/apply-markers", { switch_to_ip_webcam: false });
        await loadProfiles();
        toast(`已从本地标定文件导入 ${res.markers_count} 枚周边 ArUco 码与 ${res.camera_rotate_deg}° 旋转！切到手机 IP Webcam 后点保存即可实拍。`);
      } catch (e) { toast(e.message, true); }
    });
  }

  function fillPenCfgForm(pid) {
    const p = penProfiles[pid];
    if (!p || !$("penCfgLabel")) return;
    $("penCfgLabel").value = p.label || pid;
    $("penCfgType").value = p.pen_type || "gel";
    $("penCfgZApp").value = p.z_approach_mm ?? 0.0;
    $("penCfgZDown").value = p.z_down_mm ?? 2.5;
    $("penCfgZMax").value = p.z_max_mm ?? 8.5;
    $("penCfgFeed").value = p.feed_mm_min ?? 1200;
    $("penCfgDx").value = p.offset_dx_mm ?? 0.0;
    $("penCfgDy").value = p.offset_dy_mm ?? 0.0;
    $("penCfgPauseMm").value = p.pause_every_mm ?? 0.0;
    $("penCfgHatch").value = p.min_hatch_spacing_mm ?? 0.8;
  }

  $("cfgPenSelect").addEventListener("change", () => fillPenCfgForm($("cfgPenSelect").value));

  $("btnSavePenCfg").addEventListener("click", async () => {
    try {
      const pid = $("cfgPenSelect").value;
      const body = {};
      body[pid] = {
        label: $("penCfgLabel").value.trim(),
        pen_type: $("penCfgType").value.trim() || "gel",
        z_approach_mm: parseFloat($("penCfgZApp").value) || 0.0,
        z_down_mm: parseFloat($("penCfgZDown").value),
        z_max_mm: parseFloat($("penCfgZMax").value),
        feed_mm_min: parseFloat($("penCfgFeed").value),
        offset_dx_mm: parseFloat($("penCfgDx").value) || 0.0,
        offset_dy_mm: parseFloat($("penCfgDy").value) || 0.0,
        pause_every_mm: parseFloat($("penCfgPauseMm").value) || 0.0,
        min_hatch_spacing_mm: parseFloat($("penCfgHatch").value) || 0.8,
      };
      const res = await api("PUT", "/profiles/pens", body);
      penProfiles = res.pens || penProfiles;
      toast(`笔档 ${pid} 已保存（Verification Epoch #${res.verification_epoch}）！`);
      refreshStatus();
    } catch (e) { toast(e.message, true); }
  });

  $("btnParkPenSwap").addEventListener("click", async () => {
    try {
      const target = $("swapTargetPen").value;
      const res = await api("POST", "/pens/park-swap", { target_pen_id: target });
      logJson(res);
      toast(`已确认抬笔静止于安全换笔位（不发 $H），请更换为 ${target}`);
      refreshStatus();
    } catch (e) { toast(e.message, true); }
  });

  $("btnConfirmPenSwap").addEventListener("click", async () => {
    try {
      const target = $("swapTargetPen").value;
      const res = await api("POST", "/pens/confirm-swap", {
        active_pen_id: target,
        pen_mounted_confirmed: true,
        z_rechecked_confirmed: true,
      });
      logJson(res);
      toast(`已确认切换笔档为 ${target}（旧授权已失效，Epoch #${res.verification_epoch}）`);
      refreshStatus();
    } catch (e) { toast(e.message, true); }
  });

  function _parseTwoPts(str) {
    return str.split(";").map((pair) => pair.trim().split(",").map((v) => parseFloat(v.trim())));
  }

  $("btnCalcSwapOffset").addEventListener("click", async () => {
    try {
      const refPts = _parseTwoPts($("swapRefPts").value);
      const measPts = _parseTwoPts($("swapMeasPts").value);
      const target = $("swapTargetPen").value;
      const res = await api("POST", "/pens/compute-offset", {
        ref_pts_mm: refPts,
        measured_pts_mm: measPts,
        apply_to_pen_id: target,
      });
      logJson(res);
      if (res.ok) {
        await loadProfiles();
        toast(res.reason);
      } else {
        toast(res.reason || "双十字偏差超限，请重夹笔具", true);
      }
    } catch (e) { toast(e.message, true); }
  });

  $("btnVerifyStartup").addEventListener("click", async () => {
    try {
      const res = await api("POST", "/verify-startup", {
        origin_confirmed: true, z_ref_confirmed: true, transform_confirmed: true,
      });
      logJson(res);
      toast("实机原点探测校验通过！已解锁编译与运行。");
      refreshStatus();
    } catch (e) { toast(e.message, true); }
  });

  // ==================== BOOTSTRAP ====================
  (async () => {
    await loadProfiles();
    await loadLayoutList();
    await refreshStatus();
    setInterval(refreshStatus, 2500);
  })();
})();
