"""Quellen prüfen: einzeln und ganze Listen."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app import streamtest
from app.core import Core
from app.schemas import IdBody, IdsBody


def build(c: Core) -> APIRouter:
    router = APIRouter()
    store, batch = c.store, c.batch

    @router.post("/api/test")
    async def stream_test(body: IdBody):
        """Schonender Test der Quelle (Playlist + wenige KB), immer nur einer gleichzeitig."""
        ch = c.channel_or_404(body.id)
        async with c.test_lock:
            r = await streamtest.check_stream(c.client, ch, probe=c.probe)
        store.set_checks([(ch.id, r["ok"], r["error"], r["info"])])  # Offline-Markierung und Eigenschaften merken
        return r

    @router.post("/api/online")
    def mark_online(body: IdBody):
        """Der Sender hat tatsächlich gespielt (Browser oder Box): Offline-Markierung aufheben."""
        c.channel_or_404(body.id)
        store.set_checks([(body.id, True, None)])
        return {"ok": True}

    @router.post("/api/testrun", status_code=202)
    async def testrun_start(body: IdsBody):
        """Viele Sender im Hintergrund testen."""
        if batch.running:
            raise HTTPException(409, "Es läuft bereits ein Test")
        c.list_test_url = None
        found = {cid: ch for cid in body.ids[:20000] if (ch := c.book.lookup(cid)) is not None}
        if not found:
            raise HTTPException(400, "Keine Sender zum Testen")
        batch.start(list(found.values()))
        return batch.status(0) | {"changes": []}

    @router.get("/api/testrun")
    def testrun_status(since: int = 0):
        return batch.status(since)

    @router.post("/api/testrun/stop")
    def testrun_stop():
        batch.stop()
        return {"ok": True}

    return router
