"""Pipeline mixer: steady clock, slate while the channel isn't coming in stably.

Video and audio stay coupled by position: frame k belongs to audio starting at sample k * RATE / fps of the current
source run (the decoder starts both at 0 and fills gaps in the audio). So audio is not simply output in sequence.

Standalone script (standard library only). It sits between the decoder and the encoder and starts the decoder itself
(with the model behind it, for "High quality"):

    Decoder --raw yuv420p frames--> pipe      ┐                    ┌--> stdout --raw frames--> Encoder
    Decoder --s16le audio, TCP--> socket       ┘   Mixer (clock)    ┴--> TCP --s16le audio------> Encoder

Outputs video and audio in real time, one frame and its matching audio per tick. If enough of the channel is
buffered, the channel plays; if the buffer runs dry (source paused), the slate runs with silence until enough is
there again. The format towards the encoder never changes, so the switch is seamless.

If the source hangs (e.g. a CDN that stops responding mid-stream without closing the connection) or the decoder
exits, the mixer restarts it, with a growing pause. The encoder, and thus the stream to the viewer, keeps running
unchanged throughout: in the meantime they just see the slate.
"""
from __future__ import annotations

import argparse
import json
import math
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

RATE = 48000
SAMPLE_BYTES = 4                  # s16le, 2 channels
FILL_SECONDS = 1.0                # this much channel buffered before switching away from the slate
AUDIO_SECONDS = 0.4               # and this much audio
NO_AUDIO_SECONDS = 5.0            # a full video buffer waits this long for audio, then the channel plays with silence (source has no audio)
MAX_VIDEO_BYTES = 150_000_000     # the video buffer never grows beyond this (otherwise the decoder backs up)
MAX_AUDIO_SECONDS = 12            # more than the video buffer holds: audio waits there for its frame
GIVE_UP = 600.0                   # this long with no frame at all from the source (despite restarts): end the pipeline

STALL_SECONDS = 15.0              # a running decoder delivers no frame for this long: it's hung, restart
FIRST_FRAME_SECONDS = 45.0        # more patience until the first frame after a start (manifest, loading the model)
HEALTHY_SECONDS = 20.0            # a run must have delivered frames this long for the pauses to shrink again
BACKOFF = (2.0, 5.0, 10.0, 30.0)  # pause before the nth restart in a row
CHECK = 1.0                       # how often the supervisor checks


