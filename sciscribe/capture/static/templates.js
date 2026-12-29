// sciscribe rectangle template editor (UI-020, contract section 4).
// Draw writable boxes on a page (optionally over a rectified photo of a printed form) in millimetres,
// save/load them as reusable template JSON through /api/v1/templates and preview the real server layout of
// per-box texts through POST /api/v1/render. Canvas drawing, DOM built with createElement/textContent only
// (never from HTML strings), no external resources.

const DEFAULT_PAGE = { w: 210, h: 297 };
const DEFAULT_PITCH_MM = 9.0; // ruled pitch of the A4_lab page preset
const MIN_BOX_W_MM = 5; // server: w_mm >= 5
const MIN_BOX_H_MM = 2; // server: h_mm > 0 and at least one line_pitch_mm fits
const MIN_PITCH_MM = 2;
const MAX_PITCH_MM = 40;
const MAX_BOXES = 100;
const MAX_LABEL = 120;
const RULER_PX = 24;
const PAD_PX = 14;
const HANDLE_PX = 8;
const HIT_PX = 7;
const ACTUAL_SIZE_PX_PER_MM = 96 / 25.4;
const STORAGE_KEY = 'sciscribe.templateEditor.v1';
const NAME_RE = /^[A-Za-z0-9_-]{1,64}$/;
const ID_RE = /^[A-Za-z0-9_-]{1,64}$/;
const HANDLES = ['nw', 'n', 'ne', 'e', 'se', 's', 'sw', 'w'];
const HANDLE_PRIORITY = ['nw', 'ne', 'se', 'sw', 'n', 'e', 's', 'w'];
const CURSORS = {
  nw: 'nwse-resize', se: 'nwse-resize', ne: 'nesw-resize', sw: 'nesw-resize',
  n: 'ns-resize', s: 'ns-resize', e: 'ew-resize', w: 'ew-resize',
};
const PAGE_PRESET_FOR_SIZE = { '210x297': 'A4_lab', '148x210': 'A5_lab_pad', '168x210': 'notebook_168x210' };

const $ = (id) => document.getElementById(id);
const token = new URLSearchParams(window.location.search).get('token') || '';
const canvas = $('canvas');
const ctx = canvas.getContext('2d');

const state = {
  page: { w: DEFAULT_PAGE.w, h: DEFAULT_PAGE.h },
  boxes: [],
  selected: -1,
  bg: null, // { image, width, height, name }
  bgOpacity: 1,
  overlay: null, // { image, wMm, hMm } - last render preview, drawn with multiply blending
  zoom: 0, // 0 = fit the window, otherwise CSS px per mm
  scale: 2,
  snap: 1,
  showPitch: true,
  showGrid: true,
  texts: {}, // box id -> markdown for the overprint preview
  renderPageTouched: false,
};
const view = { ox: RULER_PX + PAD_PX, oy: RULER_PX + PAD_PX, cssW: 0, cssH: 0, dpr: 1 };

let drag = null;
let hover = null;
let undoStack = [];
let redoStack = [];
let lastCommitted = '';
let previewUrl = '';
let toastTimer = 0;
let persistTimer = 0;
let textsSignature = null;
let layoutPending = false;

// ------------------------------------------------------------------ small helpers
function r1(v) {
  return Math.round(v * 10) / 10;
}

function fmt1(v) {
  return r1(v).toFixed(1);
}

function clamp(v, lo, hi) {
  return Math.min(hi, Math.max(lo, v));
}

function num(v, fallback) {
  const n = typeof v === 'number' ? v : parseFloat(v);
  return isFinite(n) ? n : fallback;
}

function snapValue(v) {
  return state.snap > 0 ? Math.round(v / state.snap) * state.snap : v;
}

function clearChildren(el) {
  while (el.firstChild) {
    el.removeChild(el.firstChild);
  }
}

function toast(text, kind) {
  const el = $('toast');
  el.textContent = text;
  el.className = 'toast' + (kind ? ' ' + kind : '');
  el.hidden = false;
  window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => {
    el.hidden = true;
  }, kind === 'bad' ? 7000 : 3500);
}

function setRenderStatus(text, kind) {
  const el = $('render-status');
  el.textContent = text || '';
  el.className = 'status' + (kind ? ' ' + kind : '');
}

function selectedBox() {
  return state.selected >= 0 && state.selected < state.boxes.length ? state.boxes[state.selected] : null;
}

function uniqueId(taken) {
  const used = taken || {};
  if (!taken) {
    state.boxes.forEach((b) => {
      used[b.id] = true;
    });
  }
  let n = 1;
  while (used['box' + n]) {
    n += 1;
  }
  return 'box' + n;
}

// Keep a box inside the page with sane sizes (0.1 mm precision); returns true when something changed.
function fitBox(box, pw, ph) {
  const before = JSON.stringify(box);
  box.w_mm = r1(clamp(box.w_mm, MIN_BOX_W_MM, pw));
  box.h_mm = r1(clamp(box.h_mm, MIN_BOX_H_MM, ph));
  box.x_mm = r1(clamp(box.x_mm, 0, pw - box.w_mm));
  box.y_mm = r1(clamp(box.y_mm, 0, ph - box.h_mm));
  box.line_pitch_mm = r1(clamp(box.line_pitch_mm, MIN_PITCH_MM, MAX_PITCH_MM));
  return JSON.stringify(box) !== before;
}

// ------------------------------------------------------------------ template model
function currentTemplate() {
  return {
    name: $('tpl-name').value.trim(),
    page_mm: [r1(state.page.w), r1(state.page.h)],
    boxes: state.boxes.map((b) => ({
      id: b.id,
      label: b.label,
      x_mm: r1(b.x_mm),
      y_mm: r1(b.y_mm),
      w_mm: r1(b.w_mm),
      h_mm: r1(b.h_mm),
      line_pitch_mm: r1(b.line_pitch_mm),
    })),
  };
}

// Same rules as the server's validate_template (sciscribe.capture.templates): problems in Chinese, empty = valid.
function templateProblems(tpl, needName) {
  const out = [];
  if (needName && !NAME_RE.test(tpl.name)) {
    out.push('模板名只能包含字母、数字、_ 或 -（1–64 位）');
  }
  if (!tpl.boxes.length) {
    out.push('模板至少需要一个框');
  }
  if (tpl.boxes.length > MAX_BOXES) {
    out.push('框太多（最多 ' + MAX_BOXES + ' 个）');
  }
  const pw = tpl.page_mm[0];
  const ph = tpl.page_mm[1];
  tpl.boxes.forEach((b) => {
    if (b.w_mm < MIN_BOX_W_MM || b.h_mm <= 0) {
      out.push('框 ' + b.id + '：宽至少 ' + MIN_BOX_W_MM + ' mm');
    }
    if (b.x_mm < 0 || b.y_mm < 0 || b.x_mm + b.w_mm > pw + 1e-6 || b.y_mm + b.h_mm > ph + 1e-6) {
      out.push('框 ' + b.id + ' 超出纸张');
    }
    if (b.line_pitch_mm < MIN_PITCH_MM || b.line_pitch_mm > MAX_PITCH_MM) {
      out.push('框 ' + b.id + '：行距需在 ' + MIN_PITCH_MM + '–' + MAX_PITCH_MM + ' mm 之间');
    } else if (b.line_pitch_mm > b.h_mm + 1e-6) {
      out.push('框 ' + b.id + '：高 ' + fmt1(b.h_mm) + ' mm 放不下一行（行距 ' + fmt1(b.line_pitch_mm) + ' mm）');
    }
    if (b.label.length > MAX_LABEL) {
      out.push('框 ' + b.id + '：标签最多 ' + MAX_LABEL + ' 个字符');
    }
  });
  return out;
}

