"""Check sources: individually and whole lists."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app import streamtest
from app.core import Core
from app.schemas import ExtendedTestBody, IdBody, IdsBody


def build(c: Core) -> APIRouter:
    router = APIRouter()
    store, batch = c.store, c.batch

    @router.post("/api/test")
    async def stream_test(body: IdBody):
        """Gentle test of the source (playlist + a few KB), always only one at a time."""
        ch = c.channel_or_404(body.id)
        async with c.test_lock:
            r = await streamtest.check_stream(c.client, ch, probe=c.probe)
        store.set_checks([(ch.id, r["ok"], r["error"], r["info"])])  # remember the offline flag and properties
        return r

    @router.post("/api/test/extended")
    async def stream_test_extended(body: ExtendedTestBody):
        """Extended stability test (default 60 s): classifies the channel as stable / unstable / unusable / offline."""
        ch = c.channel_or_404(body.id)
        dur = max(1.0, min(180.0, float(body.duration)))
        async with c.test_lock:
            r = await streamtest.check_stability(c.client, ch, duration=dur, probe=c.probe)
        store.set_checks([(ch.id, r["ok"], r["error"], r["info"])])
        return r

    @router.post("/api/online")
    def mark_online(body: IdBody):
        """The channel actually played (browser or box): clear the offline flag."""
        c.channel_or_404(body.id)
        store.set_checks([(body.id, True, None)])
        return {"ok": True}

    @router.post("/api/testrun", status_code=202)
    async def testrun_start(body: IdsBody):
        """Test many channels in the background."""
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
