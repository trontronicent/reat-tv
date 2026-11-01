"""Hochwertiges Hochrechnen mit Real-ESRGAN: drei Prozesse hintereinander.

    ffmpeg (entzerren, auf quadratische Pixel bringen, RGB) --Pipe--> srworker.py (Modell auf der Grafikkarte)
        --Pipe--> ffmpeg (kodieren, HLS)         Ton: kommt aus dem ersten ffmpeg über einen lokalen TCP-Anschluss

Beide Seiten starten bei Zeit 0 und das Video läuft mit fester Bildrate, so bleiben Bild und Ton im Takt.
Die Python-Umgebung mit PyTorch und das Modell kommen aus IPTV_SR_PYTHON und IPTV_SR_MODEL; fehlen sie oder schlägt
der Selbsttest fehl, ist die Stufe "Hochwertig" nicht verfügbar und es wird Lanczos genommen.
"""
from __future__ import annotations

import os
import random
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from app.playlist import Channel
from app.proxy import DEFAULT_UA
from app.transcode import codec_args, hls_args

WORKER = Path(__file__).with_name("srworker.py")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
MAX_STREAMS = 2            # so viele Streams gleichzeitig durchs Modell; weitere fallen auf Lanczos zurück


@dataclass(frozen=True)
class SrConfig:
    python: str
    model: str


def config_from(python: str, model: str) -> SrConfig | None:
    return SrConfig(python, model) if python and model and Path(python).is_file() and Path(model).is_file() else None


