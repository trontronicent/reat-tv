"""Multi-list fallback pool and runtime failover router.

Caches saved playlists on disk (`data/lists/`) and matches alternative stream URLs for any channel
by `tvg-id` (ignoring @SD/@HD suffixes) and normalized channel name. Per-channel manual overrides
(custom fallback order and blocked URLs) are stored in `store.json` under `fallbacks`.
"""
from __future__ import annotations

import dataclasses
import hashlib
import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from app.logsetup import mask
from app.playlist import Channel, Playlist, is_web, parse_m3u, read_file
from app.store import Store

log = logging.getLogger("fallbacks")
FAIL_COOLDOWN = 1800  # seconds before retrying a URL that failed
LIST_CACHE_TTL = 6 * 3600
DRM_RE = re.compile(r"(?:scrambled|browser-dash-vmx)", re.I)
NAME_NOISE_RE = re.compile(r"\s*(?:\([^)]*\)|\[[^\]]*\]|\b(?:uhd|fhd|hd|sd|4k|de|ch|at|d)\b)", re.I)
NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def _tvg_base(tvg_id: str | None) -> str:
    s = (tvg_id or "").strip().lower()
    return s.split("@", 1)[0] if s else ""


def _clean_name(name: str | None) -> str:
    s = NAME_NOISE_RE.sub("", (name or "").casefold())
    return NON_ALNUM_RE.sub("", s)


def _list_cache_path(cache_dir: Path, url: str) -> Path:
    key = hashlib.sha1(url.encode("utf-8")).hexdigest()[:12]
    return cache_dir / f"{key}.m3u"


def _looks_drm(ch: Channel) -> bool:
    return bool(DRM_RE.search(ch.name) or DRM_RE.search(ch.url))


@dataclass(frozen=True)
class Candidate:
    channel: Channel
    list_url: str
    score: int
    list_rank: int


