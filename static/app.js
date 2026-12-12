'use strict';

const $ = id => document.getElementById(id);
const tabs = [...document.querySelectorAll('.input-panel [role="tab"]')];
const input = $('url-input');
const audio = $('audio');
const practiceVideo = $('practice-video');
const viewport = $('video-viewport');
let videoMode = false, videoRequest = 0;
let mirrored = false, zoom = 1, panX = 0, panY = 0, wheelZoomEnabled = false, videoDrag;
function activeMedia() {
  return videoMode ? practiceVideo : audio;
}
const canvas = $('waveform-canvas');
const context = canvas.getContext('2d');
const sessions = new Map();
let track, baseBpm, activeBpm, offsetMs;
let gridMode = 'constant';
let neuralBeatFlags = [], neuralBeatLeds = [];
let practiceRate = 1, countInEnabled = false, countIn = null;
let loopA = null, loopB = null, loopEnabled = false, snapBars = true;
let activeBookmark = null;
let barAnchors = [];
let busy = false;

async function health() {
  const badge = $('health');
  try {
    const info = await (await fetch('/api/health')).json();
    badge.className = info.ffmpeg ? 'ready' : 'warning';
    const ready = info.beat_this ? 'Beat This! 神经网络引擎就绪' : '音频引擎就绪';
    badge.textContent = !info.ffmpeg ? '未安装 ffmpeg' : ready;
    badge.title = info.yt_dlp ? '支持网页解析' : '网页解析需要 yt-dlp';
  } catch {
    badge.className = 'warning';
    badge.textContent = '无法连接音频引擎';
  }
}
health();

function activate(tab) {
  closePreview();
  for (const item of tabs) {
    const selected = item === tab;
    item.setAttribute('aria-selected', selected);
    item.tabIndex = selected ? 0 : -1;
    $(item.getAttribute('aria-controls')).hidden = !selected;
  }
  $('error').hidden = true;
  $('guide').hidden = !!track || tab !== $('url-tab') || busy;
}
tabs.forEach((tab, i) => {
  tab.onclick = () => activate(tab);
  tab.onkeydown = event => {
    const index = {ArrowLeft: (i + tabs.length - 1) % tabs.length, ArrowRight: (i + 1) % tabs.length,
      Home: 0, End: tabs.length - 1}[event.key];
    if (index === undefined) return;
    event.preventDefault();
    activate(tabs[index]);
    tabs[index].focus();
  };
});

function showError(message) {
  $('error').querySelector('span').textContent = message;
  $('error').hidden = false;
}
$('retry').onclick = () => {
  $('error').hidden = true;
  if (!$('url-panel').hidden) {
    input.focus();
    input.select();
  } else if (!$('search-panel').hidden) biliInput.focus();
  else if (!$('playlist-panel').hidden) $('playlist-input').focus();
  else if (!$('upload-panel').hidden) $('choose').focus();
  else $('tap-pad').focus();
};
input.oninput = () => {
  $('clear').hidden = !input.value;
  $('error').hidden = true;
};
$('clear').onclick = () => {
  input.value = '';
  input.oninput();
  input.focus();
};
$('url-panel').onsubmit = event => {
  event.preventDefault();
  analyzeUrl(input.value.trim());
};
function analyzeUrl(url) {
  if (!url) return showError('请先粘贴歌曲网址。');
  try {
    const parsed = new URL(url);
    if (!['http:', 'https:'].includes(parsed.protocol)) throw new TypeError();
    if (/^(127\.|localhost\.?$|\[::1\]$)/.test(parsed.hostname)) {
      return showError('仅支持公网网址，不能访问本机或内网地址。');
    }
  } catch {
    return showError('请输入有效的 HTTP 或 HTTPS 网址。');
  }
  return analyze('url', {'Content-Type': 'application/json'}, JSON.stringify({url}));
}
$('choose').onclick = () => $('file-input').click();
$('file-input').onchange = event => {
  upload(event.target.files[0]);
  event.target.value = '';
};
const dropzone = $('dropzone');
dropzone.ondragover = event => {
  event.preventDefault();
  dropzone.classList.add('drag');
};
dropzone.ondragleave = () => dropzone.classList.remove('drag');
dropzone.ondrop = event => {
  event.preventDefault();
  dropzone.classList.remove('drag');
  upload(event.dataTransfer.files[0]);
};
function upload(file) {
  if (!file || busy) return;
  if (file.size > 50 * 1024 * 1024) return showError('文件过大，单文件上限为 50MB。');
  analyze('upload', {'X-Filename': encodeURIComponent(file.name),
    'Content-Type': file.type || 'application/octet-stream'}, file);
}
function loading(value) {
  busy = value;
  for (const control of [input, $('clear'), $('choose'), $('file-input'), $('analyze-url-btn'),
    $('preview-analyze'), $('bili-expand-results'), ...tabs]) {
    control.disabled = value;
  }
  $('loading').hidden = !value;
  $('guide').hidden = !!track || value || $('url-panel').hidden;
}
async function analyze(kind, headers, body) {
  if (busy) return;
  $('error').hidden = true;
  $('loading').textContent = kind === 'url' ? '正在解析链接并分析节拍…' : '正在分析音频节拍…';
  loading(true);
  stopPlayback();
  try {
    const response = await fetch('/api/analyze-' + kind, {method: 'POST', headers, body});
    const result = await response.json();
    if (!response.ok) return showError(result.error || '分析失败，请重试。');
    sessions.delete(result.record_id);
    sessions.set(result.record_id, result);
    if (sessions.size > 2) sessions.delete(sessions.keys().next().value);
    selectTrack(result);
    refreshLibrary().catch(libraryError);
    return result;
  } catch {
    showError('无法完成检测，请检查本地服务是否正在运行。');
  } finally {
    loading(false);
  }
}

// Use recent intervals so the meter follows tempo changes without reacting to one tap.
let taps = [];
let pulseTimer;
function tap() {
  const now = performance.now();
  if (now - taps.at(-1) > 2500) taps = [];
  taps.push(now);
  const recent = taps.slice(-9);
  const intervals = recent.slice(1).map((t, i) => t - recent[i]);
  const mean = (now - recent[0]) / intervals.length;
  const deviation = Math.sqrt(intervals.reduce((sum, t) => sum + (t - mean) ** 2, 0) / intervals.length);
  $('tap-bpm').textContent = mean > 0 ? (60000 / mean).toFixed(1) : '--.-';
  $('tap-count').textContent = '已打拍 ' + taps.length + ' 次';
  $('stability').textContent = '稳定度 ' + (intervals.length < 2 ? '—' :
    deviation / mean < .05 ? '高' : deviation / mean < .12 ? '中' : '低');
  $('tap-pad').classList.add('hit');
  clearTimeout(pulseTimer);
  pulseTimer = setTimeout(() => $('tap-pad').classList.remove('hit'), 110);
}
$('tap-pad').onclick = tap;
$('tap-reset').onclick = () => {
  taps = [];
  $('tap-bpm').textContent = '--.-';
  $('tap-count').textContent = '已打拍 0 次';
  $('stability').textContent = '稳定度 —';
};
document.addEventListener('keydown', event => {
  if (event.code !== 'Space' || $('detector-view').hidden || $('tap-panel').hidden ||
      event.target.isContentEditable || event.target.matches('input,textarea,select,a,button:not(#tap-pad)')) return;
  event.preventDefault();
  if (!event.repeat) tap();
});

function formatTime(seconds) {
  const pad = num => String(Math.floor(num)).padStart(2, '0');
  return pad(seconds / 60) + ':' + pad(seconds % 60);
}
function selectSavedTrack(item) {
  if (busy) return;
  const analysis = sessions.get(item.id) || {
    ...item, record_id: item.id, bpm: item.detected_bpm, candidates: []
  };
  selectTrack(analysis, item);
}
function renderHistory(items) {
  $('history').hidden = !items.length;
  $('recent').replaceChildren(...items.slice(0, 5).map(item => {
    const entry = element('div', 'recent-entry');
    const button = action('', () => selectSavedTrack(item));
    button.title = item.title;
    button.append(element('span', '', item.title), element('b', '', item.bpm.toFixed(1) + ' BPM'));
    entry.append(button);
    if (item.canonical_url) entry.append(videoLink(item, '↗'));
    return entry;
  }));
}
// Repair older saved detections without smoothing already regularized beats again.
function regularizeBeats(beats, period) {
  const kept = [], filled = [];
  for (const [i, t] of beats.entries()) {
    const last = kept.at(-1);
    if (!kept.length || t - last >= .68 * period) {
      kept.push(t);
    } else {
      const predicted = kept.length > 1 ? kept.at(-2) + period : beats[i + 1] - period;
      if (Math.abs(t - predicted) < Math.abs(last - predicted)) kept[kept.length - 1] = t;
    }
  }
  for (const t of kept) {
    const last = filled.at(-1), gap = t - last;
    if (gap >= 1.5 * period && gap <= 4.5 * period) {
      const steps = Math.round(gap / period);
      for (let j = 1; j < steps; j++) filled.push(last + gap * j / steps);
    }
    filled.push(t);
  }
  return filled;
}
function selectTrack(item, saved = item) {
  stopPlayback();
  closeVideo();
  if (track !== item) setPracticeRate(1);
  loopA = loopB = null;
  activeBookmark = null;
  loopEnabled = false;
  track = item;
  gridMode = 'constant';
  track.beats = regularizeBeats(track.beats || [], 60 / track.bpm);
  neuralBeatFlags = track.beats.map(isDownbeatTime);
  if (!neuralBeatFlags.includes(true)) neuralBeatFlags = track.beats.map((_, i) => i % 4 === 0);
  // Align pickup beats to the first detected downbeat, then reset at every downbeat.
  let barStart = Math.max(0, neuralBeatFlags.indexOf(true));
  neuralBeatLeds = neuralBeatFlags.map((strong, i) => {
    if (strong) barStart = i;
    return ((i - barStart) % 4 + 4) % 4;
  });
  $('error').hidden = $('guide').hidden = true;
  $('result-stage').hidden = false;
  showMetadata(saved);
  const source = {upload: '本地文件', direct: '音频直链', 'yt-dlp': '网页解析'}[track.source_type];
  const engine = {beat_this: 'Beat This!', dsp: 'DSP'}[track.engine];
  $('source').textContent = engine ? source + ' · ' + engine : source;
  $('duration').textContent = formatTime(track.duration);
  $('peaks').replaceChildren(...track.candidates.map(candidate => {
    const button = document.createElement('button');
    button.textContent = candidate.bpm.toFixed(1) + ' BPM';
    button.title = '候选匹配度 ' + Math.round(100 * candidate.score) + '%';
    button.onclick = () => chooseTempo(candidate.bpm, 1);
    return button;
  }));
  offsetMs = 0;
  canvas.setAttribute('aria-valuemax', track.duration);
  $('playback').classList.toggle('uncached', !track.audio_url);
  const canOpenVideo = track.canonical_url || track.source_url || track.has_video;
  $('open-video-btn').disabled = !canOpenVideo;
  $('bookmark-form').reset();
  $('bookmark-status').textContent = '';
  renderBookmarks();
  if (!track.audio_url) loadBookmarks(item);
  $('saved-info').hidden = !!track.audio_url;
  document.querySelector('.candidates').hidden = !track.candidates.length;
  if (track.audio_url) {
    audio.src = track.audio_url;
  } else {
    audio.removeAttribute('src');
    audio.load();
    $('saved-info').textContent = track.source_url ? '音频未缓存 ' : '重新上传本地文件即可试听。';
    if (track.source_url) $('saved-info').append(action('试听/重测', () => retest(item)));
  }
  restoreTempo(saved.bpm);
  if (track.audio_url && canOpenVideo) openVideo('1080');
}
const markings = [[60, 'Largo · 广板'], [76, 'Adagio · 柔板'], [108, 'Andante · 行板'],
  [120, 'Moderato · 中板'], [156, 'Allegro · 快板'], [176, 'Vivace · 活板'],
  [200, 'Presto · 急板'], [Infinity, 'Prestissimo · 最急板']];
