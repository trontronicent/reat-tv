from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path

import httpx

from app.epgdb import EpgDb
from app.epgmatch import match_epgshare, match_pluto
from app.playlist import Channel
from app.xmltv import read_channels, read_programmes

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


class EpgError(Exception):
    pass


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
                 clock: Callable[[], float] = time.time):
        self.db = db
        self.work_dir = Path(work_dir)
        self._download = download
        self._clock = clock
        self._lock = threading.Lock()
        self.running = False

    def now(self) -> int:
        return int(self._clock())

    def status(self) -> dict:
        return {**self.db.status(), "running": self.running}

    def refresh_if_stale(self, channels: list[Channel], countries: list[str], max_age: int = 20 * 3600) -> bool:
        updated = self.db.status()["updated"]
        if updated is not None and self.now() - updated < max_age:
            return False
        return self.refresh(channels, countries)

    def refresh(self, channels: list[Channel], countries: list[str]) -> bool:
        """Alle Quellen neu laden. False, wenn schon ein Lauf aktiv ist.
        Reihenfolge: erst die Länder, Pluto zuletzt -> Pluto gewinnt bei doppelter Zuordnung."""
        if not self._lock.acquire(blocking=False):
            return False
        self.running = True
        try:
            now = self.now()
            lo, hi = now - PAST, now + FUTURE
            sources = [(f"epgshare:{c}", EPGSHARE_URL.format(file=COUNTRIES[c]), match_epgshare)
                       for c in countries if c in COUNTRIES]
            sources.append(("pluto", PLUTO_URL, match_pluto))
            for source, url, matcher in sources:
                self._load(source, url, matcher, channels, lo, hi)
            self.db.prune_sources({s for s, _, _ in sources})
            return True
        finally:
            self.running = False
            self._lock.release()

    def _load(self, source: str, url: str, matcher, channels: list[Channel], lo: int, hi: int) -> None:
        self.work_dir.mkdir(parents=True, exist_ok=True)
        path = self.work_dir / (source.replace(":", "_") + ".xml.gz")
        try:
            self._download(url, path)
            mapping = matcher(channels, read_channels(path))
            programmes = list(read_programmes(path, set(mapping.values()), lo, hi))
            self.db.replace_source(source, mapping, programmes)
            self.db.set_status(source, True, "", len(mapping), self.now())
        except Exception as e:  # eine kaputte Quelle darf die anderen nicht stoppen
            log.warning("EPG source %s failed: %s", source, type(e).__name__)
            msg = str(e) if isinstance(e, EpgError) else f"{type(e).__name__}: {e}"
            self.db.set_failed(source, msg[:200], self.now())
        finally:
            path.unlink(missing_ok=True)
