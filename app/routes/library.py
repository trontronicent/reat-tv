"""Channel inventory: list, favorites, names, playlists, custom filters."""
from __future__ import annotations

import asyncio
import logging
import shutil
import time
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request

from app import logsetup
from app.core import Core
from app.playlist import Channel, is_web
from app.schemas import FallbacksBody, FavBody, FilterBody, IdsBody, RenameBody, ReplaceBody, UrlBody, UrlsBody

log = logging.getLogger("reat-tv")
MAX_LISTS = 50                    # this many saved channel lists
MAX_FILTERS = 50                  # this many custom filters
LIST_FILES = {".m3u", ".m3u8"}    # only files like these can be opened as a list


def build(c: Core) -> APIRouter:
    router = APIRouter()
    store, playlist, book, settings, batch = c.store, c.playlist, c.book, c.settings, c.batch

    def list_source(text: str, request: Request) -> str:
        """A URL, or the full path of a file (only on this PC: other devices should not be able to open files here)."""
        source = text.strip().strip('"')                   # Explorer's "copy as path" adds quotation marks
        if is_web(source):
            return source
        if not Path(source).is_absolute() or Path(source).suffix.lower() not in LIST_FILES:
            raise HTTPException(400, "Nur http(s)-Adressen oder der volle Pfad einer .m3u-Datei")
        c.require_this_pc(request)
        return source

    @router.get("/api/channels")
    def channels():
        pos = {cid: i for i, cid in enumerate(store.favorites())}
        return ([book.view(ch, pos) for ch in playlist.channels] +
                [{**book.view(ch, pos), "kept": True} for ch in book.kept()])

    @router.get("/api/state")
    def state():
        return {"playlist": {"url": playlist.url, "count": len(playlist.channels),
                             "age_seconds": playlist.cache_age, "error": playlist.error},
                "countries": sorted({ch.country for ch in playlist.channels if ch.country}),
                "groups": sorted({ch.group for ch in playlist.channels if ch.group}),
                "encoders": c.planner.encoders(),
                "ffmpeg_ok": shutil.which(settings.ffmpeg) is not None,
                "defaults": c.planner.effective(""),
                "default_playlist_url": settings.playlist_url,
                "dvr_storage": c.dvr.storage_status()}

    @router.post("/api/favorite")
    def favorite(body: FavBody):
        ch = c.channel_or_404(body.id)
        store.set_favorite(body.id, body.on, ch.as_dict())
        return {"ok": True}

    @router.post("/api/favorites/order")
    def favorites_order(body: IdsBody):
        store.set_favorite_order(body.ids)
        return {"ok": True}

    @router.get("/api/channels/{cid}/successors")
    def successors(cid: str):
        """Channels of the current list that could be this missing favorite: same name or same tvg-id, best first."""
        meta = store.favorite_channel(cid)
        if meta is None:
            raise HTTPException(404, "Kein Favorit")
        return [{"id": ch.id, "name": ch.name, "host": urlsplit(ch.url).hostname or ""}
                for _, ch in book.candidates(meta) if ch.id != cid]

    @router.post("/api/channels/replace")
    def replace_channel(body: ReplaceBody):
        if store.favorite_channel(body.old) is None:
            raise HTTPException(404, "Kein Favorit")
        ch = playlist.get(body.new)
        if ch is None:
            raise HTTPException(404, "Sender nicht in der aktuellen Liste")
        moved = book.move(body.old, ch)
        c.start_epg_refresh()
        return {"ok": True, **moved}

    @router.post("/api/rename")
    def rename(body: RenameBody):
        c.channel_or_404(body.id)
        store.rename(body.id, body.name)
        return {"ok": True}

    def _fallback_view(cid: str) -> dict:
        ch = book.primary(cid)
        if ch is None:
            raise HTTPException(404, "Sender nicht gefunden")
        cfg = store.fallbacks_for(cid)
        cands = []
        if c.fallbacks is not None:
            cands = [{k: v for k, v in row.items() if k != "channel"}
                     for row in c.fallbacks.candidates(ch, include_blocked=True)]
        pref = ch.preferred()
        return {
            "channel_id": cid,
            "name": store.display_name(cid, ch.name),
            "primary": {"url": pref.url, "host": urlsplit(pref.url).hostname or ""},
            "active": c.fallbacks.active_info(cid) if c.fallbacks is not None else None,
            "order": cfg["order"],
            "blocked": cfg["blocked"],
            "candidates": cands,
        }

    @router.get("/api/channels/{cid}/fallbacks")
    def get_fallbacks(cid: str):
        return _fallback_view(cid)

    @router.post("/api/channels/{cid}/fallbacks")
    def set_fallbacks(cid: str, body: FallbacksBody):
        if book.primary(cid) is None:
            raise HTTPException(404, "Sender nicht gefunden")
        store.set_fallbacks(cid, body.order, body.blocked)
        if c.fallbacks is not None:
            c.fallbacks.reset(cid)
        return _fallback_view(cid)

    @router.post("/api/channels/{cid}/fallbacks/reset")
    def reset_fallbacks(cid: str):
        if book.primary(cid) is None:
            raise HTTPException(404, "Sender nicht gefunden")
        if c.fallbacks is not None:
            c.fallbacks.reset(cid)
        return _fallback_view(cid)

    # ---- Load playlist
    def saved_lists() -> list[dict]:
        """The default and the active list are always included."""
        rows = list(store.get_setting("saved_lists") or [])
        for url in (playlist.url, settings.playlist_url):
            if not any(r["url"] == url for r in rows):
                rows.insert(0, {"url": url})
        return rows

    def remember_list(url: str, **fields) -> None:
        rows = saved_lists()
        row = next((r for r in rows if r["url"] == url), None)
        if row is None:
            row = {"url": url}
            rows.append(row)
        row.update(fields)
        store.set_setting("saved_lists", rows[-MAX_LISTS:])

    async def channels_of(url: str) -> list[Channel]:
        if url == playlist.url:
            return list(playlist.channels)
        try:
            found = await asyncio.to_thread(playlist.peek, url)
        except Exception as e:                             # network, HTTP, broken file
            log.warning("List %s failed to load: %s", logsetup.mask(url), type(e).__name__)
            raise HTTPException(502, f"Playlist nicht ladbar ({e.__class__.__name__})") from e
        if not found:
            raise HTTPException(502, "Keine Sender in der Playlist gefunden")
        return found

    def guide_follows(before: set[str]) -> None:
        """Program data is keyed to the channel id: new channels fetch it right away, not just at the next daily run."""
        if {ch.id for ch in playlist.channels} - before and not c.epg.running:
            c.start_epg_refresh()

    @router.post("/api/playlist")
    def set_playlist(body: UrlBody, request: Request):
        url = list_source(body.url.strip() or settings.playlist_url, request)
        before = {ch.id for ch in playlist.channels}
        if not playlist.set_url(url):
            raise HTTPException(502, playlist.error or "Playlist nicht ladbar")
        store.set_setting("playlist_url", url)
        book.sync_favorites()
        guide_follows(before)
        remember_list(url, count=len(playlist.channels), updated=int(time.time()))
        return {"ok": True, "count": len(playlist.channels)}

    # ---- Saved channel lists
    @router.get("/api/lists")
    def get_lists():
        return {"lists": saved_lists(), "active": playlist.url, "default": settings.playlist_url,
                "testing": c.list_test_url if batch.running else None}

    @router.post("/api/lists/remember")
    def add_list(body: UrlBody, request: Request):
        remember_list(list_source(body.url, request))
        return get_lists()

    @router.post("/api/lists/remove")
    def remove_list(body: UrlBody):
        store.set_setting("saved_lists", [r for r in saved_lists() if r["url"] != body.url])
        return get_lists()

    @router.post("/api/lists/order")
    def order_lists(body: UrlsBody):
        rows = saved_lists()
        by_url = {r["url"]: r for r in rows}
        ordered = []
        seen = set()
        for u in body.urls:
            if u in by_url and u not in seen:
                ordered.append(by_url[u])
                seen.add(u)
        ordered += [r for r in rows if r["url"] not in seen]
        store.set_setting("saved_lists", ordered)
        return get_lists()

    @router.post("/api/lists/refresh")
    async def refresh_list(body: UrlBody, request: Request):
        """Refetch a list. The active one gets replaced; for the others we only remember the count."""
        url = list_source(body.url, request)
        if url == playlist.url:
            before = {ch.id for ch in playlist.channels}
            if not await asyncio.to_thread(playlist.refresh, True):
                raise HTTPException(502, playlist.error or "Playlist nicht ladbar")
            book.sync_favorites()
            guide_follows(before)
            count = len(playlist.channels)
        else:
            if c.fallbacks is not None:
                await asyncio.to_thread(c.fallbacks.refresh_list, url, True)
            count = len(await channels_of(url))
        remember_list(url, count=count, updated=int(time.time()))
        return get_lists()

    @router.post("/api/lists/test", status_code=202)
    async def test_list(body: UrlBody, request: Request):
        """Test a saved list without loading it. The result stays attached to the list."""
        url = list_source(body.url, request)
        if batch.running:
            raise HTTPException(409, "Es läuft bereits ein Test")
        chans = await channels_of(url)
        if not chans:
            raise HTTPException(400, "Keine Sender zum Testen")
        if batch.running:                                  # (loading took a while)
            raise HTTPException(409, "Es läuft bereits ein Test")
        c.list_test_url = url

        def finished():
            remember_list(url, count=batch.total, tested=int(time.time()), ok=batch.ok, offline=batch.offline)
        batch.on_done = finished
        batch.start(chans)
        return batch.status(0) | {"changes": []}

    # ---- Custom filters (same for all devices)
    @router.get("/api/filters")
    def get_filters():
        return store.get_setting("filters") or []

    @router.post("/api/filters")
    def save_filter(body: FilterBody):
        name = body.name.strip()[:60]
        if not name:
            raise HTTPException(400, "Name fehlt")
        rows = [f for f in get_filters() if f["name"] != name]
        rows.append({**body.model_dump(), "name": name})
        rows = sorted(rows, key=lambda f: f["name"].lower())[:MAX_FILTERS]
        store.set_setting("filters", rows)
        return rows

    @router.post("/api/filters/remove")
    def remove_filter(body: FilterBody):
        rows = [f for f in get_filters() if f["name"] != body.name]
        store.set_setting("filters", rows)
        return rows

    return router
