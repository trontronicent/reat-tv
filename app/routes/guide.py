"""Program guide data (EPG)."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request

from app.core import Core
from app.epg import COUNTRIES, LABELS
from app.schemas import CountriesBody, EpgSourcesBody


def build(c: Core) -> APIRouter:
    router = APIRouter()
    epg = c.epg

    @router.get("/api/epg/now")
    def epg_now():
        return epg.db.now_next(epg.now())

    @router.get("/api/epg/channel/{cid}")
    def epg_channel(cid: str, hours: int = 12, from_: int | None = Query(None, alias="from"), to: int | None = None):
        c.channel_or_404(cid)
        now = epg.now()
        lo = from_ if from_ is not None else now
        if from_ is not None and to is not None and (to <= from_ or to - from_ > 24 * 3600):
            raise HTTPException(400, "Zeitraum muss zwischen 1 Sekunde und 24 Stunden liegen")
        hi = to if to is not None else lo + max(1, min(48, hours)) * 3600
        return {"programmes": epg.db.channel_programmes(cid, lo, hi)}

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

    def source_rows() -> list[dict]:
        """The sources with their status. epgshare counts per country separately; here it's combined."""
        status = epg.status()["sources"]
        rows = epg.catalog(c.epg_prefs())
        for row in rows:
            own = [s for s in status if s["source"] == row["id"] or s["source"].startswith(row["id"] + ":")]
            row["channels"] = sum(s["channels"] for s in own)
            row["message"] = next((s["message"] for s in own if not s["ok"]), "")
            row["ok"] = bool(own) and all(s["ok"] for s in own)
        return rows

    @router.get("/api/epg/sources")
    def epg_sources():
        return {"sources": source_rows(), "folder": str(epg.plugin_dir or "")}

    @router.post("/api/epg/sources")
    def epg_set_sources(body: EpgSourcesBody, request: Request):
        rows = {r["id"]: r for r in epg.catalog(c.epg_prefs())}
        if any(sid not in rows for sid in (*body.order, *body.enabled)):
            raise HTTPException(400, "Unbekannte Quelle")
        if any(rows[sid]["error"] for sid in body.enabled):
            raise HTTPException(400, "Plugin ist fehlerhaft")
        if any(rows[sid]["kind"] == "python" and not rows[sid]["enabled"] for sid in body.enabled):
            c.require_this_pc(request)                     # once enabled, its code runs here
        c.store.set_setting("epg_sources", {"order": body.order, "on": {sid: sid in body.enabled for sid in rows}})
        if not epg.running:
            c.start_epg_refresh()
        return epg_sources()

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
