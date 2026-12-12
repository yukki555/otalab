"""Local song metadata, URL identity and deterministic classification."""

from collections import Counter
from contextlib import closing, contextmanager
import csv
from datetime import datetime, timezone
import io
import json
import math
from pathlib import Path
import re
import sqlite3
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parent
DEFAULT_DB = ROOT / "data" / "library.db"
TRACKING = {"spm_id_from", "vd_source", "trackid", "fbclid", "gclid", "si", "feature"}
BANDS = ("<100 慢速", "100-130 中速", "130-160 轻快", "160+ 疾走")
UNCATEGORIZED = "未分类"


def _domain(host, domain):
    return host == domain or host.endswith("." + domain)


def canonicalize_url(url: str) -> str:
    url = url.strip()
    if not url:
        return ""
    parts = urlsplit(url)
    host = (parts.hostname or "").rstrip(".")
    if parts.scheme not in ("http", "https") or not host:
        raise ValueError("Invalid URL")
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    params = dict(pairs)
    if _domain(host, "bilibili.com"):
        match = re.fullmatch(r"/video/(BV[0-9A-Za-z]+)/?", parts.path)
        if match:
            page = params.get("p", "").lstrip("0")
            suffix = f"?p={page}" if re.fullmatch("[0-9]+", page) and page != "1" else ""
            return f"https://www.bilibili.com/video/{match[1]}/{suffix}"
    video_id = ""
    if _domain(host, "youtu.be"):
        video_id = parts.path.strip("/")
    elif _domain(host, "youtube.com"):
        if parts.path.rstrip("/") == "/watch":
            video_id = params.get("v", "")
        elif parts.path.startswith("/shorts/"):
            video_id = parts.path[8:].rstrip("/")
    if re.fullmatch(r"[\w-]+", video_id, re.ASCII):
        return f"https://www.youtube.com/watch?v={video_id}"
    query = sorted((k, v) for k, v in pairs if k.lower() not in TRACKING
                   and not k.lower().startswith("utm_"))
    return urlunsplit((parts.scheme, parts.netloc.lower(), parts.path, urlencode(query), ""))


def detect_platform(url: str, source_type: str) -> str:
    host = (urlsplit(url).hostname or "").rstrip(".")
    if _domain(host, "bilibili.com") or _domain(host, "b23.tv"):
        return "B站"
    if _domain(host, "youtube.com") or _domain(host, "youtu.be"):
        return "YouTube"
    if _domain(host, "soundcloud.com"):
        return "SoundCloud"
    return {"direct": "直链", "upload": "本地"}.get(source_type, "网页")


def bpm_band_tag(bpm: float) -> str:
    return BANDS[0 if bpm < 100 else 1 if bpm < 130 else 2 if bpm < 160 else 3]


class TagEnricher:
    def enrich(self, *, title: str, url: str, source_type: str, bpm: float,
               meta_artist: str = "", aliases: dict[str, str] | None = None) -> tuple[str, list[str]]:
        raise NotImplementedError


_NOISE = re.compile(
    r"\d+周年|周年纪念|周年|演唱会|音乐节|巡演|公演|武道馆|高清|纯享|完整版|官方|中字|熟肉|中日字幕|现场|最强金曲|"
    r"(?<![a-z0-9])(?:tokyo idol festival|music video|\d+(?:st|nd|rd|th)|anniversary|"
    r"live|mv|pv|official|4kbd|4k|bd|60fps|1080p|p\d+|tif|festival|concert|stage|20\d{2})(?![a-z0-9])", re.I)
_SEGMENTS = re.compile(r"【([^】]*)】|\[([^\]]*)\]")
_STYLES = {
    "Live": r"live|现场|演唱会|音乐节|tif|festival|周年|巡演|concert|stage|武道馆|公演",
    "MV": r"\bmv\b|music video|\bpv\b",
    "翻唱": r"翻唱|\bcover\b",
    "伴奏": r"伴奏|instrumental|off vocal|karaoke",
    "Remix": r"remix|mashup|bootleg|\bdj\b",
    "弹唱": r"弹唱|acoustic|钢琴版|吉他版|unplugged",
}


