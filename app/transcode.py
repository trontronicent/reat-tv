from __future__ import annotations

import http.server
import logging
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from app.logsetup import mask
from app.playlist import Channel
from app.proxy import DEFAULT_UA

# key -> (display name, ffmpeg codec, extra options)
logger = logging.getLogger("transcode")
ENCODERS = {
    "nvenc": ("NVIDIA NVENC", "h264_nvenc", ["-preset", "p4"]),
    "qsv": ("Intel QuickSync", "h264_qsv", ["-preset", "veryfast"]),
    "amf": ("AMD AMF", "h264_amf", []),
    "cpu": ("CPU (x264)", "libx264", ["-preset", "veryfast", "-tune", "zerolatency"]),
}
# Job key: channel id, with profile when scaling ("<id>-lanczos1080h264"); each profile has its own ffmpeg
CID_RE = re.compile(r"^[0-9a-f]{12}(-[a-z0-9]{1,24})?$")
HEVC_CODECS = {"nvenc": ("hevc_nvenc", ["-preset", "p4"]), "qsv": ("hevc_qsv", ["-preset", "veryfast"]),
               "amf": ("hevc_amf", [])}  # no entry (CPU): H.264, x265 is too slow for live
NAME_RE = re.compile(r"^[\w.\-]+$")
FMP4_SPLIT = "fmp4split"   # fMP4 with audio and video as separate renditions (see hls_args)
SPLIT_VIDEO_PLAYLIST = "media0.m3u8"


def detect_encoders(ffmpeg: str, run=subprocess.run) -> list[dict]:
    found = []
    for key, (label, codec, _extra) in ENCODERS.items():
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
               "color=c=black:s=256x256:d=0.2", "-c:v", codec, "-f", "null", "-"]
        try:
            r = run(cmd, capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if r.returncode == 0:
            found.append({"id": key, "label": label})
    return found


def job_key(cid: str, profile: str = "") -> str:
    return f"{cid}-{profile}" if profile else cid


def codec_args(encoder: str, family: str = "h264") -> tuple[str, list[str]]:
    _label, codec, extra = ENCODERS[encoder]
    if family == "hevc" and encoder in HEVC_CODECS:
        return HEVC_CODECS[encoder]
    return codec, extra


def hls_args(outdir: Path | str, hls_time: int = 2, fmt: str = "mpegts") -> list[str]:
    """A keyframe every two seconds, HLS with a resilient live window (the upscaling encoder uses this too)."""
    list_size = "10" if hls_time >= 4 else "15"
    base = [
        "-g", "50", "-force_key_frames", f"expr:gte(t,n_forced*{hls_time})", "-flags", "+cgop",
        "-f", "hls", "-hls_time", str(hls_time), "-hls_list_size", list_size,
        "-hls_flags", "delete_segments+independent_segments",
    ]
    ext = "ts"
    if fmt in ("fmp4", FMP4_SPLIT):
        base += ["-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init.mp4"]
        ext = "m4s"
    if fmt == FMP4_SPLIT:
        # Audio and video as separate renditions: index.m3u8 becomes the master playlist, media0/media1.m3u8 the
        # video/audio playlists (init_0/init_1.mp4, seg0_/seg1_*.m4s). The Cast receiver puts a muxed fMP4 into one
        # SourceBuffer in MSE 'sequence' mode; the slightly different A/V segment ends then leave gaps it seeks over
        # every few seconds (measured on the Xiaomi box: 19 seeks/min muxed, 1 split).
        base += ["-var_stream_map", "v:0,agroup:aud a:0,agroup:aud,default:yes", "-master_pl_name", "index.m3u8"]
        if isinstance(outdir, str) and outdir.startswith(("http://", "https://")):
            url = outdir.rstrip("/")
            return [*base, "-method", "PUT", "-hls_segment_filename", f"{url}/seg%v_%05d.m4s", f"{url}/media%v.m3u8"]
        p = Path(outdir)
        return [*base, "-hls_segment_filename", str(p / "seg%v_%05d.m4s"), str(p / "media%v.m3u8")]
    if isinstance(outdir, str) and outdir.startswith(("http://", "https://")):
        url = outdir.rstrip("/")
        return [*base, "-method", "PUT", "-hls_segment_filename", f"{url}/seg%05d.{ext}", f"{url}/index.m3u8"]
    p = Path(outdir)
    return [*base, "-hls_segment_filename", str(p / f"seg%05d.{ext}"), str(p / "index.m3u8")]


def scale_args(spec) -> list[str]:
    """Filter chain and fixed bitrate when upscaling (without a fixed rate the encoder mangles the larger image)."""
    k = spec.kbit
    return ["-vf", spec.vf, "-b:v", f"{k}k", "-maxrate", f"{int(k * 1.25)}k", "-bufsize", f"{k * 2}k"]


def build_cmd(ffmpeg: str, channel: Channel, encoder: str, outdir: Path | str, spec=None, hls_time: int = 2,
              fmt: str = "mpegts", video_index: int | None = None) -> list[str]:
    """`video_index`: the best level of a master playlist when there is no spec (e.g. the fallback after a failed
    pipeline); a spec brings its own."""
    codec, extra = codec_args(encoder, spec.codec if spec else "h264")
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostdin",
           "-user_agent", channel.user_agent or DEFAULT_UA]
    if channel.referrer:
        cmd += ["-referer", channel.referrer]
    cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
            "-rw_timeout", "10000000", "-i", channel.url]
    audio = []
    if channel.is_dash:
        # DASH delivers each quality level as its own stream, 0:v:0 would be the smallest: ffmpeg picks the best itself
        # (and only loads the chosen levels). There the audio often starts seconds after the video: pad with silence,
        # otherwise the first segments have no sound and hls.js never creates an audio buffer (bufferAppendError).
        audio = ["-af", "aresample=async=1:first_pts=0"]
    else:
        # The best level of a master playlist (0:v:0 would be the smallest, depending on the list)
        best = spec.video_index if spec and spec.video_index is not None else video_index
        vmap = f"0:v:{best}" if best is not None else "0:v:0?"
        cmd += ["-map", vmap, "-map", "0:a:0?"]
    if spec:
        cmd += scale_args(spec)
    cmd += ["-c:v", codec, *extra, "-pix_fmt", "yuv420p",
            *audio, "-c:a", "aac", "-b:a", "128k", "-ac", "2", *hls_args(outdir, hls_time, fmt)]
    return cmd


