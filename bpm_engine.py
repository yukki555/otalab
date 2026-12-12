"""Local PCM decoding, neural beat tracking and DSP tempo estimation."""

from dataclasses import dataclass, field
import importlib.util
from pathlib import Path
import shutil
import subprocess
import threading

import numpy as np

SR = 22050
MAX_FULL_SECONDS = 1800.0
FFT = 2048
HOP = 256
ENV_SR = SR / HOP
_TRACKER_LOCK = threading.Lock()
_INFER_LOCK = threading.Lock()
_tracker_initialized = False
_tracker = None


class AudioAnalysisError(Exception):
    pass


@dataclass
class AnalysisResult:
    bpm: float
    confidence: float
    confidence_label: str
    tempo_marking: str
    candidates: list[dict]
    duration: float
    analyzed_duration: float
    beat_offset: float
    waveform: list[float]
    engine: str = "dsp"
    beats: list[float] = field(default_factory=list)
    downbeats: list[float] = field(default_factory=list)
    musical_key: str = ""
    camelot: str = ""
    key_confidence: float = 0.0


def check_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None


def check_beat_this() -> bool:
    return (importlib.util.find_spec("beat_this") is not None
            and importlib.util.find_spec("torch") is not None)


def _get_beat_this_tracker():
    global _tracker_initialized, _tracker
    with _TRACKER_LOCK:
        if not _tracker_initialized:
            try:
                import torch
                from beat_this.inference import Audio2Beats

                device = "mps" if torch.backends.mps.is_available() else (
                    "cuda" if torch.cuda.is_available() else "cpu")
                _tracker = Audio2Beats(checkpoint_path="final0", device=device, dbn=False)
            except Exception:
                # Cache failed imports and checkpoint loads for this process too.
                _tracker = None
            _tracker_initialized = True
        return _tracker


def _decode(path, limit: float | None):
    # Accept local media containers only. Playlists could reference other files or URLs.
    source = ["-protocol_whitelist", "file,pipe", "-format_whitelist",
              "wav,mp3,flac,ogg,aac,mov,matroska,webm,aiff,asf,ape,ac3,amr,caf,flv,mpeg,mpegts,wv",
              "-i", str(Path(path).resolve())]
    duration = 0
    if shutil.which("ffprobe"):
        try:
            probe = subprocess.run(
                ["ffprobe", "-v", "error", *source, "-show_entries", "format=duration",
                 "-of", "csv=p=0"], capture_output=True, timeout=10, check=True)
            duration = float(probe.stdout)
        except (ValueError, OSError, subprocess.SubprocessError):
            pass
    # Bound the PCM pipe even when ffprobe has no reliable duration.
    samples = int((MAX_FULL_SECONDS if limit is None else limit) * SR)
    trim = ["-af", f"aresample={SR},atrim=end_sample={samples}"] if limit is None else ["-t", str(limit)]
    try:
        data = subprocess.run(
            ["ffmpeg", "-v", "error", *source, "-vn", "-ac", "1", "-ar", str(SR),
             "-f", "f32le", *trim, "pipe:1"],
            capture_output=True, timeout=120 if limit is None else 45, check=True)
    except FileNotFoundError as exc:
        raise AudioAnalysisError("找不到 ffmpeg，请安装后重试。") from exc
    except subprocess.TimeoutExpired as exc:
        raise AudioAnalysisError("音频解码超时，请尝试其他文件。") from exc
    except (OSError, subprocess.CalledProcessError) as exc:
        raise AudioAnalysisError("无法解码音频，请检查文件格式或内容。") from exc
    pcm = np.frombuffer(data.stdout, dtype="<f4")[:samples]
    if pcm.size < 3 * SR:
        raise AudioAnalysisError("音频太短，请提供至少 3 秒的音频。")
    if not np.isfinite(pcm).all() or np.sqrt(np.mean(pcm ** 2, dtype=float)) < 1e-4:
        raise AudioAnalysisError("音频静音或音量过低，无法检测节拍。")
    if not np.isfinite(duration) or duration <= 0:
        duration = pcm.size / SR
    return pcm, duration


MAJOR_PROFILE = [5.0, 2.0, 3.5, 2.0, 4.5, 4.0, 2.0, 4.5, 2.0, 3.5, 1.5, 4.0]
MINOR_PROFILE = [5.0, 2.0, 3.5, 4.5, 2.0, 4.0, 2.0, 4.5, 3.5, 2.0, 1.5, 4.0]
_NOTES = "C C# D Eb E F F# G Ab A Bb B".split()
_CAMELOT = ("8B 3B 10B 5B 12B 7B 2B 9B 4B 11B 6B 1B "
            "5A 12A 7A 2A 9A 4A 11A 6A 1A 8A 3A 10A").split()