function updateConfidenceBadge(bpm, rate) {
  const badge = $('confidence');
  if (Math.abs(bpm - track.bpm) < 0.05) {
    badge.textContent = '置信度' + track.confidence_label + ' · ' + Math.round(100 * track.confidence) + '%';
    badge.className = track.confidence_label === '高' ? 'high' : track.confidence_label === '低' ? 'low' : '';
    return;
  }
  const match = track.candidates.find(c => Math.abs(c.bpm - bpm) <= 0.6);
  if (match) {
    const score = Math.max(0, Math.min(1, track.confidence * match.score));
    const label = score >= 0.72 ? '高' : score >= 0.45 ? '中' : '低';
    badge.textContent = '候选置信度' + label + ' · ' + Math.round(100 * score) + '%';
    badge.className = label === '高' ? 'high' : label === '低' ? 'low' : '';
    return;
  }
  badge.textContent = rate === 1 ? '手动速度' : '手动倍率 · ' + (rate === 0.5 ? '÷2 半速' : '×2 倍速');
  badge.className = '';
}
function setTempo(bpm, rate) {
  baseBpm = bpm;
  activeBpm = bpm * rate;
  $('bpm').textContent = activeBpm.toFixed(1);
  $('marking').textContent = activeBpm === track.bpm ? track.tempo_marking :
    markings.find(([upper]) => activeBpm < upper)[1];
  updateConfidenceBadge(activeBpm, rate);
  [...$('peaks').children].forEach((button, i) =>
    button.setAttribute('aria-pressed', track.candidates[i].bpm === baseBpm));
  for (const button of $('multipliers').children) {
    button.setAttribute('aria-pressed', Number(button.dataset.rate) === rate);
  }
  syncGrid();
}
function restoreTempo(bpm) {
  const ratio = bpm / track.bpm;
  if (ratio === .5 || ratio === 2) setTempo(track.bpm, ratio);
  else setTempo(bpm, 1);
}
function chooseTempo(bpm, rate) {
  setTempo(bpm, rate);
  saveResult({bpm: activeBpm});
}
for (const button of $('multipliers').children) {
  button.onclick = () => chooseTempo(baseBpm, Number(button.dataset.rate));
}
function syncGrid() {
  cancelCountIn();
  const canTrack = track.beats.length >= 4 && Math.abs(activeBpm - track.bpm) < .05;
  if (!canTrack) gridMode = 'constant';
  for (const button of $('beat-grid-mode').children) {
    button.disabled = button.dataset.mode === 'tracked' && !canTrack;
    button.setAttribute('aria-pressed', button.dataset.mode === gridMode);
  }
  const ms = Math.round(offsetMs);
  $('offset').textContent = (ms > 0 ? '+' : '') + ms + 'ms';
  barAnchors = track.audio_url ? getBarAnchors() : [];
  updatePracticeBpm();
  updateLoop();
}
for (const button of $('beat-grid-mode').children) {
  button.onclick = () => { gridMode = button.dataset.mode; syncGrid(); };
}
$('earlier').onclick = () => { offsetMs -= 10; syncGrid(); };
$('later').onclick = () => { offsetMs += 10; syncGrid(); };
$('align').onclick = () => { offsetMs = 0; syncGrid(); };
$('align-now').onclick = () => {
  const now = activeMedia().currentTime;
  let shift;
  if (useNeuralBeats()) {
    shift = Infinity;
    neuralBeatFlags.forEach((strong, i) => {
      if (strong && Math.abs(now - beatTime(i)) < Math.abs(shift)) shift = now - beatTime(i);
    });
  } else {
    const bar = 240 / activeBpm;
    const delta = now - beatTime(0);
    shift = delta - Math.round(delta / bar) * bar;
  }
  offsetMs += shift * 1000;
  syncGrid(); // updateLoop also restarts the click scheduler.
};
function useNeuralBeats() {
  return gridMode === 'tracked';
}
function lowerBound(times, time) {
  let low = 0, high = times.length;
  while (low < high) {
    const mid = Math.floor((low + high) / 2);
    if (times[mid] < time) low = mid + 1;
    else high = mid;
  }
  return low;
}
function isDownbeatTime(t) {
  const times = track.downbeats || [];
  const tolerance = .15 * 60 / track.bpm;
  return times[lowerBound(times, t - tolerance)] <= t + tolerance;
}
function beatTime(n) {
  if (useNeuralBeats()) return (track.beats[n] ?? Infinity) + offsetMs / 1000;
  return track.beat_offset + offsetMs / 1000 + n * 60 / activeBpm;
}
function nextBeat(time) {
  if (useNeuralBeats()) return lowerBound(track.beats, time - offsetMs / 1000);
  return Math.ceil((time - beatTime(0)) * activeBpm / 60);
}
const isStrongBeat = n => useNeuralBeats() ? neuralBeatFlags[n] : ((n % 4) + 4) % 4 === 0;

// Practice speed affects only the media clock. The saved tempo and beat grid stay in song time.
function updatePracticeBpm() {
  $('practice-bpm').hidden = practiceRate === 1;
  $('practice-bpm').textContent = practiceRate === 1 ? '' :
    '练习速度 ' + (activeBpm * practiceRate).toFixed(1) + ' BPM';
}
function setPracticeRate(rate) {
  cancelCountIn();
  practiceRate = rate;
  for (const media of [audio, practiceVideo]) {
    media.preservesPitch = media.mozPreservesPitch = media.webkitPreservesPitch = true;
    media.defaultPlaybackRate = media.playbackRate = practiceRate;
  }
  for (const button of $('practice-rates').children) {
    button.setAttribute('aria-pressed', Number(button.dataset.rate) === rate);
  }
  updatePracticeBpm();
  startClicks();
}
for (const button of $('practice-rates').children) {
  button.onclick = () => setPracticeRate(Number(button.dataset.rate));
}

