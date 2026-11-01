"""TV-Box (Google Cast)."""
from __future__ import annotations

import asyncio
import contextlib
import logging

from fastapi import APIRouter, HTTPException

from app import logsetup, netutil
from app.cast import CastError
from app.core import Core
from app.proxy import CAST_HLS, probe_content_type
from app.schemas import BoxBody, IdBody, VolumeBody

log = logging.getLogger("reat-tv")


@contextlib.contextmanager
def box_errors():
    """Fehler der Box werden protokolliert und kommen als 502 beim Client an."""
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
            ctype = CAST_HLS if p.encodes else await probe_content_type(c.client, ch.url, ch)
            await asyncio.to_thread(caster.play, url, c.store.display_name(ch.id, ch.name), ctype)
            activity.box = ch.id
        return {"ok": True, "url": url}

    @router.get("/api/cast/devices")
    async def cast_devices():
        """Cast-Geräte im Netz suchen (dauert ein paar Sekunden) und angeben, welches gerade gewählt ist."""
        with box_errors():
            found = await asyncio.to_thread(caster.list_devices)
        return {"devices": found, "host": caster.host, "name": caster.name}

    @router.post("/api/cast/device")
    def cast_device(body: BoxBody):
        """Box wählen (Name und Adresse leer = keine). Die Wahl bleibt über Neustarts erhalten."""
        host, name = body.host.strip()[:255], body.name.strip()[:120]
        caster.configure(host, name)
        c.store.set_setting("cast", {"host": host, "name": name})
        activity.box = None
        return {"ok": True, "host": host, "name": name}

    @router.get("/api/cast/status")
    def cast_status():
        return caster.status()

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
