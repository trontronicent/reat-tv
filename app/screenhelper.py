"""PC screen for viewers: the desktop and the sound you hear as one MPEG-TS stream for the Reat TV app.

Runs in the logged-in user's session, not in the server: the server task lives in Windows session 0, where
neither Desktop Duplication (ddagrab) nor WASAPI loopback can see the user's desktop or audio. The server
proxies /screen.ts on port 8200 to this helper on 127.0.0.1:8202, so nothing new is exposed on the network.

Opt-in: nothing is captured unless this helper runs (scripts/screen-helper.ps1) and a client is connected.
One viewer at a time; ffmpeg and the audio capture stop when the viewer leaves.

    venv\\Scripts\\pythonw.exe -m app.screenhelper
"""
from __future__ import annotations

import logging
import os
import shutil
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = 8202
RATE = 48000
CHUNK_S = 0.02                 # the pacer feeds ffmpeg 20 ms of audio at a time
MAX_AUDIO_BACKLOG_S = 0.25     # more captured audio than this waiting: drop the oldest (keeps the sound in sync)
WIDTH, HEIGHT, FPS = 1920, 1080, 60   # what the TV behind the box supports at most (its HDMI modes)
VIDEO_BITRATE = "12M"
STALL_S = 15       # no stream data for this long: end it (ffmpeg stalled, e.g. 2026-12-01 held the lock for 3 h)
TAKEOVER_S = 5     # a new viewer may replace a stream that delivered nothing for this long

ROOT = Path(__file__).resolve().parent.parent
log = logging.getLogger("screen")


def find_ffmpeg() -> str:
    env = os.environ.get("IPTV_FFMPEG")
    if env and Path(env).exists():
        return env
    found = shutil.which("ffmpeg")
    if found:
        return found
    winget = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
    for exe in sorted(winget.glob("Gyan.FFmpeg*/**/bin/ffmpeg.exe"), reverse=True):
        return str(exe)
    raise FileNotFoundError("ffmpeg not found")


def video_encoder() -> list[str]:
    """x264 on the CPU by default: it leaves the GPU alone, so a game running at the same time can't be hit.
    (The first NVENC tests coincided with NVIDIA driver resets that crashed a game.) REATTV_SCREEN_ENCODER=nvenc
    switches to the GPU encoder."""
    if os.environ.get("REATTV_SCREEN_ENCODER", "").lower() == "nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p4", "-tune", "ll", "-rc", "cbr", "-bf", "0", "-forced-idr", "1",
                "-profile:v", "high"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency", "-profile:v", "high",
            "-x264-params", "nal-hrd=cbr:force-cfr=1"]


def ffmpeg_args(ffmpeg: str, channels: int) -> list[str]:
    """Audio from stdin (raw PCM, paced to the wall clock), the desktop via ddagrab, encoded as H.264. Short
    GOPs with an IDR each, so a viewer can join at any time. Scaling runs on the CPU: scale_d3d11 fails on
    ddagrab's frames in this ffmpeg build (8.1, "Failed to configure output pad"); 4K to 1080p at 60 fps is
    real time on this machine."""
    grab = f"ddagrab=output_idx=0:framerate={FPS}:draw_mouse=1"
    scale = f"hwdownload,format=bgra,scale={WIDTH}:{HEIGHT}:flags=bilinear,format=nv12"
    return [
        ffmpeg, "-hide_banner", "-loglevel", "warning",
        "-thread_queue_size", "1024", "-f", "s16le", "-ar", str(RATE), "-ac", str(channels), "-i", "pipe:0",
        "-f", "lavfi", "-i", grab,
        "-map", "1:v", "-map", "0:a",
        "-vf", scale,
        *video_encoder(),
        "-b:v", VIDEO_BITRATE, "-maxrate", VIDEO_BITRATE, "-bufsize", VIDEO_BITRATE, "-g", str(FPS * 2),
        "-af", "aresample=async=1", "-c:a", "aac", "-b:a", "192k", "-ac", "2",
        "-f", "mpegts", "-muxdelay", "0", "-muxpreload", "0", "-flush_packets", "1", "pipe:1",
    ]


