from __future__ import annotations

import logging
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from app.logsetup import mask
from app.playlist import Channel
from app.proxy import DEFAULT_UA

# key -> (Anzeigename, ffmpeg-Codec, zusätzliche Optionen)
logger = logging.getLogger("transcode")
ENCODERS = {
    "nvenc": ("NVIDIA NVENC", "h264_nvenc", ["-preset", "p4"]),
    "qsv": ("Intel QuickSync", "h264_qsv", ["-preset", "veryfast"]),
    "amf": ("AMD AMF", "h264_amf", []),
    "cpu": ("CPU (x264)", "libx264", ["-preset", "veryfast", "-tune", "zerolatency"]),
}
# Job-Schlüssel: Sender-Id, bei Skalierung mit Profil ("<id>-lanczos1080h264"); jedes Profil hat seinen eigenen ffmpeg
CID_RE = re.compile(r"^[0-9a-f]{12}(-[a-z0-9]{1,24})?$")
HEVC_CODECS = {"nvenc": ("hevc_nvenc", ["-preset", "p4"]), "qsv": ("hevc_qsv", ["-preset", "veryfast"]),
               "amf": ("hevc_amf", [])}  # ohne Eintrag (CPU): H.264, x265 ist für Live zu langsam
NAME_RE = re.compile(r"^[\w.\-]+$")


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


def hls_args(outdir: Path) -> list[str]:
    """Alle zwei Sekunden ein Schlüsselbild, HLS mit kurzer Liste (auch der Encoder der Hochrechnung nutzt das)."""
    return ["-g", "50", "-force_key_frames", "expr:gte(t,n_forced*2)",
            "-f", "hls", "-hls_time", "2", "-hls_list_size", "6",
            "-hls_flags", "delete_segments+independent_segments",
            "-hls_segment_filename", str(outdir / "seg%05d.ts"), str(outdir / "index.m3u8")]


def scale_args(spec) -> list[str]:
    """Filterkette und feste Bitrate, wenn hochskaliert wird (ohne feste Rate zerdrückt der Encoder das größere Bild)."""
    k = spec.kbit
    return ["-vf", spec.vf, "-b:v", f"{k}k", "-maxrate", f"{int(k * 1.25)}k", "-bufsize", f"{k * 2}k"]


def build_cmd(ffmpeg: str, channel: Channel, encoder: str, outdir: Path, spec=None) -> list[str]:
    codec, extra = codec_args(encoder, spec.codec if spec else "h264")
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostdin",
           "-user_agent", channel.user_agent or DEFAULT_UA]
    if channel.referrer:
        cmd += ["-referer", channel.referrer]
    cmd += ["-i", channel.url]
    audio = []
    if channel.is_dash:
        # DASH liefert jede Qualitätsstufe als eigenen Stream, 0:v:0 wäre die kleinste: ffmpeg wählt selbst die beste
        # (und lädt nur die gewählten Stufen). Das Audio beginnt dort oft Sekunden nach dem Video: mit Stille auffüllen,
        # sonst haben die ersten Segmente keinen Ton und hls.js legt keinen Audio-Puffer an (bufferAppendError).
        audio = ["-af", "aresample=async=1:first_pts=0"]
    else:
        # Mit Skalierung: die beste Stufe eines Master-Playlists (0:v:0 wäre je nach Liste die kleinste)
        vmap = f"0:v:{spec.video_index}" if spec and spec.video_index is not None else "0:v:0?"
        cmd += ["-map", vmap, "-map", "0:a:0?"]
    if spec:
        cmd += scale_args(spec)
    cmd += ["-c:v", codec, *extra, "-pix_fmt", "yuv420p",
            *audio, "-c:a", "aac", "-b:a", "128k", "-ac", "2", *hls_args(outdir)]
    return cmd


def build_ts_cmd(ffmpeg: str, channel: Channel, spec=None, encoder: str = "nvenc") -> list[str]:
    """Quelle unverändert (ohne Neukodieren) als MPEG-TS auf stdout: so erwartet Plex Streams von einem Tuner.
    Kein Encoder, daher kaum Last und Start nach 1 bis 3 s; Plex transkodiert bei Bedarf selbst."""
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
           "-user_agent", channel.user_agent or DEFAULT_UA]
    if channel.referrer:
        cmd += ["-referer", channel.referrer]
    # kurze Analyse und kein Vorpuffern: schneller erstes Byte (DASH öffnet alle Stufen, das kostet sonst Sekunden)
    cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
            "-analyzeduration", "1000000", "-probesize", "500000",
            "-fflags", "+genpts+discardcorrupt+nobuffer", "-i", channel.url]
    if not channel.is_dash:  # bei DASH wählt ffmpeg selbst die beste Stufe (0:v:0 wäre die kleinste)
        vmap = f"0:v:{spec.video_index}" if spec and spec.video_index is not None else "0:v:0?"
        cmd += ["-map", vmap, "-map", "0:a:0?"]
    if spec is None:
        return [*cmd, "-c", "copy", "-f", "mpegts", "-mpegts_flags", "+resend_headers", "pipe:1"]
    codec, extra = codec_args(encoder, spec.codec)  # hochgerechnet: Video neu kodieren, Audio unverändert
    return [*cmd, *scale_args(spec), "-c:v", codec, *extra, "-pix_fmt", "yuv420p", "-g", "50", "-c:a", "copy", "-f", "mpegts", "-mpegts_flags", "+resend_headers", "pipe:1"]


