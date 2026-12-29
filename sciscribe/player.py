"""Single-file, zero-backend HTML handwriting replay player.

``build_player_html(doc)`` embeds the IR (0.1 mm integer coordinates, writing
order) in one HTML file that animates the document stroke by stroke on a
<canvas>: play/pause, scrubber, speed, page switch, engineering / realistic
pen / pen-up travel overlays.  Open it by double-clicking - no server needed.

Navigation works across the whole document: the "Line" menu lists every line
of every page ("p2 · 3 · label"), ←/→ step line by line and cross page
boundaries, playback turns the page by itself at the end of a page, and the
URL hash ``#p2l5`` (page 2, 5th line of that page, both 1-based) opens a line
directly and is kept up to date on every jump.
"""
from __future__ import annotations

import json

from .ir import INK, DocumentIR


def _page_payload(page) -> dict:
    strokes = []
    line = 0
    text: dict[int, list[str]] = {}
    for g in page.glyphs:
        if g.line >= 0 and g.char:
            text.setdefault(g.line, []).append(g.char)
    for s in page.strokes:
        if s.kind != INK or len(s.points) < 1:
            continue
        if 0 <= s.glyph < len(page.glyphs) and page.glyphs[s.glyph].line >= 0:
            line = page.glyphs[s.glyph].line  # strokes without a glyph (rules, bars) inherit the previous line
        flat = []
        for x, y in s.points:
            flat.append(int(round(x * 10)))
            flat.append(int(round(y * 10)))
        strokes.append([flat, round(s.weight, 2), line])
    labels = {str(k): "".join(v).replace(" ", "")[:14] for k, v in text.items()}
    guides = []
    for s in page.strokes:
        if s.kind != INK:
            guides.append([int(round(v * 10)) for p in s.points for v in p])
    return {"w": page.width, "h": page.height, "s": strokes, "g": guides, "l": labels}


def line_index(pages: list[dict]) -> list[list[int]]:
    """Every written line of the document in writing order: ``[page, line id]``.

    A new entry starts whenever the line id of consecutive strokes changes -
    the same rule the player's timeline uses, so entry k of page p is line k
    of that page's timeline."""
    out: list[list[int]] = []
    for pi, pg in enumerate(pages):
        prev = None
        for _flat, _w, ln in pg["s"]:
            if ln != prev:
                out.append([pi, ln])
                prev = ln
    return out


def build_player_html(doc: DocumentIR, title: str = "sciscribe handwriting replay",
                      write_speed: float = 45.0, travel_speed: float = 120.0) -> str:
    pages = [_page_payload(p) for p in doc.pages]
    data = {"title": title, "pages": pages, "lines": line_index(pages),
            "write_mm_s": write_speed, "travel_mm_s": travel_speed, "pen_s": 0.08}
    payload = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    return _TEMPLATE.replace("__TITLE__", title.replace("<", "&lt;")).replace("__DATA__", payload)


