// sciscribe Studio: zero-build single page front end for the local Web Studio REST API (contract v1).
// Every preview, simulation and export comes from the real backend; nothing is drawn or faked here.
// Plain ES2017 module (no optional chaining / object spread) so it runs in any current browser.
import { SAMPLES, DEFAULT_SAMPLE_ID } from './samples.js';

const API = Object.freeze({
  meta: '/api/v1/meta',
  render: '/api/v1/render',
  exportFile: '/api/v1/export',
  simulate: '/api/v1/simulate',
  machineStatus: '/api/v1/machine/status',
  machineProbe: '/api/v1/machine/probe',
});

const STORAGE_KEY = 'sciscribe.studio.v1';
const RENDER_DEBOUNCE_MS = 400;
const MAX_MARKDOWN_BYTES = 200 * 1024; // contract section 1.2: one text input is at most 200 KB
const MAX_LOG_LINES = 300;

const FALLBACK_META = Object.freeze({
  version: '?',
  pages: ['A4_lab', 'A4_default', 'A5_lab_pad', 'notebook_168x210'],
  machines: ['btwriter_grbl_esp32_zstepper', 'generic_grbl_servo', 'marlin_3dprinter_plotter',
    'axidraw_v3_a4_portrait_rotated'],
  styles: ['highschool_normal'],
  cjk_sources: ['auto', 'makemeahanzi', 'noto'],
  export_formats: ['svg', 'pdf', 'gcode', 'ebb', 'gif', 'player'],
});

const LABELS = {
  pages: {
    A4_lab: 'A4 实验报告纸',
    A4_default: 'A4 默认',
    A5_lab_pad: 'A5 实验记录本',
    notebook_168x210: '笔记本 168×210',
  },
  machines: {
    btwriter_grbl_esp32_zstepper: 'BtWriter Grbl_ESP32（Z 步进抬笔）',
    generic_grbl_servo: '通用 GRBL（舵机抬笔）',
    marlin_3dprinter_plotter: 'Marlin 3D 打印机改绘图仪',
    axidraw_v3_a4_portrait_rotated: 'AxiDraw V3（A4 竖放）',
  },
  styles: {
    highschool_normal: '普通高中生（默认）',
    neat_exam: '工整考试体',
    rushed_lab: '赶时间的实验记录',
    compact_notes: '紧凑小字笔记',
  },
  cjk: {
    auto: '自动',
    makemeahanzi: 'Make Me a Hanzi 真笔顺',
    noto: 'Noto 骨架',
  },
};

const EXT = { svg: 'svg', pdf: 'pdf', gcode: 'gcode', ebb: 'ebb', gif: 'gif', player: 'html' };

// sliders that override one style-preset value; an untouched slider keeps the preset's own value
// (min/max: the slider range actually used = UI range clipped to meta.style_override_ranges of the backend)
const OVERRIDES = [
  { key: 'h_tilt_deg', input: 'ov-h-tilt', output: 'ov-h-tilt-val', reset: 'ov-h-tilt-reset',
    uiMin: -8, uiMax: 8, min: -8, max: 8, def: 3.5, fmt: (v) => v.toFixed(1) + '°' },
  { key: 'aspect', input: 'ov-aspect', output: 'ov-aspect-val', reset: 'ov-aspect-reset',
    uiMin: 0.8, uiMax: 1.1, min: 0.8, max: 1.1, def: 0.91, fmt: (v) => v.toFixed(2) },
  { key: 'variation_scale', input: 'ov-variation', output: 'ov-variation-val', reset: 'ov-variation-reset',
    uiMin: 0, uiMax: 2, min: 0, max: 2, def: 1.0, fmt: (v) => v.toFixed(2) + '×' },
];
const ALL_PAGE_FORMATS = ['svg', 'pdf', 'player']; // exported with every page; gcode / ebb / gif: the current page

const DEFAULT_SETTINGS = Object.freeze({
  page: 'A4_lab',
  background: 'ruled',
  style_preset: 'highschool_normal',
  cjk_source: 'auto',
  eq_numbers: 'envs',
  mode: 'realistic',
  seed: 42,
  machine: 'btwriter_grbl_esp32_zstepper',
  zoom: 'fit',
  overrides: {},
  fonts: [], // FONT-030: ids of the selected custom fonts (meta.font_sources, category 'external')
});

// FONT-030: font sources (meta.font_sources / stats.font_sources; optional backend additions)
const FONT_CATEGORY_LABELS = { builtin: '内置', bundled: '随附第三方数据', external: '外部文件', unknown: '其他' };
const MAX_REQUEST_FONTS = 8;

const BACKGROUNDS = ['ruled', 'box', 'blank'];
const EQ_MODES = ['envs', 'section', 'all', 'off'];
const MODES = ['realistic', 'engineering']; // svg_renderer modes
const ZOOMS = ['fit', '0.5', '0.75', '1', '1.5', '2'];

const KV_LABELS = {
  mode: '模式',
  write_locked: '写入锁定',
  state: '状态',
  status: '状态',
  port: '端口',
  machine: '机型',
  profile: '机型',
  protocol: '协议',
  firmware: '固件',
  connected: '已连接',
  estimated_seconds: '预计用时',
  planner_ms: '规划耗时 (ms)',
  planner_seconds: '规划耗时 (s)',
  pen_downs: '落笔次数',
  oob_points: '越界点',
  near_edge_points: '近边界点',
  write_mm: '书写长度 (mm)',
  travel_mm: '空程长度 (mm)',
  travel_mm_unordered: '未优化空程 (mm)',
  paths: '路径数',
  points_in: '输入点数',
  points_out: '输出点数',
  lines: 'G-code 行数',
  backend: '后端',
  page_index: '页序号',
  envelope: '软限位包络',
  bounds: '图形范围',
  soft_limits: '软限位 (mm)',
  soft_limits_mm: '软限位 (mm)',
  est_seconds: '预计用时',
  naive_seconds: '未优化用时',
  z_moves: '抬落笔次数',
  out_of_bounds: '越界点',
  bbox_machine: '图形范围 (mm)',
  real_port_enabled: '真实串口',
  display_name: '名称',
  controller: '控制器',
  banner: '启动信息',
  status_line: '状态行',
  allowed_queries: '允许的查询',
  warnings: '警告',
};

const state = {
  meta: FALLBACK_META,
  settings: copySettings(DEFAULT_SETTINGS),
  markdown: '',
  page: 0,
  pages: 1,
  svgs: null,
  previewUrl: null,
  simUrl: null,
  staleUrls: { previewUrl: [], simUrl: [] },
  renderTimer: 0,
  renderCtl: null,
  renderSeq: 0,
  hasPreview: false,
  simDirty: true,
  simCtl: null,
  simSeq: 0,
  activeTab: 'preview',
  bannerSource: null,
  maxBytes: MAX_MARKDOWN_BYTES,
  machineProtocols: {},
  machineChosen: false, // false: follow meta.default_machine
  statusSeq: 0,
  exporting: false,
  tabEscapes: false,
  saveTimer: 0,
};

// ------------------------------------------------------------------ helpers
function byId(id) {
  const el = document.getElementById(id);
  if (!el) {
    throw new Error('sciscribe Studio: missing element #' + id);
  }
  return el;
}

function copySettings(src) {
  const out = Object.assign({}, src);
  out.overrides = Object.assign({}, src.overrides || {});
  out.fonts = Array.isArray(src.fonts) ? src.fonts.slice() : [];
  return out;
}

