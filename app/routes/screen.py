"""PC screen for viewers: relays the screen helper's MPEG-TS stream (app/screenhelper.py, user session) on port 8200."""
from __future__ import annotations

import logging

import httpx
from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse

from app.core import Core

log = logging.getLogger("reat-tv")

HELPER = "http://127.0.0.1:8202"


def build(c: Core) -> APIRouter:
    router = APIRouter()
    # its own client: the stream runs for hours, so no read timeout (the shared client gives up after 60 s)
    client = httpx.AsyncClient(timeout=httpx.Timeout(5, read=None))

    @router.get("/api/screen/status")
    async def screen_status():
        try:
            r = await client.get(f"{HELPER}/status", timeout=2)
            return {"available": r.status_code == 200}
        except httpx.HTTPError:
            return {"available": False}

    @router.get("/screen.ts")
    async def screen_stream():
        try:
            r = await client.send(client.build_request("GET", f"{HELPER}/screen.ts"), stream=True)
        except httpx.HTTPError as e:
            raise HTTPException(503, "PC-Bildschirm ist nicht freigegeben (Bildschirm-Helfer läuft nicht)") from e
        if r.status_code != 200:
            text = (await r.aread()).decode("utf-8", "replace")
            await r.aclose()
            raise HTTPException(409 if r.status_code == 409 else 502, text or f"Bildschirm-Helfer: Status {r.status_code}")
        log.info("PC screen: viewer connected")

        async def body():
            try:
                async for chunk in r.aiter_raw():
                    yield chunk
            except httpx.HTTPError:
                pass
            finally:
                await r.aclose()
                log.info("PC screen: viewer gone")

        return StreamingResponse(body(), media_type="video/mp2t", headers={"Cache-Control": "no-store"})

    return router
