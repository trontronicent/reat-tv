"""Gentle stream test: only checks whether a source delivers media data, without streaming it.

At most the playlist(s) and the first kilobytes of a single segment of the best quality level are
fetched (more than 64 KB is never read). No ffmpeg, no persistent connection: the line (WiFi hotspot!)
stays free.
"""
from __future__ import annotations

import asyncio
import re
import time
import xml.etree.ElementTree as ET
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import httpx

from app.logsetup import mask
from app.playlist import Channel
from app.proxy import upstream_headers
from app.streaminfo import clean, dash_info, fill_missing, hls_master_info, split_codecs, with_video_bitrate

MANIFEST_MAX = 128 * 1024   # bigger than that is no longer a playlist
PROBE_BYTES = 64 * 1024     # this much media data is enough for the check
TOTAL_TIMEOUT = 12.0
DEAD_AFTER = 3              # this many connection errors without a single success: the server counts as dead for this run
SKIPPED = "Server antwortet nicht (im Test übersprungen)"
BANDWIDTH_RE = re.compile(r"BANDWIDTH=(\d+)")
RESOLUTION_RE = re.compile(r"RESOLUTION=(\d+x\d+)")
FMP4_BOXES = (b"ftyp", b"moof", b"styp", b"sidx")
EXTINF_RE = re.compile(r"#EXTINF:([\d.]+)")
CODECS_RE = re.compile(r'CODECS="([^"]*)"')
KEY_METHOD_RE = re.compile(r"METHOD=([\w-]+)")
KEY_URI_RE = re.compile(r'URI="([^"]*)"')
KEY_IV_RE = re.compile(r"IV=0[xX]([0-9A-Fa-f]+)")
RANGE_TOTAL_RE = re.compile(r"/(\d+)\s*$")


ERROR_HEADERS = ("server", "www-authenticate", "retry-after", "cf-ray", "x-cache", "location", "content-type")


class ProbeError(Exception):
    pass


def _http_error(r: httpx.Response) -> ProbeError:
    """Format an HTTP >= 400 status together with diagnostic response headers (if present)."""
    parts = []
    for name in ERROR_HEADERS:
        val = r.headers.get(name, "").strip()
        if val:
            if name == "location":
                val = mask(val)
            parts.append(f"{name}: {' '.join(val.split())[:60]}")
            if len(parts) >= 3:
                break
    suffix = f" [{', '.join(parts)}]" if parts else ""
    return ProbeError(f"Quelle antwortet mit Status {r.status_code}{suffix}")


async def _read_head(client: httpx.AsyncClient, url: str, channel: Channel, limit: int,
                     ranged: bool = False) -> tuple[bytes, str, str, int | None]:
    """First `limit` bytes of a URL; the connection is closed afterwards.
    -> (data, content type, final URL, total file size, if the server states it).
    `ranged` asks the server to send only these bytes (for segments; playlists are small, and some
    sources respond incorrectly to Range)."""
    headers = upstream_headers(channel)
    if ranged:
        headers["Range"] = f"bytes=0-{limit - 1}"
    try:
        async with client.stream("GET", url, headers=headers,
                                 timeout=httpx.Timeout(6, read=6)) as r:
            if r.status_code >= 400:
                raise _http_error(r)
            buf = bytearray()
            async for chunk in r.aiter_bytes():
                buf += chunk
                if len(buf) >= limit:
                    break
            return bytes(buf[:limit]), r.headers.get("content-type", ""), str(r.url), _total_size(r)
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        raise ProbeError(f"Quelle antwortet nicht ({e.__class__.__name__})") from e


def _total_size(r: httpx.Response) -> int | None:
    m = RANGE_TOTAL_RE.search(r.headers.get("content-range", ""))
    if m:
        return int(m.group(1))
    n = r.headers.get("content-length", "")
    return int(n) if r.status_code == 200 and n.isdigit() else None


def _is_playlist(data: bytes, content_type: str, url: str) -> bool:
    return data.lstrip().startswith(b"#EXTM3U") or "mpegurl" in content_type.lower() or url.split("?")[0].endswith(".m3u8")