def build_ts_cmd(ffmpeg: str, channel: Channel, spec=None, encoder: str = "nvenc") -> list[str]:
    """Source unchanged (no re-encoding) as MPEG-TS on stdout: this is how Plex expects streams from a tuner.
    No encoder, so barely any load and start within 1 to 3 s; Plex transcodes itself if needed."""
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
           "-user_agent", channel.user_agent or DEFAULT_UA]
    if channel.referrer:
        cmd += ["-referer", channel.referrer]
    # short analysis and no pre-buffering: faster first byte (DASH opens all levels, which otherwise costs seconds)
    cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
            "-rw_timeout", "10000000",
            "-analyzeduration", "1000000", "-probesize", "500000",
            "-fflags", "+genpts+discardcorrupt+nobuffer", "-i", channel.url]
    if not channel.is_dash:  # with DASH ffmpeg picks the best level itself (0:v:0 would be the smallest)
        vmap = f"0:v:{spec.video_index}" if spec and spec.video_index is not None else "0:v:0?"
        cmd += ["-map", vmap, "-map", "0:a:0?"]
    if spec is None:
        return [*cmd, "-c", "copy", "-f", "mpegts", "-mpegts_flags", "+resend_headers", "pipe:1"]
    codec, extra = codec_args(encoder, spec.codec)  # upscaled: re-encode video, leave audio unchanged
    return [*cmd, *scale_args(spec), "-c:v", codec, *extra, "-pix_fmt", "yuv420p", "-g", "50", "-c:a", "copy", "-f", "mpegts", "-mpegts_flags", "+resend_headers", "pipe:1"]


URI_ATTR = re.compile(r'URI="([\w.\-]+)"')


