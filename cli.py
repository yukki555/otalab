"""TempoPulse command-line interface."""
import argparse
from contextlib import closing, nullcontext, redirect_stdout
import json
import math
from pathlib import Path
import shutil
import sqlite3
import sys

import bpm_engine
import library
import markers
import url_fetcher


EXIT_CODES = {0: "success", 1: "internal_error", 2: "usage_error", 3: "url_fetch_error",
              4: "audio_analysis_error", 5: "not_found"}


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


class NotFound(Exception):
    pass


def _number(value):
    number = float(value)
    if not math.isfinite(number):
        raise argparse.ArgumentTypeError("expected a finite number")
    return number


def _positive(value):
    number = _number(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("expected a positive number")
    return number


def _tag(value):
    if not value.strip():
        raise argparse.ArgumentTypeError("expected a non-empty tag")
    return value.strip()


def _parser():
    # Suppress child defaults so options before a subcommand survive parsing.
    common = Parser(add_help=False, argument_default=argparse.SUPPRESS)
    common.add_argument("--db", type=Path)
    common.add_argument("--pretty", action="store_true")
    root = Parser(prog="tempopulse", parents=[common], allow_abbrev=False)
    commands = root.add_subparsers(dest="command", required=True)

    def command(group, name):
        return group.add_parser(name, parents=[common], allow_abbrev=False)

    command(commands, "health")
    command(commands, "schema")
    search = command(commands, "search")
    search.add_argument("query")
    search.add_argument("--source", choices=("bilibili",), default="bilibili")
    search.add_argument("--order", choices=("totalrank", "click", "pubdate"), default="totalrank")
    search.add_argument("--duration", choices=("all", "under10"), default="all")
    search.add_argument("--page", type=int, default=1)
    search.add_argument("--limit", type=int, default=12)
    analyze = command(commands, "analyze")
    analyze.add_argument("target")
    batch = command(commands, "batch-analyze")
    batch.add_argument("targets", nargs="*")
    batch.add_argument("--file", type=Path)
    batch.add_argument("--stdin", action="store_true")
    batch.add_argument("--format", choices=("json", "ndjson"), default="ndjson")
    playlist = command(commands, "import-playlist")
    playlist.add_argument("url")
    playlist.add_argument("--limit", type=int, default=20)
    playlist.add_argument("--skip-existing", action=argparse.BooleanOptionalAction, default=True)
    playlist.add_argument("--dry-run", action="store_true")
    playlist.add_argument("--format", choices=("ndjson", "json"))
    playlist.set_defaults(save=True, include_waveform=False, include_beats=False)
    for parser in (analyze, batch, playlist):
        parser.add_argument("--backend", choices=("auto", "beat_this", "dsp"), default="auto")
        parser.add_argument("--max-seconds", type=_positive, default=None,
                            help="Analyze only the first N seconds (default: full audio, up to 1800 seconds)")
    for parser in (analyze, batch):
        parser.add_argument("--save", action=argparse.BooleanOptionalAction, default=True)
        parser.add_argument("--include-waveform", action="store_true")
        parser.add_argument("--include-beats", action="store_true")
    analyze.add_argument("--title")

    marker = command(commands, "markers")
    marker.add_argument("id", type=int)
    marker.add_argument("--format", choices=("csv", "edl"), default="csv")
    marker.add_argument("--fps", type=_positive, default=30.0)
    marker.add_argument("--downbeats-only", action="store_true")
    marker.add_argument("--output", type=Path)

    enrich = command(commands, "enrich")
    enrich.add_argument("--title", required=True)
    enrich.add_argument("--url", default="")
    enrich.add_argument("--bpm", type=_positive, default=120.0)
    enrich.add_argument("--source-type", choices=("upload", "direct", "yt-dlp"))
    enrich.add_argument("--meta-artist", default="")

    tracks = command(commands, "library").add_subparsers(dest="action", required=True)
    listing = command(tracks, "list")
    listing.add_argument("--artist")
    listing.add_argument("--tag")
    listing.add_argument("--query", "-q")
    listing.add_argument("--bpm-min", type=_number)
    listing.add_argument("--bpm-max", type=_number)
    listing.add_argument("--sort", choices=("updated_desc", "bpm_asc", "bpm_desc", "title_asc"),
                         default="updated_desc")
    listing.add_argument("--limit", type=int)
    listing.add_argument("--format", choices=("json", "table"), default="json")
    command(tracks, "get").add_argument("id", type=int)
    update = command(tracks, "update")
    update.add_argument("id", type=int)
    update.add_argument("--bpm", type=_positive)
    update.add_argument("--artist")
    update.add_argument("--title")
    update.add_argument("--tags", help="comma-separated replacement tags")
    update.add_argument("--add-tag", action="append", type=_tag)
    update.add_argument("--remove-tag", action="append", type=_tag)
    command(tracks, "delete").add_argument("ids", type=int, nargs="+")
    export = command(tracks, "export")
    export.add_argument("--format", choices=("json", "csv"), default="json")
    export.add_argument("--output", type=Path)

    bookmarks = command(commands, "bookmark").add_subparsers(dest="action", required=True)
    command(bookmarks, "list").add_argument("track_id", type=int)
    add = command(bookmarks, "add")
    add.add_argument("track_id", type=int)
    add.add_argument("--label", required=True)
    add.add_argument("--start", required=True, type=_number)
    add.add_argument("--end", required=True, type=_number)
    add.add_argument("--start-bar", type=int)
    add.add_argument("--end-bar", type=int)
    add.add_argument("--note", default="")
    command(bookmarks, "delete").add_argument("bookmark_id", type=int)

    aliases = command(commands, "alias").add_subparsers(dest="action", required=True)
    command(aliases, "list").add_argument("--format", choices=("json", "table"), default="json")
    set_alias = command(aliases, "set")
    set_alias.add_argument("alias")
    set_alias.add_argument("canonical_artist")
    command(aliases, "delete").add_argument("alias")
    command(aliases, "reapply")
    return root


def _capabilities():
    return dict(ffmpeg=bpm_engine.check_ffmpeg(), yt_dlp=url_fetcher.find_yt_dlp() is not None,
                beat_this=bpm_engine.check_beat_this())


def _schema(root):
    capabilities = _capabilities()
    analysis = dict(ok="bool", saved="bool", record_id="int|null", title="str", artist="str",
                    tags="str[]", canonical_url="str|null", source_url="str", source_type="str",
                    bpm="number", confidence="number", confidence_label="str", tempo_marking="str",
                    musical_key="str", camelot="str", key_confidence="number",
                    candidates=[{"bpm": "number", "score": "number"}], duration="number",
                    analyzed_duration="number", beat_offset="number", engine="str", beat_count="int",
                    downbeat_count="int", waveform="number[] if --include-waveform",
                    beats="number[] if --include-beats", downbeats="number[] if --include-beats")
    aliases = dict(ok="bool", aliases=[dict(alias="str", canonical_artist="str", created_at="str")])
    outputs = {
        "health": dict(ok="bool", db_path="str", track_count="int", **dict.fromkeys(capabilities, "bool")),
        "schema": dict(ok="bool", name="str", version="str", exit_codes="object",
                       commands="object", capabilities="object", global_options="object", types="object"),
        "analyze": analysis,
        "search": dict(ok="bool", query="str", order="str", duration="int", page="int", page_size="int",
                       num_results="int", num_pages="int", has_more="bool", items="search_item[]"),
        "import-playlist": {"--dry-run": dict(ok="bool", playlist_title="str", source_url="str",
                                              items="playlist_item[]", total="int"),
                            "ndjson": "one preview, analyze result, skipped item or error per line",
                            "json": dict(ok="bool", total="int", succeeded="int", skipped="int",
                                         failed="int", results="object[]")},
        "markers": {"stdout": "UTF-8 BOM CSV or CMX 3600 EDL",
                    "--output": dict(ok="bool", format="str", path="str", bytes="int")},
        "batch-analyze": {"ndjson": "one analyze result or error with target per line",
                          "json": dict(ok="bool", total="int", succeeded="int", failed="int",
                                       results="(analyze result or error with target)[]")},
        "enrich": dict(ok="bool", canonical_url="str", platform="str", artist="str", tags="str[]"),
        "library list": dict(ok="bool", count="int", total="int", items="track[]", facets="facets"),
        "library get": dict(ok="bool", item="track"),
        "library update": dict(ok="bool", item="track"),
        "library delete": dict(ok="bool", deleted="int"),
        "bookmark list": dict(ok="bool", bookmarks="bookmark[]"),
        "bookmark add": dict(ok="bool", bookmark="bookmark"),
        "bookmark delete": dict(ok="bool", deleted="int"),
        "library export": {"stdout": "track[] or CSV", "--output": dict(ok="bool", format="str",
                                                                        path="str", bytes="int")},
        "alias list": aliases, "alias set": aliases, "alias delete": aliases,
        "alias reapply": dict(ok="bool", updated="int"),
    }
    commands = {}

    # Read argparse's actions so choices, option spellings and defaults stay in sync.
    def describe(parser, name):
        arguments = {}
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                for sub, child in action.choices.items():
                    describe(child, (name + " " + sub).strip())
                return
            if action.dest in ("help", "db", "pretty"):
                continue
            key = action.option_strings[0] if action.option_strings else action.dest
            kind = {int: "int", _number: "number", _positive: "positive number", Path: "path"}
            spec = {"type": "bool" if action.nargs == 0 else kind.get(action.type, "str")}
            if action.required and action.nargs != "*":
                spec["required"] = True
            else:
                spec["default"] = [] if action.nargs == "*" else action.default
            if action.choices:
                spec["choices"] = action.choices
            if action.dest == "max_seconds":
                spec["description"] = action.help
            if len(action.option_strings) > 1:
                spec["flags"] = action.option_strings
            if action.nargs in ("+", "*") or isinstance(action, argparse._AppendAction):
                spec["multiple"] = True
            arguments[key] = spec
        commands[name] = dict(arguments=arguments, output=outputs[name])

    describe(root, "")
    commands["search"]["arguments"]["--page"].update(min=1, max=50)
    commands["search"]["arguments"]["--limit"].update(min=1, max=20)
    commands["import-playlist"]["arguments"]["--format"]["default"] = "json with --dry-run, else ndjson"
    commands["import-playlist"]["arguments"]["--limit"].update(min=1, max=50)
    commands["enrich"]["arguments"]["--source-type"]["default"] = "yt-dlp with --url, else upload"
    track = {key: analysis[key] for key in ("canonical_url", "source_url", "source_type", "title",
             "bpm", "confidence", "confidence_label", "tempo_marking", "duration", "beat_offset",
             "engine", "artist", "tags", "musical_key", "camelot", "key_confidence",
             "beat_count", "downbeat_count")}
    track.update(id="int", detected_bpm="number", manual_artist="int", manual_tags="int",
                 manual_bpm="int", created_at="str", updated_at="str")
    facet = dict(name="str", count="int")
    types = dict(track=track, facets=dict(total="int", artists=[facet], tags=[facet]),
                 search_item=dict(bvid="str", url="str", title="str", author="str", pic="str",
                                  duration_text="str", duration_seconds="int", play="int", pubdate="int",
                                  saved_record="saved_record|null"),
                 saved_record={k: track[k] for k in ("id", "bpm", "musical_key", "camelot", "artist", "title")},
                 bookmark=dict(id="int", track_id="int", label="str", start_time="number",
                               end_time="number", start_bar="int|null", end_bar="int|null",
                               note="str", created_at="str", updated_at="str"),
                 playlist_item=dict(url="str", title="str", duration="number|null", canonical_url="str",
                                    already_in_library="bool", record_id="int|null", bpm="number|null"),
                 error=dict(ok=False, error="str", error_type="str", exit_code="int"))
    return dict(ok=True, name="tempopulse", version="1.0", exit_codes=EXIT_CODES,
                global_options={"--db": str(library.DEFAULT_DB), "--pretty": False},
                commands=commands, types=types, capabilities=capabilities)


def _enrich(db_path, title, url, source_type, bpm, meta_artist):
    canonical_url = library.canonicalize_url(url)
    aliases = {}
    # LibraryStore creates tables on construction, even for a read.
    if db_path.is_file():
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='artist_aliases'").fetchone():
                aliases = dict(db.execute("SELECT alias, canonical_artist FROM artist_aliases"))
    artist, tags = library.LocalRuleEnricher().enrich(
        title=title, url=url, source_type=source_type, bpm=bpm, meta_artist=meta_artist, aliases=aliases)
    return dict(canonical_url=canonical_url, platform=library.detect_platform(url, source_type),
                artist=artist, tags=tags)


def _analyze(args, target, store=None):
    audio = None
    try:
        if target.lower().startswith(("http://", "https://")):
            audio = url_fetcher.fetch_audio_from_url(target)
            path, title = audio.file_path, audio.title
            url, source_type, meta_artist = audio.source_url, audio.source_type, audio.meta_artist
        else:
            path = Path(target)
            if not path.is_file():
                raise ValueError(f"Not a regular file or file not found: {target}")
            title, url, source_type, meta_artist = path.name, "", "upload", ""
        title = getattr(args, "title", None) or title
        # Optional model loaders can emit diagnostics during initialization.
        with redirect_stdout(sys.stderr):
            result = vars(bpm_engine.analyze_audio_file(
                path, backend=args.backend, max_analyze_seconds=args.max_seconds)).copy()
    finally:
        if audio is not None:
            shutil.rmtree(audio.temp_dir)

    if args.save:
        item = (store or library.LibraryStore(args.db)).upsert_from_analysis(
            result, title=title, source_url=url, source_type=source_type, meta_artist=meta_artist)
    else:
        item = _enrich(args.db, title, url, source_type, result["bpm"], meta_artist)
    result.update(ok=True, saved=args.save, record_id=item.get("id"), title=title,
                  source_url=url, source_type=source_type, canonical_url=item["canonical_url"],
                  artist=item["artist"], tags=item["tags"], beat_count=len(result["beats"]),
                  downbeat_count=len(result["downbeats"]))
    if not args.include_waveform:
        del result["waveform"]
    if not args.include_beats:
        del result["beats"], result["downbeats"]
    return result


def _json(data, pretty=False):
    return json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2 if pretty else None,
                      separators=None if pretty else (",", ":"))