def _estimate_key(pcm: np.ndarray) -> tuple[str, str, float]:
    n_fft, hop = 4096, 2048
    if len(pcm) < n_fft:
        return "", "", 0.0
    frames = np.lib.stride_tricks.sliding_window_view(pcm, n_fft)[::hop]
    window = np.hanning(n_fft).astype(np.float32)
    freq = np.fft.rfftfreq(n_fft, 1 / SR)
    lo, hi = np.searchsorted(freq, [65.0, 2093.0])
    midi = 69 + 12 * np.log2(freq[lo:hi] / 440)
    distance = (midi[:, None] - np.arange(12) + 6) % 12 - 6
    weights = np.exp(-0.5 * (distance / 0.28) ** 2)

    # Average before projecting onto pitch classes to keep the STFT bounded.
    spectrum = np.zeros(hi - lo)
    active = 0
    for start in range(0, len(frames), 256):
        mag = np.abs(np.fft.rfft(frames[start:start + 256] * window)[:, lo:hi])
        mag = mag[mag.max(axis=1) > 1e-6]
        spectrum += (mag ** 1.5).sum(axis=0)
        active += len(mag)
    chroma = (spectrum / max(active, 1)) @ weights
    chroma /= max(chroma.sum(), 1e-12)
    if np.ptp(chroma) < 1e-6:
        return "", "", 0.0

    # Pearson correlation with all rotations of Temperley's two profiles.
    profiles = np.array([np.roll(profile, root) for profile in (MAJOR_PROFILE, MINOR_PROFILE)
                         for root in range(12)])
    profiles -= profiles.mean(axis=1, keepdims=True)
    chroma -= chroma.mean()
    scores = profiles @ chroma / (np.linalg.norm(profiles, axis=1) * np.linalg.norm(chroma))
    runner, best = scores.argsort()[-2:]
    margin = np.clip((scores[best] - scores[runner]) * 4, 0, 1)
    confidence = np.clip(0.65 * max(0, scores[best]) + 0.35 * margin, 0, 1)
    mode = "Major" if best < 12 else "Minor"
    return f"{_NOTES[best % 12]} {mode}", _CAMELOT[best], round(float(confidence), 3)


def _onsets(pcm):
    frames = np.lib.stride_tricks.sliding_window_view(pcm, FFT)[::HOP]
    window = np.hanning(FFT).astype(np.float32)
    freq = np.fft.rfftfreq(FFT, 1 / SR)
    bands = [(np.flatnonzero((freq >= lo) & (freq < hi)), weight)
             for lo, hi, weight in [(30, 200, 1.35), (200, 2500, 1.0), (2500, 8000, 0.7)]]
    # Overlap chunks by one frame so flux is continuous without a full-song STFT allocation.
    env = np.zeros(len(frames) - 1)
    for start in range(0, len(env), 512):
        mag = np.abs(np.fft.rfft(frames[start:start + 513] * window, axis=1)).T
        flux = np.maximum(0.0, np.diff(np.log1p(10.0 * mag), axis=1))
        for indices, weight in bands:
            env[start:start + 512] += weight * flux[indices].mean(axis=0)
    size = round(0.35 * ENV_SR) | 1
    env = np.maximum(0, env - np.convolve(env, np.ones(size) / size, mode="same"))
    return env / max(env.max(), 1e-10)


def _zero_mean_ac(seg):
    """Unbiased autocorrelation along the last axis, one row per window."""
    n = seg.shape[-1]
    z = seg - seg.mean(axis=-1, keepdims=True)
    spectrum = np.fft.rfft(z, 2 * n)
    ac = np.fft.irfft(np.abs(spectrum) ** 2, 2 * n)[..., :n] / np.arange(n, 0, -1)
    return ac / np.where(ac[..., :1] > 0, ac[..., :1], 1.0)


def _cubic_interp(y, x):
    """Catmull-Rom interpolation with repeated endpoints."""
    x = np.clip(x, 0, len(y) - 1)
    i = np.floor(x).astype(int)
    t = x - i
    a, b = y[np.maximum(i - 1, 0)], y[i]
    c, d = y[np.minimum(i + 1, len(y) - 1)], y[np.minimum(i + 2, len(y) - 1)]
    quadratic = 2 * a - 5 * b + 4 * c - d
    cubic = 3 * (b - c) + d - a
    return b + .5 * t * (c - a + t * (quadratic + t * cubic))