class ApiError extends Error {
  constructor(code, message, status, details) {
    super(message);
    this.name = 'ApiError';
    this.code = code;
    this.status = status || 0;
    this.details = details || {};
  }
}

function describe(err) {
  if (err instanceof ApiError) {
    return err.code + '：' + err.message;
  }
  if (err && err.message) {
    return err.message;
  }
  return String(err);
}

function isAbort(err) {
  return Boolean(err) && err.name === 'AbortError';
}

function isFiniteNumber(v) {
  return typeof v === 'number' && Number.isFinite(v);
}

function fmtNumber(v) {
  if (!isFiniteNumber(v)) {
    return String(v);
  }
  if (Number.isInteger(v)) {
    return String(v);
  }
  return String(parseFloat(v.toFixed(Math.abs(v) >= 100 ? 1 : 2))); // 88.1, 0.42, 250.3 (no trailing zeros)
}

function fmtSeconds(sec) {
  if (!isFiniteNumber(sec)) {
    return '–';
  }
  if (sec < 60) {
    return sec.toFixed(1) + ' s';
  }
  const m = Math.floor(sec / 60);
  const s = Math.round(sec - m * 60);
  return m + ' 分 ' + s + ' 秒';
}

function fmtBytes(n) {
  if (!isFiniteNumber(n)) {
    return '';
  }
  if (n < 1024) {
    return n + ' B';
  }
  if (n < 1024 * 1024) {
    return (n / 1024).toFixed(1) + ' KB';
  }
  return (n / 1024 / 1024).toFixed(2) + ' MB';
}

function byteLength(text) {
  return new TextEncoder().encode(text).length;
}

function clamp(v, lo, hi) {
  return Math.min(hi, Math.max(lo, v));
}

// ------------------------------------------------------------------ HTTP
async function request(url, options) {
  const opts = options || {};
  const init = {
    method: opts.method || 'GET',
    headers: { Accept: opts.accept || 'application/json' },
    cache: 'no-store',
  };
  if (opts.signal) {
    init.signal = opts.signal;
  }
  if (opts.body !== undefined) {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(opts.body);
  }
  try {
    return await fetch(url, init);
  } catch (err) {
    if (isAbort(err)) {
      throw err;
    }
    throw new ApiError('NETWORK', '无法连接本地 sciscribe 服务，请确认 sciscribe serve 仍在运行。', 0);
  }
}

async function readBodyJson(res) {
  const type = (res.headers.get('Content-Type') || '').toLowerCase();
  if (type.indexOf('json') === -1) {
    return null;
  }
  try {
    return await res.json();
  } catch (err) {
    if (isAbort(err)) {
      throw err;
    }
    return null;
  }
}

function errorFrom(res, data) {
  if (data && typeof data === 'object' && data.error && typeof data.error === 'object') {
    const e = data.error;
    return new ApiError(String(e.code || 'HTTP_' + res.status),
      String(e.message || res.statusText || '请求失败'), res.status, e.details);
  }
  if (res.ok) {
    return new ApiError('BAD_RESPONSE', '服务器返回了无法解析的响应（HTTP ' + res.status + '）', res.status);
  }
  return new ApiError('HTTP_' + res.status, ('请求失败：HTTP ' + res.status + ' ' + (res.statusText || '')).trim(),
    res.status);
}

async function apiJson(url, options) {
  const res = await request(url, options);
  const data = await readBodyJson(res);
  if (!res.ok || data === null || typeof data !== 'object' || data.ok === false) {
    throw errorFrom(res, data);
  }
  return data;
}

// ------------------------------------------------------------------ persistence
function loadSaved() {
  let raw = null;
  try {
    raw = window.localStorage.getItem(STORAGE_KEY);
  } catch (err) {
    return null; // storage disabled
  }
  if (!raw) {
    return null;
  }
  try {
    const data = JSON.parse(raw);
    return data && typeof data === 'object' ? data : null;
  } catch (err) {
    return null; // corrupted entry: fall back to the defaults
  }
}

function applySaved(saved) {
  const sample = SAMPLES.find((s) => s.id === DEFAULT_SAMPLE_ID) || SAMPLES[0];
  state.markdown = sample ? sample.markdown : '';
  if (!saved) {
    return;
  }
  if (typeof saved.markdown === 'string') {
    state.markdown = saved.markdown;
  }
  const s = saved.settings;
  if (!s || typeof s !== 'object') {
    return;
  }
  const out = state.settings;
  ['page', 'style_preset', 'cjk_source', 'machine'].forEach((k) => {
    if (typeof s[k] === 'string') {
      out[k] = s[k];
    }
  });
  state.machineChosen = typeof s.machine === 'string' && s.machine.length > 0;
  if (BACKGROUNDS.indexOf(s.background) !== -1) {
    out.background = s.background;
  }
  if (EQ_MODES.indexOf(s.eq_numbers) !== -1) {
    out.eq_numbers = s.eq_numbers;
  }
  if (MODES.indexOf(s.mode) !== -1) {
    out.mode = s.mode;
  }
  if (ZOOMS.indexOf(s.zoom) !== -1) {
    out.zoom = s.zoom;
  }
  if (Number.isInteger(s.seed) && s.seed >= 0 && s.seed <= 2147483647) {
    out.seed = s.seed;
  }
  if (Array.isArray(s.fonts)) {
    out.fonts = s.fonts.filter((x) => typeof x === 'string' && x.length > 0 && x.length <= 140)
      .slice(0, MAX_REQUEST_FONTS);
  }
  if (s.overrides && typeof s.overrides === 'object') {
    OVERRIDES.forEach((spec) => {
      const v = s.overrides[spec.key];
      if (isFiniteNumber(v)) {
        out.overrides[spec.key] = clamp(v, spec.min, spec.max);
      }
    });
  }
}

function saveNow() {
  window.clearTimeout(state.saveTimer);
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify({ v: 1, markdown: state.markdown, settings: state.settings }));
  } catch (err) {
    // quota exceeded or storage disabled: the studio keeps working without persistence
  }
}

function saveSoon() {
  window.clearTimeout(state.saveTimer);
  state.saveTimer = window.setTimeout(saveNow, 500);
}

// ------------------------------------------------------------------ banner / status
function showBanner(kind, message, source) {
  const banner = byId('banner');
  banner.className = 'banner banner-' + kind;
  byId('banner-text').textContent = message;
  banner.hidden = false;
  state.bannerSource = source || null;
}

function clearBanner(source) {
  if (source && state.bannerSource !== source) {
    return;
  }
  byId('banner').hidden = true;
  state.bannerSource = null;
}

function setConn(kind, text) {
  const el = byId('conn-status');
  el.className = 'conn conn-' + kind;
  el.textContent = text;
}

function setRenderStatus(text, kind) {
  const el = byId('render-status');
  el.textContent = text;
  el.className = 'render-status ' + (kind ? 'status-' + kind : 'muted');
}

// ------------------------------------------------------------------ meta / selects
function stringList(v, fallback) {
  if (Array.isArray(v)) {
    const list = v.filter((x) => typeof x === 'string' && x.length > 0);
    if (list.length) {
      return list;
    }
  }
  return fallback.slice();
}

function plainObject(v) {
  return v && typeof v === 'object' && !Array.isArray(v) ? v : {};
}

