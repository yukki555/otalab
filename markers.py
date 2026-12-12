"""Beat markers for Premiere/Jianying CSV and Resolve CMX 3600 EDL."""

import csv
from io import StringIO
import math


def resolve_marker_beats(bpm: float, duration: float, beat_offset: float,
                         beats: list[float] | None, downbeats: list[float] | None
                         ) -> tuple[list[float], set[int]]:
    if beats and len(beats) >= 4:
        if not downbeats:
            return beats, set(range(0, len(beats), 4))
        accents = sorted(downbeats)
        indices = set()
        j = 0
        for i, beat in enumerate(beats):
            while j < len(accents) and accents[j] < beat - 0.06:
                j += 1
            if j < len(accents) and accents[j] <= beat + 0.06:
                indices.add(i)
        return beats, indices

    if not 0 < bpm < math.inf or not math.isfinite(duration) or not math.isfinite(beat_offset):
        raise ValueError("Invalid beat grid")
    period = 60 / bpm
    first = max(0, math.ceil(-beat_offset / period))
    last = math.floor((duration - beat_offset) / period + 1e-9)
    # A manually edited BPM or malformed media duration can otherwise exhaust memory.
    if last - first >= 1_000_000:
        raise ValueError("Too many beat markers")
    times = [beat_offset + k * period for k in range(first, last + 1)]
    return times, set(range(-first % 4, len(times), 4))


def _timecode(frame: int, fps: float) -> str:
    seconds, ff = divmod(frame, round(fps))
    minutes, ss = divmod(seconds, 60)
    hh, mm = divmod(minutes, 60)
    return f"{hh:02}:{mm:02}:{ss:02}:{ff:02}"


def format_timecode(seconds: float, fps: float = 30.0) -> str:
    if not math.isfinite(fps) or round(fps) < 1:
        raise ValueError("Invalid frame rate")
    return _timecode(round(seconds * fps), fps)


def _markers(bpm, duration, beat_offset, beats, downbeats, downbeats_only):
    times, indices = resolve_marker_beats(bpm, duration, beat_offset, beats, downbeats)
    bar = sub = 0
    for i, seconds in enumerate(times):
        if i in indices:
            bar += 1
            sub = 1
            yield seconds, f"Bar {bar}", True
        elif not downbeats_only:
            sub += 1
            yield seconds, f"Beat {bar}.{sub}", False


def export_markers_csv(title: str, bpm: float, duration: float, beat_offset: float,
                       beats: list[float] | None = None, downbeats: list[float] | None = None,
                       *, fps: float = 30.0, downbeats_only: bool = False) -> str:
    output = StringIO()
    output.write("\ufeff")
    writer = csv.writer(output)
    writer.writerow(["Marker Name", "Description", "In", "Out", "Duration", "Marker Type"])
    for seconds, name, accent in _markers(bpm, duration, beat_offset, beats, downbeats, downbeats_only):
        desc = ("Downbeat · " if accent else "") + f"{bpm:.1f} BPM ({seconds:.3f}s)"
        tc = format_timecode(seconds, fps)
        writer.writerow([name, desc, tc, tc, "00:00:00:00", "Comment"])
    return output.getvalue()


def export_markers_edl(title: str, bpm: float, duration: float, beat_offset: float,
                       beats: list[float] | None = None, downbeats: list[float] | None = None,
                       *, fps: float = 30.0, downbeats_only: bool = False) -> str:
    safe_title = " ".join("".join(c if c.isprintable() else " " for c in title).split())
    lines = [f"TITLE: {safe_title}", "FCM: NON-DROP FRAME", ""]
    markers = _markers(bpm, duration, beat_offset, beats, downbeats, downbeats_only)
    for event, (seconds, name, accent) in enumerate(markers, 1):
        start = format_timecode(seconds, fps)
        end = _timecode(round(seconds * fps) + 1, fps)
        color = "Red" if accent else "Blue"
        lines.append(f"{event:03}  001      V     C        {start} {end} {start} {end}")
        lines.append(f"|C:ResolveColor{color} |M:{name} |D:1")
    return "\n".join(lines) + "\n"
