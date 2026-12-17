"""Channel inventory: the current playlist, favorites, and running channels that must survive a list switch."""
from __future__ import annotations

import dataclasses
import logging
import time

from app.playlist import Channel, Playlist
from app.store import Store

log = logging.getLogger("channels")
ACTIVE_TTL = 1800  # this long (seconds without a fetch) a running channel stays resolvable even after a list switch
FIELDS = {f.name for f in dataclasses.fields(Channel)}


class ChannelBook:
    def __init__(self, store: Store, playlist: Playlist, fallbacks=None):
        self.store, self.playlist, self.fallbacks = store, playlist, fallbacks
        self.active: dict[str, tuple[Channel, float]] = {}   # channels with a running stream: id -> (channel, last fetch)

    def favorite(self, cid: str) -> Channel | None:
        meta = self.store.favorite_channel(cid)
        return Channel(**{k: v for k, v in meta.items() if k in FIELDS}) if meta else None

    def pin(self, ch: Channel | None) -> None:
        if ch is not None:
            self.active[ch.id] = (ch, time.monotonic())

    def forget_idle(self) -> None:
        now = time.monotonic()
        for cid in [c for c, (_, t) in self.active.items() if now - t >= ACTIVE_TTL]:
            self.active.pop(cid, None)

    def primary(self, cid: str | None) -> Channel | None:
        """Primary channel for the id (without fallback routing): from current playlist, favorites, or active."""
        if not cid:
            return None
        ch = self.playlist.get(cid) or self.favorite(cid)
        if ch is None:
            hit = self.active.get(cid)
            ch = hit[0] if hit and time.monotonic() - hit[1] < ACTIVE_TTL else None
        return ch

    def lookup(self, cid: str | None) -> Channel | None:
        """Channel for the id: from the current playlist, otherwise from favorites or a running stream.
        Applies active multi-list fallback if the primary source is currently failing."""
        ch = self.primary(cid)
        if ch is None:
            return None
        return self.fallbacks.resolve(ch) if self.fallbacks is not None else ch.preferred()

    def kept(self) -> list[Channel]:
        """Favorites and running channels missing from the current playlist."""
        out: dict[str, Channel] = {}
        for cid in self.store.favorites() + list(self.active):
            if self.playlist.get(cid) is None and cid not in out and (ch := self.lookup(cid)) is not None:
                out[cid] = ch
        return list(out.values())

    def with_kept(self) -> list[Channel]:
        return list(self.playlist.channels) + self.kept()

    def sync_favorites(self) -> list[tuple[str, str]]:
        """-> [(old id, new id)] of favorites that moved to a new address in the current list."""
        by_url = {c.url: c.id for c in self.playlist.channels}
        for cid in self.store.favorites():                 # same URL, new id (rktv-plugin was added)
            meta = self.store.favorite_channel(cid) or {}
            new = by_url.get(meta.get("url"))
            if new and new != cid:
                self.store.move_favorite(cid, new)
        moved = []
        missing = [cid for cid in self.store.favorites() if self.playlist.get(cid) is None]
        if self.playlist.channels and missing:
            index = self.index()                          # built once, not once per missing favorite
            for cid in missing:                           # same channel, new address: the old one left the list
                ch = self.successor(self.store.favorite_channel(cid) or {}, index)
                if ch is not None:
                    self.move(cid, ch)
                    moved.append((cid, ch.id))
        favs = set(self.store.favorites())
        self.store.sync_favorites({c.id: c.as_dict() for c in self.playlist.channels if c.id in favs})
        return moved

    def index(self) -> tuple[dict[str, list[Channel]], dict[str, list[Channel]]]:
        """Current list by normalized name and by tvg-id, for the successor search."""
        by_name: dict[str, list[Channel]] = {}
        by_tvg: dict[str, list[Channel]] = {}
        for c in self.playlist.channels:
            by_name.setdefault(_norm(c.name), []).append(c)
            if tvg := _tvg(c.tvg_id):
                by_tvg.setdefault(tvg, []).append(c)
        return by_name, by_tvg

    def candidates(self, meta: dict, index=None) -> list[tuple[int, Channel]]:
        """Channels of the current list that could be this missing favorite: same name or same tvg-id, not a
        favorite yet. -> [(score, channel)], best first (score 2: both match)."""
        by_name, by_tvg = index or self.index()
        name, tvg = _norm(meta.get("name") or ""), _tvg(meta.get("tvg_id"))
        favs = set(self.store.favorites())
        score: dict[str, int] = {}
        found: dict[str, Channel] = {}
        for c in [*(by_name.get(name, []) if name else []), *(by_tvg.get(tvg, []) if tvg else [])]:
            if c.id not in favs:
                score[c.id] = score.get(c.id, 0) + 1
                found[c.id] = c
        return sorted(((score[cid], c) for cid, c in found.items()), key=lambda x: -x[0])

    def successor(self, meta: dict, index=None) -> Channel | None:
        """The one channel in the current list that is this missing favorite under a new address: same name and
        same tvg-id (when the old one had one), not a favorite yet. Ambiguous (two candidates) -> None."""
        name, tvg = _norm(meta.get("name") or ""), _tvg(meta.get("tvg_id"))
        if not name:
            return None
        hits = [c for _, c in self.candidates(meta, index)
                if _norm(c.name) == name and (not tvg or _tvg(c.tvg_id) == tvg)]
        return hits[0] if len(hits) == 1 else None

    def guide_relevant(self) -> set[str]:
        """Channel ids whose guide matters right away: favorites (Plex), series rules and planned recordings."""
        ids = set(self.store.favorites())
        ids |= {r.get("channel_id") for r in self.store.series_rules()}
        ids |= {r.get("channel_id") for r in self.store.recordings() if r.get("status") in ("scheduled", "warming")}
        ids.discard(None)
        return ids

    def move(self, old: str, ch: Channel) -> dict:
        """Hand everything of channel `old` (favorite, Plex number, series rules, planned recordings) to `ch`."""
        moved = self.store.move_channel(old, ch.id, ch.as_dict(), self.store.display_name(old, ch.name))
        log.info("Channel %s moved to %s (%s): %d series rules, %d planned recordings",
                 old, ch.id, ch.name, moved["rules"], moved["recordings"])
        return moved

    def numbered(self) -> list[tuple[int, Channel]]:
        """Favorites with their fixed Plex number."""
        chans = [c for cid in self.store.favorites() if (c := self.lookup(cid)) is not None]
        nums = self.store.plex_numbers([c.id for c in chans])
        return [(nums[c.id], c) for c in chans]

    def by_number(self, num: int) -> Channel | None:
        return next((c for n, c in self.numbered() if n == num), None)

    def view(self, c: Channel, pos: dict[str, int]) -> dict:
        store = self.store
        out = {"id": c.id, "name": store.display_name(c.id, c.name), "original": c.name,
               "logo": c.logo, "group": c.group, "country": c.country,
               "favorite": c.id in pos, "renamed": store.is_renamed(c.id),
               "fav_pos": pos.get(c.id)}
        off = store.offline_info(c.id)
        if off:  # only if offline, to keep the payload small
            out.update(offline=True, offline_msg=off["error"])
        if info := store.info_for(c.id):  # only for tested channels
            out["info"] = info
        if self.fallbacks is not None and (fb := self.fallbacks.active_info(c.id)):
            out["fallback_active"] = fb
        return out


def _norm(name: str) -> str:
    return " ".join(name.casefold().split())


def _tvg(tvg_id: str | None) -> str:
    return (tvg_id or "").strip().lower()