class Audio:
    """WASAPI loopback of the default output device, delivered as a steady PCM stream: Windows sends no loopback
    data while nothing plays, so the gaps are filled with silence at the wall-clock rate. Without that, ffmpeg
    would wait for audio and the picture would freeze whenever the PC is quiet."""

    def __init__(self):
        import pyaudiowpatch as pa
        self._pa = pa.PyAudio()
        dev = self._pa.get_default_wasapi_loopback()
        self.name = dev["name"]
        self.channels = int(dev["maxInputChannels"]) or 2
        self._rate = int(dev["defaultSampleRate"])
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._stream = self._pa.open(format=pa.paInt16, channels=self.channels, rate=self._rate, input=True,
                                     input_device_index=dev["index"], frames_per_buffer=int(self._rate * CHUNK_S),
                                     stream_callback=self._captured)

    @property
    def rate(self) -> int:
        return self._rate

    def _captured(self, data, frames, info, status):
        import pyaudiowpatch as pa
        with self._lock:
            self._buf += data
            limit = int(self._rate * MAX_AUDIO_BACKLOG_S) * self.channels * 2
            if len(self._buf) > limit:
                del self._buf[:len(self._buf) - limit]
        return None, pa.paContinue

    def pump(self, out, stop: threading.Event) -> None:
        """Writes CHUNK_S of audio per tick to `out` until `stop` is set or the pipe breaks."""
        frame = self.channels * 2
        size = int(self._rate * CHUNK_S) * frame
        start, n = time.monotonic(), 0
        try:
            while not stop.is_set():
                with self._lock:
                    take = min(len(self._buf) // frame * frame, size)
                    chunk = bytes(self._buf[:take])
                    del self._buf[:take]
                out.write(chunk + bytes(size - len(chunk)))
                out.flush()
                n += 1
                delay = start + n * CHUNK_S - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
        except (BrokenPipeError, OSError, ValueError):
            pass

    def close(self) -> None:
        try:
            self._stream.stop_stream()
            self._stream.close()
        finally:
            self._pa.terminate()


def keep_display_on(on: bool) -> None:
    """Desktop Duplication delivers no frames while the monitor is powered off (measured 2026-12-01: 0 MB), so a
    viewer wakes it and keeps it on for the stream's duration. Per thread: call on the streaming thread."""
    if os.name != "nt":
        return
    import ctypes
    ES_CONTINUOUS, ES_DISPLAY_REQUIRED = 0x80000000, 0x00000002
    ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | (ES_DISPLAY_REQUIRED if on else 0))
    if on:
        # The flag stops it from going off; to switch an already-off monitor on, nudge the mouse there and back.
        u = ctypes.windll.user32
        u.mouse_event(0x0001, 1, 0, 0, 0)
        u.mouse_event(0x0001, -1, 0, 0, 0)


class _Live:
    """The running stream: when it last delivered data, and how to end it from outside (watchdog, takeover)."""

    def __init__(self, handler: BaseHTTPRequestHandler, stop: threading.Event):
        self.handler = handler
        self.stop = stop
        self.proc: subprocess.Popen | None = None
        self.last = time.monotonic()
        self.done = False

    def abort(self) -> None:
        # Ending the audio makes ffmpeg finish on its own (see the clean-exit note below); shutting the socket
        # unblocks a write to a viewer that vanished without closing.
        self.stop.set()
        if self.proc:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
        try:
            self.handler.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        if self.proc:
            # A stalled ffmpeg may ignore the audio EOF and leave the reader blocked: kill it as a last resort.
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                log.warning("ffmpeg ignored the end of audio: killing it")
                self.proc.kill()

    def watch(self) -> None:
        while not self.done:
            time.sleep(1)
            if not self.done and time.monotonic() - self.last > STALL_S:
                log.warning("no data for %.0f s: ending the stream", time.monotonic() - self.last)
                self.abort()
                return


