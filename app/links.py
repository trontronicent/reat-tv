"""Stream-Adressen, die ablaufen: Ein Plugin holt die neue, sie landet in der lokalen Liste.

Ein Sender nutzt das mit `rktv-plugin` und `rktv-origin` in seiner #EXTINF-Zeile. Nur eingeschaltete Plugins laufen, und nur
lokale Listen werden geändert. Reicht das Plugin ein Ablaufdatum mit, wird rechtzeitig davor erneuert, sonst alle 30 Minuten.
"""
from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from pathlib import Path

from app import epgplugins
from app.epgplugins import Plugin
from app.playlist import Channel, Playlist, is_web

log = logging.getLogger("reat-tv")
MARGIN = 300       # so viele Sekunden vor dem Ablauf wird erneuert
RETRY = 300        # nach einem Versuch frühestens wieder
EVERY = 1800       # ohne Ablaufdatum: so oft


def write_link(path: str, old: str, new: str) -> None:
    """Die Adresse in der Datei ersetzen, alles andere bleibt Byte für Byte (auch im Fehlerfall: erst fertig schreiben, dann tauschen)."""
    data = Path(path).read_bytes()
    lines = data.split(b"\n")
    target = old.encode("utf-8")
    hits = [i for i, line in enumerate(lines) if line.strip() == target]
    if len(hits) != 1:
        raise ValueError("Link not found in the list")
    end = b"\r" if lines[hits[0]].endswith(b"\r") else b""
    lines[hits[0]] = new.encode("utf-8") + end
    tmp = Path(f"{path}.tmp")
    tmp.write_bytes(b"\n".join(lines))
    os.replace(tmp, path)


class Links:
    def __init__(self, playlist: Playlist, find: Callable[[str], Plugin | None], work_dir: Path,
                 renewed: Callable[[str, bool], None], clock: Callable[[], float] = time.time):
        self.playlist, self.find, self.work_dir, self.renewed, self.clock = playlist, find, work_dir, renewed, clock
        self.checked: dict[str, float] = {}
        self.expires: dict[str, int | None] = {}
        self.missing: set[str] = set()          # schon gemeldete Plugins (die Meldung soll nicht jede Minute kommen)

    def due(self, ch: Channel) -> bool:
        now, checked = self.clock(), self.checked.get(ch.id)
        if checked is None:
            return True
        if now - checked < RETRY:
            return False
        ends = self.expires.get(ch.id)
        return now - checked >= EVERY if ends is None else now >= ends - MARGIN

    def tick(self, running: set[str]) -> None:
        if is_web(self.playlist.url):
            return
        for ch in [c for c in self.playlist.channels if c.plugin and self.due(c)]:
            self.renew(ch, ch.id in running)

    def renew(self, ch: Channel, running: bool) -> None:
        self.checked[ch.id] = self.clock()
        plugin = self.find(ch.plugin)
        if plugin is None:
            if ch.plugin not in self.missing:
                self.missing.add(ch.plugin)
                log.warning("Link plugin %s is missing, switched off or has no stream_url", ch.plugin)
            return
        try:
            url, ends = epgplugins.resolve(plugin, ch, self.work_dir)
            self.expires[ch.id] = ends
            if url == ch.url:
                return
            write_link(self.playlist.url, ch.url, url)
        except Exception as e:  # die alte Adresse bleibt stehen, der nächste Versuch kommt von selbst
            log.warning("Link plugin %s failed for %s: %s", ch.plugin, ch.name, type(e).__name__)
            return
        self.playlist.refresh(force=True)
        log.info("New stream link for %s", ch.name)
        self.renewed(ch.id, running and ends is not None)
