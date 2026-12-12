from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor
import csv
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO, StringIO
import json
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import tempfile
from threading import Event, Thread
import time
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlsplit
import wave

import numpy as np
import pytest

import bpm_engine
import cli
import markers
from library import LibraryStore, LocalRuleEnricher, bpm_band_tag, canonicalize_url, detect_platform
from bpm_engine import AudioAnalysisError, _summarize_neural_beats, analyze_audio_file
import server
import url_fetcher as fetcher

ROOT = Path(__file__).resolve().parents[1]
RATE = 22050


def percussion(onsets, seconds):
    samples = np.zeros(int(seconds * RATE))
    t = np.arange(int(.09 * RATE)) / RATE
    click = (np.sin(2 * np.pi * 100 * t) + .6 * np.sin(2 * np.pi * 1400 * t)) * np.exp(-55 * t)
    for i, onset in enumerate(onsets):
        start = round(onset * RATE)
        samples[start:start + len(t)] = click * (1 if i % 4 == 0 else .8)
    return samples


def wav_bytes(samples):
    data = BytesIO()
    with wave.open(data, "wb") as out:
        out.setparams((1, 2, RATE, 0, 'NONE', ''))
        out.writeframes((samples * 17500).astype('<i2').tobytes())
    return data.getvalue()


def clicks(bpm=128, seconds=16, offset=.19):
    onsets = np.arange(offset, seconds - .09, 60 / bpm) if bpm else []
    return wav_bytes(percussion(onsets, seconds))


@pytest.fixture
def folder():
    with tempfile.TemporaryDirectory(dir=ROOT) as directory:
        yield Path(directory)


@pytest.mark.parametrize("tempo", [76, 96, 120, 128, 133, 150, 160, 170])
def test_tempo(tempo, folder):
    path = folder / "click.wav"
    path.write_bytes(clicks(tempo))
    result = analyze_audio_file(path, backend="dsp")
    assert result.engine == "dsp" and result.beats == result.downbeats == []
    assert abs(result.bpm - tempo) <= 1.2
    assert 0 <= result.beat_offset < 60 / result.bpm
    assert abs(result.beat_offset - .19) <= .06
    assert 0 <= result.confidence <= 1
    assert result.confidence_label in ("高", "中", "低")
    assert len(result.waveform) == 240 and max(result.waveform) == 1 and min(result.waveform) >= 0
    assert 1 <= len(result.candidates) <= 4 and result.candidates[0]["bpm"] == result.bpm
    assert result.candidates[0]["score"] == 1.0
    for i, candidate in enumerate(result.candidates):
        assert all(abs(candidate["bpm"] / old["bpm"] - 1) >= .04 for old in result.candidates[:i])


def test_jittered_tempo(folder):
    rng = np.random.default_rng(160)
    period = 60 / 160
    # Shift the phase between sections so a single full-track Fourier sum cancels.
    onsets = np.arange(.1, 240, period)
    onsets += (onsets // 30 - 3.5) * period / 8
    onsets += rng.uniform(-.008, .008, onsets.size)
    samples = percussion(onsets[(onsets > 0) & (onsets < 239.9)], 240)
    samples += rng.normal(0, .002, samples.size)
    path = folder / "jitter.wav"
    path.write_bytes(wav_bytes(samples))
    assert abs(analyze_audio_file(path, backend="dsp").bpm - 160) <= .6


def test_confidence_discrimination(folder):
    rng = np.random.default_rng(128)
    steady = percussion(np.arange(.19, 59.91, 60 / 128), 60)
    intervals = rng.uniform(.2, .74, 300).cumsum()
    random = percussion(intervals[intervals < 59.91], 60)
    random += rng.normal(0, .01, random.size)
    random *= np.sqrt(np.mean(steady ** 2) / np.mean(random ** 2))
    changing = (60 / np.linspace(100, 156, 128)).cumsum()
    drifting = percussion(changing[changing < 59.91], 60)

    def analyze(name, samples):
        path = folder / name
        path.write_bytes(wav_bytes(samples))
        return analyze_audio_file(path, backend="dsp")

    clear = analyze("steady.wav", steady)
    noisy = analyze("random.wav", random)
    unstable = analyze("drifting.wav", drifting)
    assert clear.confidence >= .80 and clear.confidence_label == "高"
    assert noisy.confidence < .45 and noisy.confidence_label == "低"
    assert clear.confidence - unstable.confidence >= .15


def test_quiet_intro(folder):
    intro = np.random.default_rng(120).normal(0, .002, 10 * RATE)
    music = percussion(np.arange(.19, 34.91, 60 / 120), 35)
    path = folder / "intro.wav"
    path.write_bytes(wav_bytes(np.concatenate((intro, music))))
    assert abs(analyze_audio_file(path, backend="dsp").bpm - 120) <= .8


def test_duration_limit(folder, monkeypatch):
    path = folder / "track"
    path.write_bytes(clicks(seconds=10))
    analysis = analyze_audio_file(path, max_analyze_seconds=6, backend="dsp")
    assert analysis.analyzed_duration == 6
    if shutil.which("ffprobe"):
        assert analysis.duration == 10
    monkeypatch.setattr(shutil, "which", lambda _: None)
    assert analyze_audio_file(path, max_analyze_seconds=6, backend="dsp").duration == 6


@pytest.mark.parametrize("data", [clicks(0, 5), clicks(120, 2), b"invalid"])
def test_invalid_audio(folder, data):
    path = folder / "test.wav"
    path.write_bytes(data)
    with pytest.raises(AudioAnalysisError):
        analyze_audio_file(path, backend="dsp")


@pytest.mark.parametrize("tempo", [165.0, 160.0])
def test_neural_frame_quantization(tempo):
    beats = np.round(np.arange(.3, 180.0, 60 / tempo) * 50) / 50
    bpm, candidates, confidence, _, times, downbeats = _summarize_neural_beats(beats, beats[::4], 180)
    assert bpm == pytest.approx(tempo, abs=.1)
    assert candidates[0] == {"bpm": bpm, "score": 1.0}
    assert confidence >= .85
    assert times == beats.tolist() and downbeats == beats[::4].tolist()


def test_regularize_neural_beats():
    beats = [-.1, .42, .5, 1, 1.09, 2, 3.5, 4.5, 5.5, 8, 8.5, 10]
    downbeats = [-.1, .49, .51, 1.54, 3.2, 5.5, 6.5, 10]
    grid, strong = bpm_engine._regularize_neural_beats(beats[::-1], downbeats, .5, 9)
    np.testing.assert_allclose(grid, np.r_[0:6:.5, 8:9.5:.5])
    np.testing.assert_allclose(strong, [0, .5, 1.5, 5.5, 9])


def test_regularized_neural_phase(monkeypatch):
    beats = np.round(np.arange(.3, 60, 60 / 160) * 50) / 50
    downbeats = beats[::4]
    raw = _summarize_neural_beats(beats, downbeats, 60)
    clean = _summarize_neural_beats(beats, downbeats, 60, regularize=True)
    assert clean[:4] == raw[:4]
    assert clean[0] == pytest.approx(160, abs=.1)
    assert clean[3] == pytest.approx(.3, abs=.01)
    assert np.var(np.diff(clean[4])) < np.var(np.diff(beats))
    assert clean[5] == clean[4][::4]
    pcm = np.ones(60 * bpm_engine.SR, dtype=np.float32)
    monkeypatch.setattr(bpm_engine, "_decode", lambda path, limit: (pcm, 60))
    monkeypatch.setattr(bpm_engine, "_get_beat_this_tracker", lambda: lambda samples, sr: (beats, downbeats))
    result = analyze_audio_file("quantized.wav", backend="beat_this")
    assert (result.beats, result.downbeats) == clean[4:]


def test_neural_offset_uses_downbeats():
    beats = np.arange(.3, 60, .5)
    # Offbeat timing differs enough to distinguish the two phase estimates.
    beats[np.arange(len(beats)) % 4 != 0] += .04
    result = _summarize_neural_beats(beats, beats[::4], 60)
    assert result[3] == pytest.approx(.3, abs=.02)
    assert _summarize_neural_beats(beats, beats[:1], 60)[3] == pytest.approx(.33, abs=.005)


def test_neural_confidence(monkeypatch):
    steady = np.arange(.2, 60, .5)
    irregular = steady + np.random.default_rng(42).uniform(-.12, .12, steady.size)
    pcm = np.ones(60 * bpm_engine.SR, dtype=np.float32)
    monkeypatch.setattr(bpm_engine, "_decode", lambda path, limit: (pcm, 60))

    def tracker(samples, sr):
        assert samples is pcm and sr == bpm_engine.SR
        assert bpm_engine._INFER_LOCK.locked()
        return steady, steady[::4]

    monkeypatch.setattr(bpm_engine, "_get_beat_this_tracker", lambda: tracker)
    result = analyze_audio_file("steady.wav")
    assert result.engine == "beat_this" and result.bpm == 120
    assert result.confidence >= .85 and result.confidence_label == "高"
    assert result.beats == np.round(steady, 3).tolist() and result.downbeats == result.beats[::4]
    noisy = _summarize_neural_beats(irregular, irregular[::4], 60)
    assert result.confidence - noisy[2] >= .20


def test_neural_candidates_and_bounds():
    beats = np.r_[0, np.cumsum([.6] * 20 + [1.2] * 5)]
    result = _summarize_neural_beats(beats[::-1, None], np.array([20, 2.4004, -.1]), 18)
    assert result[1] == [{"bpm": 100, "score": 1.0}, {"bpm": 50, "score": .25},
                         {"bpm": 200, "score": .55}]
    assert result[4] == np.round(beats, 3).tolist()
    assert result[5] == [0, 2.4, 18]


@pytest.mark.parametrize("beats", [[], [0, .5, 1], [0, .5, 1, 1.5], [0, .5, 1, 1.5, 5]])
def test_neural_insufficient_intervals(beats):
    assert _summarize_neural_beats(np.array(beats), np.array([]), 6) is None


def test_neural_fallback(monkeypatch):
    pcm = np.ones(4 * bpm_engine.SR, dtype=np.float32)
    monkeypatch.setattr(bpm_engine, "_decode", lambda path, limit: (pcm, 4))
    monkeypatch.setattr(bpm_engine, "_tempo", lambda env: (120, [], .8, .1))

    def fail(samples, sr):
        raise RuntimeError("inference failed")

    for tracker in (None, fail):
        monkeypatch.setattr(bpm_engine, "_get_beat_this_tracker", lambda: tracker)
        assert analyze_audio_file("track").engine == "dsp"
        with pytest.raises(AudioAnalysisError):
            analyze_audio_file("track", backend="beat_this")
    monkeypatch.setattr(bpm_engine, "_get_beat_this_tracker", lambda: lambda pcm, sr: ([0, .5, 1], []))
    result = analyze_audio_file("track", backend="beat_this")
    assert result.engine == "dsp" and result.beats == result.downbeats == []


@pytest.mark.parametrize("url", [
    "", "not a url", "https://", "http://:123", "https://[::1", "http://example.com:abc",
    "file:///etc/passwd", "javascript:alert(1)", "ftp://test", "http://127.0.0.1/a.mp3",
    "http://169.254.169.254/latest", "http://10.0.0.1/a.mp3", "http://[::1]/",
    "http://[::ffff:127.0.0.1]/", "http://0.0.0.0", "http://224.0.0.1", "http://[fe80::1]/",
    "http://user@127.0.0.1", "http://[ff02::1]/", "http://192.168.1.1/"
])
def test_invalid_url(url):
    with pytest.raises(fetcher.UrlFetchError) as error:
        fetcher.validate_public_url(url)
    assert error.value.status_code == 400


def test_mixed_dns(monkeypatch):
    addresses = [(2, 1, 6, "", (ip, 80)) for ip in ("1.1.1.1", "10.0.0.1")]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: addresses)
    with pytest.raises(fetcher.UrlFetchError):
        fetcher.validate_public_url("https://media.example/music")