def _error(exc):
    if isinstance(exc, url_fetcher.UrlFetchError):
        code = 3
    elif isinstance(exc, bpm_engine.AudioAnalysisError):
        code = 4
    elif isinstance(exc, NotFound):
        code = 5
    elif isinstance(exc, ValueError):
        code = 2
    else:
        code = 1
    message = str(exc) or type(exc).__name__
    print(message, file=sys.stderr)
    return dict(ok=False, error=message, error_type=EXIT_CODES[code], exit_code=code)


def _lines(stream):
    for line in stream:
        target = line.strip()
        if target and not target.startswith("#"):
            yield target


def _targets(args):
    # Catch a missing input list before saving any positional targets.
    try:
        with (args.file.open(encoding="utf-8") if args.file else nullcontext()) as stream:
            yield from args.targets
            if stream is not None:
                yield from _lines(stream)
        if args.stdin:
            yield from _lines(sys.stdin)
    except OSError as exc:
        raise ValueError(str(exc)) from exc


def _batch(args):
    results = []
    total = failed = 0
    for target in _targets(args):
        try:
            item = _analyze(args, target)
        except Exception as exc:
            item = _error(exc)
            failed += 1
        item["target"] = target
        total += 1
        if args.format == "ndjson":
            print(_json(item), flush=True)
        else:
            results.append(item)
    if not total:
        raise ValueError("Provide at least one target, --file or --stdin")
    if args.format == "json":
        print(_json(dict(ok=not failed, total=total, succeeded=total - failed,
                         failed=failed, results=results), args.pretty))
    return int(failed > 0)