function boxIsValid(b) {
  return b.w_mm >= MIN_BOX_W_MM && b.line_pitch_mm >= MIN_PITCH_MM && b.line_pitch_mm <= MAX_PITCH_MM
    && b.line_pitch_mm <= b.h_mm + 1e-6;
}

function normalizeTemplate(raw) {
  let t = raw;
  if (t && typeof t === 'object' && t.template && typeof t.template === 'object') {
    t = t.template; // {"ok": true, "template": {...}}
  }
  if (!t || typeof t !== 'object' || Array.isArray(t)) {
    throw new Error('不是模板 JSON 对象');
  }
  let w = DEFAULT_PAGE.w;
  let h = DEFAULT_PAGE.h;
  const pm = t.page_mm;
  if (Array.isArray(pm) && pm.length >= 2) {
    w = num(pm[0], NaN);
    h = num(pm[1], NaN);
  } else if (pm && typeof pm === 'object') {
    w = num(pm.w !== undefined ? pm.w : pm.width, NaN);
    h = num(pm.h !== undefined ? pm.h : pm.height, NaN);
  }
  if (!(w >= 20 && w <= 1000 && h >= 20 && h <= 1000)) {
    throw new Error('page_mm 无效：' + JSON.stringify(pm));
  }
  const fixes = [];
  const used = {};
  const boxes = [];
  const list = Array.isArray(t.boxes) ? t.boxes : [];
  list.forEach((b, i) => {
    if (!b || typeof b !== 'object') {
      fixes.push('第 ' + (i + 1) + ' 个框不是对象，已忽略');
      return;
    }
    let id = b.id !== undefined && b.id !== null ? String(b.id) : '';
    if (!ID_RE.test(id) || used[id]) {
      const fresh = uniqueId(used);
      fixes.push('框 id “' + id + '” 无效或重复，已改为 ' + fresh);
      id = fresh;
    }
    used[id] = true;
    const box = {
      id,
      label: b.label !== undefined && b.label !== null ? String(b.label).slice(0, MAX_LABEL) : '',
      x_mm: num(b.x_mm, 0),
      y_mm: num(b.y_mm, 0),
      w_mm: num(b.w_mm, 20),
      h_mm: num(b.h_mm, 10),
      line_pitch_mm: num(b.line_pitch_mm, DEFAULT_PITCH_MM),
    };
    if (fitBox(box, w, h)) {
      fixes.push('框 ' + id + ' 超出纸张或尺寸无效，已收进纸内');
    }
    boxes.push(box);
  });
  return { name: typeof t.name === 'string' ? t.name : '', page: { w: r1(w), h: r1(h) }, boxes, fixes };
}

function applyTemplate(tpl) {
  state.page = { w: tpl.page.w, h: tpl.page.h };
  state.boxes = tpl.boxes;
  state.selected = -1;
  $('tpl-name').value = tpl.name;
  syncPageInputs();
  autoRenderPage();
}

function snapshot() {
  return JSON.stringify({ page: state.page, boxes: state.boxes, name: $('tpl-name').value });
}

function restore(json) {
  const data = JSON.parse(json);
  state.page = data.page;
  state.boxes = data.boxes;
  $('tpl-name').value = data.name;
  if (state.selected >= state.boxes.length) {
    state.selected = -1;
  }
  syncPageInputs();
}

function persist() {
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify({ template: currentTemplate(), texts: state.texts }));
  } catch (err) {
    // private mode or quota: the editor keeps working without autosave
  }
}

function persistSoon() {
  window.clearTimeout(persistTimer);
  persistTimer = window.setTimeout(persist, 400);
}

function loadPersisted() {
  let raw = null;
  try {
    raw = window.localStorage.getItem(STORAGE_KEY);
  } catch (err) {
    raw = null;
  }
  if (!raw) {
    return;
  }
  try {
    const data = JSON.parse(raw);
    applyTemplate(normalizeTemplate(data.template));
    if (data.texts && typeof data.texts === 'object') {
      Object.keys(data.texts).forEach((k) => {
        if (typeof data.texts[k] === 'string') {
          state.texts[k] = data.texts[k];
        }
      });
    }
  } catch (err) {
    // stale or foreign data: start empty
  }
}

function updateUndoButtons() {
  $('undo').disabled = undoStack.length === 0;
  $('redo').disabled = redoStack.length === 0;
}

// Fold the current state into the undo history (call after a finished edit) and refresh the panels.
function commit(forceForm) {
  const now = snapshot();
  if (now !== lastCommitted) {
    undoStack.push(lastCommitted);
    if (undoStack.length > 100) {
      undoStack.shift();
    }
    redoStack = [];
    lastCommitted = now;
    persist();
  }
  updateUndoButtons();
  refreshAll(forceForm);
}

function undo() {
  commit(false);
  if (!undoStack.length) {
    return;
  }
  redoStack.push(lastCommitted);
  lastCommitted = undoStack.pop();
  restore(lastCommitted);
  persist();
  updateUndoButtons();
  layoutCanvas();
  refreshAll(true);
}

function redo() {
  if (!redoStack.length) {
    return;
  }
  undoStack.push(lastCommitted);
  lastCommitted = redoStack.pop();
  restore(lastCommitted);
  persist();
  updateUndoButtons();
  layoutCanvas();
  refreshAll(true);
}

// ------------------------------------------------------------------ page and background
function syncPageInputs() {
  $('page-w').value = fmt1(state.page.w);
  $('page-h').value = fmt1(state.page.h);
  const key = Math.round(state.page.w) + 'x' + Math.round(state.page.h);
  const exact = r1(state.page.w) === Math.round(state.page.w) && r1(state.page.h) === Math.round(state.page.h);
  const select = $('page-size');
  const known = exact && Array.prototype.some.call(select.options, (o) => o.value === key);
  select.value = known ? key : 'custom';
}

function autoRenderPage() {
  if (state.renderPageTouched) {
    return;
  }
  const key = Math.round(state.page.w) + 'x' + Math.round(state.page.h);
  const preset = PAGE_PRESET_FOR_SIZE[key] || 'A4_lab';
  const select = $('render-page');
  if (Array.prototype.some.call(select.options, (o) => o.value === preset)) {
    select.value = preset;
  }
}

function setPage(w, h) {
  if (!(w >= 20 && w <= 1000 && h >= 20 && h <= 1000)) {
    toast('纸张尺寸需在 20–1000 mm 之间。', 'bad');
    syncPageInputs();
    return;
  }
  state.page = { w: r1(w), h: r1(h) };
  let moved = 0;
  state.boxes.forEach((b) => {
    if (fitBox(b, state.page.w, state.page.h)) {
      moved += 1;
    }
  });
  if (moved) {
    toast(moved + ' 个框超出新纸张，已收进纸内。', '');
  }
  syncPageInputs();
  autoRenderPage();
  commit(true);
  layoutCanvas();
  describeBackground();
}