def selftest(cfg: SrConfig, run=subprocess.run, timeout: float = 90.0) -> bool:
    """Lädt das Modell und rechnet ein Testbild. Das dauert ein paar Sekunden (PyTorch), also nicht im Anfragepfad."""
    try:
        r = run([cfg.python, str(WORKER), "--model", cfg.model, "--selftest"], capture_output=True, timeout=timeout,
                creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0 and b"ok" in (r.stdout or b"")


def decode_cmd(ffmpeg: str, ch: Channel, spec, port: int) -> list[str]:
    """Quelle -> rohe RGB-Bilder auf stdout (feste Bildrate, Zeit ab 0) und Ton als AAC in MPEG-TS an den lokalen Anschluss."""
    sw, sh = spec.src_size
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-user_agent", ch.user_agent or DEFAULT_UA]
    if ch.referrer:
        cmd += ["-referer", ch.referrer]
    cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5", "-i", ch.url]
    vmap = f"0:v:{spec.video_index}" if spec.video_index is not None else "0:v:0?"
    vf = (f"yadif=mode=0:deint=interlaced,scale={sw}:{sh}:flags=lanczos,setsar=1,format=rgb24,setpts=PTS-STARTPTS")
    cmd += ["-map", vmap, "-vf", vf, "-fps_mode", "cfr", "-r", f"{spec.fps:g}", "-f", "rawvideo", "pipe:1"]
    cmd += ["-map", "0:a:0?", "-af", "aresample=async=1:first_pts=0", "-c:a", "aac", "-b:a", "128k", "-ac", "2",
            "-f", "mpegts", f"tcp://127.0.0.1:{port}"]
    return cmd


def worker_cmd(cfg: SrConfig, spec) -> list[str]:
    sw, sh = spec.src_size
    ow, oh = spec.out_size
    return [cfg.python, str(WORKER), "--model", cfg.model, "--in", f"{sw}x{sh}", "--out", f"{ow}x{oh}"]


def encode_cmd(ffmpeg: str, encoder: str, spec, outdir: Path, port: int) -> list[str]:
    """Bilder vom Modell (yuv420p) plus Ton vom Decoder -> HLS. Ton wird nur durchgereicht."""
    ow, oh = spec.out_size
    codec, extra = codec_args(encoder, spec.codec)
    k = spec.kbit
    return [ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostdin",
            # Reihenfolge ist wichtig: erst der Anschluss (der Decoder verbindet sich sofort), dann das Video aus dem Modell.
            # Umgekehrt wartete der Encoder auf Bilder, die erst kommen, wenn er den Anschluss geöffnet hat.
            "-analyzeduration", "1000000", "-probesize", "500000",
            "-f", "mpegts", "-i", f"tcp://127.0.0.1:{port}?listen=1&listen_timeout=20000",
            "-f", "rawvideo", "-pix_fmt", "yuv420p", "-video_size", f"{ow}x{oh}", "-framerate", f"{spec.fps:g}", "-i", "pipe:0",
            "-map", "1:v:0", "-map", "0:a:0?",
            "-c:v", codec, *extra, "-b:v", f"{k}k", "-maxrate", f"{int(k * 1.25)}k", "-bufsize", f"{k * 2}k",
            "-pix_fmt", "yuv420p", "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
            "-color_range", "tv", "-c:a", "copy", *hls_args(outdir)]


PORTS = (20000, 32000)                 # lokale Anschlüsse für den Ton: unterhalb der Bereiche für ausgehende Verbindungen


def free_port() -> int:
    """Ein freier Anschluss außerhalb des Bereichs für ausgehende Verbindungen. Aus diesem Bereich (bind auf 0) verteilt
    Windows der Reihe nach: bis ffmpeg oder das Mischpult lauschen, hätte eine beliebige Verbindung ihn schon belegt."""
    for _ in range(200):
        port = random.randrange(*PORTS)
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
        return port
    raise OSError("kein freier Anschluss")


def is_listening(port: int) -> bool:
    """Hört schon jemand auf dem Anschluss? (Eigener Bindeversuch scheitert dann; ein Verbindungsversuch würde den
    einzigen erlaubten Client verbrauchen.)"""
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return True
        return False


class Pipeline:
    """Die drei Prozesse als einer: lebt, solange der Encoder lebt; bricht ein Teil weg, geht alles aus."""

    def __init__(self, procs: list):
        self.procs = procs          # in Datenrichtung: Decoder, Modell, Encoder

    @property
    def encoder(self):
        return self.procs[-1]

    def poll(self):
        rc = self.encoder.poll()
        if rc is not None:
            return rc
        for p in self.procs[:-1]:
            if p.poll() not in (None, 0):   # Decoder oder Modell abgestürzt: ohne sie kommt nichts mehr
                self.terminate()
                return p.poll()
        return None

    def terminate(self):
        for p in reversed(self.procs):
            try:
                p.terminate()
            except OSError:
                pass

    def wait(self, timeout=None):
        for p in self.procs:
            p.wait(timeout=timeout)

    def kill(self):
        for p in self.procs:
            try:
                p.kill()
            except OSError:
                pass


def launch(cfg: SrConfig, ffmpeg: str, ch: Channel, encoder: str, spec, outdir: Path, log, popen=subprocess.Popen,
           is_listening=is_listening, sleep=time.sleep) -> Pipeline:
    port = free_port()
    r1, w1 = os.pipe()          # Decoder -> Modell
    r2, w2 = os.pipe()          # Modell -> Encoder
    procs: list = []
    try:
        enc = popen(encode_cmd(ffmpeg, encoder, spec, outdir, port), stdin=r2, stdout=subprocess.DEVNULL, stderr=log,
                    creationflags=NO_WINDOW)
        procs.insert(0, enc)
        for _ in range(100):    # der Encoder muss auf dem Anschluss lauschen, bevor der Decoder verbindet
            if is_listening(port) or enc.poll() is not None:
                break
            sleep(0.05)
        mod = popen(worker_cmd(cfg, spec), stdin=r1, stdout=w2, stderr=log, creationflags=NO_WINDOW)
        procs.insert(0, mod)
        dec = popen(decode_cmd(ffmpeg, ch, spec, port), stdin=subprocess.DEVNULL, stdout=w1, stderr=log,
                    creationflags=NO_WINDOW)
        procs.insert(0, dec)
    except BaseException:
        for p in procs:
            try:
                p.kill()
            except OSError:
                pass
        raise
    finally:
        for fd in (r1, w1, r2, w2):   # die Kindprozesse haben ihre Kopien; hier offen gelassene Enden hielten die Pipes auf
            try:
                os.close(fd)
            except OSError:
                pass
    return Pipeline(procs)