function normaliseMeta(data) {
  return {
    version: typeof data.version === 'string' || isFiniteNumber(data.version) ? String(data.version) : '?',
    pages: stringList(data.pages, FALLBACK_META.pages),
    machines: stringList(data.machines, FALLBACK_META.machines),
    styles: stringList(data.styles, FALLBACK_META.styles),
    cjk_sources: stringList(data.cjk_sources, FALLBACK_META.cjk_sources),
    export_formats: stringList(data.export_formats, FALLBACK_META.export_formats),
    // optional additions of the backend (meta stays usable without them)
    default_machine: typeof data.default_machine === 'string' ? data.default_machine : '',
    machine_names: plainObject(data.machine_names),
    style_names: plainObject(data.style_names),
    style_override_ranges: plainObject(data.style_override_ranges),
    limits: plainObject(data.limits),
    font_sources: Array.isArray(data.font_sources)
      ? data.font_sources.filter((f) => f && typeof f === 'object' && typeof f.id === 'string' && f.id) : [],
    font_dir: typeof data.font_dir === 'string' ? data.font_dir : '',
    font_formats: plainObject(data.font_formats),
  };
}

function labelsWith(names, fallback) {
  const out = Object.assign({}, fallback);
  Object.keys(names).forEach((k) => {
    if (typeof names[k] === 'string' && names[k]) {
      out[k] = names[k];
    }
  });
  return out;
}

function machineLabel(key) {
  const names = labelsWith(plainObject(state.meta.machine_names), LABELS.machines);
  return names[key] || key;
}

function applyOverrideRanges() {
  const ranges = plainObject(state.meta.style_override_ranges);
  OVERRIDES.forEach((spec) => {
    const r = ranges[spec.key];
    spec.min = spec.uiMin;
    spec.max = spec.uiMax;
    if (Array.isArray(r) && r.length === 2 && isFiniteNumber(r[0]) && isFiniteNumber(r[1]) && r[0] < r[1]) {
      spec.min = Math.max(spec.uiMin, r[0]);
      spec.max = Math.min(spec.uiMax, r[1]);
    }
    const input = byId(spec.input);
    input.min = String(spec.min);
    input.max = String(spec.max);
    const v = state.settings.overrides[spec.key];
    if (isFiniteNumber(v)) {
      state.settings.overrides[spec.key] = clamp(v, spec.min, spec.max);
    }
  });
  const limit = state.meta.limits && state.meta.limits.markdown_bytes;
  state.maxBytes = isFiniteNumber(limit) && limit > 0 ? limit : MAX_MARKDOWN_BYTES;
}

function fillSelect(select, values, labels, current) {
  select.textContent = '';
  values.forEach((v) => {
    const opt = document.createElement('option');
    opt.value = v;
    if (v === '') {
      opt.textContent = '无风格（标准单线）';
    } else {
      opt.textContent = labels && labels[v] ? labels[v] : v;
      opt.title = v;
    }
    select.appendChild(opt);
  });
  select.value = values.indexOf(current) !== -1 ? current : (values[0] || '');
  return select.value;
}

function fillSelects() {
  const m = state.meta;
  const s = state.settings;
  s.page = fillSelect(byId('sel-page'), m.pages, LABELS.pages, s.page);
  let style = s.style_preset;
  if (style !== '' && m.styles.indexOf(style) === -1) {
    style = m.styles.indexOf('highschool_normal') !== -1 ? 'highschool_normal' : m.styles[0];
  }
  s.style_preset = fillSelect(byId('sel-style'), [''].concat(m.styles), labelsWith(plainObject(m.style_names), LABELS.styles),
    style);
  s.cjk_source = fillSelect(byId('sel-cjk'), m.cjk_sources, LABELS.cjk, s.cjk_source);
  let machine = s.machine;
  if (m.machines.indexOf(machine) === -1 || !state.machineChosen) {
    machine = m.machines.indexOf(m.default_machine) !== -1 ? m.default_machine : machine;
  }
  s.machine = fillSelect(byId('sel-machine'), m.machines, labelsWith(plainObject(m.machine_names), LABELS.machines),
    machine);
  const formats = m.export_formats;
  document.querySelectorAll('.export-buttons [data-format]').forEach((btn) => {
    const known = formats.indexOf(btn.getAttribute('data-format')) !== -1;
    btn.hidden = !known;
  });
  fillFonts();
}

// ------------------------------------------------------------------ font sources (FONT-030)
function fontDetails(src) {
  const parts = [FONT_CATEGORY_LABELS[src.category] || String(src.category || '')];
  if (typeof src.format === 'string' && src.format) {
    parts.push(src.format);
  }
  if (isFiniteNumber(src.glyphs)) {
    parts.push(src.glyphs + ' 字');
  }
  if (typeof src.license === 'string' && src.license) {
    parts.push('许可 ' + src.license);
  }
  return parts.join(' · ');
}

function fontItem(src, control) {
  const li = document.createElement('li');
  const label = document.createElement('label');
  if (control) {
    label.appendChild(control);
  }
  const name = document.createElement('span');
  name.textContent = typeof src.name === 'string' && src.name ? src.name : src.id;
  name.title = src.id;
  label.appendChild(name);
  li.appendChild(label);
  const meta = document.createElement('span');
  meta.className = 'font-meta';
  meta.textContent = fontDetails(src);
  li.appendChild(meta);
  if (typeof src.error === 'string' && src.error) {
    const err = document.createElement('span');
    err.className = 'font-error';
    err.textContent = '无法读取：' + src.error;
    li.appendChild(err);
  }
  return li;
}

function fillFonts() {
  const m = state.meta;
  const s = state.settings;
  const all = Array.isArray(m.font_sources) ? m.font_sources : [];
  const custom = all.filter((f) => f.category === 'external');
  const usable = custom.filter((f) => !f.error).map((f) => f.id);
  s.fonts = s.fonts.filter((id) => usable.indexOf(id) !== -1);
  const list = byId('font-custom-list');
  list.textContent = '';
  custom.forEach((f) => {
    const box = document.createElement('input');
    box.type = 'checkbox';
    box.value = f.id;
    box.checked = s.fonts.indexOf(f.id) !== -1;
    box.disabled = Boolean(f.error);
    box.addEventListener('change', () => {
      const i = s.fonts.indexOf(f.id);
      if (box.checked && i === -1) {
        s.fonts.push(f.id); // priority = the order in which the fonts were ticked
      } else if (!box.checked && i !== -1) {
        s.fonts.splice(i, 1);
      }
      if (s.fonts.length > MAX_REQUEST_FONTS) {
        s.fonts = s.fonts.slice(0, MAX_REQUEST_FONTS);
        box.checked = s.fonts.indexOf(f.id) !== -1;
      }
      settingsChanged(true);
    });
    list.appendChild(fontItem(f, box));
  });
  byId('font-custom-empty').hidden = custom.length > 0;
  byId('font-dir').textContent = m.font_dir || '~/.sciscribe/fonts';
  const supported = Array.isArray(m.font_formats && m.font_formats.supported) ? m.font_formats.supported : [];
  const keys = supported.map((f) => (f && typeof f.key === 'string' ? f.key : '')).filter((k) => k);
  if (keys.length) {
    byId('font-formats').textContent = keys.join(' ');
  }
  const builtin = byId('font-builtin-list');
  builtin.textContent = '';
  all.filter((f) => f.category !== 'external').forEach((f) => builtin.appendChild(fontItem(f, null)));
}

