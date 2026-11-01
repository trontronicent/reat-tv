"""HLS-Vermittler mit Übergangsbild.

Statt dem Player die Playlist der Quelle zu geben, baut Reat TV eine eigene Live-Playlist: Sie beginnt mit dem Logo
(Übergangsstücke) und schaltet auf die echten Abschnitte um, sobald die schon bei uns liegen. Die Abschnitte der Quelle
holt der Server vorab und liefert sie dann aus dem Speicher: Startschwächen der Quelle (langsamer erster Abschnitt,
Pause bis zum nächsten) sieht der Player nicht mehr. Kommt später einmal nichts mehr nach, läuft wieder das Logo,
bis die Quelle zurück ist. Der Wechsel steht jeweils als Discontinuity in der Playlist.

Bei Quellen, die so nicht gehen (verschlüsselt, fMP4, kein Live), bleibt es beim bisherigen Durchreichen.
"""
from __future__ import annotations

import asyncio
import math
import re
import time
from collections import deque
from dataclasses import dataclass
from urllib.parse import urljoin

EXTINF_RE = re.compile(r"#EXTINF:([\d.]+)")
INITIAL_SLATES = 2        # so viele Übergangsstücke (je 2 s) stehen von Anfang an in der Playlist
LEAD = 5.0                # echte Abschnitte werden angehängt, wenn der Vorlauf unter diese Sekundenzahl fällt
SLATE_AT = 2.5            # und das Logo kommt erst, wenn der Vorlauf unter dies fällt und kein Abschnitt bereitliegt
LIVE_EDGE = 3             # beim Start zählen nur die letzten Abschnitte der Quelle
WINDOW = 8                # Einträge in der Playlist
HISTORY = 12              # so viele zuletzt angebotene Abschnitte bleiben noch abrufbar
POLL = 1.0
IDLE_SECONDS = 30
MAX_FAILS = 2


@dataclass
class Seg:
    id: str                 # Adresse (URL oder Dateiname) bei der Quelle
    dur: float


@dataclass
class Entry:
    seq: int
    dur: float
    kind: str               # slate | seg
    id: str | None = None
    disc: bool = False


def parse_media(text: str, base: str) -> list[Seg] | None:
    """Abschnitte einer Live-Medienplaylist. None, wenn sie sich so nicht vermitteln lässt (verschlüsselt, fMP4, VOD, leer)."""
    if "#EXT-X-STREAM-INF" in text or "#EXT-X-KEY" in text or "#EXT-X-MAP" in text or "#EXT-X-ENDLIST" in text:
        return None
    out: list[Seg] = []
    dur = None
    for ln in (x.strip() for x in text.splitlines()):
        m = EXTINF_RE.match(ln)
        if m:
            dur = float(m.group(1))
        elif ln and not ln.startswith("#") and dur is not None:
            out.append(Seg(urljoin(base, ln), dur))
            dur = None
    return out or None


