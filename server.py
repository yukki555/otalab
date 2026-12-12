"""TempoPulse loopback HTTP server."""

import argparse
import atexit
from collections import OrderedDict
from dataclasses import asdict
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import mimetypes
from pathlib import Path
import re
import secrets
import shutil
import tempfile
import threading
from urllib.parse import parse_qs, unquote, urlsplit
import webbrowser

import url_fetcher
from bpm_engine import analyze_audio_file, AudioAnalysisError, check_beat_this, check_ffmpeg
from library import LibraryStore, canonicalize_url
from markers import export_markers_csv, export_markers_edl
from url_fetcher import (FetchedAudio, fetch_audio_from_url, fetch_video_from_url, find_yt_dlp, resolve_playlist_urls,
                         MAX_BYTES, ROOT, UrlFetchError)

STATIC = ROOT / "static"
MAX_CACHE = 2


def cleanup_stale_temp_dirs(root=ROOT):
    for prefix in ("bpm_url_", "bpm_upload_", "bpm_video_"):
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
VIDEO_CACHE = AudioCache(max_entries=2)
LIBRARY = LibraryStore()
atexit.register(CACHE.clear)
atexit.register(VIDEO_CACHE.clear)


def _analyze_and_save(audio, title=""):
    result = asdict(analyze_audio_file(audio.file_path))
    saved = LIBRARY.upsert_from_analysis(result, title=title or audio.title, source_url=audio.source_url,
                                         source_type=audio.source_type, meta_artist=audio.meta_artist)
    return result, saved


class ImportJobManager:
    def __init__(self):
        self.jobs = {}
        self.lock = threading.Lock()

    def start(self, items, skip_existing):
        job_id = secrets.token_urlsafe(16)
        response = dict(job_id=job_id, status="running", total=len(items))
        job = dict(response, done=0, succeeded=0, skipped=0, failed=0, current_title="", results=[])
        with self.lock:
            if len(self.jobs) >= 8:
                oldest = next((k for k, v in self.jobs.items() if v["status"] == "done"), None)
                if oldest is None:
                    raise UrlFetchError("导入任务繁忙，请稍后重试。", 429)
                del self.jobs[oldest]
            self.jobs[job_id] = job
        threading.Thread(target=self._run, args=(job, items, skip_existing), daemon=True).start()
        return response

    def get(self, job_id):
        with self.lock:
            job = self.jobs.get(job_id)
            if not job:
                raise UrlFetchError("未找到导入任务。", 404)
            return dict(job, results=job["results"].copy())

    def _run(self, job, items, skip_existing):
        for item in items:
            url = item["url"]
            title = item.get("title") or url
            with self.lock:
                job["current_title"] = title
            try:
                saved = LIBRARY.find_by_canonical_url(canonicalize_url(url)) if skip_existing else None
                status = "skipped" if saved else "succeeded"
                if not saved:
                    audio = fetch_audio_from_url(url)
                    try:
                        _, saved = _analyze_and_save(audio, item.get("title"))
                    finally:
                        shutil.rmtree(audio.temp_dir)
                result = dict(url=url, title=saved["title"], status=status, record_id=saved["id"],
                              bpm=saved["bpm"], musical_key=saved["musical_key"], camelot=saved["camelot"])
            except Exception as exc:
                message = str(exc) if isinstance(exc, (UrlFetchError, AudioAnalysisError)) else "导入失败。"
                result = dict(url=url, title=title, status="failed", error=message)
            with self.lock:
                job["results"].append(result)
                job[result["status"]] += 1
                job["done"] += 1
                if job["done"] == job["total"]:
                    job.update(status="done", current_title="")


