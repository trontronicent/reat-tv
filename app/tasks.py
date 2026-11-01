"""Hintergrundaufgaben: fester Bezug (asyncio hält Tasks nur schwach) und Schleifen, die einen Fehler überleben."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine

log = logging.getLogger("reat-tv")


class Background:
    def __init__(self):
        self.tasks: set[asyncio.Future] = set()

    def spawn(self, work: Coroutine | asyncio.Future) -> asyncio.Future:
        task = asyncio.ensure_future(work)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    def every(self, pause: float, step: Callable[[], Awaitable], first_pause: bool = False) -> asyncio.Future:
        """Wiederholt `step`. Ein Fehler (Platte voll, Netz, kaputte Daten) darf die Arbeit nicht für immer beenden."""
        async def loop():
            if first_pause:
                await asyncio.sleep(pause)
            while True:
                try:
                    await step()
                except Exception:
                    log.exception("Background task %s", getattr(step, "__name__", step))
                await asyncio.sleep(pause)
        return self.spawn(loop())

    def stop(self) -> None:
        for task in list(self.tasks):
            task.cancel()
