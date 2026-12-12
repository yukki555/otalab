"""Download a single public media resource into a disposable project directory."""

from contextlib import contextmanager
from dataclasses import dataclass
import html
from http.client import HTTPException
import ipaddress
import json
import math
import mimetypes
import os
from pathlib import Path
import re
import select
import shutil
import socket
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlencode, urlsplit, urlunsplit
from urllib import request

ROOT = Path(__file__).resolve().parent
MAX_BYTES = 50 * 1024 * 1024
MAX_VIDEO_BYTES = 350 * 1024 * 1024
VIDEO_QUALITIES = {"480": 480, "720": 720, "1080": 1080}
FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")
EXTENSIONS = {".mp3", ".wav", ".flac", ".m4a", ".ogg", ".opus", ".aac", ".mp4", ".webm"}
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


@dataclass
class FetchedAudio:
    file_path: Path
    title: str
    source_url: str
    source_type: str
    content_type: str
    temp_dir: Path
    meta_artist: str = ""


class UrlFetchError(Exception):
    def __init__(self, message, status_code=400):
        super().__init__(message)
        self.status_code = status_code


class DownloadError(UrlFetchError):
    """Bilibili search validation or upstream request failure."""


def _is_ip_literal(host):
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


def _resolve(host, port, allow_private):
    try:
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise UrlFetchError("无法解析网址，请检查域名。") from exc
    if not addresses:
        raise UrlFetchError("无法解析网址，请检查域名。")
    is_literal = _is_ip_literal(host)
    for *_, addr in addresses:
        ip = ipaddress.ip_address(addr[0])
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        is_proxy_fake_ip = (not is_literal) and (ip in FAKE_IP_NET)
        if not allow_private and not is_proxy_fake_ip and (
                not ip.is_global or ip.is_multicast or ip.is_reserved
                or ip.is_loopback or ip.is_link_local or ip.is_unspecified):
            raise UrlFetchError("仅支持公网网址，不能访问本机或内网地址。")
    return [addr[0] for *_, addr in addresses]


def validate_public_url(url: str, *, allow_private_for_tests: bool = False) -> str:
    message = "请输入有效的 HTTP 或 HTTPS 网址。"
    if not isinstance(url, str):
        raise UrlFetchError(message)
    url = url.strip()
    if not url or any(ord(c) < 33 or c in "\\\x7f" for c in url):
        raise UrlFetchError(message)
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if (parts.scheme not in ("http", "https") or not host or parts.username is not None
                or "%" in host or parts.port == 0 or parts.netloc.endswith(":")):
            raise UrlFetchError(message)
        host = host.encode("idna").decode()
        port = parts.port or (443 if parts.scheme == "https" else 80)
        authority = f"[{host}]" if ":" in host else host
        if parts.port:
            authority += f":{port}"
        path = quote(parts.path, safe="/%:@!$&'()*+,;=-._~")
        query = quote(parts.query, safe="/?%:@!$&'()*+,;=-._~")
    except (ValueError, UnicodeError) as exc:
        raise UrlFetchError(message) from exc
    _resolve(host, port, allow_private_for_tests)
    return urlunsplit((parts.scheme, authority, path, query, parts.fragment))


def _connect(address, timeout, source_address=None, *, allow_private=False):
    # Connect to a checked numeric address, even if DNS changed after validation.
    host, port = address
    last_error = OSError("无法连接目标地址。")
    for ip in _resolve(host, port, allow_private):
        try:
            return socket.create_connection((ip, port), timeout, source_address)
        except OSError as exc:
            last_error = exc
    raise last_error


class _Redirect(request.HTTPRedirectHandler):
    max_redirections = 5

    def __init__(self, allow_private):
        self.allow_private = allow_private

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if sum(getattr(req, "redirect_dict", {}).values()) >= self.max_redirections:
            raise UrlFetchError("链接重定向次数过多。", 422)
        target = validate_public_url(newurl, allow_private_for_tests=self.allow_private)
        return super().redirect_request(req, fp, code, msg, headers, target)


def _ca_bundle():
    try:
        import certifi
        return certifi.where()
    except ImportError:
        return "/etc/ssl/cert.pem" if Path("/etc/ssl/cert.pem").is_file() else None


class _PublicHTTP(request.HTTPHandler, request.HTTPSHandler):
    def __init__(self, allow_private):
        ca = _ca_bundle()
        ctx = ssl.create_default_context(cafile=ca) if ca else ssl.create_default_context()
        request.HTTPSHandler.__init__(self, context=ctx)
        self.allow_private = allow_private

    def do_open(self, connection, req, **kwargs):
        def checked_connection(*args, **options):
            conn = connection(*args, **options)
            conn._create_connection = lambda *a: _connect(*a, allow_private=self.allow_private)
            return conn
        return super().do_open(checked_connection, req, **kwargs)