def _import_playlist(args):
    playlist = url_fetcher.resolve_playlist_urls(args.url, max_items=max(1, min(50, args.limit)))
    items = playlist["items"]
    fmt = args.format or ("json" if args.dry_run else "ndjson")
    for item in items:
        item["canonical_url"] = library.canonicalize_url(item["url"])
    if args.dry_run:
        # A preview must not create or migrate the database.
        with (closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True))
              if args.db.is_file() else nullcontext()) as db:
            has_tracks = db and db.execute("SELECT 1 FROM sqlite_master WHERE name='tracks'").fetchone()
            for item in items:
                row = has_tracks and db.execute("SELECT id, bpm FROM tracks WHERE canonical_url = ?",
                                                (item["canonical_url"],)).fetchone()
                item.update(already_in_library=bool(row), record_id=row and row[0], bpm=row and row[1])
                if fmt == "ndjson":
                    print(_json(item), flush=True)
        if fmt == "json":
            print(_json(dict(ok=True, total=len(items), **playlist), args.pretty))
        return 0

    store = library.LibraryStore(args.db)
    results = []
    skipped = failed = 0
    for item in items:
        try:
            saved = store.find_by_canonical_url(item["canonical_url"]) if args.skip_existing else None
            if saved:
                result = dict(ok=True, status="skipped", title=saved["title"],
                              record_id=saved["id"], bpm=saved["bpm"], canonical_url=item["canonical_url"])
                skipped += 1
            else:
                args.title = item.get("title")
                result = _analyze(args, item["url"], store)
                result["status"] = "succeeded"
        except Exception as exc:
            result = dict(_error(exc), status="failed")
            failed += 1
        result["url"] = item["url"]
        if fmt == "ndjson":
            print(_json(result), flush=True)
        else:
            results.append(result)
    if fmt == "json":
        print(_json(dict(ok=not failed, total=len(items), succeeded=len(items) - skipped - failed,
                         skipped=skipped, failed=failed, results=results), args.pretty))
    return int(failed > 0)