function updateFontStats(info) {
  const fs = info && typeof info === 'object' ? info : null;
  const list = byId('fontsrc-list');
  list.textContent = '';
  if (!fs || !Array.isArray(fs.used)) {
    setText(byId('stat-fontsrc'), '–');
    return;
  }
  const used = fs.used.filter((u) => u && typeof u === 'object' && typeof u.id === 'string');
  setText(byId('stat-fontsrc'), String(used.length));
  used.forEach((u) => {
    const li = document.createElement('li');
    const n = isFiniteNumber(u.glyphs) ? u.glyphs : 0;
    li.textContent = (u.name || u.id) + ' — ' + n + ' 字 · ' + (FONT_CATEGORY_LABELS[u.category] || u.category || '')
      + (u.license ? ' · 许可 ' + u.license : '');
    li.title = u.id;
    list.appendChild(li);
  });
  const miss = fs.missing && typeof fs.missing === 'object' ? fs.missing : {};
  const li = document.createElement('li');
  const chars = typeof miss.chars === 'string' ? miss.chars : '';
  li.textContent = '缺字 ' + (isFiniteNumber(miss.glyphs) ? miss.glyphs : 0) + (chars ? '：' + chars.slice(0, 40) : '');
  list.appendChild(li);
}

async function loadMeta() {
  try {
    const data = await apiJson(API.meta);
    state.meta = normaliseMeta(data);
    setConn('ok', '已连接 ' + window.location.host);
    clearBanner('meta');
  } catch (err) {
    state.meta = FALLBACK_META;
    setConn('bad', '未连接');
    showBanner('error', '读取引擎信息失败（' + describe(err) + '），暂用内置默认选项。', 'meta');
  }
  byId('engine-version').textContent = 'v' + state.meta.version;
  fillSelects();
  applyOverrideRanges();
}

// ------------------------------------------------------------------ controls
function syncControls() {
  const s = state.settings;
  byId('sel-background').value = s.background;
  byId('sel-eq').value = s.eq_numbers;
  byId('sel-mode').value = s.mode;
  byId('sel-zoom').value = s.zoom;
  byId('inp-seed').value = String(s.seed);
  OVERRIDES.forEach((spec) => {
    const has = isFiniteNumber(s.overrides[spec.key]);
    const input = byId(spec.input);
    input.value = String(has ? s.overrides[spec.key] : spec.def);
    byId(spec.output).textContent = has ? spec.fmt(s.overrides[spec.key]) : '预设';
    byId(spec.reset).disabled = !has;
    input.classList.toggle('is-default', !has);
  });
  const noStyle = !s.style_preset;
  byId('style-tuning').disabled = noStyle;
  byId('tuning-hint').textContent = noStyle ? '（选择风格预设后生效）' : '（未拖动的滑块沿用预设值）';
  applyZoom();
}

function settingsChanged(immediate) {
  state.simDirty = true;
  saveSoon();
  scheduleRender(immediate ? 0 : RENDER_DEBOUNCE_MS);
}

function bindControls() {
  const s = state.settings;
  byId('btn-fonts-refresh').addEventListener('click', () => {
    loadMeta().then(() => { // re-reads the font directory (meta.font_sources)
      syncControls();
      settingsChanged(true);
    });
  });
  const selects = [
    [byId('sel-page'), 'page'], [byId('sel-background'), 'background'], [byId('sel-style'), 'style_preset'],
    [byId('sel-cjk'), 'cjk_source'], [byId('sel-eq'), 'eq_numbers'], [byId('sel-mode'), 'mode'],
  ];
  selects.forEach((pair) => {
    const el = pair[0];
    el.addEventListener('change', () => {
      s[pair[1]] = el.value;
      if (pair[1] === 'page') {
        state.page = 0;
      }
      syncControls();
      settingsChanged(true);
    });
  });

  OVERRIDES.forEach((spec) => {
    const input = byId(spec.input);
    input.addEventListener('input', () => {
      const v = clamp(parseFloat(input.value), spec.min, spec.max);
      if (!isFiniteNumber(v)) {
        return;
      }
      s.overrides[spec.key] = v;
      byId(spec.output).textContent = spec.fmt(v);
      byId(spec.reset).disabled = false;
      input.classList.remove('is-default');
      settingsChanged(false);
    });
    byId(spec.reset).addEventListener('click', () => {
      delete s.overrides[spec.key];
      syncControls();
      settingsChanged(true);
    });
  });

  const seed = byId('inp-seed');
  seed.addEventListener('change', () => {
    const v = Number(seed.value);
    if (Number.isInteger(v) && v >= 0 && v <= 2147483647) {
      s.seed = v;
      settingsChanged(true);
    } else {
      seed.value = String(s.seed);
    }
  });
  byId('btn-reseed').addEventListener('click', () => {
    let next = Math.floor(Math.random() * 1000000);
    if (next === s.seed) {
      next = (next + 1) % 1000000;
    }
    s.seed = next;
    seed.value = String(next);
    settingsChanged(true);
  });

  byId('sel-machine').addEventListener('change', () => {
    s.machine = byId('sel-machine').value;
    state.machineChosen = true;
    state.simDirty = true;
    saveSoon();
    if (state.activeTab === 'simulate') {
      runSimulate();
    } else if (state.activeTab === 'machine') {
      refreshMachineStatus();
    }
  });

  byId('sel-zoom').addEventListener('change', () => {
    s.zoom = byId('sel-zoom').value;
    applyZoom();
    saveSoon();
  });
}

function applyZoom() {
  const zoom = state.settings.zoom;
  [byId('preview-img'), byId('sim-img')].forEach((img) => {
    if (zoom === 'fit' || !img.naturalWidth) {
      img.style.width = zoom === 'fit' ? '100%' : '';
      img.classList.toggle('sheet-fit', zoom === 'fit');
      return;
    }
    img.classList.remove('sheet-fit');
    img.style.width = Math.round(img.naturalWidth * Number(zoom)) + 'px';
  });
}

// ------------------------------------------------------------------ editor
function updateCharCount() {
  const n = state.markdown.length;
  const bytes = byteLength(state.markdown);
  const el = byId('char-count');
  el.textContent = n + ' 字符 · ' + fmtBytes(bytes);
  el.classList.toggle('status-error', bytes > state.maxBytes);
}

function insertText(ta, text) {
  let done = false;
  try {
    done = document.execCommand('insertText', false, text);
  } catch (err) {
    done = false;
  }
  if (!done) {
    ta.setRangeText(text, ta.selectionStart, ta.selectionEnd, 'end');
    ta.dispatchEvent(new Event('input', { bubbles: true }));
  }
}

function outdent(ta) {
  const v = ta.value;
  const lineStart = v.lastIndexOf('\n', ta.selectionStart - 1) + 1;
  const m = /^ {1,2}/.exec(v.slice(lineStart));
  if (!m) {
    return;
  }
  ta.setRangeText('', lineStart, lineStart + m[0].length, 'preserve');
  ta.dispatchEvent(new Event('input', { bubbles: true }));
}