def test_proxy_fake_ip_domain_allowed_but_literal_blocked(monkeypatch):
    fake_addr = [(2, 1, 6, "", ("198.18.1.177", 443))]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: fake_addr)
    assert fetcher.validate_public_url("https://www.bilibili.com/video/BV1test") == "https://www.bilibili.com/video/BV1test"
    with pytest.raises(fetcher.UrlFetchError):
        fetcher.validate_public_url("http://198.18.1.177/song.mp3")


AUDIO = clicks()


class FixtureHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/redirect" or self.path.startswith("/loop"):
            self.send_response(302)
            self.send_header("Location", "/song.wav" if self.path == "/redirect" else self.path + "x")
            self.end_headers()
            return
        media = AUDIO
        mime = "audio/wav"
        if self.path == "/page":
            mime = "text/html"
            media = b'<html><head><title>Tempo test</title></head><body><audio src="/song.wav"></audio></body></html>'
        if self.path == "/song.wav":
            mime = "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Disposition", 'inline; filename="demo.wav"')
        if self.path != "/stream":
            self.send_header("Content-Length", str(len(media)))
        self.end_headers()
        try:
            self.wfile.write(media)
        except (BrokenPipeError, ConnectionResetError):
            pass


@pytest.fixture
def serve(monkeypatch):
    servers = []
    local = {}

    class LocalSocket(socket.socket):
        def setsockopt(self, level, option, *args):
            if (level, option) != (socket.IPPROTO_TCP, socket.TCP_NODELAY):
                super().setsockopt(level, option, *args)

    def connect(address, *args, **kwargs):
        # Exercise the same HTTP parser and response stream without a listening port.
        client, peer = socket.socketpair()
        client = LocalSocket(fileno=client.detach())
        client.settimeout(15)
        local[address].process_request(peer, ("127.0.0.1", 0))
        return client

    def start(handler):
        try:
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        except PermissionError:
            port = 18080 + len(local)
            address = ("127.0.0.1", port)
            local[address] = ThreadingHTTPServer(address, handler, bind_and_activate=False)
            monkeypatch.setattr(socket, "create_connection", connect)
            return port
        servers.append(httpd)
        Thread(target=httpd.serve_forever, args=(.02,), daemon=True).start()
        return httpd.server_port

    yield start
    for httpd in servers:
        httpd.shutdown()
        httpd.server_close()
    for httpd in local.values():
        httpd.server_close()


@pytest.fixture
def url(serve, folder, monkeypatch):
    monkeypatch.setattr(fetcher, "ROOT", folder)
    return f"http://127.0.0.1:{serve(FixtureHandler)}"


def test_direct(url):
    audio = fetcher.fetch_audio_from_url(url + "/redirect", allow_private_for_tests=True)
    try:
        assert audio.file_path.read_bytes() == AUDIO
        assert audio.title == "demo.wav" and audio.source_type == "direct"
    finally:
        shutil.rmtree(audio.temp_dir)


@pytest.mark.parametrize("path,code", [("/song.wav", 413), ("/stream", 413), ("/loop", 422), ("/page", 422)])
def test_download_errors(url, folder, monkeypatch, path, code):
    monkeypatch.setattr(fetcher, "find_yt_dlp", lambda: None)
    with pytest.raises(fetcher.UrlFetchError) as error:
        fetcher.fetch_audio_from_url(url + path, max_bytes=100, allow_private_for_tests=True)
    assert error.value.status_code == code
    assert not list(folder.iterdir())


def test_redirect_guard():
    req = fetcher.request.Request("https://example.com/")
    with pytest.raises(fetcher.UrlFetchError):
        fetcher._Redirect(False).redirect_request(req, None, 302, "", {}, "http://127.0.0.1")


def test_webpage_secondary_host_guard(monkeypatch):
    # Simulate the SOCKS handshake used by yt-dlp, with no outbound network access.
    monkeypatch.setattr(socket, "create_connection", lambda *a: pytest.fail("内网连接未被拦截"))
    client, peer = socket.socketpair()
    with client, peer:
        client.settimeout(2)
        worker = Thread(target=fetcher._MediaProxy,
                        args=(peer, ("127.0.0.1", 0), SimpleNamespace(allow_private=False)))
        worker.start()
        client.sendall(bytes([5, 1, 0]))
        assert client.recv(2) == bytes([5, 0])
        client.sendall(bytes([5, 1, 0, 1, 127, 0, 0, 1, 0, 80]))
        worker.join(timeout=2)
        assert not worker.is_alive()


def test_webpage(url, monkeypatch):
    def fake_run(args, **kwargs):
        assert args[-2:] == ["--", url + "/page"]
        assert "--no-playlist" in args and kwargs["timeout"] == 60
        Path(args[args.index("-o") + 1].replace("%(ext)s", "wav")).write_bytes(AUDIO)
        return subprocess.CompletedProcess(args, 0, '{"title":"测试音频","creator":"  歌手 "}')

    monkeypatch.setattr(fetcher, "find_yt_dlp", lambda: "yt-dlp")
    monkeypatch.setattr(fetcher, "_media_proxy", lambda _: nullcontext("socks5h://127.0.0.1:1234"))
    monkeypatch.setattr(subprocess, "run", fake_run)
    audio = fetcher.fetch_audio_from_url(url + "/page", allow_private_for_tests=True)
    assert audio.title == "测试音频" and audio.source_type == "yt-dlp"
    assert audio.meta_artist == "歌手"
    assert audio.file_path.read_bytes() == AUDIO


