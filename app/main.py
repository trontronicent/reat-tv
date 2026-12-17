"""The FastAPI app: wire up services (`core`), mount routers, start background work."""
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

from app import access, logsetup, sr, stats, winjob
from app.core import Core, build_core
from app.links import Links
from app.routes import box, checks, dvr, guide, library, preferences, screen, status, streams, tuner
from config import VERSION, Settings

STATIC = Path(__file__).parent / "static"
log = logging.getLogger("reat-tv")


class RevalidatedStatic(StaticFiles):
    """The browser does a short check on every load (ETag) instead of keeping UI files for days at its own discretion:
    otherwise a phone would show new HTML with old CSS after a change."""

    async def get_response(self, path, scope):
        r = await super().get_response(path, scope)
        r.headers["Cache-Control"] = "no-cache"
        return r


def start_background(c: Core) -> None:
    def on_stall(cid: str) -> None:
        c.dvr.record_stall(cid)
        if stab := c.activity.record_stall(cid):
            c.store.set_stability(cid, stab)
            log.info("Stability: %s downgraded to %s (%s stalls)", cid, stab["cat"], stab["stalls"])

    c.relays.on_stall = on_stall
    plex_log = c.settings.data_dir / "pipe-plex.log"
    plex_pos = [plex_log.stat().st_size if plex_log.exists() else 0]

    def check_plex_stalls() -> None:
        piped = set(c.activity.plex_piped.values())
        if not piped or not plex_log.exists():
            try:
                plex_pos[0] = plex_log.stat().st_size
            except OSError:
                pass
            return
        try:
            size = plex_log.stat().st_size
            if size < plex_pos[0]:
                plex_pos[0] = 0
            if size > plex_pos[0]:
                with open(plex_log, "rb") as f:
                    f.seek(plex_pos[0])
                    chunk = f.read(size - plex_pos[0])
                plex_pos[0] = size
                hits = chunk.decode("utf-8", "replace").count("mixer: source:")
                for _ in range(hits):
                    for cid in piped:
                        on_stall(cid)
        except OSError:
            pass

    async def sampler():
        await asyncio.to_thread(c.numbers.sample, c.activity.stream_count())
        await asyncio.to_thread(check_plex_stalls)
        for cid, stab in c.activity.tick_stability():
            await asyncio.to_thread(c.store.set_stability, cid, stab)
            log.info("Stability: %s promoted to %s (%s s)", cid, stab["cat"], stab["s"])

    async def reaper():
        c.transcoder.reap()
        c.book.forget_idle()

    async def refresher():
        before = {ch.id for ch in c.playlist.channels}
        if await asyncio.to_thread(c.playlist.refresh):
            moved = c.book.sync_favorites()
            log.info("Playlist refreshed: %d channels, %d moved to a new address", len(c.playlist.channels), len(moved))
            new = {ch.id for ch in c.playlist.channels} - before
            if moved or new & c.book.guide_relevant():
                c.start_epg_refresh()      # the guide is keyed to the channel id: these need it now, not tomorrow
            # other new ids (channels nobody watches yet) get their guide with the regular daily refresh
        if c.fallbacks is not None:
            await asyncio.to_thread(c.fallbacks.warm_saved_lists)

    async def epg_loop():
        await asyncio.to_thread(lambda: c.epg.refresh_if_stale(c.book.with_kept(), c.selected_countries(), prefs=c.epg_prefs()))

    def link_renewed(cid: str, restart: bool) -> None:
        c.book.sync_favorites()
        if restart:                                        # the old URL is expiring: it'll start with the new one on the next fetch
            c.relays.close_channel(cid)
            c.transcoder.stop_channel(cid)

    links = Links(c.playlist, lambda name: c.epg.link_plugin(name, c.epg_prefs()), c.epg.work_dir, link_renewed)
    c.on_stream_404 = links.report_404

    async def link_loop():
        await asyncio.to_thread(links.tick, set(c.book.active))

    async def check_model():
        if c.planner.sr_test_pending:
            c.planner.ai_ok = await asyncio.to_thread(sr.selftest, c.planner.sr_cfg)

    async def dvr_loop():
        await c.dvr.tick()

    async def series_loop():
        await asyncio.to_thread(c.series.run)

    bg = c.background
    bg.every(stats.STEP, sampler)
    bg.every(10, reaper, first_pause=True)
    bg.every(600, refresher)
    bg.every(3600, epg_loop)
    bg.every(60, link_loop)
    bg.every(10, dvr_loop, first_pause=True)
    bg.every(60, series_loop)
    bg.spawn(asyncio.to_thread(c.planner.encoders))
    bg.spawn(check_model())
    if c.fallbacks is not None:
        bg.spawn(asyncio.to_thread(c.fallbacks.warm_saved_lists))


def create_app(settings: Settings, **services) -> FastAPI:
    """`services` replace individual services (see `build_core`)."""
    c = build_core(settings, **services)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        logsetup.configure(settings.data_dir / "logs", c.log_config())
        sys.excepthook = logsetup.uncaught
        start_background(c)
        ctrlc_pump = asyncio.create_task(winjob.pump_for_ctrlc())
        log.info("Reat TV %s started (port %s, app on %s, ffmpeg: %s)", VERSION, settings.port, settings.app_port, settings.ffmpeg)
        yield
        log.info("Reat TV stopping")
        ctrlc_pump.cancel()
        c.background.stop()
        c.dvr.shutdown()
        c.batch.stop()
        c.transcoder.stop_all()
        c.caster.close()
        c.epg.db.close()
        await c.client.aclose()

    app = FastAPI(title="Reat TV", version=VERSION, lifespan=lifespan)
    app.add_middleware(logsetup.RequestLog)
    app.add_middleware(stats.Bound, meter=c.meter)
    # The cast receiver on the box is a web app: without CORS it can't read playlists/segments.
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "HEAD", "OPTIONS"], allow_headers=["*"])
    # Per-network access (settings): as the outermost layer, so blocked requests never see anything of the app
    app.add_middleware(access.AccessMiddleware, get_rules=lambda: c.store.get_setting("networks") or {}, get_networks=c.net_provider)

    @app.exception_handler(HTTPException)
    async def logged_http_exception(request: Request, exc: HTTPException):
        if exc.status_code >= 500:                         # (502 and 503 fall under this: dead source, busy tuners)
            log.warning("%s %s: %s", request.method, request.url.path, logsetup.mask(logsetup.english(str(exc.detail))))
        return await http_exception_handler(request, exc)

    for module in (library, preferences, streams, checks, status, tuner, box, guide, dvr, screen):
        app.include_router(module.build(c))

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})

    app.mount("/static", RevalidatedStatic(directory=STATIC), name="static")
    return app
