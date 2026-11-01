"""Streams für Browser und TV-Box: Playlist, Abschnitte, Durchreichen."""
from __future__ import annotations

import asyncio
import logging
import re
import time

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, Response

from app import upscale
from app.core import Core
from app.playlist import Channel
from app.proxy import HLS_TYPE, is_local_target, proxy_response
from app.transcode import rewrite_tx_playlist

log = logging.getLogger("reat-tv")
SAFE_NAME = re.compile(r"^[\w.\-]+$")
START_SECONDS = 40                # so lange darf ein Job bis zur ersten Playlist brauchen
NO_STORE = {"Cache-Control": "no-store"}


def build(c: Core) -> APIRouter:
    router = APIRouter()
    planner, transcoder, book = c.planner, c.transcoder, c.book

    async def serve_transcoded(ch: Channel, encoder: str | None, spec=None, profile: str = "") -> Response:
        if not encoder:
            raise HTTPException(400, "Kein Encoder verfügbar")
        await asyncio.to_thread(transcoder.ensure, ch, encoder, spec, profile)   # (startet Prozesse, wartet auf Anschlüsse)
        key = f"{ch.id}-{profile}" if profile else ch.id
        loop = asyncio.get_running_loop()
        deadline = loop.time() + START_SECONDS
        while True:
            text = transcoder.read_playlist(key)
            if text:
                return Response(rewrite_tx_playlist(text, key), media_type=HLS_TYPE, headers=NO_STORE)
            if not transcoder.is_alive(key):
                raise HTTPException(502, "ffmpeg beendet: " + transcoder.log_tail(key))
            if loop.time() > deadline:
                raise HTTPException(504, "Stream startet nicht (Zeitüberschreitung)")
            await asyncio.sleep(0.4)

    @router.get("/stream/{cid}.m3u8")
    async def stream(cid: str, t: str = "browser", sh: int | None = None):
        """t = wer fragt (browser, box); sh = Bildschirmhöhe in Pixeln, nur für "automatisch" im Browser."""
        ch = c.channel_or_404(cid)
        book.pin(ch)
        c.activity.requested[cid] = time.monotonic()
        target = t if t in upscale.TARGETS else "browser"
        p, spec, pb = await planner.plan_for(ch, target, sh)
        if spec is not None and spec.pipe and not await planner.ensure_frame(spec):
            planner.pipe_bad[ch.id] = time.monotonic()      # kein Logo-Bild (ohne Pillow): ohne Pipeline weiter
            p, spec, pb = await planner.plan_for(ch, target, sh)
        if planner.slate_mode() != "off" and not (spec is not None and spec.pipe):   # ("immer": nur für Sender außerhalb der Pipeline)
            text = await c.relays.playlist(ch, p, spec, pb)
            if text is not None:
                return Response(text, media_type=HLS_TYPE, headers=NO_STORE)
        if not p.encodes:
            return await proxy_response(c.client, ch.url, ch)
        try:
            return await serve_transcoded(ch, pb["encoder"], spec, upscale.profile_of(p, spec))
        except HTTPException:
            if spec is None or not (spec.ai or spec.pipe):
                raise
        log.warning("%s: pipeline failed, falling back without it", ch.name)
        if spec.ai:
            planner.ai_bad[ch.id] = time.monotonic()   # z. B. Quelle ohne Ton: es geht mit Lanczos weiter
        if spec.pipe:
            planner.pipe_bad[ch.id] = time.monotonic() # dito: ohne Pipeline (mit Vorpuffer-Weg) weiter
        p, spec, pb = await planner.plan_for(ch, target, sh)
        return await serve_transcoded(ch, pb["encoder"], spec, upscale.profile_of(p, spec))

    @router.get("/relay/{key}/{seq}.ts")
    def relay_segment(key: str, seq: int):
        data = c.relays.segment(key, seq)
        if data is None:
            raise HTTPException(404, "Datei nicht gefunden")
        return Response(data, media_type="video/mp2t", headers=NO_STORE)

    @router.get("/p")
    async def proxied(u: str, channel: str | None = Query(None, alias="c")):
        if not u.lower().startswith(("http://", "https://")):
            raise HTTPException(400, "Nur http(s) erlaubt")
        ch = book.lookup(channel)
        if is_local_target(u, ch):
            raise HTTPException(403, "Dieses Ziel wird nicht durchgereicht")
        book.pin(ch)  # Medien-Playlists laufen über /p: auch sie halten den Sender nach einem Listenwechsel am Leben
        return await proxy_response(c.client, u, ch)

    @router.get("/tx/{cid}/{name}")
    def tx_file(cid: str, name: str):
        path = transcoder.file_path(cid, name) if SAFE_NAME.match(name) else None
        if path is None:
            raise HTTPException(404, "Datei nicht gefunden")
        transcoder.touch(cid)
        book.pin(book.lookup(cid[:12]))  # cid ist der Job-Schlüssel: Sender-Id, evtl. mit Profil
        media = HLS_TYPE if name.endswith(".m3u8") else "video/mp2t"
        return FileResponse(path, media_type=media, headers=NO_STORE)

    return router