@pytest.fixture
def api(serve, folder, monkeypatch):
    monkeypatch.setattr(server, "LIBRARY", LibraryStore(folder / "data/library.db"))
    monkeypatch.setattr(server, "analyze_audio_file", lambda path: analyze_audio_file(path, backend="dsp"))
    port = serve(server.Handler)
    cache = server.AudioCache()
    monkeypatch.setattr(server, "CACHE", cache)
    monkeypatch.setattr(server, "ROOT", folder)

    def call(path, body=None, headers=None, method=None):
        with_connection = HTTPConnection("127.0.0.1", port, timeout=15)
        try:
            with_connection.request(method or ("GET" if body is None else "POST"), path, body, headers or {})
            response = with_connection.getresponse()
            data = response.read()
            if response.getheader("Content-Type").startswith("application/json"):
                data = json.loads(data)
            return response.status, data, response.headers
        finally:
            with_connection.close()

    yield call
    cache.clear()


def test_http_endpoints(api):
    status, body, headers = api("/")
    csp = headers["Content-Security-Policy"]
    assert "media-src 'self' https: http:" in csp
    assert "frame-src https://player.bilibili.com https://www.youtube-nocookie.com https://www.youtube.com;" in csp
    assert status == 200 and b'url-input' in body
    status, script, _ = api("/static/app.js")
    assert status == 200
    assert b"WOTAGEI // LAB" in body
    for control in ("beat-grid-mode", "align-now", "mixer-controls", "video-wheel-zoom",
                    "immersive-drawer-toggle", "immersive-drawer-close", "bili-collapse-results", "bookmark-templates"):
        assert body.count(f'id="{control}"'.encode()) == 1
        assert control.encode() in script
    assert api("/static/style.css")[0] == 200
    assert api("/static/%2e%2e/server.py")[0] == 404
    status, health, _ = api("/api/health")
    assert status == 200 and health["ok"] and health["ffmpeg"] and isinstance(health["yt_dlp"], bool)
    assert isinstance(health["beat_this"], bool)
    status, result, _ = api("/api/analyze-upload", AUDIO, {"X-Filename": quote("测试.wav"), "Content-Type": "audio/wav"})
    assert status == 200 and result["source_type"] == "upload" and result["title"] == "测试.wav"
    assert {"musical_key", "camelot", "key_confidence"} <= result.keys()
    assert result["engine"] == "dsp" and result["beats"] == result["downbeats"] == []
    assert abs(result["bpm"] - 128) < 1
    assert result["canonical_url"] is None and result["artist"] == "未分类" and "本地" in result["tags"]
    assert api("/api/library")[1]["items"][0]["id"] == result["record_id"]
    path = result["audio_url"]
    status, data, headers = api(path)
    assert status == 200 and data == AUDIO and headers["Accept-Ranges"] == "bytes"
    for requested, expected in [("0-1023", AUDIO[:1024]), ("1024-", AUDIO[1024:]), ("-17", AUDIO[-17:])]:
        status, data, headers = api(path, headers={"Range": "bytes=" + requested})
        assert status == 206 and data == expected
        assert headers["Content-Range"].endswith("/" + str(len(AUDIO)))
    assert api(path, headers={"Range": "bytes=99999999-"})[0] == 416
    assert api("/api/audio/unknown")[0] == 404
    status, error, _ = api("/api/analyze-url", b'{"url":"http://127.0.0.1/test.mp3"}')
    assert status == 400 and "公网" in error["error"]
    assert api("/api/analyze-url", b"bad-json")[0] == 400
    assert api("/api/analyze-upload", b"bad-audio")[0] == 422
    assert api("/api/analyze-upload", b"x", {"Content-Length": str(fetcher.MAX_BYTES + 1)})[0] == 413
    assert api("/api/library")[1]["facets"]["total"] == 1


def test_multipart(api):
    body = (b'--pulse\r\nContent-Disposition: form-data; name="file"; filename="drums.wav"\r\n'
            b'Content-Type: audio/wav\r\n\r\n' + AUDIO + b'\r\n--pulse--\r\n')
    status, result, _ = api("/api/analyze-upload", body, {"Content-Type": "multipart/form-data; boundary=pulse"})
    assert status == 200 and result["title"] == "drums.wav"
    assert api(result["audio_url"])[1] == AUDIO


def test_api_direct(api, url, monkeypatch):
    monkeypatch.setattr(server, "fetch_audio_from_url",
                        lambda source: fetcher.fetch_audio_from_url(source, allow_private_for_tests=True))
    status, result, _ = api("/api/analyze-url", json.dumps({"url": url + "/song.wav"}))
    assert status == 200 and result["source_type"] == "direct"
    assert api(result["audio_url"])[1] == AUDIO


def test_lru(folder):
    cache = server.AudioCache()
    assert cache.max_entries == 2
    tokens = []
    for i in range(3):
        directory = folder / str(i)
        directory.mkdir()
        path = directory / "audio"
        path.write_bytes(b"test")
        if i == 2:
            cache.open(tokens[0])[0].close()
        tokens.append(cache.add(fetcher.FetchedAudio(path, "test", "", "direct", "audio/wav", directory)))
    assert (folder / "0").exists() and not (folder / "1").exists() and (folder / "2").exists()
    cache.clear()
    assert not list(folder.iterdir())


def test_cleanup_stale_temp_dirs(folder):
    (folder / "bpm_url_old").mkdir()
    (folder / "bpm_upload_old").mkdir()
    keep_dir = folder / "static"
    keep_dir.mkdir()
    server.cleanup_stale_temp_dirs(folder)
    assert not (folder / "bpm_url_old").exists()
    assert not (folder / "bpm_upload_old").exists()
    assert keep_dir.exists()


BV_URL = "https://www.bilibili.com/video/BV1hFhVzUEmK/"


@pytest.fixture
def bili(monkeypatch):
    state = SimpleNamespace(spi=0, requests=[], cookies=[], failures=[], now=0)
    rows = [
        {"bvid": "BV1hFhVzUEmK", "title": '  <em class="keyword">夜曲</em>  &amp;\n Live ',
         "author": " A &amp; B ", "duration": "3:59", "pic": "//i0.hdslb.com/cover.jpg",
         "play": "12345", "pubdate": 1700000000},
        {"bvid": "BV2", "duration": "8:6", "pic": "https://evilhdslb.com/x", "play": -3, "pubdate": "bad"},
        {"bvid": "BV3", "duration": "1:02:05", "pic": "https://hdslb.com/a"},
        {"bvid": "BV4", "pic": "http://i0.hdslb.com/b"},
        {"bvid": "BV5", "pic": "https://i0.hdslb.com.evil.test/c"},
        {"bvid": "BVbad/id"}, {"bvid": None}, {"bvid": "av123"},
    ]

    def respond(req, timeout):
        parts = urlsplit(req.full_url)
        assert timeout == 10 and parts.hostname == "api.bilibili.com" and parts.scheme == "https"
        assert "Mozilla" in req.get_header("User-agent")
        if parts.path == "/x/frontend/finger/spi":
            assert req.get_header("Referer") == "https://www.bilibili.com/"
            state.spi += 1
            data = {"b_3": f"a{state.spi}", "b_4": f"b{state.spi}"}
        else:
            assert parts.path == "/x/web-interface/search/type"
            assert req.get_header("Referer") == "https://search.bilibili.com/"
            state.requests.append(parse_qs(parts.query))
            state.cookies.append(req.get_header("Cookie"))
            if state.failures:
                code = state.failures.pop(0)
                if code > 0:
                    raise HTTPError(req.full_url, code, "blocked", {}, BytesIO())
                return BytesIO(json.dumps({"code": code}).encode())
            data = {"result": rows, "numResults": 36, "numPages": 3}
        return BytesIO(json.dumps({"code": 0, "data": data}).encode())

    monkeypatch.setattr(fetcher, "_BILI_SPI_CACHE", {})
    monkeypatch.setattr(fetcher, "_BILI_SEARCH_CACHE", {})
    monkeypatch.setattr(fetcher, "time", SimpleNamespace(monotonic=lambda: state.now))
    monkeypatch.setattr(fetcher.request, "build_opener", lambda *args: SimpleNamespace(open=respond))
    return state