def _get(store, track_id):
    if not 0 < track_id < 2**63:
        raise ValueError("Invalid track ID")
    with store._connection() as db:
        row = db.execute("SELECT * FROM tracks WHERE id = ?", (track_id,)).fetchone()
    if row is None:
        raise NotFound(f"Track {track_id} not found")
    return library._track(row)


def _update(store, args):
    edit_tags = args.add_tag or args.remove_tag
    if edit_tags and args.tags is not None:
        raise ValueError("--tags cannot be combined with --add-tag or --remove-tag")
    if not edit_tags or any(v is not None for v in (args.title, args.artist, args.bpm)):
        try:
            item = store.update_track(args.id, bpm=args.bpm, artist=args.artist, title=args.title,
                                      tags=args.tags.split(",") if args.tags is not None else None)
        except KeyError as exc:
            raise NotFound(f"Track {args.id} not found") from exc
        if not edit_tags:
            return item
    # Apply deltas to the automatic tempo band after a BPM edit.
    if not store.batch_update([args.id], add_tags=args.add_tag, remove_tags=args.remove_tag):
        raise NotFound(f"Track {args.id} not found")
    return _get(store, args.id)


def _table(items, columns):
    print("\t".join(columns))
    for item in items:
        values = [", ".join(item[c]) if c == "tags" else str(item[c]) for c in columns]
        print("\t".join(" ".join(value.split()) for value in values))