function clampTime(time) {
  return Math.max(0, Math.min(track.duration, time));
}
function getBarAnchors() {
  if (useNeuralBeats()) {
    return track.beats.filter((_, i) => neuralBeatFlags[i]).map(t => clampTime(t + offsetMs / 1000));
  }
  const anchors = [];
  const origin = track.beat_offset + offsetMs / 1000;
  const bar = 4 * 60 / activeBpm;
  for (let k = Math.ceil(-origin / bar); origin + k * bar <= track.duration; k++) {
    anchors.push(origin + k * bar);
  }
  return anchors;
}
function snapToBar(seconds, snap = snapBars) {
  const time = clampTime(seconds);
  if (!snap || !barAnchors.length) return {time, barIndex: null};
  let i = lowerBound(barAnchors, time);
  if (i && (i === barAnchors.length || time - barAnchors[i - 1] <= barAnchors[i] - time)) i--;
  return {time: barAnchors[i], barIndex: i};
}
function hasLoop() {
  return loopA !== null && loopB !== null && loopB > loopA + .1;
}
function updateLoop() {
  const ready = hasLoop();
  if (!ready) loopEnabled = false;
  $('loop-prev').disabled = $('loop-next').disabled = $('loop-toggle').disabled = !ready;
  $('loop-clear').disabled = loopA === null;
  $('loop-toggle').setAttribute('aria-pressed', loopEnabled);
  $('loop-snap').setAttribute('aria-pressed', snapBars);
  let info = loopA === null ? '未设置循环' : 'A · ' + formatTime(loopA);
  if (ready) {
    const a = barAnchors.indexOf(loopA), b = barAnchors.indexOf(loopB);
    const bars = a >= 0 && b > a ? `第 ${a + 1}–${b} 小节 · ` : '';
    info = bars + formatTime(loopA) + ' – ' + formatTime(loopB);
  }
  $('loop-info').textContent = info;
  if (activeBookmark && (activeBookmark.start_time !== loopA || activeBookmark.end_time !== loopB)) {
    activeBookmark = null;
  }
  for (const chip of $('bookmark-list').children) {
    chip.classList.toggle('active', loopEnabled && +chip.dataset.id === activeBookmark?.id);
  }
  draw();
  startClicks();
}
$('loop-set-a').onclick = () => {
  loopA = snapToBar(activeMedia().currentTime).time;
  if (!hasLoop()) loopB = null;
  loopEnabled = hasLoop();
  updateLoop();
};
$('loop-set-b').onclick = () => {
  loopB = snapToBar(activeMedia().currentTime).time;
  if (loopA === null) loopA = barAnchors[lowerBound(barAnchors, loopB) - 4] ?? 0;
  if (!hasLoop()) {
    const i = barAnchors.indexOf(loopA);
    loopB = (i >= 0 ? barAnchors[i + 4] : null) ?? clampTime(loopA + 16 * 60 / activeBpm);
  }
  if (!hasLoop()) loopB = null;
  loopEnabled = hasLoop();
  updateLoop();
};
function shiftLoop(direction) {
  const a = barAnchors.indexOf(loopA), b = barAnchors.indexOf(loopB);
  if (snapBars && a >= 0 && b > a) {
    const span = b - a;
    const start = Math.max(0, Math.min(barAnchors.length - 1 - span, a + direction * span));
    loopA = barAnchors[start];
    loopB = barAnchors[start + span];
  } else {
    const span = loopB - loopA;
    loopA = Math.max(0, Math.min(track.duration - span, loopA + direction * span));
    loopB = clampTime(loopA + span);
  }
  if (!activeMedia().paused || countIn) seek(loopA);
  updateLoop();
}
$('loop-prev').onclick = () => shiftLoop(-1);
$('loop-next').onclick = () => shiftLoop(1);
$('loop-toggle').onclick = () => { loopEnabled = !loopEnabled; updateLoop(); };
$('loop-snap').onclick = () => { snapBars = !snapBars; updateLoop(); };
$('loop-clear').onclick = () => { loopA = loopB = null; updateLoop(); };
document.addEventListener('keydown', event => {
  if (event.defaultPrevented || $('detector-view').hidden || $('result-stage').hidden || !track?.audio_url ||
      event.ctrlKey || event.metaKey || event.altKey || event.repeat ||
      event.target.closest?.('input,textarea,select,[contenteditable],#search-panel,#video-preview-popover')) return;
  const id = {
    Space: $('tap-panel').hidden && 'play-btn',
    ArrowLeft: event.shiftKey ? 'step-prev-frame' : 'step-prev-beat',
    ArrowRight: event.shiftKey ? 'step-next-frame' : 'step-next-beat',
    KeyM: !$('video-stage').hidden && 'video-mirror', KeyF: 'immersive-toggle',
    KeyD: document.body.classList.contains('immersive-practice') && 'immersive-drawer-toggle',
    KeyA: 'loop-set-a', KeyB: 'loop-set-b', KeyL: 'loop-toggle',
    BracketLeft: 'loop-prev', BracketRight: 'loop-next'}[event.code];
  if (!id || $(id).disabled) return;
  event.preventDefault();
  $(id).click();
});

const colors = getComputedStyle(document.documentElement);
const played = colors.getPropertyValue('--ink');
const unplayed = colors.getPropertyValue('--border-strong');
const accent = colors.getPropertyValue('--accent');
function draw() {
  if (!track?.waveform || !canvas.clientWidth) return;
  const width = canvas.clientWidth, height = canvas.clientHeight;
  const scale = window.devicePixelRatio || 1;
  if (canvas.width !== Math.round(width * scale) || canvas.height !== Math.round(height * scale)) {
    canvas.width = Math.round(width * scale);
    canvas.height = Math.round(height * scale);
  }
  context.setTransform(scale, 0, 0, scale, 0, 0);
  context.clearRect(0, 0, width, height);
  const time = activeMedia().currentTime;
  const pxPerSecond = width / track.duration;
  const x = time * pxPerSecond;
  const step = Math.min(track.analyzed_duration, track.duration) * pxPerSecond / track.waveform.length;
  track.waveform.forEach((peak, i) => {
    const h = Math.max(2, peak * height * .72);
    context.fillStyle = i * step < x ? played : unplayed;
    context.fillRect(i * step, (height - h) / 2, Math.max(.6, step * .72), h);
  });
  context.fillStyle = accent;
  // Bound drawing work when the beat grid is denser than the display pixels.
  const stride = useNeuralBeats() ? 1 : Math.max(1, Math.floor(activeBpm / (60 * pxPerSecond)));
  for (let n = nextBeat(0); beatTime(n) < track.duration; n += stride) {
    const strong = isStrongBeat(n);
    const margin = strong ? 5 : 14;
    context.globalAlpha = strong ? .45 : .2;
    context.fillRect(Math.round(beatTime(n) * pxPerSecond), margin, 1, height - margin * 2);
  }
  context.globalAlpha = 1;
  context.fillRect(Math.min(width - 2, Math.round(x)), 0, 2, height);
  if (loopA !== null) {
    if (loopB !== null) {
      context.fillStyle = 'rgba(217, 75, 31, 0.13)';
      context.fillRect(loopA * pxPerSecond, 0, (loopB - loopA) * pxPerSecond, height);
    }
    let previousFlag = -18;
    for (const [label, time] of [['A', loopA], ['B', loopB]]) {
      if (time === null) continue;
      const line = Math.max(0, Math.min(width - 2, Math.round(time * pxPerSecond) - 1));
      const flag = Math.max(0, Math.min(width - 18, label === 'A' ? line - 16 : line));
      const top = flag < previousFlag + 18 ? 18 : 0;
      previousFlag = flag;
      context.fillStyle = accent;
      context.fillRect(line, 0, 2, height);
      context.fillRect(flag, top, 18, 18);
      context.fillStyle = 'white';
      context.font = 'bold 12px sans-serif';
      context.fillText(label, flag + 5, top + 13);
    }
  }
  $('position').textContent = formatTime(time) + ' / ' + formatTime(track.duration);
  canvas.setAttribute('aria-valuenow', time.toFixed(2));
  canvas.setAttribute('aria-valuetext', $('position').textContent);
}
new ResizeObserver(draw).observe(canvas);
function seek(time) {
  cancelCountIn();
  activeMedia().currentTime = clampTime(time);
  draw();
}
function step(direction, frame) {
  stopPlayback();
  const now = activeMedia().currentTime;
  let target = now + direction * (frame ? 1 / 30 : 60 / activeBpm);
  if (!frame && useNeuralBeats()) {
    const index = direction > 0 ? nextBeat(now + .001) : nextBeat(now - .001) - 1;
    if (index >= 0 && index < track.beats.length) target = beatTime(index);
  }
  seek(target);
}
$('step-prev-beat').onclick = () => step(-1, false);
$('step-next-beat').onclick = () => step(1, false);
$('step-prev-frame').onclick = () => step(-1, true);
$('step-next-frame').onclick = () => step(1, true);

let dragMarker = null;
function markerAt(event) {
  const rect = canvas.getBoundingClientRect();
  const distance = t => t === null ? Infinity : Math.abs(event.clientX - rect.left - t * rect.width / track.duration);
  const a = distance(loopA), b = distance(loopB);
  return Math.min(a, b) > 10 ? null : a <= b ? 'A' : 'B';
}
function seekPointer(event) {
  const rect = canvas.getBoundingClientRect();
  const seconds = (event.clientX - rect.left) / rect.width * track.duration;
  if (!dragMarker) return seek(seconds);
  const {time} = snapToBar(seconds);
  if (dragMarker === 'A' && time !== loopA && (loopB === null || time < loopB - .1)) loopA = time;
  else if (dragMarker === 'B' && time !== loopB && time > loopA + .1) loopB = time;
  else return;
  updateLoop();
}
canvas.onpointerdown = event => {
  if (!event.isPrimary) return;
  canvas.setPointerCapture(event.pointerId);
  dragMarker = markerAt(event);
  if (!dragMarker) seekPointer(event);
};
canvas.onpointermove = event => {
  if (canvas.hasPointerCapture(event.pointerId)) seekPointer(event);
  else canvas.style.cursor = markerAt(event) ? 'ew-resize' : '';
};
canvas.onpointerup = event => {
  if (dragMarker && canvas.hasPointerCapture(event.pointerId)) seekPointer(event);
};
canvas.onlostpointercapture = () => { dragMarker = null; };
canvas.onkeydown = event => {
  const target = {Home: 0, End: track.duration}[event.key];
  if (target === undefined) return;
  event.preventDefault();
  seek(target);
};