def test_bilibili_search_and_retry(bili):
    bili.failures = [-352]
    result = fetcher.search_bilibili(" 夜曲 & Live ")
    assert bili.cookies == ["buvid3=a1; buvid4=b1", "buvid3=a2; buvid4=b2"]
    assert bili.requests == [dict(search_type=["video"], keyword=["夜曲 & Live"], order=["totalrank"],
                                  duration=["0"], page=["1"], page_size=["12"])] * 2
    assert result["query"] == "夜曲 & Live" and result["has_more"] and result["num_results"] == 36
    items = result["items"]
    assert [i["bvid"] for i in items] == ["BV1hFhVzUEmK", "BV2", "BV3", "BV4", "BV5"]
    assert items[0] == dict(bvid="BV1hFhVzUEmK", url=BV_URL, title="夜曲 & Live", author="A & B",
                            pic="https://i0.hdslb.com/cover.jpg", duration_text="03:59",
                            duration_seconds=239, play=12345, pubdate=1700000000)
    assert [(i["duration_text"], i["duration_seconds"]) for i in items[1:3]] == [("08:06", 486), ("1:02:05", 3725)]
    assert [i["pic"] for i in items[1:]] == ["", "https://hdslb.com/a", "", ""]
    assert items[1]["play"] == items[1]["pubdate"] == 0
    bili.now = 59
    assert fetcher.search_bilibili(result["query"]) == result and len(bili.requests) == 2
    bili.now = 60
    assert fetcher.search_bilibili(result["query"]) == result and len(bili.requests) == 3
    assert bili.spi == 2
    bili.failures = [412]
    assert not fetcher.search_bilibili(result["query"], page=3)["has_more"]
    assert bili.cookies[-2:] == ["buvid3=a2; buvid4=b2", "buvid3=a3; buvid4=b3"]
    bili.now += 6 * 3600
    fetcher.search_bilibili("other")
    assert bili.spi == 4
    bili.failures = [-412, 412]
    with pytest.raises(fetcher.DownloadError, match="稍后重试"):
        fetcher.search_bilibili("blocked")
    assert len(bili.requests) == 8 and bili.spi == 5


def test_bilibili_search_api_and_csp(api, bili):
    endpoint = "/api/search/bilibili?"
    for query in ("", "q=%20", "q=" + "a" * 121, "q=x&order=bad", "q=x&duration=2",
                  "q=x&page=0", "q=x&page=51", "q=x&page_size=21", "q=x&page_size=no"):
        status, data, _ = api(endpoint + query)
        assert status == 400 and data["error"]
    assert not bili.requests
    path = endpoint + "q=music&order=pubdate&duration=1&page=2&page_size=8"
    status, data, headers = api(path)
    assert status == 200 and data["items"][0]["saved_record"] is None
    assert "img-src 'self' data: https://*.hdslb.com;" in headers["Content-Security-Policy"]
    assert (data["order"], data["duration"], data["page"], data["page_size"]) == ("pubdate", 1, 2, 8)
    saved = server.LIBRARY.upsert_from_analysis({"bpm": 165}, title="曲名", source_url=BV_URL + "?p=1",
                                                meta_artist="艺人", musical_key="A Minor", camelot="8A")
    items = api(path)[1]["items"]
    assert items[0]["saved_record"] == dict(id=saved["id"], bpm=165, title="曲名", artist="艺人",
                                           musical_key="A Minor", camelot="8A")
    assert items[1]["saved_record"] is None and len(bili.requests) == 1
    assert "saved_record" not in fetcher.search_bilibili("music", order="pubdate", duration=1,
                                                        page=2, page_size=8)["items"][0]
    bili.failures = [503]
    status, data, _ = api(endpoint + "q=other")
    assert status == 502 and data["error"]


def test_cli_search_and_schema(folder, capsys, bili):
    db = folder / "library.db"
    saved = LibraryStore(db).upsert_from_analysis({"bpm": 165}, title="曲名", source_url=BV_URL)
    args = ("--db", db, "search", "夜曲")
    result = cli_json(capsys, *args, "--source", "bilibili", "--order", "click",
                      "--duration", "under10", "--page", 2, "--limit", 6)
    assert result["ok"] and result["items"][0]["saved_record"]["id"] == saved["id"]
    assert result["items"][1]["saved_record"] is None
    assert bili.requests[-1] == dict(search_type=["video"], keyword=["夜曲"], order=["click"],
                                     duration=["1"], page=["2"], page_size=["6"])
    assert cli_json(capsys, *args)["duration"] == 0
    schema = cli_json(capsys, "schema")["commands"]["search"]
    assert schema["arguments"]["--limit"]["default"] == 12 and "items" in schema["output"]
    cli_json(capsys, *args, "--order", "wrong", code=2)
    bili.failures = [503]
    assert cli_json(capsys, *args, "--page", 3, code=3)["error_type"] == "url_fetch_error"


def test_canonical_urls_and_platforms():
    assert canonicalize_url("  ") == ""
    assert canonicalize_url(BV_URL + "?p=1&vd_source=z") == BV_URL
    assert canonicalize_url(BV_URL + "?p=-2") == BV_URL
    assert canonicalize_url("https://m.bilibili.com/video/BV1hFhVzUEmK?p=2&trackid=x#t") == BV_URL + "?p=2"
    for path in ("youtu.be/A-b_c", "youtube.com/watch?v=A-b_c", "www.youtube.com/shorts/A-b_c"):
        assert canonicalize_url("https://" + path) == "https://www.youtube.com/watch?v=A-b_c"
        assert detect_platform("https://" + path, "direct") == "YouTube"
    assert canonicalize_url("https://x.org/s?z=3&si=x&UTM_id=1&feature=y&a=2#f") == "https://x.org/s?a=2&z=3"
    assert detect_platform("https://b23.tv/abc", "direct") == "B站"
    assert detect_platform("https://m.soundcloud.com/abc", "direct") == "SoundCloud"
    assert detect_platform("https://notyoutube.com/?bilibili.com", "yt-dlp") == "网页"
    assert [bpm_band_tag(n) for n in (99.99, 100, 130, 160)] == [
        "<100 慢速", "100-130 中速", "130-160 轻快", "160+ 疾走"]


def test_local_rules():
    def enrich(title, **kwargs):
        return LocalRuleEnricher().enrich(title=title, url=BV_URL, source_type="yt-dlp", bpm=165, **kwargs)

    assert enrich("【TIF 2024】 【=LOVE 8周年】 最强金曲") == ("=LOVE", ["Live", "B站", "160+ 疾走"])
    assert enrich("[4K 60FPS] YOASOBI「アイドル」 Official Music Video")[0] == "YOASOBI"
    assert enrich("周杰伦 - 晴天 (Live版)")[0] == "周杰伦"
    assert enrich("这片天空因你打响了心动｜この空がトリガー｜=LOVE 6th 4KBD中字 p01 6th 4KBD")[0] == "=LOVE"
    assert enrich("2024-03-02 - 节目", meta_artist="Group", aliases={"GROUP": "A"})[0] == "A"
    assert enrich("【其他】 group A - song", aliases={"Group": "B", "Group A": "C"})[0] == "C"
    assert enrich("【其他】 group - song", aliases={"Group": "B", "B": "C"})[0] == "B"
    assert enrich("another", aliases={"other": "B"})[0] == "未分类"
    assert enrich("Live LIVE MV PV COVER 伴奏 Remix dj unplugged")[1] == [
        "Live", "MV", "翻唱", "伴奏", "Remix", "弹唱", "B站", "160+ 疾走"]


def test_persistent_library(folder):
    path = folder / "db/library.db"
    store = LibraryStore(path)
    source = dict(title="【=LOVE 8周年】 song", source_url=BV_URL, source_type="yt-dlp")
    with ThreadPoolExecutor(max_workers=4) as pool:
        records = list(pool.map(lambda _: store.upsert_from_analysis({"bpm": 165}, **source), range(8)))
    assert {r["id"] for r in records} == {1}
    store = LibraryStore(path)
    item = store.update_track(1, bpm=99, artist=" イコラブ ")
    assert item["tags"] == ["Live", "B站", "<100 慢速"] and not item["manual_tags"]
    source.update(source_url=BV_URL + "?trackid=3", title="[New] MV")
    item = store.upsert_from_analysis({"bpm": 140, "engine": "beat_this"}, **source)
    assert item["id"] == 1 and item["artist"] == "イコラブ" and item["bpm"] == 99
    assert item["detected_bpm"] == 140 and item["engine"] == "beat_this"
    assert item["tags"] == ["MV", "B站", "<100 慢速"]
    store.update_track(1, tags=[" Test ", "Test", " "])
    item = store.upsert_from_analysis({"bpm": 155}, **source)
    assert item["tags"] == ["Test"] and item["manual_tags"] == 1
    for tempo in (110, 120):
        store.upsert_from_analysis({"bpm": tempo}, title="【イコラブ】 共演")
    store.upsert_alias("イコラブ", "=LOVE")
    assert store.reapply_rules() == 3
    assert store.list_facets()["artists"] == [{"name": "=LOVE", "count": 3}]
    assert store.list_tracks(artist="=LOVE", q="teST", tag="Test")[0]["id"] == 1
    assert [r["bpm"] for r in store.list_tracks(sort="bpm_desc", bpm_min=110, bpm_max=120)] == [120, 110]
    assert store.batch_update([1, 2, 2], artist="イコラブ", add_tags=["New"], remove_tags=["Test"]) == 2
    assert store.list_tracks(sort="bpm_asc")[0]["tags"] == ["New"]
    assert store.update_track(2, artist="")["artist"] == "未分类"
    assert store.delete_tracks([1, 3]) == 2 and store.list_facets()["total"] == 1