function describeBackground() {
  const info = $('bg-info');
  if (!state.bg) {
    info.textContent = '未载入底图：空白纸张。';
    return;
  }
  const imgRatio = state.bg.width / Math.max(1, state.bg.height);
  const pageRatio = state.page.w / state.page.h;
  const pxPerMm = state.bg.width / state.page.w;
  let text = '底图：' + state.bg.name + '（' + state.bg.width + '×' + state.bg.height + ' 像素，约 '
    + pxPerMm.toFixed(1) + ' 像素/mm）已铺满纸张。';
  if (Math.abs(imgRatio / pageRatio - 1) > 0.02) {
    text += ' 注意：宽高比 ' + imgRatio.toFixed(3) + ' 与纸张 ' + pageRatio.toFixed(3)
      + ' 不一致，图像被拉伸；请确认它是矫正后的正射图、纸张尺寸选对了。';
  }
  info.textContent = text;
}

function loadImageFile(file) {
  if (typeof window.createImageBitmap === 'function') {
    return window.createImageBitmap(file).then((bmp) => ({ image: bmp, width: bmp.width, height: bmp.height }));
  }
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(file);
    const img = new Image();
    img.onload = () => resolve({ image: img, width: img.naturalWidth, height: img.naturalHeight });
    img.onerror = () => {
      URL.revokeObjectURL(url);
      reject(new Error('浏览器无法解码这张图片'));
    };
    img.src = url;
  });
}

async function onBackgroundFile() {
  const input = $('bg-file');
  const file = input.files && input.files[0] ? input.files[0] : null;
  if (!file) {
    return;
  }
  try {
    const loaded = await loadImageFile(file);
    if (state.bg && state.bg.image && typeof state.bg.image.close === 'function') {
      state.bg.image.close();
    }
    state.bg = { image: loaded.image, width: loaded.width, height: loaded.height, name: file.name };
    describeBackground();
    draw();
  } catch (err) {
    toast('载入底图失败：' + (err && err.message ? err.message : String(err)), 'bad');
  } finally {
    input.value = '';
  }
}

function clearBackground() {
  if (state.bg && state.bg.image && typeof state.bg.image.close === 'function') {
    state.bg.image.close();
  }
  state.bg = null;
  describeBackground();
  draw();
}

// ------------------------------------------------------------------ canvas geometry
function fitScale() {
  const wrap = $('canvas-wrap');
  const availW = Math.max(120, wrap.clientWidth - RULER_PX - 2 * PAD_PX - 2);
  const availH = Math.max(120, wrap.clientHeight - RULER_PX - 2 * PAD_PX - 2);
  return Math.max(0.5, Math.min(availW / state.page.w, availH / state.page.h));
}

function layoutCanvas() {
  state.scale = state.zoom > 0 ? state.zoom : fitScale();
  const s = state.scale;
  view.cssW = Math.ceil(RULER_PX + 2 * PAD_PX + state.page.w * s);
  view.cssH = Math.ceil(RULER_PX + 2 * PAD_PX + state.page.h * s);
  view.dpr = window.devicePixelRatio || 1;
  canvas.style.width = view.cssW + 'px';
  canvas.style.height = view.cssH + 'px';
  canvas.width = Math.round(view.cssW * view.dpr);
  canvas.height = Math.round(view.cssH * view.dpr);
  const percent = Math.round((s / ACTUAL_SIZE_PX_PER_MM) * 100) + '%';
  $('zoom-label').textContent = state.zoom > 0 ? percent : '适应窗口 · ' + percent;
  draw();
}

function scheduleLayout() {
  if (layoutPending) {
    return;
  }
  layoutPending = true;
  window.requestAnimationFrame(() => {
    layoutPending = false;
    if (state.zoom === 0) {
      layoutCanvas();
    }
  });
}

function setZoom(factor) {
  if (factor === 0) {
    state.zoom = 0;
  } else {
    state.zoom = clamp(state.scale * factor, 0.5, 16);
  }
  layoutCanvas();
}

function eventPoint(ev) {
  const rect = canvas.getBoundingClientRect();
  const px = (ev.clientX - rect.left) * (view.cssW / Math.max(1, rect.width));
  const py = (ev.clientY - rect.top) * (view.cssH / Math.max(1, rect.height));
  return { px, py, x: (px - view.ox) / state.scale, y: (py - view.oy) / state.scale };
}

function onPage(p) {
  return p.x >= 0 && p.y >= 0 && p.x <= state.page.w && p.y <= state.page.h;
}

function boxRectPx(b) {
  const s = state.scale;
  return { x: view.ox + b.x_mm * s, y: view.oy + b.y_mm * s, w: b.w_mm * s, h: b.h_mm * s };
}

function handlePoints(b) {
  const r = boxRectPx(b);
  const x1 = r.x + r.w;
  const y1 = r.y + r.h;
  const xm = r.x + r.w / 2;
  const ym = r.y + r.h / 2;
  return {
    nw: [r.x, r.y], n: [xm, r.y], ne: [x1, r.y], e: [x1, ym],
    se: [x1, y1], s: [xm, y1], sw: [r.x, y1], w: [r.x, ym],
  };
}

function inside(r, px, py) {
  return px >= r.x && px <= r.x + r.w && py >= r.y && py <= r.y + r.h;
}

function hitTest(px, py) {
  const sel = selectedBox();
  if (sel) {
    // nearest handle within reach; on small boxes the handles overlap, so corners win ties
    const pts = handlePoints(sel);
    let best = null;
    let bestDist = Infinity;
    HANDLE_PRIORITY.forEach((k) => {
      const p = pts[k];
      const d = Math.max(Math.abs(px - p[0]), Math.abs(py - p[1]));
      if (d <= HIT_PX && d < bestDist - 1e-9) {
        best = k;
        bestDist = d;
      }
    });
    if (best) {
      return { kind: 'handle', index: state.selected, handle: best };
    }
    if (inside(boxRectPx(sel), px, py)) {
      return { kind: 'box', index: state.selected };
    }
  }
  for (let i = state.boxes.length - 1; i >= 0; i -= 1) {
    if (inside(boxRectPx(state.boxes[i]), px, py)) {
      return { kind: 'box', index: i };
    }
  }
  return null;
}

// ------------------------------------------------------------------ drawing
function clipPage() {
  ctx.beginPath();
  ctx.rect(view.ox, view.oy, state.page.w * state.scale, state.page.h * state.scale);
  ctx.clip();
}

function drawGrid() {
  const s = state.scale;
  let minor = 1;
  if (s < 6) {
    minor = s * 5 >= 6 ? 5 : 10;
  }
  const major = minor === 10 ? 50 : 10;
  const minorPath = new Path2D();
  const majorPath = new Path2D();
  for (let mm = 0; mm <= state.page.w; mm += minor) {
    const x = Math.round(view.ox + mm * s) + 0.5;
    const path = mm % major === 0 ? majorPath : minorPath;
    path.moveTo(x, view.oy);
    path.lineTo(x, view.oy + state.page.h * s);
  }
  for (let mm = 0; mm <= state.page.h; mm += minor) {
    const y = Math.round(view.oy + mm * s) + 0.5;
    const path = mm % major === 0 ? majorPath : minorPath;
    path.moveTo(view.ox, y);
    path.lineTo(view.ox + state.page.w * s, y);
  }
  ctx.save();
  clipPage();
  ctx.lineWidth = 1;
  ctx.strokeStyle = 'rgba(37, 99, 235, 0.08)';
  ctx.stroke(minorPath);
  ctx.strokeStyle = 'rgba(37, 99, 235, 0.22)';
  ctx.stroke(majorPath);
  ctx.restore();
}

