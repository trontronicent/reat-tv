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
            r = await streamtest.check_stream_with_fallback(
                c.client, ch, c.fallbacks, primary=c.book.primary(ch.id), probe=c.probe
            )
        store.set_checks([(ch.id, r["ok"], r["error"], r["info"])])  # remember the offline flag and properties
        if c.fallbacks is not None and (fb := c.fallbacks.active_info(ch.id)):
            r = {**r, "fallback_active": fb}
        return r

    @router.post("/api/test/extended")
    async def stream_test_extended(body: ExtendedTestBody):
        """Extended stability test (default 60 s): classifies the channel as stable / unstable / unusable / offline."""
        ch = c.channel_or_404(body.id)
        dur = max(1.0, min(180.0, float(body.duration)))
        async with c.test_lock:
            r = await streamtest.check_stability(c.client, ch, duration=dur, probe=c.probe)
            if not r["ok"] and c.fallbacks is not None:
                nxt = c.fallbacks.report_failure(c.book.primary(ch.id) or ch, ch.url)
                if nxt is not None and nxt.url != ch.url:
                    r2 = await streamtest.check_stability(c.client, nxt, duration=dur, probe=c.probe)
                    if r2["ok"]:
                        c.fallbacks.report_ok(ch.id, nxt.url)
                        r = r2
        store.set_checks([(ch.id, r["ok"], r["error"], r["info"])])
        if c.fallbacks is not None and (fb := c.fallbacks.active_info(ch.id)):
            r = {**r, "fallback_active": fb}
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
        batch.start(list(found.values()), fallbacks=c.fallbacks, primary_lookup=c.book.primary)
        return batch.status(0) | {"changes": []}

    @router.get("/api/testrun")
    def testrun_status(since: int = 0):
        return batch.status(since)

    @router.post("/api/testrun/stop")
    def testrun_stop():
        batch.stop()
        return {"ok": True}

    return router