// The media element is the master clock. Cancel queued oscillators on any discontinuity.
let ctx, clickVolume, enabled = false, running = false, timer, animation, beatIndex;
const queued = new Set();
const metro = $('metro');
const mute = $('media-mute');
mute.onclick = () => {
  const muted = !audio.muted;
  audio.muted = practiceVideo.muted = muted;
  mute.setAttribute('aria-pressed', muted);
  mute.textContent = muted ? '静音' : '原声';
  mute.title = muted ? '恢复原声' : '原声静音';
};
for (const slider of $('mixer-controls').querySelectorAll('input')) {
  const key = 'OTALAB.' + slider.id;
  try {
    slider.value = localStorage.getItem(key) ?? localStorage.getItem('TempoPulse.' + slider.id) ?? slider.value;
  } catch { /* Storage may be blocked in private browsing. */ }
  slider.oninput = () => {
    if (slider.id === 'media-volume') {
      audio.volume = practiceVideo.volume = slider.valueAsNumber / 100;
    } else if (clickVolume) {
      const gain = clickVolume.gain, now = ctx.currentTime;
      gain.cancelScheduledValues(now);
      gain.setValueAtTime(gain.value, now);
      gain.linearRampToValueAtTime(.48 * slider.valueAsNumber / 100, now + .01);
    }
    try { localStorage.setItem(key, slider.value); } catch { /* Keep this session's mix. */ }
  };
}
audio.volume = practiceVideo.volume = $('media-volume').valueAsNumber / 100;
function clickAt(when, strong, queue) {
  if (!clickVolume) {
    clickVolume = ctx.createGain();
    clickVolume.gain.value = .48 * $('metro-volume').valueAsNumber / 100;
    clickVolume.connect(ctx.destination);
  }
  const osc = ctx.createOscillator(), gain = ctx.createGain();
  osc.frequency.value = strong ? 1200 : 800;
  gain.gain.setValueAtTime(1, when);
  gain.gain.exponentialRampToValueAtTime(.0001, when + .025);
  osc.connect(gain).connect(clickVolume);
  queue.add(osc);
  osc.onended = () => queue.delete(osc);
  osc.start(when);
  osc.stop(when + .025);
  return osc;
}
function stopClicks() {
  clearInterval(timer);
  for (const osc of queued) {
    osc.stop();
    clearTimeout(osc.flash);
  }
  queued.clear();
  metro.classList.remove('beat');
}
function wrapLoop() {
  const media = activeMedia();
  if (!loopEnabled || media.paused || media.seeking || media.currentTime < loopB - .02) return false;
  media.currentTime = loopA;
  stopClicks(); // The seeked event restarts the scheduler at A.
  return true;
}
function schedule() {
  if (wrapLoop() || !enabled || activeMedia().paused || activeMedia().seeking) return;
  const now = activeMedia().currentTime;
  const end = loopEnabled ? loopB : track.duration;
  if (beatTime(beatIndex) < now - .08 * practiceRate) beatIndex = nextBeat(now - .015);
  while (beatTime(beatIndex) <= now + .15 * practiceRate && beatTime(beatIndex) < end) {
    const realDelay = Math.max(0, (beatTime(beatIndex) - now) / practiceRate);
    const osc = clickAt(ctx.currentTime + realDelay, isStrongBeat(beatIndex), queued);
    osc.flash = setTimeout(() => {
      metro.classList.add('beat');
      setTimeout(() => metro.classList.remove('beat'), 90);
    }, realDelay * 1000);
    beatIndex++;
  }
}
function startClicks() {
  stopClicks();
  if ((!enabled && !loopEnabled) || !running || activeMedia().paused || activeMedia().seeking) return;
  beatIndex = nextBeat(activeMedia().currentTime - .01);
  timer = setInterval(schedule, 25);
  schedule();
}
metro.onclick = async () => {
  try {
    if (!enabled) {
      ctx ||= new AudioContext();
      await ctx.resume();
    }
    enabled = !enabled;
    metro.setAttribute('aria-pressed', enabled);
    startClicks();
  } catch {
    showError('无法开启节拍器，请检查浏览器的音频权限。');
  }
};

let litBeat = -1;
function lightBeat(index) {
  if (litBeat === index) return;
  const leds = $('beat-leds').children;
  if (litBeat >= 0) leds[litBeat].classList.remove('active');
  if (index >= 0) leds[index].classList.add('active');
  litBeat = index;
}
function playbackBeat() {
  const n = nextBeat(activeMedia().currentTime + 1e-6) - 1;
  if (!useNeuralBeats()) return (n % 4 + 4) % 4;
  if (n < 0 || (n === track.beats.length - 1 && activeMedia().currentTime - beatTime(n) >= 60 / activeBpm)) return -1;
  return neuralBeatLeds[n];
}
function updatePlayButton() {
  const playing = countIn || !activeMedia().paused;
  $('play-btn').querySelector('use').setAttribute('href', playing ? '#pause' : '#play');
  $('play-btn').querySelector('span').textContent = playing ? '暂停' : '播放';
}
function cancelCountIn() {
  if (!countIn) return;
  clearTimeout(countIn.timer);
  for (const osc of countIn.clicks) osc.stop();
  countIn = null;
  $('count-in-status').textContent = '';
  lightBeat(-1);
  updatePlayButton();
}
function stopPlayback() {
  cancelCountIn();
  activeMedia().pause();
  cancelAnimationFrame(animation);
  running = false;
  stopClicks();
  lightBeat(-1);
  updatePlayButton();
}
$('count-in-toggle').onclick = () => {
  countInEnabled = !countInEnabled;
  $('count-in-toggle').setAttribute('aria-pressed', countInEnabled);
  if (!countInEnabled) cancelCountIn();
};
async function playMedia() {
  closePreview();
  try {
    await activeMedia().play();
  } catch (error) {
    if (error.name !== 'AbortError') showError('无法播放音频，请检查浏览器格式支持或重新检测。');
  }
}
async function startCountIn() {
  const pending = countIn = {clicks: new Set()};
  updatePlayButton();
  ctx ||= new AudioContext();
  await ctx.resume();
  if (countIn !== pending) return;
  const beatSec = 60 / (activeBpm * practiceRate);
  const start = ctx.currentTime;
  for (let i = 0; i < 4; i++) clickAt(start + i * beatSec, i === 0, pending.clicks);
  // Read the audio clock on each tick so late UI callbacks don't shift the entry beat.
  function tick() {
    if (countIn !== pending) return;
    const elapsed = ctx.currentTime - start;
    const i = Math.floor(elapsed / beatSec);
    if (i >= 4) {
      cancelCountIn();
      return playMedia();
    }
    lightBeat(i);
    $('count-in-status').textContent = '预备拍 ' + (i + 1);
    pending.timer = setTimeout(tick, Math.max(1, ((i + 1) * beatSec - elapsed) * 1000));
  }
  tick();
}
$('play-btn').onclick = async () => {
  const media = activeMedia();
  if (countIn || !media.paused) return stopPlayback();
  closePreview();
  try {
    if (countInEnabled) {
      if (loopEnabled) media.currentTime = loopA;
      return await startCountIn();
    }
    if (loopEnabled && (media.currentTime < loopA - .05 || media.currentTime >= loopB - .05)) {
      media.currentTime = loopA;
    }
    if (enabled) await ctx.resume();
    await playMedia();
  } catch {
    cancelCountIn();
    showError('无法开始播放，请检查浏览器的音频权限。');
  }
};
function updatePlayback() {
  const media = activeMedia();
  running = !media.paused && !media.seeking && media.readyState >= 3;
  updatePlayButton();
  cancelAnimationFrame(animation);
  function frame() {
    if (running) wrapLoop();
    if (!countIn) lightBeat(running ? playbackBeat() : -1);
    draw();
    if (running) animation = requestAnimationFrame(frame);
  }
  frame();
  startClicks();
}
for (const media of [audio, practiceVideo]) {
  for (const name of ['playing', 'pause', 'ended', 'seeking', 'seeked', 'waiting', 'loadedmetadata']) {
    media.addEventListener(name, () => {
      if (media !== activeMedia()) return;
      updatePlayback();
      // Short loops at the media boundary can end between scheduler ticks.
      if (name === 'ended' && loopEnabled && media.ended) {
        media.currentTime = loopA;
        playMedia();
      }
    });
  }
}

// Keep the previous player usable until the replacement has valid metadata.
function switchMedia(toVideo) {
  if (videoMode === toVideo) return;
  const previous = activeMedia();
  const resume = !previous.paused;
  const time = previous.currentTime;
  previous.pause();
  stopClicks();
  videoMode = toVideo;
  const media = activeMedia();
  media.preservesPitch = true;
  media.playbackRate = practiceRate;
  media.currentTime = clampTime(time);
  updatePlayback();
  if (resume) playMedia();
}
const drawerToggle = $('immersive-drawer-toggle');
function setDrawer(open) {
  document.body.classList.toggle('immersive-drawer-open', open);
  drawerToggle.setAttribute('aria-pressed', open);
}
drawerToggle.onclick = () => setDrawer(!document.body.classList.contains('immersive-drawer-open'));
$('immersive-drawer-close').onclick = () => {
  setDrawer(false);
  drawerToggle.focus();
};
function setImmersive(value) {
  setDrawer(false);
  document.body.classList.toggle('immersive-practice', value);
  $('immersive-toggle').setAttribute('aria-pressed', value);
  $('immersive-toggle').textContent = value ? '退出沉浸 (F / Esc)' : '沉浸模式';
  $('immersive-exit').hidden = !value || !$('video-stage').hidden;
  if (!$('immersive-exit').hidden) $('immersive-exit').before(drawerToggle);
  else $('immersive-toggle').before(drawerToggle);
  if (value) {
    closePreview();
    window.scrollTo(0, 0);
  }
}
$('immersive-toggle').onclick = () => setImmersive(!document.body.classList.contains('immersive-practice'));
$('immersive-exit').onclick = () => setImmersive(false);