_BILI_SPI_CACHE = {}
_BILI_SPI_LOCK = threading.Lock()
_BILI_SEARCH_CACHE = {}
_BILI_SEARCH_LOCK = threading.Lock()


def _bili_json(opener, path, referer, cookie=None):
    req = request.Request("https://api.bilibili.com" + path,
                          headers={"User-Agent": USER_AGENT, "Referer": referer})
    if cookie:
        req.add_unredirected_header("Cookie", cookie)
    try:
        with opener.open(req, timeout=10) as response:
            payload = json.load(response)
    except HTTPError as exc:
        exc.close()
        if exc.code == 412:
            return {"code": -412}
        raise DownloadError("B 站请求失败，请稍后重试。", 502) from exc
    except (OSError, HTTPException, ValueError, UrlFetchError) as exc:
        raise DownloadError("无法获取 B 站搜索结果，请检查网络或稍后重试。", 502) from exc
    if not isinstance(payload, dict):
        raise DownloadError("B 站返回的数据格式异常，请稍后重试。", 502)
    return payload


def _bili_cookie(opener):
    with _BILI_SPI_LOCK:
        if time.monotonic() >= _BILI_SPI_CACHE.get("expires", 0):
            spi = _bili_json(opener, "/x/frontend/finger/spi", "https://www.bilibili.com/")
            if spi.get("code") in (-352, -412):
                return None
            data = spi.get("data")
            if spi.get("code") != 0 or not isinstance(data, dict) or not all(
                    isinstance(data.get(k), str) and re.fullmatch(r"[^;\s]+", data[k]) for k in ("b_3", "b_4")):
                raise DownloadError("无法获取 B 站访客凭证，请稍后重试。", 502)
            _BILI_SPI_CACHE.update(b_3=data["b_3"], b_4=data["b_4"], expires=time.monotonic() + 6 * 3600)
        return "buvid3={b_3}; buvid4={b_4}".format(**_BILI_SPI_CACHE)


def _bili_number(value):
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def _bili_duration(value):
    match = re.fullmatch(r"(?:(\d{1,4}):)?(\d{1,4}):([0-5]?\d)", str(value).strip())
    if not match:
        return "", 0
    hours, minutes, seconds = map(int, match.groups("0"))
    total = hours * 3600 + minutes * 60 + seconds
    hours, rest = divmod(total, 3600)
    text = f"{rest // 60:02d}:{rest % 60:02d}"
    return (f"{hours}:{text}" if hours else text), total


def _bili_picture(value):
    if not isinstance(value, str) or "\\" in value:
        return ""
    url = "https:" + value if value.startswith("//") else value
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if (parts.scheme == "https" and parts.username is None
                and (host == "hdslb.com" or host.endswith(".hdslb.com"))):
            return url
    except ValueError:
        pass
    return ""


def _bili_items(results):
    items = []
    for row in results:
        if not isinstance(row, dict):
            continue
        bvid = row.get("bvid")
        if not isinstance(bvid, str) or not re.fullmatch(r"BV[0-9A-Za-z]+", bvid):
            continue
        title = html.unescape(re.sub(r"<[^>]*>", "", str(row.get("title") or "")))
        duration_text, duration_seconds = _bili_duration(row.get("duration"))
        items.append(dict(bvid=bvid, url=f"https://www.bilibili.com/video/{bvid}/",
                          title=" ".join(title.split()), author=html.unescape(str(row.get("author") or "")).strip(),
                          pic=_bili_picture(row.get("pic")), duration_text=duration_text,
                          duration_seconds=duration_seconds, play=_bili_number(row.get("play")),
                          pubdate=_bili_number(row.get("pubdate"))))
    return items


