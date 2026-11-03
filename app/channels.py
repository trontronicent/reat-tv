"""Channel inventory: the current playlist, favorites, and running channels that must survive a list switch."""
from __future__ import annotations

import dataclasses
import time

from app.playlist import Channel, Playlist
from app.store import Store

ACTIVE_TTL = 1800  # this long (seconds without a fetch) a running channel stays resolvable even after a list switch
FIELDS = {f.name for f in dataclasses.fields(Channel)}


class ChannelBook:
    def __init__(self, store: Store, playlist: Playlist):
        self.store, self.playlist = store, playlist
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

    def lookup(self, cid: str | None) -> Channel | None:
        """Channel for the id: from the current playlist, otherwise from favorites or a running stream.
        This way favorites and running streams survive a playlist switch."""
        if not cid:
            return None
        ch = self.playlist.get(cid) or self.favorite(cid)
        if ch is None:
            hit = self.active.get(cid)
            ch = hit[0] if hit and time.monotonic() - hit[1] < ACTIVE_TTL else None
        return ch.preferred() if ch else None

    def kept(self) -> list[Channel]:
        """Favorites and running channels missing from the current playlist."""
        out: dict[str, Channel] = {}
        for cid in self.store.favorites() + list(self.active):
            if self.playlist.get(cid) is None and cid not in out and (ch := self.lookup(cid)) is not None:
                out[cid] = ch
        return list(out.values())

    def with_kept(self) -> list[Channel]:
        return list(self.playlist.channels) + self.kept()

    def sync_favorites(self) -> None:
        by_url = {c.url: c.id for c in self.playlist.channels}
        for cid in self.store.favorites():                 # same URL, new id (rktv-plugin was added)
            meta = self.store.favorite_channel(cid) or {}
            new = by_url.get(meta.get("url"))
            if new and new != cid:
                self.store.move_favorite(cid, new)
        favs = set(self.store.favorites())
        self.store.sync_favorites({c.id: c.as_dict() for c in self.playlist.channels if c.id in favs})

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
        return out