function bindEditor() {
  const editor = byId('editor');
  editor.addEventListener('input', () => {
    state.markdown = editor.value;
    updateCharCount();
    state.simDirty = true;
    saveSoon();
    scheduleRender(RENDER_DEBOUNCE_MS);
  });
  editor.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      state.tabEscapes = true;
      return;
    }
    if (e.key === 'Tab' && !e.ctrlKey && !e.altKey && !e.metaKey) {
      if (state.tabEscapes) {
        state.tabEscapes = false; // Esc then Tab: let the focus leave the editor
        return;
      }
      e.preventDefault();
      if (e.shiftKey) {
        outdent(editor);
      } else {
        insertText(editor, '  ');
      }
      return;
    }
    state.tabEscapes = false;
  });
  editor.addEventListener('blur', () => {
    state.tabEscapes = false;
  });

  const select = byId('sample-select');
  SAMPLES.forEach((sample) => {
    const opt = document.createElement('option');
    opt.value = sample.id;
    opt.textContent = sample.title;
    select.appendChild(opt);
  });
  select.addEventListener('change', () => {
    const sample = SAMPLES.find((x) => x.id === select.value);
    select.value = '';
    if (!sample) {
      return;
    }
    const current = editor.value.trim();
    const isSample = SAMPLES.some((x) => x.markdown.trim() === current);
    if (current && !isSample && !window.confirm('用示例替换当前文本？（当前文本不会保留）')) {
      return;
    }
    editor.value = sample.markdown;
    state.markdown = sample.markdown;
    state.page = 0;
    updateCharCount();
    state.simDirty = true;
    saveNow();
    renderNow();
    editor.focus();
  });
}

// ------------------------------------------------------------------ preview
function renderBody(extra) {
  const s = state.settings;
  const body = {
    markdown: state.markdown,
    page: s.page,
    background: s.background,
    style_preset: s.style_preset || null,
    cjk_source: s.cjk_source,
    mode: s.mode,
    eq_numbers: s.eq_numbers,
    page_index: state.page,
  };
  if (s.fonts.length) {
    body.fonts = s.fonts.slice(); // FONT-030 (optional field): selected custom fonts, highest priority first
  }
  if (s.style_preset) {
    const ov = { seed: s.seed };
    OVERRIDES.forEach((spec) => {
      if (isFiniteNumber(s.overrides[spec.key])) {
        ov[spec.key] = s.overrides[spec.key];
      }
    });
    body.style_overrides = ov;
  }
  return Object.assign(body, extra || {});
}

function revokeStale(urlKey) {
  const list = state.staleUrls[urlKey];
  while (list.length) {
    URL.revokeObjectURL(list.pop());
  }
}

function showSvg(img, svgText, urlKey, emptyEl) {
  const url = URL.createObjectURL(new Blob([svgText], { type: 'image/svg+xml' }));
  if (state[urlKey]) {
    state.staleUrls[urlKey].push(state[urlKey]); // revoked once the new image has loaded
  }
  state[urlKey] = url;
  img.onload = () => {
    img.onload = null;
    img.onerror = null;
    revokeStale(urlKey);
    applyZoom();
  };
  img.onerror = () => {
    img.onload = null;
    img.onerror = null;
    revokeStale(urlKey);
    showBanner('error', '后端返回的 SVG 无法显示。', 'svg');
  };
  img.src = url;
  img.hidden = false;
  emptyEl.hidden = true;
}

function pickSvg(data) {
  if (Array.isArray(data.svgs) && data.svgs.length) {
    state.svgs = data.svgs;
    return data.svgs[clamp(state.page, 0, data.svgs.length - 1)];
  }
  state.svgs = null;
  return data.svg;
}

function updatePager() {
  byId('page-label').textContent = '第 ' + (state.page + 1) + ' / ' + state.pages + ' 页';
  byId('btn-page-prev').disabled = state.page <= 0;
  byId('btn-page-next').disabled = state.page >= state.pages - 1;
}

function setText(el, value) {
  el.textContent = value;
}

function updateStats(stats) {
  const st = stats && typeof stats === 'object' ? stats : {};
  setText(byId('stat-glyphs'), isFiniteNumber(st.glyphs) ? String(st.glyphs) : '–');
  setText(byId('stat-missing'), isFiniteNumber(st.missing_glyphs) ? String(st.missing_glyphs) : '–');
  byId('stat-missing-wrap').classList.toggle('stat-bad', isFiniteNumber(st.missing_glyphs) && st.missing_glyphs > 0);
  setText(byId('stat-strokes'), isFiniteNumber(st.strokes) ? String(st.strokes) : '–');
  setText(byId('stat-ink'), isFiniteNumber(st.ink_length_mm) ? st.ink_length_mm.toFixed(1) + ' mm' : '–');
  const warnings = Array.isArray(st.warnings) ? st.warnings : [];
  setText(byId('stat-warnings'), String(warnings.length));
  const list = byId('warning-list');
  list.textContent = '';
  warnings.forEach((w) => {
    const li = document.createElement('li');
    li.textContent = typeof w === 'string' ? w : JSON.stringify(w);
    list.appendChild(li);
  });
  byId('warnings-box').classList.toggle('has-warnings', warnings.length > 0);
  updateFontStats(st.font_sources);
}

function setPreviewBusy(busy) {
  byId('preview-stage').setAttribute('aria-busy', busy ? 'true' : 'false');
  byId('preview-spinner').hidden = !busy;
}

function scheduleRender(delay) {
  window.clearTimeout(state.renderTimer);
  state.renderTimer = window.setTimeout(renderNow, delay);
}

async function renderNow() {
  window.clearTimeout(state.renderTimer);
  if (state.renderCtl) {
    state.renderCtl.abort();
  }
  if (byteLength(state.markdown) > state.maxBytes) {
    state.renderCtl = null;
    setPreviewBusy(false);
    setRenderStatus('文本超过 ' + fmtBytes(state.maxBytes) + ' 上限，未发送', 'error');
    showBanner('error', 'PAYLOAD_TOO_LARGE：单次文本输入上限为 ' + fmtBytes(state.maxBytes) + '，请拆分后再渲染。', 'render');
    return;
  }
  const ctl = new AbortController();
  state.renderCtl = ctl;
  const seq = ++state.renderSeq;
  setPreviewBusy(true);
  setRenderStatus('渲染中…', 'busy');
  const started = window.performance.now();
  try {
    const data = await apiJson(API.render, { method: 'POST', body: renderBody(), signal: ctl.signal });
    if (seq !== state.renderSeq) {
      return;
    }
    const pages = Number.isInteger(data.pages) && data.pages > 0 ? data.pages : 1;
    state.pages = pages;
    if (Number.isInteger(data.page_index) && data.page_index >= 0 && data.page_index < pages) {
      state.page = data.page_index; // the backend echoes the page it rendered
    }
    if (state.page > pages - 1) {
      state.page = pages - 1;
      if (!Array.isArray(data.svgs)) {
        updatePager();
        scheduleRender(0); // the requested page no longer exists: fetch the last one
        return;
      }
    }
    const svg = pickSvg(data);
    if (typeof svg !== 'string' || svg.indexOf('<svg') === -1) {
      throw new ApiError('BAD_RESPONSE', '渲染结果里没有 SVG。', 200);
    }
    showSvg(byId('preview-img'), svg, 'previewUrl', byId('preview-empty'));
    byId('preview-img').classList.remove('is-stale');
    state.hasPreview = true;
    updatePager();
    updateStats(data.stats);
    const ms = Math.round(window.performance.now() - started);
    setRenderStatus('已渲染 · ' + ms + ' ms', 'ok');
    setConn('ok', '已连接 ' + window.location.host);
    clearBanner('render');
    clearBanner('svg');
  } catch (err) {
    if (isAbort(err) || seq !== state.renderSeq) {
      return;
    }
    if (pageOutOfRange(err)) {
      scheduleRender(0); // the document got shorter while a later page was shown: go to its last page
      return;
    }
    if (state.hasPreview) {
      byId('preview-img').classList.add('is-stale');
    }
    if (err instanceof ApiError && err.code === 'NETWORK') {
      setConn('bad', '未连接');
    }
    setRenderStatus('渲染失败', 'error');
    showBanner('error', '渲染失败 —— ' + describe(err), 'render');
  } finally {
    if (seq === state.renderSeq) {
      setPreviewBusy(false);
      state.renderCtl = null;
    }
  }
}