def search_bilibili(query: str, *, order: str = "totalrank", duration: int = 0,
                    page: int = 1, page_size: int = 12) -> dict:
    query = query.strip() if isinstance(query, str) else ""
    if not query or len(query) > 120:
        raise DownloadError("请输入有效的搜索关键词。")
    if order not in ("totalrank", "click", "pubdate"):
        raise DownloadError("请选择有效的排序方式。")
    if type(duration) is not int or duration not in (0, 1):
        raise DownloadError("请选择有效的视频时长。")
    if type(page) is not int or not 1 <= page <= 50:
        raise DownloadError("页码应为 1 至 50 的整数。")
    if type(page_size) is not int or not 1 <= page_size <= 20:
        raise DownloadError("每页数量应为 1 至 20 的整数。")

    key = (query, order, duration, page, page_size)
    with _BILI_SEARCH_LOCK:
        cached = _BILI_SEARCH_CACHE.get(key)
        if cached and time.monotonic() < cached[0]:
            result = cached[1]
            return dict(result, items=[item.copy() for item in result["items"]])

    opener = request.build_opener(request.ProxyHandler({}), _Redirect(False), _PublicHTTP(False))
    params = urlencode(dict(search_type="video", keyword=query, order=order, duration=duration,
                            page=page, page_size=page_size))
    for attempt in range(2):
        cookie = _bili_cookie(opener)
        if cookie:
            response = _bili_json(opener, "/x/web-interface/search/type?" + params,
                                  "https://search.bilibili.com/", cookie)
            if response.get("code") not in (-352, -412):
                break
        with _BILI_SPI_LOCK:
            _BILI_SPI_CACHE.clear()
        if attempt:
            raise DownloadError("B 站暂时限制了搜索请求，请稍后重试。", 502)

    data = response.get("data")
    if response.get("code") != 0 or not isinstance(data, dict):
        raise DownloadError("B 站搜索失败，请稍后重试。", 502)
    rows = data.get("result") or []
    if not isinstance(rows, list):
        raise DownloadError("B 站返回的数据格式异常，请稍后重试。", 502)
    total = _bili_number(data.get("numResults", len(rows)))
    pages = _bili_number(data.get("numPages", (total + page_size - 1) // page_size))
    result = dict(query=query, order=order, duration=duration, page=page, page_size=page_size,
                  num_results=total, num_pages=pages, has_more=page < min(pages, 50), items=_bili_items(rows))
    with _BILI_SEARCH_LOCK:
        if key not in _BILI_SEARCH_CACHE and len(_BILI_SEARCH_CACHE) >= 64:
            oldest = min(_BILI_SEARCH_CACHE, key=lambda k: _BILI_SEARCH_CACHE[k][0])
            del _BILI_SEARCH_CACHE[oldest]
        _BILI_SEARCH_CACHE[key] = (time.monotonic() + 60, result)
    return dict(result, items=[item.copy() for item in result["items"]])


class _MediaProxy(socketserver.StreamRequestHandler):
    """Check yt-dlp's secondary media hosts too, including HTTPS via SOCKS5."""
    rbufsize = 0
    timeout = 45

    def handle(self):
        def read(n):
            data = bytearray(n)
            view = memoryview(data)
            while view:
                count = self.connection.recv_into(view)
                if not count:
                    raise EOFError
                view = view[count:]
            return bytes(data)

        try:
            if read(1) != b"\x05" or 0 not in read(read(1)[0]):
                return
            self.connection.sendall(b"\x05\x00")
            if read(3) != b"\x05\x01\x00":
                return
            kind = read(1)[0]
            if kind == 3:
                host = read(read(1)[0]).decode("ascii")
            elif kind in (1, 4):
                host = str(ipaddress.ip_address(read(4 if kind == 1 else 16)))
            else:
                return
            port = int.from_bytes(read(2), "big")
            with _connect((host, port), 15, allow_private=self.server.allow_private) as upstream:
                self.connection.sendall(b"\x05\x00\x00\x01" + bytes(6))
                while True:
                    ready, _, _ = select.select([self.connection, upstream], [], [], 45)
                    if not ready:
                        return
                    for source in ready:
                        data = source.recv(65536)
                        if not data:
                            return
                        (upstream if source is self.connection else self.connection).sendall(data)
        except (EOFError, OSError, ValueError, UrlFetchError):
            return


@contextmanager
def _media_proxy(allow_private):
    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), _MediaProxy) as proxy:
        proxy.allow_private = allow_private
        proxy.daemon_threads = True
        threading.Thread(target=proxy.serve_forever, args=(.05,), daemon=True).start()
        try:
            yield f"socks5h://127.0.0.1:{proxy.server_address[1]}"
        finally:
            proxy.shutdown()


def find_yt_dlp() -> str | None:
    local = Path(sys.executable).parent / "yt-dlp"
    return str(local) if local.is_file() else shutil.which("yt-dlp")