class Mixer:
    def __init__(self, width: int, height: int, fps: float, slate: bytes, out_video, out_audio, clock=time.monotonic):
        self.frame_bytes = width * height * 3 // 2
        if len(slate) != self.frame_bytes:
            raise ValueError("Logo-Bild hat die falsche Größe")
        self.fps, self.slate, self.out_video, self.out_audio, self.clock = fps, slate, out_video, out_audio, clock
        self.max_frames = max(4, MAX_VIDEO_BYTES // self.frame_bytes)
        self.fill = max(2, min(int(fps * FILL_SECONDS), self.max_frames // 2))
        self.max_audio = int(MAX_AUDIO_SECONDS * RATE) * SAMPLE_BYTES
        self.vq: deque[bytes] = deque()
        self.aq = bytearray()
        self.a_in = 0                    # audio bytes of this source run so far (aq ends at this position)
        self.v_out = 0                   # frames of this source run output so far
        self.cond = threading.Condition()
        self.live = False
        self.n = 0                       # ticks output so far
        self.frames_in = 0
        self.switches = 0                # switches between slate and channel (for the log)
        self.restarts = 0                # restarts of the source (for the log)
        self.gen = 0                     # number of the current source run: frames from an earlier run are discarded
        self.last_seen = clock()         # last time a frame arrived or one was in the buffer (across all runs: for giving up)
        self.since = clock()             # the current source run began
        self.ready_at = None             # since when enough frames are there and only audio is still missing

    # ---- input (from reader threads)
    def push_video(self, frame: bytes, gen: int | None = None) -> None:
        with self.cond:
            while len(self.vq) >= self.max_frames and gen in (None, self.gen):
                self.cond.wait(0.2)
            if gen not in (None, self.gen):
                return
            self.vq.append(frame)
            self.frames_in += 1
            self.last_seen = self.clock()

    def push_audio(self, data: bytes) -> None:
        with self.cond:
            while len(self.aq) >= self.max_audio and self.live:
                self.cond.wait(0.2)
            self.aq += data
            self.a_in += len(data)
            over = len(self.aq) - self.max_audio
            if over > 0 and not self.live:                      # never wait on the slate: the decoder would stall on audio and stop delivering frames
                self._drop_audio(over)

    def _drop_audio(self, n: int) -> None:
        """Drop the oldest audio, whole samples only: otherwise the rest of the TCP data would shift by a byte (noise)."""
        del self.aq[:n - n % SAMPLE_BYTES + (SAMPLE_BYTES if n % SAMPLE_BYTES else 0)]

    def clear_audio(self) -> None:
        """New audio connection: leftovers from the old one would shift the stream by half a sample (noise)."""
        with self.cond:
            self.aq.clear()
            self.a_in = 0
            self.cond.notify_all()

    # ---- source
    def new_source(self) -> int:
        """A new source run begins: everything buffered from the old one is discarded (it would otherwise be left half-played)."""
        with self.cond:
            self.gen += 1
            self.vq.clear()
            self.aq.clear()
            self.a_in = self.v_out = 0
            self.since = self.clock()
            self.cond.notify_all()
            return self.gen

    def stalled(self, limit: float) -> bool:
        """Is the buffer not full, and has nothing arrived in the last `limit` seconds either?"""
        with self.cond:
            return len(self.vq) < self.max_frames and self.clock() - max(self.last_seen, self.since) > limit

    # ---- clock
    def _samples(self) -> int:
        return round(RATE * (self.n + 1) / self.fps) - round(RATE * self.n / self.fps)

    def _audio_for_frame(self, need: int) -> bytes:
        """The audio for the current frame. If it's missing in whole or in part, pure silence is used: a half-filled tick would crackle."""
        start = round(RATE * self.v_out / self.fps) * SAMPLE_BYTES
        head = self.a_in - len(self.aq)
        if head < start:                                        # audio is lagging behind video: drop what's too old
            self._drop_audio(start - head)
            head = start
        if head - start >= need or len(self.aq) < need:
            return b""
        chunk = bytes(self.aq[:need])
        del self.aq[:need]
        return chunk

    def tick(self) -> bool:
        """One frame and its matching audio. False if the source has delivered nothing for a long time despite restarts."""
        need = self._samples() * SAMPLE_BYTES
        with self.cond:
            if len(self.vq) >= self.max_frames:
                self.last_seen = self.clock()                   # (a full buffer is not a stall, even if the encoder is throttling)
            if self.live and not self.vq:                       # source paused: slate (audio stays, it waits for its frame)
                self.live = False
                self.switches += 1
            if self.live or len(self.vq) < self.fill:
                self.ready_at = None
            elif self.ready_at is None:
                self.ready_at = self.clock()
            if self.ready_at is not None and (len(self.aq) >= AUDIO_SECONDS * RATE * SAMPLE_BYTES
                                              or self.clock() - self.ready_at >= NO_AUDIO_SECONDS):
                self.live = True
                self.switches += 1
                self.ready_at = None
            if self.live:
                frame = self.vq.popleft()
                chunk = self._audio_for_frame(need)
                self.v_out += 1
            else:
                frame, chunk = self.slate, b""
            self.cond.notify_all()
            gone = not self.vq and self.clock() - self.last_seen > GIVE_UP
        if len(chunk) < need:
            chunk += bytes(need - len(chunk))                   # missing audio: silence
        # Send audio before video: a raw video frame (several MB) exceeds the pipe buffer and blocks until ffmpeg
        # drains it; with libx264 (-tune zerolatency), ffmpeg waits for TCP audio after frame 0 before reading frame 1.
        # (At 50 fps one tick of audio is less than ffmpeg's audio packet: see VideoLead.)
        self.out_audio.sendall(chunk) if hasattr(self.out_audio, "sendall") else self.out_audio.write(chunk)
        self.out_video.write(frame)
        self.out_video.flush()
        self.n += 1
        return not gone


PCM_PACKET_SAMPLES = 1024        # ffmpeg's raw PCM demuxer (s16le input of the encoder) reads audio in packets of this size


def video_lead(fps: float) -> int:
    """How many frames the video runs behind the audio towards the encoder.

    The encoder reads the audio in packets of 1024 samples. At 50 fps one tick carries only 960 samples: after a
    frame, the audio up to that frame is not yet a whole packet, so libx264 (-tune zerolatency) waits for audio
    while the mixer is stuck writing the next frame into the full pipe. Nothing moves (measured: ORF 1 and VOX at
    720p50 on the CPU encoder, no segment in 40 s; at 25 fps a tick carries 1920 samples and it runs). Holding back
    this many frames keeps a whole packet of audio ahead. Only the delivery is shifted: the encoder stamps video by
    frame count and audio by sample count, so lip sync stays exact."""
    return max(1, math.ceil(PCM_PACKET_SAMPLES * fps / RATE)) if fps > 0 else 1


class VideoLead:
    """Writer for the video towards the encoder that holds back the last `n` frames (see video_lead)."""

    def __init__(self, out, n: int):
        self.out, self.n, self.held = out, n, deque()

    def write(self, frame: bytes) -> None:
        self.held.append(frame)
        while len(self.held) > self.n:
            self.out.write(self.held.popleft())

    def flush(self) -> None:
        self.out.flush()


def read_exact(stream, n: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < n:
        part = stream.read(n - len(buf))
        if not part:
            return None
        buf += part
    return bytes(buf)


class Source:
    """Keeps the source running: starts it, reads its frames, and restarts it if it ends or hangs.

    `spawn()` starts the decoder (and model) and returns an object with stdout (the raw frames), poll(), kill(), wait()."""

    def __init__(self, mixer: Mixer, spawn, clock=time.monotonic, sleep=time.sleep, log=lambda msg: None):
        self.mixer, self.spawn, self.clock, self.sleep, self.log = mixer, spawn, clock, sleep, log
        self.stop = False
        self.fails = 0                   # restarts in a row without a healthy run
        self.group = None                # the currently running decoder (for cleanup on exit)

    def _pump(self, stream, gen: int) -> None:
        try:
            while True:
                frame = read_exact(stream, self.mixer.frame_bytes)
                if frame is None:
                    return
                self.mixer.push_video(frame, gen)
        except (OSError, ValueError):
            return

    def once(self) -> bool:
        """One run of the source until it ends or stalls. True if it was healthy (delivered frames for long enough)."""
        m = self.mixer
        gen = m.new_source()
        started, n0, reason = self.clock(), m.frames_in, None            # (before the start: the reader thread will deliver right away)
        try:
            group = self.group = self.spawn()
        except OSError as e:                                    # ffmpeg missing or won't start: treat like an exited decoder
            m.restarts += 1
            self.log(f"source: cannot start ({type(e).__name__}), restart {m.restarts}")
            return False
        threading.Thread(target=self._pump, args=(group.stdout, gen), daemon=True).start()
        while not self.stop and reason is None:
            self.sleep(CHECK)
            got = m.frames_in > n0
            if group.poll() is not None:
                reason = "decoder exited"
            elif m.stalled(STALL_SECONDS if got else FIRST_FRAME_SECONDS):
                reason = f"no frame for {STALL_SECONDS:g} s" if got else f"no frame {FIRST_FRAME_SECONDS:g} s after start"
        healthy = m.frames_in > n0 and self.clock() - started >= HEALTHY_SECONDS
        for p in (group.kill, group.wait):
            try:
                p()
            except OSError:
                pass
        if reason:
            m.restarts += 1
            self.log(f"source: {reason}, restart {m.restarts}")
        return healthy

    def run(self) -> None:
        while not self.stop:
            self.fails = 0 if self.once() else self.fails + 1
            if self.stop:
                return
            self.sleep(BACKOFF[min(self.fails, len(BACKOFF)) - 1] if self.fails else BACKOFF[0])


class Group:
    """Decoder, with the model behind it if needed, as one thing."""

    def __init__(self, procs: list, stdout):
        self.procs, self.stdout = procs, stdout

    def poll(self):
        for p in self.procs:
            rc = p.poll()
            if rc is not None:
                return rc
        return None

    def kill(self) -> None:
        for p in self.procs:
            try:
                p.kill()
            except OSError:
                pass

    def wait(self) -> None:
        for p in self.procs:
            try:
                p.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                pass


def spawner(decoder: list[str], worker: list[str] | None):
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    def spawn() -> Group:
        dec = subprocess.Popen(decoder, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, creationflags=flags)
        if not worker:
            return Group([dec], dec.stdout)
        try:
            mod = subprocess.Popen(worker, stdin=dec.stdout, stdout=subprocess.PIPE, creationflags=flags)
        except BaseException:
            dec.kill()
            raise
        dec.stdout.close()                                      # the model holds its end; leaving it open here would keep the pipe stuck
        return Group([dec, mod], mod.stdout)
    return spawn


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--size", required=True)
    ap.add_argument("--fps", type=float, required=True)
    ap.add_argument("--slate", required=True)
    ap.add_argument("--audio-in", type=int, required=True, help="Anschluss, an dem der Decoder den Ton abliefert")
    ap.add_argument("--audio-out", type=int, required=True, help="Anschluss, an dem der Encoder den Ton erwartet")
    ap.add_argument("--decoder", required=True, help="Befehl des Decoders als JSON-Liste")
    ap.add_argument("--worker", help="Befehl des Modells als JSON-Liste (Decoder -> Modell)")
    args = ap.parse_args()
    w, h = (int(x) for x in args.size.lower().split("x"))
    slate = Path(args.slate).read_bytes()

    try:                                                        # decoders end with the mixer, even if it's killed hard
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from app import winjob
        winjob.kill_children_on_exit()
    except Exception:
        pass

    listener = socket.socket()
    for attempt in range(40):                                   # (the startup check binds the socket briefly itself)
        try:
            listener.bind(("127.0.0.1", args.audio_in))
            break
        except OSError:
            if attempt == 39:
                raise
            time.sleep(0.05)
    listener.listen(1)
    out_audio = socket.socket()
    for _ in range(100):                                        # the encoder is already listening; a little patience doesn't hurt
        try:
            out_audio.connect(("127.0.0.1", args.audio_out))
            break
        except OSError:
            time.sleep(0.05)
    else:
        return 2
    mixer = Mixer(w, h, args.fps, slate, VideoLead(sys.stdout.buffer, video_lead(args.fps)), out_audio)

    def audio_reader() -> None:
        while True:                                             # every restart of the decoder brings a new connection
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            mixer.clear_audio()
            with conn:
                while True:
                    try:
                        data = conn.recv(65536)
                    except OSError:
                        break
                    if not data:
                        break
                    mixer.push_audio(data)

    def log(msg: str) -> None:
        print(f"mixer: {msg}", file=sys.stderr, flush=True)

    source = Source(mixer, spawner(json.loads(args.decoder), json.loads(args.worker) if args.worker else None), log=log)
    threading.Thread(target=audio_reader, daemon=True).start()
    threading.Thread(target=source.run, daemon=True).start()

    t0 = time.monotonic()
    last_report = t0
    try:
        while mixer.tick():
            now = time.monotonic()
            if now - last_report >= 10:                         # every 10 s, one line into the pipeline log
                last_report = now
                print(f"mixer: {'channel' if mixer.live else 'slate'}, buffer {len(mixer.vq)} frames / "
                      f"{len(mixer.aq) / (RATE * SAMPLE_BYTES):.1f} s audio, {mixer.frames_in} frames in, "
                      f"{mixer.n} out, {mixer.switches} switches, {mixer.restarts} restarts", file=sys.stderr, flush=True)
            delay = t0 + mixer.n / mixer.fps - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            elif delay < -1.0:                                  # long delay (encoder stalled): don't catch up
                t0 = time.monotonic() - mixer.n / mixer.fps
    except (BrokenPipeError, ConnectionError, OSError):
        pass                                                    # the encoder is gone
    finally:
        source.stop = True
        if source.group is not None:
            source.group.kill()
    return 0


if __name__ == "__main__":
    sys.exit(main())