function updateVideoView() {
  const maxX = viewport.clientWidth * (zoom - 1) / 2;
  const maxY = viewport.clientHeight * (zoom - 1) / 2;
  panX = Math.max(-maxX, Math.min(maxX, panX));
  panY = Math.max(-maxY, Math.min(maxY, panY));
  practiceVideo.style.transform = `translate(${panX}px, ${panY}px) scale(${zoom}) scaleX(${mirrored ? -1 : 1})`;
  viewport.classList.toggle('zoomed', zoom > 1);
  viewport.classList.toggle('wheel-zoom-active', wheelZoomEnabled);
  $('video-wheel-zoom').setAttribute('aria-pressed', wheelZoomEnabled);
  $('video-zoom-readout').textContent = zoom.toFixed(1) + '×';
  $('video-mirror').setAttribute('aria-pressed', mirrored);
  for (const button of $('video-zoom').children) {
    button.setAttribute('aria-pressed', +button.dataset.zoom === zoom);
  }
}
new ResizeObserver(updateVideoView).observe(viewport);
$('video-wheel-zoom').onclick = () => {
  wheelZoomEnabled = !wheelZoomEnabled;
  updateVideoView();
};
$('video-mirror').onclick = () => {
  mirrored = !mirrored;
  updateVideoView();
};
for (const button of $('video-zoom').children) {
  button.onclick = () => {
    zoom = +button.dataset.zoom;
    updateVideoView();
  };
}
function cancelVideoDrag() {
  videoDrag = null;
}
function resetView() {
  cancelVideoDrag();
  zoom = 1;
  panX = panY = 0;
  updateVideoView();
}
$('video-reset-view').onclick = viewport.ondblclick = resetView;
viewport.addEventListener('wheel', event => {
  if (!wheelZoomEnabled || !event.deltaY) return;
  event.preventDefault();
  const rect = viewport.getBoundingClientRect();
  const mx = event.clientX - rect.left - rect.width / 2;
  const my = event.clientY - rect.top - rect.height / 2;
  const next = Math.min(4, zoom * Math.exp(-event.deltaY * .002));
  if (next <= 1.02) return resetView();
  panX = mx - (mx - panX) * (next / zoom);
  panY = my - (my - panY) * (next / zoom);
  zoom = next;
  updateVideoView();
}, {passive: false});
viewport.onpointerdown = event => {
  if (!videoMode || !event.isPrimary || event.button !== 0) return;
  viewport.setPointerCapture(event.pointerId);
  videoDrag = {id: event.pointerId, x: event.clientX, y: event.clientY, panX, panY, moved: false};
};
viewport.onpointermove = viewport.onpointerup = event => {
  const drag = videoDrag;
  if (!drag || drag.id !== event.pointerId) return;
  const dx = event.clientX - drag.x, dy = event.clientY - drag.y;
  if (Math.hypot(dx, dy) >= 5) drag.moved = true;
  if (drag.moved && zoom > 1) {
    panX = drag.panX + dx;
    panY = drag.panY + dy;
    updateVideoView();
  }
  if (event.type === 'pointerup') {
    cancelVideoDrag();
    if (!drag.moved) $('play-btn').click();
  }
};
viewport.onpointercancel = viewport.onlostpointercapture = cancelVideoDrag;

function releaseVideo() {
  cancelVideoDrag();
  switchMedia(false);
  practiceVideo.onloadedmetadata = practiceVideo.onerror = null;
  practiceVideo.removeAttribute('src');
  practiceVideo.load();
}
function showVideoStage(visible) {
  $('video-stage').hidden = !visible;
  $('open-video-btn').hidden = visible;
  document.querySelector('main').classList.toggle('video-open', visible);
  $('result-stage').classList.toggle('video-open', visible);
}
function closeVideo() {
  videoRequest++;
  setImmersive(false);
  wheelZoomEnabled = false;
  if ($('video-stage').hidden) return;
  releaseVideo();
  showVideoStage(false);
  mirrored = false;
  resetView();
}
$('video-close').onclick = closeVideo;

async function restoreAudio() {
  if (track.audio_url) return true;
  const url = track.source_url || track.canonical_url;
  if (!url || busy) return false;
  return Boolean(await analyze('url', {'Content-Type': 'application/json'}, JSON.stringify({url})));
}
async function openVideo(quality) {
  // Reanalysis selects the cached track and starts its own video request.
  if (!track.audio_url) return restoreAudio();
  const version = ++videoRequest;
  const local = track.has_video && track.source_type !== 'yt-dlp';
  const status = $('video-status');
  showVideoStage(true);
  if (!$('immersive-exit').hidden) $('immersive-toggle').before(drawerToggle);
  $('immersive-exit').hidden = true;
  $('video-quality').hidden = local;
  function showStatus(message, loading = false) {
    status.textContent = message;
    status.hidden = !message;
    for (const button of $('video-quality').children) {
      button.disabled = loading;
      button.setAttribute('aria-pressed', button.dataset.quality === quality);
    }
  }
  showStatus(local ? '正在加载视频…' : `正在加载 ${quality}P 视频流…`, true);
  try {
    const url = local ? track.audio_url : (await request('/api/fetch-video', 'POST', {
      url: track.source_url || track.canonical_url, quality
    })).video_url;
    if (version !== videoRequest) return;
    releaseVideo();
    practiceVideo.onerror = () => {
      releaseVideo();
      showStatus('无法播放此视频，请切换画质或关闭视频继续试听。');
    };
    practiceVideo.onloadedmetadata = () => {
      if (!practiceVideo.videoWidth) return practiceVideo.onerror();
      switchMedia(true);
      showStatus('');
    };
    practiceVideo.src = url;
  } catch (error) {
    if (version !== videoRequest) return;
    releaseVideo();
    showStatus(error.message);
  }
}
$('open-video-btn').onclick = () => {
  openVideo('1080');
  if (!track.audio_url) return;
  if (window.matchMedia('(min-width: 1280px)').matches) $('playback').scrollIntoView({block: 'start'});
  else $('video-stage').scrollIntoView({block: 'nearest'});
};
for (const button of $('video-quality').children) {
  button.onclick = () => {
    if (!videoMode || button.getAttribute('aria-pressed') !== 'true') openVideo(button.dataset.quality);
  };
}

async function loadBookmarks(item) {
  try {
    const data = await request(`/api/library/${item.record_id}/bookmarks`);
    item.bookmarks = data.bookmarks;
    if (track === item) renderBookmarks();
  } catch (error) {
    if (track === item) $('bookmark-status').textContent = error.message;
  }
}
function applyBookmark(bookmark) {
  activeBookmark = bookmark;
  loopA = bookmark.start_time;
  loopB = bookmark.end_time;
  loopEnabled = true;
  seek(loopA);
  updateLoop();
}
function renderBookmarks() {
  const item = track;
  $('bookmark-list').replaceChildren(...(item.bookmarks || []).map(bookmark => {
    const chip = element('div', 'bookmark');
    chip.dataset.id = bookmark.id;
    const range = bookmark.start_bar && bookmark.end_bar ?
      `第 ${bookmark.start_bar}–${bookmark.end_bar} 小节 · ` : '';
    const jump = action('', async () => {
      if (await restoreAudio()) applyBookmark(bookmark);
    }, 'bookmark-jump');
    jump.disabled = !(item.audio_url || item.source_url || item.canonical_url);
    jump.append(element('strong', '', bookmark.label), element('span', '',
      range + formatTime(bookmark.start_time) + '–' + formatTime(bookmark.end_time)));
    if (bookmark.note) jump.append(element('span', 'bookmark-note', bookmark.note));
    const remove = action('×', async () => {
      remove.disabled = true;
      try {
        await request('/api/bookmarks/' + bookmark.id, 'DELETE');
        item.bookmarks = item.bookmarks.filter(entry => entry.id !== bookmark.id);
        if (item === track) chip.remove();
      } catch (error) {
        remove.disabled = false;
        if (item === track) $('bookmark-status').textContent = error.message;
      }
    }, 'bookmark-delete');
    remove.setAttribute('aria-label', '删除书签 ' + bookmark.label);
    chip.append(jump, remove);
    return chip;
  }));
}
for (const button of $('bookmark-templates').children) {
  button.onclick = () => {
    const name = button.textContent;
    let next = 1;
    for (const {label} of track.bookmarks || []) {
      const numbered = label.match(/^(.+) (\d+)$/);
      if (label === name) next = Math.max(next, 2);
      if (numbered?.[1] === name) next = Math.max(next, Number(numbered[2]) + 1);
    }
    $('bm-label').value = next === 1 ? name : name + ' ' + next;
    $('bm-note').focus();
  };
}
$('bookmark-form').onsubmit = async event => {
  event.preventDefault();
  const item = track;
  const label = $('bm-label').value.trim();
  const status = $('bookmark-status');
  if (!label) {
    status.textContent = '请输入段落名。';
    return;
  }
  let start = loopA, end = loopB;
  if (!hasLoop()) {
    const anchor = snapToBar(activeMedia().currentTime, true);
    start = anchor.time;
    if (track.duration - start <= .1) start = barAnchors[anchor.barIndex - 1] ?? 0;
    const index = barAnchors.indexOf(start);
    end = (index >= 0 ? barAnchors[index + 4] : null) ?? clampTime(start + 16 * 60 / activeBpm);
  }
  const fields = {label, note: $('bm-note').value.trim(), start_time: start, end_time: end};
  const a = barAnchors.indexOf(start), b = barAnchors.indexOf(end);
  if (a >= 0 && b > a) {
    fields.start_bar = a + 1;
    fields.end_bar = b;
  }
  $('bm-save').disabled = true;
  status.textContent = '';
  try {
    const data = await request(`/api/library/${item.record_id}/bookmarks`, 'POST', fields);
    item.bookmarks = data.bookmarks;
    if (item !== track) return;
    $('bookmark-form').reset();
    renderBookmarks();
    applyBookmark(data.bookmark);
  } catch (error) {
    if (item === track) status.textContent = error.message;
  } finally {
    $('bm-save').disabled = false;
  }
};

// Both views share the saved records. Session-only playback data stays separate.
const views = [$('detector-tab'), $('library-tab')];
let library = {items: [], facets: {artists: [], tags: [], total: 0}, aliases: []};
let artistFilter = '', tagFilter = '', bandIndex = 0;
const selectedIds = new Set();
const bands = [
  ['全部速度', 0, Infinity], ['<100 慢速', 0, 100], ['100-130 中速', 100, 130],
  ['130-160 轻快', 130, 160], ['160+ 疾走', 160, Infinity]
];

