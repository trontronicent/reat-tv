from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from app.logsetup import mask

log = logging.getLogger("playlist")
EXTINF_RE = re.compile(r'^#EXTINF:(?P<head>(?:"[^"]*"|[^",])*),(?P<name>.*)$')
ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')
COUNTRY_RE = re.compile(r"\.([a-z]{2,3})(?:@|$)")
MAX_FILE_BYTES = 50_000_000       # größer ist keine Senderliste
NETPLUS_DASH = re.compile(r"^(https://viamotionhsi\.netplus\.ch/live/eds/[^/]+)/browser-dash/([^/?]+)\.mpd$")


@dataclass(frozen=True)
class Channel:
    id: str
    name: str
    url: str
    logo: str = ""
    group: str = ""
    country: str = ""
    user_agent: str = ""
    referrer: str = ""
    tvg_id: str = ""
    plugin: str = ""                  # rktv-plugin: dieses Plugin erneuert die Adresse
    origin: str = ""                  # rktv-origin: wo es sie holt

    def as_dict(self) -> dict:
        return asdict(self)

    def preferred(self) -> Channel:
        """Derselbe Sender auf dem besseren Weg, falls es einen gibt. Der DASH-Leser von ffmpeg verliert bei netplus ganze
        Abschnitte (gemessen: 57 % Stille im Ton); dasselbe Programm kommt dort auch als HLS, und das läuft sauber."""
        m = NETPLUS_DASH.match(self.url)
        return replace(self, url=f"{m[1]}/browser-HLS8/{m[2]}.m3u8") if m else self

    @property
    def is_dash(self) -> bool:
        """MPEG-DASH (.mpd): der Browser-Player (hls.js) und die Box-Weiterleitung können nur HLS/TS."""
        return urlsplit(self.url).path.lower().endswith(".mpd")


def channel_id(url: str) -> str:
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:12]


def country_from_tvg_id(tvg_id: str) -> str:
    found = COUNTRY_RE.findall(tvg_id)
    return found[-1] if found else ""


def parse_m3u(text: str) -> list[Channel]:
    channels: list[Channel] = []
    cur: dict | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF"):
            m = EXTINF_RE.match(line)
            if not m:
                cur = None
                continue
            attrs = dict(ATTR_RE.findall(m["head"]))
            cur = {"name": m["name"].strip(), "attrs": attrs,
                   "ua": attrs.get("http-user-agent", ""), "ref": ""}
        elif line.startswith("#EXTVLCOPT:") and cur is not None:
            key, _, val = line[len("#EXTVLCOPT:"):].partition("=")
            if key == "http-user-agent":
                cur["ua"] = val
            elif key == "http-referrer":
                cur["ref"] = val
        elif line.startswith("#"):
            continue
        elif cur is not None:
            a = cur["attrs"]
            plugin, origin = a.get("rktv-plugin", "").strip(), a.get("rktv-origin", "").strip()
            channels.append(Channel(
                id=channel_id(f"{plugin}|{origin}" if plugin and origin else line),      # (eine erneuerte Adresse ist derselbe Sender)
                name=cur["name"] or line,
                url=line,
                logo=a.get("tvg-logo", ""),
                group=a.get("group-title", ""),
                country=country_from_tvg_id(a.get("tvg-id", "")),
                user_agent=cur["ua"],
                referrer=cur["ref"],
                tvg_id=a.get("tvg-id", ""),
                plugin=plugin,
                origin=origin,
            ))
            cur = None
    return channels


def _http_fetch(url: str) -> str:
    r = httpx.get(url, timeout=60, follow_redirects=True)
    r.raise_for_status()
    return r.text


def is_web(source: str) -> bool:
    return source.lower().startswith(("http://", "https://"))


def read_file(path: str) -> str:
    """Eine Liste auf diesem PC. utf-8-sig: Der Windows-Editor schreibt oft eine Kennung an den Anfang der Datei."""
    with open(path, "rb") as f:
        data = f.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("Playlist file too large")
    return data.decode("utf-8-sig", errors="replace")


class Playlist:
    def __init__(self, url: str, cache_path: Path | str, refresh_seconds: int = 86400,
                 fetch: Callable[[str], str] | None = None):
        self.url = url
        self.cache_path = Path(cache_path)
        self.refresh_seconds = refresh_seconds
        self._fetch = fetch or _http_fetch
        self.channels: list[Channel] = []
        self._by_id: dict[str, Channel] = {}
        self.error: str | None = None
        self._lock = threading.RLock()

    def _read(self, source: str) -> str:
        return self._fetch(source) if is_web(source) else read_file(source)

    def _set(self, channels: list[Channel]) -> None:
        seen: set[str] = set()
        uniq = []
        for c in channels:
            if c.id not in seen:
                seen.add(c.id)
                uniq.append(c)
        self.channels = uniq
        self._by_id = {c.id: c for c in uniq}

    def load(self) -> None:
        if self.cache_path.exists():
            self._set(parse_m3u(self.cache_path.read_text(encoding="utf-8", errors="replace")))

    @property
    def cache_age(self) -> float | None:
        if not self.cache_path.exists():
            return None
        return time.time() - self.cache_path.stat().st_mtime

    def refresh(self, force: bool = False) -> bool:
        with self._lock:
            age = self.cache_age
            if not force and age is not None and age < self.refresh_seconds:
                return False
            try:
                text = self._read(self.url)
            except Exception as e:  # Netz/HTTP: alte Liste behalten (der Text von Windows wäre in der Sprache des Systems)
                self.error = f"Playlist nicht ladbar ({e.__class__.__name__})"
                log.warning("Playlist %s failed to load: %s", mask(self.url), type(e).__name__)
                return False
            channels = parse_m3u(text)
            if not channels:
                self.error = "Keine Sender in der Playlist gefunden"
                log.warning("Playlist %s: no channels found", mask(self.url))
                return False
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_text(text, encoding="utf-8")
            self._set(channels)
            self.error = None
            return True

    def peek(self, url: str) -> list[Channel]:
        """Sender einer anderen Liste, ohne sie zu laden. Wirft bei Netz- und Dateifehlern."""
        return parse_m3u(self._read(url))

    def set_url(self, url: str) -> bool:
        with self._lock:
            old = self.url
            self.url = url
            ok = self.refresh(force=True)
            if not ok:
                self.url = old
            return ok

    def get(self, cid: str) -> Channel | None:
        return self._by_id.get(cid)