def pick_variant(text: str, base: str) -> tuple[str, str]:
    """Best quality level of a master playlist (highest bandwidth, prefers levels with video).
    -> (URL, description). Only a 64 KB sample will later be read from it, so it must match the
    resolution and bitrate that we display."""
    lines = [ln.strip() for ln in text.splitlines()]
    cands: list[tuple[bool, int, str, str]] = []
    for i, ln in enumerate(lines):
        if not ln.startswith("#EXT-X-STREAM-INF"):
            continue
        uri = next((x for x in lines[i + 1:] if x and not x.startswith("#")), None)
        if not uri:
            continue
        bw = BANDWIDTH_RE.search(ln)
        res = RESOLUTION_RE.search(ln)
        codecs = CODECS_RE.search(ln)
        video = bool(res) or bool(codecs and split_codecs(codecs.group(1))[0])
        cands.append((video, int(bw.group(1)) if bw else 0, urljoin(base, uri), res.group(1) if res else ""))
    if not cands:
        raise ProbeError("Master-Playlist ohne Stufen")
    _video, bw, uri, res = max(cands, key=lambda c: (c[0], c[1]))
    kbit = f"{bw // 1000} kbit/s" if bw else ""
    return uri, " · ".join(x for x in (res, kbit) if x)


@dataclass
class Segment:
    url: str
    dur: float | None        # duration in seconds
    key: dict | None         # encryption of this segment: {"method", "uri", "iv"} (iv as hex or None)
    seq: int                 # media sequence number: used as IV when the playlist doesn't state one


def _segments(text: str, base: str) -> list[Segment]:
    """All segments of a media playlist with duration and encryption."""
    seq0, n, key, dur, out = 0, 0, None, None, []
    for ln in (x.strip() for x in text.splitlines()):
        if ln.startswith("#EXT-X-MEDIA-SEQUENCE:") and ln.split(":", 1)[1].isdigit():
            seq0 = int(ln.split(":", 1)[1])
        elif ln.startswith("#EXT-X-KEY:"):
            m = KEY_METHOD_RE.search(ln)
            if not m or m.group(1) == "NONE":
                key = None
            else:
                uri, iv = KEY_URI_RE.search(ln), KEY_IV_RE.search(ln)
                key = {"method": m.group(1), "uri": urljoin(base, uri.group(1)) if uri else "",
                       "iv": iv.group(1) if iv else None}
        elif ln.startswith("#EXTINF:"):
            m = EXTINF_RE.match(ln)
            dur = (float(m.group(1)) or None) if m else None
        elif ln and not ln.startswith("#"):
            out.append(Segment(urljoin(base, ln), dur, key, seq0 + n))
            n, dur = n + 1, None
    if not out:
        raise ProbeError("Playlist enthält keine Abschnitte")
    return out


def _last_segment(text: str, base: str) -> Segment:
    """Most recent segment (most likely still available) along with duration and encryption."""
    return _segments(text, base)[-1]


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _dash_init(text: str, mpd_url: str) -> tuple[str | None, str, dict]:
    """Check DASH manifest. -> (URL of the init segment of the smallest video level, or None, description, info).
    Raises ProbeError on an unreadable or DRM-protected manifest."""
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        raise ProbeError("Manifest nicht lesbar")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as e:
        raise ProbeError("DASH-Manifest nicht lesbar") from e
    if any(_local(e.tag) == "ContentProtection" for e in root.iter()):
        raise ProbeError("Stream ist DRM-geschützt (nicht abspielbar)")
    base = mpd_url
    for e in root.findall("{*}BaseURL"):
        base = urljoin(base, (e.text or "").strip())
    period = root.find("{*}Period")
    if period is None:
        raise ProbeError("DASH-Manifest ohne Inhalt")
    for e in period.findall("{*}BaseURL"):
        base = urljoin(base, (e.text or "").strip())
    best = None  # (bandwidth, AdaptationSet, Representation)
    for aset in period.findall("{*}AdaptationSet"):
        for rep in aset.findall("{*}Representation"):
            video = (aset.get("contentType") == "video" or (aset.get("mimeType") or rep.get("mimeType") or "").startswith("video")
                     or rep.get("width"))
            bw = int(rep.get("bandwidth") or 1 << 60)
            if video and (best is None or bw < best[0]):
                best = (bw, aset, rep)
    if best is None:
        raise ProbeError("DASH-Manifest ohne Videostufe")
    bw, aset, rep = best
    detail = " · ".join(x for x in (f"{rep.get('width')}x{rep.get('height')}" if rep.get("width") else "",
                                    f"{bw // 1000} kbit/s" if bw < (1 << 60) else "") if x)
    tpl = rep.find("{*}SegmentTemplate")
    if tpl is None:
        tpl = aset.find("{*}SegmentTemplate")
    init = tpl.get("initialization") if tpl is not None else None
    info = dash_info(period)
    if not init:
        return None, detail, info
    init = init.replace("$RepresentationID$", rep.get("id") or "").replace("$Bandwidth$", str(bw))
    return urljoin(base, init), detail, info