def test_reapply_automatic_fields(folder):
    store = LibraryStore(folder / "library.db")
    store.upsert_from_analysis({"bpm": 100}, title="Artist - Song")
    store.update_track(1, title="[Band] Remix", bpm=160)
    assert store.reapply_rules() == 1
    item = store.list_tracks()[0]
    assert item["artist"] == "Band" and item["tags"] == ["Remix", "本地", "160+ 疾走"]
    assert item["manual_bpm"] and item["detected_bpm"] == 100
    assert store.reapply_rules() == 0


def test_library_api(api, url, monkeypatch):
    def fetch(source):
        audio = fetcher.fetch_audio_from_url(url + "/song.wav", allow_private_for_tests=True)
        audio.source_url, audio.title, audio.meta_artist = source, "测试", "イコラブ"
        return audio

    monkeypatch.setattr(server, "fetch_audio_from_url", fetch)
    _, result, _ = api("/api/analyze-url", json.dumps({"url": BV_URL + "?spm_id_from=x"}))
    assert result["canonical_url"] == BV_URL and result["artist"] == "イコラブ"
    assert {"musical_key", "camelot", "key_confidence"} <= result.keys()
    assert result["record_id"] == 1 and "B站" in result["tags"]
    path = "/api/library/1"
    assert api(path, b'{"bpm":-1}', method="PATCH")[0] == 400
    assert api(path, b'{"tags":"bad"}', method="PATCH")[0] == 400
    assert api(path, b'{"id":2}', method="PATCH")[0] == 400
    assert api(path, headers={"Origin": "https://example.org"}, method="DELETE")[0] == 403
    assert api("/api/library?bpm_max=nan")[0] == 400
    alias = {"alias": "イコラブ", "canonical_artist": "=LOVE"}
    assert api("/api/aliases", json.dumps(alias))[1]["aliases"][0]["canonical_artist"] == "=LOVE"
    assert api("/api/aliases/reapply", method="POST")[1] == {"updated": 1}
    status, body, _ = api(path, b'{"bpm":165,"title":"New"}', method="PATCH")
    assert status == 200 and body["item"]["manual_bpm"] and body["facets"]["total"] == 1
    assert api("/api/library/batch", b'{"ids":[1],"action":"update","add_tags":["abc"]}')[1]["affected"] == 1
    data = api("/api/library?q=ABC&artist=%3DLOVE&tag=abc&bpm_min=165&sort=title_asc")[1]
    assert data["items"][0]["title"] == "New" and len(data["aliases"]) == 1
    assert api("/api/library?bpm_max=160")[1]["items"] == []
    status, csv_data, headers = api("/api/library/export?format=csv")
    assert status == 200 and "otalab-library.csv" in headers["Content-Disposition"]
    assert csv_data.decode().startswith("\ufeffid,title,artist,bpm,detected_bpm,confidence,tags,canonical_url,")
    assert api("/api/library/export?format=json")[1] == data["items"]
    assert api("/api/aliases/" + quote(alias["alias"]), method="DELETE")[1] == {"aliases": []}
    assert api("/api/aliases")[1]["aliases"] == []
    assert api(path, method="DELETE")[1]["deleted"] == 1
    assert api(path, b'{"artist":"x"}', method="PATCH")[0] == 404
    assert api("/api/library/batch", b'{"ids":[1],"action":"delete"}')[1]["affected"] == 0


def cli_json(capsys, *args, code=0):
    status = cli.main([str(arg) for arg in args])
    output = capsys.readouterr()
    assert status == code, output
    result = json.loads(output.out)
    if code:
        assert result["ok"] is False and result["exit_code"] == code
        assert result["error"] and result["error"] in output.err
    return result


def test_cli_schema_health(folder, capsys, monkeypatch):
    db = folder / "data/library.db"
    monkeypatch.setattr(cli.library, "DEFAULT_DB", db)
    schema = cli_json(capsys, "schema")
    assert schema["ok"] and schema["name"] == "otalab" and schema["version"]
    assert schema["exit_codes"]["4"] == "audio_analysis_error"
    assert schema["commands"]["analyze"]["arguments"]["--save"]["default"] is True
    assert "beat_count" in schema["commands"]["analyze"]["output"]
    assert "library update" in schema["commands"] and "alias reapply" in schema["commands"]
    assert not db.parent.exists()
    health = cli_json(capsys, "health")
    assert health == {"ok": True, "track_count": 0, "db_path": str(db), **schema["capabilities"]}
    assert all(isinstance(health[key], bool) for key in ("ffmpeg", "beat_this", "yt_dlp"))
    LibraryStore(db).upsert_from_analysis({"bpm": 120}, title="Song")
    assert cli_json(capsys, "--pretty", "health", "--db", db)["track_count"] == 1


def test_cli_enrich_read_only(folder, capsys):
    db = folder / "missing/library #1.db"
    result = cli_json(capsys, "--db", db, "enrich", "--title", "【=LOVE 8周年】夏祭り恋慕う",
                      "--url", "https://www.bilibili.com/video/BV1Y3QMBBE5x/?spm_id_from=1", "--bpm", 160)
    assert result == {"ok": True, "canonical_url": "https://www.bilibili.com/video/BV1Y3QMBBE5x/",
                      "platform": "B站", "artist": "=LOVE", "tags": ["Live", "B站", "160+ 疾走"]}
    assert not db.parent.exists()
    LibraryStore(db).upsert_alias("イコラブ", "=LOVE")
    before = db.read_bytes()
    result = cli_json(capsys, "enrich", "--title", "曲", "--meta-artist", "イコラブ", "--db", db)
    assert result["artist"] == "=LOVE" and result["platform"] == "本地"
    assert db.read_bytes() == before


def test_cli_analyze(folder, capsys):
    wav, db = folder / "曲 1.wav", folder / "library.db"
    wav.write_bytes(AUDIO)
    args = ("analyze", wav, "--backend", "dsp", "--db", db)
    result = cli_json(capsys, *args)
    assert result["ok"] and result["saved"] and result["record_id"] == 1
    assert result["engine"] == "dsp" and result["title"] == wav.name
    assert result["beat_count"] == result["downbeat_count"] == 0
    assert {"waveform", "beats", "downbeats"}.isdisjoint(result)
    store = LibraryStore(db)
    store.upsert_alias("group", "Group A")
    before = db.read_bytes()
    result = cli_json(capsys, *args, "--include-waveform", "--no-save", "--max-seconds", 8,
                      "--title", "group - song")
    assert result["ok"] and not result["saved"] and result["record_id"] is None
    assert result["artist"] == "Group A" and result["analyzed_duration"] == 8
    assert len(result["waveform"]) == 240 and "beats" not in result
    assert db.read_bytes() == before and len(store.list_tracks()) == 1
    assert wav.read_bytes() == AUDIO


def test_cli_url_cleanup_and_beats(folder, capsys, monkeypatch):
    db = folder / "library.db"
    download = folder / "download"
    url = BV_URL + "?trackid=3"

    def fetch(target):
        assert target == url
        download.mkdir()
        path = download / "track.wav"
        path.write_bytes(AUDIO)
        return fetcher.FetchedAudio(path, "Song", target, "yt-dlp", "audio/wav", download, "Artist")

    beats = np.arange(.2, 16, .5)
    monkeypatch.setattr(fetcher, "fetch_audio_from_url", fetch)
    monkeypatch.setattr(bpm_engine, "_get_beat_this_tracker", lambda: lambda pcm, sr: (beats, beats[::4]))
    args = ("analyze", url, "--db", db, "--backend", "beat_this")
    result = cli_json(capsys, *args, "--no-save")
    assert result["artist"] == "Artist" and result["canonical_url"] == BV_URL
    assert result["beat_count"] == len(beats) and result["downbeat_count"] == len(beats[::4])
    assert "beats" not in result and not db.exists() and not download.exists()
    saved = cli_json(capsys, *args, "--include-beats", "--title", "New - Song")
    assert saved["artist"] == "New" and saved["source_url"] == url
    assert saved["beats"] == np.round(beats, 3).tolist()
    assert saved["downbeats"] == saved["beats"][::4]
    assert "waveform" not in saved and not download.exists()
    assert cli_json(capsys, *args)["record_id"] == saved["record_id"]
    monkeypatch.setattr(bpm_engine, "_get_beat_this_tracker", lambda: None)
    assert cli_json(capsys, *args, code=4)["error_type"] == "audio_analysis_error"
    assert not download.exists()


@pytest.mark.parametrize("fmt", ["ndjson", "json"])
def test_cli_batch(folder, capsys, monkeypatch, fmt):
    wav, db = folder / "song.wav", folder / "library.db"
    wav.write_bytes(AUDIO)
    targets = folder / "targets.txt"
    targets.write_text(f"  # comment\n\n {wav} \n", encoding="utf-8")
    monkeypatch.setattr("sys.stdin", StringIO("# ignored\nmissing2.wav\n"))
    args = ["batch-analyze", "missing.wav", "--file", str(targets), "--stdin",
            "--backend", "dsp", "--db", str(db), "--no-save", "--pretty"]
    if fmt == "json":
        args += ["--format", fmt]
    assert cli.main(args) == 1
    output = capsys.readouterr()
    if fmt == "json":
        summary = json.loads(output.out)
        items = summary.pop("results")
        assert summary == {"ok": False, "total": 3, "succeeded": 1, "failed": 2}
    else:
        items = [json.loads(line) for line in output.out.splitlines()]
    assert [i["target"] for i in items] == ["missing.wav", str(wav), "missing2.wav"]
    assert items[0]["exit_code"] == 2 and items[2]["error_type"] == "usage_error"
    assert items[1]["ok"] and "waveform" not in items[1] and "beats" not in items[1]
    assert not db.exists()


