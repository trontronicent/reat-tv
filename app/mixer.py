"""Mischpult der Pipeline: gleichmäßiger Takt, Logo, solange der Sender nicht stabil kommt.

Bild und Ton bleiben über ihre Position gekoppelt: Bild k gehört zum Ton ab Sample k * RATE / fps des laufenden Quelllaufs
(der Decoder beginnt beide bei 0 und füllt Lücken im Ton auf). Der Ton wird also nicht einfach der Reihe nach ausgegeben.

Eigenständiges Skript (nur Standardbibliothek). Es steht zwischen dem Decoder und dem Encoder und startet den Decoder
(bei "Hochwertig" mit dem Modell dahinter) selbst:

    Decoder --rohe yuv420p-Bilder--> Pipe     ┐                    ┌--> stdout --rohe Bilder--> Encoder
    Decoder --s16le-Ton, TCP--> Anschluss     ┘   Mischpult (Takt) ┴--> TCP --s16le-Ton------> Encoder

Es gibt Bilder und Ton in Echtzeit aus, ein Bild und der dazugehörige Ton je Takt. Liegt vom Sender genug im Puffer,
kommt der Sender; läuft der Puffer leer (Pause der Quelle), läuft das Logo mit Stille, bis wieder genug da ist.
Dem Encoder bleibt das Format immer gleich, der Wechsel ist darum nahtlos.

Hängt die Quelle (etwa ein CDN, das mitten im Strom nicht mehr antwortet, ohne die Verbindung zu schließen) oder endet
der Decoder, startet das Mischpult ihn neu, mit wachsender Pause. Encoder und damit der Strom zum Zuschauer laufen dabei
unverändert weiter: er sieht in der Zwischenzeit nur das Logo.
"""
from __future__ import annotations

import argparse
import json
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

RATE = 48000
SAMPLE_BYTES = 4                  # s16le, 2 Kanäle
FILL_SECONDS = 1.0                # so viel Sender im Puffer, bevor vom Logo umgeschaltet wird
AUDIO_SECONDS = 0.4               # und so viel Ton
NO_AUDIO_SECONDS = 5.0            # so lange wartet ein voller Bildpuffer auf Ton, dann läuft der Sender mit Stille (Quelle ohne Ton)
MAX_VIDEO_BYTES = 150_000_000     # größer wird der Bildpuffer nicht (dann staut sich der Decoder)
MAX_AUDIO_SECONDS = 12            # mehr als der Bildpuffer fasst: Ton wartet dort auf sein Bild
GIVE_UP = 600.0                   # so lange gar kein Bild von der Quelle (trotz Neustarts): Pipeline beenden

STALL_SECONDS = 15.0              # ein laufender Decoder liefert so lange kein Bild: hängt, neu starten
FIRST_FRAME_SECONDS = 45.0        # bis zum ersten Bild nach einem Start (Manifest, Modell laden) mehr Geduld
HEALTHY_SECONDS = 20.0            # so lange muss ein Lauf Bilder geliefert haben, damit die Pausen wieder klein werden
BACKOFF = (2.0, 5.0, 10.0, 30.0)  # Pause vor dem n-ten Neustart in Folge
CHECK = 1.0                       # so oft prüft die Aufsicht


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
        self.a_in = 0                    # Ton-Bytes dieses Quelllaufs bisher (aq endet an dieser Position)
        self.v_out = 0                   # Bilder dieses Quelllaufs bisher ausgegeben
        self.cond = threading.Condition()
        self.live = False
        self.n = 0                       # bisher ausgegebene Takte
        self.frames_in = 0
        self.switches = 0                # Wechsel zwischen Logo und Sender (für das Protokoll)
        self.restarts = 0                # Neustarts der Quelle (für das Protokoll)
        self.gen = 0                     # Nummer des aktuellen Quelllaufs: Bilder eines früheren Laufs werden verworfen
        self.last_seen = clock()         # zuletzt kam ein Bild an oder lag eins im Puffer (über alle Läufe: für das Aufgeben)
        self.since = clock()             # der aktuelle Lauf der Quelle begann
        self.ready_at = None             # seit wann genug Bilder da sind und nur noch der Ton fehlt

    # ---- Eingang (aus Lese-Threads)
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
            if over > 0 and not self.live:                      # beim Logo nie warten: der Decoder hinge am Ton und lieferte keine Bilder mehr
                self._drop_audio(over)

    def _drop_audio(self, n: int) -> None:
        """Ältesten Ton verwerfen, nur ganze Samples: der Rest der TCP-Daten geht sonst um ein Byte versetzt weiter (Rauschen)."""
        del self.aq[:n - n % SAMPLE_BYTES + (SAMPLE_BYTES if n % SAMPLE_BYTES else 0)]

    def clear_audio(self) -> None:
        """Neue Tonverbindung: Reste der alten würden den Strom um ein halbes Sample verschieben (Rauschen)."""
        with self.cond:
            self.aq.clear()
            self.a_in = 0
            self.cond.notify_all()

    # ---- Quelle
    def new_source(self) -> int:
        """Ein neuer Lauf der Quelle beginnt: alles Gepufferte vom alten wird verworfen (es bliebe sonst halb stehen)."""
        with self.cond:
            self.gen += 1
            self.vq.clear()
            self.aq.clear()
            self.a_in = self.v_out = 0
            self.since = self.clock()
            self.cond.notify_all()
            return self.gen

    def stalled(self, limit: float) -> bool:
        """Liegt nichts mehr im Puffer, und kam seit `limit` Sekunden auch nichts mehr an?"""
        with self.cond:
            return not self.vq and self.clock() - max(self.last_seen, self.since) > limit

    # ---- Takt
    def _samples(self) -> int:
        return round(RATE * (self.n + 1) / self.fps) - round(RATE * self.n / self.fps)

    def _audio_for_frame(self, need: int) -> bytes:
        """Der Ton zum aktuellen Bild. Fehlt er ganz oder zum Teil, kommt reine Stille: halb gefüllte Takte klängen knarzend."""
        start = round(RATE * self.v_out / self.fps) * SAMPLE_BYTES
        head = self.a_in - len(self.aq)
        if head < start:                                        # Ton läuft dem Bild hinterher: was zu alt ist, entfällt
            self._drop_audio(start - head)
            head = start
        if head - start >= need or len(self.aq) < need:
            return b""
        chunk = bytes(self.aq[:need])
        del self.aq[:need]
        return chunk

    def tick(self) -> bool:
        """Ein Bild und der passende Ton. False, wenn die Quelle trotz Neustarts lange nichts mehr geliefert hat."""
        need = self._samples() * SAMPLE_BYTES
        with self.cond:
            if self.vq:
                self.last_seen = self.clock()                   # (ein voller Puffer ist kein Stillstand, auch wenn der Encoder bremst)
            if self.live and not self.vq:                       # Pause der Quelle: Logo (der Ton bleibt, er wartet auf sein Bild)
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
            chunk += bytes(need - len(chunk))                   # fehlender Ton: Stille
        self.out_video.write(frame)
        self.out_video.flush()
        self.out_audio.sendall(chunk) if hasattr(self.out_audio, "sendall") else self.out_audio.write(chunk)
        self.n += 1
        return not gone


