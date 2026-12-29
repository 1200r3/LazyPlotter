// sciscribe phone capture page (UI-020, contract section 4): pick or shoot a photo of a sheet with the
// four corner markers, upload it to POST /api/v1/capture/upload and show the rectified preview, the marker
// detection state and the reprojection error. Plain HTTP on the LAN, no external resources; the DOM is built
// with createElement/textContent only, never from HTML strings.

const MAX_UPLOAD_BYTES = 15 * 1024 * 1024; // contract: single image upload limit 15 MB
// Re-encode to PNG at the detector's own resolution (capture/rectify.py DETECT_MAX_SIDE = 1600): a plain
// standard-library server decodes PNG only (JPEG/HEIC need OpenCV or Pillow), and larger photos are
// downscaled to 1600 px on the computer anyway.
const SHRINK_EDGE_PX = 1600;
const MIN_EDGE_PX = 800;
const UPLOAD_TIMEOUT_MS = 180000;
const GOOD_ERROR_MM = 0.5; // project acceptance: 4-marker rectification error < 0.5 mm
const FAIR_ERROR_MM = 1.0;
const MARKER_NAMES = { 0: '左上', 1: '右上', 2: '右下', 3: '左下' };

const $ = (id) => document.getElementById(id);

const token = new URLSearchParams(window.location.search).get('token') || '';
let pickedFile = null;
let thumbUrl = '';
let busy = false;

function clearChildren(el) {
  while (el.firstChild) {
    el.removeChild(el.firstChild);
  }
}

function setStatus(text, kind) {
  const el = $('status');
  el.textContent = text || '';
  el.className = 'status' + (kind ? ' ' + kind : '');
}

function formatBytes(n) {
  if (!(n >= 0)) {
    return '';
  }
  if (n < 1024) {
    return n + ' B';
  }
  if (n < 1024 * 1024) {
    return (n / 1024).toFixed(0) + ' KB';
  }
  return (n / (1024 * 1024)).toFixed(1) + ' MB';
}

function firstNumber(values) {
  for (let i = 0; i < values.length; i += 1) {
    const v = values[i];
    if (typeof v === 'number' && isFinite(v)) {
      return v;
    }
  }
  return null;
}

function showTokenState() {
  const pill = $('token-state');
  if (token) {
    pill.textContent = '已配对';
    pill.className = 'pill ok';
    pill.title = '本页链接带有电脑端生成的一次性令牌';
  } else {
    pill.textContent = '未带令牌';
    pill.className = 'pill warn';
    pill.title = '请用电脑端显示的二维码打开本页；局域网模式下没有令牌会被拒绝（401）';
  }
}

function resetProgress() {
  const bar = $('progress');
  bar.hidden = true;
  bar.value = 0;
}

function onPick() {
  const input = $('photo');
  const file = input.files && input.files[0] ? input.files[0] : null;
  if (thumbUrl) {
    URL.revokeObjectURL(thumbUrl);
    thumbUrl = '';
  }
  pickedFile = file;
  $('result').hidden = true;
  resetProgress();
  if (!file) {
    $('picked').hidden = true;
    $('upload').disabled = true;
    setStatus('', '');
    return;
  }
  thumbUrl = URL.createObjectURL(file);
  const thumb = $('thumb');
  thumb.onerror = () => {
    $('file-info').textContent = file.name + ' · ' + formatBytes(file.size) + ' · 浏览器无法预览此格式，仍可直接上传';
  };
  thumb.onload = () => {
    $('file-info').textContent = file.name + ' · ' + formatBytes(file.size) + ' · '
      + thumb.naturalWidth + '×' + thumb.naturalHeight + ' 像素';
  };
  thumb.src = thumbUrl;
  $('file-info').textContent = file.name + ' · ' + formatBytes(file.size);
  $('picked').hidden = false;
  $('upload').disabled = false;
  if (file.size > MAX_UPLOAD_BYTES) {
    setStatus('照片超过 15 MB，上传前会自动缩小。', 'warn');
  } else {
    setStatus('已选好照片，点“上传并矫正”。', '');
  }
}