function drawOverlay() {
  const o = state.overlay;
  const s = state.scale;
  ctx.save();
  clipPage();
  // multiply: the preview's white paper disappears, its ink darkens the photo underneath
  ctx.globalCompositeOperation = 'multiply';
  ctx.drawImage(o.image, view.ox, view.oy, o.wMm * s, o.hMm * s);
  ctx.restore();
}

function drawBoxes() {
  const s = state.scale;
  ctx.save();
  clipPage();
  ctx.font = '12px system-ui, -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif';
  ctx.textBaseline = 'middle';
  state.boxes.forEach((b, i) => {
    const r = boxRectPx(b);
    const sel = i === state.selected;
    ctx.fillStyle = sel ? 'rgba(249, 115, 22, 0.10)' : 'rgba(37, 99, 235, 0.07)';
    ctx.fillRect(r.x, r.y, r.w, r.h);
    if (state.showPitch && b.line_pitch_mm * s >= 4) {
      const lines = new Path2D();
      for (let yy = b.line_pitch_mm; yy < b.h_mm - 0.05; yy += b.line_pitch_mm) {
        const py = Math.round(r.y + yy * s) + 0.5;
        lines.moveTo(r.x + 2, py);
        lines.lineTo(r.x + r.w - 2, py);
      }
      ctx.setLineDash([4, 3]);
      ctx.lineWidth = 1;
      ctx.strokeStyle = sel ? 'rgba(234, 88, 12, 0.45)' : 'rgba(37, 99, 235, 0.35)';
      ctx.stroke(lines);
      ctx.setLineDash([]);
    }
    const valid = boxIsValid(b);
    ctx.lineWidth = sel ? 2 : 1.5;
    ctx.strokeStyle = valid ? (sel ? '#ea580c' : '#2563eb') : '#dc2626';
    if (!valid) {
      ctx.setLineDash([5, 3]);
    }
    ctx.strokeRect(r.x, r.y, r.w, r.h);
    ctx.setLineDash([]);
    const tag = b.id + (b.label ? ' · ' + b.label : '');
    const tw = ctx.measureText(tag).width + 8;
    ctx.fillStyle = sel ? '#ea580c' : '#2563eb';
    ctx.fillRect(r.x, r.y, tw, 17);
    ctx.fillStyle = '#ffffff';
    ctx.fillText(tag, r.x + 4, r.y + 9);
    if (sel) {
      const dims = fmt1(b.w_mm) + ' × ' + fmt1(b.h_mm) + ' mm';
      const dw = ctx.measureText(dims).width + 8;
      ctx.fillStyle = 'rgba(234, 88, 12, 0.9)';
      ctx.fillRect(r.x + r.w - dw, r.y + r.h - 17, dw, 17);
      ctx.fillStyle = '#ffffff';
      ctx.fillText(dims, r.x + r.w - dw + 4, r.y + r.h - 8);
    }
  });
  ctx.restore();
  const sel = selectedBox();
  if (sel) {
    const pts = handlePoints(sel);
    ctx.lineWidth = 1.5;
    HANDLES.forEach((k) => {
      const p = pts[k];
      ctx.fillStyle = '#ffffff';
      ctx.strokeStyle = '#ea580c';
      ctx.fillRect(p[0] - HANDLE_PX / 2, p[1] - HANDLE_PX / 2, HANDLE_PX, HANDLE_PX);
      ctx.strokeRect(p[0] - HANDLE_PX / 2, p[1] - HANDLE_PX / 2, HANDLE_PX, HANDLE_PX);
    });
  }
}

function drawRubberBand(rect) {
  const s = state.scale;
  const x = view.ox + rect.x * s;
  const y = view.oy + rect.y * s;
  ctx.save();
  ctx.setLineDash([6, 4]);
  ctx.lineWidth = 1.5;
  ctx.strokeStyle = '#ea580c';
  ctx.fillStyle = 'rgba(249, 115, 22, 0.08)';
  ctx.fillRect(x, y, rect.w * s, rect.h * s);
  ctx.strokeRect(x, y, rect.w * s, rect.h * s);
  ctx.restore();
}

function drawRulers() {
  const s = state.scale;
  ctx.fillStyle = '#f8fafc';
  ctx.fillRect(0, 0, view.cssW, RULER_PX);
  ctx.fillRect(0, 0, RULER_PX, view.cssH);
  ctx.strokeStyle = '#cbd5e1';
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(0, RULER_PX - 0.5);
  ctx.lineTo(view.cssW, RULER_PX - 0.5);
  ctx.moveTo(RULER_PX - 0.5, 0);
  ctx.lineTo(RULER_PX - 0.5, view.cssH);
  ctx.stroke();

  let tick = 10;
  if (s >= 4) {
    tick = 1;
  } else if (s >= 1.2) {
    tick = 5;
  }
  const labelEvery = [10, 20, 50, 100, 200].find((step) => step * s >= 34) || 500;
  const ticks = new Path2D();
  ctx.font = '10px ui-monospace, "SFMono-Regular", Consolas, monospace';
  ctx.fillStyle = '#475569';
  ctx.textBaseline = 'top';
  for (let mm = 0; mm <= state.page.w; mm += tick) {
    const x = Math.round(view.ox + mm * s) + 0.5;
    let len = 3;
    if (mm % labelEvery === 0) {
      len = 10;
    } else if (mm % 5 === 0) {
      len = 6;
    }
    ticks.moveTo(x, RULER_PX);
    ticks.lineTo(x, RULER_PX - len);
    if (mm % labelEvery === 0) {
      ctx.fillText(String(mm), x + 2, 2);
    }
  }
  for (let mm = 0; mm <= state.page.h; mm += tick) {
    const y = Math.round(view.oy + mm * s) + 0.5;
    let len = 3;
    if (mm % labelEvery === 0) {
      len = 10;
    } else if (mm % 5 === 0) {
      len = 6;
    }
    ticks.moveTo(RULER_PX, y);
    ticks.lineTo(RULER_PX - len, y);
    if (mm % labelEvery === 0) {
      ctx.fillText(String(mm), 2, y + 2);
    }
  }
  ctx.strokeStyle = '#64748b';
  ctx.stroke(ticks);

  if (hover) {
    const hx = Math.round(view.ox + hover.x * s) + 0.5;
    const hy = Math.round(view.oy + hover.y * s) + 0.5;
    ctx.strokeStyle = '#ef4444';
    ctx.beginPath();
    ctx.moveTo(hx, 0);
    ctx.lineTo(hx, RULER_PX);
    ctx.moveTo(0, hy);
    ctx.lineTo(RULER_PX, hy);
    ctx.stroke();
  }
  ctx.fillStyle = '#e2e8f0';
  ctx.fillRect(0, 0, RULER_PX, RULER_PX);
  ctx.fillStyle = '#475569';
  ctx.fillText('mm', 3, 7);
}