def _library(args, store):
    if args.action == "list":
        if args.limit is not None and args.limit < 0:
            raise ValueError("--limit must be non-negative")
        matches = store.list_tracks(artist=args.artist, tag=args.tag, q=args.query,
                                    bpm_min=args.bpm_min, bpm_max=args.bpm_max, sort=args.sort)
        items = matches[:args.limit]
        if args.format == "table":
            return _table(items, ("id", "bpm", "musical_key", "camelot", "artist", "title", "tags"))
        return dict(ok=True, count=len(items), total=len(matches), items=items, facets=store.list_facets())
    if args.action == "get":
        return dict(ok=True, item=_get(store, args.id))
    if args.action == "update":
        return dict(ok=True, item=_update(store, args))
    if args.action == "delete":
        deleted = store.delete_tracks(args.ids)
        if not deleted:
            raise NotFound("No matching tracks")
        return dict(ok=True, deleted=deleted)
    data = store.export_csv() if args.format == "csv" else _json(store.list_tracks(), args.pretty)
    return _export(args, store, data)


def _bookmark(args, store):
    if args.action == "delete":
        if not store.delete_bookmark(args.bookmark_id):
            raise NotFound(f"Bookmark {args.bookmark_id} not found")
        return dict(ok=True, deleted=1)
    if args.action == "list":
        _get(store, args.track_id)
        return dict(ok=True, bookmarks=store.list_bookmarks(args.track_id))
    try:
        bookmark = store.add_bookmark(args.track_id, label=args.label, start_time=args.start,
                                      end_time=args.end, start_bar=args.start_bar,
                                      end_bar=args.end_bar, note=args.note)
    except KeyError:
        raise NotFound(f"Track {args.track_id} not found")
    return dict(ok=True, bookmark=bookmark)


