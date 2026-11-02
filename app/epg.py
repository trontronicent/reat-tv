from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import httpx

from app import epgplugins
from app.epgdb import EpgDb, fill_stops
from app.epgmatch import match_epgshare, match_labels, match_pluto
from app.epgplugins import Plugin
from app.playlist import Channel
from app.xmltv import Programme, read_channels, read_programmes

log = logging.getLogger("epg")

PLUTO_URL = "https://i.mjh.nz/PlutoTV/all.xml.gz"
EPGSHARE_URL = "https://epgshare01.online/epgshare01/epg_ripper_{file}.xml.gz"
# Ländercode -> Dateiname (nur Dateien, die es wirklich gibt; US1/CA1/RU1 liefern 404)
COUNTRIES = {"at": "AT1", "au": "AU1", "br": "BR1", "ch": "CH1", "de": "DE1", "es": "ES1", "fr": "FR1",
             "it": "IT1", "nl": "NL1", "pl": "PL1", "tr": "TR1", "uk": "UK1", "us2": "US2"}
LABELS = {"at": "Österreich", "au": "Australien", "br": "Brasilien", "ch": "Schweiz", "de": "Deutschland",
          "es": "Spanien", "fr": "Frankreich", "it": "Italien", "nl": "Niederlande", "pl": "Polen",
          "tr": "Türkei", "uk": "Großbritannien", "us2": "USA"}
DEFAULT_COUNTRIES = ("de", "at", "ch")
MAX_BYTES = 80 * 1024 * 1024
PAST = 2 * 3600      # Sendungen ab jetzt - 2 h behalten
FUTURE = 48 * 3600   # bis jetzt + 48 h
COVER = 12 * 3600    # so viel ab jetzt muss eine Quelle für einen Sender haben, sonst darf die nächste es versuchen
BUILT_IN = (("pluto", "Pluto TV"), ("epgshare", "epgshare01"))     # in dieser Reihenfolge, wenn nichts anderes gewählt ist


class EpgError(Exception):
    pass


@dataclass(frozen=True)
class Source:
    id: str
    load: Callable[[list[Channel], int, int], tuple[dict[str, str], list[Programme]]]     # (Sender -> EPG-ID, Sendungen)


def write_limited(chunks: Iterable[bytes], dest: Path, max_bytes: int) -> None:
    total = 0
    with open(dest, "wb") as f:
        for chunk in chunks:
            total += len(chunk)
            if total > max_bytes:
                raise EpgError(f"Datei größer als {max_bytes // 2**20} MB")
            f.write(chunk)


def download(url: str, dest: Path) -> None:
    timeout = httpx.Timeout(30, read=120)
    with httpx.stream("GET", url, timeout=timeout, follow_redirects=True) as r:
        if r.status_code != 200:
            raise EpgError(f"HTTP {r.status_code}")
        declared = int(r.headers.get("content-length") or 0)
        if declared > MAX_BYTES:
            raise EpgError(f"Datei größer als {MAX_BYTES // 2**20} MB")
        write_limited(r.iter_bytes(1 << 16), dest, MAX_BYTES)


