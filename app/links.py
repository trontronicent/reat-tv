"""Stream links that expire: a plugin fetches the new one, which lands in the local list.

A channel opts into this via `rktv-plugin` and `rktv-origin` in its #EXTINF line. Only enabled plugins run, and only
local lists are modified. If the plugin supplies an expiry date, it's renewed shortly before that, otherwise every 30 minutes.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path

from app import epgplugins
from app.epgplugins import Plugin
from app.playlist import Channel, Playlist, is_web

log = logging.getLogger("reat-tv")
MARGIN = 300       # renew this many seconds before expiry
RETRY = 300        # after an attempt, not sooner than this
EVERY = 1800       # without an expiry date: how often
RETRY_404 = 60     # after a 404 on the stream: retry every minute
MAX_404_RETRIES = 3


def write_link(path: str, old: str, new: str) -> None:
    """Replace the address in the file, everything else stays byte-for-byte (even on failure: write fully first, then swap)."""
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
        self.missing: set[str] = set()          # plugins already reported (the warning shouldn't repeat every minute)
        self._lock = threading.Lock()
        self._retry_404_left: dict[str, int] = {}
        self._retry_404_at: dict[str, float] = {}
        self._exhausted_404_url: dict[str, str] = {}

    def report_404(self, cid: str) -> None:
        """Schedule up to MAX_404_RETRIES link re-fetches (1 minute apart) when a stream returns 404."""
        if is_web(self.playlist.url):
            return
        ch = next((c for c in self.playlist.channels if c.id == cid and c.plugin), None)
        if ch is None:
            return
        with self._lock:
            if self._exhausted_404_url.get(cid) == ch.url or self._retry_404_left.get(cid, 0) > 0:
                return
            self._retry_404_left[cid] = MAX_404_RETRIES
            self._retry_404_at[cid] = self.clock()

    def _clear_404_retry(self, cid: str) -> None:
        with self._lock:
            self._retry_404_left.pop(cid, None)
            self._retry_404_at.pop(cid, None)
            self._exhausted_404_url.pop(cid, None)

    def _advance_404_retry(self, ch: Channel) -> None:
        with self._lock:
            left = self._retry_404_left.get(ch.id, 0) - 1
            if left > 0:
                self._retry_404_left[ch.id] = left
                self._retry_404_at[ch.id] = self.clock() + RETRY_404
            else:
                self._retry_404_left.pop(ch.id, None)
                self._retry_404_at.pop(ch.id, None)
                self._exhausted_404_url[ch.id] = ch.url

    def due(self, ch: Channel) -> bool:
        now = self.clock()
        with self._lock:
            if self._retry_404_left.get(ch.id, 0) > 0:
                return now >= self._retry_404_at.get(ch.id, 0.0)
        checked = self.checked.get(ch.id)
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
        with self._lock:
            retrying_404 = self._retry_404_left.get(ch.id, 0) > 0
        self.checked[ch.id] = self.clock()
        plugin = self.find(ch.plugin)
        if plugin is None:
            if ch.plugin not in self.missing:
                self.missing.add(ch.plugin)
                log.warning("Link plugin %s is missing, switched off or has no stream_url", ch.plugin)
            if retrying_404:
                self._clear_404_retry(ch.id)
            return
        try:
            url, ends = epgplugins.resolve(plugin, ch, self.work_dir)
            self.expires[ch.id] = ends
            if url == ch.url:
                if retrying_404:
                    self._advance_404_retry(ch)
                return
            write_link(self.playlist.url, ch.url, url)
        except Exception as e:  # the old address stays in place, the next attempt comes on its own
            log.warning("Link plugin %s failed for %s: %s", ch.plugin, ch.name, type(e).__name__)
            if retrying_404:
                self._advance_404_retry(ch)
            return
        self._clear_404_retry(ch.id)
        self.playlist.refresh(force=True)
        log.info("New stream link for %s", ch.name)
        self.renewed(ch.id, running and (ends is not None or retrying_404))