function draw() {
  if (!ctx || !view.cssW) {
    return;
  }
  const s = state.scale;
  const pw = state.page.w * s;
  const ph = state.page.h * s;
  ctx.setTransform(view.dpr, 0, 0, view.dpr, 0, 0);
  ctx.globalAlpha = 1;
  ctx.globalCompositeOperation = 'source-over';
  ctx.fillStyle = '#dfe4ec';
  ctx.fillRect(0, 0, view.cssW, view.cssH);
  ctx.fillStyle = 'rgba(15, 23, 42, 0.18)';
  ctx.fillRect(view.ox + 3, view.oy + 3, pw, ph);
  ctx.fillStyle = '#ffffff';
  ctx.fillRect(view.ox, view.oy, pw, ph);
  if (state.bg) {
    ctx.save();
    ctx.globalAlpha = state.bgOpacity;
    ctx.drawImage(state.bg.image, view.ox, view.oy, pw, ph);
    ctx.restore();
  }
  if (state.showGrid) {
    drawGrid();
  }
  if (state.overlay && $('overlay').checked) {
    drawOverlay();
  }
  drawBoxes();
  if (drag && drag.mode === 'create' && drag.rect) {
    drawRubberBand(drag.rect);
  }
  ctx.strokeStyle = '#94a3b8';
  ctx.lineWidth = 1;
  ctx.strokeRect(view.ox - 0.5, view.oy - 0.5, pw + 1, ph + 1);
  drawRulers();
}

// ------------------------------------------------------------------ panels
function setFieldValue(el, value, force) {
  if (force || document.activeElement !== el) {
    el.value = value;
  }
}

function refreshForm(force) {
  const b = selectedBox();
  $('box-form').disabled = !b;
  $('box-hint').hidden = !!b;
  setFieldValue($('box-id'), b ? b.id : '', force);
  setFieldValue($('box-label'), b ? b.label : '', force);
  setFieldValue($('box-x'), b ? fmt1(b.x_mm) : '', force);
  setFieldValue($('box-y'), b ? fmt1(b.y_mm) : '', force);
  setFieldValue($('box-w'), b ? fmt1(b.w_mm) : '', force);
  setFieldValue($('box-h'), b ? fmt1(b.h_mm) : '', force);
  setFieldValue($('box-pitch'), b ? fmt1(b.line_pitch_mm) : '', force);
  if (force) {
    $('box-id').classList.remove('invalid');
    $('box-id').setCustomValidity('');
  }
}

function refreshList() {
  const list = $('box-list');
  clearChildren(list);
  state.boxes.forEach((b, i) => {
    const li = document.createElement('li');
    if (i === state.selected) {
      li.className = 'selected';
    }
    const pick = document.createElement('button');
    pick.type = 'button';
    pick.className = 'pick';
    pick.textContent = b.id + (b.label ? ' · ' + b.label : '') + '（' + fmt1(b.w_mm) + '×' + fmt1(b.h_mm) + ' mm）';
    pick.title = 'x ' + fmt1(b.x_mm) + ' mm, y ' + fmt1(b.y_mm) + ' mm, 行距 ' + fmt1(b.line_pitch_mm) + ' mm'
      + (boxIsValid(b) ? '' : '（无效：' + templateProblems({ name: 'x', page_mm: [state.page.w, state.page.h], boxes: [b] }, false).join('；') + '）');
    if (!boxIsValid(b)) {
      pick.textContent = '⚠ ' + pick.textContent;
    }
    pick.addEventListener('click', () => {
      select(i);
      canvas.focus();
    });
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'remove';
    remove.textContent = '×';
    remove.setAttribute('aria-label', '删除框 ' + b.id);
    remove.addEventListener('click', () => deleteBox(i));
    li.appendChild(pick);
    li.appendChild(remove);
    list.appendChild(li);
  });
  $('box-count').textContent = String(state.boxes.length);
}

function refreshTexts() {
  const signature = state.boxes.map((b) => b.id + '\u0001' + b.label).join('\u0002');
  if (signature === textsSignature) {
    return;
  }
  textsSignature = signature;
  const wrap = $('box-texts');
  clearChildren(wrap);
  if (!state.boxes.length) {
    const p = document.createElement('p');
    p.className = 'muted';
    p.textContent = '先在画布上画框，再为每个框填写要套打的文字。';
    wrap.appendChild(p);
    return;
  }
  state.boxes.forEach((b) => {
    const label = document.createElement('label');
    label.className = 'field';
    const span = document.createElement('span');
    span.textContent = b.id + (b.label ? ' · ' + b.label : '');
    const area = document.createElement('textarea');
    area.rows = 3;
    area.spellcheck = false;
    area.placeholder = '支持 Markdown、$公式$ 与 \\ce{化学式}';
    area.value = state.texts[b.id] || '';
    area.addEventListener('input', () => {
      state.texts[b.id] = area.value;
      persistSoon();
    });
    label.appendChild(span);
    label.appendChild(area);
    wrap.appendChild(label);
  });
}

function refreshAll(forceForm) {
  refreshForm(forceForm);
  refreshList();
  refreshTexts();
  draw();
}

function select(index) {
  state.selected = index >= 0 && index < state.boxes.length ? index : -1;
  refreshForm(true);
  refreshList();
  draw();
}

function deleteBox(index) {
  if (index < 0 || index >= state.boxes.length) {
    return;
  }
  state.boxes.splice(index, 1);
  state.selected = -1;
  commit(true);
}

// ------------------------------------------------------------------ pointer and keyboard editing
function resizeBox(b, start, handle, p) {
  let x0 = start.x_mm;
  let y0 = start.y_mm;
  let x1 = start.x_mm + start.w_mm;
  let y1 = start.y_mm + start.h_mm;
  const sx = snapValue(p.x);
  const sy = snapValue(p.y);
  if (handle.indexOf('w') >= 0) {
    x0 = clamp(sx, 0, x1 - MIN_BOX_W_MM);
  }
  if (handle.indexOf('e') >= 0) {
    x1 = clamp(sx, x0 + MIN_BOX_W_MM, state.page.w);
  }
  if (handle.indexOf('n') >= 0) {
    y0 = clamp(sy, 0, y1 - MIN_BOX_H_MM);
  }
  if (handle.indexOf('s') >= 0) {
    y1 = clamp(sy, y0 + MIN_BOX_H_MM, state.page.h);
  }
  b.x_mm = r1(x0);
  b.y_mm = r1(y0);
  b.w_mm = r1(x1 - x0);
  b.h_mm = r1(y1 - y0);
}

function showCursor(p) {
  const el = $('cursor-pos');
  if (drag && drag.mode === 'create' && drag.rect) {
    el.textContent = '新框 ' + fmt1(drag.rect.w) + ' × ' + fmt1(drag.rect.h) + ' mm';
  } else if (onPage(p)) {
    el.textContent = 'x ' + fmt1(p.x) + '  y ' + fmt1(p.y) + ' mm';
  } else {
    el.textContent = 'x —  y — mm';
  }
}

function onPointerDown(ev) {
  if (ev.button !== 0) {
    return;
  }
  canvas.focus();
  const p = eventPoint(ev);
  const hit = hitTest(p.px, p.py);
  if (hit && hit.kind === 'handle') {
    const b = state.boxes[hit.index];
    drag = { mode: 'resize', index: hit.index, handle: hit.handle, start: Object.assign({}, b) };
  } else if (hit && hit.kind === 'box') {
    if (hit.index !== state.selected) {
      select(hit.index);
    }
    const b = state.boxes[hit.index];
    drag = { mode: 'move', index: hit.index, dx: p.x - b.x_mm, dy: p.y - b.y_mm };
  } else {
    if (state.selected >= 0) {
      select(-1);
    }
    if (onPage(p)) {
      drag = {
        mode: 'create',
        ax: r1(clamp(snapValue(p.x), 0, state.page.w)),
        ay: r1(clamp(snapValue(p.y), 0, state.page.h)),
        rect: null,
      };
    }
  }
  if (drag) {
    canvas.setPointerCapture(ev.pointerId);
    ev.preventDefault();
  }
  draw();
}