def resolve_playlist_urls(url: str, *, max_items: int = 30, timeout: float = 35.0,
                          allow_private_for_tests: bool = False) -> dict:
    max_items = max(1, min(50, max_items))
    url = validate_public_url(url, allow_private_for_tests=allow_private_for_tests)
    binary = find_yt_dlp()
    if not binary:
        raise UrlFetchError("解析合集需要安装 yt-dlp。", 422)
    try:
        with _media_proxy(allow_private_for_tests) as proxy:
            run = subprocess.run(
                [binary, "--ignore-config", "--no-plugin-dirs", "--no-cache-dir",
                 "--proxy", proxy, "--flat-playlist", "--dump-single-json", "--no-warnings",
                 "--playlist-end", str(max_items), "--", url],
                capture_output=True, text=True, encoding="utf-8", timeout=timeout, check=True,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "NO_PROXY": "", "no_proxy": "",
                     **({"SSL_CERT_FILE": ca} if (ca := _ca_bundle()) else {})})
        info = json.loads(run.stdout)
        if not isinstance(info, dict) or not isinstance(info.get("entries", []), list):
            raise ValueError
    except subprocess.TimeoutExpired as exc:
        raise UrlFetchError("解析合集超时，请稍后重试。", 504) from exc
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        raise UrlFetchError("无法解析合集，请检查链接及访问权限。", 422) from exc

    items = []
    for entry in info.get("entries", [info]):
        if not isinstance(entry, dict):
            continue
        # For a single video, 'url' may be a temporary signed media stream.
        link = entry.get("webpage_url") or (url if entry is info else entry.get("url") or entry.get("id"))
        if not isinstance(link, str):
            continue
        link = link.strip()
        if re.fullmatch(r"BV[0-9A-Za-z]+", link):
            link = f"https://www.bilibili.com/video/{link}/"
        elif re.fullmatch(r"[0-9A-Za-z_-]{11}", link):
            link = f"https://www.youtube.com/watch?v={link}"
        try:
            parts = urlsplit(link)
            if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
                    or parts.port == 0 or any(ord(c) < 33 or c in "\\\x7f" for c in link)):
                continue
        except ValueError:
            continue
        duration = entry.get("duration")
        if type(duration) not in (float, int) or not 0 <= duration < math.inf:
            duration = None
        items.append(dict(url=link, title=str(entry.get("title") or link),
                          duration=float(duration) if duration is not None else None))
        if len(items) == max_items:
            break
    return dict(playlist_title=str(info.get("title") or ""), source_url=url, items=items)


def _too_large(limit):
    return UrlFetchError(f"文件过大，单文件上限为 {limit / 1048576:g} MB。", 413)


def _webpage(url, directory, limit, allow_private, quality=None, timeout=60):
    binary = find_yt_dlp()
    kind = "视频" if quality else "音频"
    if not binary:
        raise UrlFetchError(f"该网址是网页链接，需要安装 yt-dlp 才能提取{kind}，或请改用{kind}直链 / 本地上传。", 422)
    size = "50M" if limit == MAX_BYTES else str(limit)
    if quality:
        h = VIDEO_QUALITIES[quality]
        selector = (f"bestvideo[height<={h}][vcodec^=avc1][filesize<=?{size}]+bestaudio[ext=m4a]/"
                    f"bestvideo[height<={h}][filesize<=?{size}]+bestaudio/"
                    f"best[height<={h}][filesize<=?{size}]/best[filesize<=?{size}]/best")
        output, options = "video", ["--merge-output-format", "mp4"]
    else:
        selector = (f"bestaudio[abr<=96][filesize<=?{size}]/"
                    f"worstaudio[abr>=48][filesize<=?{size}]/"
                    f"worstaudio[filesize<=?{size}]/bestaudio[filesize<=?{size}]/bestaudio/best")
        output, options = "track", ["--fixup", "never"]
    try:
        with _media_proxy(allow_private) as proxy:
            run = subprocess.run(
                [binary, "--ignore-config", "--no-plugin-dirs", "--no-cache-dir",
                 "--proxy", proxy, "--downloader", "native", *options,
                 "--no-playlist", "--no-warnings", "--max-filesize", size,
                 "-f", selector, "--print-json",
                 "-o", str(directory / f"{output}.%(ext)s"), "--", url],
                capture_output=True, timeout=timeout, text=True, encoding="utf-8", check=True,
                env={**os.environ, "TMPDIR": str(directory), "PYTHONDONTWRITEBYTECODE": "1",
                     "NO_PROXY": "", "no_proxy": "",
                     **({"SSL_CERT_FILE": ca} if (ca := _ca_bundle()) else {})})
        info = json.loads(run.stdout.strip().splitlines()[-1])
        files = [p for p in directory.glob(output + ".*")
                 if p.is_file() and not p.is_symlink() and p.suffix not in (".part", ".ytdl")]
        if not isinstance(info, dict) or len(files) != 1 or not files[0].stat().st_size:
            raise ValueError
    except subprocess.TimeoutExpired as exc:
        raise UrlFetchError(f"网页{kind}提取超时，请稍后重试。", 504) from exc
    except (OSError, subprocess.CalledProcessError, ValueError, IndexError) as exc:
        raise UrlFetchError(f"无法提取网页{kind}，可能需要登录、受地区限制或暂不支持该网站。请尝试{kind}直链或本地上传。", 422) from exc
    path = files[0]
    if path.stat().st_size > limit:
        raise _too_large(limit)
    if quality:
        return FetchedAudio(path, str(info.get("title") or "网页视频"), url, "yt-dlp-video",
                            mimetypes.guess_type(path.name)[0] or "video/mp4", directory)
    return FetchedAudio(path, str(info.get("title") or "网页音频"), url, "yt-dlp",
                        mimetypes.guess_type(path.name)[0] or "application/octet-stream", directory,
                        meta_artist=str(info.get("artist") or info.get("creator") or "").strip())


