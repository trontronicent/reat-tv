"""Plex: Reat TV as a virtual network tuner (HDHomeRun protocol), program guide, channel logos, streaming."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse

from app import logos, plex
from app.core import Core
from app.schemas import ModeBody, PlexAddressBody

log = logging.getLogger("reat-tv")
LOGO_RETRY = 600                    # how long a failed logo download won't be retried
LOGO_CACHE = {"Cache-Control": "public, max-age=86400"}


def base_url(request: Request) -> str:
    return str(request.base_url).rstrip("/")


async def prebuffered(gen, first: bytes, disconnected):
    """Sources deliver in bursts at the pace of their segments (one second, then nothing for several seconds). Collect a
    few seconds up front so Plex doesn't wait for the next burst right after the first one. Once the time is up, it
    starts with whatever is there; the ongoing fetch keeps running. If the client disconnects, this ends without
    further data."""
    held, held_bytes, pending = [first], len(first), None
    deadline = time.monotonic() + plex.PREBUFFER_SECONDS
    try:
        while held_bytes < plex.PREBUFFER_BYTES:
            if pending is None:
                pending = asyncio.ensure_future(anext(gen, None))
            left = deadline - time.monotonic()
            if left <= 0:
                break
            done, _ = await asyncio.wait({pending}, timeout=min(left, 0.5))
            if await disconnected():                     # nothing sent yet: otherwise the disconnect wouldn't be noticed
                return
            if not done:
                continue
            chunk, pending = pending.result(), None
            if not chunk:
                break
            held.append(chunk)
            held_bytes += len(chunk)
        yield b"".join(held)
        del held
        if pending is not None:
            chunk, pending = await pending, None
            if chunk:
                yield chunk
    finally:
        if pending is not None:
            pending.cancel()                             # also ends ffmpeg: the generator cleans up itself on cancellation


def build(c: Core) -> APIRouter:
    router = APIRouter()
    store, book, planner, activity, settings, epg = c.store, c.book, c.planner, c.activity, c.settings, c.epg
    this_pc = Depends(c.require_this_pc)
    logo_locks: dict[str, asyncio.Lock] = {}
    logo_failed: dict[str, float] = {}  # channel id -> time of the last failed logo download
    logo_dir = settings.data_dir / "plexlogos"

    def candidates() -> list[dict]:
        return [n for n in c.net_provider() if n["kind"] != "loopback" and not n["ip"].startswith(("127.", "169.254."))]

    def plex_base(request: Request) -> str:
        """Address for links that devices on the network fetch themselves (channel logos in the XMLTV). Chosen in
        settings; without a choice and on a request via 127.0.0.1 we use the hotspot network (where the TV box hangs),
        otherwise the LAN. With "127.0.0.1" in the link, the box would point at itself and find no logo."""
        url = request.base_url
        cands = candidates()
        chosen = store.get_setting("plex_ip") or ""
        pick = next((n for n in cands if n["ip"] == chosen), None)
        if pick is None and (url.hostname or "") in {"127.0.0.1", "::1", "localhost"}:
            pick = next((n for n in cands if n["kind"] == "hotspot"), None) or next((n for n in cands if n["kind"] == "lan"), None)
        if pick is None:
            return base_url(request)
        port = f":{url.port}" if url.port else ""
        return f"{url.scheme}://{pick['ip']}{port}"

    def logo_mode() -> str:
        return "reat" if store.get_setting("plex_logos") == "reat" else "original"

    def address_view(request: Request) -> dict:
        return {"logos": logo_mode(), "this_pc": c.is_this_pc(request), "selected": store.get_setting("plex_ip") or "", "effective": plex_base(request),
                "options": [{"ip": n["ip"], "iface": n["iface"], "kind": n["kind"]} for n in candidates()]}

    @router.get("/api/plex-address")
    def get_plex_address(request: Request):
        return address_view(request)

    @router.post("/api/plex-address", dependencies=[this_pc])
    def set_plex_address(body: PlexAddressBody, request: Request):
        if body.ip and body.ip not in {n["ip"] for n in candidates()}:
            raise HTTPException(400, "Unbekannte Adresse")
        store.set_setting("plex_ip", body.ip)
        return address_view(request)

    @router.post("/api/plex-logos", dependencies=[this_pc])
    def set_plex_logos(body: ModeBody, request: Request):
        if body.mode not in ("original", "reat"):
            raise HTTPException(400, "Ungültiger Modus")
        store.set_setting("plex_logos", body.mode)
        return address_view(request)

    @router.get("/api/plex")
    def plex_info():
        # The UI polls this regularly: read-only (book.numbered() would number new favorites)
        return {"channels": sum(1 for cid in store.favorites() if book.lookup(cid) is not None), "tuners": plex.TUNERS,
                "busy": activity.tuners_busy, "tag": plex.PLEX_TAG,
                "playing": sorted(activity.plex_streams()),      # channels Plex is currently fetching
                "streams": activity.plex_streams()}

    @router.get("/discover.json")
    def hdhr_discover(request: Request):
        return plex.discover(base_url(request), c.dev_id)

    @router.get("/device.xml")
    def hdhr_device(request: Request):
        return Response(plex.device_xml(base_url(request), c.dev_id), media_type="application/xml")

    @router.get("/lineup_status.json")
    def hdhr_lineup_status():
        return {"ScanInProgress": 0, "ScanPossible": 1, "Source": "Cable", "SourceList": ["Cable"]}

    @router.get("/lineup.json")
    def hdhr_lineup(request: Request):
        rows = [(n, store.display_name(ch.id, ch.name)) for n, ch in book.numbered()]
        return plex.lineup(rows, base_url(request))

    @router.api_route("/lineup.post", methods=["GET", "POST"])
    def hdhr_scan():
        return Response(status_code=200)  # "scan": the channel list is already set (favorites)

    @router.get("/plex/xmltv.xml")
    def plex_xmltv(request: Request):
        lo, hi = plex.window(epg.now())
        chans = book.numbered()
        progs = {n: epg.db.channel_programmes(ch.id, lo, hi) for n, ch in chans}
        base = plex_base(request)
        # We serve logos ourselves (with a REAT-TV badge); the version tag in the link makes Plex reload changed logos
        original = logo_mode() == "original"

        def icon(n: int, ch) -> str:
            # Plex clients like Android TV only load logos over HTTPS: channels with a public HTTPS logo keep it
            # unchanged, all others get our own (with badge, but HTTP only)
            if original and ch.logo.lower().startswith("https://"):
                return logos.source_url(ch.logo)
            return f"{base}/plex/logo/{n}.png?v={logos.logo_key(ch.logo, store.display_name(ch.id, ch.name))}"
        rows = [(n, store.display_name(ch.id, ch.name), icon(n, ch)) for n, ch in chans]
        return Response(plex.build_xmltv(rows, progs), media_type="application/xml")

    async def fetch_logo(url: str) -> tuple[bytes | None, str]:
        """Load the channel's logo (at most 3 MB). -> (bytes or None, content type)"""
        if not url.lower().startswith(("http://", "https://")):
            return None, ""
        try:
            r = await c.client.get(logos.source_url(url), timeout=8, headers={"User-Agent": logos.user_agent(settings.logo_contact)})
        except httpx.HTTPError:
            return None, ""
        if r.status_code != 200 or len(r.content) > logos.MAX_SOURCE_BYTES:
            return None, ""
        return r.content, r.headers.get("content-type", "")

    def keep_logo(cid: str, path, png: bytes) -> None:
        logo_dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(png)
        tmp.replace(path)
        for old in logo_dir.glob(f"{cid}-*.png"):            # clean up logos from earlier versions of the channel
            if old != path:
                old.unlink(missing_ok=True)

    @router.get("/plex/logo/{num}.png")
    async def plex_logo(num: int):
        """Channel logo for Plex: the channel's logo with a REAT-TV badge bottom right (fully rendered and cached)."""
        ch = book.by_number(num)
        if ch is None:
            raise HTTPException(404, "Sender nicht gefunden")
        name = store.display_name(ch.id, ch.name)
        path = logo_dir / f"{ch.id}-{logos.logo_key(ch.logo, name)}.png"
        if path.exists():
            return FileResponse(path, media_type="image/png", headers=LOGO_CACHE)
        async with logo_locks.setdefault(ch.id, asyncio.Lock()):
            if path.exists():
                return FileResponse(path, media_type="image/png", headers=LOGO_CACHE)
            recently_failed = time.monotonic() - logo_failed.get(ch.id, -LOGO_RETRY) < LOGO_RETRY
            data, ctype = (None, "") if recently_failed else await fetch_logo(ch.logo)
            if not logos.available():  # without Pillow: logo unchanged, no badge
                if data is None:
                    raise HTTPException(404, "Kein Logo")
                return Response(data, media_type=ctype or "image/png", headers=LOGO_CACHE)
            png = await asyncio.to_thread(logos.render_logo, data, name)
            if data is None and ch.logo:  # download failed: show the tile briefly, don't save it permanently
                logo_failed[ch.id] = time.monotonic()
                return Response(png, media_type="image/png", headers={"Cache-Control": "no-cache"})
            logo_failed.pop(ch.id, None)
            keep_logo(ch.id, path, png)
        return FileResponse(path, media_type="image/png", headers=LOGO_CACHE)

    @router.get("/auto/v{num}")
    async def plex_stream(num: int, request: Request):
        ch = book.by_number(num)
        if ch is None:
            raise HTTPException(404, "Sender nicht gefunden")
        if activity.tuners_busy >= plex.TUNERS:
            raise HTTPException(503, "Alle Tuner belegt")
        activity.tuners_busy += 1
        book.pin(ch)
        try:
            p, spec, _pb = await planner.plan_for(ch, "plex")
        except BaseException:
            activity.tuners_busy -= 1
            raise
        use_pipe = spec is not None and spec.pipe and await planner.ensure_frame(spec)
        log.info("Plex: %s requested (no. %s, %s, %s)", ch.name, num, "pipeline" if use_pipe else "direct", _pb["encoder"] or "copy")
        gen = c.ts_stream(ch, spec if (p.scales or use_pipe) else None)
        timed_out = False
        try:
            first = await asyncio.wait_for(anext(gen, None), plex.FIRST_BYTES_TIMEOUT)
        except asyncio.TimeoutError:
            first, timed_out = None, True
        if not first:  # source delivers nothing (offline, blocked): Plex should see an error, not an empty stream
            activity.tuners_busy -= 1
            await gen.aclose()
            reason = f"timeout after {plex.FIRST_BYTES_TIMEOUT:g}s" if timed_out else "no data (stream ended)"
            log.warning("Plex: %s (no. %s, %s) failed: %s", ch.name, num, "pipeline" if use_pipe else "direct", reason)
            raise HTTPException(502, "Quelle liefert keine Daten")
        log.info("Plex: %s playing (no. %s, %s)", ch.name, num, "pipeline" if use_pipe else "direct")

        async def body():
            if use_pipe:
                activity.plex_piped[id(gen)] = ch.id
            activity.plex_playing[id(gen)] = ch.id   # from here on the channel is playing in Plex (the UI marks it)
            try:
                if planner.slate_mode() != "off" and not use_pipe:
                    async for chunk in prebuffered(gen, first, request.is_disconnected):
                        yield chunk
                else:
                    yield first
                async for chunk in gen:
                    yield chunk
            finally:
                # Bookkeeping first, then cleanup with await: if the task is cancelled (client gone), every further
                # await in this block gets cancelled again.
                activity.plex_playing.pop(id(gen), None)
                activity.plex_piped.pop(id(gen), None)
                activity.tuners_busy -= 1
                log.info("Plex: %s ended", ch.name)
                with contextlib.suppress(Exception):
                    await gen.aclose()

        return StreamingResponse(body(), media_type="video/mp2t", headers={"Cache-Control": "no-store"})

    return router
