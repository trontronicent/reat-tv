"""Was läuft gerade wo: Browser-Fenster, Plex-Tuner, TV-Box. Daraus folgt, wann Jobs eines Senders enden dürfen."""
from __future__ import annotations

import time
from collections import Counter

VIEWER_TTL = 30       # Sekunden ohne Lebenszeichen, dann gilt ein Browser-Fenster nicht mehr als zuschauend
MAX_VIEWERS = 200


class Activity:
    def __init__(self, release):
        self.release = release                               # release(cid): beendet die Jobs eines Senders
        self.viewers: dict[str, tuple[str, float]] = {}      # Browser-Fenster: Client -> (Sender-Id, letztes Lebenszeichen)
        self.plex_playing: dict[int, str] = {}               # laufende Plex-Streams: Stream -> Sender-Id
        self.plex_piped: dict[int, str] = {}                 # davon über die Pipeline
        self.tuners_busy = 0
        self.box: str | None = None                          # Sender, der zuletzt an die TV-Box geschickt wurde
        self.requested: dict[str, float] = {}                # Sender -> letzter Abruf der Playlist (für die Übersicht)

    def plex_streams(self) -> dict[str, int]:
        """Wie viele Plex-Streams laufen je Sender (Plex kann denselben Sender mehrfach abrufen)."""
        return dict(Counter(self.plex_playing.values()))

    def browser_streams(self) -> dict[str, int]:
        """Wie viele Browser-Fenster schauen je Sender zu (jedes meldet sich regelmäßig)."""
        now = time.monotonic()
        for client in [k for k, (_, seen) in self.viewers.items() if now - seen > VIEWER_TTL]:
            del self.viewers[client]
        return dict(Counter(cid for cid, _ in self.viewers.values()))

    def stream_count(self) -> int:
        return sum(self.browser_streams().values()) + sum(self.plex_streams().values()) + (1 if self.box else 0)

    def in_use(self, cid: str) -> bool:
        return cid in self.browser_streams() or cid in self.plex_streams() or self.box == cid

    def release_if_unused(self, cid: str | None) -> None:
        """Wechselt ein Fenster den Sender und sonst nutzt ihn niemand, enden seine Jobs sofort (statt erst nach dem Leerlauf):
        sonst liefen beim Durchschalten alle Sender mit ihren ffmpeg-Prozessen und Hochrechnungen weiter."""
        if not cid or self.in_use(cid):
            return
        self.release(cid)
        self.requested.pop(cid, None)

    def report_viewing(self, client: str, cid: str | None) -> None:
        """Ein Browser-Fenster meldet, welchen Sender es gerade abspielt (None: nichts)."""
        old = self.viewers.get(client, (None,))[0]
        if cid:
            if len(self.viewers) >= MAX_VIEWERS and client not in self.viewers:
                self.browser_streams()                       # alte Einträge zuerst verwerfen
            if len(self.viewers) < MAX_VIEWERS or client in self.viewers:
                self.viewers[client] = (cid, time.monotonic())
        else:
            self.viewers.pop(client, None)
        if old != cid:
            self.release_if_unused(old)