def _artist(title, meta_artist, aliases):
    folded = title.casefold()
    for alias in sorted(aliases, key=len, reverse=True):
        if re.search(r"(?<!\w)" + re.escape(alias) + r"(?!\w)", folded):
            return alias
    for left, right in _SEGMENTS.findall(title):
        candidate = " ".join(_NOISE.sub(" ", left or right).split()).strip(" -–—·|/【】()（）:：")
        if candidate and not re.fullmatch(r"[\d./ -]+", candidate):
            return candidate
    plain = _SEGMENTS.sub("", title).strip()
    for pattern in (r"^(.+?)[「『]", r"^(.+?)\s+[-–—]\s+\S"):
        match = re.match(pattern, plain)
        if match and not re.fullmatch(r"[\d年月日./: -]+", match[1]):
            return match[1].strip()
    pipe_parts = [part.strip() for part in re.split(r"[｜|]", plain) if part.strip()]
    if len(pipe_parts) >= 2:
        for part in reversed(pipe_parts):
            if _NOISE.search(part):
                candidate = " ".join(_NOISE.sub(" ", part).split()).strip(" -–—·|/【】()（）:：")
                if candidate and not re.fullmatch(r"[\d./ -]+", candidate):
                    return candidate
    return meta_artist.strip() or UNCATEGORIZED


class LocalRuleEnricher(TagEnricher):
    def enrich(self, *, title: str, url: str, source_type: str, bpm: float,
               meta_artist: str = "", aliases: dict[str, str] | None = None) -> tuple[str, list[str]]:
        names = {key.casefold(): value for key, value in (aliases or {}).items()}
        artist = _artist(title, meta_artist, names)
        tags = [tag for tag, pattern in _STYLES.items() if re.search(pattern, title, re.I)]
        tags.extend([detect_platform(url, source_type), bpm_band_tag(bpm)])
        return names.get(artist.casefold(), artist), list(dict.fromkeys(tags))


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _text(value):
    if not isinstance(value, str):
        raise ValueError("Expected text")
    return value.strip()


def _tags(values):
    if not isinstance(values, list):
        raise ValueError("Expected a tag list")
    return list(dict.fromkeys(tag for value in values if (tag := _text(value))))


def _ids(values):
    if not isinstance(values, list) or not values or any(
            type(i) is not int or not 0 < i < 2**63 for i in values):
        raise ValueError("Invalid IDs")
    return list(dict.fromkeys(values))


def _track(row):
    item = dict(row)
    item["tags"] = json.loads(item.pop("tags_json"))
    item["beat_count"] = len(json.loads(item.pop("beats_json")))
    item["downbeat_count"] = len(json.loads(item.pop("downbeats_json")))
    return item


def _bookmark_fields(label, start_time, end_time, start_bar, end_bar, note):
    label = _text(label)
    if (not label or any(type(t) not in (int, float) or not math.isfinite(t)
                         for t in (start_time, end_time)) or not 0 <= start_time < end_time):
        raise ValueError("请输入段落名和有效的起止时间。")
    for bar in (start_bar, end_bar):
        if bar is not None and (type(bar) is not int or not 0 < bar < 2**63):
            raise ValueError("小节编号应为正整数。")
    if start_bar and end_bar and start_bar > end_bar:
        raise ValueError("结束小节不能早于起始小节。")
    return label, start_time, end_time, start_bar, end_bar, _text(note)


def _aliases(db):
    return {row["alias"].casefold(): row["canonical_artist"]
            for row in db.execute("SELECT * FROM artist_aliases")}


def _normalize(artist, aliases):
    artist = _text(artist)
    return aliases.get(artist.casefold(), artist) if artist else UNCATEGORIZED