class Relay:
    def __init__(self, source, slate: bytes, clock=time.monotonic):
        self.source = source            # segments() -> list[Seg] | None, fetch(seg) -> bytes | None
        self.slate = slate
        self.clock = clock
        self.entries: list[Entry] = []
        self.history: dict[int, Entry] = {}
        self.next_seq = 0
        self.disc_dropped = 0
        self.t0: float | None = None
        self.appended = 0.0             # Sekunden, die wir dem Player insgesamt angeboten haben
        self.seen: set[str] = set()
        self.queue: deque[Seg] = deque()
        self.cache: dict[str, bytes] = {}
        self.fails: dict[str, int] = {}
        self.tasks: dict[str, asyncio.Task] = {}
        self.target = 2
        self.last_used = clock()
        self.closed = False
        self.failed = False             # die eigene ffmpeg-Quelle ist ausgefallen, ohne dass etwas ankam
        self.first = True

    # ---- Quelle abfragen
    async def step(self) -> bool:
        """Playlist der Quelle lesen und neue Abschnitte vorab laden. False, wenn die Quelle nicht vermittelbar ist."""
        segs = await self.source.segments()
        if segs is None:
            return False
        fresh = [s for s in segs if s.id not in self.seen]
        if self.first:
            self.first = False
            self.seen.update(s.id for s in fresh[:-LIVE_EDGE])      # alter Rückstand überspringen
            fresh = fresh[-LIVE_EDGE:]
        for s in fresh:
            self.seen.add(s.id)
            self.queue.append(s)
            self.target = max(self.target, math.ceil(s.dur))
            self.tasks[s.id] = asyncio.ensure_future(self._download(s))
        self._advance()
        return True

    async def _download(self, seg: Seg) -> None:
        data = await self.source.fetch(seg)
        if data:
            self.cache[seg.id] = data
        else:
            self.fails[seg.id] = self.fails.get(seg.id, 0) + 1

    def _head_ready(self) -> Seg | None:
        while self.queue:
            s = self.queue[0]
            if s.id in self.cache:
                return s
            task = self.tasks.get(s.id)
            if task is not None and task.done():            # Download fertig, aber ohne Daten: Abschnitt auslassen
                self.queue.popleft()
                self.tasks.pop(s.id, None)
                continue
            return None
        return None

    # ---- Playlist fortschreiben
    def _append(self, kind: str, dur: float, seg_id: str | None = None) -> None:
        prev = self.entries[-1] if self.entries else None
        # Jedes Logo-Stück beginnt mit denselben Zeitstempeln (es ist immer dieselbe Datei): also auch zwischen zwei Logo-Stücken
        # eine Unterbrechung, sonst überlappen sie auf der Zeitachse und der Player verbiegt den Ton (halbe Tonhöhe, doppelte Länge)
        e = Entry(self.next_seq, dur, kind, seg_id, disc=prev is not None and (prev.kind != kind or kind == "slate"))
        self.next_seq += 1
        self.appended += dur
        self.entries.append(e)
        self.history[e.seq] = e
        while len(self.entries) > WINDOW:
            gone = self.entries.pop(0)
            if gone.disc:
                self.disc_dropped += 1
        for seq in [q for q in self.history if q < self.next_seq - HISTORY]:
            self.history.pop(seq)
        live = {e.id for e in self.history.values()} | {s.id for s in self.queue}
        for k in [k for k in self.cache if k not in live]:
            self.cache.pop(k)
            self.tasks.pop(k, None)

    def _advance(self) -> None:
        now = self.clock()
        if self.t0 is None:
            self.t0 = now
            for _ in range(INITIAL_SLATES):
                self._append("slate", 2.0)
        for _ in range(20):
            lead = self.appended - (now - self.t0)
            head = self._head_ready()
            if head is not None and lead < LEAD:
                self.queue.popleft()
                self._append("seg", head.dur, head.id)
            elif head is None and lead < SLATE_AT:
                self._append("slate", 2.0)
            else:
                break

    # ---- Auslieferung
    def playlist(self, prefix: str = "") -> str:
        self.last_used = self.clock()
        self._advance()
        lines = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{self.target}",
                 f"#EXT-X-MEDIA-SEQUENCE:{self.entries[0].seq}", f"#EXT-X-DISCONTINUITY-SEQUENCE:{self.disc_dropped}"]
        for e in self.entries:
            if e.disc:
                lines.append("#EXT-X-DISCONTINUITY")
            lines += [f"#EXTINF:{e.dur:.3f},", f"{prefix}{e.seq}.ts"]
        return "\n".join(lines) + "\n"

    def segment(self, seq: int) -> bytes | None:
        self.last_used = self.clock()
        e = self.history.get(seq)
        if e is None:
            return None
        return self.slate if e.kind == "slate" else self.cache.get(e.id)

    def close(self) -> None:
        self.closed = True
        for t in self.tasks.values():
            t.cancel()

    async def run(self) -> None:
        """Hintergrundschleife: Quelle regelmäßig abfragen, bis lange niemand mehr zuschaut."""
        misses, dead = 0, 0
        while not self.closed and self.clock() - self.last_used < IDLE_SECONDS:
            try:
                ok = await self.step()
            except Exception:
                ok = False
            misses = 0 if ok else misses + 1
            alive = getattr(self.source, "alive", None)
            nothing = not self.seen or (not self.queue and not self.cache)
            dead = dead + 1 if alive is not None and not alive() and nothing else 0
            if dead >= 3:                  # eigener ffmpeg tot und nie etwas geliefert: Aufgeben, neu anfangen lassen
                self.failed = True
                break
            await asyncio.sleep(POLL)
        self.close()


# ---- Quellen

class HttpSource:
    """Eine HLS-Quelle im Netz. Ein Master-Playlist wird einmal auf die beste Stufe aufgelöst."""

    def __init__(self, client, url: str, headers: dict, pick_variant):
        self.client, self.url, self.headers, self.pick = client, url, headers, pick_variant
        self.media_url: str | None = None

    async def _get(self, url: str):
        r = await self.client.get(url, headers=self.headers, timeout=15)
        return r if r.status_code == 200 else None

    async def segments(self) -> list[Seg] | None:
        """Abschnitte; None nur beim ersten Mal, wenn sich die Quelle nicht vermitteln lässt; später [] bei Aussetzern."""
        first = self.media_url is None
        if first:
            r = await self._get(self.url)
            if r is None:
                return None
            if "#EXT-X-STREAM-INF" in r.text:
                try:
                    self.media_url, _desc = self.pick(r.text, str(r.url))
                except Exception:
                    return None
            else:
                self.media_url = str(r.url)
                return parse_media(r.text, self.media_url)
        r = await self._get(self.media_url)
        if r is None:
            return None if first else []
        segs = parse_media(r.text, str(r.url))
        return segs if first else (segs or [])

    async def fetch(self, seg: Seg) -> bytes | None:
        for _ in range(2):
            try:
                r = await self._get(seg.id)
            except Exception:
                r = None
            if r is not None and r.content:
                return r.content
        return None


class LocalSource:
    """Die eigene ffmpeg-Ausgabe (Hochrechnung, Neukodieren): Playlist als Text, Abschnitte als Dateien."""

    def __init__(self, read_playlist, read_file, alive=None):
        self.read_playlist, self.read_file, self.alive = read_playlist, read_file, alive

    async def segments(self) -> list[Seg] | None:
        text = self.read_playlist()
        if not text:
            return []
        segs = parse_media(text, "")
        return segs if segs is not None else []

    async def fetch(self, seg: Seg) -> bytes | None:
        name = seg.id.rsplit("/", 1)[-1]
        try:
            return await asyncio.to_thread(self.read_file, name)
        except OSError:
            return None
