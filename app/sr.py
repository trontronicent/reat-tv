"""High-quality upscaling with Real-ESRGAN: three processes chained together.

    ffmpeg (deinterlace, square up pixels, RGB) --pipe--> srworker.py (model on the GPU)
        --pipe--> ffmpeg (encode, HLS)         Audio: comes from the first ffmpeg via a local TCP port

Both sides start at time 0 and the video runs at a fixed frame rate, so picture and sound stay in sync.
The Python environment with PyTorch and the model come from IPTV_SR_PYTHON and IPTV_SR_MODEL; if they're missing or
the self-test fails, the "high quality" tier isn't available and Lanczos is used instead.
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
MAX_STREAMS = 2            # this many streams through the model at once; more fall back to Lanczos


@dataclass(frozen=True)
class SrConfig:
    python: str
    model: str


def config_from(python: str, model: str) -> SrConfig | None:
    return SrConfig(python, model) if python and model and Path(python).is_file() and Path(model).is_file() else None


def selftest(cfg: SrConfig, run=subprocess.run, timeout: float = 90.0) -> bool:
    """Loads the model and processes a test image. This takes a few seconds (PyTorch), so not in the request path."""
    try:
        r = run([cfg.python, str(WORKER), "--model", cfg.model, "--selftest"], capture_output=True, timeout=timeout,
                creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0 and b"ok" in (r.stdout or b"")


def decode_cmd(ffmpeg: str, ch: Channel, spec, port: int) -> list[str]:
    """Source -> raw RGB frames on stdout (fixed frame rate, time from 0) and audio as AAC in MPEG-TS to the local port."""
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


def encode_cmd(ffmpeg: str, encoder: str, spec, outdir: Path | str, port: int) -> list[str]:
    """Frames from the model (yuv420p) plus audio from the decoder -> HLS. Audio is only passed through."""
    ow, oh = spec.out_size
    codec, extra = codec_args(encoder, spec.codec)
    k = spec.kbit
    return [ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostdin",
            # Order matters: the port first (the decoder connects right away), then the video from the model.
            # The other way around, the encoder would wait for frames that only arrive once it has opened the port.
            "-analyzeduration", "1000000", "-probesize", "500000",
            "-f", "mpegts", "-i", f"tcp://127.0.0.1:{port}?listen=1&listen_timeout=20000",
            "-f", "rawvideo", "-pix_fmt", "yuv420p", "-video_size", f"{ow}x{oh}", "-framerate", f"{spec.fps:g}", "-i", "pipe:0",
            "-map", "1:v:0", "-map", "0:a:0?",
            "-c:v", codec, *extra, "-b:v", f"{k}k", "-maxrate", f"{int(k * 1.25)}k", "-bufsize", f"{k * 2}k",
            "-pix_fmt", "yuv420p", "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
            "-color_range", "tv", "-c:a", "copy", *hls_args(outdir)]


PORTS = (20000, 32000)                 # local ports for audio: below the ranges used for outgoing connections


def free_port() -> int:
    """A free port outside the range used for outgoing connections. Windows hands those out sequentially (bind to 0):
    by the time ffmpeg or the mixer start listening, any random outgoing connection could already have taken it."""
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
    """Is someone already listening on the port? (Our own bind attempt then fails; a connection attempt would use up
    the one connection a listener allows.)"""
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return True
        return False


class Pipeline:
    """The three processes as one: lives as long as the encoder lives; if one part dies, everything goes down."""

    def __init__(self, procs: list):
        self.procs = procs          # in data-flow order: decoder, model, encoder

    @property
    def encoder(self):
        return self.procs[-1]

    def poll(self):
        rc = self.encoder.poll()
        if rc is not None:
            return rc
        for p in self.procs[:-1]:
            if p.poll() not in (None, 0):   # decoder or model crashed: nothing more will come without them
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


def launch(cfg: SrConfig, ffmpeg: str, ch: Channel, encoder: str, spec, outdir: Path | str, log, popen=subprocess.Popen,
           is_listening=is_listening, sleep=time.sleep) -> Pipeline:
    port = free_port()
    r1, w1 = os.pipe()          # decoder -> model
    r2, w2 = os.pipe()          # model -> encoder
    procs: list = []
    try:
        enc = popen(encode_cmd(ffmpeg, encoder, spec, outdir, port), stdin=r2, stdout=subprocess.DEVNULL, stderr=log,
                    creationflags=NO_WINDOW)
        procs.insert(0, enc)
        for _ in range(100):    # the encoder must be listening on the port before the decoder connects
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
        for fd in (r1, w1, r2, w2):   # the child processes have their own copies; leaving ends open here would keep the pipes alive
            try:
                os.close(fd)
            except OSError:
                pass
    return Pipeline(procs)