class LibraryStore:
    def __init__(self, db_path=DEFAULT_DB, enricher: TagEnricher | None = None):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.enricher = enricher or LocalRuleEnricher()
        self._init_db()

    def _init_db(self):
        with self._connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS tracks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    canonical_url TEXT UNIQUE,
                    source_url TEXT NOT NULL DEFAULT '',
                    source_type TEXT NOT NULL DEFAULT 'upload',
                    title TEXT NOT NULL,
                    bpm REAL NOT NULL,
                    detected_bpm REAL NOT NULL,
                    confidence REAL NOT NULL DEFAULT 0,
                    confidence_label TEXT NOT NULL DEFAULT '',
                    tempo_marking TEXT NOT NULL DEFAULT '',
                    duration REAL NOT NULL DEFAULT 0,
                    beat_offset REAL NOT NULL DEFAULT 0,
                    engine TEXT NOT NULL DEFAULT 'dsp',
                    artist TEXT NOT NULL DEFAULT '未分类',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    manual_artist INTEGER NOT NULL DEFAULT 0,
                    manual_tags INTEGER NOT NULL DEFAULT 0,
                    manual_bpm INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS bookmarks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    track_id INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
                    label TEXT NOT NULL,
                    start_time REAL NOT NULL,
                    end_time REAL NOT NULL,
                    start_bar INTEGER,
                    end_bar INTEGER,
                    note TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS artist_aliases (
                    alias TEXT PRIMARY KEY COLLATE NOCASE,
                    canonical_artist TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
            """)
            # Serialize inspection and migration across CLI and server startups.
            db.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(tracks)")}
            for name, definition in (
                ("musical_key", "TEXT NOT NULL DEFAULT ''"),
                ("camelot", "TEXT NOT NULL DEFAULT ''"),
                ("key_confidence", "REAL NOT NULL DEFAULT 0"),
                ("beats_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("downbeats_json", "TEXT NOT NULL DEFAULT '[]'"),
            ):
                if name not in columns:
                    db.execute(f"ALTER TABLE tracks ADD COLUMN {name} {definition}")

    @contextmanager
    def _connection(self, *, write=False):
        # Each HTTP thread owns its connection. Lock before read-modify-write operations.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def upsert_from_analysis(self, result: dict, *, title: str, source_url: str = "",
                             source_type: str = "upload", meta_artist: str = "",
                             musical_key: str = "", camelot: str = "", key_confidence: float = 0.0,
                             beats: list[float] | None = None, downbeats: list[float] | None = None) -> dict:
        url = canonicalize_url(source_url) or None
        with self._connection(write=True) as db:
            old = db.execute("SELECT * FROM tracks WHERE canonical_url = ?", (url,)).fetchone()
            bpm = old["bpm"] if old and old["manual_bpm"] else result["bpm"]
            artist, tags = self.enricher.enrich(title=title, url=source_url, source_type=source_type,
                                                bpm=bpm, meta_artist=meta_artist, aliases=_aliases(db))
            fields = dict(source_url=source_url, source_type=source_type, title=title, bpm=bpm,
                          detected_bpm=result["bpm"], confidence=result.get("confidence", 0),
                          confidence_label=result.get("confidence_label", ""),
                          tempo_marking=result.get("tempo_marking", ""), duration=result.get("duration", 0),
                          beat_offset=result.get("beat_offset", 0), engine=result.get("engine", "dsp"),
                          musical_key=result.get("musical_key", musical_key),
                          camelot=result.get("camelot", camelot),
                          key_confidence=result.get("key_confidence", key_confidence),
                          beats_json=json.dumps(result.get("beats", beats) or []),
                          downbeats_json=json.dumps(result.get("downbeats", downbeats) or []),
                          artist=artist, tags_json=json.dumps(tags, ensure_ascii=False), updated_at=_now())
            if old:
                for field in ("artist", "tags", "bpm"):
                    if old["manual_" + field]:
                        del fields["tags_json" if field == "tags" else field]
                return self._update(db, old["id"], fields)
            fields.update(canonical_url=url, created_at=fields["updated_at"])
            columns = ", ".join(fields)
            params = ", ".join(":" + key for key in fields)
            row = db.execute(f"INSERT INTO tracks ({columns}) VALUES ({params}) RETURNING *", fields)
            return _track(row.fetchone())

    @staticmethod
    def _update(db, track_id, fields):
        fields["updated_at"] = _now()
        assignments = ", ".join(f"{key} = :{key}" for key in fields)
        row = db.execute(f"UPDATE tracks SET {assignments} WHERE id = :id RETURNING *",
                         dict(fields, id=track_id)).fetchone()
        return _track(row)

    def update_track(self, track_id, *, bpm=None, artist=None, tags=None, title=None):
        _ids([track_id])
        with self._connection(write=True) as db:
            row = db.execute("SELECT * FROM tracks WHERE id = ?", (track_id,)).fetchone()
            if not row:
                raise KeyError(track_id)
            fields = {}
            if title is not None:
                fields["title"] = _text(title)
                if not fields["title"]:
                    raise ValueError("Empty title")
            if artist is not None:
                fields.update(artist=_normalize(artist, _aliases(db)), manual_artist=1)
            if bpm is not None:
                if type(bpm) not in (float, int) or not 0 < bpm < math.inf:
                    raise ValueError("Invalid BPM")
                fields.update(bpm=bpm, manual_bpm=1)
                if tags is None and not row["manual_tags"]:
                    auto = [tag for tag in json.loads(row["tags_json"]) if tag not in BANDS]
                    fields["tags_json"] = json.dumps(auto + [bpm_band_tag(bpm)], ensure_ascii=False)
            if tags is not None:
                fields.update(tags_json=json.dumps(_tags(tags), ensure_ascii=False), manual_tags=1)
            if not fields:
                raise ValueError("Missing edits")
            return self._update(db, track_id, fields)

    def list_bookmarks(self, track_id: int) -> list[dict]:
        with self._connection() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM bookmarks WHERE track_id = ? ORDER BY start_time, id", (track_id,))]

    def add_bookmark(self, track_id: int, *, label: str, start_time: float, end_time: float,
                     start_bar: int | None = None, end_bar: int | None = None, note: str = "") -> dict:
        with self._connection(write=True) as db:
            if not db.execute("SELECT 1 FROM tracks WHERE id = ?", (track_id,)).fetchone():
                raise KeyError(track_id)
            fields = _bookmark_fields(label, start_time, end_time, start_bar, end_bar, note)
            now = _now()
            return dict(db.execute("""INSERT INTO bookmarks
                (track_id, label, start_time, end_time, start_bar, end_bar, note, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING *""", (track_id, *fields, now, now)).fetchone())

    def update_bookmark(self, bookmark_id: int, *, label=None, start_time=None, end_time=None,
                        start_bar=None, end_bar=None, note=None) -> dict | None:
        with self._connection(write=True) as db:
            row = db.execute("SELECT * FROM bookmarks WHERE id = ?", (bookmark_id,)).fetchone()
            if not row:
                return None
            edits = dict(label=label, start_time=start_time, end_time=end_time,
                         start_bar=start_bar, end_bar=end_bar, note=note)
            fields = _bookmark_fields(**{k: row[k] if v is None else v for k, v in edits.items()})
            return dict(db.execute("""UPDATE bookmarks SET label=?, start_time=?, end_time=?,
                start_bar=?, end_bar=?, note=?, updated_at=? WHERE id=? RETURNING *""",
                (*fields, _now(), bookmark_id)).fetchone())

    def delete_bookmark(self, bookmark_id: int) -> int:
        with self._connection(write=True) as db:
            return db.execute("DELETE FROM bookmarks WHERE id = ?", (bookmark_id,)).rowcount

    def find_by_canonical_url(self, canonical_url: str) -> dict | None:
        with self._connection() as db:
            row = db.execute("SELECT * FROM tracks WHERE canonical_url = ?", (canonical_url,)).fetchone()
            return _track(row) if row else None

    def enrich_search_results(self, items: list[dict]) -> None:
        if not items:
            return
        urls = [canonicalize_url(item["url"]) for item in items]
        placeholders = ",".join("?" for _ in urls)
        with self._connection() as db:
            rows = db.execute(f"""SELECT canonical_url, id, bpm, musical_key, camelot, artist, title
                                   FROM tracks WHERE canonical_url IN ({placeholders})""", urls)
            saved = {}
            for row in rows:
                record = dict(row)
                url = record.pop("canonical_url")
                saved[url] = record
        for item, url in zip(items, urls):
            item["saved_record"] = saved.get(url)

    def get_track_markers_data(self, track_id: int) -> dict | None:
        with self._connection() as db:
            row = db.execute("""SELECT title, bpm, duration, beat_offset, beats_json, downbeats_json
                                FROM tracks WHERE id = ?""", (track_id,)).fetchone()
        if not row:
            return None
        data = dict(row)
        data["beats"] = json.loads(data.pop("beats_json"))
        data["downbeats"] = json.loads(data.pop("downbeats_json"))
        return data

    def list_tracks(self, artist=None, tag=None, q=None, bpm_min=None, bpm_max=None, sort="updated_desc"):
        order = {"updated_desc": "updated_at DESC", "bpm_asc": "bpm ASC", "bpm_desc": "bpm DESC",
                 "title_asc": "title COLLATE NOCASE ASC"}.get(sort)
        if not order:
            raise ValueError("Invalid sort")
        clauses, params = [], []
        for column, value in (("artist = ?", artist), ("bpm >= ?", bpm_min), ("bpm <= ?", bpm_max)):
            if value is not None:
                clauses.append(column)
                params.append(value)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        needle = (q or "").strip().casefold()
        items = []
        with self._connection() as db:
            for row in db.execute(f"SELECT * FROM tracks{where} ORDER BY {order}, id DESC", params):
                item = _track(row)
                if tag and tag not in item["tags"]:
                    continue
                if needle and not any(needle in text.casefold()
                                      for text in (item["title"], item["artist"], item["musical_key"],
                                                   item["camelot"], *item["tags"])):
                    continue
                items.append(item)
        return items

    def list_facets(self):
        def ranked(counts):
            return [{"name": name, "count": count} for name, count in
                    sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))]

        artists, tags = Counter(), Counter()
        with self._connection() as db:
            for row in db.execute("SELECT artist, tags_json FROM tracks"):
                artists[row["artist"]] += 1
                tags.update(json.loads(row["tags_json"]))
        return {"total": artists.total(), "artists": ranked(artists), "tags": ranked(tags)}

    def batch_update(self, ids, *, artist=None, add_tags=None, remove_tags=None):
        ids = _ids(ids)
        add = _tags(add_tags) if add_tags is not None else []
        remove = set(_tags(remove_tags)) if remove_tags is not None else set()
        if artist is None and not add and not remove:
            raise ValueError("Missing batch edits")
        with self._connection(write=True) as db:
            fields = {}
            if artist is not None:
                fields.update(artist=_normalize(artist, _aliases(db)), manual_artist=1)
            affected = 0
            for track_id in ids:
                row = db.execute("SELECT tags_json FROM tracks WHERE id = ?", (track_id,)).fetchone()
                if not row:
                    continue
                if add or remove:
                    tags = [t for t in _tags(json.loads(row[0]) + add) if t not in remove]
                    fields.update(tags_json=json.dumps(tags, ensure_ascii=False), manual_tags=1)
                self._update(db, track_id, fields)
                affected += 1
            return affected

    def delete_tracks(self, ids):
        with self._connection(write=True) as db:
            return db.executemany("DELETE FROM tracks WHERE id = ?", [(i,) for i in _ids(ids)]).rowcount

    def list_aliases(self):
        with self._connection() as db:
            return [dict(row) for row in db.execute("SELECT * FROM artist_aliases ORDER BY alias")]

    def upsert_alias(self, alias, canonical_artist):
        alias, canonical_artist = _text(alias), _text(canonical_artist)
        if not alias or not canonical_artist:
            raise ValueError("Empty alias or artist")
        with self._connection(write=True) as db:
            db.execute("""INSERT INTO artist_aliases VALUES (?, ?, ?)
                          ON CONFLICT(alias) DO UPDATE SET canonical_artist = excluded.canonical_artist""",
                       (alias, canonical_artist, _now()))

    def delete_alias(self, alias):
        with self._connection(write=True) as db:
            return db.execute("DELETE FROM artist_aliases WHERE alias = ?", (alias,)).rowcount

    def reapply_rules(self) -> int:
        with self._connection(write=True) as db:
            aliases = _aliases(db)
            updated = 0
            for row in db.execute("SELECT * FROM tracks").fetchall():
                artist = _normalize(row["artist"], aliases)
                original_tags = tags = json.loads(row["tags_json"])
                if not row["manual_artist"] or not row["manual_tags"]:
                    candidate, automatic = self.enricher.enrich(
                        title=row["title"], url=row["source_url"], source_type=row["source_type"],
                        bpm=row["bpm"], meta_artist=artist, aliases=aliases)
                    if not row["manual_artist"]:
                        artist = candidate
                    if not row["manual_tags"]:
                        tags = automatic
                if artist != row["artist"] or tags != original_tags:
                    self._update(db, row["id"], dict(artist=artist, tags_json=json.dumps(tags, ensure_ascii=False)))
                    updated += 1
            return updated

    def export_json(self) -> str:
        return json.dumps(self.list_tracks(), ensure_ascii=False, indent=2)

    def export_csv(self) -> str:
        output = io.StringIO()
        output.write("\ufeff")
        columns = ("id", "title", "artist", "bpm", "detected_bpm", "confidence", "tags",
                   "canonical_url", "source_type", "duration", "engine", "updated_at",
                   "musical_key", "camelot", "key_confidence", "beat_count", "downbeat_count")
        writer = csv.DictWriter(output, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for item in self.list_tracks():
            item["tags"] = ", ".join(item["tags"])
            writer.writerow(item)
        return output.getvalue()