def rewrite_tx_playlist(text: str, cid: str) -> str:  # cid = Job-Schlüssel
    out = []
    for line in text.splitlines():
        s = line.strip()
        out.append(f"/tx/{cid}/{s}" if s and not s.startswith("#") else line)
    return "\n".join(out) + "\n"


@dataclass
class _Job:
    proc: object
    dir: Path
    encoder: str
    last: float
    log: object
    ai: bool = False
    started: float = 0.0


class TranscodeManager:
    def __init__(self, ffmpeg: str, work_dir: Path | str, idle_seconds: int = 30,
                 popen=subprocess.Popen, clock=time.monotonic, ai_launch=None):
        self.ffmpeg = ffmpeg
        self.work_dir = Path(work_dir)
        self.idle_seconds = idle_seconds
        self._popen = popen
        self._ai_launch = ai_launch      # (Sender, Encoder, Spec, Ordner, Log) -> Prozess; für die Stufe "Hochwertig"
        self._clock = clock
        self._jobs: dict[str, _Job] = {}
        self._lock = threading.RLock()

    def ensure(self, channel: Channel, encoder: str, spec=None, profile: str = "") -> None:
        key = job_key(channel.id, profile)
        with self._lock:
            job = self._jobs.get(key)
            if job and job.encoder == encoder and job.proc.poll() is None:
                job.last = self._clock()
                return
            if job:
                self._kill(key)
            d = self.work_dir / key
            shutil.rmtree(d, ignore_errors=True)
            d.mkdir(parents=True)
            log = open(d / "ffmpeg.log", "wb")  # noqa: SIM115 (bleibt offen, solange der Job läuft)
            custom = bool(spec and (spec.ai or spec.pipe) and self._ai_launch)
            ai = bool(custom and spec.ai)
            if custom:
                proc = self._ai_launch(channel, encoder, spec, d, log)
            else:
                logger.debug("ffmpeg: %s", mask(" ".join(build_cmd(self.ffmpeg, channel, encoder, d, spec))))
                proc = self._popen(build_cmd(self.ffmpeg, channel, encoder, d, spec),
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self._jobs[key] = _Job(proc, d, encoder, self._clock(), log, ai, self._clock())
            logger.info("Job %s started (%s, %s)", key, channel.name, encoder)

    def running(self) -> list[str]:
        """Job-Schlüssel aller laufenden ffmpeg-Jobs (Sender-Id, bei Hochrechnung mit Profil)."""
        with self._lock:
            return [k for k, j in self._jobs.items() if j.proc.poll() is None]

    def jobs(self) -> list[dict]:
        """Laufende Jobs fürs Dashboard: {key, encoder, age}."""
        with self._lock:
            now = self._clock()
            return [{"key": k, "encoder": j.encoder, "age": round(now - j.started)} for k, j in self._jobs.items() if j.proc.poll() is None]

    def ai_count(self) -> int:
        """Wie viele Streams laufen gerade durchs Modell."""
        with self._lock:
            return sum(1 for j in self._jobs.values() if j.ai and j.proc.poll() is None)

    def touch(self, cid: str) -> None:
        job = self._jobs.get(cid)
        if job:
            job.last = self._clock()

    def is_alive(self, cid: str) -> bool:
        job = self._jobs.get(cid)
        return bool(job and job.proc.poll() is None)

    def read_playlist(self, cid: str) -> str | None:
        job = self._jobs.get(cid)
        if not job:
            return None
        self.touch(cid)
        try:
            text = (job.dir / "index.m3u8").read_text(encoding="utf-8")
        except OSError:
            return None
        return text if ".ts" in text else None

    def log_tail(self, cid: str, n: int = 400) -> str:
        job = self._jobs.get(cid)
        if not job:
            return ""
        try:
            job.log.flush()
            return (job.dir / "ffmpeg.log").read_text(encoding="utf-8", errors="replace")[-n:]
        except OSError:
            return ""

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
            for cid in [c for c, j in self._jobs.items() if now - j.last > self.idle_seconds]:
                self._kill(cid)

    def stop_channel(self, cid: str) -> None:
        """Alle Jobs dieses Senders beenden (jedes Profil)."""
        with self._lock:
            for key in [k for k in self._jobs if k == cid or k.startswith(cid + "-")]:
                self._kill(key)

    def stop_all(self) -> None:
        with self._lock:
            for cid in list(self._jobs):
                self._kill(cid)