_TEMPLATE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
:root { --bg:#eef0f3; --panel:#ffffff; --text:#1d232b; --muted:#5f6b7a; --accent:#2f6fde; --line:#d6dbe2; }
@media (prefers-color-scheme: dark) { :root { --bg:#16191e; --panel:#20252c; --text:#e6e9ee; --muted:#9aa5b3; --accent:#6ea0ff; --line:#323943; } }
* { box-sizing:border-box; }
body { margin:0; font-family: system-ui, -apple-system, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif; background:var(--bg); color:var(--text); }
header { display:flex; flex-wrap:wrap; gap:10px 18px; align-items:center; padding:10px 16px; background:var(--panel); border-bottom:1px solid var(--line); position:sticky; top:0; z-index:2; }
header h1 { font-size:15px; margin:0 8px 0 0; font-weight:650; }
button, select { font:inherit; font-size:13px; padding:5px 10px; border-radius:7px; border:1px solid var(--line); background:var(--panel); color:var(--text); cursor:pointer; }
button.primary { background:var(--accent); color:#fff; border-color:var(--accent); min-width:76px; }
label { font-size:13px; color:var(--muted); display:inline-flex; gap:5px; align-items:center; cursor:pointer; }
#bar { display:flex; align-items:center; gap:10px; padding:8px 16px; background:var(--panel); border-bottom:1px solid var(--line); }
#scrub { flex:1; accent-color:var(--accent); }
#stat { font-variant-numeric:tabular-nums; font-size:12px; color:var(--muted); min-width:220px; text-align:right; }
#stage { display:flex; justify-content:center; padding:18px 16px 40px; }
canvas { background:#fbfaf5; box-shadow:0 2px 14px rgba(0,0,0,.18); border-radius:2px; max-width:100%; height:auto; }
footer { text-align:center; font-size:12px; color:var(--muted); padding:0 16px 24px; }
</style>
</head>
<body>
<header>
  <h1>✍️ sciscribe · 笔迹回放 Handwriting replay</h1>
  <button id="play" class="primary">▶ 播放 Play</button>
  <button id="restart">⟲ 重来 Restart</button>
  <label>速度 Speed <select id="speed"><option>0.5</option><option selected>1</option><option>2</option><option>5</option><option>20</option><option>100</option></select>×</label>
  <label>页 Page <select id="page"></select></label>
  <label title="← / → 上一行 / 下一行；点击画布跳到该笔">行 Line <select id="line"></select></label>
  <label><input type="radio" name="mode" value="realistic" checked> 拟真笔锋 Realistic</label>
  <label><input type="radio" name="mode" value="engineering"> 纯单线 Single-line</label>
  <label><input type="checkbox" id="travel"> 空跑轨迹 Travel</label>
  <label><input type="checkbox" id="guides" checked> 底线/框 Ruling</label>
  <button id="rec" title="录制当前页为 WebM 视频（适合发 B 站 / README）">⏺ 录制视频 Record</button>
</header>
<div id="bar"><input id="scrub" type="range" min="0" max="1000" value="0"><span id="stat"></span></div>
<div id="stage"><canvas id="cv"></canvas></div>
<footer>同一份单线矢量 IR 也直接编译为 GRBL / Marlin G-code。The same single-line vector IR compiles straight to GRBL / Marlin G-code. · Generated by sciscribe</footer>
<script>
const DATA = __DATA__;
const cv = document.getElementById('cv'), ctx = cv.getContext('2d');
const cache = document.createElement('canvas'), cctx = cache.getContext('2d');
const $ = id => document.getElementById(id);
let pageIdx = 0, timeline = null, t = 0, playing = false, last = 0, scale = 3;
let cacheIdx = -1, cacheKey = '', recorder = null, chunks = [];
let timelines = [], GL = [], GLmap = [], hashBusy = false;

function buildTimeline(p) {
  const segs = [], lines = []; let T = 0, prev = null;
  for (const [flat, w, ln] of p.s) {
    const pts = []; for (let i = 0; i < flat.length; i += 2) pts.push([flat[i] / 10, flat[i + 1] / 10]);
    if (pts.length === 1) pts.push([pts[0][0] + 0.05, pts[0][1]]);
    if (prev) { const d = Math.hypot(pts[0][0] - prev[0], pts[0][1] - prev[1]); T += d / DATA.travel_mm_s + DATA.pen_s;
      segs.push({travel: true, a: prev, b: pts[0], t1: T}); }
    const cum = [0]; for (let i = 1; i < pts.length; i++) cum.push(cum[i - 1] + Math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]));
    const L = cum[cum.length - 1], t0 = T; T += L / DATA.write_mm_s + DATA.pen_s;
    segs.push({travel: false, pts, cum, L, w, t0, t1: T, line: ln}); prev = pts[pts.length - 1];
    if (!lines.length || lines[lines.length - 1].line !== ln) lines.push({line: ln, t: t0});
  }
  return {segs, lines, total: T, strokes: segs.filter(s => !s.travel).length};
}
const realistic = () => document.querySelector('input[name=mode]:checked').value === 'realistic';
function buildIndex() {  // global line list over all pages (DATA.lines, entry k of a page = timeline line k)
  timelines = DATA.pages.map(buildTimeline); GL = []; GLmap = DATA.pages.map(() => []);
  const seen = DATA.pages.map(() => 0);
  for (const [pi, ln] of (DATA.lines || [])) {
    const L = timelines[pi] ? timelines[pi].lines : []; let j = seen[pi]++;
    if (!L[j] || L[j].line !== ln) j = L.findIndex(x => x.line === ln);
    if (j < 0) continue;
    const g = {page: pi, local: j, t: L[j].t, label: (DATA.pages[pi].l || {})[ln] || ''};
    GLmap[pi][j] = GL.length; GL.push(g);
  }
  const sel = $('line'); sel.innerHTML = '';
  GL.forEach((g, i) => { const o = document.createElement('option'); o.value = i;
    o.textContent = `p${g.page + 1} · ${g.local + 1} · ${g.label}`; sel.appendChild(o); });
}
function setup() {
  const p = DATA.pages[pageIdx], dpr = window.devicePixelRatio || 1;
  const avail = Math.min(window.innerWidth - 32, 980);
  scale = Math.max(2, avail / p.w) * dpr;
  cv.width = Math.round(p.w * scale); cv.height = Math.round(p.h * scale);
  cv.style.width = (cv.width / dpr) + 'px';
  timeline = timelines[pageIdx]; t = Math.min(t, timeline.total); cacheKey = '';
  if ($('page').value !== String(pageIdx)) $('page').value = String(pageIdx);
  draw();
}
function lineAt(time) { const L = timeline.lines; let i = 0; while (i + 1 < L.length && L[i + 1].t <= time + 1e-9) i++; return i; }
function currentGlobal() { const m = GLmap[pageIdx] || []; const g = m[lineAt(t)]; return g === undefined ? -1 : g; }
function seek(time) { t = Math.max(0, Math.min(timeline.total, time)); draw(); }
function setHash(h) {  // keep the address bar in step without piling up history entries
  if (location.hash === h) return;
  try { history.replaceState(null, '', h); } catch (err) { hashBusy = true; location.hash = h; }
}
function showPage(pi) { if (pi !== pageIdx) { pageIdx = pi; t = 0; setup(); } }
function gotoGlobal(gi) {
  if (!GL.length) return;
  const g = GL[Math.max(0, Math.min(GL.length - 1, gi))];
  showPage(g.page); seek(g.t); setHash(`#p${g.page + 1}l${g.local + 1}`);
}
function jumpLine(d) {  // ← : start of this line (if already into it), else previous line; → : next line; both cross pages
  if (!GL.length) return;
  const cur = currentGlobal();
  if (cur < 0) { gotoGlobal(d > 0 ? 0 : GL.length - 1); return; }
  if (d === -1 && t > GL[cur].t + 0.3) { gotoGlobal(cur); return; }
  gotoGlobal(cur + d);
}
function gotoHash() {  // #p2l5 = page 2, 5th line of that page; #p2 = top of page 2
  const m = /^#p(\d+)(?:l(\d+))?$/i.exec(location.hash || '');
  if (!m) return false;
  const pi = Math.max(0, Math.min(DATA.pages.length - 1, parseInt(m[1], 10) - 1));
  if (m[2] === undefined) { showPage(pi); seek(0); return true; }
  const loc = Math.max(0, parseInt(m[2], 10) - 1), row = GLmap[pi] || [];
  let gi = row[Math.min(loc, row.length - 1)];
  if (gi === undefined) { showPage(pi); seek(0); return true; }
  gotoGlobal(gi); return true;
}
function resetCache() {
  const p = DATA.pages[pageIdx];
  cache.width = cv.width; cache.height = cv.height;
  cctx.fillStyle = realistic() ? '#fbfaf5' : '#ffffff'; cctx.fillRect(0, 0, cache.width, cache.height);
  cctx.lineCap = 'round'; cctx.lineJoin = 'round';
  if ($('guides').checked) { cctx.strokeStyle = '#a9bfdc'; cctx.lineWidth = Math.max(1, 0.15 * scale);
    for (const g of p.g) { cctx.beginPath(); cctx.moveTo(g[0] / 10 * scale, g[1] / 10 * scale);
      for (let i = 2; i < g.length; i += 2) cctx.lineTo(g[i] / 10 * scale, g[i + 1] / 10 * scale); cctx.stroke(); } }
  cacheIdx = -1; cacheKey = [pageIdx, realistic(), $('travel').checked, $('guides').checked, cv.width].join('|');
}
function partial(seg, frac) {
  if (frac >= 1) return seg.pts;
  const target = seg.L * frac, out = [seg.pts[0]];
  for (let i = 1; i < seg.pts.length; i++) {
    if (seg.cum[i] <= target) { out.push(seg.pts[i]); continue; }
    const a = seg.pts[i - 1], b = seg.pts[i], u = (target - seg.cum[i - 1]) / Math.max(1e-9, seg.cum[i] - seg.cum[i - 1]);
    out.push([a[0] + (b[0] - a[0]) * u, a[1] + (b[1] - a[1]) * u]); break;
  }
  return out;
}
function drawSeg(c, seg, pts) {
  c.lineCap = 'round'; c.lineJoin = 'round';
  if (seg.travel) { if (!$('travel').checked) return; c.save(); c.setLineDash([1.2 * scale, 0.9 * scale]);
    c.strokeStyle = 'rgba(214,40,40,.55)'; c.lineWidth = Math.max(1, 0.15 * scale); c.beginPath();
    c.moveTo(seg.a[0] * scale, seg.a[1] * scale); c.lineTo(seg.b[0] * scale, seg.b[1] * scale); c.stroke(); c.restore(); return; }
  if (pts.length < 2) return;
  if (!realistic()) { c.lineWidth = 0.3 * scale; c.strokeStyle = '#111'; c.beginPath(); c.moveTo(pts[0][0] * scale, pts[0][1] * scale);
    for (let i = 1; i < pts.length; i++) c.lineTo(pts[i][0] * scale, pts[i][1] * scale); c.stroke(); return; }
  const base = 0.42 * scale * (seg.w || 1);
  c.strokeStyle = 'rgba(27,36,51,0.93)';
  for (let i = 1; i < pts.length; i++) {
    const tt = seg.cum[Math.min(i, seg.cum.length - 1)] / Math.max(seg.L, 1e-9);
    const ramp = Math.min(1, tt / 0.12, (1 - tt) / 0.18 + 0.15);
    c.lineWidth = base * (0.65 + 0.35 * Math.max(0, ramp));
    c.beginPath(); c.moveTo(pts[i - 1][0] * scale, pts[i - 1][1] * scale); c.lineTo(pts[i][0] * scale, pts[i][1] * scale); c.stroke();
  }
}
function draw() {
  const segs = timeline.segs;
  let k = 0; while (k < segs.length && segs[k].t1 <= t + 1e-9) k++;  // segs[0..k-1] are complete
  if (cacheKey !== [pageIdx, realistic(), $('travel').checked, $('guides').checked, cv.width].join('|') || k - 1 < cacheIdx) resetCache();
  for (let i = cacheIdx + 1; i < k; i++) drawSeg(cctx, segs[i], segs[i].pts || []);
  cacheIdx = k - 1;
  ctx.setTransform(1, 0, 0, 1, 0, 0); ctx.drawImage(cache, 0, 0);
  let pen = null, down = false;
  const cur = segs[k];
  if (cur && !cur.travel && t > cur.t0) {
    const frac = Math.min(1, (t - cur.t0) / Math.max(1e-9, cur.t1 - cur.t0 - DATA.pen_s));
    const pts = partial(cur, frac); drawSeg(ctx, cur, pts); pen = pts[pts.length - 1]; down = frac < 1;
  } else if (cur) { pen = cur.travel ? cur.a : cur.pts[0]; }
  else if (segs.length) { const l = segs[segs.length - 1]; pen = l.travel ? l.b : l.pts[l.pts.length - 1]; }
  if (pen) { ctx.beginPath(); ctx.arc(pen[0] * scale, pen[1] * scale, 1.1 * scale, 0, 2 * Math.PI);
    ctx.strokeStyle = down ? '#2f6fde' : '#d62828'; ctx.lineWidth = Math.max(1, 0.25 * scale); ctx.stroke(); }
  const done = segs.slice(0, k).filter(s => !s.travel).length;
  $('stat').textContent = `${fmt(t)} / ${fmt(timeline.total)}  ·  笔画 strokes ${done}/${timeline.strokes}`;
  $('scrub').value = Math.round(1000 * t / Math.max(timeline.total, 1e-9));
  const gi = currentGlobal(); if (gi >= 0 && $('line').value !== String(gi)) $('line').value = String(gi);
}
function fmt(s) { const m = Math.floor(s / 60); return `${m}:${String(Math.floor(s % 60)).padStart(2, '0')}`; }
function tick(now) {
  if (!playing) return;
  const dt = Math.min(0.1, (now - last) / 1000); last = now;
  t += dt * parseFloat($('speed').value);
  if (t >= timeline.total) {
    if (!recorder && pageIdx + 1 < DATA.pages.length) {  // end of page: turn over and keep writing
      pageIdx += 1; t = 0; setup(); requestAnimationFrame(tick); return;
    }
    t = timeline.total; playing = false; $('play').textContent = '▶ 播放 Play'; if (recorder) setTimeout(() => recorder && recorder.stop(), 600);
  }
  draw(); if (playing) requestAnimationFrame(tick);
}
$('play').onclick = () => { playing = !playing; $('play').textContent = playing ? '⏸ 暂停 Pause' : '▶ 播放 Play';
  if (playing) { if (t >= timeline.total) t = 0; last = performance.now(); requestAnimationFrame(tick); } };
$('restart').onclick = () => { t = 0; draw(); };
$('scrub').oninput = e => { t = timeline.total * e.target.value / 1000; draw(); };
$('rec').onclick = () => {
  if (recorder) { recorder.stop(); return; }
  if (!cv.captureStream || typeof MediaRecorder === 'undefined') { alert('此浏览器不支持录制 canvas / this browser cannot record a canvas'); return; }
  const mime = ['video/webm;codecs=vp9', 'video/webm;codecs=vp8', 'video/webm'].find(m => MediaRecorder.isTypeSupported(m)) || '';
  recorder = new MediaRecorder(cv.captureStream(30), mime ? {mimeType: mime, videoBitsPerSecond: 8e6} : {});
  chunks = [];
  recorder.ondataavailable = e => { if (e.data && e.data.size) chunks.push(e.data); };
  recorder.onstop = () => { const a = document.createElement('a'); a.href = URL.createObjectURL(new Blob(chunks, {type: 'video/webm'}));
    a.download = `sciscribe_page${pageIdx + 1}.webm`; a.click(); recorder = null; $('rec').textContent = '⏺ 录制视频 Record'; };
  t = 0; draw(); recorder.start(250); $('rec').textContent = '⏹ 停止并保存 Stop & save';
  if (!playing) $('play').click();
};
for (const el of document.querySelectorAll('input[name=mode], #travel, #guides')) el.onchange = draw;
DATA.pages.forEach((_, i) => { const o = document.createElement('option'); o.value = i; o.textContent = i + 1; $('page').appendChild(o); });
$('page').onchange = e => { pageIdx = +e.target.value; t = 0; setup(); setHash(`#p${pageIdx + 1}`); };
$('line').onchange = e => gotoGlobal(+e.target.value);
cv.onclick = e => {  // jump to the stroke nearest to the click
  const r = cv.getBoundingClientRect(), mx = (e.clientX - r.left) / r.width * DATA.pages[pageIdx].w,
        my = (e.clientY - r.top) / r.height * DATA.pages[pageIdx].h;
  let best = null, bd = 1e9;
  for (const s of timeline.segs) { if (s.travel) continue;
    for (const q of s.pts) { const d = (q[0] - mx) ** 2 + (q[1] - my) ** 2; if (d < bd) { bd = d; best = s; } } }
  if (best && bd < 64) { seek(best.t0); const gi = currentGlobal(); if (gi >= 0) setHash(`#p${pageIdx + 1}l${GL[gi].local + 1}`); }
};
window.addEventListener('resize', setup);
window.addEventListener('hashchange', () => { if (hashBusy) { hashBusy = false; return; } gotoHash(); });
document.addEventListener('keydown', e => {
  if (e.target && e.target.tagName === 'SELECT') return;
  if (e.code === 'Space') { e.preventDefault(); $('play').click(); }
  else if (e.code === 'ArrowLeft') { e.preventDefault(); jumpLine(-1); }
  else if (e.code === 'ArrowRight') { e.preventDefault(); jumpLine(1); }
});
buildIndex();
setup();
gotoHash();
</script>
</body>
</html>
"""
