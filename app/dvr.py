"""DVR: schedule a channel recording (from the guide or picked manually) and run it to completion.

A recording is recorded through the app's own relay URL (the same `/stream/<id>.m3u8` a browser or the
cast box uses) rather than hitting the source directly: that gets the existing prefetch/slate/
discontinuity handling in `app/relay.py` for free, and needs no changes there. See
docs/superpowers/specs/2026-11-04-dvr-recording-design.md for the full design.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import subprocess
import time
import uuid
from datetime import datetime
from pathlib import Path

import httpx

from app import comskip, markers
from app.metadata import norm_key, recording_kind

log = logging.getLogger("dvr")

WARMUP_SECONDS = 60          # the relay must be past its slate/ramp-up phase at least this long before recording starts
MIN_OUTPUT_BYTES = 100_000   # a remuxed file smaller than this means the source never really delivered anything
STOP_TIMEOUT = 10            # seconds to let ffmpeg end gracefully before killing it
DEFAULT_PAD_MIN = 5          # default pre/post padding (minutes) for scheduled recordings
DEFAULT_RETRY_THRESHOLD = 1  # minimum stream interruptions before auto-replanning (0 = disabled)
DEFAULT_RETRY_MAX = 3        # max automatic retry attempts per episode / movie (0 = disabled)
REMUX_TIMEOUT = 120
COMPRESS_TIMEOUT = 1800
RESTART_PAUSES = (10, 20, 40, 60)   # seconds before the next ffmpeg restart while the source keeps failing (then 60 s)
RAN_FINE_S = 120             # a part that ran this long was fine: the next failure starts the pauses from the beginning
LIVE_SEGMENT_S = 4           # HLS segment length of the "watch while recording" copy
LIVE_KEEP_S = 2 * 3600       # the live copy stays this long after the recording ended (someone may still watch it)
DISK_WARN_BYTES = 20 * 1024**3   # warn when free space on a DVR drive drops below 20 GiB
DISK_CRIT_BYTES = 5 * 1024**3    # critical warning below 5 GiB


def _existing_ancestor(path: Path) -> Path | None:
    """Walk up from `path` until an existing directory or mount point is found."""
    cur = Path(os.path.abspath(path))
    while True:
        if cur.exists():
            return cur
        parent = cur.parent
        if parent == cur:
            return None
        cur = parent


def _drive_label(path: Path) -> str:
    """Human-readable drive or mount label for `path` (e.g. 'J:' on Windows, '/' on POSIX)."""
    anchor = path.anchor
    if not anchor:
        return str(path)
    if len(anchor) == 3 and anchor[1:] == ":\\":
        return anchor[:2]
    if anchor.startswith("\\\\"):
        return anchor.rstrip("\\")
    return anchor


def new_recording(channel_id: str, title: str, start: int, stop: int, *, channel_name: str = "", source: str = "manual",
                  pad_start_min: int = 0, pad_end_min: int = 0, now: int | None = None) -> dict:
    """A fresh Recording dict in status "scheduled". `start`/`stop` are the programme's (or manually
    chosen) times; `start_ts`/`stop_ts` are what the scheduler actually acts on, padding included.
    `channel_name` is the human-readable name at creation time (for the remux metadata comment) -
    kept on the Recording itself since the channel could be renamed or vanish from the playlist later."""
    return {
        "id": uuid.uuid4().hex,
        "channel_id": channel_id,
        "channel_name": channel_name,
        "title": title,
        "source": source,
        "start": start, "stop": stop,
        "pad_start_min": pad_start_min, "pad_end_min": pad_end_min,
        "start_ts": start - pad_start_min * 60,
        "stop_ts": stop + pad_end_min * 60,
        "status": "scheduled",
        "file_path": None,
        "error": None,
        "created_at": now if now is not None else int(time.time()),
    }


def recording_interruptions(rec: dict) -> int:
    """Total stream interruptions (relay stalls + ffmpeg restarts) recorded for this recording."""
    if rec.get("stalls") is None and rec.get("restarts") is None:
        return int(rec.get("interruptions") or 0)      # written by older versions
    return int(rec.get("stalls") or 0) + int(rec.get("restarts") or 0)


BAD_PATH_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
WIN_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
KIND_FOLDERS = {"show": "Shows", "movie": "Movies", "unclassified": "Other"}


def _safe_name(text: str | None, fallback: str = "Recording") -> str:
    """Windows-safe path segment: strips forbidden characters, collapses whitespace, avoids reserved names."""
    s = " ".join(BAD_PATH_RE.sub(" ", str(text or "")).split()).strip(" .")
    if not s or s.upper() in WIN_RESERVED:
        return fallback
    return s[:120].rstrip(" .") or fallback


def _rec_date(rec: dict) -> str:
    ts = rec.get("start") or rec.get("created_at")
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d")
    except (OSError, ValueError, TypeError):
        return ""


def _unique_mp4(target: Path, current: Path | None = None) -> Path:
    """Return `target` if unused (or already `current`), otherwise append ' (2)', ' (3)', ..."""
    if current is not None:
        try:
            if current.resolve() == target.resolve():
                return target
        except OSError:
            pass
    if not target.exists():
        return target
    stem, parent = target.stem, target.parent
    for n in range(2, 1000):
        cand = parent / f"{stem} ({n}).mp4"
        if current is not None:
            try:
                if current.resolve() == cand.resolve():
                    return cand
            except OSError:
                pass
        if not cand.exists():
            return cand
    return parent / f"{stem} ({uuid.uuid4().hex[:6]}).mp4"


def recording_target_path(base_dir: Path, rec: dict, current: Path | None = None) -> Path:
    """Plex/Kodi-style folder and filename for a recording under `base_dir` (Shows / Movies / Other)."""
    kind = recording_kind(rec)
    folder = KIND_FOLDERS.get(kind, "Other")
    date_str = _rec_date(rec)

    if kind == "show":
        show = _safe_name(rec.get("series_title") or rec.get("title"), "Show")
        season, episode = rec.get("season"), rec.get("episode")
        ep_code = ""
        if season is not None and episode is not None:
            ep_code = f"S{int(season):02d}E{int(episode):02d}"
        elif rec.get("ep_label"):
            ep_code = _safe_name(rec.get("ep_label"), "")
        sub = _safe_name(rec.get("sub_title"), "") if rec.get("sub_title") else ""
        subdir = base_dir / folder / show / f"Season {int(season):02d}" if season is not None else base_dir / folder / show
        parts = [show, ep_code or date_str, sub]
        stem = _safe_name(" - ".join(p for p in parts if p), show)
        return _unique_mp4(subdir / f"{stem}.mp4", current)

    if kind == "movie":
        title = _safe_name(rec.get("title"), "Movie")
        year = str(rec.get("year") or "").strip()[:4]
        stem = f"{title} ({year})" if year.isdigit() else title
        return _unique_mp4(base_dir / folder / f"{stem}.mp4", current)

    title = _safe_name(rec.get("title"), "Recording")
    stem = f"{title} - {date_str}" if date_str else title
    return _unique_mp4(base_dir / folder / f"{stem}.mp4", current)


def _prune_empty_dirs(start: Path, stop_at: Path) -> None:
    """Remove empty parent directories below `stop_at` (never removes `stop_at` itself)."""
    try:
        root = stop_at.resolve()
        cur = start.resolve()
    except OSError:
        return
    while cur != root and root in cur.parents:
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


def media_tags(rec: dict) -> list[str]:
    """MP4 tags (iTunes style, read by Plex, Kodi, VLC) for shows, movies, and other recordings."""
    kind = recording_kind(rec)
    date_val = str(rec.get("year") or "").strip()[:4] or _rec_date(rec)
    tags: dict[str, object] = {
        "network": rec.get("channel_name"),
        "description": (rec.get("desc") or "")[:1000],
        "synopsis": (rec.get("desc") or "")[:1000],
        "genre": rec.get("category"),
        "date": date_val,
    }
    if kind == "show":
        season, episode = rec.get("season"), rec.get("episode")
        ep_id = rec.get("ep_label") or (f"S{int(season):02d}E{int(episode):02d}" if season is not None and episode is not None else "")
        tags.update({
            "media_type": 10,   # iTunes stik = TV Show
            "show": rec.get("series_title") or rec.get("title"),
            "title": rec.get("sub_title") or ep_id or rec.get("title"),
            "season_number": season,
            "episode_sort": episode,
            "episode_id": ep_id,
        })
    elif kind == "movie":
        tags.update({
            "media_type": 9,    # iTunes stik = Movie
            "title": rec.get("title"),
        })
    else:
        tags["title"] = rec.get("title")
    out = []
    for k, v in tags.items():
        if v not in (None, ""):
            out += ["-metadata", f"{k}={v}"]
    return out


def next_status(rec: dict, now: int, process_alive: bool | None = None) -> str | None:
    """Pure decision: the status a Recording should move to next, or None to stay put.
    `process_alive` is only meaningful (and only checked) while `status == "recording"`: None means
    there's no process to ask about (scheduled/warming don't have one yet)."""
    status = rec["status"]
    if status == "scheduled" and now >= rec["start_ts"] - WARMUP_SECONDS:
        return "warming"
    if status == "warming" and now >= rec["start_ts"]:
        return "recording"
    if status == "recording" and (now >= rec["stop_ts"] or process_alive is False):
        return "remuxing"
    return None


class DvrScheduler:
    def __init__(self, store, client: httpx.AsyncClient, settings, *, popen=subprocess.Popen,
                run=subprocess.run, clock=time.time):
        self.store, self.client, self.settings = store, client, settings
        self._popen, self._run, self._clock = popen, run, clock
        self._procs: dict[str, object] = {}     # recording id -> ffmpeg process handle, while "recording"
        self._logs: dict[str, object] = {}      # recording id -> open ffmpeg stderr log file
        self._parts: dict[str, int] = {}        # recording id -> number of the part file ffmpeg writes now
        self._quick_fails: dict[str, int] = {}  # recording id -> restarts in a row whose ffmpeg died soon
        self._retry_at: dict[str, int] = {}     # recording id -> no ffmpeg restart before this time
        self._part_started: dict[str, int] = {} # recording id -> when the current ffmpeg was started
        self._remuxing: set[str] = set()        # remux running right now (a "remuxing" outside it is left from a restart)
        self._ad_lock = asyncio.Lock()
        self._ad_tasks: set[asyncio.Task] = set()
        self._finish_tasks: set[asyncio.Task] = set()   # remuxes running in the background (see _start_finish)
        self._compress_task: asyncio.Task | None = None
        self.compress_state: dict = {"running": False, "total": 0, "done": 0, "compressed": 0,
                                      "skipped": 0, "errors": 0, "saved_bytes": 0}

    def _stream_url(self, channel_id: str) -> str:
        return f"http://127.0.0.1:{self.settings.app_port}/stream/{channel_id}.m3u8"

    def recordings_dir(self) -> Path:
        d = Path(self.store.get_setting("dvr_dir") or (self.settings.data_dir / "recordings"))
        d.mkdir(parents=True, exist_ok=True)
        return d

    async def _warm(self, rec: dict) -> None:
        try:
            await self.client.get(self._stream_url(rec["channel_id"]), timeout=5)
        except httpx.HTTPError:
            pass   # next tick tries again; by start_ts the relay is warm either way (same path a player uses)

    def _part_paths(self, rec_id: str) -> list[Path]:
        """All .ts parts of a recording on disk, in order: <id>.ts, <id>.part1.ts, <id>.part2.ts ..."""
        d = self.recordings_dir()
        parts = []
        for p in d.glob(f"{rec_id}.part*.ts"):
            num = p.name[len(rec_id) + len(".part"):-len(".ts")]
            if num.isdigit():
                parts.append((int(num), p))
        first = d / f"{rec_id}.ts"
        return ([first] if first.is_file() else []) + [p for _, p in sorted(parts)]

    def _next_part(self, rec_id: str) -> int:
        """Number of the next part file: after every part on disk (also those from before an app restart)."""
        on_disk = 0
        for p in self._part_paths(rec_id):
            name = p.name[len(rec_id):]
            on_disk = max(on_disk, int(name[len(".part"):-len(".ts")]) if name.startswith(".part") else 0)
        return max(on_disk, self._parts.get(rec_id, 0)) + 1

    def _forget(self, rec_id: str) -> None:
        for d in (self._parts, self._quick_fails, self._retry_at, self._part_started):
            d.pop(rec_id, None)

    def live_dir(self, rec_id: str) -> Path:
        return self.recordings_dir() / f"{rec_id}.live"

    def _start_recording(self, rec: dict, part: int = 0) -> None:
        self._parts[rec["id"]] = part
        self._part_started[rec["id"]] = int(self._clock())
        name = f"{rec['id']}.ts" if part == 0 else f"{rec['id']}.part{part}.ts"
        out = self.recordings_dir() / name
        self.live_dir(rec["id"]).mkdir(exist_ok=True)
        # One input, two outputs (tee): the .ts parts that become the MP4, as before, and an HLS event playlist to
        # watch the recording while it runs. onfail=ignore: if the HLS copy fails, the recording itself goes on.
        # Paths relative to the recordings folder (cwd): tee would read the ':' of "J:\..." as an option separator.
        # append_list + discont_start: a restarted ffmpeg (part 1, 2 ...) continues the same playlist.
        live = (f"[f=hls:onfail=ignore:hls_time={LIVE_SEGMENT_S}:hls_list_size=0:hls_playlist_type=event:"
                f"hls_flags=append_list+discont_start:hls_segment_filename={rec['id']}.live/seg%05d.ts]"
                f"{rec['id']}.live/index.m3u8")
        cmd = [self.settings.ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostdin",
               "-i", self._stream_url(rec["channel_id"]), "-map", "0:v:0?", "-map", "0:a:0?",   # tee needs explicit streams
               "-c", "copy", "-f", "tee", f"{live}|[f=mpegts]{name}"]
        log.info("DVR %s: recording %s -> %s", rec["id"], rec["channel_id"], out)
        try:    # ffmpeg's own warnings/errors used to be thrown away; keep them to see why a recording ends
            logf = open(self.recordings_dir() / f"{rec['id']}.ffmpeg.log", "ab")
        except OSError:
            logf = None
        old = self._logs.pop(rec["id"], None)
        if old is not None:
            old.close()
        if logf is not None:
            self._logs[rec["id"]] = logf
        self._procs[rec["id"]] = self._popen(
            cmd, cwd=str(self.recordings_dir()), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=logf if logf is not None else subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def _close_log(self, rec_id: str, remove: bool = False) -> None:
        f = self._logs.pop(rec_id, None)
        if f is not None:
            f.close()
        if remove:
            (self.recordings_dir() / f"{rec_id}.ffmpeg.log").unlink(missing_ok=True)

    def _stop_recording(self, rec_id: str) -> None:
        proc = self._procs.pop(rec_id, None)
        if proc is None:
            self._close_log(rec_id)
            return
        try:
            proc.terminate()
            proc.wait(timeout=STOP_TIMEOUT)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        self._close_log(rec_id)

    def _remux(self, rec: dict) -> tuple[str, str | None, str | None]:
        """-> (status, file_path, error). Runs in a worker thread (see tick()) - ffmpeg -c copy is fast
        but not instant, and this must not block the event loop. The raw .ts parts are only deleted once
        the remux worked, so a failed one can still be rescued by hand."""
        # no part on disk: still let ffmpeg try the plain .ts, it reports the real error
        parts = self._part_paths(rec["id"]) or [self.recordings_dir() / f"{rec['id']}.ts"]
        mp4_path = recording_target_path(self.recordings_dir(), rec)
        mp4_path.parent.mkdir(parents=True, exist_ok=True)
        source = str(parts[0]) if len(parts) == 1 else "concat:" + "|".join(str(p) for p in parts)
        comment = f"{rec.get('channel_name') or rec['channel_id']} \u2013 {rec['title']}"
        cmd = [self.settings.ffmpeg, "-hide_banner", "-loglevel", "warning", "-y",
               "-fflags", "+genpts+discardcorrupt", "-i", source,
               "-c", "copy", "-metadata", f"comment={comment}", *media_tags(rec), str(mp4_path)]
        try:
            result = self._run(cmd, capture_output=True, timeout=REMUX_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as e:
            return "failed", None, str(e)
        big_enough = mp4_path.is_file() and mp4_path.stat().st_size >= MIN_OUTPUT_BYTES
        if result.returncode != 0:
            err = (result.stderr or b"").decode("utf-8", "replace")[-500:]
            if big_enough:      # damaged stretch in the recording, but most of it is there: keep it
                log.warning("DVR %s: remux ended with errors, keeping the partial file: %s", rec["id"], err)
                return "completed", str(mp4_path), "Teilweise besch\u00e4digt: " + err
            mp4_path.unlink(missing_ok=True)
            return "failed", None, err
        if not big_enough:
            mp4_path.unlink(missing_ok=True)
            for p in parts:
                p.unlink(missing_ok=True)
            return "failed", None, "Aufnahme ist leer (Quelle nicht erreichbar?)"
        for p in parts:
            p.unlink(missing_ok=True)
        self._close_log(rec["id"], remove=True)
        return "completed", str(mp4_path), None

    def live_playlist(self, rec: dict) -> str | None:
        """The HLS playlist of a running (or just finished) recording, None if there is none. Once ffmpeg is gone
        (it is stopped hard) the playlist gets its end marker here, so players don't wait for more."""
        path = self.live_dir(rec["id"]) / "index.m3u8"
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return None
        if rec["status"] not in ("warming", "recording") and "#EXT-X-ENDLIST" not in text:
            text = text.rstrip("\n") + "\n#EXT-X-ENDLIST\n"
        return text

    def _clean_live(self, now: int) -> None:
        """Live copies of recordings that ended more than LIVE_KEEP_S ago (or no longer exist) go."""
        try:
            dirs = list(self.recordings_dir().glob("*.live"))
        except OSError:
            return
        for d in dirs:
            rec = self.store.get_recording(d.name[:-len(".live")])
            if rec is None or (rec["status"] in ("completed", "failed") and now - rec["stop_ts"] > LIVE_KEEP_S):
                shutil.rmtree(d, ignore_errors=True)

    def record_stall(self, channel_id: str) -> int:
        """Count a relay stall on all recordings currently running on `channel_id`."""
        hits = 0
        for rec in self.store.recordings():
            if rec.get("status") == "recording" and rec.get("channel_id") == channel_id:
                self.store.update_recording(rec["id"], stalls=int(rec.get("stalls") or 0) + 1)
                hits += 1
        return hits

    async def tick(self) -> None:
        now = int(self._clock())
        if not getattr(self, "_ads_backfilled", False):
            self._ads_backfilled = True
            self.backfill_ads()
        if now - getattr(self, "_cleaned", 0) > 600:
            self._cleaned = now
            await asyncio.to_thread(self._clean_live, now)
        for rec in self.store.recordings():
            if rec["status"] == "remuxing" and rec["id"] not in self._remuxing:
                log.warning("DVR %s: was left in remuxing (app restarted), finishing it now", rec["id"])
                self._start_finish(rec)
                continue
            if rec["status"] not in ("scheduled", "warming", "recording"):
                continue
            proc = self._procs.get(rec["id"])
            if proc is not None:
                alive = proc.poll() is None
            else:      # recording without a known ffmpeg: the app was restarted meanwhile, nothing writes the file
                alive = False if rec["status"] == "recording" else None
            nxt = next_status(rec, now, process_alive=alive)
            if nxt is None:
                if rec["status"] == "warming":
                    await self._warm(rec)
                continue
            if nxt == "warming":
                self.store.update_recording(rec["id"], status="warming")
            elif nxt == "recording":
                self._start_recording(rec)
                self.store.update_recording(rec["id"], status="recording", stalls=0, restarts=0)
            elif nxt == "remuxing":
                if alive is False and now < rec["stop_ts"]:
                    self._restart(rec, proc, now)
                    continue
                self._stop_recording(rec["id"])
                self._start_finish(rec)

    def _start_finish(self, rec: dict) -> None:
        """Remux in its own task: a remux can take up to REMUX_TIMEOUT, and meanwhile the next tick must still
        start due recordings and restart dead ffmpegs. Marked as remuxing right away, so no tick starts it twice."""
        self._forget(rec["id"])
        self._remuxing.add(rec["id"])
        self.store.update_recording(rec["id"], status="remuxing")
        task = asyncio.create_task(self._finish(rec))
        self._finish_tasks.add(task)
        task.add_done_callback(self._finish_tasks.discard)

    async def settle(self) -> None:
        """Wait for the remuxes running now (tests, shutdown paths)."""
        while self._finish_tasks:
            await asyncio.gather(*list(self._finish_tasks), return_exceptions=True)

    def _restart(self, rec: dict, proc, now: int) -> None:
        """ffmpeg is gone before the end: a new part file, with growing pauses while the source keeps failing
        (a short outage must not use up the attempts; it keeps trying until the end of the recording)."""
        rec_id = rec["id"]
        if proc is not None:
            self._stop_recording(rec_id)        # reaps the dead process, closes its log
            started = self._part_started.get(rec_id)
            if started is not None and now - started >= RAN_FINE_S:
                self._quick_fails.pop(rec_id, None)
                self._retry_at.pop(rec_id, None)
        if now < self._retry_at.get(rec_id, 0):
            return                              # still pausing; the next tick looks again
        n = self._next_part(rec_id)
        fails = self._quick_fails[rec_id] = self._quick_fails.get(rec_id, 0) + 1
        self._retry_at[rec_id] = now + RESTART_PAUSES[min(fails, len(RESTART_PAUSES)) - 1]
        if proc is not None:
            log.warning("DVR %s: ffmpeg ended early (exit %s), restarting as part %d", rec_id, proc.poll(), n)
        else:
            log.warning("DVR %s: no ffmpeg after an app restart, continuing as part %d", rec_id, n)
        cur = self.store.get_recording(rec_id) or rec
        self.store.update_recording(rec_id, restarts=int(cur.get("restarts") or 0) + 1)
        self._start_recording(rec, part=n)

    async def _finish(self, rec: dict) -> None:
        """Join the parts into the MP4 (worker thread) and set the final status."""
        rec_id = rec["id"]
        try:
            status, path, error = await asyncio.to_thread(self._remux, rec)
        except Exception as e:      # must not leave it in "remuxing" for good
            log.exception("DVR %s: remux crashed", rec_id)
            status, path, error = "failed", None, str(e)
        finally:
            self._remuxing.discard(rec_id)
        if self.store.get_recording(rec_id) is None:
            return                  # cancelled while the remux ran
        if status == "completed" and path and self.store.get_setting("dvr_compress_hevc", False):
            cur = self.store.get_recording(rec_id) or {**rec, "status": status, "file_path": path}
            await asyncio.to_thread(self.compress_recording, {**cur, "status": status, "file_path": path})
        if status == "completed" and path and self.store.get_setting("dvr_detect_ads", True):
            self.store.update_recording(rec_id, status=status, file_path=path, error=error, ads_status="pending")
            self.schedule_ad_detection(rec_id)
        else:
            self.store.update_recording(rec_id, status=status, file_path=path, error=error)

    def backfill_ads(self) -> None:
        """Resume pending/interrupted ad scans on startup when enabled."""
        if not self.store.get_setting("dvr_detect_ads", True):
            return
        for rec in self.store.recordings():
            if rec.get("status") == "completed" and rec.get("file_path") and rec.get("ads_status") in (None, "", "pending", "running"):
                self.store.update_recording(rec["id"], ads_status="pending")
                self.schedule_ad_detection(rec["id"])

    def _same_show_completed(self, rec: dict) -> list[dict]:
        """Return completed sibling recordings of the same show, same season first."""
        if recording_kind(rec) != "show":
            return []
        sid = rec.get("series_id") or ""
        key = norm_key(rec.get("series_title") or rec.get("title") or "")
        if not sid and not key:
            return []
        cur_season = rec.get("season")
        sibs: list[dict] = []
        for r in self.store.recordings():
            if r["id"] == rec["id"] or r.get("status") != "completed" or not r.get("file_path"):
                continue
            if recording_kind(r) != "show":
                continue
            r_key = norm_key(r.get("series_title") or r.get("title") or "")
            if (sid and r.get("series_id") == sid) or (key and r_key == key):
                sibs.append(r)
        sibs.sort(key=lambda r: (0 if (cur_season is not None and r.get("season") == cur_season) else 1,
                                 -(r.get("start") or r.get("start_ts") or 0)))
        return sibs

    @staticmethod
    def _rec_timing(rec: dict) -> dict:
        start = rec.get("start") or 0
        stop = rec.get("stop") or 0
        ep_dur = float(stop - start) if stop > start else None
        return {
            "media_type": recording_kind(rec),
            "pad_start_s": float(rec.get("pad_start_min") or 0) * 60.0,
            "pad_end_s": float(rec.get("pad_end_min") or 0) * 60.0,
            "ep_dur": ep_dur,
        }

    def _detect_markers_sync(self, rec: dict, ads: list[dict], *, background: bool = True) -> dict[str, dict | None]:
        """Compute {preroll, intro, credits} using cached signals + sibling audio fingerprints."""
        path = rec.get("file_path")
        if not path or not Path(path).is_file():
            return {"preroll": None, "intro": None, "credits": None}
        signals = comskip.load_cached_signals(path)
        real_ffmpeg = self._run is subprocess.run
        if real_ffmpeg and (signals is None or (not signals.credits_visual and (signals.duration or 0.0) > 60.0)):
            try:
                signals = comskip.extract_recording_signals(
                    self.settings.ffmpeg, path, background=background,
                    force_refresh=(signals is not None),
                )
            except Exception as exc:
                log.debug("DVR %s: signal extraction failed: %s", rec["id"], exc)
        if signals is None:
            return {"preroll": None, "intro": None, "credits": None}

        timing = self._rec_timing(rec)
        target_fp: list[int] = []
        if timing["media_type"] == "show":
            if signals.audio_fp and signals.audio_fp_version == markers.AUDIO_FP_VERSION:
                target_fp = markers.decode_fp(signals.audio_fp)
            elif real_ffmpeg:
                try:
                    target_fp = markers.ensure_audio_fingerprint(
                        self.settings.ffmpeg, path, signals, background=background
                    )
                except Exception as exc:
                    log.debug("DVR %s: audio fingerprint failed: %s", rec["id"], exc)

        refs: list[dict] = []
        if timing["media_type"] == "show" and target_fp:
            for sib in self._same_show_completed(rec):
                if len(refs) >= 8:
                    break
                spath = sib.get("file_path")
                if not spath or not Path(spath).is_file():
                    continue
                ssig = comskip.load_cached_signals(spath)
                if ssig is None and real_ffmpeg:
                    try:
                        ssig = comskip.extract_recording_signals(
                            self.settings.ffmpeg, spath, background=background
                        )
                    except Exception:
                        continue
                if ssig is None or not ssig.duration:
                    continue
                sfp = (
                    markers.decode_fp(ssig.audio_fp)
                    if (ssig.audio_fp and ssig.audio_fp_version == markers.AUDIO_FP_VERSION)
                    else []
                )
                if not sfp and real_ffmpeg:
                    try:
                        sfp = markers.ensure_audio_fingerprint(
                            self.settings.ffmpeg, spath, ssig, background=background
                        )
                    except Exception:
                        continue
                if not sfp:
                    continue
                st = self._rec_timing(sib)
                refs.append({
                    "fp": sfp,
                    "duration": ssig.duration,
                    "pad_start_s": st["pad_start_s"],
                    "pad_end_s": st["pad_end_s"],
                    "ep_dur": st["ep_dur"],
                    "ads": sib.get("ads") or [],
                })

        return markers.detect_markers(
            signals,
            media_type=timing["media_type"],
            pad_start_s=timing["pad_start_s"],
            pad_end_s=timing["pad_end_s"],
            ep_dur=timing["ep_dur"],
            ads=ads,
            target_fp=target_fp,
            ref_episodes=refs,
        )

    def _backfill_show_siblings_sync(self, rec: dict, *, background: bool = True) -> int:
        """Re-match sibling episodes that were scanned before a second episode existed."""
        updated = 0
        for sib in self._same_show_completed(rec):
            if sib.get("intro") is not None and sib.get("credits") is not None:
                continue
            spath = sib.get("file_path")
            if not spath or not Path(spath).is_file():
                continue
            ssig = comskip.load_cached_signals(spath)
            if ssig is None or not ssig.audio_fp:
                continue
            res = self._detect_markers_sync(sib, sib.get("ads") or [], background=background)
            if res["intro"] != sib.get("intro") or res["credits"] != sib.get("credits") or res["preroll"] != sib.get("preroll"):
                self.store.update_recording(
                    sib["id"],
                    preroll=res["preroll"],
                    intro=res["intro"],
                    credits=res["credits"],
                    markers_status="done",
                )
                updated += 1
        return updated

    async def detect_ads_for(self, rec_id: str, *, background: bool = True) -> list[dict]:
        """Run commercial + intro/credits/preroll detection in the background for a completed recording."""
        rec = self.store.get_recording(rec_id)
        if not rec or rec.get("status") != "completed" or not rec.get("file_path"):
            return []
        if not Path(rec["file_path"]).is_file():
            log.warning("DVR %s: ad detection skipped (file missing: %s)", rec_id, rec["file_path"])
            self.store.update_recording(rec_id, ads_status="failed")
            return []
        try:
            async with self._ad_lock:
                self.store.update_recording(rec_id, ads_status="running")
                t0 = time.monotonic()
                log.info("DVR %s: starting ad detection (%s, %s)", rec_id,
                         rec.get("sub_title") or rec.get("title") or "", "bg" if background else "manual")
                run_arg = None if self._run is subprocess.run else self._run
                ads = await asyncio.to_thread(comskip.detect_ads, self.settings.ffmpeg, rec["file_path"],
                                              run=run_arg, background=background,
                                              force_refresh=(not background))
                elapsed = time.monotonic() - t0
                self.store.update_recording(rec_id, ads_status="done", ads=ads)
                log.info("DVR %s: ad detection done in %.1fs (%d ad break(s))", rec_id, elapsed, len(ads))

                if self.store.get_setting("dvr_detect_markers", True):
                    try:
                        fresh = self.store.get_recording(rec_id) or rec
                        m = await asyncio.to_thread(self._detect_markers_sync, fresh, ads, background=background)
                        self.store.update_recording(
                            rec_id,
                            preroll=m["preroll"],
                            intro=m["intro"],
                            credits=m["credits"],
                            markers_status="done",
                        )
                        if recording_kind(fresh) == "show":
                            n_sib = await asyncio.to_thread(self._backfill_show_siblings_sync, fresh, background=background)
                            if n_sib:
                                log.info("DVR %s: backfilled markers for %d sibling episode(s)", rec_id, n_sib)
                    except Exception as me:
                        log.warning("DVR %s: marker detection failed: %s", rec_id, me)
                        self.store.update_recording(rec_id, markers_status="failed")
            return ads
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("DVR %s: ad detection failed: %s", rec_id, e)
            self.store.update_recording(rec_id, ads_status="failed")
            return []

    async def detect_markers_for_show(self, show_key: str) -> int:
        """Re-run intro/credits/preroll detection for all completed episodes of a show."""
        eps = [
            r for r in self.store.recordings()
            if r.get("status") == "completed"
            and r.get("file_path")
            and recording_kind(r) == "show"
            and norm_key(r.get("series_title") or r.get("title") or "") == show_key
        ]
        if not eps:
            return 0
        count = 0
        async with self._ad_lock:
            for r in eps:
                try:
                    m = await asyncio.to_thread(self._detect_markers_sync, r, r.get("ads") or [], background=False)
                    self.store.update_recording(
                        r["id"],
                        preroll=m["preroll"],
                        intro=m["intro"],
                        credits=m["credits"],
                        markers_status="done",
                    )
                    count += 1
                except Exception as exc:
                    log.warning("DVR %s: show marker scan failed: %s", r["id"], exc)
                    self.store.update_recording(r["id"], markers_status="failed")
        return count

    def schedule_ad_detection(self, rec_id: str, *, background: bool = True) -> None:
        task = asyncio.create_task(self.detect_ads_for(rec_id, background=background))
        self._ad_tasks.add(task)
        task.add_done_callback(self._ad_tasks.discard)

    def cancel(self, rec_id: str) -> bool:
        """Stop/remove a recording, whatever state it's in. True if it existed."""
        rec = self.store.get_recording(rec_id)
        if rec is None:
            return False
        self._stop_recording(rec_id)
        self._forget(rec_id)
        path = rec.get("file_path")
        if path:
            p = Path(path)
            p.unlink(missing_ok=True)
            comskip.signals_cache_path(p).unlink(missing_ok=True)
            _prune_empty_dirs(p.parent, self.recordings_dir())
        shutil.rmtree(self.live_dir(rec_id), ignore_errors=True)
        self.store.remove_recording(rec_id)
        return True

    def retag_and_move(self, rec: dict, *, retag: bool = True) -> dict:
        """Move a completed recording into Shows/Movies/Other with readable Plex filename and update its MP4 tags."""
        rec_id = rec["id"]
        old_str = rec.get("file_path")
        if rec.get("status") != "completed" or not old_str:
            return {"moved": False, "retagged": False, "path": old_str, "error": None}
        old_path = Path(old_str)
        if not old_path.is_file():
            return {"moved": False, "retagged": False, "path": old_str, "error": "file missing"}
        base = self.recordings_dir()
        target = recording_target_path(base, rec, current=old_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        same_path = old_path.resolve() == target.resolve()
        retagged = False
        err = None

        if retag:
            tmp = target.with_name(f".{rec_id}.retag.mp4")
            comment = f"{rec.get('channel_name') or rec['channel_id']} \u2013 {rec['title']}"
            cmd = [self.settings.ffmpeg, "-hide_banner", "-loglevel", "warning", "-y",
                   "-i", str(old_path), "-c", "copy", "-map", "0", "-map_metadata", "-1",
                   "-metadata", f"comment={comment}", *media_tags(rec), str(tmp)]
            try:
                res = self._run(cmd, capture_output=True, timeout=REMUX_TIMEOUT)
                if res.returncode == 0 and tmp.is_file() and tmp.stat().st_size >= MIN_OUTPUT_BYTES:
                    os.replace(tmp, target)
                    if not same_path:
                        old_path.unlink(missing_ok=True)
                    retagged = True
                else:
                    tmp.unlink(missing_ok=True)
                    err = (res.stderr or b"").decode("utf-8", "replace")[-200:] or "retag failed"
            except (OSError, subprocess.TimeoutExpired) as e:
                tmp.unlink(missing_ok=True)
                err = str(e)

        if not retagged and not same_path:
            shutil.move(str(old_path), str(target))

        if not same_path:
            old_sig = comskip.signals_cache_path(old_path)
            if old_sig.is_file():
                shutil.move(str(old_sig), str(comskip.signals_cache_path(target)))
            _prune_empty_dirs(old_path.parent, base)
            self.store.update_recording(rec_id, file_path=str(target))

        return {"moved": not same_path, "retagged": retagged, "path": str(target), "error": err}

    def organize_all(self, *, retag: bool = True) -> dict:
        """Organize and re-tag all completed recordings into Shows / Movies / Other."""
        total = moved = retagged = errors = 0
        for rec in self.store.recordings():
            if rec.get("status") != "completed" or not rec.get("file_path"):
                continue
            if not Path(rec["file_path"]).is_file():
                continue
            total += 1
            r = self.retag_and_move(rec, retag=retag)
            if r["moved"]:
                moved += 1
            if r["retagged"]:
                retagged += 1
            if r["error"]:
                errors += 1
        return {"total": total, "moved": moved, "retagged": retagged, "errors": errors}

    def _probe_vcodec(self, path: Path) -> str:
        if self._run is not subprocess.run:
            return ""
        ff = Path(self.settings.ffmpeg)
        ffprobe = str(ff.with_name(ff.name.replace("ffmpeg", "ffprobe"))) if "ffmpeg" in ff.name.lower() else "ffprobe"
        try:
            res = self._run([ffprobe, "-v", "error", "-select_streams", "v:0",
                             "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(path)],
                            capture_output=True, timeout=15)
            return (res.stdout or b"").decode("utf-8", "replace").strip().lower()
        except Exception:
            return ""

    def compress_recording(self, rec: dict) -> dict:
        """Re-encode a completed recording to HEVC (NVENC cq 24, libx265 fallback) if not already HEVC."""
        rec_id = rec["id"]
        path_str = rec.get("file_path")
        if rec.get("status") != "completed" or not path_str:
            return {"compressed": False, "skipped": True, "saved_bytes": 0, "error": None}
        path = Path(path_str)
        if not path.is_file():
            return {"compressed": False, "skipped": True, "saved_bytes": 0, "error": "file missing"}
        if rec.get("video_codec") == "hevc" or self._probe_vcodec(path) == "hevc":
            self.store.update_recording(rec_id, video_codec="hevc")
            return {"compressed": False, "skipped": True, "saved_bytes": 0, "error": None}

        old_size = path.stat().st_size
        tmp = path.with_name(f".{rec_id}.hevc.mp4")
        encoders = (
            ["-c:v", "hevc_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "24", "-b:v", "0"],
            ["-c:v", "libx265", "-crf", "24", "-preset", "medium"],
        )
        err = None
        for vargs in encoders:
            cmd = [self.settings.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                   "-i", str(path), "-map", "0:v:0", "-map", "0:a:0?", *vargs,
                   "-c:a", "copy", "-movflags", "+faststart", "-map_metadata", "0", str(tmp)]
            try:
                res = self._run(cmd, capture_output=True, timeout=COMPRESS_TIMEOUT)
            except (OSError, subprocess.TimeoutExpired) as e:
                tmp.unlink(missing_ok=True)
                err = str(e)
                continue
            if res.returncode == 0 and tmp.is_file() and tmp.stat().st_size >= MIN_OUTPUT_BYTES:
                new_size = tmp.stat().st_size
                if new_size < old_size:
                    os.replace(tmp, path)
                    self.store.update_recording(rec_id, video_codec="hevc")
                    log.info("DVR %s: compressed %s -> %s MB", rec_id, round(old_size / 1e6, 1), round(new_size / 1e6, 1))
                    return {"compressed": True, "skipped": False, "saved_bytes": old_size - new_size, "error": None}
                tmp.unlink(missing_ok=True)
                self.store.update_recording(rec_id, video_codec="hevc")
                return {"compressed": False, "skipped": True, "saved_bytes": 0, "error": None}
            tmp.unlink(missing_ok=True)
            err = (res.stderr or b"").decode("utf-8", "replace")[-200:] or "compress failed"
        return {"compressed": False, "skipped": False, "saved_bytes": 0, "error": err}

    def start_compress_all(self) -> dict:
        """Start background HEVC compression of all completed recordings not yet encoded as HEVC."""
        if self._compress_task is not None and not self._compress_task.done():
            return dict(self.compress_state)
        targets = [r for r in self.store.recordings()
                   if r.get("status") == "completed" and r.get("file_path") and Path(r["file_path"]).is_file()]
        self.compress_state = {"running": True, "total": len(targets), "done": 0,
                               "compressed": 0, "skipped": 0, "errors": 0, "saved_bytes": 0}

        async def _run_all():
            try:
                for rec in targets:
                    cur = self.store.get_recording(rec["id"])
                    if cur is None:
                        self.compress_state["done"] += 1
                        self.compress_state["skipped"] += 1
                        continue
                    res = await asyncio.to_thread(self.compress_recording, cur)
                    self.compress_state["done"] += 1
                    if res["compressed"]:
                        self.compress_state["compressed"] += 1
                        self.compress_state["saved_bytes"] += res["saved_bytes"]
                    elif res["skipped"]:
                        self.compress_state["skipped"] += 1
                    else:
                        self.compress_state["errors"] += 1
            finally:
                self.compress_state["running"] = False

        self._compress_task = asyncio.create_task(_run_all())
        return dict(self.compress_state)

    def storage_status(self, *, warn_bytes: int = DISK_WARN_BYTES, crit_bytes: int = DISK_CRIT_BYTES) -> dict:
        """Free/total space for the active DVR directory and any other drives holding recordings."""
        candidates: list[Path] = [self.recordings_dir()]
        for rec in self.store.recordings():
            fp = rec.get("file_path")
            if fp:
                candidates.append(Path(fp))

        seen_devs: set[tuple[int, str]] = set()
        drives: list[dict] = []
        for idx, p in enumerate(candidates):
            existing = _existing_ancestor(p)
            if existing is None:
                continue
            try:
                st = os.stat(existing)
                usage = shutil.disk_usage(existing)
            except OSError:
                continue
            label = _drive_label(existing)
            key = (st.st_dev, label.upper() if st.st_dev == 0 else "")
            if key in seen_devs:
                continue
            seen_devs.add(key)
            if usage.free < crit_bytes:
                level = "critical"
            elif usage.free < warn_bytes:
                level = "low"
            else:
                level = "ok"
            drives.append({
                "drive": label,
                "path": str(p),
                "active": idx == 0,
                "total_bytes": usage.total,
                "used_bytes": usage.used,
                "free_bytes": usage.free,
                "free_gb": round(usage.free / (1024**3), 1),
                "total_gb": round(usage.total / (1024**3), 1),
                "used_pct": round(usage.used / usage.total * 100, 1) if usage.total else 0.0,
                "level": level,
            })

        warnings = [d for d in drives if d["level"] in ("low", "critical")]
        overall = "critical" if any(d["level"] == "critical" for d in warnings) else ("low" if warnings else "ok")
        return {"drives": drives, "warnings": warnings, "level": overall}

    def shutdown(self) -> None:
        for t in [*self._ad_tasks, *self._finish_tasks]:
            t.cancel()      # an interrupted remux stays "remuxing" and is finished after the next start
        for rec_id in list(self._procs):
            self._stop_recording(rec_id)
