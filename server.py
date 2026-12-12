"""TempoPulse loopback HTTP server."""

import argparse
import atexit
from collections import OrderedDict
from dataclasses import asdict
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
import re
import secrets
import shutil
import tempfile
import threading
from urllib.parse import unquote, urlsplit
import webbrowser

from bpm_engine import analyze_audio_file, AudioAnalysisError, check_beat_this, check_ffmpeg
from url_fetcher import (FetchedAudio, fetch_audio_from_url, find_yt_dlp,
                         MAX_BYTES, ROOT, UrlFetchError)

STATIC = ROOT / "static"
MAX_CACHE = 2


def cleanup_stale_temp_dirs(root=ROOT):
    for prefix in ("bpm_url_", "bpm_upload_"):
        for entry in root.glob(prefix + "*"):
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)


class AudioCache:
    def __init__(self, max_entries=MAX_CACHE):
        self.max_entries = max(1, int(max_entries))
        self.entries = OrderedDict()
        self.lock = threading.Lock()

    def add(self, audio):
        token = secrets.token_urlsafe(16)
        with self.lock:
            self.entries[token] = audio
            while len(self.entries) > self.max_entries:
                _, old = self.entries.popitem(last=False)
                shutil.rmtree(old.temp_dir, ignore_errors=True)
        return token

    def open(self, token):
        with self.lock:
            audio = self.entries.get(token)
            if not audio:
                raise UrlFetchError("音频已过期，请重新检测。", 404)
            self.entries.move_to_end(token)
            # Open before unlocking so an eviction cannot interrupt this response.
            return audio.file_path.open("rb"), audio.content_type

    def clear(self):
        with self.lock:
            for audio in self.entries.values():
                shutil.rmtree(audio.temp_dir, ignore_errors=True)
            self.entries.clear()


CACHE = AudioCache()
atexit.register(CACHE.clear)