def classify(data: bytes) -> str | None:
    """Kind of media data, or None if it isn't any (empty, HTML, error page)."""
    if len(data) < 188:
        return None
    if data[0] == 0x47 and (len(data) < 189 or data[188] == 0x47):
        return "MPEG-TS"
    if data[4:8] in FMP4_BOXES:
        return "fMP4"
    head = data[:64].lstrip().lower()
    if head.startswith((b"<", b"{", b"#")) or all(32 <= b < 127 or b in (9, 10, 13) for b in data[:64]):
        return None
    return "Audio/Video"


def _result(kind: str, media: str, detail: str, nbytes: int, started: float, info: dict) -> dict:
    return {"ok": True, "kind": kind, "media": media, "detail": detail, "bytes": nbytes,
            "ms": round((time.monotonic() - started) * 1000), "error": None, "info": info}


async def _probe(client: httpx.AsyncClient, ch: Channel, probe: Callable[..., dict] | None = None) -> dict:
    started = time.monotonic()
    detail = ""
    data, ctype, url, _ = await _read_head(client, ch.url, ch, MANIFEST_MAX)
    if not data.strip():
        raise ProbeError("Quelle liefert eine leere Antwort (Sender evtl. abgeschaltet)")
    kind = "Direktstream"
    if b"<MPD" in data[:4096]:  # DASH: check manifest, only load the small init segment of the smallest level
        init, detail, info = _dash_init(data.decode("utf-8", "replace"), url)
        if init is None:
            return _result("DASH", "nur Manifest geprüft", detail, len(data), started, info)
        data, *_ = await _read_head(client, init, ch, PROBE_BYTES, ranged=True)
        if data[4:8] not in FMP4_BOXES:
            raise ProbeError("DASH-Segment liefert keine Videodaten")
        return _result("DASH", "fMP4", detail, len(data), started, info)
    master: dict = {}
    seg: Segment | None = None
    size = None
    decrypt = None
    if _is_playlist(data, ctype, url):
        text = data.decode("utf-8", "replace")
        kind = "HLS"
        if "#EXT-X-STREAM-INF" in text:  # Master: key facts are there, the sample comes from the best level
            master = hls_master_info(text)
            variant, detail = pick_variant(text, url)
            data, ctype, url, _ = await _read_head(client, variant, ch, MANIFEST_MAX)
            if not data.lstrip().startswith(b"#EXTM3U"):
                raise ProbeError("Playlist der Qualitätsstufe ungültig")
            text = data.decode("utf-8", "replace")
        seg = _last_segment(text, url)
        data, ctype, url, size = await _read_head(client, seg.url, ch, PROBE_BYTES, ranged=True)
    if seg and seg.key:  # encrypted: AES-128 (key is public, normal HLS protection) we read along
        media = f"HLS ({seg.key['method']})"
        if seg.key["method"] == "AES-128" and seg.key["uri"]:
            key, *_ = await _read_head(client, seg.key["uri"], ch, 64)
            if len(key) != 16:
                raise ProbeError("Schlüssel des verschlüsselten Streams ungültig")
            data = data[: len(data) // 16 * 16]  # CBC works in 16-byte blocks
            decrypt = (key.hex(), (seg.key["iv"] or f"{seg.seq:x}").rjust(32, "0"))
        if not data:
            raise ProbeError("Quelle liefert keine Videodaten")
    else:
        media = classify(data)
        if media is None:
            raise ProbeError("Quelle liefert keine Videodaten" + (" (Fehlerseite?)" if data[:1] in (b"<", b"{") else ""))
    if probe is None or (seg and seg.key and not decrypt):
        sample = {}
    elif decrypt:
        sample = await asyncio.to_thread(probe, data, decrypt)
    else:
        sample = await asyncio.to_thread(probe, data)
    if master:  # Master values take priority, the sample fills gaps (e.g. Pluto: neither resolution nor codecs in the master)
        info = fill_missing(master, sample)
    else:
        info = dict(sample)
        if size and seg and seg.dur:  # total bitrate from segment size and duration
            info["tbr"] = round(size * 8 / seg.dur / 1000)
    return _result(kind, media, detail, len(data), started, clean(with_video_bitrate(info)))


async def check_stream(client: httpx.AsyncClient, ch: Channel, timeout: float = TOTAL_TIMEOUT,
                       probe: Callable[..., dict] | None = None) -> dict:
    """Gently check a source. `probe` (optional) reads codecs/resolution from the sample, e.g. with ffprobe."""
    started = time.monotonic()
    try:
        return await asyncio.wait_for(_probe(client, ch, probe), timeout)
    except ProbeError as e:
        msg = str(e)
    except asyncio.TimeoutError:
        msg = f"Keine Antwort innerhalb von {timeout:.0f} s"
    except Exception as e:  # broken sources must never abort the test (or an entire batch run)
        msg = f"Test fehlgeschlagen ({e.__class__.__name__})"
    return {"ok": False, "kind": "", "media": "", "detail": "", "bytes": 0,
            "ms": round((time.monotonic() - started) * 1000), "error": msg, "info": {}}


async def check_stream_with_fallback(client: httpx.AsyncClient, ch: Channel, fallbacks=None,
                                     primary: Channel | None = None, timeout: float = 12.0,
                                     probe: Callable[..., dict] | None = None) -> dict:
    """Check `ch`, and if it fails and `fallbacks` has a healthy backup, activate and test the backup."""
    r = await check_stream(client, ch, timeout, probe)
    if r["ok"]:
        if fallbacks is not None:
            fallbacks.report_ok(ch.id, ch.url)
        return r
    if fallbacks is None:
        return r
    base = primary or ch
    cur = ch
    for _ in range(2):
        nxt = fallbacks.report_failure(base, cur.url)
        if nxt is None or nxt.url == cur.url:
            break
        cur = nxt
        r2 = await check_stream(client, cur, timeout, probe)
        if r2["ok"]:
            fallbacks.report_ok(ch.id, cur.url)
            return r2
    return r


STABILITY_DURATION = 60.0


def classify_stability(elapsed: float, total_bytes: int, segments: int, stalls: int,
                       stall_seconds: float, errors: int) -> str:
    """Classify a channel after an extended stability run into stable / unstable / unusable / offline."""
    if total_bytes <= 0 or segments <= 0:
        return "offline"
    if elapsed > 0 and (stall_seconds >= elapsed * 0.4 or stalls >= 3 or errors >= 3):
        return "unusable"
    if stalls > 0 or errors > 0 or stall_seconds > 0:
        return "unstable"
    return "stable"


async def _fetch_all(client: httpx.AsyncClient, url: str, ch: Channel, timeout: float = 8.0,
                     limit: int = 8 * 1024 * 1024) -> tuple[bytes, str]:
    headers = upstream_headers(ch)
    try:
        async with client.stream("GET", url, headers=headers,
                                 timeout=httpx.Timeout(min(timeout, 6.0), read=timeout)) as r:
            if r.status_code >= 400:
                raise _http_error(r)
            buf = bytearray()
            async for chunk in r.aiter_bytes():
                buf += chunk
                if len(buf) >= limit:
                    break
            return bytes(buf), str(r.url)
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        raise ProbeError(f"Quelle antwortet nicht ({e.__class__.__name__})") from e


async def check_stability(client: httpx.AsyncClient, ch: Channel, duration: float = STABILITY_DURATION,
                          probe: Callable[..., dict] | None = None, *, poll_interval: float = 2.0,
                          stall_after: float = 12.0, sleep=asyncio.sleep,
                          clock=time.monotonic) -> dict:
    """Extended stability test: observes a channel for `duration` seconds and classifies its stability."""
    base = await check_stream(client, ch, probe=probe)
    if not base["ok"]:
        return {**base, "stability": "offline", "stalls": 0, "stall_seconds": 0.0, "errors": 1, "segments": 0}

    started = clock()
    deadline = started + max(1.0, duration)
    total_bytes, segments, errors, stalls, stall_seconds = 0, 0, 0, 0, 0.0
    kind = base["kind"]

    if kind == "HLS":
        media_url = ch.url
        try:
            raw, final_url = await _fetch_all(client, ch.url, ch, limit=MANIFEST_MAX)
            text = raw.decode("utf-8", "replace")
            if "#EXT-X-STREAM-INF" in text:
                media_url, _ = pick_variant(text, final_url)
        except ProbeError:
            errors += 1

        seen: deque[str] = deque(maxlen=256)
        last_progress = clock()
        in_stall = False
        stall_start = last_progress

        while clock() < deadline:
            now = clock()
            try:
                raw, base_url = await _fetch_all(client, media_url, ch, limit=MANIFEST_MAX)
                segs = _segments(raw.decode("utf-8", "replace"), base_url)
                todo = [segs[-1]] if not seen else [s for s in segs if s.url not in seen]
                if todo:
                    for s in todo:
                        if clock() >= deadline:
                            break
                        seen.append(s.url)
                        seg_data, _ = await _fetch_all(client, s.url, ch, timeout=min(stall_after, 10.0))
                        if not seg_data:
                            raise ProbeError("Quelle liefert keine Videodaten")
                        total_bytes += len(seg_data)
                        segments += 1
                        if in_stall:
                            stall_seconds += clock() - stall_start
                            in_stall = False
                        last_progress = clock()
                else:
                    since = clock() - last_progress
                    if since >= stall_after and not in_stall:
                        in_stall = True
                        stall_start = last_progress + stall_after
                        stalls += 1
            except ProbeError:
                errors += 1
                if not in_stall:
                    in_stall = True
                    stall_start = now
                    stalls += 1
            left = deadline - clock()
            if left <= 0:
                break
            await sleep(min(poll_interval, left))
        if in_stall:
            stall_seconds += max(0.0, clock() - stall_start)

    elif kind == "DASH":
        last_progress = clock()
        in_stall = False
        stall_start = last_progress
        while clock() < deadline:
            now = clock()
            try:
                raw, _ = await _fetch_all(client, ch.url, ch, limit=MANIFEST_MAX)
                if b"<MPD" not in raw[:4096]:
                    raise ProbeError("DASH-Manifest nicht lesbar")
                total_bytes += len(raw)
                segments += 1
                if in_stall:
                    stall_seconds += clock() - stall_start
                    in_stall = False
                last_progress = clock()
            except ProbeError:
                errors += 1
                if not in_stall:
                    in_stall = True
                    stall_start = now
                    stalls += 1
            left = deadline - clock()
            if left <= 0:
                break
            await sleep(min(poll_interval, left))
        if in_stall:
            stall_seconds += max(0.0, clock() - stall_start)

    else:
        read_timeout = min(stall_after, 6.0)
        while clock() < deadline:
            try:
                async with client.stream("GET", ch.url, headers=upstream_headers(ch),
                                         timeout=httpx.Timeout(6.0, read=read_timeout)) as r:
                    if r.status_code >= 400:
                        raise ProbeError(f"Quelle antwortet mit Status {r.status_code}")
                    async for chunk in r.aiter_bytes():
                        if chunk:
                            total_bytes += len(chunk)
                            segments += 1
                        if clock() >= deadline:
                            break
                    else:
                        if clock() < deadline:
                            errors += 1
                            stalls += 1
                            t0 = clock()
                            await sleep(min(1.0, max(0.0, deadline - t0)))
                            stall_seconds += clock() - t0
            except (httpx.HTTPError, httpx.InvalidURL, ProbeError):
                errors += 1
                stalls += 1
                t0 = clock()
                await sleep(min(poll_interval, max(0.0, deadline - t0)))
                stall_seconds += clock() - t0

    elapsed = max(0.1, clock() - started)
    stability = classify_stability(elapsed, total_bytes, segments, stalls, stall_seconds, errors)
    info = dict(base.get("info") or {})
    if stability != "offline":
        info["stab"] = {"cat": stability, "s": round(elapsed), "stalls": stalls,
                        "stall_s": round(stall_seconds, 1), "err": errors, "kb": round(total_bytes / 1024)}
    return {
        "ok": stability != "offline",
        "stability": stability,
        "kind": base["kind"],
        "media": base["media"],
        "detail": base["detail"],
        "bytes": total_bytes,
        "ms": round(elapsed * 1000),
        "stalls": stalls,
        "stall_seconds": round(stall_seconds, 1),
        "errors": errors,
        "segments": segments,
        "error": base["error"] if stability == "offline" else None,
        "info": info if stability != "offline" else {},
    }


class BatchTest:
    """Tests many channels in the background, cancellable at any time. Parallel, but only a few at a time per
    server: a single server can provide over a thousand channels and would otherwise get blocked. If it doesn't
    respond at all, its remaining channels fail without being fetched.
    Results are in `results` (id, ok, error, info); `status(since)` returns only the new ones."""

    def __init__(self, client: httpx.AsyncClient, on_results, concurrency: int = 12, pause: float = 0.0,
                 timeout: float = 10.0, flush_every: int = 50, probe: Callable[..., dict] | None = None, per_host: int = 2):
        self.client = client
        self.on_results = on_results  # callback with a list (id, ok, error, info): for saving
        self.concurrency, self.pause, self.timeout, self.flush_every = concurrency, pause, timeout, flush_every
        self.probe, self.per_host = probe, per_host
        self.on_done: Callable[[], None] | None = None       # called once after a complete run
        self.running = False
        self.total = self.done = self.ok = self.offline = 0
        self.results: list[tuple[str, bool, str | None, dict]] = []
        self._task: asyncio.Task | None = None
        self._fallbacks = None
        self._primary_lookup = None

    def start(self, channels: list[Channel], *, fallbacks=None, primary_lookup=None) -> None:
        if self.running:
            raise RuntimeError("Test läuft bereits")
        self.running = True
        self.total, self.done, self.ok, self.offline = len(channels), 0, 0, 0
        self.results = []
        self._fallbacks = fallbacks
        self._primary_lookup = primary_lookup
        self._task = asyncio.create_task(self._run(channels))
        # even if the run is cancelled before it started, `running` must not stay stuck
        self._task.add_done_callback(lambda _t: setattr(self, "running", False))

    def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()

    async def wait(self) -> None:
        if self._task:
            await asyncio.gather(self._task, return_exceptions=True)

    async def _run(self, channels: list[Channel]) -> None:
        unsaved: list[tuple[str, bool, str | None, dict]] = []
        waiting: OrderedDict[str, deque[Channel]] = OrderedDict()    # server -> its channels, worked through in turn
        for ch in channels:
            waiting.setdefault(urlsplit(ch.url).hostname or "", deque()).append(ch)
        busy: dict[str, int] = {}
        failed: dict[str, int] = {}                                  # connection errors per server (one success deletes the entry forever)
        reached: set[str] = set()
        freed = asyncio.Event()

        def flush() -> None:
            if unsaved:
                batch, unsaved[:] = list(unsaved), []
                self.on_results(batch)

        def record(ch: Channel, ok: bool, error: str | None, info: dict) -> None:
            item = (ch.id, ok, error, info)
            self.results.append(item)
            unsaved.append(item)
            self.done += 1
            if ok:
                self.ok += 1
            else:
                self.offline += 1
            if len(unsaved) >= self.flush_every:
                flush()

        def dead(host: str) -> bool:
            return host not in reached and failed.get(host, 0) >= DEAD_AFTER

        def take() -> tuple[str, Channel] | None:
            """The next channel of a server that still has room."""
            for host, queue in waiting.items():
                if busy.get(host, 0) < self.per_host or dead(host):
                    ch = queue.popleft()
                    if not queue:
                        del waiting[host]
                    else:
                        waiting.move_to_end(host)
                    return host, ch
            return None

        async def worker() -> None:
            while waiting or any(busy.values()):
                job = take()
                if job is None:
                    freed.clear()
                    await freed.wait()
                    continue
                host, ch = job
                if dead(host):
                    record(ch, False, SKIPPED, {})
                    await asyncio.sleep(0)                           # (without fetching: let the others breathe)
                    continue
                busy[host] = busy.get(host, 0) + 1
                try:
                    prim = self._primary_lookup(ch.id) if self._primary_lookup else ch
                    r = await check_stream_with_fallback(self.client, ch, self._fallbacks, prim, self.timeout, self.probe)
                finally:
                    busy[host] -= 1
                    freed.set()
                if r["ok"]:
                    reached.add(host)
                elif "(Connect" in (r["error"] or ""):
                    failed[host] = failed.get(host, 0) + 1
                record(ch, r["ok"], r["error"], r["info"])
                if self.pause:
                    await asyncio.sleep(self.pause)

        try:
            await asyncio.gather(*(worker() for _ in range(self.concurrency)))
        except asyncio.CancelledError:
            pass  # cancelled by the user or on shutdown: existing results remain valid
        finally:
            flush()
            self.running = False
            done, self.on_done = self.on_done, None
            if done and self.done == self.total:
                done()

    def status(self, since: int = 0) -> dict:
        since = max(0, min(since, len(self.results)))
        fb = self._fallbacks
        return {"running": self.running, "total": self.total, "done": self.done, "ok": self.ok,
                "offline": self.offline, "next": len(self.results),
                "changes": [{"id": i, "ok": ok, "error": err, "info": info,
                             **({"fallback_active": info_fb} if fb is not None and (info_fb := fb.active_info(i)) else {})}
                            for i, ok, err, info in self.results[since:]]}
