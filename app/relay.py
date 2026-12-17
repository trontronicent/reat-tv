"""HLS relay with slate image.

Instead of handing the player the source's playlist, Reat TV builds its own live playlist: it starts with the logo
(slate segments) and switches to the real segments once they're already on our side. The server prefetches the
source's segments and serves them from memory: the player no longer sees the source's startup weaknesses (slow
first segment, pause until the next one). If nothing more comes later, the logo runs again until the source is
back. Each switch is marked as a discontinuity in the playlist.

For sources that don't work this way (encrypted, fMP4, not live), it stays with the previous pass-through.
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
INITIAL_SLATES = 2        # this many slate segments (2 s each) are in the playlist from the start
LEAD = 5.0                # real segments are appended once the lead time drops below this many seconds
SLATE_AT = 2.5            # and the logo only kicks in once the lead time drops below this and no segment is ready
LIVE_EDGE = 3             # at startup, only the source's most recent segments count
WINDOW = 8                # entries in the playlist
HISTORY = 12              # this many most recently served segments stay fetchable
POLL = 1.0
IDLE_SECONDS = 30
MAX_FAILS = 2


@dataclass
class Seg:
    id: str                 # address (URL or filename) at the source
    dur: float


@dataclass
class Entry:
    seq: int
    dur: float
    kind: str               # slate | seg
    id: str | None = None
    disc: bool = False


def parse_media(text: str, base: str) -> list[Seg] | None:
    """Segments of a live media playlist. None if it can't be relayed this way (encrypted, fMP4, VOD, empty)."""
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
    def __init__(self, source, slate: bytes, clock=time.monotonic, on_stall=None):
        self.source = source            # segments() -> list[Seg] | None, fetch(seg) -> bytes | None
        self.slate = slate
        self.clock = clock
        self.on_stall = on_stall
        self.entries: list[Entry] = []
        self.history: dict[int, Entry] = {}
        self.next_seq = 0
        self.disc_dropped = 0
        self.t0: float | None = None
        self.appended = 0.0             # seconds we've offered the player in total
        self.seen: set[str] = set()
        self.queue: deque[Seg] = deque()
        self.cache: dict[str, bytes] = {}
        self.fails: dict[str, int] = {}
        self.tasks: dict[str, asyncio.Task] = {}
        self.target = 2
        self.last_used = clock()
        self.closed = False
        self.failed = False             # our own ffmpeg source died without anything arriving
        self.first = True

    # ---- query the source
    async def step(self) -> bool:
        """Read the source's playlist and prefetch new segments. False if the source can't be relayed."""
        segs = await self.source.segments()
        if segs is None:
            return False
        fresh = [s for s in segs if s.id not in self.seen]
        if self.first:
            self.first = False
            self.seen.update(s.id for s in fresh[:-LIVE_EDGE])      # skip old backlog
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
            if task is not None and task.done():            # download finished but no data: skip this segment
                self.queue.popleft()
                self.tasks.pop(s.id, None)
                continue
            return None
        return None

    # ---- extend the playlist
    def _append(self, kind: str, dur: float, seg_id: str | None = None) -> None:
        prev = self.entries[-1] if self.entries else None
        # Every slate piece starts with the same timestamps (it's always the same file): so a discontinuity goes
        # between two slate pieces too, otherwise they overlap on the timeline and the player warps the audio
        # (half pitch, double length)
        e = Entry(self.next_seq, dur, kind, seg_id, disc=prev is not None and (prev.kind != kind or kind == "slate"))
        self.next_seq += 1
        self.appended += dur
        self.entries.append(e)
        if prev is not None and prev.kind == "seg" and kind == "slate" and self.on_stall is not None:
            self.on_stall()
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

    # ---- delivery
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
        """Background loop: poll the source regularly until nobody has watched for a while."""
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
            if dead >= 3:                  # our own ffmpeg died and never delivered anything: give up, let it restart
                self.failed = True
                break
            await asyncio.sleep(POLL)
        self.close()


# ---- sources

class HttpSource:
    """An HLS source on the network. A master playlist is resolved to the best variant once."""

    def __init__(self, client, url: str, headers: dict, pick_variant, on_404=None):
        self.client, self.url, self.headers, self.pick = client, url, headers, pick_variant
        self.on_404 = on_404
        self.media_url: str | None = None

    async def _get(self, url: str):
        if not url.lower().startswith(("http://", "https://")):
            return None     # empty/broken source address (e.g. a link plugin that delivered nothing)
        r = await self.client.get(url, headers=self.headers, timeout=15)
        if r.status_code == 404 and self.on_404 is not None:
            self.on_404()
        return r if r.status_code == 200 else None

    async def segments(self) -> list[Seg] | None:
        """Segments; None only on the first call if the source can't be relayed; later [] on dropouts."""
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
    """Our own ffmpeg output (upscaling, re-encoding): playlist as text, segments as files."""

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