function element(tag, className = '', text = '') {
  const node = document.createElement(tag);
  node.className = className;
  node.textContent = text;
  return node;
}
function action(text, handler, className) {
  const button = element('button', className, text);
  button.type = 'button';
  button.onclick = handler;
  return button;
}
function switchView(tab) {
  closePreview();
  for (const view of views) {
    view.setAttribute('aria-selected', view === tab);
    view.tabIndex = view === tab ? 0 : -1;
    $(view.getAttribute('aria-controls')).hidden = view !== tab;
  }
  const inLibrary = tab === $('library-tab');
  document.querySelector('main').classList.toggle('expanded', inLibrary);
  if (inLibrary) stopPlayback();
}
views.forEach((tab, i) => {
  tab.onclick = () => switchView(tab);
  tab.onkeydown = event => {
    const index = {ArrowLeft: 1-i, ArrowRight: 1-i, Home: 0, End: 1}[event.key];
    if (index === undefined) return;
    event.preventDefault();
    switchView(views[index]);
    views[index].focus();
  };
});
function retest(item) {
  if (busy) return;
  switchView($('detector-tab'));
  activate($('url-tab'));
  input.value = item.source_url;
  input.oninput();
  $('url-panel').requestSubmit();
  window.scrollTo(0, 0);
}
function libraryError(error) {
  $('library-error').textContent = '曲库操作失败。' + error.message;
  $('library-error').hidden = false;
}
async function request(path, method = 'GET', body) {
  const options = {method};
  if (body) {
    options.headers = {'Content-Type': 'application/json'};
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || '请重试。');
  return data;
}
const biliInput = $('bili-search-input');
const biliStatus = $('bili-search-status');
const biliResults = $('bili-results');
const biliBody = $('bili-results-body');
const biliCollapsed = $('bili-results-collapsed');
const biliMore = $('bili-load-more');
let biliQuery = '', biliPage = 0, biliVersion = 0;
const biliItems = [];

function foldBiliResults(fold) {
  const collapsed = fold && biliItems.length > 0;
  biliCollapsed.hidden = !collapsed;
  biliStatus.hidden = collapsed;
  $('bili-collapse-results').hidden = collapsed || !biliItems.length;
  biliBody.hidden = collapsed || (!biliItems.length && biliMore.hidden);
  if (collapsed) {
    closePreview();
    biliCollapsed.querySelector('span').textContent =
      '已收起 B 站搜索“' + biliQuery + '”的 ' + biliItems.length + ' 条结果';
  }
}
$('bili-collapse-results').onclick = () => foldBiliResults(true);
$('bili-expand-results').onclick = () => foldBiliResults(false);

async function analyzeFromPreview(url) {
  if (busy) return;
  switchView($('detector-tab'));
  foldBiliResults(true);
  input.value = url;
  input.oninput();
  const analysis = analyzeUrl(url);
  $('loading').scrollIntoView({block: 'nearest', behavior: 'smooth'});
  const result = await analysis;
  $(result ? 'result-stage' : 'error').scrollIntoView({behavior: 'smooth', block: 'start'});
}
async function openBiliRecord(id) {
  if (busy) return;
  closePreview();
  const lookup = () => library.items.find(item => item.id === id);
  if (!lookup()) {
    try {
      await refreshLibrary();
    } catch (error) {
      return showError(error.message);
    }
  }
  const item = lookup();
  if (!item) return showError('曲库中已找不到这条记录。');
  foldBiliResults(true);
  selectSavedTrack(item);
  $('result-stage').scrollIntoView({behavior: 'smooth', block: 'start'});
}
function biliCard(item) {
  const card = element('article', 'bili-card');
  const preview = event => {
    openPreview(thumb);
    if (!event.detail) $('preview-analyze').focus();
  };
  const thumb = action('', preview, 'bili-thumb');
  thumb.setAttribute('aria-label', '预览 ' + item.title);
  attachPreview(thumb, item.url, item.title);
  if (item.pic) {
    const img = element('img');
    img.alt = '';
    img.referrerPolicy = 'no-referrer';
    img.loading = 'lazy';
    img.onerror = () => img.remove();
    img.src = item.pic;
    thumb.append(img);
  }
  if (item.duration_text) thumb.append(element('span', 'bili-duration', item.duration_text));
  const info = element('div', 'bili-info');
  const title = element('h3', '', item.title);
  title.title = item.title;
  const plays = item.play >= 10000 ? (item.play / 10000).toFixed(1) + '万' : item.play;
  const meta = element('div', 'bili-meta');
  meta.append(element('span', '', item.author), element('span', '', plays + ' 播放'));
  info.append(title, meta);
  const saved = item.saved_record;
  const actions = element('div', 'bili-actions');
  actions.append(action('预览', preview));
  if (saved) {
    info.append(element('span', 'bili-saved', '已存 · ' + saved.bpm.toFixed(1) + ' BPM'));
    actions.append(action('打开已存', () => openBiliRecord(saved.id)));
  }
  actions.append(action(saved ? '重测' : '测速', () => analyzeFromPreview(item.url), 'primary'));
  card.append(thumb, info, actions);
  return card;
}
function updateBiliRecords() {
  if (!biliItems.length) return;
  const byUrl = new Map(library.items.map(item => [item.canonical_url, item]));
  biliItems.forEach((item, index) => {
    const saved = byUrl.get(item.url);
    if (saved?.id === item.saved_record?.id && saved?.bpm === item.saved_record?.bpm) return;
    item.saved_record = saved;
    biliResults.children[index].replaceWith(biliCard(item));
  });
}
async function searchBili(query, page = 1) {
  const version = ++biliVersion;
  if (page === 1) {
    closePreview();
    biliQuery = query;
    biliItems.length = 0;
    biliResults.replaceChildren();
    biliMore.hidden = true;
    foldBiliResults(false);
  }
  if (!query) {
    biliStatus.textContent = '';
    return;
  }
  const params = new URLSearchParams({q: query, page,
    order: $('bili-order').querySelector('[aria-pressed="true"]').value,
    duration: $('bili-duration').querySelector('[aria-pressed="true"]').value});
  biliMore.disabled = true;
  biliStatus.textContent = page === 1 ? '正在搜索 B 站…' : '正在加载更多…';
  try {
    const data = await request('/api/search/bilibili?' + params);
    if (version !== biliVersion) return;
    biliPage = data.page;
    biliItems.push(...data.items);
    biliResults.append(...data.items.map(biliCard));
    biliMore.hidden = !data.has_more;
    foldBiliResults(!biliCollapsed.hidden);
    biliStatus.textContent = biliItems.length ? '已显示 ' + biliItems.length + ' 条结果' : '未找到相关视频。';
  } catch (error) {
    if (version === biliVersion) biliStatus.textContent = '搜索失败。' + error.message;
  } finally {
    if (version === biliVersion) biliMore.disabled = false;
  }
}
$('bili-search-form').onsubmit = event => {
  event.preventDefault();
  const query = biliInput.value.trim();
  if (!query) return showError('请输入有效的搜索关键词。');
  searchBili(query);
};
biliInput.oninput = () => {
  $('bili-search-clear').hidden = !biliInput.value;
  $('error').hidden = true;
  if (!biliInput.value) searchBili('');
};
$('bili-search-clear').onclick = () => {
  biliInput.value = '';
  biliInput.oninput();
  biliInput.focus();
};
for (const group of [$('bili-order'), $('bili-duration')]) {
  for (const button of group.children) {
    button.onclick = () => {
      if (button.getAttribute('aria-pressed') === 'true') return;
      for (const choice of group.children) choice.setAttribute('aria-pressed', choice === button);
      if (biliQuery) searchBili(biliQuery);
    };
  }
}
biliMore.onclick = () => searchBili(biliQuery, biliPage + 1);

const playlistInput = $('playlist-input');
const playlistStatus = $('playlist-status');
const playlistProgress = $('playlist-progress');
const playlistPreview = $('playlist-preview');
const importButton = $('import-playlist-btn');
let playlistItems = [];

function playlistBusy(value) {
  playlistInput.disabled = $('resolve-playlist-btn').disabled = value;
}
function updateImportCount() {
  const n = playlistItems.filter(({check}) => check.checked).length;
  importButton.disabled = n === 0;
  importButton.textContent = '开始批量导入 (' + n + ' 首)';
}
playlistInput.oninput = () => {
  playlistPreview.hidden = playlistProgress.hidden = $('playlist-library').hidden = true;
  playlistStatus.textContent = '每次最多解析 30 首，默认跳过已入库曲目。';
};
$('playlist-form').onsubmit = async event => {
  event.preventDefault();
  playlistBusy(true);
  playlistPreview.hidden = playlistProgress.hidden = $('playlist-library').hidden = true;
  playlistStatus.textContent = '正在解析合集…';
  try {
    const data = await request('/api/playlist/resolve', 'POST', {url: playlistInput.value.trim()});
    if (!data.items.length) throw new Error('未找到可导入的曲目。');
    $('playlist-title').textContent = (data.playlist_title || '合集') + ' · ' + data.items.length + ' 首';
    const list = $('playlist-items');
    list.replaceChildren();
    playlistItems = data.items.map(item => {
      const label = element('label');
      const check = element('input');
      check.type = 'checkbox';
      check.checked = !item.already_in_library;
      check.onchange = updateImportCount;
      const info = element('span', '', item.title);
      info.append(element('small', '', item.canonical_url));
      label.append(check, info);
      if (item.already_in_library) label.append(element('span', 'tag', '已在曲库'));
      list.append(label);
      return {item, check};
    });
    updateImportCount();
    playlistStatus.textContent = '勾选已入库曲目会重新检测。';
    playlistPreview.hidden = false;
  } catch (error) {
    playlistStatus.textContent = error.message;
  } finally {
    playlistBusy(false);
  }
};
$('playlist-all').onclick = () => {
  for (const {check} of playlistItems) check.checked = true;
  updateImportCount();
};
$('playlist-skip').onclick = () => {
  for (const {item, check} of playlistItems) check.checked = !item.already_in_library;
  updateImportCount();
};
importButton.onclick = async () => {
  const selection = playlistItems.filter(({check}) => check.checked);
  const items = selection.map(({item}) => ({url: item.url, title: item.title}));
  playlistBusy(true);
  playlistPreview.hidden = true;
  playlistProgress.max = items.length;
  playlistProgress.value = 0;
  playlistProgress.hidden = false;
  playlistStatus.textContent = '正在准备导入…';
  let job;
  try {
    job = await request('/api/playlist/import', 'POST', {
      items, skip_existing: !selection.some(({item}) => item.already_in_library)
    });
    while (true) {
      const state = await request('/api/jobs/' + job.job_id);
      playlistProgress.value = state.done;
      const finished = state.status === 'done';
      const title = finished ? '导入完成' : `正在导入 ${state.done + 1}/${state.total}：${state.current_title}`;
      playlistStatus.textContent = title + ` · 成功 ${state.succeeded} · 跳过 ${state.skipped} · 失败 ${state.failed}`;
      if (finished) {
        for (const result of state.results) {
          if (result.status === 'failed') playlistStatus.append(element('span', 'import-error',
            result.title + '：' + result.error));
        }
        $('playlist-library').hidden = false;
        await refreshLibrary().catch(libraryError);
        break;
      }
      await new Promise(resolve => setTimeout(resolve, 750));
    }
  } catch (error) {
    playlistProgress.hidden = true;
    playlistPreview.hidden = !!job;
    playlistStatus.textContent = (job ? '无法获取进度，任务可能仍在运行。' : '') + error.message;
  } finally {
    playlistBusy(false);
  }
};
$('playlist-library').onclick = () => switchView($('library-tab'));

