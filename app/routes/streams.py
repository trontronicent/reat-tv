"""Streams for browser and TV box: playlist, segments, passthrough."""
from __future__ import annotations

import asyncio
import logging
import re
import time

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, Response

from app import logsetup, upscale
from app.core import Core
from app.playlist import Channel
from app.proxy import HLS_TYPE, is_local_target, proxy_response
from app.transcode import FMP4_SPLIT, rewrite_tx_playlist

log = logging.getLogger("reat-tv")
SAFE_NAME = re.compile(r"^[\w.\-]+$")
START_SECONDS = 40                # how long a job may take until its first playlist
NO_STORE = {"Cache-Control": "no-store"}


def build(c: Core) -> APIRouter:
    router = APIRouter()
    planner, transcoder, book = c.planner, c.transcoder, c.book

    def has_audio(ch: Channel, spec) -> bool:
        """Split A/V needs an audio track (ffmpeg's var_stream_map fails without one). The pipeline always
        delivers audio (mixer); otherwise trust a probed stream info (it has the video codec), and assume audio
        while nothing is known yet (the info may hold only the stability grading)."""
        if spec is not None and spec.pipe:
            return True
        if spec is not None and spec.ai:
            return False        # (the "high quality" tier, sr.launch, writes plain HLS and knows no split)
        info = c.store.info_for(ch.id) or {}
        return bool(info.get("ac")) or not info.get("vc")

    async def proxy_with_404(url: str, ch: Channel | None) -> Response:
        try:
            return await proxy_response(c.client, url, ch)
        except HTTPException as exc:
            if ch is not None and exc.status_code == 502 and "Status 404" in str(exc.detail):
                c.report_stream_404(ch.id)
            raise

    async def serve_transcoded(ch: Channel, encoder: str | None, spec=None, profile: str = "", fmt: str = "mpegts",
                               min_segments: int = 1) -> Response:
        if not encoder:
            raise HTTPException(400, "Kein Encoder verfügbar")
        kw = {"fmt": fmt} if fmt != "mpegts" else {}
        if spec is None and (vi := planner.cached_video_index(ch)) is not None:
            kw["video_index"] = vi      # e.g. the fallback after a failed pipeline: the best level, not the first
        await asyncio.to_thread(transcoder.ensure, ch, encoder, spec, profile, **kw)   # (starts processes, waits for ports)
        key = f"{ch.id}-{profile}" if profile else ch.id
        loop = asyncio.get_running_loop()
        deadline = loop.time() + START_SECONDS
        while True:
            text = transcoder.read_playlist(key)
            if text and text.count("#EXTINF:") >= min_segments:
                entry = transcoder.entry_playlist(key) if fmt == FMP4_SPLIT else text   # (split: the master playlist)
                if entry:
                    return Response(rewrite_tx_playlist(entry, key), media_type=HLS_TYPE, headers=NO_STORE)
            if not transcoder.is_alive(key):
                tail = transcoder.log_tail(key)
                if "404 Not Found" in tail:
                    c.report_stream_404(ch.id)
                raise HTTPException(502, "ffmpeg beendet: " + tail)
            if loop.time() > deadline:
                raise HTTPException(504, "Stream startet nicht (Zeitüberschreitung)")
            await asyncio.sleep(0.4)

    async def _serve_channel(ch: Channel, target: str, sh: int | None) -> Response:
        p, spec, pb = await planner.plan_for(ch, target, sh)
        if spec is not None and spec.pipe and not await planner.ensure_frame(spec):
            planner.pipe_bad[ch.id] = time.monotonic()      # no slate frame (no Pillow): continue without the pipeline
            p, spec, pb = await planner.plan_for(ch, target, sh)
        use_fmp4 = c.effective_cast_profile() == "fmp4" and (
            target == "box" or (p.encodes and (planner.slate_mode() == "off" or (spec is not None and spec.pipe)))
        )
        fmt = "fmp4" if use_fmp4 else "mpegts"
        if use_fmp4 and has_audio(ch, spec):
            fmt = FMP4_SPLIT    # audio and video as separate renditions (Cast receiver stalls on muxed fMP4)
        if not use_fmp4 and planner.slate_mode() != "off" and not (spec is not None and spec.pipe):   # ("always": only for channels outside the pipeline)
            text = await c.relays.playlist(ch, p, spec, pb)
            if text is not None:
                return Response(text, media_type=HLS_TYPE, headers=NO_STORE)
        if not p.encodes and not use_fmp4:
            return await proxy_with_404(ch.url, ch)
        min_seg = 3 if target == "box" else 1
        try:
            return await serve_transcoded(ch, pb["encoder"], spec, upscale.profile_of(p, spec), fmt=fmt, min_segments=min_seg)
        except HTTPException as exc:
            if spec is None or not (spec.ai or spec.pipe):
                raise
            log.warning("%s: pipeline failed (%s), falling back without it", ch.name, logsetup.english(str(exc.detail)))
        if spec.ai:
            planner.ai_bad[ch.id] = time.monotonic()   # e.g. source has no audio: continue with Lanczos
        if spec.pipe:
            planner.pipe_bad[ch.id] = time.monotonic() # ditto: continue without the pipeline (prebuffer path)
        p, spec, pb = await planner.plan_for(ch, target, sh)
        if fmt == FMP4_SPLIT and not has_audio(ch, spec):
            fmt = "fmp4"        # (without the pipeline the audio is no longer guaranteed)
        return await serve_transcoded(ch, pb["encoder"], spec, upscale.profile_of(p, spec), fmt=fmt, min_segments=min_seg)

    @router.get("/stream/{cid}.m3u8")
    async def stream(cid: str, t: str = "browser", sh: int | None = None):
        """t = who is asking (browser, box); sh = screen height in pixels, only for "automatic" in the browser."""
        ch = c.channel_or_404(cid)
        primary = book.primary(cid) or ch
        book.pin(primary)
        c.activity.requested[cid] = time.monotonic()
        target = t if t in upscale.TARGETS else "browser"
        for attempt in range(3):
            try:
                resp = await _serve_channel(ch, target, sh)
                if c.fallbacks is not None:
                    c.fallbacks.report_ok(cid, ch.url)
                return resp
            except HTTPException as exc:
                if exc.status_code not in (502, 504) or c.fallbacks is None or attempt == 2:
                    raise
                nxt = c.fallbacks.report_failure(primary, ch.url)
                if nxt is None or nxt.url == ch.url:
                    raise
                c.relays.close_channel(cid)
                c.transcoder.stop_channel(cid)
                ch = nxt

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
        book.pin(ch)  # media playlists go through /p too: they also keep the channel alive after a list change
        return await proxy_with_404(u, ch)

    @router.get("/tx/{cid}/{name}")
    def tx_file(cid: str, name: str):
        if not SAFE_NAME.match(name):
            raise HTTPException(404, "Datei nicht gefunden")
        if name.endswith(".m3u8") and not transcoder.is_alive(cid):
            raise HTTPException(404, "Datei nicht gefunden")
        data = transcoder.read_file(cid, name)
        if data is not None:
            transcoder.touch(cid)
            book.pin(book.lookup(cid[:12]))  # cid is the job key: channel id, possibly with a profile
            if name.endswith(".m3u8"):   # media playlists of a split job: live start and absolute addresses too
                text = rewrite_tx_playlist(data.decode("utf-8", errors="replace"), cid)
                return Response(text, media_type=HLS_TYPE, headers=NO_STORE)
            media = "video/mp4" if name.endswith((".mp4", ".m4s")) else "video/mp2t"
            return Response(data, media_type=media, headers=NO_STORE)
        path = transcoder.file_path(cid, name)
        if path is None:
            raise HTTPException(404, "Datei nicht gefunden")
        transcoder.touch(cid)
        book.pin(book.lookup(cid[:12]))  # cid is the job key: channel id, possibly with a profile
        media = HLS_TYPE if name.endswith(".m3u8") else "video/mp2t"
        return FileResponse(path, media_type=media, headers=NO_STORE)

    return router