function onPointerMove(ev) {
  const p = eventPoint(ev);
  hover = onPage(p) ? { x: p.x, y: p.y } : null;
  if (!drag) {
    const hit = hitTest(p.px, p.py);
    if (hit && hit.kind === 'handle') {
      canvas.style.cursor = CURSORS[hit.handle];
    } else if (hit) {
      canvas.style.cursor = 'move';
    } else {
      canvas.style.cursor = hover ? 'crosshair' : 'default';
    }
    showCursor(p);
    draw();
    return;
  }
  if (drag.mode === 'create') {
    const bx = r1(clamp(snapValue(p.x), 0, state.page.w));
    const by = r1(clamp(snapValue(p.y), 0, state.page.h));
    drag.rect = {
      x: Math.min(drag.ax, bx),
      y: Math.min(drag.ay, by),
      w: r1(Math.abs(bx - drag.ax)),
      h: r1(Math.abs(by - drag.ay)),
    };
  } else if (drag.mode === 'move') {
    const b = state.boxes[drag.index];
    b.x_mm = r1(clamp(snapValue(p.x - drag.dx), 0, state.page.w - b.w_mm));
    b.y_mm = r1(clamp(snapValue(p.y - drag.dy), 0, state.page.h - b.h_mm));
    refreshForm(false);
  } else if (drag.mode === 'resize') {
    resizeBox(state.boxes[drag.index], drag.start, drag.handle, p);
    refreshForm(false);
  }
  showCursor(p);
  draw();
}

function finishDrag(ev, cancelled) {
  if (!drag) {
    return;
  }
  if (ev && canvas.hasPointerCapture && canvas.hasPointerCapture(ev.pointerId)) {
    canvas.releasePointerCapture(ev.pointerId);
  }
  const d = drag;
  drag = null;
  if (cancelled) {
    restore(lastCommitted);
    refreshAll(true);
    return;
  }
  if (d.mode === 'create') {
    const r = d.rect;
    if (r && r.w >= MIN_BOX_W_MM && r.h >= MIN_BOX_H_MM && state.boxes.length < MAX_BOXES) {
      state.boxes.push({
        id: uniqueId(null), label: '', x_mm: r1(r.x), y_mm: r1(r.y), w_mm: r1(r.w), h_mm: r1(r.h),
        line_pitch_mm: r1(Math.min(DEFAULT_PITCH_MM, r.h)), // a short box still holds one line
      });
      state.selected = state.boxes.length - 1;
    } else if (r && r.w >= MIN_BOX_W_MM && r.h >= MIN_BOX_H_MM) {
      toast('一个模板最多 ' + MAX_BOXES + ' 个框。', 'bad');
    }
  }
  commit(true);
}

function isTyping(target) {
  if (!target) {
    return false;
  }
  const tag = target.tagName;
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target.isContentEditable === true;
}

function onKeyDown(ev) {
  const mod = ev.ctrlKey || ev.metaKey;
  const typing = isTyping(ev.target);
  if (mod && !ev.altKey && (ev.key === 'z' || ev.key === 'Z') && !typing) {
    ev.preventDefault();
    if (ev.shiftKey) {
      redo();
    } else {
      undo();
    }
    return;
  }
  if (mod && (ev.key === 'y' || ev.key === 'Y') && !typing) {
    ev.preventDefault();
    redo();
    return;
  }
  if (typing || mod) {
    return;
  }
  const active = document.activeElement;
  if (active !== canvas && active !== document.body && active !== null) {
    return;
  }
  if (ev.key === 'Escape') {
    if (drag) {
      finishDrag(null, true);
    } else {
      select(-1);
    }
    return;
  }
  const b = selectedBox();
  if (!b) {
    return;
  }
  if (ev.key === 'Delete' || ev.key === 'Backspace') {
    ev.preventDefault();
    deleteBox(state.selected);
    return;
  }
  let step = 1;
  if (ev.altKey) {
    step = 0.1;
  } else if (ev.shiftKey) {
    step = 10;
  }
  let dx = 0;
  let dy = 0;
  if (ev.key === 'ArrowLeft') {
    dx = -step;
  } else if (ev.key === 'ArrowRight') {
    dx = step;
  } else if (ev.key === 'ArrowUp') {
    dy = -step;
  } else if (ev.key === 'ArrowDown') {
    dy = step;
  }
  if (dx || dy) {
    ev.preventDefault();
    b.x_mm = r1(clamp(b.x_mm + dx, 0, state.page.w - b.w_mm));
    b.y_mm = r1(clamp(b.y_mm + dy, 0, state.page.h - b.h_mm));
    commit(true);
  }
}

function bindNumber(el, apply) {
  el.addEventListener('input', () => {
    const b = selectedBox();
    const v = parseFloat(el.value);
    if (b && isFinite(v)) {
      apply(b, v);
      draw();
    }
  });
  el.addEventListener('change', () => {
    commit(true);
  });
}

function bindForm() {
  const idInput = $('box-id');
  idInput.addEventListener('input', () => {
    const b = selectedBox();
    if (!b) {
      return;
    }
    const v = idInput.value.trim();
    const clash = state.boxes.some((o, i) => i !== state.selected && o.id === v);
    if (!ID_RE.test(v) || clash) {
      idInput.classList.add('invalid');
      idInput.setCustomValidity(clash ? '这个 id 已被其它框使用' : 'id 只能包含字母、数字、_ 或 -（1–64 位）');
      return;
    }
    idInput.classList.remove('invalid');
    idInput.setCustomValidity('');
    if (v !== b.id) {
      if (Object.prototype.hasOwnProperty.call(state.texts, b.id)) {
        state.texts[v] = state.texts[b.id];
        delete state.texts[b.id];
      }
      b.id = v;
      draw();
    }
  });
  idInput.addEventListener('change', () => {
    commit(true);
  });
  const labelInput = $('box-label');
  labelInput.addEventListener('input', () => {
    const b = selectedBox();
    if (b) {
      b.label = labelInput.value.slice(0, MAX_LABEL);
      draw();
    }
  });
  labelInput.addEventListener('change', () => {
    commit(true);
  });
  bindNumber($('box-x'), (b, v) => {
    b.x_mm = r1(clamp(v, 0, state.page.w - b.w_mm));
  });
  bindNumber($('box-y'), (b, v) => {
    b.y_mm = r1(clamp(v, 0, state.page.h - b.h_mm));
  });
  bindNumber($('box-w'), (b, v) => {
    b.w_mm = r1(clamp(v, MIN_BOX_W_MM, state.page.w - b.x_mm));
  });
  bindNumber($('box-h'), (b, v) => {
    b.h_mm = r1(clamp(v, MIN_BOX_H_MM, state.page.h - b.y_mm));
  });
  bindNumber($('box-pitch'), (b, v) => {
    b.line_pitch_mm = r1(clamp(v, MIN_PITCH_MM, MAX_PITCH_MM));
  });
  $('box-delete').addEventListener('click', () => {
    deleteBox(state.selected);
  });
}