class Handler(BaseHTTPRequestHandler):
    def log_request(self, code="-", size="-"):
        # Avoid logging submitted URLs or playback tokens.
        self.log_message("%s %s", self.command, code)

    def _headers(self, status, mime, length, **headers):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(length))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; object-src 'none'; frame-ancestors 'none'")
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()

    def _json(self, data, status=200, **headers):
        payload = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
        self._headers(status, "application/json; charset=utf-8", len(payload), **headers)
        self.wfile.write(payload)

    def _serve(self):
        try:
            host = self.headers.get("Host", "")
            origin = self.headers.get("Origin")
            if (not re.fullmatch(r"(127\.0\.0\.1|localhost)(:\d+)?", host)
                    or (origin and origin != "http://" + host)):
                raise UrlFetchError("仅允许本地页面访问。", 403)
            path = unquote(urlsplit(self.path).path)
            if self.command == "GET":
                self._get(path)
            else:
                self._post(path)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except UrlFetchError as exc:
            self._json({"error": str(exc)}, exc.status_code)
        except AudioAnalysisError as exc:
            self._json({"error": str(exc)}, 422)
        except (ValueError, UnicodeError):
            self._json({"error": "请求格式错误，请检查输入。"}, 400)
        except Exception:
            self._json({"error": "处理失败，请稍后重试。"}, 500)

    do_GET = do_POST = _serve

    def _get(self, path):
        if path == "/api/health":
            return self._json({"ok": True, "ffmpeg": check_ffmpeg(),
                               "yt_dlp": find_yt_dlp() is not None, "beat_this": check_beat_this()})
        if path.startswith("/api/audio/"):
            return self._audio(path.removeprefix("/api/audio/"))
        if path == "/" or path.startswith("/static/"):
            name = "index.html" if path == "/" else path.removeprefix("/static/")
            file = (STATIC / name).resolve()
            if file.is_relative_to(STATIC) and file.is_file():
                content = file.read_bytes()
                self._headers(200, mimetypes.guess_type(file.name)[0] or "application/octet-stream",
                              len(content))
                return self.wfile.write(content)
        raise UrlFetchError("未找到资源。", 404)

    def _audio(self, token):
        stream, mime = CACHE.open(token)
        with stream:
            size = stream.seek(0, 2)
            start, end = 0, size - 1
            headers = {"Accept-Ranges": "bytes"}
            requested = self.headers.get("Range")
            if requested is not None:
                match = re.fullmatch(r"bytes=(\d{0,20})-(\d{0,20})", requested.strip())
                if match and match[1]:
                    start = int(match[1])
                    if match[2]:
                        end = min(end, int(match[2]))
                elif match and match[2]:
                    start = max(0, size - int(match[2]))
                else:
                    start = size
                if start > end:
                    headers["Content-Range"] = f"bytes */{size}"
                    return self._json({"error": "请求的音频范围无效。"}, 416, **headers)
                headers["Content-Range"] = f"bytes {start}-{end}/{size}"
            remaining = end - start + 1
            self._headers(206 if requested is not None else 200, mime, remaining, **headers)
            stream.seek(start)
            while remaining:
                chunk = stream.read(min(65536, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def _body(self, limit):
        if "Content-Length" not in self.headers:
            raise UrlFetchError("缺少请求长度。", 411)
        size = int(self.headers["Content-Length"])
        if size > limit:
            raise UrlFetchError("请求过大，单文件上限为 50 MB。", 413)
        if size <= 0:
            raise UrlFetchError("请提供网址或音频文件。")
        body = self.rfile.read(size)
        if len(body) != size:
            raise UrlFetchError("请求内容不完整。")
        return body

    def _upload(self):
        mime = self.headers.get_content_type()
        name = unquote(self.headers.get("X-Filename", ""))
        multipart = mime == "multipart/form-data"
        body = self._body(MAX_BYTES + (65536 if multipart else 0))
        if multipart:
            header = "Content-Type: " + self.headers["Content-Type"] + "\r\n\r\n"
            message = BytesParser(policy=policy.default).parsebytes(header.encode() + body)
            part = next((item for item in message.iter_parts()
                         if item.get_param("name", header="content-disposition") == "file"), None)
            if part is None:
                raise UrlFetchError("请在 file 字段中上传音频。")
            name = part.get_filename() or ""
            mime = part.get_content_type()
            body = part.get_payload(decode=True)
        if not body:
            raise UrlFetchError("音频文件为空。")
        if len(body) > MAX_BYTES:
            raise UrlFetchError("单文件上限为 50 MB。", 413)
        title = name.replace("\\", "/").split("/")[-1].strip() or "本地音频"
        if not mime.startswith(("audio/", "video/")):
            mime = mimetypes.guess_type(title)[0] or "application/octet-stream"
        directory = Path(tempfile.mkdtemp(prefix="bpm_upload_", dir=ROOT))
        path = directory / "track"
        try:
            path.write_bytes(body)
            return FetchedAudio(path, title, "", "upload", mime, directory)
        except BaseException:
            shutil.rmtree(directory, ignore_errors=True)
            raise

    def _post(self, path):
        if path == "/api/analyze-url":
            data = json.loads(self._body(16384))
            if not isinstance(data, dict):
                raise UrlFetchError("请输入有效的网址。")
            audio = fetch_audio_from_url(data.get("url"))
        elif path == "/api/analyze-upload":
            audio = self._upload()
        else:
            raise UrlFetchError("未找到接口。", 404)
        try:
            result = asdict(analyze_audio_file(audio.file_path))
            token = CACHE.add(audio)
        except BaseException:
            shutil.rmtree(audio.temp_dir, ignore_errors=True)
            raise
        result.update(title=audio.title, source_type=audio.source_type,
                      source_url=audio.source_url, audio_url="/api/audio/" + token)
        self._json(result)


def main():
    parser = argparse.ArgumentParser(description="TempoPulse 本地 BPM 测速台")
    parser.add_argument("--host", default="127.0.0.1", choices=["127.0.0.1"])
    parser.add_argument("--port", default=8765, type=int)
    parser.add_argument("--open", action="store_true")
    args = parser.parse_args()
    cleanup_stale_temp_dirs()
    with ThreadingHTTPServer((args.host, args.port), Handler) as server:
        url = f"http://{args.host}:{server.server_port}/"
        print(f"TempoPulse  {url}", flush=True)
        if args.open:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