def _download(url, directory, limit, timeout, allow_private, quality):
    opener = request.build_opener(request.ProxyHandler({}), _Redirect(allow_private),
                                  _PublicHTTP(allow_private))
    start = time.monotonic()
    req = request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"})
    req_ext = Path(unquote(urlsplit(url).path.rsplit("/", 1)[-1])).suffix.lower()
    try:
        resp_cm = opener.open(req, timeout=timeout)
    except HTTPError as exc:
        if req_ext not in EXTENSIONS and exc.code in (403, 405, 412, 429):
            exc.close()
            return _webpage(url, directory, limit, allow_private, quality, timeout if quality else 60)
        raise
    with resp_cm as response:
        mime = response.headers.get_content_type().lower()
        name = unquote(urlsplit(response.url).path.rsplit("/", 1)[-1])
        ext = Path(name).suffix.lower()
        if quality:
            direct = mime.startswith("video/") or ext in (".mp4", ".webm")
        else:
            direct = mime.startswith(("audio/", "video/")) or (mime == "application/octet-stream" and ext in EXTENSIONS)
        if direct:
            if int(response.headers.get("Content-Length", "0")) > limit:
                raise _too_large(limit)
            path = directory / (("video" if quality else "track") + (ext if ext in EXTENSIONS else ".bin"))
            with path.open("wb") as out:
                while chunk := response.read1(65536):
                    if time.monotonic() - start > timeout:
                        raise TimeoutError
                    if out.tell() + len(chunk) > limit:
                        raise _too_large(limit)
                    out.write(chunk)
            title = (response.headers.get_filename() or name).replace("\\", "/").split("/")[-1]
            title = "".join(c for c in title if c.isprintable()).strip() or "直链音频"
            if mime == "application/octet-stream" or (quality and not mime.startswith("video/")):
                mime = mimetypes.guess_type(path.name)[0] or mime
            return FetchedAudio(path, title, url, "direct", mime, directory)
    return _webpage(url, directory, limit, allow_private, quality, timeout if quality else 60)


def fetch_audio_from_url(url: str, *, max_bytes: int = MAX_BYTES, timeout: float = 45.0,
                         allow_private_for_tests: bool = False) -> FetchedAudio:
    return _fetch(url, max_bytes, timeout, allow_private_for_tests, None)


def fetch_video_from_url(url: str, *, quality: str = "1080", max_bytes: int = MAX_VIDEO_BYTES,
                         timeout: float = 90.0, allow_private_for_tests: bool = False) -> FetchedAudio:
    if not isinstance(quality, str) or quality not in VIDEO_QUALITIES:
        raise UrlFetchError("不支持的视频画质，仅支持 480P、720P 或 1080P。", 400)
    return _fetch(url, max_bytes, timeout, allow_private_for_tests, quality)


def _fetch(url, max_bytes, timeout, allow_private_for_tests, quality):
    url = validate_public_url(url, allow_private_for_tests=allow_private_for_tests)
    directory = Path(tempfile.mkdtemp(prefix="bpm_video_" if quality else "bpm_url_", dir=ROOT))
    try:
        return _download(url, directory, max_bytes, timeout, allow_private_for_tests, quality)
    except BaseException as exc:
        shutil.rmtree(directory, ignore_errors=True)
        if isinstance(exc, HTTPError):
            exc.close()
            raise UrlFetchError("无法访问该链接，请确认网址有效且可公开访问。", 422) from exc
        if isinstance(exc, TimeoutError):
            raise UrlFetchError("下载超时，请稍后重试。", 504) from exc
        if isinstance(exc, (URLError, OSError, ValueError)):
            raise UrlFetchError("下载失败，请检查网址或网络连接。", 502) from exc
        raise