// ------------------------------------------------------------------ server calls
async function api(method, path, body) {
  const headers = { Accept: 'application/json' };
  let url = path;
  if (token) {
    headers['X-SciScribe-Token'] = token;
    url += (url.indexOf('?') >= 0 ? '&' : '?') + 'token=' + encodeURIComponent(token);
  }
  const opts = { method, headers };
  if (body !== undefined) {
    headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(body);
  }
  let res;
  try {
    res = await fetch(url, opts);
  } catch (err) {
    return { ok: false, status: 0, data: null, message: '连不上 sciscribe 服务（' + (err && err.message ? err.message : err) + '）' };
  }
  let text = '';
  try {
    text = await res.text();
  } catch (err) {
    text = '';
  }
  let data = null;
  if (text) {
    try {
      data = JSON.parse(text);
    } catch (err) {
      data = null;
    }
  }
  if (!res.ok || (data && data.ok === false)) {
    const error = data && data.error ? data.error : null;
    let message = error && error.message ? String(error.message) : 'HTTP ' + res.status;
    if (!data && text) {
      message += '：' + text.slice(0, 120);
    }
    if (res.status === 401) {
      message += '（局域网模式需要令牌：请从电脑端带 ?token= 的链接打开本页）';
    }
    return { ok: false, status: res.status, data, message, code: error && error.code ? error.code : '' };
  }
  if (data === null) {
    return { ok: false, status: res.status, data: null, message: '服务器返回的不是 JSON' };
  }
  return { ok: true, status: res.status, data };
}

function templateNames(data) {
  let items = null;
  if (Array.isArray(data)) {
    items = data;
  } else if (data && typeof data === 'object') {
    items = data.templates || data.names || data.items || null;
  }
  if (!Array.isArray(items)) {
    return [];
  }
  return items
    .map((x) => (typeof x === 'string' ? x : (x && typeof x.name === 'string' ? x.name : '')))
    .filter((n) => n);
}

async function refreshTemplateList(selectName) {
  const select = $('tpl-list');
  const r = await api('GET', '/api/v1/templates');
  clearChildren(select);
  if (!r.ok) {
    const opt = document.createElement('option');
    opt.value = '';
    opt.textContent = '（读取失败）';
    select.appendChild(opt);
    toast('读取模板列表失败：' + r.message, 'bad');
    return;
  }
  const names = templateNames(r.data);
  if (!names.length) {
    const opt = document.createElement('option');
    opt.value = '';
    opt.textContent = '（服务器上还没有模板）';
    select.appendChild(opt);
    return;
  }
  names.forEach((name) => {
    const opt = document.createElement('option');
    opt.value = name;
    opt.textContent = name;
    select.appendChild(opt);
  });
  if (selectName && names.indexOf(selectName) >= 0) {
    select.value = selectName;
  }
}

async function loadTemplateFromServer() {
  const name = $('tpl-list').value;
  if (!name) {
    toast('先点“刷新列表”，再选一个模板。', '');
    return;
  }
  const r = await api('GET', '/api/v1/templates/' + encodeURIComponent(name));
  if (!r.ok) {
    toast('读取模板失败：' + r.message, 'bad');
    return;
  }
  try {
    const tpl = normalizeTemplate(r.data);
    if (!tpl.name) {
      tpl.name = name;
    }
    applyTemplate(tpl);
    commit(true);
    layoutCanvas();
    toast('已读取模板 ' + tpl.name + (tpl.fixes.length ? '；' + tpl.fixes.join('；') : ''), tpl.fixes.length ? '' : 'ok');
  } catch (err) {
    toast('模板格式有误：' + err.message, 'bad');
  }
}

async function saveTemplateToServer() {
  commit(true);
  const tpl = currentTemplate();
  const problems = templateProblems(tpl, true);
  if (problems.length) {
    toast('无法保存：' + problems.slice(0, 3).join('；') + (problems.length > 3 ? '……' : '') + '。', 'bad');
    if (!NAME_RE.test(tpl.name)) {
      $('tpl-name').focus();
    }
    return;
  }
  const button = $('tpl-save');
  button.disabled = true;
  try {
    const r = await api('POST', '/api/v1/templates', tpl);
    if (!r.ok) {
      let detail = '';
      if (r.data && r.data.error && r.data.error.details && Object.keys(r.data.error.details).length) {
        detail = ' ' + JSON.stringify(r.data.error.details).slice(0, 200);
      }
      toast('保存失败：' + r.message + detail, 'bad');
      return;
    }
    toast('已保存模板 ' + tpl.name, 'ok');
    await refreshTemplateList(tpl.name);
  } finally {
    button.disabled = false;
  }
}

function newTemplate() {
  if (state.boxes.length && !window.confirm('清空当前的 ' + state.boxes.length + ' 个框，新建空模板？')) {
    return;
  }
  state.boxes = [];
  state.selected = -1;
  $('tpl-name').value = '';
  commit(true);
}

function exportTemplate() {
  commit(true);
  const tpl = currentTemplate();
  const blob = new Blob([JSON.stringify(tpl, null, 2) + '\n'], { type: 'application/json' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = (NAME_RE.test(tpl.name) ? tpl.name : 'template') + '.json';
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  window.setTimeout(() => URL.revokeObjectURL(url), 2000);
}

function readFileText(file) {
  if (typeof file.text === 'function') {
    return file.text();
  }
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(new Error('读取文件失败'));
    reader.readAsText(file, 'utf-8');
  });
}

async function importTemplate() {
  const input = $('tpl-import');
  const file = input.files && input.files[0] ? input.files[0] : null;
  if (!file) {
    return;
  }
  try {
    const text = await readFileText(file);
    const tpl = normalizeTemplate(JSON.parse(text));
    applyTemplate(tpl);
    commit(true);
    layoutCanvas();
    toast('已导入 ' + file.name + (tpl.fixes.length ? '；' + tpl.fixes.join('；') : ''), tpl.fixes.length ? '' : 'ok');
  } catch (err) {
    toast('导入失败：' + (err && err.message ? err.message : String(err)), 'bad');
  } finally {
    input.value = '';
  }
}

