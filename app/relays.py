"""Own live playlists with slate image: one `relay.Relay` per channel and profile, for as long as someone fetches it."""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

from app import relay, slate, upscale
from app.planning import SOURCE_TTL, Planner
from app.playlist import Channel
from app.proxy import upstream_headers
from app.streamtest import pick_variant
from app.tasks import Background

log = logging.getLogger("reat-tv")


class RelayHub:
    def __init__(self, planner: Planner, transcoder, client, background: Background, slate_bytes: bytes | None = None, on_stall=None, on_404=None):
        self.planner, self.transcoder, self.client, self.background = planner, transcoder, client, background
        self.relays: dict[str, relay.Relay] = {}
        self.bad: dict[str, float] = {}                      # channels that can't be relayed: pass through for a while
        self._slate = slate_bytes
        self.on_stall = on_stall
        self.on_404 = on_404

    async def _slate_data(self) -> bytes | None:
        if self._slate is None:
            s = self.planner.settings
            path = await asyncio.to_thread(slate.ensure, s.ffmpeg, s.data_dir / "slate")
            self._slate = path.read_bytes() if path else b""
        return self._slate or None

    async def _watch(self, key: str, rel: relay.Relay) -> None:
        await rel.run()
        if rel.failed:
            log.warning("Slate playlist %s failed", key)
        if rel.failed and "-ai" in key:
            self.planner.ai_bad[key[:12]] = time.monotonic()    # model pipeline failed: use Lanczos next time
        if self.relays.get(key) is rel:
            self.relays.pop(key, None)

    def _local_source(self, key: str) -> relay.LocalSource:
        tx = self.transcoder
        return relay.LocalSource(lambda: tx.read_playlist(key), lambda name: tx.read_file(key, name),
                                 alive=lambda: tx.is_alive(key))

    async def _open(self, ch: Channel, key: str, p, spec, pb, profile: str) -> relay.Relay | None:
        if not p.encodes and time.monotonic() - self.bad.get(ch.id, -1e9) < SOURCE_TTL:
            return None
        data = await self._slate_data()
        if data is None or (p.encodes and not pb["encoder"]):
            return None
        if p.encodes:
            await asyncio.to_thread(self.transcoder.ensure, ch, pb["encoder"], spec, profile)
            src = self._local_source(key)
        else:
            src = relay.HttpSource(self.client, ch.url, upstream_headers(ch), pick_variant,
                                   on_404=(lambda cid=ch.id: self.on_404(cid)) if self.on_404 else None)
        rel = relay.Relay(src, data, on_stall=(lambda cid=ch.id: self.on_stall(cid)) if self.on_stall else None)
        if not p.encodes and not await rel.step():
            self.bad[ch.id] = time.monotonic()                  # encrypted, fMP4, or not live: pass through as before
            return None
        self.relays[key] = rel
        self.background.spawn(self._watch(key, rel))
        return rel

    async def playlist(self, ch: Channel, p, spec, pb) -> str | None:
        """Playlist with slate image for this channel, or None if it can't be delivered this way."""
        profile = upscale.profile_of(p, spec)
        key = f"{ch.id}-{profile}" if profile else ch.id
        rel = self.relays.get(key)
        if rel is not None and rel.closed:
            self.relays.pop(key, None)
            rel = None
        if rel is None:
            rel = await self._open(ch, key, p, spec, pb, profile)
            if rel is None:
                return None
        elif p.encodes and pb["encoder"]:
            await asyncio.to_thread(self.transcoder.ensure, ch, pb["encoder"], spec, profile)   # keeps the job alive, restarts it on failure
        return rel.playlist(f"/relay/{key}/")

    def segment(self, key: str, seq: int) -> bytes | None:
        rel = self.relays.get(key)
        return rel.segment(seq) if rel else None

    def close_channel(self, cid: str) -> None:
        for key in [k for k in self.relays if k == cid or k.startswith(cid + "-")]:
            rel = self.relays.pop(key, None)
            if rel is not None:
                rel.close()