// backend: page_index past the end is 400 INVALID_MARKDOWN with details.pages = page count
function pageOutOfRange(err) {
  const d = err instanceof ApiError ? err.details : null;
  if (!d || !Number.isInteger(d.pages) || d.pages < 1 || state.page < d.pages) {
    return false;
  }
  state.pages = d.pages;
  state.page = d.pages - 1;
  updatePager();
  return true;
}

function boundsText(err) {
  const d = err instanceof ApiError ? err.details : null;
  return d && isFiniteNumber(d.oob_points) && d.oob_points > 0 ? '（越界点 ' + d.oob_points + ' 个）' : '';
}

function goToPage(delta) {
  const next = clamp(state.page + delta, 0, state.pages - 1);
  if (next === state.page) {
    return;
  }
  state.page = next;
  state.simDirty = true;
  updatePager();
  if (state.svgs && state.svgs[next]) {
    showSvg(byId('preview-img'), state.svgs[next], 'previewUrl', byId('preview-empty'));
  } else {
    renderNow();
  }
  if (state.activeTab === 'simulate') {
    runSimulate();
  }
}

function bindPager() {
  byId('btn-page-prev').addEventListener('click', () => goToPage(-1));
  byId('btn-page-next').addEventListener('click', () => goToPage(1));
  byId('btn-render').addEventListener('click', () => renderNow());
}

// ------------------------------------------------------------------ key / value lists
function kvValue(v) {
  if (typeof v === 'boolean') {
    return v ? '是' : '否';
  }
  if (isFiniteNumber(v)) {
    return fmtNumber(v);
  }
  if (typeof v === 'string') {
    return v;
  }
  if (v === null || v === undefined) {
    return '–';
  }
  const text = JSON.stringify(v);
  return text.length > 160 ? text.slice(0, 157) + '…' : text;
}

function fillKv(dl, entries) {
  dl.textContent = '';
  entries.forEach((pair) => {
    const dt = document.createElement('dt');
    dt.textContent = KV_LABELS[pair[0]] || pair[0];
    dt.title = pair[0];
    const dd = document.createElement('dd');
    dd.textContent = pair[0] === 'estimated_seconds' && isFiniteNumber(pair[1]) ? fmtSeconds(pair[1]) : kvValue(pair[1]);
    if ((pair[0] === 'oob_points' && isFiniteNumber(pair[1]) && pair[1] > 0) ||
        (pair[0] === 'write_locked' && pair[1] === false)) {
      dd.className = 'status-error';
    }
    dl.appendChild(dt);
    dl.appendChild(dd);
  });
}

function scalarEntries(data, skip) {
  const out = [];
  const seen = {};
  const add = (obj) => {
    if (!obj || typeof obj !== 'object' || Array.isArray(obj)) {
      return;
    }
    Object.keys(obj).forEach((k) => {
      if (skip.indexOf(k) !== -1 || seen[k]) {
        return;
      }
      const v = obj[k];
      if (typeof v === 'string' && v.length > 400) {
        return; // never dump big payloads (svg, base64) into the table
      }
      seen[k] = true;
      out.push([k, v]);
    });
  };
  add(data.stats);
  add(data);
  return out;
}

// ------------------------------------------------------------------ simulation
function firstValue() {
  for (let i = 0; i < arguments.length; i++) {
    if (arguments[i] !== undefined && arguments[i] !== null) {
      return arguments[i];
    }
  }
  return undefined;
}

function fmtBox(b) {
  if (!Array.isArray(b) || b.length !== 4 || !b.every(isFiniteNumber)) {
    return b;
  }
  return 'x ' + fmtNumber(b[0]) + '–' + fmtNumber(b[2]) + ' · y ' + fmtNumber(b[1]) + '–' + fmtNumber(b[3]);
}

function fmtLimits(env) {
  if (!isFiniteNumber(env.x_mm) || !isFiniteNumber(env.y_mm)) {
    return undefined;
  }
  return fmtNumber(env.x_mm) + ' × ' + fmtNumber(env.y_mm) + (isFiniteNumber(env.guard_mm) ? '（护栏 ' + fmtNumber(env.guard_mm) + '）' : '');
}

// POST /api/v1/simulate -> stats (simulator summary), gcode_stats (compiler), envelope (soft limits), planner_ms, warnings
function simEntries(data) {
  const st = plainObject(data.stats);
  const g = plainObject(data.gcode_stats);
  const env = plainObject(data.envelope);
  const rows = [
    ['machine', data.machine ? machineLabel(data.machine) : undefined],
    ['estimated_seconds', firstValue(st.est_seconds, st.estimated_seconds, g.estimated_seconds)],
    ['planner_ms', data.planner_ms],
    ['pen_downs', firstValue(st.pen_downs, g.pen_downs)],
    ['z_moves', st.z_moves],
    ['write_mm', firstValue(st.write_mm, g.write_mm)],
    ['travel_mm', firstValue(st.travel_mm, g.travel_mm)],
    ['lines', g.lines],
    ['oob_points', firstValue(st.out_of_bounds, st.oob_points, env.out_of_bounds)],
    ['near_edge_points', firstValue(env.near_edge_points, g.near_edge_points)],
    ['soft_limits_mm', fmtLimits(env)],
    ['bbox_machine', fmtBox(firstValue(st.bbox_machine, env.bbox_machine))],
  ].filter((r) => r[1] !== undefined && r[1] !== null);
  if (rows.length < 3) {
    return scalarEntries(data, ['ok', 'svg', 'stats']); // unknown response shape: show what there is
  }
  const warnings = Array.isArray(data.warnings) ? data.warnings : [];
  if (warnings.length) {
    rows.push(['warnings', warnings.slice(0, 5).join('；') + (warnings.length > 5 ? ' …' : '')]);
  }
  return rows;
}

function setSimBusy(busy) {
  byId('sim-stage').setAttribute('aria-busy', busy ? 'true' : 'false');
  byId('sim-spinner').hidden = !busy;
  byId('btn-simulate').disabled = busy;
}

async function runSimulate() {
  if (state.simCtl) {
    state.simCtl.abort();
  }
  const ctl = new AbortController();
  state.simCtl = ctl;
  const seq = ++state.simSeq;
  setSimBusy(true);
  const status = byId('sim-status');
  status.textContent = '模拟中…';
  status.className = 'render-status status-busy';
  try {
    const body = renderBody({ machine: state.settings.machine });
    const data = await apiJson(API.simulate, { method: 'POST', body: body, signal: ctl.signal });
    if (seq !== state.simSeq) {
      return;
    }
    state.simDirty = false;
    const svg = typeof data.svg === 'string' ? data.svg : '';
    if (svg.indexOf('<svg') !== -1) {
      showSvg(byId('sim-img'), svg, 'simUrl', byId('sim-empty'));
    } else {
      byId('sim-img').hidden = true;
      const empty = byId('sim-empty');
      empty.hidden = false;
      empty.textContent = '后端没有返回模拟图。';
    }
    fillKv(byId('sim-stats'), simEntries(data));
    if (Number.isInteger(data.page_index)) {
      state.page = data.page_index;
    }
    status.textContent = '已模拟第 ' + (state.page + 1) + ' 页 · ' + machineLabel(data.machine || state.settings.machine);
    status.className = 'render-status status-ok';
    clearBanner('simulate');
  } catch (err) {
    if (isAbort(err) || seq !== state.simSeq) {
      return;
    }
    if (pageOutOfRange(err)) {
      window.setTimeout(runSimulate, 0);
      return;
    }
    status.textContent = '模拟失败';
    status.className = 'render-status status-error';
    if (err instanceof ApiError && err.code === 'BOUNDS_EXCEEDED') {
      showBanner('error', '空跑模拟发现越界' + boundsText(err) + ' —— ' + describe(err), 'simulate');
    } else {
      showBanner('error', '空跑模拟失败 —— ' + describe(err), 'simulate');
    }
  } finally {
    if (seq === state.simSeq) {
      setSimBusy(false);
      state.simCtl = null;
    }
  }
}