def read_exact(stream, n: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < n:
        part = stream.read(n - len(buf))
        if not part:
            return None
        buf += part
    return bytes(buf)


class Source:
    """Hält die Quelle am Laufen: startet sie, liest ihre Bilder und startet sie neu, wenn sie endet oder hängt.

    `spawn()` startet Decoder (und Modell) und liefert ein Objekt mit stdout (die rohen Bilder), poll(), kill(), wait()."""

    def __init__(self, mixer: Mixer, spawn, clock=time.monotonic, sleep=time.sleep, log=lambda msg: None):
        self.mixer, self.spawn, self.clock, self.sleep, self.log = mixer, spawn, clock, sleep, log
        self.stop = False
        self.fails = 0                   # Neustarts in Folge ohne gesunden Lauf
        self.group = None                # der gerade laufende Decoder (zum Aufräumen beim Beenden)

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
        """Ein Lauf der Quelle bis zu Ende oder Stillstand. True, wenn er gesund war (länger Bilder geliefert hat)."""
        m = self.mixer
        gen = m.new_source()
        started, n0, reason = self.clock(), m.frames_in, None            # (vor dem Start: der Lese-Thread liefert gleich)
        try:
            group = self.group = self.spawn()
        except OSError as e:                                    # ffmpeg fehlt oder startet nicht: wie ein beendeter Decoder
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
    """Decoder, bei Bedarf mit dem Modell dahinter, als ein Ding."""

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
        dec.stdout.close()                                      # das Modell hält sein Ende; hier offen gelassen hielte es die Pipe auf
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

    try:                                                        # Decoder enden mit dem Mischpult, auch wenn es hart beendet wird
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from app import winjob
        winjob.kill_children_on_exit()
    except Exception:
        pass

    listener = socket.socket()
    for attempt in range(40):                                   # (die Startprüfung bindet den Anschluss kurz selbst)
        try:
            listener.bind(("127.0.0.1", args.audio_in))
            break
        except OSError:
            if attempt == 39:
                raise
            time.sleep(0.05)
    listener.listen(1)
    out_audio = socket.socket()
    for _ in range(100):                                        # der Encoder lauscht schon; kurz Geduld schadet nicht
        try:
            out_audio.connect(("127.0.0.1", args.audio_out))
            break
        except OSError:
            time.sleep(0.05)
    else:
        return 2
    mixer = Mixer(w, h, args.fps, slate, sys.stdout.buffer, out_audio)

    def audio_reader() -> None:
        while True:                                             # jeder Neustart des Decoders bringt eine neue Verbindung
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
            if now - last_report >= 10:                         # alle 10 s eine Zeile ins Protokoll der Pipeline
                last_report = now
                print(f"mixer: {'channel' if mixer.live else 'slate'}, buffer {len(mixer.vq)} frames / "
                      f"{len(mixer.aq) / (RATE * SAMPLE_BYTES):.1f} s audio, {mixer.frames_in} frames in, "
                      f"{mixer.n} out, {mixer.switches} switches, {mixer.restarts} restarts", file=sys.stderr, flush=True)
            delay = t0 + mixer.n / mixer.fps - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            elif delay < -1.0:                                  # lange Verzögerung (Encoder stand): nicht aufholen
                t0 = time.monotonic() - mixer.n / mixer.fps
    except (BrokenPipeError, ConnectionError, OSError):
        pass                                                    # der Encoder ist weg
    finally:
        source.stop = True
        if source.group is not None:
            source.group.kill()
    return 0


if __name__ == "__main__":
    sys.exit(main())