let refreshVersion = 0;
async function refreshLibrary() {
  const version = ++refreshVersion;
  const data = await request('/api/library');
  if (version !== refreshVersion) return;
  closePreview();
  library = data;
  updateBiliRecords();
  $('library-error').hidden = true;
  $('library-count').textContent = data.facets.total;
  renderHistory(data.items);
  renderAliases();
  renderLibrary();
  if (!track) return;
  const saved = data.items.find(item => item.id === track.record_id);
  if (saved) {
    showMetadata(saved);
    if (activeBpm !== saved.bpm) restoreTempo(saved.bpm);
  } else {
    stopPlayback();
    closeVideo();
    sessions.delete(track.record_id);
    track = null;
    $('result-stage').hidden = true;
    $('guide').hidden = busy || $('url-panel').hidden;
  }
}
async function mutate(path, method, body) {
  const data = await request(path, method, body);
  await refreshLibrary();
  return data;
}
function splitTags(value) {
  return [...new Set(value.split(/[,，\n]/).map(t => t.trim()).filter(Boolean))];
}
function markerLink(id, format, text) {
  const link = element('a', 'export marker-link', text);
  link.href = '/api/library/' + id + '/markers?format=' + format;
  link.download = 'markers-' + id + '.' + format;
  return link;
}
function showMetadata(item) {
  const key = $('key-badge');
  key.hidden = !item.musical_key;
  key.textContent = [item.musical_key, item.camelot].filter(Boolean).join(' · ');
  key.title = '调性置信度 ' + Math.round(item.key_confidence * 100) + '%';
  const markers = $('result-markers');
  markers.hidden = !track.record_id;
  if (track.record_id) markers.replaceChildren('导出标记', markerLink(track.record_id, 'csv', 'PR/剪映 CSV'),
    markerLink(track.record_id, 'edl', 'Resolve EDL'));
  $('title').textContent = $('title').title = item.title;
  if (document.activeElement !== $('result-artist')) $('result-artist').value = item.artist;
  $('result-tags').replaceChildren(...item.tags.map(tag => {
    const button = action(tag + ' ×', () => editTags(tags => tags.filter(t => t !== tag)), 'chip');
    button.setAttribute('aria-label', '移除标签 ' + tag);
    return button;
  }));
  $('result-link').replaceChildren();
  if (item.canonical_url) $('result-link').append(videoLink(item, '原视频 ↗'), copyLinkButton(item.canonical_url));
  $('save-status').textContent = '已自动保存';
}
let pendingSave = Promise.resolve();
function saveResult(fields) {
  const id = track.record_id;
  $('save-status').textContent = '保存中…';
  pendingSave = pendingSave.then(() => {
    const changes = typeof fields === 'function' ? fields() : fields;
    return mutate('/api/library/' + id, 'PATCH', changes);
  }).catch(error => {
    libraryError(error);
    if (track?.record_id === id) $('save-status').textContent = '未保存';
  });
}
function editTags(change) {
  const current = track;
  saveResult(() => {
    const saved = library.items.find(item => item.id === current.record_id);
    return {tags: change((saved || current).tags)};
  });
}
$('result-artist').onchange = event => saveResult({artist: event.target.value});
$('add-tag').onchange = event => {
  const extra = splitTags(event.target.value);
  if (extra.length) editTags(tags => [...tags, ...extra]);
  event.target.value = '';
};
for (const field of [$('result-artist'), $('add-tag')]) {
  field.onkeydown = event => {
    if (event.key === 'Enter' && !event.isComposing) field.blur();
  };
}

function filterButton(label, active, handler) {
  const button = action(label, handler, 'chip');
  button.setAttribute('aria-pressed', active);
  return button;
}
function applyFilters() {
  selectedIds.clear();
  renderLibrary();
}
function resetFilters() {
  $('library-search').value = artistFilter = tagFilter = '';
  bandIndex = 0;
  applyFilters();
}
$('library-search').oninput = applyFilters;
$('sort').onchange = renderLibrary;

function renderLibrary() {
  if (previewTrigger && $('tracks').contains(previewTrigger)) closePreview();
  const {facets, items} = library;
  if (!facets.artists.some(a => a.name === artistFilter)) artistFilter = '';
  if (!facets.tags.some(t => t.name === tagFilter)) tagFilter = '';
  const artists = [{name: '', count: facets.total}, ...facets.artists];
  $('artists').replaceChildren(...artists.map(({name, count}) => {
    const button = filterButton('', artistFilter === name, () => {
      artistFilter = name;
      applyFilters();
    });
    button.append(element('span', '', name || '全部'), element('b', '', count));
    button.title = name || '全部';
    return button;
  }));
  $('bands').replaceChildren(...bands.map(([name], i) => filterButton(name, bandIndex === i, () => {
    bandIndex = i;
    applyFilters();
  })));
  $('tag-filters').replaceChildren(...facets.tags.map(({name, count}) => {
    const button = filterButton(name, tagFilter === name, () => {
      tagFilter = tagFilter === name ? '' : name;
      applyFilters();
    });
    button.append(element('b', '', count));
    return button;
  }));
  const q = $('library-search').value.trim().toLowerCase();
  const [, min, max] = bands[bandIndex];
  const matches = items.filter(item =>
    (!artistFilter || item.artist === artistFilter) && (!tagFilter || item.tags.includes(tagFilter)) &&
    item.bpm >= min && item.bpm < max &&
    (!q || [item.title, item.artist, item.musical_key, item.camelot, ...item.tags]
      .some(text => text.toLowerCase().includes(q))));
  const sort = $('sort').value;
  if (sort !== 'updated_desc') matches.sort((a, b) => sort === 'bpm_asc' ? a.bpm - b.bpm : b.bpm - a.bpm);
  for (const id of selectedIds) if (!matches.some(item => item.id === id)) selectedIds.delete(id);
  updateSelection();
  $('songs').replaceChildren(...matches.map(trackRow));
  if (!matches.length) {
    const empty = element('div', 'empty', '曲库暂无匹配记录');
    if (artistFilter || tagFilter || bandIndex || q) empty.append(action('重置筛选', resetFilters));
    $('songs').append(empty);
  }
}