def test_cli_library(folder, capsys):
    db = folder / "library.db"
    store = LibraryStore(db)
    for bpm in (110, 120, 140):
        store.upsert_from_analysis({"bpm": bpm}, title="A - Test Live")
    args = ("library", "--db", db)
    result = cli_json(capsys, *args, "list", "--artist", "A", "--tag", "Live", "-q", "TEST",
                      "--bpm-min", 110, "--bpm-max", 120, "--limit", 1, "--sort", "bpm_asc")
    assert result["count"] == 1 and result["total"] == 2 and result["facets"]["total"] == 3
    assert result["items"] == [cli_json(capsys, *args, "get", 1)["item"]]
    item = cli_json(capsys, *args, "update", 1, "--artist", "新艺人", "--bpm", 165, "--title", "曲名",
                    "--remove-tag", "Live", "--add-tag", "X", "--add-tag", "Y")["item"]
    assert item["artist"] == "新艺人" and item["bpm"] == 165 and item["title"] == "曲名"
    assert item["tags"] == ["本地", "160+ 疾走", "X", "Y"]
    assert cli_json(capsys, *args, "update", 1, "--tags", "A, B, A")["item"]["tags"] == ["A", "B"]
    cli_json(capsys, *args, "update", 1, "--tags", "A", "--add-tag", "B", code=2)
    cli_json(capsys, *args, "update", 99, "--add-tag", "A", code=5)
    assert cli.main(["--db", str(db), "library", "list", "--format", "table"]) == 0
    assert "新艺人" in capsys.readouterr().out
    assert cli_json(capsys, *args, "export") == store.list_tracks()
    assert cli.main(["--db", str(db), "library", "export", "--format", "csv"]) == 0
    assert capsys.readouterr().out == store.export_csv()
    for fmt in ("csv", "json"):
        path = folder / f"曲库.{fmt}"
        result = cli_json(capsys, *args, "export", "--format", fmt, "--output", path)
        assert result == {"ok": True, "format": fmt, "path": str(path), "bytes": path.stat().st_size}
        if fmt == "csv":
            assert path.read_bytes() == store.export_csv().encode()
        else:
            assert json.loads(path.read_bytes()) == store.list_tracks()
    assert cli_json(capsys, *args, "delete", 1, 2, 99)["deleted"] == 2
    assert cli_json(capsys, *args, "get", 1, code=5)["error_type"] == "not_found"
    cli_json(capsys, *args, "delete", 1, code=5)


def test_cli_alias(folder, capsys):
    db = folder / "library.db"
    store = LibraryStore(db)
    store.upsert_from_analysis({"bpm": 150}, title="イコラブ - 曲")
    args = ("--db", db, "alias")
    result = cli_json(capsys, *args, "set", "イコラブ", "=LOVE")
    assert result["aliases"][0]["canonical_artist"] == "=LOVE"
    assert cli_json(capsys, *args, "list") == result
    assert cli_json(capsys, *args, "reapply")["updated"] == 1
    assert store.list_tracks()[0]["artist"] == "=LOVE"
    assert cli.main(["alias", "list", "--format", "table", "--db", str(db)]) == 0
    assert "イコラブ\t=LOVE" in capsys.readouterr().out
    assert cli_json(capsys, *args, "delete", "イコラブ")["aliases"] == []


def test_cli_errors(folder, capsys):
    silent = folder / "silent.wav"
    silent.write_bytes(clicks(0, 4))
    args = ("--db", folder / "library.db")
    for target, code, kind in [("http://127.0.0.1/a.mp3", 3, "url_fetch_error"),
                               (folder / "missing.wav", 2, "usage_error"),
                               (silent, 4, "audio_analysis_error")]:
        assert cli_json(capsys, *args, "analyze", target, "--backend", "dsp", code=code)["error_type"] == kind
    cli_json(capsys, *args, "batch-analyze", silent, "--file", folder / "absent.txt", code=2)
    for invalid in [(), ("batch-analyze",), ("enrich",), ("analyze", "x", "--backend", "unknown"),
                    ("enrich", "--title", "曲", "--bpm", "nan"), ("library", "list", "--limit", -1)]:
        assert cli_json(capsys, *args, *invalid, code=2)["error_type"] == "usage_error"
    assert cli_json(capsys, "--db", folder, "health", code=1)["error_type"] == "internal_error"


def test_cli_wrapper(folder):
    alias = subprocess.run([ROOT / "tempopulse", "schema"], cwd=folder, capture_output=True,
                           encoding="utf-8", check=True, timeout=20)
    assert json.loads(alias.stdout)["name"] == "otalab"
    wav = folder / "本地 曲.wav"
    wav.write_bytes(AUDIO)
    command = [ROOT / "otalab", "--db", "library.db"]
    run = subprocess.run([*command, "batch-analyze", "--stdin", "--backend", "dsp"], cwd=folder,
                         input=wav.name + "\n", capture_output=True, encoding="utf-8", timeout=20)
    assert run.returncode == 0 and not run.stderr
    assert json.loads(run.stdout)["title"] == wav.name and wav.name in run.stdout
    assert len(run.stdout.splitlines()) == 1 and (folder / "library.db").is_file()
    run = subprocess.run([*command, "library", "get", "999"], cwd=folder,
                         capture_output=True, encoding="utf-8", timeout=20)
    assert run.returncode == 5 and json.loads(run.stdout)["error"] in run.stderr


@pytest.mark.parametrize("chords,key,code", [
    ([(60, 64, 67), (65, 69, 72), (67, 71, 74)], "C Major", "8B"),
    ([(57, 60, 64), (62, 65, 69), (64, 68, 71)], "A Minor", "8A"),
])
def test_musical_key(folder, monkeypatch, chords, key, code):
    t = np.arange(RATE) / RATE
    samples = np.concatenate([sum(np.sin(2 * np.pi * 440 * 2 ** ((note - 69) / 12) * t)
                                  for note in chord) / 3 for chord in chords] * 2)
    path = folder / "chords.wav"
    path.write_bytes(wav_bytes(samples))
    beats = np.arange(.2, 6, .5)
    monkeypatch.setattr(bpm_engine, "_get_beat_this_tracker", lambda: lambda pcm, sr: (beats, beats[::4]))
    for backend in ("dsp", "beat_this"):
        result = analyze_audio_file(path, backend=backend)
        assert result.engine == backend
        assert (result.musical_key, result.camelot) == (key, code)
        assert .45 <= result.key_confidence <= 1
        assert round(result.key_confidence, 3) == result.key_confidence
    assert bpm_engine._estimate_key(np.zeros(RATE)) == ("", "", 0.0)


def test_marker_formats():
    beats = [.36, .88, 1.36, 1.99, 2.55, 3.05]
    args = ("歌名\r\nTest", 120, 10, .1, beats, [.4, 2.52])
    data = markers.export_markers_csv(*args)
    assert data.startswith("\ufeffMarker Name,Description,In,Out,Duration,Marker Type\r\n")
    rows = list(csv.reader(StringIO(data[1:])))[1:]
    assert len(rows) == len(beats)
    assert rows[0] == ["Bar 1", "Downbeat · 120.0 BPM (0.360s)", "00:00:00:11",
                       "00:00:00:11", "00:00:00:00", "Comment"]
    assert rows[1][:2] == ["Beat 1.2", "120.0 BPM (0.880s)"]
    bars = markers.export_markers_csv(*args, downbeats_only=True)
    assert "Beat " not in bars and "Bar 2" in bars and bars.count("Comment") == 2
    edl = markers.export_markers_edl(*args)
    assert edl.startswith("TITLE: 歌名 Test\nFCM: NON-DROP FRAME\n\n")
    assert "00:00:00:11 00:00:00:12 00:00:00:11 00:00:00:12" in edl
    assert "|C:ResolveColorRed |M:Bar 1 |D:1" in edl
    assert "|C:ResolveColorBlue |M:Beat 1.2 |D:1" in edl
    assert "00:00:02:00 00:00:02:01" in edl
    assert "Blue" not in markers.export_markers_edl(*args, downbeats_only=True)
    assert markers.format_timecode(83.5) == "00:01:23:15"
    assert markers.format_timecode(59.999, 25) == "00:01:00:00"
    assert markers.format_timecode(3600, 29.97) == "00:59:56:12"
    assert markers.resolve_marker_beats(120, 2.25, .25, [.9], []) == (
        [.25, .75, 1.25, 1.75, 2.25], {0, 4})
    assert markers.resolve_marker_beats(120, 10, 0, beats, []) == (beats, {0, 4})
    assert markers.resolve_marker_beats(120, 10, 0, beats, [1.41]) == (beats, {2})