class Handler(BaseHTTPRequestHandler):
    busy = threading.Lock()
    current: _Live | None = None
    ffmpeg = ""

    def log_message(self, fmt, *args):
        log.debug("%s " + fmt, self.client_address[0], *args)

    def do_GET(self):
        if self.path.split("?")[0] == "/status":
            self._reply(200, b'{"ok":true}', "application/json")
        elif self.path.split("?")[0] == "/screen.ts":
            self._stream()
        else:
            self._reply(404, b"not found", "text/plain")

    def _reply(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _stream(self) -> None:
        if not Handler.busy.acquire(blocking=False):
            # A stream that delivered nothing for a while is a dead one (ffmpeg stalled, or the viewer vanished
            # without closing): end it and take over instead of locking everyone out until it times out on its own.
            cur = Handler.current
            if cur is None or time.monotonic() - cur.last < TAKEOVER_S:
                self._reply(409, "Der PC-Bildschirm wird schon auf einem anderen Gerät gezeigt".encode(), "text/plain; charset=utf-8")
                return
            log.warning("stale stream (%.0f s without data): taking over", time.monotonic() - cur.last)
            cur.abort()
            if not Handler.busy.acquire(timeout=10):
                self._reply(409, "Der PC-Bildschirm wird schon auf einem anderen Gerät gezeigt".encode(), "text/plain; charset=utf-8")
                return
        audio = proc = None
        stop = threading.Event()
        sent = 0
        t0 = time.monotonic()
        live = _Live(self, stop)
        Handler.current = live
        threading.Thread(target=live.watch, daemon=True).start()
        try:
            keep_display_on(True)
            audio = Audio()
            proc = subprocess.Popen(ffmpeg_args(Handler.ffmpeg, audio.channels) if audio.rate == RATE else
                                    _resampled(ffmpeg_args(Handler.ffmpeg, audio.channels), audio.rate),
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            live.proc = proc
            log.info("viewer %s connected (audio: %s, %d ch)", self.client_address[0], audio.name, audio.channels)
            threading.Thread(target=audio.pump, args=(proc.stdin, stop), daemon=True).start()
            threading.Thread(target=_log_stderr, args=(proc,), daemon=True).start()
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            while True:
                data = proc.stdout.read1(65536)
                if not data:
                    log.warning("ffmpeg ended (exit %s)", proc.poll())
                    break
                self.wfile.write(data)
                sent += len(data)
                live.last = time.monotonic()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError, ValueError):
            pass
        except Exception:
            log.exception("screen stream failed")
        finally:
            stop.set()
            if proc:
                # Let ffmpeg end on its own (audio EOF) so it releases Desktop Duplication and NVENC cleanly; a hard
                # kill right after the viewer left coincided with NVIDIA driver resets (nvlddmkm 153) while a game ran.
                try:
                    proc.stdin.close()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            if audio:
                audio.close()
            keep_display_on(False)
            live.done = True
            if Handler.current is live:
                Handler.current = None
            Handler.busy.release()
            log.info("viewer %s gone after %.0f s, %.1f MB", self.client_address[0], time.monotonic() - t0, sent / 1e6)


def _resampled(args: list[str], rate: int) -> list[str]:
    i = args.index("-ar")
    args[i + 1] = str(rate)
    return args


def _log_stderr(proc) -> None:
    for line in proc.stderr:
        log.warning("ffmpeg: %s", line.decode("utf-8", "replace").rstrip())


def main() -> None:
    logs = ROOT / "data" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=logs / "screen-helper.log", level=logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    Handler.ffmpeg = find_ffmpeg()
    log.info("screen helper on 127.0.0.1:%d (ffmpeg: %s)", PORT, Handler.ffmpeg)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
