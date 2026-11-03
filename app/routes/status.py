"""Overview: what's running, dashboard, help tab."""
from __future__ import annotations

import asyncio
import logging
import re
import socket
import time

from fastapi import APIRouter, Request

from app import logos, logsetup, netutil, plex, stats
from app.cast import CastError
from app.core import Core
from app.schemas import ViewingBody
from config import VERSION

log = logging.getLogger("reat-tv")
ADDRESS_ORDER = {"loopback": 0, "lan": 1, "hotspot": 2, "virtual": 3}
SCALED_PROFILE = re.compile(r"(lanczos|ai)(\d+)(?:h264|hevc)p?")
FRESH_SECONDS = 20                # just requested: the window hasn't reported in yet


def build(c: Core) -> APIRouter:
    router = APIRouter()
    store, activity, numbers, transcoder, caster, settings = c.store, c.activity, c.numbers, c.transcoder, c.caster, c.settings

    @router.post("/api/viewing")
    async def viewing(body: ViewingBody):
        activity.report_viewing(body.client[:64], body.id)
        return {"ok": True}

    @router.get("/api/activity")
    def get_activity():
        """What's running where right now: per source the channels with stream counts; plus which are being upscaled."""
        scaling = []
        for key in transcoder.running():
            cid, _, profile = key.partition("-")
            hit = SCALED_PROFILE.fullmatch(profile)
            fresh = time.monotonic() - activity.requested.get(cid, -1e9) < FRESH_SECONDS
            if hit and (activity.in_use(cid) or fresh):
                scaling.append({"id": cid, "kind": hit.group(1), "height": int(hit.group(2))})
        return {"browser": activity.browser_streams(), "plex": activity.plex_streams(), "scaling": scaling,
                "tuners": plex.TUNERS, "busy": activity.tuners_busy}

    async def find_cast_devices():
        try:
            numbers.cast = await asyncio.to_thread(caster.list_devices)
        except CastError as e:
            log.warning("TV box search: %s", logsetup.english(str(e)))

    def refresh_devices() -> None:
        if numbers.neighbors_stale():
            numbers.neighbors_at = numbers.clock()
            c.background.spawn(asyncio.to_thread(numbers.refresh_neighbors))
        if numbers.cast_stale():
            numbers.cast_at = numbers.clock()
            c.background.spawn(find_cast_devices())

    def stream_rows() -> list[dict]:
        browser, plexed, box = activity.browser_streams(), activity.plex_streams(), activity.box
        jobs: dict[str, list] = {}
        for j in transcoder.jobs():
            cid, _, profile = j["key"].partition("-")
            jobs.setdefault(cid, []).append({"encoder": j["encoder"], "profile": profile, "age": j["age"]})
        for cid in activity.plex_piped.values():
            jobs.setdefault(cid, []).append({"encoder": "pipeline", "profile": "plex", "age": 0})
        rows = []
        for cid in {*browser, *plexed, *jobs, *numbers.rates, *([box] if box else [])}:
            ch, src = c.book.lookup(cid), (c.planner.sources.get(cid) or (0, 0, {}))[2]
            rows.append({"id": cid, "name": store.display_name(cid, ch.name) if ch else cid, "browser": browser.get(cid, 0), "plex": plexed.get(cid, 0),
                         "box": cid == box, "mbit": numbers.rates.get(cid), "jobs": jobs.get(cid, []), "height": src.get("height"), "fps": src.get("fps")})
        rows.sort(key=lambda r: -(r["mbit"] or 0))
        return rows[:50]

    @router.get("/api/dashboard")
    async def dashboard(request: Request):
        """Everything for the dashboard. Devices (addresses) only for this PC; searches run in the background and only while someone's watching."""
        numbers.viewed = numbers.clock()
        here = c.is_this_pc(request)
        if here:
            refresh_devices()
        return {"step": stats.STEP, "points": stats.POINTS, "series": numbers.history(), "streams": stream_rows(), "this_pc": here,
                "devices": numbers.devices() if here else [], "gpu": numbers.gpu, "memory": numbers.memory(), "procs": numbers.procs,
                "sent": c.meter.sent, "tuners": {"busy": activity.tuners_busy, "total": plex.TUNERS}}

    def addresses(port: int, box_ip: str | None) -> list[dict]:
        reach = [{"url": f"http://{a['ip']}:{port}", "hostport": f"{a['ip']}:{port}", "iface": a["iface"],
                  "kind": a["kind"], "for_box": a["ip"] == box_ip}
                 for a in sorted(netutil.local_addrs(), key=lambda a: (ADDRESS_ORDER.get(a["kind"], 9), a["iface"], a["ip"]))
                 if a["kind"] != "linklocal"]
        name = socket.gethostname()
        reach.append({"url": f"http://{name}:{port}", "hostport": f"{name}:{port}", "iface": "Computername", "kind": "hostname", "for_box": False})
        return reach

    @router.get("/api/help")
    def help_info(request: Request):
        """Everything for the help tab: which addresses the app is reachable under, Plex and Cast info, system."""
        port = settings.port
        try:  # this PC's address on the TV box's network: the cast button uses that
            box_ip = netutil.pick_ip_for(caster.host, [(a["ip"], a["mask"]) for a in netutil.local_addrs()])
        except ValueError:
            box_ip = None
        base = f"http://127.0.0.1:{port}"
        numbered = sorted(c.book.numbered(), key=lambda t: t[0])
        return {
            "port": port,
            "you": request.headers.get("host", ""),
            "addresses": addresses(port, box_ip),
            "plex": {"tuner": f"127.0.0.1:{port}", "xmltv": f"{base}/plex/xmltv.xml", "discover": f"{base}/discover.json",
                     "lineup": f"{base}/lineup.json", "stream": f"{base}/auto/v<n>", "logo": f"{base}/plex/logo/<n>.png",
                     "device_id": c.dev_id, "tuners": plex.TUNERS, "busy": activity.tuners_busy, "tag": plex.PLEX_TAG,
                     "channels": [{"nr": n, "name": plex.guide_name(store.display_name(ch.id, ch.name))} for n, ch in numbered]},
            "cast": {"name": caster.name, "host": caster.host, "pc_ip": box_ip,
                     "stream": f"http://{box_ip}:{port}/stream/<id>.m3u8" if box_ip else None},
            "system": {"version": VERSION, "data_dir": str(settings.data_dir.resolve()), "ffmpeg": settings.ffmpeg,
                       "ffprobe": c.probe is not None, "pillow": logos.available(), "encoders": [e["label"] for e in c.planner.encoders()],
                       "playlist_url": c.playlist.url, "channels": len(c.playlist.channels)},
        }

    return router
