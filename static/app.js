'use strict';

const $ = id => document.getElementById(id);
const tabs = [...document.querySelectorAll('[role="tab"]')];
const input = $('url-input');
const audio = $('audio');
const canvas = $('waveform-canvas');
const context = canvas.getContext('2d');
const historyItems = [];
let track, baseBpm, activeBpm, offsetMs;
let neuralBeatFlags = [];
let busy = false;

async function health() {
  const badge = $('health');
  try {
    const info = await (await fetch('/api/health')).json();
    badge.className = info.ffmpeg ? 'ready' : 'warning';
    const ready = info.beat_this ? 'Beat This! 神经网络引擎就绪' : '音频引擎就绪';
    badge.textContent = !info.ffmpeg ? '未安装 ffmpeg' : ready + (info.yt_dlp ? ' · 支持网页解析' : '');
  } catch {
    badge.className = 'warning';
    badge.textContent = '无法连接音频引擎';
  }
}
health();

function activate(tab) {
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
    const index = {ArrowLeft: (i + 2) % 3, ArrowRight: (i + 1) % 3, Home: 0, End: 2}[event.key];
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
  } else if (!$('upload-panel').hidden) $('choose').focus();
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
  const url = input.value.trim();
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
  analyze('url', {'Content-Type': 'application/json'}, JSON.stringify({url}));
};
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
  for (const control of [input, $('clear'), $('choose'), $('file-input'), $('analyze-url-btn'), ...tabs]) {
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
  audio.pause();
  try {
    const response = await fetch('/api/analyze-' + kind, {method: 'POST', headers, body});
    const result = await response.json();
    if (!response.ok) return showError(result.error || '分析失败，请重试。');
    historyItems.unshift(result);
    historyItems.length = Math.min(historyItems.length, 5);
    renderHistory();
    selectTrack(result);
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
  if (event.code !== 'Space' || $('tap-panel').hidden || event.target.isContentEditable ||
      event.target.matches('input,textarea,select')) return;
  event.preventDefault();
  if (!event.repeat) tap();
});