class FallbackPool:
    def __init__(self, store: Store, playlist: Playlist, cache_dir: Path,
                 fetcher: Callable[[str], str] | None = None,
                 clock: Callable[[], float] = time.time):
        self.store = store
        self.playlist = playlist
        self.cache_dir = Path(cache_dir)
        self._fetcher = fetcher
        self.clock = clock
        self._lock = threading.RLock()
        self._lists: dict[str, list[Channel]] = {}
        self._bad: dict[tuple[str, str], float] = {}     # (channel_id, url) -> expires_at
        self._using: dict[str, tuple[str, str]] = {}     # channel_id -> (list_url, url)

    def _saved_list_urls(self) -> list[str]:
        rows = self.store.get_setting("saved_lists") or []
        urls = [r["url"] for r in rows if isinstance(r, dict) and r.get("url")]
        if self.playlist.url and self.playlist.url not in urls:
            urls.insert(0, self.playlist.url)
        return urls

    def store_list_text(self, url: str, text: str) -> list[Channel]:
        """Parse and cache a saved list's M3U text."""
        chans = parse_m3u(text)
        if is_web(url):
            try:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                _list_cache_path(self.cache_dir, url).write_text(text, encoding="utf-8")
            except OSError:
                pass
        with self._lock:
            self._lists[url] = chans
        return chans

    def load_cached_list(self, url: str) -> list[Channel]:
        """Return channels of a saved list from memory or local cache (no network)."""
        if url == self.playlist.url:
            return list(self.playlist.channels)
        with self._lock:
            if url in self._lists:
                return self._lists[url]
        try:
            if not is_web(url):
                text = read_file(url)
            else:
                path = _list_cache_path(self.cache_dir, url)
                if not path.exists():
                    return []
                text = path.read_text(encoding="utf-8", errors="replace")
            chans = parse_m3u(text)
        except OSError:
            return []
        with self._lock:
            self._lists[url] = chans
        return chans

    def refresh_list(self, url: str, force: bool = False) -> bool:
        """Fetch and cache a single saved list."""
        if url == self.playlist.url:
            return True
        if not is_web(url):
            try:
                text = read_file(url)
            except OSError:
                return False
            with self._lock:
                self._lists[url] = parse_m3u(text)
            return True
        path = _list_cache_path(self.cache_dir, url)
        if not force and path.exists() and (self.clock() - path.stat().st_mtime) < LIST_CACHE_TTL:
            self.load_cached_list(url)
            return True
        fetch = self._fetcher or self.playlist._fetch
        try:
            text = fetch(url)
        except Exception as e:
            log.debug("Fallback list %s could not be fetched: %s", mask(url), type(e).__name__)
            self.load_cached_list(url)
            return False
        self.store_list_text(url, text)
        return True

    def warm_saved_lists(self, force: bool = False) -> None:
        """Ensure all saved lists are cached for fallback matching."""
        for url in self._saved_list_urls():
            self.refresh_list(url, force=force)

    def _raw_candidates(self, ch: Channel) -> list[Candidate]:
        """All matching channels across all saved lists (excluding the channel's own URL and DRM)."""
        primary_url = ch.preferred().url
        tvg = _tvg_base(ch.tvg_id)
        name = _clean_name(ch.name)
        seen_urls: set[str] = {ch.url, primary_url}
        out: list[Candidate] = []

        for rank, list_url in enumerate(self._saved_list_urls()):
            for cand in self.load_cached_list(list_url):
                pref = cand.preferred()
                if pref.url in seen_urls or cand.url in seen_urls or _looks_drm(cand):
                    continue
                score = 0
                ctvg = _tvg_base(cand.tvg_id)
                cname = _clean_name(cand.name)
                if tvg and ctvg and tvg == ctvg:
                    score += 2
                if len(name) >= 3 and cname and name == cname:
                    score += 1
                if score > 0:
                    seen_urls.add(pref.url)
                    seen_urls.add(cand.url)
                    out.append(Candidate(pref, list_url, score, rank))
        out.sort(key=lambda c: (-c.score, c.list_rank))
        return out

    def candidates(self, ch: Channel, include_blocked: bool = False) -> list[dict]:
        """Ordered fallback candidates for `ch`, applying manual order and blocked URLs."""
        cfg = self.store.fallbacks_for(ch.id)
        order: list[str] = list(cfg.get("order") or [])
        blocked: set[str] = set(cfg.get("blocked") or [])
        raw = self._raw_candidates(ch)
        by_url = {c.channel.url: c for c in raw}

        ordered: list[Candidate] = []
        used: set[str] = set()
        for u in order:
            if u in by_url and u not in used:
                ordered.append(by_url[u])
                used.add(u)
            elif u not in used and u != ch.url and u != ch.preferred().url:
                # Keep manually pinned URL even if its source list is temporarily uncached
                ordered.append(Candidate(Channel(id=ch.id, name=ch.name, url=u), "", 0, 999))
                used.add(u)
        for c in raw:
            if c.channel.url not in used:
                ordered.append(c)
                used.add(c.channel.url)

        active_url = self._active_url(ch.id)
        result = []
        for c in ordered:
            is_blocked = c.channel.url in blocked
            if is_blocked and not include_blocked:
                continue
            off = self.store.offline_info(c.channel.id)
            result.append({
                "url": c.channel.url,
                "name": c.channel.name,
                "host": urlsplit(c.channel.url).hostname or "",
                "list": c.list_url,
                "score": c.score,
                "offline": bool(off),
                "pinned": c.channel.url in order,
                "blocked": is_blocked,
                "active": c.channel.url == active_url,
                "channel": c.channel,
            })
        return result

    def _is_bad(self, cid: str, url: str) -> bool:
        now = self.clock()
        with self._lock:
            until = self._bad.get((cid, url))
            if until is None:
                return False
            if now >= until:
                self._bad.pop((cid, url), None)
                return False
            return True

    def _active_url(self, cid: str) -> str | None:
        with self._lock:
            hit = self._using.get(cid)
            return hit[1] if hit else None

    def active_info(self, cid: str) -> dict | None:
        with self._lock:
            hit = self._using.get(cid)
            if not hit:
                return None
            return {"list": hit[0], "url": hit[1], "host": urlsplit(hit[1]).hostname or ""}

    def _wrap(self, primary: Channel, fb: Channel) -> Channel:
        """Keep the primary channel's identity (id, name, logo, group, tvg_id) while using fb's stream."""
        return dataclasses.replace(
            fb.preferred(),
            id=primary.id,
            name=primary.name,
            logo=primary.logo or fb.logo,
            group=primary.group or fb.group,
            country=primary.country or fb.country,
            tvg_id=primary.tvg_id or fb.tvg_id,
        )

    def resolve(self, primary: Channel) -> Channel:
        """Return primary channel if healthy, otherwise the best healthy fallback under the same channel id."""
        pref = primary.preferred()
        if not self._is_bad(primary.id, pref.url):
            with self._lock:
                self._using.pop(primary.id, None)
            return pref
        for row in self.candidates(primary, include_blocked=False):
            cand: Channel = row["channel"]
            if self._is_bad(primary.id, cand.url):
                continue
            with self._lock:
                self._using[primary.id] = (row["list"], cand.url)
            return self._wrap(primary, cand)
        with self._lock:
            self._using.pop(primary.id, None)
        return pref

    def report_failure(self, primary: Channel, failed_url: str) -> Channel | None:
        """Mark `failed_url` as bad for FAIL_COOLDOWN and return the next healthy fallback (if any)."""
        with self._lock:
            self._bad[(primary.id, failed_url)] = self.clock() + FAIL_COOLDOWN
        nxt = self.resolve(primary)
        if nxt.url != failed_url and not self._is_bad(primary.id, nxt.url):
            log.warning("Fallback for %s: %s -> %s", primary.name, mask(failed_url), mask(nxt.url))
            return nxt
        return None

    def report_ok(self, cid: str, url: str) -> None:
        with self._lock:
            self._bad.pop((cid, url), None)

    def reset(self, cid: str) -> None:
        """Clear runtime failure state for `cid` so the primary source is tried again."""
        with self._lock:
            for key in [k for k in self._bad if k[0] == cid]:
                self._bad.pop(key, None)
            self._using.pop(cid, None)
