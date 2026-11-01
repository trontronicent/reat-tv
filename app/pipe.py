"""Die Pipeline für "Übergangsbild: immer": Decoder -> (Modell) -> Mischpult -> Encoder.

    ffmpeg (entzerren, skalieren, roh) --Pipe--> [srworker.py] --Pipe--> mixer.py --Pipe--> ffmpeg (kodieren)
    Ton: ffmpeg --TCP--> mixer.py --TCP--> ffmpeg

Das Mischpult gibt in Echtzeit ein gleichbleibendes Format aus und zeigt das Logo, solange der Sender nicht stabil kommt.
Es startet Decoder (und Modell) selbst und startet sie neu, wenn sie hängen oder enden: Encoder und Strom laufen weiter.
Der Encoder schreibt entweder HLS in einen Ordner (Box, Browser) oder MPEG-TS auf stdout (Plex).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path

from app.logsetup import mask
from app.playlist import Channel
from app.proxy import DEFAULT_UA
from app.sr import NO_WINDOW, Pipeline, free_port, is_listening, worker_cmd
from app.transcode import codec_args, hls_args

logger = logging.getLogger("pipeline")

MIXER = Path(__file__).with_name("mixer.py")


def decode_cmd(ffmpeg: str, ch: Channel, spec, port: int) -> list[str]:
    """Quelle -> rohe Bilder auf stdout (feste Bildrate, Zeit ab 0), Ton als s16le an das Mischpult.
    Mit Modell (spec.ai) in RGB und kleiner Größe, sonst gleich in der Ausgabegröße als yuv420p."""
    ow, oh = spec.out_size
    if spec.ai:
        sw, sh = spec.src_size
        size, pix = f"scale={sw}:{sh}:flags=lanczos", "rgb24"
    else:
        size, pix = f"scale={ow}:{oh}:flags=lanczos", "yuv420p"
    vf = f"yadif=mode=0:deint=interlaced,{size},setsar=1,format={pix},setpts=PTS-STARTPTS"
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-user_agent", ch.user_agent or DEFAULT_UA]
    if ch.referrer:
        cmd += ["-referer", ch.referrer]
    cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5", "-i", ch.url]
    vmap = f"0:v:{spec.video_index}" if spec.video_index is not None else "0:v:0?"
    cmd += ["-map", vmap, "-vf", vf, "-fps_mode", "cfr", "-r", f"{spec.fps:g}", "-f", "rawvideo", "-pix_fmt", pix, "pipe:1"]
    cmd += ["-map", "0:a:0?", "-af", "aresample=async=1:first_pts=0", "-ac", "2", "-ar", "48000", "-f", "s16le",
            f"tcp://127.0.0.1:{port}"]
    return cmd


def mixer_cmd(spec, slate_file: Path, audio_in: int, audio_out: int, decoder: list[str],
              worker: list[str] | None = None) -> list[str]:
    ow, oh = spec.out_size
    cmd = [sys.executable, str(MIXER), "--size", f"{ow}x{oh}", "--fps", f"{spec.fps:g}", "--slate", str(slate_file),
           "--audio-in", str(audio_in), "--audio-out", str(audio_out), "--decoder", json.dumps(decoder)]
    return [*cmd, "--worker", json.dumps(worker)] if worker else cmd


def encode_cmd(ffmpeg: str, encoder: str, spec, outdir: Path | None, audio_port: int) -> list[str]:
    """Rohe Bilder (stdin) und rohen Ton (TCP) -> HLS in `outdir`, oder MPEG-TS auf stdout (outdir None)."""
    ow, oh = spec.out_size
    codec, extra = codec_args(encoder, spec.codec)
    k = spec.kbit
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostdin",
           # erst der Anschluss (das Mischpult verbindet sich sofort), dann das Video; umgekehrt verklemmt sich der Start
           "-f", "s16le", "-ar", "48000", "-ac", "2", "-i", f"tcp://127.0.0.1:{audio_port}?listen=1&listen_timeout=20000",
           "-f", "rawvideo", "-pix_fmt", "yuv420p", "-video_size", f"{ow}x{oh}", "-framerate", f"{spec.fps:g}", "-i", "pipe:0",
           "-map", "1:v:0", "-map", "0:a:0",
           "-c:v", codec, *extra, "-b:v", f"{k}k", "-maxrate", f"{int(k * 1.25)}k", "-bufsize", f"{k * 2}k",
           "-pix_fmt", "yuv420p", "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
           "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2"]
    if outdir is not None:
        return cmd + hls_args(outdir)
    return [*cmd, "-g", str(max(2, round(spec.fps * 2))), "-f", "mpegts", "-mpegts_flags", "+resend_headers", "-muxdelay", "0", "-muxpreload", "0", "-flush_packets", "1", "pipe:1"]


def launch(cfg, ffmpeg: str, ch: Channel, encoder: str, spec, outdir: Path | None, log, slate_file: Path,
           popen=subprocess.Popen, is_listening=is_listening, sleep=time.sleep) -> Pipeline:
    """Startet Encoder (lauscht) und Mischpult (lauscht, verbindet, startet dann Decoder und bei Bedarf das Modell selbst).
    `cfg` ist die Modell-Umgebung (nur nötig, wenn spec.ai)."""
    port_enc, port_mix = free_port(), free_port()
    logger.debug("Pipeline %s: Decoder %s", ch.name, mask(" ".join(decode_cmd(ffmpeg, ch, spec, port_mix))))
    r_mix, w_mix = os.pipe()               # Mischpult -> Encoder
    procs: list = []
    out = subprocess.PIPE if outdir is None else subprocess.DEVNULL
    try:
        enc = popen(encode_cmd(ffmpeg, encoder, spec, outdir, port_enc), stdin=r_mix, stdout=out, stderr=log,
                    creationflags=NO_WINDOW)
        procs.insert(0, enc)
        for _ in range(100):
            if is_listening(port_enc) or enc.poll() is not None:
                break
            sleep(0.05)
        mix = popen(mixer_cmd(spec, slate_file, port_mix, port_enc, decode_cmd(ffmpeg, ch, spec, port_mix),
                              worker_cmd(cfg, spec) if spec.ai else None),
                    stdin=subprocess.DEVNULL, stdout=w_mix, stderr=log, creationflags=NO_WINDOW)
        procs.insert(0, mix)
        for _ in range(100):
            if is_listening(port_mix) or mix.poll() is not None:
                break
            sleep(0.05)
    except BaseException:
        for p in procs:
            try:
                p.kill()
            except OSError:
                pass
        raise
    finally:
        for fd in (r_mix, w_mix):
            try:
                os.close(fd)
            except OSError:
                pass
    return Pipeline(procs)


def open_log(path: Path, limit: int = 5_000_000):
    """Protokoll zum Anhängen. Das Mischpult schreibt alle 10 s eine Zeile: über `limit` fängt es neu an (eine alte Runde bleibt)."""
    try:
        if path.stat().st_size > limit:
            os.replace(path, path.with_suffix(".old.log"))
    except OSError:
        pass
    return open(path, "ab")


def ts_stream(ffmpeg: str, encoder, cfg, slate_file, workdir: Path, chunk: int = 65536, popen=subprocess.Popen):
    """Wie plex.ffmpeg_ts_stream, aber über die Pipeline: Async-Generator mit MPEG-TS (erst Logo, dann der Sender)."""
    async def stream(ch: Channel, spec) -> AsyncIterator[bytes]:
        log = open_log(workdir / "pipe-plex.log")
        pipeline = await asyncio.to_thread(launch, cfg, ffmpeg, ch, encoder() if callable(encoder) else encoder, spec, None, log,
                                           slate_file(spec), popen=popen)
        try:
            while True:
                data = await asyncio.to_thread(pipeline.encoder.stdout.read1, chunk)
                if not data:
                    return
                yield data
        finally:
            pipeline.kill()
            await asyncio.to_thread(pipeline.wait)
            log.close()
    return stream