function loadImageElement(file) {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(file);
    const img = new Image();
    img.onload = () => {
      URL.revokeObjectURL(url);
      resolve(img);
    };
    img.onerror = () => {
      URL.revokeObjectURL(url);
      reject(new Error('无法解码图片'));
    };
    img.src = url;
  });
}

// Returns a PNG blob (long edge <= edge px, re-encoded smaller until it fits MAX_UPLOAD_BYTES), or null when
// the original should be sent (already a small enough PNG, or the browser cannot decode the format - e.g.
// HEIC outside Safari - in which case the server decides).
async function shrinkImage(file, edge) {
  let source = null;
  let width = 0;
  let height = 0;
  if (typeof window.createImageBitmap === 'function') {
    try {
      source = await window.createImageBitmap(file);
      width = source.width;
      height = source.height;
    } catch (err) {
      source = null;
    }
  }
  if (!source) {
    try {
      source = await loadImageElement(file);
      width = source.naturalWidth;
      height = source.naturalHeight;
    } catch (err) {
      return null;
    }
  }
  const isPng = file.type === 'image/png';
  let blob = null;
  for (let e = edge; ; e = Math.round(e * 0.8)) {
    const scale = Math.min(1, e / Math.max(width, height, 1));
    if (scale >= 1 && isPng && file.size <= MAX_UPLOAD_BYTES) {
      blob = null;
      break;
    }
    const canvas = document.createElement('canvas');
    canvas.width = Math.max(1, Math.round(width * scale));
    canvas.height = Math.max(1, Math.round(height * scale));
    const ctx = canvas.getContext('2d');
    if (!ctx) {
      blob = null;
      break;
    }
    ctx.drawImage(source, 0, 0, canvas.width, canvas.height);
    blob = await new Promise((resolve) => {
      canvas.toBlob((b) => resolve(b || null), 'image/png');
    });
    if (!blob || blob.size <= MAX_UPLOAD_BYTES || e <= MIN_EDGE_PX) {
      break;
    }
  }
  if (typeof source.close === 'function') {
    source.close();
  }
  return blob;
}

function uploadBlob(blob, filename, pageMm) {
  return new Promise((resolve) => {
    const xhr = new XMLHttpRequest();
    let url = '/api/v1/capture/upload';
    if (token) {
      url += '?token=' + encodeURIComponent(token);
    }
    xhr.open('POST', url);
    if (token) {
      xhr.setRequestHeader('X-SciScribe-Token', token);
    }
    xhr.setRequestHeader('Accept', 'application/json');
    xhr.timeout = UPLOAD_TIMEOUT_MS;
    const bar = $('progress');
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable && event.total > 0) {
        bar.value = Math.round((event.loaded / event.total) * 100);
      }
    };
    xhr.upload.onload = () => {
      bar.removeAttribute('value'); // indeterminate while the computer detects and rectifies
      setStatus('上传完成，电脑正在识别定位码并矫正…', '');
    };
    xhr.onload = () => resolve({ status: xhr.status, text: xhr.responseText || '' });
    xhr.onerror = () => resolve({ status: 0, text: '' });
    xhr.ontimeout = () => resolve({ status: 408, text: '' });
    xhr.onabort = () => resolve({ status: 0, text: '' });
    const form = new FormData();
    form.append('image', blob, filename);
    form.append('page_mm', pageMm);
    xhr.send(form);
  });
}

function parseJson(text) {
  if (!text) {
    return null;
  }
  try {
    return JSON.parse(text);
  } catch (err) {
    return null;
  }
}

function markerNames(ids) {
  return ids.map((id) => (MARKER_NAMES[id] || '?') + '（#' + id + '）').join('、');
}

