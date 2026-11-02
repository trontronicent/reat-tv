"""Die FastAPI-App: Dienste verdrahten (`core`), Router einhängen, Hintergrundarbeit starten."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app import access, logsetup, sr, stats
from app.core import Core, build_core
from app.links import Links
from app.routes import box, checks, guide, library, preferences, status, streams, tuner
from config import VERSION, Settings

STATIC = Path(__file__).parent / "static"
log = logging.getLogger("reat-tv")


class RevalidatedStatic(StaticFiles):
    """Der Browser fragt bei jedem Laden kurz nach (ETag), statt Oberflächen-Dateien nach eigenem Ermessen tagelang
    zu behalten: sonst zeigt ein Handy nach einer Änderung neues HTML mit altem CSS."""

    async def get_response(self, path, scope):
        r = await super().get_response(path, scope)
        r.headers["Cache-Control"] = "no-cache"
        return r


def start_background(c: Core) -> None:
    async def sampler():
        await asyncio.to_thread(c.numbers.sample, c.activity.stream_count())

    async def reaper():
        c.transcoder.reap()
        c.book.forget_idle()

    async def refresher():
        if await asyncio.to_thread(c.playlist.refresh):
            c.book.sync_favorites()

    async def epg_loop():
        await asyncio.to_thread(lambda: c.epg.refresh_if_stale(c.book.with_kept(), c.selected_countries(), prefs=c.epg_prefs()))

    def link_renewed(cid: str, restart: bool) -> None:
        c.book.sync_favorites()
        if restart:                                        # die alte Adresse läuft ab: Beim nächsten Abruf startet er mit der neuen
            c.transcoder.stop_channel(cid)

    links = Links(c.playlist, lambda name: c.epg.link_plugin(name, c.epg_prefs()), c.epg.work_dir, link_renewed)

    async def link_loop():
        await asyncio.to_thread(links.tick, set(c.book.active))

    async def check_model():
        if c.planner.sr_test_pending:
            c.planner.ai_ok = await asyncio.to_thread(sr.selftest, c.planner.sr_cfg)

    bg = c.background
    bg.every(stats.STEP, sampler)
    bg.every(10, reaper, first_pause=True)
    bg.every(600, refresher)
    bg.every(3600, epg_loop)
    bg.every(60, link_loop)
    bg.spawn(asyncio.to_thread(c.planner.encoders))
    bg.spawn(check_model())


def create_app(settings: Settings, **services) -> FastAPI:
    """`services` ersetzen einzelne Dienste (siehe `build_core`)."""
    c = build_core(settings, **services)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        logsetup.configure(settings.data_dir / "logs", c.log_config())
        sys.excepthook = logsetup.uncaught
        start_background(c)
        log.info("Reat TV %s started (port %s, app on %s, ffmpeg: %s)", VERSION, settings.port, settings.app_port, settings.ffmpeg)
        yield
        log.info("Reat TV stopping")
        c.background.stop()
        c.batch.stop()
        c.transcoder.stop_all()
        c.caster.close()
        c.epg.db.close()
        await c.client.aclose()

    app = FastAPI(title="Reat TV", version=VERSION, lifespan=lifespan)
    app.add_middleware(logsetup.RequestLog)
    app.add_middleware(stats.Bound, meter=c.meter)
    # Der Cast-Receiver auf der Box ist eine Web-App: ohne CORS darf er Playlists/Segmente nicht lesen.
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "HEAD", "OPTIONS"], allow_headers=["*"])
    # Zugang pro Netzwerk (Einstellungen): als äußerste Schicht, damit gesperrte Anfragen nichts von der App sehen
    app.add_middleware(access.AccessMiddleware, get_rules=lambda: c.store.get_setting("networks") or {}, get_networks=c.net_provider)

    @app.exception_handler(HTTPException)
    async def logged_http_exception(request: Request, exc: HTTPException):
        if exc.status_code >= 500:                         # (502 und 503 gehören dazu: tote Quelle, belegte Tuner)
            log.warning("%s %s: %s", request.method, request.url.path, logsetup.mask(logsetup.english(str(exc.detail))))
        return await http_exception_handler(request, exc)

    for module in (library, preferences, streams, checks, status, tuner, box, guide):
        app.include_router(module.build(c))

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})

    app.mount("/static", RevalidatedStatic(directory=STATIC), name="static")
    return app
