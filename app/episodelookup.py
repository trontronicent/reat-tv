"""Season/episode from the internet when the guide doesn't say (series recordings only).

TVmaze (no key) knows German productions with their German episode titles (Der Bergdoktor, Die Rosenheim-Cops);
dubbed series only have their original episode titles there. A result only *labels* a recording (S03E01): it never
decides that an airing is a duplicate (app/series.py), because a fuzzy title match can be wrong.

Resilient by design: every answer, also "not found" and errors, is cached in the EPG database with a lifetime, calls
are spaced out and time out quickly, and a failing service just means no label until the next try.
Only the series title goes out, with a generic User-Agent.
"""
from __future__ import annotations

import difflib
import json
import logging
import re
import threading
import time

import httpx

from app.episodes import Number, norm

log = logging.getLogger("dvr")

TVMAZE = "https://api.tvmaze.com"
USER_AGENT = "ReatTV/1.0 (episode lookup)"
SHOW_TTL, NO_SHOW_TTL, ERROR_TTL = 30 * 86400, 7 * 86400, 3600
EPISODES_TTL = 3 * 86400
MIN_GAP_S = 0.6          # TVmaze allows 20 calls per 10 s
PART_RE = re.compile(r"\s*\((\d{1,2})\)\s*$|\s*[-–:]?\s*Teil\s+(\d{1,2})\s*$", re.I)

SCHEMA = """
CREATE TABLE IF NOT EXISTS lookup_show(
    provider TEXT NOT NULL, title TEXT NOT NULL, show_id TEXT, name TEXT, checked INTEGER NOT NULL, ttl INTEGER NOT NULL,
    PRIMARY KEY (provider, title));
CREATE TABLE IF NOT EXISTS lookup_episodes(
    provider TEXT NOT NULL, show_id TEXT NOT NULL, data TEXT NOT NULL, fetched INTEGER NOT NULL,
    PRIMARY KEY (provider, show_id));
"""


def split_part(sub_title: str) -> tuple[str, int | None]:
    """'Allein (2)' -> ('Allein', 2); 'Doppelt - Teil 1' -> ('Doppelt', 1)."""
    m = PART_RE.search(sub_title or "")
    if not m:
        return sub_title, None
    return sub_title[:m.start()], int(m.group(1) or m.group(2))


def match_episode(episodes: list[dict], sub_title: str) -> Number | None:
    """episodes: [{"season", "number", "name"}]. Exact normalized name first, then one clearly similar one."""
    base, part = split_part(sub_title)
    want = norm(base)
    if len(want) < 3:
        return None
    by_name: dict[str, list[dict]] = {}
    for e in episodes:
        if e.get("name") and e.get("number") is not None:
            by_name.setdefault(norm(e["name"]), []).append(e)
    hits = by_name.get(norm(sub_title))      # the service names the episode "Allein (2)" itself: no extra part
    if hits:
        part = None
    else:
        hits = by_name.get(want)
    if not hits:
        close = difflib.get_close_matches(want, list(by_name), n=2, cutoff=0.88)
        if len(close) == 1 or (len(close) == 2 and difflib.SequenceMatcher(None, want, close[0]).ratio() >
                               difflib.SequenceMatcher(None, want, close[1]).ratio() + 0.05):
            hits = by_name[close[0]]
    if not hits or len({(e.get("season"), e["number"]) for e in hits}) != 1:
        return None
    e = hits[0]
    return Number(e.get("season"), e["number"], part, "tvmaze")


class EpisodeLookup:
    def __init__(self, con, lock: threading.RLock, *, client: httpx.Client | None = None, clock=time.time):
        self._con, self._lock = con, lock
        self._client = client
        self._clock = clock
        self._last = 0.0
        with self._lock:
            self._con.executescript(SCHEMA)

    def _http(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=8, follow_redirects=True)
        return self._client

    def _get(self, path: str, params: dict) -> httpx.Response:
        gap = MIN_GAP_S - (time.monotonic() - self._last)
        if gap > 0:
            time.sleep(gap)
        self._last = time.monotonic()
        return self._http().get(TVMAZE + path, params=params)

    def _show(self, title: str) -> str | None:
        key, now = norm(title), int(self._clock())
        with self._lock:
            row = self._con.execute("SELECT show_id, checked, ttl FROM lookup_show WHERE provider='tvmaze' AND title=?",
                                    (key,)).fetchone()
        if row and now - row[1] < row[2]:
            return row[0]
        show_id, name, ttl = None, None, NO_SHOW_TTL
        try:
            r = self._get("/singlesearch/shows", {"q": title})
            if r.status_code == 200:
                j = r.json()
                # the search also returns loose hits ("Kiwi" -> "Kiwi Living"): only take the same title
                if difflib.SequenceMatcher(None, key, norm(j.get("name", ""))).ratio() >= 0.9:
                    show_id, name, ttl = str(j["id"]), j.get("name"), SHOW_TTL
            elif r.status_code != 404:
                ttl = ERROR_TTL
        except (httpx.HTTPError, ValueError, KeyError) as e:
            log.info("episode lookup: TVmaze search failed (%s)", type(e).__name__)
            ttl = ERROR_TTL
        with self._lock:
            self._con.execute("INSERT OR REPLACE INTO lookup_show VALUES ('tvmaze', ?, ?, ?, ?, ?)", (key, show_id, name, now, ttl))
        return show_id

    def _episodes(self, show_id: str) -> list[dict]:
        now = int(self._clock())
        with self._lock:
            row = self._con.execute("SELECT data, fetched FROM lookup_episodes WHERE provider='tvmaze' AND show_id=?",
                                    (show_id,)).fetchone()
        if row and now - row[1] < EPISODES_TTL:
            return json.loads(row[0])
        try:
            r = self._get(f"/shows/{show_id}/episodes", {"specials": 1})
            r.raise_for_status()
            eps = [{"season": e.get("season"), "number": e.get("number"), "name": e.get("name") or "",
                    "airdate": e.get("airdate") or ""} for e in r.json()]
        except (httpx.HTTPError, ValueError) as e:
            log.info("episode lookup: TVmaze episodes of %s failed (%s)", show_id, type(e).__name__)
            return json.loads(row[0]) if row else []           # an old list is better than none
        with self._lock:
            self._con.execute("INSERT OR REPLACE INTO lookup_episodes VALUES ('tvmaze', ?, ?, ?)",
                              (show_id, json.dumps(eps, ensure_ascii=False), now))
        return eps

    def lookup(self, title: str, sub_title: str) -> Number | None:
        """Never raises: no answer is None."""
        if not title or not sub_title:
            return None
        try:
            show_id = self._show(title)
            return match_episode(self._episodes(show_id), sub_title) if show_id else None
        except Exception:
            log.exception("episode lookup failed for %r", title)
            return None