def rewrite_tx_playlist(text: str, cid: str) -> str:  # cid = job key
    """Job playlist for the client: absolute /tx/ addresses, live start a few seconds behind the edge.
    Works for media playlists and for the master playlist of a split job (no #EXTINF there, so no EXT-X-START)."""
    out, has_start = [], "#EXT-X-START:" in text
    for line in text.splitlines():
        s = line.strip()
        if not has_start and s.startswith("#EXTINF:"):
            out.append("#EXT-X-START:TIME-OFFSET=-6.0")
            has_start = True
        if s.startswith(("#EXT-X-MAP:", "#EXT-X-MEDIA:")) and URI_ATTR.search(s):
            out.append(URI_ATTR.sub(lambda m: f'URI="/tx/{cid}/{m[1]}"', line))
        else:
            out.append(f"/tx/{cid}/{s}" if s and not s.startswith("#") else line)
    return "\n".join(out) + "\n"


MAX_SEGMENTS = 36


def _read_body(handler: http.server.BaseHTTPRequestHandler) -> bytes:
    te = handler.headers.get("Transfer-Encoding", "")
    if "chunked" in te.lower():
        buf = bytearray()
        while True:
            line = handler.rfile.readline()
            if not line:
                break
            size = int(line.split(b";", 1)[0].strip() or b"0", 16)
            if size == 0:
                handler.rfile.readline()
                break
            buf.extend(handler.rfile.read(size))
            handler.rfile.readline()
        return bytes(buf)
    cl = int(handler.headers.get("Content-Length") or 0)
    return handler.rfile.read(cl) if cl > 0 else b""


class _HlsSink(http.server.ThreadingHTTPServer):
    """Local HTTP endpoint so ffmpeg can write HLS playlists and segments straight into RAM."""
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, manager: TranscodeManager):
        self.manager = manager

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_PUT(self):
                parts = self.path.lstrip("/").split("/")
                data = _read_body(self)
                if len(parts) == 3:
                    key, gen_s, name = parts
                    try:
                        manager._put(key, int(gen_s), name, data)
                    except ValueError:
                        pass
                self.send_response(200)
                self.end_headers()

            def do_DELETE(self):
                parts = self.path.lstrip("/").split("/")
                if len(parts) == 3:
                    key, gen_s, name = parts
                    try:
                        manager._delete(key, int(gen_s), name)
                    except ValueError:
                        pass
                self.send_response(200)
                self.end_headers()

            def log_message(self, format, *args):
                pass

            def log_error(self, format, *args):
                logger.warning("HLS sink: " + format, *args)

        super().__init__(("127.0.0.1", 0), Handler)
        self.port = self.server_address[1]
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.shutdown()
        self.server_close()


@dataclass
class _Job:
    proc: object
    dir: Path
    encoder: str
    last: float
    log: object
    ai: bool = False
    started: float = 0.0
    gen: int = 0
    playlist: str | None = None
    segments: dict[str, bytes] = field(default_factory=dict)
    fmt: str = "mpegts"
    playlists: dict[str, str] = field(default_factory=dict)
    last_output: float = 0.0