// ------------------------------------------------------------------ machine console (Mock, read-only)
function logLine(text, kind) {
  const log = byId('machine-log');
  const line = document.createElement('span');
  line.className = 'log-line' + (kind ? ' log-' + kind : '');
  const now = new Date();
  const hh = String(now.getHours()).padStart(2, '0');
  const mm = String(now.getMinutes()).padStart(2, '0');
  const ss = String(now.getSeconds()).padStart(2, '0');
  line.textContent = '[' + hh + ':' + mm + ':' + ss + '] ' + text + '\n';
  log.appendChild(line);
  while (log.childNodes.length > MAX_LOG_LINES) {
    log.removeChild(log.firstChild);
  }
  log.scrollTop = log.scrollHeight;
}

function setMachineBadge(data) {
  const badge = byId('machine-badge');
  const safe = !data || ((data.mode === undefined || data.mode === 'mock') && data.write_locked !== false);
  badge.className = 'badge ' + (safe ? 'badge-safe' : 'badge-danger');
  badge.textContent = safe ? 'Mock · 只读 · write_locked' : '注意：控制器不是 Mock 或未锁定写入';
}

const STATIC_PROBES = ['?', '$G', '$$'];
const EBB_QUERY_LABELS = { V: '固件版本', QP: '笔状态', QM: '电机状态', QS: '步数' };

// GET /api/v1/machine/status -> mode, write_locked, real_port_enabled, machine, display_name, protocol,
// controller, state, banner, status_line, soft_limits_mm, allowed_queries
function statusEntries(data) {
  const rows = [
    ['mode', data.mode],
    ['write_locked', data.write_locked],
    ['real_port_enabled', data.real_port_enabled],
    ['machine', data.display_name || (data.machine ? machineLabel(data.machine) : undefined)],
    ['protocol', data.protocol],
    ['controller', data.controller],
    ['state', data.state],
    ['status_line', data.status_line],
    ['banner', data.banner],
    ['soft_limits_mm', fmtLimits(plainObject(data.soft_limits_mm))],
    ['allowed_queries', Array.isArray(data.allowed_queries) ? data.allowed_queries.join('  ') : undefined],
  ].filter((r) => r[1] !== undefined && r[1] !== null && r[1] !== '');
  return rows.length >= 3 ? rows : scalarEntries(data, ['ok']);
}

// show the read-only queries the backend allows for this machine (GRBL: ? $G $$, EBB: V QP QM QS)
function updateProbeButtons(allowed) {
  const list = Array.isArray(allowed) ? allowed.filter((q) => typeof q === 'string' && q.length > 0) : STATIC_PROBES;
  [byId('btn-probe-status'), byId('btn-probe-gstate'), byId('btn-probe-settings')].forEach((btn) => {
    btn.hidden = list.indexOf(btn.getAttribute('data-command')) === -1;
  });
  const extra = byId('probe-extra');
  extra.textContent = '';
  list.filter((q) => STATIC_PROBES.indexOf(q) === -1).forEach((q) => {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'btn';
    b.textContent = EBB_QUERY_LABELS[q] ? q + ' ' + EBB_QUERY_LABELS[q] : q;
    b.setAttribute('data-command', q);
    b.addEventListener('click', () => probe(q, b));
    extra.appendChild(b);
  });
}

async function refreshMachineStatus() {
  const btn = byId('btn-machine-refresh');
  btn.disabled = true;
  const seq = ++state.statusSeq;
  const machine = state.settings.machine;
  try {
    const url = machine ? API.machineStatus + '?machine=' + encodeURIComponent(machine) : API.machineStatus;
    const data = await apiJson(url);
    if (seq !== state.statusSeq) {
      return;
    }
    if (typeof data.machine === 'string' && typeof data.protocol === 'string') {
      state.machineProtocols[data.machine] = data.protocol;
    }
    setMachineBadge(data);
    fillKv(byId('machine-status'), statusEntries(data));
    updateProbeButtons(data.allowed_queries);
    clearBanner('machine');
  } catch (err) {
    if (seq !== state.statusSeq) {
      return;
    }
    fillKv(byId('machine-status'), [['status', '无法读取：' + describe(err)]]);
    showBanner('error', '读取控制器状态失败 —— ' + describe(err), 'machine');
  } finally {
    btn.disabled = false;
  }
}

function probeReplyLines(data) {
  const keys = ['response', 'reply', 'lines', 'output', 'result'];
  for (let i = 0; i < keys.length; i++) {
    const v = data[keys[i]];
    if (typeof v === 'string' && v.length) {
      return v.split(/\r?\n/).filter((x) => x.length);
    }
    if (Array.isArray(v) && v.length) {
      return v.map((x) => (typeof x === 'string' ? x : JSON.stringify(x)));
    }
  }
  const rest = {};
  Object.keys(data).forEach((k) => {
    if (k !== 'ok' && k !== 'command') {
      rest[k] = data[k];
    }
  });
  return [JSON.stringify(rest)];
}

async function probe(command, button) {
  button.disabled = true;
  logLine('> ' + command, 'cmd');
  try {
    const body = { command: command };
    if (state.settings.machine) {
      body.machine = state.settings.machine;
    }
    const data = await apiJson(API.machineProbe, { method: 'POST', body: body });
    probeReplyLines(data).forEach((line) => logLine(line, 'reply'));
  } catch (err) {
    if (err instanceof ApiError && err.code === 'HARDWARE_LOCKED') {
      logLine('已被后端拒绝（HARDWARE_LOCKED）：' + err.message, 'locked');
    } else {
      logLine('失败：' + describe(err), 'error');
    }
  } finally {
    button.disabled = false;
  }
}

function bindMachine() {
  byId('btn-machine-refresh').addEventListener('click', () => refreshMachineStatus());
  [byId('btn-probe-status'), byId('btn-probe-gstate'), byId('btn-probe-settings')].forEach((btn) => {
    btn.addEventListener('click', () => probe(btn.getAttribute('data-command'), btn));
  });
  byId('btn-log-clear').addEventListener('click', () => {
    byId('machine-log').textContent = '';
  });
  byId('btn-simulate').addEventListener('click', () => runSimulate());
}

// ------------------------------------------------------------------ tabs
const TABS = ['preview', 'simulate', 'machine'];

function activateTab(name, focus) {
  state.activeTab = name;
  TABS.forEach((t) => {
    const tab = byId('tab-' + t);
    const on = t === name;
    tab.setAttribute('aria-selected', on ? 'true' : 'false');
    tab.tabIndex = on ? 0 : -1;
    byId('panel-' + t).hidden = !on;
    if (on && focus) {
      tab.focus();
    }
  });
  if (name === 'simulate' && state.simDirty) {
    runSimulate();
  } else if (name === 'machine') {
    refreshMachineStatus();
  }
}