function formatTime(seconds) {
  const pad = num => String(Math.floor(num)).padStart(2, '0');
  return pad(seconds / 60) + ':' + pad(seconds % 60);
}
function renderHistory() {
  $('history').hidden = false;
  $('recent').replaceChildren(...historyItems.map(item => {
    const button = document.createElement('button');
    const name = document.createElement('span');
    const value = document.createElement('b');
    name.textContent = button.title = item.title;
    value.textContent = item.bpm.toFixed(1) + ' BPM';
    button.append(name, value);
    button.onclick = () => { if (!busy) selectTrack(item); };
    return button;
  }));
}
function selectTrack(item) {
  audio.pause();
  stopClicks();
  track = item;
  neuralBeatFlags = Array.isArray(track.beats) ? track.beats.map(isDownbeatTime) : [];
  $('error').hidden = $('guide').hidden = true;
  $('result-stage').hidden = false;
  $('title').textContent = $('title').title = track.title;
  const source = {upload: '本地文件', direct: '音频直链', 'yt-dlp': '网页解析'}[track.source_type];
  const engine = {beat_this: 'Beat This!', dsp: 'DSP'}[track.engine];
  $('source').textContent = engine ? source + ' · ' + engine : source;
  $('duration').textContent = formatTime(track.duration);
  $('peaks').replaceChildren(...track.candidates.map(candidate => {
    const button = document.createElement('button');
    button.textContent = candidate.bpm.toFixed(1) + ' BPM';
    button.title = '候选匹配度 ' + Math.round(100 * candidate.score) + '%';
    button.onclick = () => setTempo(candidate.bpm, 1);
    return button;
  }));
  offsetMs = 0;
  canvas.setAttribute('aria-valuemax', track.duration);
  audio.src = track.audio_url;
  setTempo(track.bpm, 1);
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
  badge.textContent = '手动倍率 · ' + (rate === 0.5 ? '÷2 半速' : rate === 2 ? '×2 倍速' : rate + '×');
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
for (const button of $('multipliers').children) {
  button.onclick = () => setTempo(baseBpm, Number(button.dataset.rate));
}
function syncGrid() {
  $('offset').textContent = (offsetMs > 0 ? '+' : '') + offsetMs + 'ms';
  draw();
  startClicks();
}
$('earlier').onclick = () => { offsetMs -= 20; syncGrid(); };
$('later').onclick = () => { offsetMs += 20; syncGrid(); };
$('align').onclick = () => { offsetMs = 0; syncGrid(); };
function useNeuralBeats() {
  return Boolean(track && Array.isArray(track.beats) && track.beats.length >= 4 &&
    Math.abs(activeBpm - track.bpm) < .05);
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
  return times[lowerBound(times, t - .06)] <= t + .06;
}
function beatTime(n) {
  if (useNeuralBeats()) return (track.beats[n] ?? Infinity) + offsetMs / 1000;
  return track.beat_offset + offsetMs / 1000 + n * 60 / activeBpm;
}
function nextBeat(time) {
  if (useNeuralBeats()) return lowerBound(track.beats, time - offsetMs / 1000);
  return Math.ceil((time - beatTime(0)) * activeBpm / 60);
}
const isStrongBeat = n => useNeuralBeats() ? neuralBeatFlags[n] : n % 4 === 0;

const colors = getComputedStyle(document.documentElement);
const played = colors.getPropertyValue('--ink');
const unplayed = colors.getPropertyValue('--border-strong');
const accent = colors.getPropertyValue('--accent');
function draw() {
  if (!track || !canvas.clientWidth) return;
  const width = canvas.clientWidth, height = canvas.clientHeight;
  const scale = window.devicePixelRatio || 1;
  if (canvas.width !== Math.round(width * scale) || canvas.height !== Math.round(height * scale)) {
    canvas.width = Math.round(width * scale);
    canvas.height = Math.round(height * scale);
  }
  context.setTransform(scale, 0, 0, scale, 0, 0);
  context.clearRect(0, 0, width, height);
  const time = audio.currentTime;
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
  $('position').textContent = formatTime(time) + ' / ' + formatTime(track.duration);
  canvas.setAttribute('aria-valuenow', time.toFixed(2));
  canvas.setAttribute('aria-valuetext', $('position').textContent);
}
new ResizeObserver(draw).observe(canvas);
function seek(time) {
  audio.currentTime = Math.min(track.duration, Math.max(0, time));
  draw();
}
function seekPointer(event) {
  const rect = canvas.getBoundingClientRect();
  seek((event.clientX - rect.left) / rect.width * track.duration);
}
canvas.onpointerdown = event => {
  canvas.setPointerCapture(event.pointerId);
  seekPointer(event);
};
canvas.onpointermove = event => {
  if (canvas.hasPointerCapture(event.pointerId)) seekPointer(event);
};
canvas.onkeydown = event => {
  const target = {ArrowLeft: audio.currentTime - 5, ArrowRight: audio.currentTime + 5,
    Home: 0, End: track.duration}[event.key];
  if (target === undefined) return;
  event.preventDefault();
  seek(target);
};

// The media element is the master clock. Cancel queued oscillators on any discontinuity.
let ctx, enabled = false, running = false, timer, animation, beatIndex;
const queued = new Set();
const metro = $('metro');
function stopClicks() {
  clearInterval(timer);
  for (const osc of queued) {
    osc.stop();
    clearTimeout(osc.flash);
  }
  queued.clear();
  metro.classList.remove('beat');
}
function schedule() {
  const now = audio.currentTime;
  beatIndex = Math.max(beatIndex, nextBeat(now - .01));
  while (beatTime(beatIndex) <= now + .1 && beatTime(beatIndex) < track.duration) {
    const delay = Math.max(0, beatTime(beatIndex) - now);
    const when = ctx.currentTime + delay;
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.frequency.value = isStrongBeat(beatIndex) ? 1200 : 800;
    gain.gain.setValueAtTime(.28, when);
    gain.gain.exponentialRampToValueAtTime(.0001, when + .025);
    osc.connect(gain).connect(ctx.destination);
    queued.add(osc);
    osc.onended = () => queued.delete(osc);
    osc.flash = setTimeout(() => {
      metro.classList.add('beat');
      setTimeout(() => metro.classList.remove('beat'), 90);
    }, delay * 1000);
    osc.start(when);
    osc.stop(when + .025);
    beatIndex++;
  }
}
function startClicks() {
  stopClicks();
  if (!enabled || !running || audio.paused || audio.seeking) return;
  beatIndex = nextBeat(audio.currentTime - .01);
  schedule();
  timer = setInterval(schedule, 25);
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
$('play-btn').onclick = async () => {
  if (!audio.paused) return audio.pause();
  try {
    if (enabled) await ctx.resume();
    await audio.play();
  } catch (error) {
    if (error.name !== 'AbortError') showError('无法播放音频，请检查浏览器格式支持或重新检测。');
  }
};
function updatePlayback() {
  running = !audio.paused && !audio.seeking && audio.readyState >= 3;
  $('play-btn').querySelector('use').setAttribute('href', audio.paused ? '#play' : '#pause');
  $('play-btn').querySelector('span').textContent = audio.paused ? '播放' : '暂停';
  cancelAnimationFrame(animation);
  function frame() {
    draw();
    if (running) animation = requestAnimationFrame(frame);
  }
  frame();
  startClicks();
}
for (const name of ['playing', 'pause', 'ended', 'seeking', 'seeked', 'waiting']) {
  audio.addEventListener(name, updatePlayback);
}
audio.onloadedmetadata = draw;