def _markers(args, store):
    if not 0 < args.id < 2**63:
        raise ValueError("Invalid track ID")
    data = store.get_track_markers_data(args.id)
    if data is None:
        raise NotFound(f"Track {args.id} not found")
    export = markers.export_markers_csv if args.format == "csv" else markers.export_markers_edl
    return _export(args, store, export(**data, fps=args.fps, downbeats_only=args.downbeats_only))


def _export(args, store, data):
    if args.output is None:
        sys.stdout.write(data + "\n" if args.format == "json" else data)
        return
    if args.output.exists() and args.output.samefile(store.path):
        raise ValueError("Cannot export over the library database")
    size = args.output.write_bytes(data.encode("utf-8"))
    return dict(ok=True, format=args.format, path=str(args.output), bytes=size)


def _alias(args, store):
    if args.action == "reapply":
        return dict(ok=True, updated=store.reapply_rules())
    if args.action == "set":
        store.upsert_alias(args.alias, args.canonical_artist)
    elif args.action == "delete":
        store.delete_alias(args.alias)
    aliases = store.list_aliases()
    if args.action == "list" and args.format == "table":
        return _table(aliases, ("alias", "canonical_artist"))
    return dict(ok=True, aliases=aliases)


def main(argv=None):
    parser = _parser()
    args = argparse.Namespace(db=library.DEFAULT_DB, pretty=False)
    try:
        parser.parse_args(argv, namespace=args)
        if args.command == "schema":
            result = _schema(parser)
        elif args.command == "search":
            result = url_fetcher.search_bilibili(args.query, order=args.order, duration=int(args.duration == "under10"),
                                                page=args.page, page_size=args.limit)
            library.LibraryStore(args.db).enrich_search_results(result["items"])
            result = dict(ok=True, **result)
        elif args.command == "health":
            with library.LibraryStore(args.db)._connection() as db:
                total = db.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
            result = dict(ok=True, db_path=str(args.db), track_count=total, **_capabilities())
        elif args.command == "analyze":
            result = _analyze(args, args.target)
        elif args.command == "batch-analyze":
            return _batch(args)
        elif args.command == "import-playlist":
            return _import_playlist(args)
        elif args.command == "markers":
            result = _markers(args, library.LibraryStore(args.db))
        elif args.command == "bookmark":
            result = _bookmark(args, library.LibraryStore(args.db))
        elif args.command == "enrich":
            source = args.source_type or ("yt-dlp" if args.url else "upload")
            result = dict(ok=True, **_enrich(args.db, args.title, args.url, source,
                                            args.bpm, args.meta_artist))
        elif args.command == "library":
            result = _library(args, library.LibraryStore(args.db))
        else:
            result = _alias(args, library.LibraryStore(args.db))
        if result is not None:
            print(_json(result, args.pretty))
        return 0
    except Exception as exc:
        error = _error(exc)
        print(_json(error, args.pretty))
        return error["exit_code"]


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