function errorMessage(status, payload) {
  const error = payload && payload.error ? payload.error : null;
  const code = error && error.code ? error.code : '';
  const message = error && error.message ? String(error.message) : '';
  const details = error && error.details && typeof error.details === 'object' ? error.details : {};
  if (status === 401 || code === 'UNAUTHORIZED') {
    return '令牌无效或已过期：请在电脑上重新显示二维码，再用手机扫码打开本页。';
  }
  if (status === 503) {
    return '电脑上的 sciscribe 暂时无法矫正照片：缺少图像依赖'
      + (message ? '（' + message + '）' : '')
      + (details.install ? '。请在电脑端执行：' + details.install : '。请在电脑端安装 OpenCV 或 Pillow 后重试')
      + '；或勾选“上传前缩小”，手机会先转成 PNG，电脑只装标准库也能矫正。';
  }
  if (status === 413 || code === 'PAYLOAD_TOO_LARGE') {
    return '图片太大（上限 15 MB）：请勾选“上传前缩小”，或把相机分辨率调低后重拍。';
  }
  if (status === 408) {
    return '上传或处理超时：靠近路由器、勾选“上传前缩小”后再试。';
  }
  if (status === 0) {
    return '连不上电脑上的 sciscribe：确认手机和电脑在同一个局域网，并且 sciscribe serve --lan 仍在运行。';
  }
  if (status === 422) {
    const found = detectedMarkerIds(details.markers_found);
    return (message || '照片无法矫正') + '。'
      + (found.length ? '已识别：' + markerNames(found) + '。' : '一个定位码也没有识别到。')
      + '请确认 4 个定位码都完整、清晰地拍进画面，纸张尺寸选择正确。';
  }
  if (message) {
    return message + '（HTTP ' + status + '）';
  }
  return '上传失败（HTTP ' + status + '）。';
}

function detectedMarkerIds(markers) {
  const ids = [];
  const add = (v) => {
    const n = typeof v === 'string' && /^\d+$/.test(v) ? Number(v) : v;
    if (typeof n === 'number' && isFinite(n) && ids.indexOf(n) < 0) {
      ids.push(n);
    }
  };
  if (Array.isArray(markers)) {
    markers.forEach((m) => {
      if (m !== null && typeof m === 'object') {
        add(m.id);
      } else {
        add(m);
      }
    });
  } else if (markers && typeof markers === 'object') {
    Object.keys(markers).forEach((key) => {
      if (markers[key]) {
        add(key);
      }
    });
  }
  return ids;
}

function readError(payload) {
  const value = payload.reprojection_error_mm;
  if (typeof value === 'number' && isFinite(value)) {
    return { rms: value, max: firstNumber([payload.max_error_mm, payload.max_mm]) };
  }
  if (value && typeof value === 'object') {
    return {
      rms: firstNumber([value.rms_mm, value.rms, value.mean_mm, value.mean]),
      max: firstNumber([value.max_mm, value.max]),
    };
  }
  return { rms: firstNumber([payload.rms_mm, payload.error_mm]), max: firstNumber([payload.max_mm]) };
}

function previewSource(png) {
  if (typeof png !== 'string' || !png) {
    return '';
  }
  if (png.indexOf('data:') === 0) {
    return png;
  }
  return 'data:image/png;base64,' + png.replace(/\s+/g, '');
}

