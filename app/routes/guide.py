"""Programmdaten (EPG)."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from app.core import Core
from app.epg import COUNTRIES, LABELS
from app.schemas import CountriesBody


def build(c: Core) -> APIRouter:
    router = APIRouter()
    epg = c.epg

    @router.get("/api/epg/now")
    def epg_now():
        return epg.db.now_next(epg.now())

    @router.get("/api/epg/channel/{cid}")
    def epg_channel(cid: str, hours: int = 12):
        c.channel_or_404(cid)
        hours = max(1, min(48, hours))
        now = epg.now()
        return {"programmes": epg.db.channel_programmes(cid, now, now + hours * 3600)}

    @router.get("/api/epg/guide")
    def epg_guide(ids: str, from_: int = Query(alias="from"), to: int = Query()):
        wanted = [i for i in ids.split(",") if i]
        if len(wanted) > 60:
            raise HTTPException(400, "Höchstens 60 Sender pro Aufruf")
        if to <= from_ or to - from_ > 24 * 3600:
            raise HTTPException(400, "Zeitraum muss zwischen 1 Sekunde und 24 Stunden liegen")
        return epg.db.guide(wanted, from_, to)

    @router.get("/api/epg/status")
    def epg_status():
        return epg.status()

    @router.post("/api/epg/refresh", status_code=202)
    def epg_refresh():
        if epg.running:
            return {"started": False, "running": True}
        c.start_epg_refresh()
        return {"started": True, "running": True}

    @router.get("/api/epg/countries")
    def epg_countries():
        return {"selected": c.selected_countries(), "available": [{"code": code, "label": LABELS[code]} for code in COUNTRIES]}

    @router.post("/api/epg/countries")
    def epg_set_countries(body: CountriesBody):
        if any(code not in COUNTRIES for code in body.countries):
            raise HTTPException(400, "Unbekannter Ländercode")
        c.store.set_setting("epg_countries", body.countries)
        if not epg.running:
            c.start_epg_refresh()
        return {"ok": True}

    return router