class TranscodeManager:
    def __init__(self, ffmpeg: str, work_dir: Path | str, idle_seconds: int = 30,
                 popen=subprocess.Popen, clock=time.monotonic, ai_launch=None, in_memory: bool = True, hls_time: int = 2,
                 origin=None, stale_seconds: float | None = None):
        self.ffmpeg = ffmpeg
        self.work_dir = Path(work_dir)
        self.idle_seconds = idle_seconds
        self._popen = popen
        self._ai_launch = ai_launch      # (channel, encoder, spec, dir, log) -> process; for the "Hochwertig" tier
        self._clock = clock
        self._in_memory = in_memory
        self.hls_time = hls_time
        self.stale_seconds = float(stale_seconds) if stale_seconds is not None else max(20.0, hls_time * 8.0)
        self._origin = origin
        self._jobs: dict[str, _Job] = {}
        self._lock = threading.RLock()
        self._sink: _HlsSink | None = None
        self._gen = 0

    def _ensure_sink(self) -> str:
        if self._sink is None:
            self._sink = _HlsSink(self)
        return f"http://127.0.0.1:{self._sink.port}"

    def _put(self, key: str, gen: int, name: str, data: bytes) -> None:
        if not NAME_RE.match(name):
            return
        with self._lock:
            job = self._jobs.get(key)
            if not job or job.gen != gen:
                return
            job.last_output = self._clock()
            if name.endswith(".m3u8"):
                text = data.decode("utf-8", errors="replace")
                job.playlists[name] = text
                if name == "index.m3u8":
                    job.playlist = text
            else:
                job.segments[name] = data
                limit = MAX_SEGMENTS * (2 if job.fmt == FMP4_SPLIT else 1)   # (split: video and audio segments)
                while len(job.segments) > limit:
                    victim = next((k for k in job.segments if not k.startswith("init")), None)
                    if victim is None:
                        break
                    del job.segments[victim]

    def _delete(self, key: str, gen: int, name: str) -> None:
        # Keep recently rolled-off segments in RAM until FIFO eviction in _put() (MAX_SEGMENTS)
        # so Wi-Fi clients that fall slightly behind still get 200 OK instead of 404.
        return

    def _is_stale(self, job: _Job, now: float) -> bool:
        """True if an in-memory job has stopped writing segments/playlists (e.g. deadlocked on ENOMEM)."""
        if not self._in_memory:
            return False
        if job.playlists or job.segments:
            return (now - job.last_output) > self.stale_seconds
        return (now - job.started) > max(self.stale_seconds, 60.0)

    def _job_alive(self, job: _Job, now: float | None = None) -> bool:
        if job.proc.poll() is not None:
            return False
        if now is None:
            now = self._clock()
        return not self._is_stale(job, now)

    def ensure(self, channel: Channel, encoder: str, spec=None, profile: str = "", fmt: str = "mpegts",
               video_index: int | None = None) -> None:
        key = job_key(channel.id, profile)
        with self._lock:
            now = self._clock()
            job = self._jobs.get(key)
            if job and job.encoder == encoder and job.fmt == fmt and self._job_alive(job, now):
                job.last = now
                return
            if job:
                if job.proc.poll() is None and self._is_stale(job, now):
                    logger.warning("Job %s stalled (no output for %.0fs), restarting", key, now - job.last_output)
                self._kill(key)
            d = self.work_dir / key
            shutil.rmtree(d, ignore_errors=True)
            d.mkdir(parents=True)
            log = open(d / "ffmpeg.log", "wb")  # noqa: SIM115 (stays open as long as the job runs)
            self._gen += 1
            gen = self._gen
            target: Path | str = f"{self._ensure_sink()}/{key}/{gen}" if self._in_memory else d
            src_ch, src_spec = self._origin.acquire(channel, spec) if self._origin is not None else (channel, spec)
            custom = bool(src_spec and (src_spec.ai or src_spec.pipe) and self._ai_launch)
            ai = bool(custom and src_spec.ai)
            if custom:
                proc = self._ai_launch(src_ch, encoder, src_spec, target, log, fmt=fmt)
            else:
                vi = video_index if src_ch is channel else None     # (the index belongs to the channel's own source)
                cmd = build_cmd(self.ffmpeg, src_ch, encoder, target, src_spec, self.hls_time, fmt, video_index=vi)
                logger.debug("ffmpeg: %s", mask(" ".join(cmd)))
                proc = self._popen(cmd,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            now = self._clock()
            self._jobs[key] = _Job(proc, d, encoder, now, log, ai, now, gen, fmt=fmt, last_output=now)
            logger.info("Job %s started (%s, %s)", key, channel.name, encoder)

    def running(self) -> list[str]:
        """Job keys of all running ffmpeg jobs (channel id, with profile when upscaling)."""
        with self._lock:
            now = self._clock()
            return [k for k, j in self._jobs.items() if self._job_alive(j, now)]

    def jobs(self) -> list[dict]:
        """Running jobs for the dashboard: {key, encoder, age}."""
        with self._lock:
            now = self._clock()
            return [{"key": k, "encoder": j.encoder, "age": round(now - j.started)} for k, j in self._jobs.items() if self._job_alive(j, now)]

    def ai_count(self) -> int:
        """How many streams are currently running through the model."""
        with self._lock:
            now = self._clock()
            return sum(1 for j in self._jobs.values() if j.ai and self._job_alive(j, now))

    def touch(self, cid: str) -> None:
        job = self._jobs.get(cid)
        if job:
            job.last = self._clock()
        if self._origin is not None:
            self._origin.touch(cid[:12])

    def is_alive(self, cid: str) -> bool:
        job = self._jobs.get(cid)
        return bool(job and self._job_alive(job))

    @staticmethod
    def _job_text(job: _Job, name: str) -> str | None:
        if name in job.playlists:
            return job.playlists[name]
        try:
            return (job.dir / name).read_text(encoding="utf-8")
        except OSError:
            return None

    def read_playlist(self, cid: str) -> str | None:
        """The media playlist that shows how far the job is (for split jobs: the video playlist), once it lists
        segments. What the client gets is entry_playlist()."""
        with self._lock:
            job = self._jobs.get(cid)
            if not job:
                return None
            self.touch(cid)
            name = SPLIT_VIDEO_PLAYLIST if job.fmt == FMP4_SPLIT else "index.m3u8"
        text = self._job_text(job, name)
        return text if text and (".ts" in text or ".m4s" in text) else None

    def entry_playlist(self, cid: str) -> str | None:
        """What a client opens: the media playlist, or for split jobs the master playlist (index.m3u8)."""
        with self._lock:
            job = self._jobs.get(cid)
            if not job:
                return None
            if job.fmt != FMP4_SPLIT:
                return self.read_playlist(cid)
            if self.read_playlist(cid) is None:
                return None
        text = self._job_text(job, "index.m3u8")
        return text if text and "#EXT-X-STREAM-INF" in text else None

    def log_tail(self, cid: str, n: int = 400) -> str:
        job = self._jobs.get(cid)
        if not job:
            return ""
        try:
            job.log.flush()
            return (job.dir / "ffmpeg.log").read_text(encoding="utf-8", errors="replace")[-n:]
        except OSError:
            return ""

    def read_file(self, cid: str, name: str) -> bytes | None:
        if not CID_RE.match(cid) or not NAME_RE.match(name):
            return None
        with self._lock:
            job = self._jobs.get(cid)
            if not job:
                return None
            if name in job.playlists:
                return job.playlists[name].encode("utf-8")
            data = job.segments.get(name)
            if data is not None:
                return data
            p = job.dir / name
        try:
            return p.read_bytes() if p.is_file() else None
        except OSError:
            return None

    def file_path(self, cid: str, name: str) -> Path | None:
        if not CID_RE.match(cid) or not NAME_RE.match(name):
            return None
        job = self._jobs.get(cid)
        if not job:
            return None
        p = job.dir / name
        return p if p.is_file() else None

    def _kill(self, cid: str) -> None:
        job = self._jobs.pop(cid, None)
        if not job:
            return
        try:
            job.proc.terminate()
            job.proc.wait(timeout=5)
        except Exception:
            try:
                job.proc.kill()
            except Exception:
                pass
        try:
            job.log.close()
        except Exception:
            pass
        shutil.rmtree(job.dir, ignore_errors=True)

    def reap(self) -> None:
        with self._lock:
            now = self._clock()
            for cid, j in list(self._jobs.items()):
                if now - j.last > self.idle_seconds:
                    self._kill(cid)
                elif j.proc.poll() is not None:
                    logger.info("Job %s exited (rc=%s), cleaning up", cid, j.proc.poll())
                    self._kill(cid)
                elif self._is_stale(j, now):
                    logger.warning("Job %s stalled (no output for %.0fs), killing for recovery", cid, now - j.last_output)
                    self._kill(cid)

    def stop_channel(self, cid: str) -> None:
        """Stop all jobs of this channel (every profile)."""
        with self._lock:
            for key in [k for k in self._jobs if k == cid or k.startswith(cid + "-")]:
                self._kill(key)

    def stop_all(self) -> None:
        with self._lock:
            for cid in list(self._jobs):
                self._kill(cid)
            sink, self._sink = self._sink, None
        if sink is not None:
            sink.close()
