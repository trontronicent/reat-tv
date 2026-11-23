"""TV box (Google Cast)."""
from __future__ import annotations

import asyncio
import contextlib
import logging

from fastapi import APIRouter, Depends, HTTPException

from app import logsetup, netutil
from app.cast import CastError
from app.core import Core
from app.proxy import CAST_HLS, probe_content_type
from app.schemas import BoxBody, IdBody, ModeBody, VolumeBody

log = logging.getLogger("reat-tv")


@contextlib.contextmanager
def box_errors():
    """Box errors get logged and reach the client as 502."""
    try:
        yield
    except CastError as e:
        log.warning("TV box: %s", logsetup.english(str(e)))
        raise HTTPException(502, str(e)) from e


def build(c: Core) -> APIRouter:
    router = APIRouter()
    caster, activity = c.caster, c.activity

    @router.post("/api/cast/play")
    async def cast_play(body: IdBody):
        ch = c.channel_or_404(body.id)
        c.book.pin(ch)
        p, _spec, _pb = await c.planner.plan_for(ch, "box")
        with box_errors():
            host = await asyncio.to_thread(caster.resolve_host)
            ip = netutil.pick_ip_for(host, netutil.local_ifaces())
            if ip is None:
                raise HTTPException(500, "Keine lokale Adresse im Netz der TV-Box gefunden")
            url = f"http://{ip}:{c.settings.port}/stream/{ch.id}.m3u8?t=box"
            prof = c.effective_cast_profile()
            ctype = CAST_HLS if (p.encodes or prof == "fmp4") else await probe_content_type(c.client, ch.url, ch)
            await asyncio.to_thread(caster.play, url, c.store.display_name(ch.id, ch.name), ctype)
            activity.box = ch.id
            log.info("TV box: casting %s (hls_time=%s, profile=%s)", ch.name, getattr(c.transcoder, "hls_time", 2), prof)
        return {"ok": True, "url": url}

    @router.post("/api/cast/optimize")
    async def cast_optimize(body: IdBody):
        """Switch to Cast-optimized HLS segments (4s closed-GOP) and restart the active Cast stream."""
        ch = c.channel_or_404(body.id)
        c.store.set_setting("cast_smooth", True)
        c.transcoder.hls_time = 4
        c.relays.close_channel(ch.id)
        c.transcoder.stop_channel(ch.id)
        log.info("TV box: adaptive smooth HLS enabled (hls_time=4) for %s", ch.name)
        return await cast_play(body)

    @router.get("/api/cast/devices")
    async def cast_devices():
        """Search for Cast devices on the network (takes a few seconds) and state which one is currently chosen."""
        with box_errors():
            found = await asyncio.to_thread(caster.list_devices)
        return {"devices": found, "host": caster.host, "name": caster.name}

    @router.post("/api/cast/device")
    def cast_device(body: BoxBody):
        """Choose a box (empty name and address = none). The choice persists across restarts."""
        host, name = body.host.strip()[:255], body.name.strip()[:120]
        caster.configure(host, name)
        c.store.set_setting("cast", {"host": host, "name": name})
        activity.box = None
        return {"ok": True, "host": host, "name": name}

    @router.get("/api/cast/status")
    def cast_status():
        return {**caster.status(), "smooth": bool(c.store.get_setting("cast_smooth")),
                "profile": c.cast_profile_mode(), "effective_profile": c.effective_cast_profile()}

    @router.post("/api/cast/profile", dependencies=[Depends(c.require_this_pc)])
    def cast_profile(body: ModeBody):
        if body.mode not in ("auto", "standard", "fmp4"):
            raise HTTPException(400, "Ungültiger Modus")
        c.store.set_setting("cast_profile", body.mode)
        return {"ok": True, "profile": c.cast_profile_mode(), "effective_profile": c.effective_cast_profile()}

    @router.post("/api/cast/stop")
    def cast_stop():
        with box_errors():
            caster.stop()
        old, activity.box = activity.box, None
        activity.release_if_unused(old)
        return {"ok": True}

    @router.post("/api/cast/volume")
    def cast_volume(body: VolumeBody):
        with box_errors():
            caster.set_volume(body.level)
        return {"ok": True}

    return router