JOBS = ImportJobManager()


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
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' data: https://*.hdslb.com; media-src 'self' https: http:; "
                         "frame-src https://player.bilibili.com https://www.youtube-nocookie.com "
                         "https://www.youtube.com; object-src 'none'; frame-ancestors 'none'")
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
            request = urlsplit(self.path)
            path = unquote(request.path)
            if path.startswith(("/api/library", "/api/aliases", "/api/bookmarks/")):
                self._library(path, parse_qs(request.query))
            elif self.command == "GET":
                self._get(path)
            elif self.command == "POST":
                self._post(path)
            else:
                raise UrlFetchError("未找到接口。", 404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except UrlFetchError as exc:
            self._json({"error": str(exc)}, exc.status_code)
        except AudioAnalysisError as exc:
            self._json({"error": str(exc)}, 422)
        except (ValueError, OverflowError):
            self._json({"error": "请求格式错误，请检查输入。"}, 400)
        except Exception:
            self._json({"error": "处理失败，请稍后重试。"}, 500)

    do_GET = do_POST = do_PATCH = do_DELETE = _serve

    def _library_body(self, *allowed):
        data = json.loads(self._body(1024 * 1024))
        if not isinstance(data, dict) or data.keys() - set(allowed) or None in data.values():
            raise UrlFetchError("曲库请求格式错误。")
        return data

    def _library(self, path, query):
        method = self.command
        if method == "GET" and path == "/api/library":
            filters = {key: query[key][-1] for key in ("artist", "tag", "q", "sort") if key in query}
            for key in ("bpm_min", "bpm_max"):
                if key in query:
                    value = float(query[key][-1])
                    if not math.isfinite(value):
                        raise ValueError
                    filters[key] = value
            return self._json({"items": LIBRARY.list_tracks(**filters), "facets": LIBRARY.list_facets(),
                               "aliases": LIBRARY.list_aliases()})
        if method == "GET" and path == "/api/library/export":
            fmt = query.get("format", ["csv"])[-1]
            if fmt not in ("csv", "json"):
                raise UrlFetchError("请选择 CSV 或 JSON 格式。")
            payload = (LIBRARY.export_csv() if fmt == "csv" else LIBRARY.export_json()).encode()
            mime = "text/csv" if fmt == "csv" else "application/json"
            self._headers(200, mime + "; charset=utf-8", len(payload),
                          **{"Content-Disposition": f'attachment; filename="tempopulse-library.{fmt}"'})
            return self.wfile.write(payload)
        fields = ("label", "start_time", "end_time", "start_bar", "end_bar", "note")
        sections = re.fullmatch(r"/api/library/([0-9]+)/bookmarks", path)
        if sections and method in ("GET", "POST"):
            track_id = int(sections[1])
            if method == "GET":
                bookmarks = LIBRARY.list_bookmarks(track_id)
                if not bookmarks and LIBRARY.get_track_markers_data(track_id) is None:
                    raise UrlFetchError("曲目不存在。", 404)
                return self._json({"bookmarks": bookmarks})
            data = self._library_body(*fields)
            if not {"label", "start_time", "end_time"} <= data.keys():
                raise ValueError
            try:
                bookmark = LIBRARY.add_bookmark(track_id, **data)
            except KeyError:
                raise UrlFetchError("曲目不存在。", 404)
            return self._json({"bookmark": bookmark, "bookmarks": LIBRARY.list_bookmarks(track_id)}, 201)
        section = re.fullmatch(r"/api/bookmarks/([0-9]+)", path)
        if section and method in ("PATCH", "DELETE"):
            bookmark_id = int(section[1])
            if method == "DELETE":
                if LIBRARY.delete_bookmark(bookmark_id):
                    return self._json({"deleted": 1})
            else:
                data = self._library_body(*fields)
                if not data:
                    raise ValueError
                bookmark = LIBRARY.update_bookmark(bookmark_id, **data)
                if bookmark:
                    return self._json({"bookmark": bookmark})
            raise UrlFetchError("书签不存在。", 404)
        markers = re.fullmatch(r"/api/library/([0-9]+)/markers", path)
        if markers and method == "GET":
            track_id = int(markers[1])
            data = LIBRARY.get_track_markers_data(track_id)
            if data is None:
                raise UrlFetchError("曲目不存在。", 404)
            fmt = query.get("format", ["csv"])[-1]
            fps = float(query.get("fps", ["30"])[-1])
            only = query.get("downbeats_only", ["0"])[-1].lower()
            if (fmt not in ("csv", "edl") or not math.isfinite(fps) or round(fps) < 1
                    or only not in ("0", "1", "true", "false")):
                raise UrlFetchError("请检查标记格式、帧率和首拍选项。")
            export = export_markers_csv if fmt == "csv" else export_markers_edl
            payload = export(**data, fps=fps, downbeats_only=only in ("1", "true")).encode()
            mime = "text/csv" if fmt == "csv" else "text/plain"
            self._headers(200, mime + "; charset=utf-8", len(payload),
                          **{"Content-Disposition": f'attachment; filename="markers-{track_id}.{fmt}"'})
            return self.wfile.write(payload)
        record = re.fullmatch(r"/api/library/([0-9]+)", path)
        if record and method in ("PATCH", "DELETE"):
            track_id = int(record[1])
            if method == "DELETE":
                deleted = LIBRARY.delete_tracks([track_id])
                if not deleted:
                    raise UrlFetchError("曲目不存在。", 404)
                return self._json({"deleted": deleted, "facets": LIBRARY.list_facets()})
            fields = self._library_body("bpm", "artist", "tags", "title")
            try:
                item = LIBRARY.update_track(track_id, **fields)
            except KeyError:
                raise UrlFetchError("曲目不存在。", 404)
            return self._json({"item": item, "facets": LIBRARY.list_facets()})
        if method == "POST" and path == "/api/library/batch":
            data = self._library_body("ids", "action", "artist", "add_tags", "remove_tags")
            ids, action = data.pop("ids", None), data.pop("action", None)
            if action == "delete":
                affected = LIBRARY.delete_tracks(ids)
            elif action == "update":
                affected = LIBRARY.batch_update(ids, **data)
            else:
                raise UrlFetchError("未知批量操作。")
            return self._json({"affected": affected, "facets": LIBRARY.list_facets()})
        if path == "/api/aliases" and method in ("GET", "POST"):
            if method == "POST":
                data = self._library_body("alias", "canonical_artist")
                LIBRARY.upsert_alias(data.get("alias"), data.get("canonical_artist"))
            return self._json({"aliases": LIBRARY.list_aliases()})
        if method == "DELETE" and path.startswith("/api/aliases/"):
            LIBRARY.delete_alias(path.removeprefix("/api/aliases/"))
            return self._json({"aliases": LIBRARY.list_aliases()})
        if method == "POST" and path == "/api/aliases/reapply":
            return self._json({"updated": LIBRARY.reapply_rules()})
        raise UrlFetchError("未找到接口。", 404)

    def _get(self, path):
        if path == "/api/search/bilibili":
            params = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
            result = url_fetcher.search_bilibili(
                params.get("q", [""])[0], order=params.get("order", ["totalrank"])[0],
                duration=int(params.get("duration", ["0"])[0]), page=int(params.get("page", ["1"])[0]),
                page_size=int(params.get("page_size", ["12"])[0]))
            LIBRARY.enrich_search_results(result["items"])
            return self._json(result)
        if path.startswith("/api/jobs/"):
            return self._json(JOBS.get(path.removeprefix("/api/jobs/")))
        if path == "/api/health":
            return self._json({"ok": True, "ffmpeg": check_ffmpeg(),
                               "yt_dlp": find_yt_dlp() is not None, "beat_this": check_beat_this()})
        if path.startswith("/api/audio/"):
            return self._media(CACHE, path.removeprefix("/api/audio/"))
        if path.startswith("/api/video/"):
            return self._media(VIDEO_CACHE, path.removeprefix("/api/video/"))
        if path == "/" or path.startswith("/static/"):
            name = "index.html" if path == "/" else path.removeprefix("/static/")
            file = (STATIC / name).resolve()
            if file.is_relative_to(STATIC) and file.is_file():
                content = file.read_bytes()
                self._headers(200, mimetypes.guess_type(file.name)[0] or "application/octet-stream",
                              len(content))
                return self.wfile.write(content)
        raise UrlFetchError("未找到资源。", 404)

    def _media(self, cache, token):
        stream, mime = cache.open(token)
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
        if path == "/api/fetch-video":
            data = self._library_body("url", "quality")
            quality = data.get("quality", "480")
            video = fetch_video_from_url(data.get("url"), quality=quality)
            try:
                size = video.file_path.stat().st_size
                token = VIDEO_CACHE.add(video)
            except BaseException:
                shutil.rmtree(video.temp_dir, ignore_errors=True)
                raise
            return self._json({"video_url": "/api/video/" + token, "quality": quality,
                               "title": video.title, "size_bytes": size})
        if path == "/api/playlist/resolve":
            data = self._library_body("url", "limit")
            limit = data.get("limit", 30)
            if type(limit) is not int:
                raise ValueError
            playlist = resolve_playlist_urls(data.get("url"), max_items=max(1, min(limit, 50)))
            for item in playlist["items"]:
                canonical = canonicalize_url(item["url"])
                saved = LIBRARY.find_by_canonical_url(canonical)
                item.update(canonical_url=canonical, already_in_library=bool(saved),
                            record_id=saved["id"] if saved else None, bpm=saved["bpm"] if saved else None)
            return self._json(playlist)
        if path == "/api/playlist/import":
            data = self._library_body("items", "skip_existing")
            items, skip = data.get("items"), data.get("skip_existing", True)
            if not isinstance(items, list) or not 1 <= len(items) <= 50 or type(skip) is not bool:
                raise UrlFetchError("请选择 1 至 50 首曲目。")
            for item in items:
                if (not isinstance(item, dict) or not isinstance(item.get("url"), str)
                        or not canonicalize_url(item["url"]) or not isinstance(item.get("title", ""), str)):
                    raise ValueError
            return self._json(JOBS.start(items, skip), 202)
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
            result, saved = _analyze_and_save(audio)
            token = CACHE.add(audio)
        except BaseException:
            shutil.rmtree(audio.temp_dir, ignore_errors=True)
            raise
        result.update(title=audio.title, source_type=audio.source_type,
                      source_url=audio.source_url, audio_url="/api/audio/" + token,
                      record_id=saved["id"], canonical_url=saved["canonical_url"],
                      artist=saved["artist"], tags=saved["tags"],
                      bookmarks=LIBRARY.list_bookmarks(saved["id"]), has_video=audio.content_type.startswith("video/"))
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