function bindTabs() {
  TABS.forEach((t, i) => {
    const tab = byId('tab-' + t);
    tab.addEventListener('click', () => activateTab(t, false));
    tab.addEventListener('keydown', (e) => {
      let next = -1;
      if (e.key === 'ArrowRight') {
        next = (i + 1) % TABS.length;
      } else if (e.key === 'ArrowLeft') {
        next = (i + TABS.length - 1) % TABS.length;
      } else if (e.key === 'Home') {
        next = 0;
      } else if (e.key === 'End') {
        next = TABS.length - 1;
      }
      if (next >= 0) {
        e.preventDefault();
        activateTab(TABS[next], true);
      }
    });
  });
}

// ------------------------------------------------------------------ export
function sanitizeName(name) {
  const clean = name.replace(/[\\/:*?"<>|\u0000-\u001f]+/g, '_').replace(/^\.+/, '').trim();
  return clean.slice(0, 120);
}

function filenameFrom(disposition) {
  if (!disposition) {
    return '';
  }
  let m = /filename\*\s*=\s*([^']*)'[^']*'([^;]+)/i.exec(disposition);
  if (m) {
    try {
      return sanitizeName(decodeURIComponent(m[2].trim().replace(/^"|"$/g, '')));
    } catch (err) {
      // malformed percent-encoding: fall back to the plain filename parameter
    }
  }
  m = /filename\s*=\s*"([^"]+)"/i.exec(disposition) || /filename\s*=\s*([^;]+)/i.exec(disposition);
  return m ? sanitizeName(m[1].trim()) : '';
}

function parseStatsHeader(value) {
  if (!value) {
    return null;
  }
  try {
    const data = JSON.parse(value);
    return data && typeof data === 'object' ? data : null;
  } catch (err) {
    return null;
  }
}

function triggerDownload(blob, name) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = name;
  a.rel = 'noopener';
  a.style.display = 'none';
  document.body.appendChild(a);
  a.click();
  a.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 5000);
}

function describeExport(name, size, stats) {
  const parts = ['已导出 ' + name + '（' + fmtBytes(size) + '）'];
  if (stats) {
    if (isFiniteNumber(stats.pages) && stats.pages > 1) {
      parts.push('共 ' + stats.pages + ' 页');
    }
    if (stats.machine) {
      parts.push(machineLabel(stats.machine));
    }
    if (isFiniteNumber(stats.estimated_seconds)) {
      parts.push('预计用时 ' + fmtSeconds(stats.estimated_seconds));
    }
    if (isFiniteNumber(stats.pen_downs)) {
      parts.push('落笔 ' + stats.pen_downs + ' 次');
    }
    if (isFiniteNumber(stats.oob_points)) {
      parts.push('越界点 ' + stats.oob_points);
    }
    if (isFiniteNumber(stats.lines)) {
      parts.push(stats.lines + ' 行');
    }
    if (isFiniteNumber(stats.warnings) && stats.warnings > 0) {
      parts.push('警告 ' + stats.warnings + ' 条');
    }
  }
  return parts.join(' · ');
}

function isEbbMachine(key) {
  const known = state.machineProtocols[key];
  if (known) {
    return known === 'ebb';
  }
  return /axidraw|ebb/i.test(key || '');
}

function exportBody(format) {
  const body = renderBody({ format: format });
  if (ALL_PAGE_FORMATS.indexOf(format) !== -1) {
    delete body.page_index; // backend: no page_index = every page
  }
  const machine = state.settings.machine;
  if (format !== 'ebb' || isEbbMachine(machine)) {
    body.machine = machine; // EBB export with a GRBL machine selected: let the backend pick its EBB (AxiDraw) preset
  }
  return body;
}

function setExportBusy(busy, format) {
  document.querySelectorAll('.export-buttons [data-format]').forEach((btn) => {
    btn.disabled = busy;
    btn.classList.toggle('is-busy', busy && btn.getAttribute('data-format') === format);
  });
}

async function exportFormat(format) {
  if (state.exporting) {
    return;
  }
  if (byteLength(state.markdown) > state.maxBytes) {
    showBanner('error', 'PAYLOAD_TOO_LARGE：单次文本输入上限为 ' + fmtBytes(state.maxBytes) + '，请拆分后再导出。', 'export');
    return;
  }
  state.exporting = true;
  setExportBusy(true, format);
  const out = byId('export-stats');
  out.textContent = '正在导出 ' + format.toUpperCase() + '…';
  out.className = 'export-stats status-busy';
  try {
    const res = await request(API.exportFile, { method: 'POST', body: exportBody(format), accept: '*/*' });
    if (!res.ok) {
      throw errorFrom(res, await readBodyJson(res));
    }
    const blob = await res.blob();
    const name = filenameFrom(res.headers.get('Content-Disposition')) ||
      'sciscribe_p' + (state.page + 1) + '.' + (EXT[format] || format);
    triggerDownload(blob, name);
    const stats = parseStatsHeader(res.headers.get('X-SciScribe-Stats'));
    out.textContent = describeExport(name, blob.size, stats);
    out.className = 'export-stats ' + (stats && isFiniteNumber(stats.oob_points) && stats.oob_points > 0 ? 'status-error' : 'status-ok');
    clearBanner('export');
  } catch (err) {
    out.textContent = '导出失败';
    out.className = 'export-stats status-error';
    if (pageOutOfRange(err)) {
      scheduleRender(0);
      showBanner('error', '当前页已不存在，已切到最后一页，请重新导出。', 'export');
    } else if (err instanceof ApiError && err.code === 'BOUNDS_EXCEEDED') {
      showBanner('error', '导出被拒绝：图形超出机器软限位（BOUNDS_EXCEEDED）' + boundsText(err) + ' —— ' + err.message, 'export');
    } else {
      showBanner('error', '导出 ' + format.toUpperCase() + ' 失败 —— ' + describe(err), 'export');
    }
  } finally {
    state.exporting = false;
    setExportBusy(false, format);
  }
}

function bindExport() {
  document.querySelectorAll('.export-buttons [data-format]').forEach((btn) => {
    btn.addEventListener('click', () => exportFormat(btn.getAttribute('data-format')));
  });
}

// ------------------------------------------------------------------ global keys / banner
function bindGlobal() {
  document.addEventListener('keydown', (e) => {
    const mod = e.ctrlKey || e.metaKey;
    if (!mod || e.altKey) {
      return;
    }
    if (e.key === 'Enter') {
      e.preventDefault();
      renderNow();
    } else if (e.key === 's' || e.key === 'S') {
      e.preventDefault();
      exportFormat('svg');
    }
  });
  byId('banner-close').addEventListener('click', () => clearBanner());
  window.addEventListener('pagehide', () => saveNow()); // pagehide keeps the back/forward cache usable
}

// ------------------------------------------------------------------ start
function init() {
  applySaved(loadSaved());
  const editor = byId('editor');
  editor.value = state.markdown;
  updateCharCount();
  bindControls();
  bindEditor();
  bindPager();
  bindTabs();
  bindMachine();
  bindExport();
  bindGlobal();
  syncControls();
  updatePager();
  loadMeta().then(() => {
    syncControls();
    renderNow();
  });
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', init);
} else {
  init();
}