def _active_windows(env):
    # The STFT and first difference consume FFT / HOP frames of the clip.
    frames = len(env) + FFT // HOP
    if frames < int(24 * ENV_SR):
        return env[None, :]
    size, hop = int(20 * ENV_SR), int(10 * ENV_SR)
    count = max(2, 1 + (frames - size) // hop)
    # Anchor the last window to the available envelope if it would overrun.
    starts = np.minimum(np.arange(count) * hop, len(env) - size)
    windows = np.lib.stride_tricks.sliding_window_view(env, size)[starts]
    means = windows.mean(axis=1)
    active = windows[means >= .25 * np.median(means)]
    return active if len(active) >= 2 else windows


def _tempo(env):
    windows = _active_windows(env)
    ac = _zero_mean_ac(windows)
    ac_mean = ac.mean(axis=0)

    def score(bpms):
        period = 60 * ENV_SR / bpms
        # Ignore poorly supported lags on very short clips.
        comb = sum(w * np.where(period * k < len(ac_mean) * 2 // 3,
                                _cubic_interp(ac_mean, period * k), 0.0)
                   for k, w in [(1, 1), (2, .5), (.5, .35), (3, .2)])
        return comb * np.exp(-.5 * (np.log2(bpms / 118) / .85) ** 2)

    grid = np.arange(55, 205.01, .25)
    scores = score(grid)
    peaks = np.flatnonzero((scores >= np.r_[-1, scores[:-1]]) &
                           (scores >= np.r_[scores[1:], -1]))
    winner = scores.argmax()
    # Share the Fourier basis across windows, taking magnitudes before averaging
    # so phase changes between windows cannot cancel a recurring pulse.
    n = windows.shape[1]
    tapered = (windows - windows.mean(axis=1, keepdims=True)) * np.hanning(n)
    tapered /= np.maximum(np.abs(tapered).sum(axis=1, keepdims=True), 1e-10)
    angles = -2j * np.pi * np.arange(n) / (60 * ENV_SR)

    def tempogram(bpms):
        basis = np.exp(angles[:, None] * bpms)
        return np.abs(tapered @ basis) + .35 * np.abs(tapered @ (basis * basis))

    def refine(coarse):
        fine = np.arange(max(55, coarse - 2.5), min(205, coarse + 2.5) + .001, .05)
        magnitude = tempogram(fine).mean(axis=0)
        i = magnitude.argmax()
        return fine[i], magnitude[i]

    refined, alignment = refine(grid[winner])
    # A strong subdivision with no alternating accents may be the actual pulse.
    if grid[winner] <= 102.5 and alignment < .35:
        double, fast_alignment = refine(2 * grid[winner])
        if fast_alignment > .65 and score(double) >= .65 * scores[winner]:
            refined = double

    steps = int(.035 * refined / .05)
    local_grid = refined + .05 * np.arange(-steps, steps + 1)
    local_grid = local_grid[(local_grid >= 55) & (local_grid <= 205)]
    local = local_grid[tempogram(local_grid).argmax(axis=1)]
    weights = np.maximum(0, [_cubic_interp(row, 60 * ENV_SR / b)
                             for row, b in zip(ac, local)])
    if len(local) >= 3 and weights.sum() > 0:
        order = local.argsort()
        middle = np.searchsorted(weights[order].cumsum(), weights.sum() / 2)
        refined = local[order[middle]]
    bpm = round(float(refined), 1)

    candidates = [{"bpm": bpm, "score": 1.0}]
    for i in peaks[np.argsort(-scores[peaks])]:
        if scores[i] <= 0 or len(candidates) == 4:
            break
        candidate = round(float(grid[i]), 1)
        if all(abs(candidate / item["bpm"] - 1) >= .04 for item in candidates):
            candidates.append({"bpm": candidate,
                               "score": round(float(scores[i] / scores[winner]), 3)})

    lag = 60 * ENV_SR / bpm
    r = max(0, .65 * _cubic_interp(ac_mean, lag) + .35 * max(0, _cubic_interp(ac_mean, 2 * lag)))
    strength = 1 - np.exp(-3.6 * r)
    background = scores[np.all([abs(grid / (bpm * k) - 1) > .05
                                 for k in [.5, 1, 2, 3, 1/3]], axis=0)]
    bg = max(0, np.percentile(background, 95))
    best = scores[winner]
    prominence = np.clip((best - bg) / max(best, 1e-8), 0, 1)
    agreement = strength
    if len(local) >= 2:
        agreement = np.mean((abs(local / bpm - 1) <= .02) & (weights >= .08))
    confidence = round(float(np.clip(.45 * strength + .30 * prominence + .25 * agreement, 0, 1)), 3)

    # Fold the onset train onto one period and correlate with a circular Gaussian.
    times = (np.arange(len(env)) + FFT / (2 * HOP) + 1.5) / ENV_SR
    period = 60 / bpm
    bins = 512
    phase = np.rint(times % period / period * bins).astype(int) % bins
    folded = np.bincount(phase, weights=env, minlength=bins)
    distance = np.minimum(np.arange(bins), bins - np.arange(bins)) * period / bins
    kernel = np.exp(-.5 * (distance / .025) ** 2)
    correlation = np.fft.irfft(np.fft.rfft(folded) * np.fft.rfft(kernel), bins)
    offset = round(float(correlation.argmax() * period / bins), 4)
    return bpm, candidates, confidence, offset if offset < period else 0.0


def _trimmed_mean(arr, trim=0.1):
    values = np.sort(arr)
    count = int(len(values) * trim) if len(values) >= 10 else 0
    return float(np.mean(values[count:-count] if count else values))


def _beat_timestamps(values, duration):
    times = np.asarray(values, dtype=float).ravel()
    return np.sort(np.clip(times[np.isfinite(times)], 0.0, duration))


def _regularize_neural_beats(beats, downbeats, period, analyzed_duration):
    beats = _beat_timestamps(beats, analyzed_duration)
    downbeats = _beat_timestamps(downbeats, analyzed_duration)
    kept = []
    for i, t in enumerate(beats):
        if not kept or t - kept[-1] >= .68 * period:
            kept.append(t)
            continue
        # At the very first pair, project backwards from the following beat.
        if len(kept) > 1:
            predicted = kept[-2] + period
        elif i + 1 < len(beats):
            predicted = beats[i + 1] - period
        else:
            continue
        if abs(t - predicted) < abs(kept[-1] - predicted):
            kept[-1] = t

    filled = kept[:1]
    for left, right in zip(kept, kept[1:]):
        gap = right - left
        if 1.5 * period <= gap <= 4.5 * period:
            steps = round(gap / period)
            filled.extend(left + gap * j / steps for j in range(1, steps))
        filled.append(right)

    grid = np.asarray(filled, dtype=float)
    if not grid.size:
        return grid, grid.copy()
    gaps = np.diff(grid)
    steady = (.82 * period <= gaps) & (gaps <= 1.18 * period)
    indices = np.flatnonzero(steady[:-1] & steady[1:]) + 1
    # Apply all phase corrections together so they don't propagate along the grid.
    grid[indices] = (.25 * (grid[indices - 1] + period) + .5 * grid[indices]
                     + .25 * (grid[indices + 1] - period))
    right = np.searchsorted(grid, downbeats)
    before = grid[np.maximum(right - 1, 0)]
    after = grid[np.minimum(right, grid.size - 1)]
    nearest = np.where(downbeats - before <= after - downbeats, before, after)
    return grid, np.unique(nearest[np.abs(nearest - downbeats) <= .15 * period])


def _summarize_neural_beats(
    beats: np.ndarray,
    downbeats: np.ndarray,
    analyzed_duration: float,
    *,
    regularize: bool = False,
) -> tuple[float, list[dict], float, float, list[float], list[float]] | None:
    beats = _beat_timestamps(beats, analyzed_duration)
    downbeats = _beat_timestamps(downbeats, analyzed_duration)
    ibis = np.diff(beats)
    valid = ibis[(ibis >= .2) & (ibis <= 2.0)]
    if len(valid) < 4:
        return None

    def cluster_interval(intervals):
        counts, edges = np.histogram(60.0 / intervals, bins=np.arange(30, 302, 2))
        mode_bpm = edges[counts.argmax()] + 1.0
        center = 60.0 / mode_bpm
        return float(np.median(intervals[np.abs(intervals - center) / center <= .12]))

    med_ibi = cluster_interval(valid)
    inlier_mask = np.abs(ibis - med_ibi) / med_ibi <= .12
    inliers = ibis[inlier_mask]
    # Average four consecutive intervals to reduce frame quantization without bridging gaps.
    contiguous = np.lib.stride_tricks.sliding_window_view(inlier_mask, 4).all(axis=1)
    spans = (beats[4:] - beats[:-4])[contiguous] / 4.0
    period = _trimmed_mean(spans if len(spans) >= 4 else inliers)
    bpm = round(60.0 / period, 1)

    inlier_ratio = len(inliers) / len(valid)
    if len(spans) >= 4:
        timing_spread = (np.percentile(spans, 75) - np.percentile(spans, 25)) / period
    else:
        timing_spread = np.median(np.abs(inliers - period)) / period
    timing_precision = float(np.exp(-14.0 * max(0.0, timing_spread)))
    active_span = float(beats[-1] - beats[0]) / max(analyzed_duration, 1.0)
    coverage = min(1.0, active_span / .72)
    confidence = round(float(np.clip(.45 * inlier_ratio + .35 * timing_precision
                                     + .20 * coverage, 0.0, 1.0)), 3)

    anchors = downbeats if len(downbeats) >= 2 else beats
    angles = 2.0 * np.pi * (anchors % period) / period
    mean_angle = np.arctan2(np.mean(np.sin(angles)), np.mean(np.cos(angles))) % (2.0 * np.pi)
    offset = round(float(mean_angle / (2.0 * np.pi) * period), 4)
    if offset >= period:
        offset = 0.0

    candidates = [{"bpm": bpm, "score": 1.0}]

    def add_candidate(tempo, score):
        if all(abs(tempo / item["bpm"] - 1) >= .04 for item in candidates):
            candidates.append({"bpm": tempo, "score": score})

    outliers = valid[np.abs(valid - med_ibi) / med_ibi > .12]
    if len(outliers) >= max(4, int(.15 * len(valid))):
        add_candidate(round(60.0 / cluster_interval(outliers), 1),
                      round(min(.95, len(outliers) / max(len(inliers), 1)), 3))
    if bpm / 2 >= 50:
        add_candidate(round(bpm / 2, 1), .65)
    if bpm * 2 <= 220:
        add_candidate(round(bpm * 2, 1), .55)

    # Keep raw timestamps available for callers inspecting the detector output.
    if regularize:
        beats, downbeats = _regularize_neural_beats(beats, downbeats, period, analyzed_duration)
    return bpm, candidates, confidence, offset, np.round(beats, 3).tolist(), np.round(downbeats, 3).tolist()


def _marking(bpm):
    for upper, label in [(60, "Largo · 广板"), (76, "Adagio · 柔板"), (108, "Andante · 行板"),
                         (120, "Moderato · 中板"), (156, "Allegro · 快板"),
                         (176, "Vivace · 活板"), (200, "Presto · 急板")]:
        if bpm < upper:
            return label
    return "Prestissimo · 最急板"


def analyze_audio_file(
    path: str | Path,
    *,
    max_analyze_seconds: float | None = None,
    backend: str = "auto",
) -> AnalysisResult:
    if backend not in ("auto", "dsp", "beat_this"):
        raise AudioAnalysisError("不支持的节拍分析引擎。")
    pcm, duration = _decode(path, max_analyze_seconds)
    analyzed_duration = pcm.size / SR
    peaks = np.maximum.reduceat(np.abs(pcm), np.arange(240) * pcm.size // 240)
    waveform = (peaks.astype(float) / peaks.max()).round(3).tolist()
    summary = None
    if backend != "dsp":
        tracker = _get_beat_this_tracker()
        if tracker is None and backend == "beat_this":
            raise AudioAnalysisError("Beat This! 不可用，请检查依赖和模型权重。")
        if tracker is not None:
            try:
                with _INFER_LOCK:
                    prediction = tracker(pcm, SR)
                if prediction is not None:
                    summary = _summarize_neural_beats(*prediction, analyzed_duration, regularize=True)
            except Exception as exc:
                if backend == "beat_this":
                    raise AudioAnalysisError("Beat This! 节拍分析失败。") from exc
    if summary is None:
        bpm, candidates, confidence, offset = _tempo(_onsets(pcm))
        engine, beats, downbeats = "dsp", [], []
    else:
        bpm, candidates, confidence, offset, beats, downbeats = summary
        engine = "beat_this"
    label = "高" if confidence >= .72 else "中" if confidence >= .45 else "低"
    return AnalysisResult(bpm, confidence, label, _marking(bpm), candidates,
                          round(duration, 2), round(analyzed_duration, 2), offset, waveform,
                          engine, beats, downbeats, *_estimate_key(pcm))
