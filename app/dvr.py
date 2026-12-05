"""DVR: schedule a channel recording (from the guide or picked manually) and run it to completion.

A recording is recorded through the app's own relay URL (the same `/stream/<id>.m3u8` a browser or the
cast box uses) rather than hitting the source directly: that gets the existing prefetch/slate/
discontinuity handling in `app/relay.py` for free, and needs no changes there. See
docs/superpowers/specs/2026-11-04-dvr-recording-design.md for the full design.
"""
from __future__ import annotations

import asyncio
import logging
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import httpx

from app import comskip, markers
from app.metadata import norm_key, recording_kind

log = logging.getLogger("dvr")

WARMUP_SECONDS = 60          # the relay must be past its slate/ramp-up phase at least this long before recording starts
MIN_OUTPUT_BYTES = 100_000   # a remuxed file smaller than this means the source never really delivered anything
STOP_TIMEOUT = 10            # seconds to let ffmpeg end gracefully before killing it
DEFAULT_PAD_MIN = 5          # default pre/post padding (minutes) for scheduled recordings
REMUX_TIMEOUT = 120
MAX_RESTARTS = 5             # how often a dead recording ffmpeg is restarted (into a new part file) before giving up
LIVE_SEGMENT_S = 4           # HLS segment length of the "watch while recording" copy
LIVE_KEEP_S = 2 * 3600       # the live copy stays this long after the recording ended (someone may still watch it)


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


def media_tags(rec: dict) -> list[str]:
    """MP4 tags (iTunes style, read by Plex, Kodi, VLC) for a series episode: show, season, episode, episode title."""
    if not rec.get("series_id"):
        return []
    tags = {"show": rec.get("series_title") or rec.get("title"), "network": rec.get("channel_name"),
            "title": rec.get("sub_title") or rec.get("ep_label") or rec.get("title"),
            "season_number": rec.get("season"), "episode_sort": rec.get("episode"),
            "episode_id": rec.get("ep_label"), "description": (rec.get("desc") or "")[:1000],
            "genre": rec.get("category"), "date": rec.get("year")}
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
        self._restarts: dict[str, int] = {}     # recording id -> how often its ffmpeg was restarted
        self._ad_lock = asyncio.Lock()
        self._ad_tasks: set[asyncio.Task] = set()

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
        cands = [d / f"{rec_id}.ts", *[d / f"{rec_id}.part{i}.ts" for i in range(1, MAX_RESTARTS + 1)]]
        return [p for p in cands if p.is_file()]

    def live_dir(self, rec_id: str) -> Path:
        return self.recordings_dir() / f"{rec_id}.live"

    def _start_recording(self, rec: dict, part: int = 0) -> None:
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
        mp4_path = self.recordings_dir() / f"{rec['id']}.mp4"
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

    async def tick(self) -> None:
        now = int(self._clock())
        if not getattr(self, "_ads_backfilled", False):
            self._ads_backfilled = True
            self.backfill_ads()
        if now - getattr(self, "_cleaned", 0) > 600:
            self._cleaned = now
            await asyncio.to_thread(self._clean_live, now)
        for rec in self.store.recordings():
            if rec["status"] not in ("scheduled", "warming", "recording"):
                continue
            proc = self._procs.get(rec["id"])
            alive = proc.poll() is None if proc is not None else None
            nxt = next_status(rec, now, process_alive=alive)
            if nxt is None:
                if rec["status"] == "warming":
                    await self._warm(rec)
                continue
            if nxt == "warming":
                self.store.update_recording(rec["id"], status="warming")
            elif nxt == "recording":
                self._start_recording(rec)
                self.store.update_recording(rec["id"], status="recording")
            elif nxt == "remuxing":
                if alive is False and now < rec["stop_ts"] and self._restarts.get(rec["id"], 0) < MAX_RESTARTS:
                    n = self._restarts[rec["id"]] = self._restarts.get(rec["id"], 0) + 1
                    log.warning("DVR %s: ffmpeg ended early (exit %s), restarting as part %d",
                                rec["id"], proc.poll(), n)
                    self._stop_recording(rec["id"])
                    self._start_recording(rec, part=n)
                    continue
                self._stop_recording(rec["id"])
                self._restarts.pop(rec["id"], None)
                self.store.update_recording(rec["id"], status="remuxing")
                status, path, error = await asyncio.to_thread(self._remux, rec)
                if status == "completed" and path and self.store.get_setting("dvr_detect_ads", True):
                    self.store.update_recording(rec["id"], status=status, file_path=path, error=error, ads_status="pending")
                    self.schedule_ad_detection(rec["id"])
                else:
                    self.store.update_recording(rec["id"], status=status, file_path=path, error=error)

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
        path = rec.get("file_path")
        if path:
            Path(path).unlink(missing_ok=True)
            comskip.signals_cache_path(path).unlink(missing_ok=True)
        shutil.rmtree(self.live_dir(rec_id), ignore_errors=True)
        self.store.remove_recording(rec_id)
        return True

    def shutdown(self) -> None:
        for t in list(self._ad_tasks):
            t.cancel()
        for rec_id in list(self._procs):
            self._stop_recording(rec_id)
