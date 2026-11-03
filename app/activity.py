"""What's currently running where: browser windows, Plex tuner, TV box. This determines when a channel's jobs may end."""
from __future__ import annotations

import time
from collections import Counter

VIEWER_TTL = 30       # seconds without a heartbeat before a browser window no longer counts as watching
MAX_VIEWERS = 200


class Activity:
    def __init__(self, release):
        self.release = release                               # release(cid): ends a channel's jobs
        self.viewers: dict[str, tuple[str, float]] = {}      # browser windows: client -> (channel id, last heartbeat)
        self.plex_playing: dict[int, str] = {}               # running Plex streams: stream -> channel id
        self.plex_piped: dict[int, str] = {}                 # of those, via the pipeline
        self.tuners_busy = 0
        self.box: str | None = None                          # channel most recently sent to the TV box
        self.requested: dict[str, float] = {}                # channel -> last playlist fetch (for the overview)

    def plex_streams(self) -> dict[str, int]:
        """How many Plex streams are running per channel (Plex can fetch the same channel multiple times)."""
        return dict(Counter(self.plex_playing.values()))

    def browser_streams(self) -> dict[str, int]:
        """How many browser windows are watching per channel (each one checks in regularly)."""
        now = time.monotonic()
        for client in [k for k, (_, seen) in self.viewers.items() if now - seen > VIEWER_TTL]:
            del self.viewers[client]
        return dict(Counter(cid for cid, _ in self.viewers.values()))

    def stream_count(self) -> int:
        return sum(self.browser_streams().values()) + sum(self.plex_streams().values()) + (1 if self.box else 0)

    def in_use(self, cid: str) -> bool:
        return cid in self.browser_streams() or cid in self.plex_streams() or self.box == cid

    def release_if_unused(self, cid: str | None) -> None:
        """If a window switches channels and nobody else is using it, its jobs end right away (instead of only after
        going idle): otherwise, flipping through channels would leave every channel's ffmpeg processes and upscaling running."""
        if not cid or self.in_use(cid):
            return
        self.release(cid)
        self.requested.pop(cid, None)

    def report_viewing(self, client: str, cid: str | None) -> None:
        """A browser window reports which channel it's currently playing (None: nothing)."""
        old = self.viewers.get(client, (None,))[0]
        if cid:
            if len(self.viewers) >= MAX_VIEWERS and client not in self.viewers:
                self.browser_streams()                       # drop stale entries first
            if len(self.viewers) < MAX_VIEWERS or client in self.viewers:
                self.viewers[client] = (cid, time.monotonic())
        else:
            self.viewers.pop(client, None)
        if old != cid:
            self.release_if_unused(old)