function showResult(payload) {
  const err = readError(payload);
  const grade = $('err-grade');
  if (err.rms === null) {
    $('err-value').textContent = '—';
    grade.textContent = '';
    grade.className = 'grade';
  } else {
    $('err-value').textContent = err.rms.toFixed(2) + ' mm'
      + (err.max !== null ? '（最大 ' + err.max.toFixed(2) + ' mm）' : '');
    if (err.rms < GOOD_ERROR_MM) {
      grade.textContent = '合格（< 0.5 mm）';
      grade.className = 'grade ok';
    } else if (err.rms <= FAIR_ERROR_MM) {
      grade.textContent = '一般，可用';
      grade.className = 'grade warn';
    } else {
      grade.textContent = '偏大，建议重拍';
      grade.className = 'grade bad';
    }
  }

  const ids = detectedMarkerIds(payload.markers !== undefined ? payload.markers : payload.markers_found);
  const bitErrors = {};
  if (Array.isArray(payload.markers)) {
    payload.markers.forEach((m) => {
      if (m && typeof m === 'object' && typeof m.bit_errors === 'number' && m.bit_errors > 0) {
        bitErrors[m.id] = m.bit_errors;
      }
    });
  }
  const meta = [];
  if (Array.isArray(payload.page_mm) && payload.page_mm.length === 2) {
    meta.push('纸张 ' + payload.page_mm[0] + '×' + payload.page_mm[1] + ' mm');
  }
  if (typeof payload.preview_px_per_mm === 'number') {
    meta.push('预览 ' + payload.preview_px_per_mm + ' 像素/mm');
  }
  if (typeof payload.detector === 'string' && payload.detector) {
    meta.push('检测器 ' + payload.detector);
  }
  if (typeof payload.seconds === 'number') {
    meta.push('用时 ' + payload.seconds.toFixed(1) + ' s');
  }
  $('result-meta').textContent = meta.join(' · ');
  const list = $('markers');
  clearChildren(list);
  [0, 1, 2, 3].forEach((id) => {
    const li = document.createElement('li');
    const found = ids.indexOf(id) >= 0;
    li.className = found ? 'found' : '';
    li.textContent = (found ? '✓ ' : '✗ ') + MARKER_NAMES[id] + '定位码（#' + id + '）'
      + (bitErrors[id] ? ' · 纠错 ' + bitErrors[id] + ' 位' : '');
    list.appendChild(li);
  });
  const found = [0, 1, 2, 3].filter((id) => ids.indexOf(id) >= 0).length;
  $('marker-summary').textContent = found === 4
    ? '4 个定位码全部检测到。'
    : '检测到 ' + found + '/4 个定位码，矫正精度可能下降，建议重拍。';

  const src = previewSource(payload.preview_png);
  const preview = $('preview');
  const download = $('download');
  if (src) {
    preview.src = src;
    preview.hidden = false;
    download.href = src;
    download.hidden = false;
  } else {
    preview.removeAttribute('src');
    preview.hidden = true;
    download.removeAttribute('href');
    download.hidden = true;
  }

  const warnings = $('warnings');
  clearChildren(warnings);
  const items = Array.isArray(payload.warnings) ? payload.warnings : [];
  items.forEach((w) => {
    const li = document.createElement('li');
    li.textContent = String(w);
    warnings.appendChild(li);
  });

  $('result').hidden = false;
  $('result').scrollIntoView({ behavior: 'smooth', block: 'start' });
}

async function onUpload() {
  if (!pickedFile || busy) {
    return;
  }
  busy = true;
  $('upload').disabled = true;
  $('result').hidden = true;
  try {
    let blob = pickedFile;
    let filename = pickedFile.name || 'photo.jpg';
    if ($('shrink').checked || pickedFile.size > MAX_UPLOAD_BYTES) {
      setStatus('正在缩小照片…', '');
      const small = await shrinkImage(pickedFile, SHRINK_EDGE_PX);
      if (small) {
        blob = small;
        filename = filename.replace(/\.[^.]*$/, '') + '_' + SHRINK_EDGE_PX + '.png';
      }
    }
    if (blob.size > MAX_UPLOAD_BYTES) {
      setStatus(errorMessage(413, null), 'bad');
      return;
    }
    const bar = $('progress');
    bar.hidden = false;
    bar.value = 0;
    setStatus('正在上传（' + formatBytes(blob.size) + '）…', '');
    const res = await uploadBlob(blob, filename, $('page-mm').value || '210x297');
    const payload = parseJson(res.text);
    if (res.status >= 200 && res.status < 300) {
      if (!payload || typeof payload !== 'object') {
        setStatus('电脑返回了无法识别的结果（不是 JSON）。', 'bad');
      } else if (payload.ok === false) {
        setStatus(errorMessage(422, payload), 'bad');
      } else {
        setStatus('矫正完成。', 'ok');
        showResult(payload);
      }
    } else {
      setStatus(errorMessage(res.status, payload), 'bad');
    }
  } catch (err) {
    setStatus('出错了：' + (err && err.message ? err.message : String(err)), 'bad');
  } finally {
    resetProgress();
    busy = false;
    $('upload').disabled = !pickedFile;
  }
}

function onAgain() {
  const input = $('photo');
  input.value = '';
  onPick();
  window.scrollTo(0, 0);
  input.click();
}

function init() {
  showTokenState();
  $('photo').addEventListener('change', onPick);
  $('upload').addEventListener('click', () => {
    onUpload();
  });
  $('again').addEventListener('click', onAgain);
  if (!token) {
    setStatus('提示：本页链接没有令牌。请用电脑端二维码打开，否则局域网模式会拒绝上传。', 'warn');
  }
}

init();