class EpgService:
    def __init__(self, db: EpgDb, work_dir: Path | str, download: Callable[[str, Path], None] = download,
                 clock: Callable[[], float] = time.time, plugin_dir: Path | str | None = None):
        self.db = db
        self.work_dir = Path(work_dir)
        self.plugin_dir = Path(plugin_dir) if plugin_dir else None
        self._download = download
        self._clock = clock
        self._lock = threading.Lock()
        self.running = False

    def now(self) -> int:
        return int(self._clock())

    def status(self) -> dict:
        return {**self.db.status(), "running": self.running}

    def catalog(self, prefs: dict | None = None) -> list[dict]:
        """Alle Quellen in der gewählten Reihenfolge. Eingebaute sind von sich aus an, neue Plugins aus."""
        prefs = prefs or {}
        found = epgplugins.discover(self.plugin_dir)
        rows = [{"id": i, "name": n, "kind": "built-in", "error": "", "enabled": True} for i, n in BUILT_IN]
        rows += [{"id": p.id, "name": p.name, "kind": p.kind, "error": p.error, "enabled": False} for p in found]
        on, order = prefs.get("on", {}), prefs.get("order", [])
        for r in rows:
            r["enabled"] = bool(on.get(r["id"], r["enabled"])) and not r["error"]
        rank = {sid: i for i, sid in enumerate(order)}
        return sorted(rows, key=lambda r: rank.get(r["id"], len(rank)))

    def link_plugin(self, name: str, prefs: dict | None = None) -> Plugin | None:
        """Das Plugin zu `rktv-plugin`, wenn es eingeschaltet ist."""
        on = {r["id"] for r in self.catalog(prefs) if r["enabled"]}
        return next((p for p in epgplugins.discover(self.plugin_dir)
                     if p.id == f"plugin:{name}" and p.id in on and p.kind == "python" and p.links), None)

    def _sources(self, countries: list[str], prefs: dict | None) -> list[Source]:
        plugins = {p.id: p for p in epgplugins.discover(self.plugin_dir)}
        out: list[Source] = []
        for row in self.catalog(prefs):
            if not row["enabled"]:
                continue
            if row["id"] == "pluto":
                out.append(self._xmltv("pluto", PLUTO_URL, match_pluto))
            elif row["id"] == "epgshare":
                out += [self._xmltv(f"epgshare:{c}", EPGSHARE_URL.format(file=COUNTRIES[c]), match_epgshare)
                        for c in countries if c in COUNTRIES]
            else:
                out.append(self._plugin(plugins[row["id"]]))
        return out

    def _xmltv(self, source: str, url: str, matcher) -> Source:
        return Source(source, partial(self._load_xmltv, source, url, matcher))

    def _plugin(self, plugin: Plugin) -> Source:
        if plugin.kind == "json":
            return self._xmltv(plugin.id, plugin.url, partial(match_epgshare, by=plugin.match))
        return Source(plugin.id, partial(self._load_python, plugin))

    def _load_xmltv(self, source: str, url: str, matcher, channels: list[Channel], lo: int, hi: int):
        self.work_dir.mkdir(parents=True, exist_ok=True)
        path = self.work_dir / (source.replace(":", "_") + ".xml.gz")
        try:
            self._download(url, path)
            mapping = matcher(channels, read_channels(path))
            return mapping, list(read_programmes(path, set(mapping.values()), lo, hi))
        finally:
            path.unlink(missing_ok=True)

    def _load_python(self, plugin: Plugin, channels: list[Channel], lo: int, hi: int):
        rows = epgplugins.programmes(epgplugins.run(plugin, channels, lo, hi, self.work_dir), lo, hi)
        return match_labels(channels, {p.epg_id for p in rows}), rows

    def refresh_if_stale(self, channels: list[Channel], countries: list[str], max_age: int = 20 * 3600,
                         prefs: dict | None = None) -> bool:
        updated = self.db.status()["updated"]
        if updated is not None and self.now() - updated < max_age:
            return False
        return self.refresh(channels, countries, prefs)

    def refresh(self, channels: list[Channel], countries: list[str], prefs: dict | None = None) -> bool:
        """Alle Quellen der Reihe nach laden. False, wenn schon ein Lauf aktiv ist.
        Jede Quelle bekommt nur die Sender, für die die Quellen vor ihr zu wenig haben. Vorne gewinnt.
        Ohne Sender (Liste noch nicht da) läuft nichts: Der leere Lauf gälte sonst 20 Stunden als frisch."""
        if not channels or not self._lock.acquire(blocking=False):
            return False
        self.running = True
        try:
            now = self.now()
            sources = self._sources(countries, prefs)
            have: dict[str, int] = {}                          # Sender -> abgedeckte Sekunden der nächsten COVER
            for source in sources:
                wanted = [ch for ch in channels if have.get(ch.id, 0) < COVER]
                self._load(source, wanted, have, now)
            self.db.prune_sources({s.id for s in sources})
            return True
        finally:
            self.running = False
            self._lock.release()

    def _load(self, source: Source, wanted: list[Channel], have: dict[str, int], now: int) -> None:
        if not wanted:                                         # nichts offen: gar nicht erst laden
            self.db.replace_source(source.id, {}, [])
            self.db.set_status(source.id, True, "", 0, self.now())
            return
        try:
            mapping, programmes = source.load(wanted, now - PAST, now + FUTURE)
            rows = fill_stops(programmes)
            covers = _coverage(rows, now, now + COVER)
            better = {cid: eid for cid, eid in mapping.items() if covers.get(eid, 0) > have.get(cid, 0)}
            kept = set(better.values())
            self.db.replace_source(source.id, better, [p for p in rows if p.epg_id in kept])
            self.db.set_status(source.id, True, "", len(better), self.now())
            have.update({cid: covers[eid] for cid, eid in better.items()})
        except Exception as e:  # eine kaputte Quelle darf die anderen nicht stoppen
            log.warning("EPG source %s failed: %s", source.id, type(e).__name__)
            msg = str(e) if isinstance(e, (EpgError, RuntimeError)) else f"{type(e).__name__}: {e}"
            self.db.set_failed(source.id, msg[:200], self.now())
            for cid, seconds in self.db.coverage(source.id, now, now + COVER).items():     # ihre alten Daten gelten weiter
                have[cid] = max(have.get(cid, 0), seconds)


def _coverage(rows: list[Programme], lo: int, hi: int) -> dict[str, int]:
    out: dict[str, int] = {}
    for p in rows:
        seconds = min(p.stop, hi) - max(p.start, lo)
        if seconds > 0:
            out[p.epg_id] = out.get(p.epg_id, 0) + seconds
    return out