def test_library_migration(folder):
    path = folder / "legacy.db"
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE tracks (
            id INTEGER PRIMARY KEY AUTOINCREMENT, canonical_url TEXT UNIQUE, source_url TEXT,
            source_type TEXT, title TEXT, bpm REAL, detected_bpm REAL, confidence REAL,
            confidence_label TEXT, tempo_marking TEXT, duration REAL, beat_offset REAL, engine TEXT,
            artist TEXT, tags_json TEXT, manual_artist INTEGER DEFAULT 0, manual_tags INTEGER DEFAULT 0,
            manual_bpm INTEGER DEFAULT 0, created_at TEXT, updated_at TEXT
        );
        INSERT INTO tracks (id, title, artist, tags_json, bpm, duration, beat_offset, manual_bpm)
        VALUES (7, 'Old', 'Artist', '["Live"]', 120, 2, 0.25, 1);
    """)
    db.close()
    store = LibraryStore(path)
    old, = store.list_tracks()
    assert old["title"] == "Old" and old["tags"] == ["Live"] and old["manual_bpm"] == 1
    assert old["musical_key"] == old["camelot"] == ""
    assert old["key_confidence"] == old["beat_count"] == old["downbeat_count"] == 0
    assert "(0.250s)" in markers.export_markers_csv(**store.get_track_markers_data(7))
    beats = [.2, .68, 1.21, 1.73]
    new = store.upsert_from_analysis({"bpm": 121}, title="New", source_url=BV_URL,
                                     musical_key="F# Major", camelot="2B", key_confidence=.9,
                                     beats=beats, downbeats=[.2])
    store = LibraryStore(path)
    assert store.find_by_canonical_url(BV_URL) == new
    assert store.list_tracks(q="f# major") == store.list_tracks(q="2b") == [new]
    assert new["beat_count"] == 4 and new["downbeat_count"] == 1
    assert not {"beats", "downbeats", "beats_json", "downbeats_json"} & new.keys()
    assert store.get_track_markers_data(new["id"])["beats"] == beats
    assert store.get_track_markers_data(99) is None
    assert "F# Major,2B,0.9" in store.export_csv()
    assert json.loads(store.export_json())[0] == new


def test_flat_playlist(monkeypatch):
    url = "https://8.8.8.8/list"
    info = {"title": "Collection", "entries": [
        None, {"url": "file:///path"}, {"url": "BV1hFhVzUEmK", "title": "B站", "duration": 10},
        {"url": "abcdefghijk", "title": "YT"}, {"webpage_url": BV_URL + "?p=2"}]}
    monkeypatch.setattr(fetcher, "_media_proxy", lambda _: nullcontext("socks5h://proxy"))
    monkeypatch.setattr(fetcher, "find_yt_dlp", lambda: "yt-dlp")

    def run(args, **kwargs):
        assert args[:9] == ["yt-dlp", "--ignore-config", "--no-plugin-dirs", "--no-cache-dir",
                            "--proxy", "socks5h://proxy", "--flat-playlist", "--dump-single-json",
                            "--no-warnings"]
        assert args[-4:] == ["--playlist-end", "50" if "entries" in info else "1", "--", url]
        assert kwargs["env"]["NO_PROXY"] == "" and kwargs["timeout"] == 35
        return subprocess.CompletedProcess(args, 0, json.dumps(info))

    monkeypatch.setattr(subprocess, "run", run)
    data = fetcher.resolve_playlist_urls(url, max_items=100)
    assert data["playlist_title"] == "Collection" and data["source_url"] == url
    assert [i["url"] for i in data["items"]] == [BV_URL, "https://www.youtube.com/watch?v=abcdefghijk",
                                               BV_URL + "?p=2"]
    assert data["items"][0]["duration"] == 10.0 and data["items"][1]["duration"] is None
    info = {"title": "Single", "webpage_url": BV_URL, "url": "https://example.org/stream"}
    assert fetcher.resolve_playlist_urls(url, max_items=0)["items"] == [
        {"url": BV_URL, "title": "Single", "duration": None}]
    with pytest.raises(fetcher.UrlFetchError):
        fetcher.resolve_playlist_urls("http://127.0.0.1/")
    monkeypatch.setattr(fetcher, "find_yt_dlp", lambda: None)
    with pytest.raises(fetcher.UrlFetchError) as exc:
        fetcher.resolve_playlist_urls(url)
    assert exc.value.status_code == 422


def test_playlist_job_and_markers(api, folder, monkeypatch):
    server.LIBRARY.upsert_from_analysis({"bpm": 110}, title="Old", source_url=BV_URL)
    items = [{"url": BV_URL + "?trackid=1", "title": "Old"},
             {"url": BV_URL + "?p=2", "title": "Bad"}, {"url": BV_URL + "?p=3", "title": "New"}]
    monkeypatch.setattr(server, "resolve_playlist_urls",
                        lambda url, max_items: dict(playlist_title="List", source_url=url, items=items))
    status, data, _ = api("/api/playlist/resolve", json.dumps({"url": BV_URL, "limit": 3}))
    assert status == 200 and [i["already_in_library"] for i in data["items"]] == [True, False, False]
    assert data["items"][0]["record_id"] == 1 and data["items"][0]["bpm"] == 110
    assert data["items"][0]["canonical_url"] == BV_URL
    started, release = Event(), Event()
    directory = folder / "media"

    def fetch(url):
        directory.mkdir()
        started.set()
        assert release.wait(5)
        return fetcher.FetchedAudio(directory / url[-1], "Fetched", url, "yt-dlp", "audio/wav", directory)

    def analyze(path):
        if path.name == "2":
            raise AudioAnalysisError("bad media")
        return bpm_engine.AnalysisResult(120, .8, "高", "", [], 6, 6, .1, [], "beat_this",
                                         [.37, .9, 1.4, 1.85], [.37], "A Minor", "8A", .91)

    monkeypatch.setattr(server, "fetch_audio_from_url", fetch)
    monkeypatch.setattr(server, "analyze_audio_file", analyze)
    status, job, _ = api("/api/playlist/import", json.dumps({"items": items}))
    assert status == 202 and job["status"] == "running" and job["total"] == 3
    path = "/api/jobs/" + job["job_id"]
    try:
        assert started.wait(3)
        state = api(path)[1]
        assert state["done"] == state["skipped"] == 1 and state["current_title"] == "Bad"
    finally:
        release.set()
    for _ in range(100):
        state = api(path)[1]
        if state["status"] == "done":
            break
        time.sleep(.01)
    assert state["status"] == "done" and state["done"] == 3
    assert state["skipped"] == state["succeeded"] == state["failed"] == 1
    assert state["results"][1]["error"] == "bad media" and not directory.exists()
    assert api("/api/library?q=8A")[1]["items"][0]["beat_count"] == 4
    assert api("/api/jobs/missing")[0] == 404
    assert api("/api/playlist/import", json.dumps({"items": items * 17}))[0] == 400
    path = "/api/library/2/markers"
    status, raw, headers = api(path + "?format=csv&fps=25&downbeats_only=1")
    assert status == 200 and headers["Content-Type"] == "text/csv; charset=utf-8"
    assert 'filename="markers-2.csv"' in headers["Content-Disposition"]
    assert raw.startswith(b"\xef\xbb\xbf") and b"(0.370s)" in raw and b"00:00:00:09" in raw and b"Beat " not in raw
    status, raw, headers = api(path + "?format=edl")
    assert status == 200 and headers["Content-Type"] == "text/plain; charset=utf-8"
    assert b"ResolveColorRed" in raw and b"ResolveColorBlue" in raw
    assert api(path + "?fps=nan")[0] == api(path + "?format=txt")[0] == 400
    assert api("/api/library/999/markers")[0] == 404


def test_cli_playlist_and_markers(capsys, folder, monkeypatch):
    db = folder / "tracks.db"
    download = folder / "download"

    def resolve(url, max_items):
        assert max_items == 20
        return dict(playlist_title="List", source_url=url, items=[dict(url=BV_URL, title="Song", duration=16)])

    def fetch(url):
        download.mkdir()
        path = download / "file.wav"
        path.write_bytes(AUDIO)
        return fetcher.FetchedAudio(path, "Song", url, "yt-dlp", "audio/wav", download)

    monkeypatch.setattr(fetcher, "resolve_playlist_urls", resolve)
    monkeypatch.setattr(fetcher, "fetch_audio_from_url", fetch)
    args = ["import-playlist", BV_URL, "--db", str(db), "--backend", "dsp", "--max-seconds", "6"]
    preview = cli_json(capsys, *args, "--dry-run")
    assert not preview["items"][0]["already_in_library"] and not db.exists()
    result = cli_json(capsys, *args)
    assert result["status"] == "succeeded" and result["analyzed_duration"] == 6
    assert {"musical_key", "camelot", "key_confidence"} <= result.keys() and not download.exists()
    assert cli_json(capsys, *args, "--dry-run")["items"][0]["record_id"] == 1
    assert cli_json(capsys, *args, "--format", "json")["skipped"] == 1
    assert cli_json(capsys, *args, "--no-skip-existing")["record_id"] == 1
    args = ["markers", "1", "--db", str(db)]
    assert cli.main(args) == 0 and capsys.readouterr().out.startswith("\ufeffMarker Name,")
    assert cli.main([*args, "--format", "edl"]) == 0
    assert "ResolveColorBlue" in capsys.readouterr().out
    target = folder / "bars.edl"
    summary = cli_json(capsys, *args, "--format", "edl", "--fps", 24, "--downbeats-only", "--output", target)
    assert summary["bytes"] == target.stat().st_size and "Blue" not in target.read_text()
    cli_json(capsys, *args, "--output", db, code=2)
    cli_json(capsys, "markers", 99, "--db", db, code=5)
    schema = cli_json(capsys, "schema")
    assert {"import-playlist", "markers"} <= schema["commands"].keys()
    assert {"musical_key", "camelot", "key_confidence"} <= schema["types"]["track"].keys()


def test_full_analysis_and_safety_limit(folder, monkeypatch):
    path = folder / "live.wav"
    path.write_bytes(clicks(120, 318.67))

    def tracker(pcm, sr):
        beats = np.arange(.2, len(pcm) / sr, .5)
        return beats, beats[::4]

    monkeypatch.setattr(bpm_engine, "_get_beat_this_tracker", lambda: tracker)
    result = analyze_audio_file(path)
    assert result.analyzed_duration == 318.67
    assert result.beats[-1] > 318 and result.downbeats[-1] > 316
    assert len(result.waveform) == 240 and result.waveform[-1] > 0
    assert analyze_audio_file(path, max_analyze_seconds=250).analyzed_duration == 250
    monkeypatch.setattr(bpm_engine, "MAX_FULL_SECONDS", 12.0)
    assert analyze_audio_file(path).analyzed_duration == 12


def test_fetch_video(url, folder, monkeypatch):
    with pytest.raises(fetcher.UrlFetchError, match="1080P"):
        fetcher.fetch_video_from_url(url, quality="2160")
    with pytest.raises(fetcher.UrlFetchError, match="公网"):
        fetcher.fetch_video_from_url(url + "/song.mp4")
    with pytest.raises(fetcher.UrlFetchError) as error:
        fetcher.fetch_video_from_url(url + "/song.mp4", max_bytes=10, allow_private_for_tests=True)
    assert error.value.status_code == 413 and not list(folder.iterdir())

    def run(args, **kwargs):
        assert "--fixup" not in args and "--no-playlist" in args
        assert args[args.index("--merge-output-format") + 1] == "mp4"
        assert "height<=1080" in args[args.index("-f") + 1]
        assert args[args.index("--proxy") + 1] == "socks5h://127.0.0.1:1234"
        assert kwargs["timeout"] == 90
        output = Path(args[args.index("-o") + 1].replace("%(ext)s", "mp4"))
        output.write_bytes(b"video")
        output.with_suffix(".part").touch()
        return subprocess.CompletedProcess(args, 0, '{"title":"舞台"}')

    monkeypatch.setattr(fetcher, "find_yt_dlp", lambda: "yt-dlp")
    monkeypatch.setattr(fetcher, "_media_proxy", lambda _: nullcontext("socks5h://127.0.0.1:1234"))
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(fetcher.UrlFetchError) as error:
        fetcher.fetch_video_from_url(url + "/page", quality="1080", max_bytes=4, allow_private_for_tests=True)
    assert error.value.status_code == 413 and not list(folder.iterdir())
    video = fetcher.fetch_video_from_url(url + "/page", quality="1080", allow_private_for_tests=True)
    assert (video.title, video.source_type, video.content_type) == ("舞台", "yt-dlp-video", "video/mp4")
    assert video.file_path.name == "video.mp4" and video.temp_dir.name.startswith("bpm_video_")
    server.cleanup_stale_temp_dirs(folder)
    assert not video.temp_dir.exists()


def test_video_api(api, url, monkeypatch):
    assert server.VIDEO_CACHE is not server.CACHE and server.VIDEO_CACHE.max_entries == 2
    monkeypatch.setattr(server, "VIDEO_CACHE", server.AudioCache(max_entries=2))
    monkeypatch.setattr(server, "fetch_video_from_url", lambda source, quality:
                        fetcher.fetch_video_from_url(source, quality=quality, allow_private_for_tests=True))
    source = url + "/song.mp4"
    assert api("/api/fetch-video", json.dumps(dict(url=source, quality="360")))[0] == 400
    status, result, _ = api("/api/fetch-video", json.dumps(dict(url=source)))
    assert status == 200 and result["quality"] == "1080" and result["size_bytes"] == len(AUDIO)
    path = result["video_url"]
    assert path.startswith("/api/video/")
    status, data, headers = api(path, headers={"Range": "bytes=3-12"})
    assert status == 206 and data == AUDIO[3:13] and headers["Content-Type"] == "video/mp4"
    assert headers["Content-Range"] == f"bytes 3-12/{len(AUDIO)}"
    assert api(path, headers={"Range": "bytes=99999999-"})[0] == 416
    server.VIDEO_CACHE.clear()
    assert api(path)[0] == 404
    upload = api("/api/analyze-upload", AUDIO, {"Content-Type": "video/mp4"})[1]
    assert upload["has_video"] and upload["bookmarks"] == []


def test_bookmark_api(api, url, monkeypatch):
    monkeypatch.setattr(server, "fetch_audio_from_url",
                        lambda source: fetcher.fetch_audio_from_url(source, allow_private_for_tests=True))
    body = json.dumps({"url": url + "/song.wav"})
    result = api("/api/analyze-url", body)[1]
    assert result["bookmarks"] == [] and not result["has_video"]
    path = f"/api/library/{result['record_id']}/bookmarks"
    fields = dict(label="副歌", start_time=2.12, end_time=9.87, start_bar=2, end_bar=5, note="右手先起拍")
    assert api("/api/library/999/bookmarks")[0] == 404
    assert api("/api/library/999/bookmarks", json.dumps(fields))[0] == 404
    for invalid in (dict(label=" "), dict(start_time=-1), dict(end_time=2.12), dict(start_time=True),
                    dict(end_time=float("inf")), dict(note=1), dict(start_bar=1.5), dict(bad=1)):
        assert api(path, json.dumps(fields | invalid))[0] == 400
    status, saved, _ = api(path, json.dumps(fields))
    bookmark = saved["bookmark"]
    assert status == 201 and saved["bookmarks"] == [bookmark] and fields.items() <= bookmark.items()
    assert api("/api/analyze-url", body)[1]["bookmarks"] == [bookmark]
    item = f"/api/bookmarks/{bookmark['id']}"
    assert api(item, '{"end_time":1}', method="PATCH")[0] == 400
    status, updated, _ = api(item, '{"note":"new"}', method="PATCH")
    assert status == 200 and updated["bookmark"]["note"] == "new"
    assert api(path)[1]["bookmarks"] == [updated["bookmark"]]
    assert api(item, method="DELETE")[:2] == (200, {"deleted": 1})
    assert api(item, method="DELETE")[0] == api(item, '{"note":"x"}', method="PATCH")[0] == 404


def test_bookmark_cli_and_cascade(folder, capsys):
    schema = cli_json(capsys, "schema")["commands"]
    assert {"bookmark add", "bookmark list", "bookmark delete"} <= schema.keys()
    assert schema["analyze"]["arguments"]["--max-seconds"]["default"] is None
    db = folder / "library.db"
    store = LibraryStore(db)
    track = store.upsert_from_analysis({"bpm": 120}, title="live")["id"]
    args = ("--db", db, "bookmark")
    bookmark = cli_json(capsys, *args, "add", track, "--label", "副歌", "--start", 8, "--end", 16,
                        "--start-bar", 5, "--end-bar", 8, "--note", "右手先起拍")["bookmark"]
    first = store.add_bookmark(track, label="前奏", start_time=0, end_time=8)
    assert cli_json(capsys, *args, "list", track)["bookmarks"] == [first, bookmark]
    assert cli_json(capsys, *args, "delete", bookmark["id"])["deleted"] == 1
    cli_json(capsys, *args, "delete", bookmark["id"], code=5)
    store.delete_tracks([track])
    assert store.list_bookmarks(track) == []
    with pytest.raises(KeyError):
        store.add_bookmark(track, label="前奏", start_time=0, end_time=8)