function trackRow(item) {
  const row = element('article', 'track-row');
  const check = element('input');
  check.type = 'checkbox';
  check.setAttribute('aria-label', '选择此曲目');
  check.checked = selectedIds.has(item.id);
  check.onchange = () => {
    if (check.checked) selectedIds.add(item.id);
    else selectedIds.delete(item.id);
    updateSelection();
  };
  const speed = element('div', 'speed', item.bpm.toFixed(1));
  speed.title = '检测 ' + item.detected_bpm.toFixed(1) + ' BPM · 置信度 ' + Math.round(item.confidence * 100) + '%';
  speed.append(element('i', item.confidence >= .72 ? 'high' : item.confidence >= .45 ? 'medium' : 'low'));
  const info = element('div', 'song');
  const title = element('h3', '', item.title);
  title.title = item.title;
  const tags = element('div', 'wrap');
  tags.append(element('span', 'artist', item.artist));
  if (item.musical_key) tags.append(element('span', 'key-pill', item.camelot + ' · ' + item.musical_key));
  tags.append(...item.tags.map(tag => element('span', 'tag', tag)));
  info.append(title, tags);
  const actions = element('div', 'wrap actions');
  if (item.canonical_url) {
    const link = videoLink(item);
    const linkRow = element('div', 'link-row');
    linkRow.append(link, copyLinkButton(item.canonical_url));
    info.append(linkRow);
    if (link.dataset.previewUrl) actions.append(action('预览', event => {
      openPreview(link);
      if (!event.detail) $('preview-close').focus();
    }));
    actions.append(action('试听/重测', () => retest(item)));
  }
  actions.append(markerLink(item.id, 'csv', '标记 CSV'), markerLink(item.id, 'edl', 'EDL'));
  actions.append(action('编辑', () => {
    const editor = row.querySelector('form');
    if (editor) editor.remove();
    else editRow(row, item);
  }), action('删除', () => {
    if (confirm('从曲库删除「' + item.title + '」？')) {
      mutate('/api/library/' + item.id, 'DELETE').catch(libraryError);
    }
  }, 'danger'));
  row.append(check, speed, info, actions);
  return row;
}
function editRow(row, item) {
  const form = element('form', 'wrap editor');
  function field(name, value) {
    const label = element('label', '', name);
    const input = element('input');
    input.value = value;
    label.append(input);
    form.append(label);
    return input;
  }
  const artist = field('艺人', item.artist);
  const tags = field('标签（逗号分隔）', item.tags.join(', '));
  const bpm = field('BPM', item.bpm);
  Object.assign(bpm, {type: 'number', step: 'any', min: '0', required: true});
  const save = element('button', 'save', '保存');
  form.append(save, action('取消', () => form.remove()));
  form.onsubmit = async event => {
    event.preventDefault();
    // Only explicitly edited fields should become manual.
    const changes = {};
    if (artist.value !== item.artist) changes.artist = artist.value;
    if (tags.value !== item.tags.join(', ')) changes.tags = splitTags(tags.value);
    if (bpm.valueAsNumber !== item.bpm) changes.bpm = bpm.valueAsNumber;
    if (!Object.keys(changes).length) return form.remove();
    save.disabled = true;
    try {
      await mutate('/api/library/' + item.id, 'PATCH', changes);
    } catch (error) {
      libraryError(error);
      save.disabled = false;
    }
  };
  row.append(form);
  artist.focus();
}
function updateSelection() {
  $('batch').hidden = !selectedIds.size;
  $('selection-count').textContent = '已选 ' + selectedIds.size + ' 首';
}
$('deselect').onclick = applyFilters;
async function batch(action, fields = {}) {
  const ids = [...selectedIds];
  if (action === 'delete' && !confirm('从曲库删除已选的 ' + ids.length + ' 首曲目？')) return;
  try {
    await request('/api/library/batch', 'POST', {ids, action, ...fields});
    selectedIds.clear();
    $('batch-artist').reset();
    $('batch-tags').reset();
    await refreshLibrary();
  } catch (error) {
    libraryError(error);
  }
}
$('batch-delete').onclick = () => batch('delete');
$('batch-artist').onsubmit = event => {
  event.preventDefault();
  batch('update', {artist: event.target.elements[0].value});
};
$('batch-tags').onsubmit = event => {
  event.preventDefault();
  batch('update', {add_tags: splitTags(event.target.elements[0].value)});
};
function renderAliases() {
  $('aliases').replaceChildren(...library.aliases.map(({alias, canonical_artist}) => {
    const row = element('div');
    const remove = action('×', () => {
      mutate('/api/aliases/' + encodeURIComponent(alias), 'DELETE').catch(libraryError);
    });
    remove.setAttribute('aria-label', '移除别名 ' + alias);
    row.append(element('span', '', alias + ' → ' + canonical_artist), remove);
    return row;
  }));
}
$('alias-form').onsubmit = async event => {
  event.preventDefault();
  try {
    await mutate('/api/aliases', 'POST', {alias: $('alias').value, canonical_artist: $('canonical-artist').value});
    $('alias-form').reset();
    $('rule-status').textContent = '已添加，重应用可更新已有曲目。';
  } catch (error) {
    libraryError(error);
  }
};
$('reapply').onclick = async () => {
  try {
    const {updated} = await mutate('/api/aliases/reapply', 'POST');
    $('rule-status').textContent = '已更新 ' + updated + ' 首';
  } catch (error) {
    libraryError(error);
  }
};

// Create remote media only after hover intent or an explicit preview request.
function resolveVideoPreview(url) {
  let parsed;
  try {
    parsed = new URL(url);
  } catch {
    return null;
  }
  if (!['http:', 'https:'].includes(parsed.protocol)) return null;
  const {hostname, pathname, searchParams} = parsed;
  const bv = pathname.match(/^\/video\/(BV[0-9A-Za-z]+)\/?$/);
  if (/(^|\.)bilibili\.com$/.test(hostname) && bv) {
    const page = searchParams.get('p');
    const p = /^[1-9]\d*$/.test(page) ? page : '1';
    return {kind: 'iframe', label: 'B站纯视频预览', openUrl: url,
      src: 'https://player.bilibili.com/player.html?bvid=' + bv[1] + '&p=' + p +
        '&autoplay=1&muted=1&danmaku=0&high_quality=0'};
  }
  let id;
  if (/(^|\.)youtu\.be$/.test(hostname)) id = pathname.split('/')[1];
  else if (/(^|\.)youtube\.com$/.test(hostname)) {
    if (pathname === '/watch') id = searchParams.get('v');
    else if (pathname.startsWith('/shorts/')) id = pathname.split('/')[2];
  }
  if (id && /^[\w-]+$/.test(id)) {
    return {kind: 'iframe', label: 'YouTube 纯视频预览', openUrl: url,
      src: 'https://www.youtube-nocookie.com/embed/' + id + '?autoplay=1&mute=1&rel=0&modestbranding=1'};
  }
  if (/\.(mp4|webm)$/i.test(pathname)) {
    return {kind: 'video', label: '视频直链预览', src: url, openUrl: url};
  }
  return null;
}

const popover = $('video-preview-popover');
const stage = $('preview-stage');
let previewTrigger, openTimer, closeTimer;
async function copyText(text) {
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {}
  }
  const area = Object.assign(document.createElement('textarea'), {value: text});
  area.style.cssText = 'position:fixed;opacity:0;pointer-events:none';
  document.body.append(area);
  area.select();
  const ok = document.execCommand('copy');
  area.remove();
  return ok;
}
function copyLinkButton(url) {
  let timer;
  const button = action('复制链接', async () => {
    const ok = await copyText(url);
    clearTimeout(timer);
    button.textContent = ok ? '✓ 已复制' : '复制失败';
    button.classList.toggle('copied', ok);
    timer = setTimeout(() => {
      button.textContent = '复制链接';
      button.classList.remove('copied');
    }, 1600);
  }, 'copy-link');
  button.title = '复制链接：' + url;
  button.setAttribute('aria-label', '复制视频链接');
  return button;
}
function videoLink(item, text) {
  const url = item.canonical_url;
  const preview = resolveVideoPreview(url);
  const host = new URL(url).hostname.replace(/^www\./, '');
  let label = host;
  if (preview?.kind === 'iframe') {
    const bv = new URL(preview.src).searchParams.get('bvid');
    label = bv ? 'B站 · ' + bv : 'YouTube';
  }
  const link = element('a', 'video-link', text || label + ' ↗');
  Object.assign(link, {href: url, target: '_blank', rel: 'noopener noreferrer', title: url});
  link.setAttribute('aria-label', '原视频 ↗ ' + label);
  if (preview) attachPreview(link, url, item.title);
  return link;
}
function attachPreview(link, url, title) {
  link.dataset.previewUrl = url;
  link.dataset.title = title;
  link.onmouseenter = () => {
    clearTimeout(closeTimer);
    clearTimeout(openTimer);
    openTimer = setTimeout(() => openPreview(link), 300);
  };
  link.onmouseleave = deferClose;
}
function deferClose() {
  clearTimeout(openTimer);
  clearTimeout(closeTimer);
  closeTimer = setTimeout(closePreview, 240);
}
function closePreview() {
  clearTimeout(openTimer);
  clearTimeout(closeTimer);
  const media = stage.firstElementChild;
  if (media?.tagName === 'IFRAME') media.src = 'about:blank';
  if (media?.tagName === 'VIDEO') {
    media.pause();
    media.removeAttribute('src');
    media.load();
  }
  stage.replaceChildren();
  popover.hidden = true;
  previewTrigger = null;
}
function positionPreview() {
  if (!previewTrigger) return;
  if (!previewTrigger.isConnected) return closePreview();
  const card = previewTrigger.closest('.bili-card');
  const rect = (card || previewTrigger).getBoundingClientRect();
  if (card) {
    const bounds = biliBody.getBoundingClientRect();
    if (rect.bottom <= bounds.top || rect.top >= bounds.bottom) return closePreview();
  }
  const {width, height} = popover.getBoundingClientRect();
  const below = rect.bottom + 8;
  const above = rect.top - height - 8;
  const top = below + height <= innerHeight - 12 ? below : above;
  popover.style.left = Math.max(12, Math.min(rect.left, innerWidth - width - 12)) + 'px';
  popover.style.top = Math.max(12, Math.min(top, innerHeight - height - 12)) + 'px';
}
function openPreview(link) {
  const preview = resolveVideoPreview(link.dataset.previewUrl);
  if (!preview || !link.isConnected) return;
  if (!activeMedia().paused || countIn) stopPlayback();
  clearTimeout(closeTimer);
  clearTimeout(openTimer);
  if (previewTrigger === link) return;
  closePreview();
  previewTrigger = link;
  $('preview-title').textContent = link.dataset.title;
  $('preview-open').href = preview.openUrl;
  const media = element(preview.kind);
  media.title = preview.label;
  if (preview.kind === 'iframe') {
    media.referrerPolicy = 'no-referrer';
    media.allow = 'autoplay; fullscreen; picture-in-picture';
    media.setAttribute('frameborder', '0');
  } else {
    media.muted = media.autoplay = media.playsInline = media.controls = true;
    media.defaultMuted = true;
  }
  media.src = preview.src;
  stage.replaceChildren(media);
  popover.hidden = false;
  positionPreview();
}
popover.onmouseenter = () => {
  clearTimeout(closeTimer);
  clearTimeout(openTimer);
};
popover.onmouseleave = deferClose;
$('preview-close').onclick = closePreview;
$('preview-analyze').onclick = () => analyzeFromPreview(previewTrigger.dataset.previewUrl);
document.addEventListener('keydown', event => {
  if (event.key !== 'Escape') return;
  if (document.body.classList.contains('immersive-practice')) setImmersive(false);
  else closePreview();
});
document.addEventListener('click', event => {
  if (!popover.contains(event.target)) closePreview();
}, true);
window.addEventListener('resize', positionPreview);
window.addEventListener('scroll', positionPreview, true);
window.addEventListener('pagehide', closePreview);
window.addEventListener('pagehide', cancelCountIn);
refreshLibrary().catch(libraryError);