function svgSizeMm(svg) {
  const head = svg.slice(0, 2000);
  const w = /<svg[^>]*\swidth=['"]([\d.]+)mm['"]/.exec(head);
  const h = /<svg[^>]*\sheight=['"]([\d.]+)mm['"]/.exec(head);
  if (w && h) {
    return { w: parseFloat(w[1]), h: parseFloat(h[1]) };
  }
  return null;
}

function setPreview(svg) {
  if (previewUrl) {
    URL.revokeObjectURL(previewUrl);
  }
  previewUrl = URL.createObjectURL(new Blob([svg], { type: 'image/svg+xml' }));
  const img = $('render-img');
  img.src = previewUrl;
  img.hidden = false;
  const size = svgSizeMm(svg);
  const overlay = new Image();
  overlay.onload = () => {
    state.overlay = { image: overlay, wMm: size ? size.w : state.page.w, hMm: size ? size.h : state.page.h };
    draw();
  };
  overlay.onerror = () => {
    state.overlay = null;
  };
  overlay.src = previewUrl;
}

function showRenderWarnings(list) {
  const ul = $('render-warnings');
  clearChildren(ul);
  (Array.isArray(list) ? list : []).forEach((w) => {
    const li = document.createElement('li');
    li.textContent = String(w);
    ul.appendChild(li);
  });
}

async function renderPreview() {
  commit(false);
  const tpl = currentTemplate();
  if (!tpl.boxes.length) {
    setRenderStatus('先在画布上画至少一个框。', 'warn');
    return;
  }
  if (!NAME_RE.test(tpl.name)) {
    tpl.name = 'preview'; // inline templates are validated like saved ones, so they need a valid name
  }
  const problems = templateProblems(tpl, false);
  if (problems.length) {
    setRenderStatus('模板有问题：' + problems.slice(0, 3).join('；') + (problems.length > 3 ? '……' : ''), 'bad');
    return;
  }
  const texts = {};
  tpl.boxes.forEach((b) => {
    const t = state.texts[b.id];
    if (typeof t === 'string' && t.trim()) {
      texts[b.id] = t;
    }
  });
  if (!Object.keys(texts).length) {
    setRenderStatus('请至少为一个框填写文字。', 'warn');
    return;
  }
  const body = {
    template: tpl,
    box_texts: texts,
    page: $('render-page').value || 'A4_lab',
    background: $('render-bg').value || 'blank',
  };
  const style = $('render-style').value;
  if (style) {
    body.style_preset = style;
  }
  const button = $('render-btn');
  button.disabled = true;
  setRenderStatus('服务器排版中…', '');
  showRenderWarnings([]);
  try {
    const r = await api('POST', '/api/v1/render', body);
    if (!r.ok) {
      setRenderStatus('套打失败：' + r.message, 'bad');
      return;
    }
    const svg = typeof r.data.svg === 'string' ? r.data.svg : '';
    if (!svg) {
      setRenderStatus('服务器没有返回 SVG。', 'bad');
      return;
    }
    setPreview(svg);
    const stats = r.data.stats && typeof r.data.stats === 'object' ? r.data.stats : {};
    const warnings = Array.isArray(stats.warnings) ? stats.warnings : (Array.isArray(r.data.warnings) ? r.data.warnings : []);
    showRenderWarnings(warnings);
    let summary = '已生成套打预览';
    if (typeof r.data.pages === 'number') {
      summary += ' · ' + r.data.pages + ' 页';
    }
    if (typeof stats.glyphs === 'number') {
      summary += ' · ' + stats.glyphs + ' 个字形';
    }
    if (stats.missing_glyphs) {
      summary += ' · 缺字 ' + stats.missing_glyphs;
    }
    setRenderStatus(summary, stats.missing_glyphs || warnings.length ? 'warn' : 'ok');
  } finally {
    button.disabled = false;
  }
}

async function loadMeta() {
  const r = await api('GET', '/api/v1/meta');
  if (!r.ok || !r.data) {
    return; // the editor still works with the built-in defaults
  }
  const pages = Array.isArray(r.data.pages) ? r.data.pages : [];
  if (pages.length) {
    const select = $('render-page');
    const keep = select.value;
    clearChildren(select);
    pages.forEach((name) => {
      const opt = document.createElement('option');
      opt.value = String(name);
      opt.textContent = String(name);
      select.appendChild(opt);
    });
    if (pages.indexOf(keep) >= 0) {
      select.value = keep;
    }
    autoRenderPage();
  }
  const styles = Array.isArray(r.data.styles) ? r.data.styles : [];
  const styleSelect = $('render-style');
  styles.forEach((name) => {
    const opt = document.createElement('option');
    opt.value = String(name);
    opt.textContent = String(name);
    styleSelect.appendChild(opt);
  });
}

// ------------------------------------------------------------------ wiring
function bindControls() {
  $('page-size').addEventListener('change', () => {
    const value = $('page-size').value;
    if (value === 'custom') {
      $('page-w').focus();
      return;
    }
    const parts = value.split('x');
    setPage(parseFloat(parts[0]), parseFloat(parts[1]));
  });
  const onPageInput = () => setPage(parseFloat($('page-w').value), parseFloat($('page-h').value));
  $('page-w').addEventListener('change', onPageInput);
  $('page-h').addEventListener('change', onPageInput);
  $('bg-file').addEventListener('change', () => {
    onBackgroundFile();
  });
  $('bg-clear').addEventListener('click', clearBackground);
  $('bg-opacity').addEventListener('input', () => {
    state.bgOpacity = clamp(parseFloat($('bg-opacity').value) / 100, 0.1, 1);
    draw();
  });
  $('tpl-name').addEventListener('input', () => {
    const v = $('tpl-name').value.trim();
    $('tpl-name').classList.toggle('invalid', v !== '' && !NAME_RE.test(v));
  });
  $('tpl-name').addEventListener('change', () => commit(false));
  $('tpl-new').addEventListener('click', newTemplate);
  $('tpl-save').addEventListener('click', () => {
    saveTemplateToServer();
  });
  $('tpl-refresh').addEventListener('click', () => {
    refreshTemplateList($('tpl-list').value);
  });
  $('tpl-load').addEventListener('click', () => {
    loadTemplateFromServer();
  });
  $('tpl-export').addEventListener('click', exportTemplate);
  $('tpl-import').addEventListener('change', () => {
    importTemplate();
  });
  $('snap').addEventListener('change', () => {
    state.snap = parseFloat($('snap').value) || 0;
  });
  $('show-pitch').addEventListener('change', () => {
    state.showPitch = $('show-pitch').checked;
    draw();
  });
  $('show-grid').addEventListener('change', () => {
    state.showGrid = $('show-grid').checked;
    draw();
  });
  $('zoom-in').addEventListener('click', () => setZoom(1.25));
  $('zoom-out').addEventListener('click', () => setZoom(0.8));
  $('zoom-fit').addEventListener('click', () => setZoom(0));
  $('undo').addEventListener('click', undo);
  $('redo').addEventListener('click', redo);
  $('render-page').addEventListener('change', () => {
    state.renderPageTouched = true;
  });
  $('render-btn').addEventListener('click', () => {
    renderPreview();
  });
  $('overlay').addEventListener('change', () => {
    if ($('overlay').checked && !state.overlay) {
      toast('先点“生成套打预览”，再叠加到底图。', '');
    }
    draw();
  });

  canvas.addEventListener('pointerdown', onPointerDown);
  canvas.addEventListener('pointermove', onPointerMove);
  canvas.addEventListener('pointerup', (ev) => finishDrag(ev, false));
  canvas.addEventListener('pointercancel', (ev) => finishDrag(ev, true));
  canvas.addEventListener('pointerleave', () => {
    if (!drag) {
      hover = null;
      $('cursor-pos').textContent = 'x —  y — mm';
      draw();
    }
  });
  document.addEventListener('keydown', onKeyDown);
  window.addEventListener('resize', scheduleLayout);
  if (typeof window.ResizeObserver === 'function') {
    new window.ResizeObserver(scheduleLayout).observe($('canvas-wrap'));
  }
}

function init() {
  if (!ctx) {
    toast('浏览器不支持 Canvas，无法编辑模板。', 'bad');
    return;
  }
  state.snap = parseFloat($('snap').value) || 0;
  bindForm();
  bindControls();
  loadPersisted();
  syncPageInputs();
  autoRenderPage();
  lastCommitted = snapshot();
  updateUndoButtons();
  layoutCanvas();
  refreshAll(true);
  describeBackground();
  loadMeta();
  refreshTemplateList('');
}

init();
