"""Schonender Stream-Test: prüft nur, ob eine Quelle Mediendaten liefert, ohne sie zu streamen.

Geholt werden höchstens die Playlist(en) und die ersten Kilobytes eines einzigen Abschnitts der besten
Qualitätsstufe (mehr als 64 KB werden nie gelesen). Kein ffmpeg, keine Dauerverbindung: die Leitung
(WLAN-Hotspot!) bleibt frei.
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

from app.playlist import Channel
from app.proxy import upstream_headers
from app.streaminfo import clean, dash_info, fill_missing, hls_master_info, split_codecs, with_video_bitrate

MANIFEST_MAX = 128 * 1024   # größer ist keine Playlist mehr
PROBE_BYTES = 64 * 1024     # so viel Mediendaten genügen für die Prüfung
TOTAL_TIMEOUT = 12.0
DEAD_AFTER = 3              # so viele Verbindungsfehler ohne einen Erfolg: der Server gilt für diesen Lauf als tot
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


class ProbeError(Exception):
    pass


async def _read_head(client: httpx.AsyncClient, url: str, channel: Channel, limit: int,
                     ranged: bool = False) -> tuple[bytes, str, str, int | None]:
    """Erste `limit` Bytes einer URL; danach wird die Verbindung geschlossen.
    -> (Daten, Content-Type, End-URL, Gesamtgröße der Datei, falls der Server sie nennt).
    `ranged` bittet den Server, nur diese Bytes zu senden (für Segmente; Playlists sind klein, und manche
    Quellen antworten auf Range kaputt)."""
    headers = upstream_headers(channel)
    if ranged:
        headers["Range"] = f"bytes=0-{limit - 1}"
    try:
        async with client.stream("GET", url, headers=headers,
                                 timeout=httpx.Timeout(6, read=6)) as r:
            if r.status_code >= 400:
                raise ProbeError(f"Quelle antwortet mit Status {r.status_code}")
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
    """Beste Qualitätsstufe eines Master-Playlists (höchste Bandbreite, bevorzugt Stufen mit Video).
    -> (URL, Beschreibung). Von ihr wird später nur ein 64-KB-Muster gelesen, das passt also zu Auflösung
    und Bitrate, die wir anzeigen."""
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
    dur: float | None        # Dauer in Sekunden
    key: dict | None         # Verschlüsselung dieses Abschnitts: {"method", "uri", "iv"} (iv als Hex oder None)
    seq: int                 # Mediensequenznummer: IV, wenn die Playlist keinen nennt


def _last_segment(text: str, base: str) -> Segment:
    """Neuester Abschnitt (er ist am ehesten noch vorhanden) samt Dauer und Verschlüsselung."""
    seq0, n, key, dur, seg = 0, 0, None, None, None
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
            seg = Segment(urljoin(base, ln), dur, key, seq0 + n)
            n, dur = n + 1, None
    if seg is None:
        raise ProbeError("Playlist enthält keine Abschnitte")
    return seg


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _dash_init(text: str, mpd_url: str) -> tuple[str | None, str, dict]:
    """DASH-Manifest prüfen. -> (URL des Init-Segments der kleinsten Videostufe oder None, Beschreibung, Info).
    Wirft ProbeError bei unlesbarem oder DRM-geschütztem Manifest."""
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
    """Art der Mediendaten, oder None wenn es keine sind (leer, HTML, Fehlerseite)."""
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
    if b"<MPD" in data[:4096]:  # DASH: Manifest prüfen, nur das kleine Init-Segment der kleinsten Stufe laden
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
        if "#EXT-X-STREAM-INF" in text:  # Master: Eckdaten stehen dort, das Muster kommt von der besten Stufe
            master = hls_master_info(text)
            variant, detail = pick_variant(text, url)
            data, ctype, url, _ = await _read_head(client, variant, ch, MANIFEST_MAX)
            if not data.lstrip().startswith(b"#EXTM3U"):
                raise ProbeError("Playlist der Qualitätsstufe ungültig")
            text = data.decode("utf-8", "replace")
        seg = _last_segment(text, url)
        data, ctype, url, size = await _read_head(client, seg.url, ch, PROBE_BYTES, ranged=True)
    if seg and seg.key:  # verschlüsselt: AES-128 (Schlüssel öffentlich, normaler HLS-Schutz) lesen wir mit
        media = f"HLS ({seg.key['method']})"
        if seg.key["method"] == "AES-128" and seg.key["uri"]:
            key, *_ = await _read_head(client, seg.key["uri"], ch, 64)
            if len(key) != 16:
                raise ProbeError("Schlüssel des verschlüsselten Streams ungültig")
            data = data[: len(data) // 16 * 16]  # CBC arbeitet in 16-Byte-Blöcken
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
    if master:  # Master-Werte haben Vorrang, das Muster füllt Lücken (z. B. Pluto: weder Auflösung noch Codecs im Master)
        info = fill_missing(master, sample)
    else:
        info = dict(sample)
        if size and seg and seg.dur:  # Gesamtbitrate aus Segmentgröße und -dauer
            info["tbr"] = round(size * 8 / seg.dur / 1000)
    return _result(kind, media, detail, len(data), started, clean(with_video_bitrate(info)))


async def check_stream(client: httpx.AsyncClient, ch: Channel, timeout: float = TOTAL_TIMEOUT,
                       probe: Callable[..., dict] | None = None) -> dict:
    """Quelle schonend prüfen. `probe` (optional) liest Codecs/Auflösung aus dem Muster, z. B. mit ffprobe."""
    started = time.monotonic()
    try:
        return await asyncio.wait_for(_probe(client, ch, probe), timeout)
    except ProbeError as e:
        msg = str(e)
    except asyncio.TimeoutError:
        msg = f"Keine Antwort innerhalb von {timeout:.0f} s"
    except Exception as e:  # kaputte Quellen dürfen nie den Test (oder einen ganzen Listen-Lauf) abbrechen
        msg = f"Test fehlgeschlagen ({e.__class__.__name__})"
    return {"ok": False, "kind": "", "media": "", "detail": "", "bytes": 0,
            "ms": round((time.monotonic() - started) * 1000), "error": msg, "info": {}}


class BatchTest:
    """Testet viele Sender im Hintergrund, jederzeit abbrechbar. Parallel, aber je Server nur wenige gleichzeitig: Ein Server
    kann über tausend Sender stellen und sperrte sonst. Antwortet er gar nicht, fallen seine übrigen Sender ohne Abruf aus.
    Die Ergebnisse stehen in `results` (Id, ok, Fehler, Info); `status(since)` liefert nur die neuen."""

    def __init__(self, client: httpx.AsyncClient, on_results, concurrency: int = 12, pause: float = 0.0,
                 timeout: float = 10.0, flush_every: int = 50, probe: Callable[..., dict] | None = None, per_host: int = 2):
        self.client = client
        self.on_results = on_results  # Callback mit einer Liste (Id, ok, Fehler, Info): zum Speichern
        self.concurrency, self.pause, self.timeout, self.flush_every = concurrency, pause, timeout, flush_every
        self.probe, self.per_host = probe, per_host
        self.on_done: Callable[[], None] | None = None       # wird nach einem vollständigen Lauf einmal aufgerufen
        self.running = False
        self.total = self.done = self.ok = self.offline = 0
        self.results: list[tuple[str, bool, str | None, dict]] = []
        self._task: asyncio.Task | None = None

    def start(self, channels: list[Channel]) -> None:
        if self.running:
            raise RuntimeError("Test läuft bereits")
        self.running = True
        self.total, self.done, self.ok, self.offline = len(channels), 0, 0, 0
        self.results = []
        self._task = asyncio.create_task(self._run(channels))
        # auch wenn der Lauf abgebrochen wird, bevor er begonnen hat, darf `running` nicht hängen bleiben
        self._task.add_done_callback(lambda _t: setattr(self, "running", False))

    def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()

    async def wait(self) -> None:
        if self._task:
            await asyncio.gather(self._task, return_exceptions=True)

    async def _run(self, channels: list[Channel]) -> None:
        unsaved: list[tuple[str, bool, str | None, dict]] = []
        waiting: OrderedDict[str, deque[Channel]] = OrderedDict()    # Server -> seine Sender, reihum abgearbeitet
        for ch in channels:
            waiting.setdefault(urlsplit(ch.url).hostname or "", deque()).append(ch)
        busy: dict[str, int] = {}
        failed: dict[str, int] = {}                                  # Verbindungsfehler je Server (ein Erfolg löscht den Eintrag für immer)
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
            """Der nächste Sender eines Servers, der noch Platz hat."""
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
                    await asyncio.sleep(0)                           # (ohne Abruf: den anderen Luft lassen)
                    continue
                busy[host] = busy.get(host, 0) + 1
                try:
                    r = await check_stream(self.client, ch, self.timeout, self.probe)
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
            pass  # Abbruch durch den Nutzer oder beim Beenden: bisherige Ergebnisse bleiben gültig
        finally:
            flush()
            self.running = False
            done, self.on_done = self.on_done, None
            if done and self.done == self.total:
                done()

    def status(self, since: int = 0) -> dict:
        since = max(0, min(since, len(self.results)))
        return {"running": self.running, "total": self.total, "done": self.done, "ok": self.ok,
                "offline": self.offline, "next": len(self.results),
                "changes": [{"id": i, "ok": ok, "error": err, "info": info}
                            for i, ok, err, info in self.results[since:]]}
