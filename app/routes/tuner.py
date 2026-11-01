"""Plex: Reat TV als virtueller Netzwerk-Tuner (HDHomeRun-Protokoll), Programmführer, Senderlogos, Strom."""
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
LOGO_RETRY = 600                    # so lange wird ein fehlgeschlagener Logo-Download nicht erneut versucht
LOGO_CACHE = {"Cache-Control": "public, max-age=86400"}


def base_url(request: Request) -> str:
    return str(request.base_url).rstrip("/")


async def prebuffered(gen, first: bytes, disconnected):
    """Quellen liefern in Schüben im Takt ihrer Abschnitte (erst eine Sekunde, dann einige Sekunden nichts). Ein paar Sekunden
    vorab sammeln, damit Plex nach dem ersten Schub nicht auf den nächsten wartet. Nach Ablauf der Zeit geht es mit dem los,
    was da ist; der laufende Abruf bleibt dabei erhalten. Beim Abbruch des Clients endet das ohne weitere Daten."""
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
            if await disconnected():                     # noch nichts gesendet: der Abbruch fiele sonst nicht auf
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
            pending.cancel()                             # beendet auch ffmpeg: der Erzeuger räumt bei Abbruch selbst auf


def build(c: Core) -> APIRouter:
    router = APIRouter()
    store, book, planner, activity, settings, epg = c.store, c.book, c.planner, c.activity, c.settings, c.epg
    this_pc = Depends(c.require_this_pc)
    logo_locks: dict[str, asyncio.Lock] = {}
    logo_failed: dict[str, float] = {}  # Sender-Id -> Zeitpunkt des letzten fehlgeschlagenen Logo-Downloads
    logo_dir = settings.data_dir / "plexlogos"

    def candidates() -> list[dict]:
        return [n for n in c.net_provider() if n["kind"] != "loopback" and not n["ip"].startswith(("127.", "169.254."))]

    def plex_base(request: Request) -> str:
        """Adresse für Links, die Geräte im Netz selbst abrufen (Senderlogos im XMLTV). Gewählt in den Einstellungen; ohne
        Wahl und bei einem Abruf über 127.0.0.1 nehmen wir das Hotspot-Netz (dort hängt die TV-Box), sonst das LAN.
        Mit "127.0.0.1" im Link zeigt die Box auf sich selbst und findet kein Logo."""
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
        # Die Oberfläche fragt das regelmäßig ab: nur lesen (book.numbered() würde neue Favoriten nummerieren)
        return {"channels": sum(1 for cid in store.favorites() if book.lookup(cid) is not None), "tuners": plex.TUNERS,
                "busy": activity.tuners_busy, "tag": plex.PLEX_TAG,
                "playing": sorted(activity.plex_streams()),      # Sender, die Plex gerade abruft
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
        return Response(status_code=200)  # "Suchlauf": die Senderliste steht schon (Favoriten)

    @router.get("/plex/xmltv.xml")
    def plex_xmltv(request: Request):
        lo, hi = plex.window(epg.now())
        chans = book.numbered()
        progs = {n: epg.db.channel_programmes(ch.id, lo, hi) for n, ch in chans}
        base = plex_base(request)
        # Logos liefern wir selbst aus (mit REAT-TV-Badge); die Kennung im Link lässt Plex geänderte Logos neu laden
        original = logo_mode() == "original"

        def icon(n: int, ch) -> str:
            # Plex-Clients wie Android TV laden Logos nur über HTTPS: Sender mit einem öffentlichen HTTPS-Logo tragen es
            # unverändert ein, alle anderen unser eigenes (mit Badge, aber nur per HTTP)
            if original and ch.logo.lower().startswith("https://"):
                return logos.source_url(ch.logo)
            return f"{base}/plex/logo/{n}.png?v={logos.logo_key(ch.logo, store.display_name(ch.id, ch.name))}"
        rows = [(n, store.display_name(ch.id, ch.name), icon(n, ch)) for n, ch in chans]
        return Response(plex.build_xmltv(rows, progs), media_type="application/xml")

    async def fetch_logo(url: str) -> tuple[bytes | None, str]:
        """Logo des Senders laden (höchstens 3 MB). -> (Bytes oder None, Content-Type)"""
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
        for old in logo_dir.glob(f"{cid}-*.png"):            # Logos früherer Versionen des Senders aufräumen
            if old != path:
                old.unlink(missing_ok=True)

    @router.get("/plex/logo/{num}.png")
    async def plex_logo(num: int):
        """Senderlogo für Plex: Logo des Senders mit REAT-TV-Badge unten rechts (fertig gerendert und zwischengespeichert)."""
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
            if not logos.available():  # ohne Pillow: Logo unverändert, ohne Badge
                if data is None:
                    raise HTTPException(404, "Kein Logo")
                return Response(data, media_type=ctype or "image/png", headers=LOGO_CACHE)
            png = await asyncio.to_thread(logos.render_logo, data, name)
            if data is None and ch.logo:  # Download gescheitert: Kachel nur kurz zeigen, nicht dauerhaft speichern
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
        gen = c.ts_stream(ch, spec if (p.scales or use_pipe) else None)
        try:
            first = await asyncio.wait_for(anext(gen, None), plex.FIRST_BYTES_TIMEOUT)
        except asyncio.TimeoutError:
            first = None
        if not first:  # Quelle liefert nichts (offline, gesperrt): Plex soll einen Fehler sehen, keinen leeren Stream
            activity.tuners_busy -= 1
            await gen.aclose()
            raise HTTPException(502, "Quelle liefert keine Daten")
        log.info("Plex: %s playing (no. %s, %s)", ch.name, num, "pipeline" if use_pipe else "direct")

        async def body():
            if use_pipe:
                activity.plex_piped[id(gen)] = ch.id
            activity.plex_playing[id(gen)] = ch.id   # ab hier läuft der Sender in Plex (die Oberfläche markiert ihn)
            try:
                if planner.slate_mode() != "off" and not use_pipe:
                    async for chunk in prebuffered(gen, first, request.is_disconnected):
                        yield chunk
                else:
                    yield first
                async for chunk in gen:
                    yield chunk
            finally:
                # Erst die Buchführung, dann das Aufräumen mit await: wird die Aufgabe abgebrochen (Client weg), bricht
                # jedes weitere await in diesem Block erneut ab.
                activity.plex_playing.pop(id(gen), None)
                activity.plex_piped.pop(id(gen), None)
                activity.tuners_busy -= 1
                log.info("Plex: %s ended", ch.name)
                with contextlib.suppress(Exception):
                    await gen.aclose()

        return StreamingResponse(body(), media_type="video/mp2t", headers={"Cache-Control": "no-store"})

    return router
