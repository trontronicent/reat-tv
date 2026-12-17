"""DVR: schedule/list/cancel recordings, series rules, serve finished files and running recordings for playback."""
from __future__ import annotations

import asyncio
import re

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, Response

from app.core import Core
from app.dvr import DEFAULT_PAD_MIN, DEFAULT_RETRY_MAX, DEFAULT_RETRY_THRESHOLD, new_recording
from app.metadata import norm_key, recording_kind
from app.schemas import (
    DvrSettingsBody,
    RecordingBody,
    RecordingMetaPatchBody,
    SeriesBody,
    SeriesPatchBody,
    ShowMetaPatchBody,
)
from app.series import new_rule, retry_state

NO_STORE = {"Cache-Control": "no-store"}
SEGMENT_RE = re.compile(r"seg\d{5,6}\.ts")


def build(c: Core) -> APIRouter:
    router = APIRouter()
    store = c.store

    @router.get("/api/dvr/recordings")
    def list_recordings():
        threshold = int(store.get_setting("dvr_retry_threshold", DEFAULT_RETRY_THRESHOLD))
        max_tries = int(store.get_setting("dvr_retry_max", DEFAULT_RETRY_MAX))
        recs = store.recordings()
        out = []
        for r in sorted(recs, key=lambda x: x["start_ts"]):
            item = dict(r)
            item["media_type"] = recording_kind(item)
            item["retry"] = retry_state(r, recs, threshold, max_tries)
            out.append(item)
        return out

    @router.post("/api/dvr/recordings/{rec_id}/keep")
    def keep_recording(rec_id: str):
        """Keep this recording as it is: no automatic new attempt, a planned one is cancelled."""
        rec = store.get_recording(rec_id)
        if rec is None:
            raise HTTPException(404, "Aufnahme nicht gefunden")
        store.update_recording(rec_id, retry_disabled=True)
        for r in store.recordings():
            if r.get("replaces_id") == rec_id and r.get("status") in ("scheduled", "warming"):
                c.dvr.cancel(r["id"])
        return {"ok": True}

    @router.post("/api/dvr/recordings/{rec_id}/retry")
    def allow_retry(rec_id: str):
        """Undo "keep": automatic new attempts are allowed again."""
        if store.get_recording(rec_id) is None:
            raise HTTPException(404, "Aufnahme nicht gefunden")
        store.update_recording(rec_id, retry_disabled=False)
        return {"ok": True}

    @router.post("/api/dvr/recordings")
    def create_recording(body: RecordingBody):
        ch = c.channel_or_404(body.channel_id)
        if body.stop <= body.start:
            raise HTTPException(400, "Ende muss nach dem Start liegen")
        pad_start = body.pad_start_min if body.pad_start_min is not None else store.get_setting("dvr_pad_start_min", DEFAULT_PAD_MIN)
        pad_end = body.pad_end_min if body.pad_end_min is not None else store.get_setting("dvr_pad_end_min", DEFAULT_PAD_MIN)
        rec = new_recording(body.channel_id, body.title, body.start, body.stop, channel_name=ch.name,
                            source=body.source, pad_start_min=pad_start, pad_end_min=pad_end)
        store.add_recording(rec)
        return rec

    @router.get("/api/dvr/storage")
    def get_dvr_storage():
        return c.dvr.storage_status()

    @router.get("/api/dvr/settings")
    def get_dvr_settings():
        return {"dvr_dir": store.get_setting("dvr_dir") or str(c.dvr.recordings_dir()),
                "pad_start_min": store.get_setting("dvr_pad_start_min", DEFAULT_PAD_MIN),
                "pad_end_min": store.get_setting("dvr_pad_end_min", DEFAULT_PAD_MIN),
                "detect_ads": bool(store.get_setting("dvr_detect_ads", True)),
                "detect_markers": bool(store.get_setting("dvr_detect_markers", True)),
                "auto_skip_ads": bool(store.get_setting("dvr_auto_skip_ads", False)),
                "auto_skip_preroll": bool(store.get_setting("dvr_auto_skip_preroll", False)),
                "auto_skip_intro": bool(store.get_setting("dvr_auto_skip_intro", False)),
                "auto_skip_credits": bool(store.get_setting("dvr_auto_skip_credits", False)),
                "tmdb_api_key": store.get_setting("tmdb_api_key", ""),
                "thetvdb_api_key": store.get_setting("thetvdb_api_key", ""),
                "retry_threshold": int(store.get_setting("dvr_retry_threshold", DEFAULT_RETRY_THRESHOLD)),
                "retry_max": int(store.get_setting("dvr_retry_max", DEFAULT_RETRY_MAX)),
                "compress_hevc": bool(store.get_setting("dvr_compress_hevc", False))}

    @router.post("/api/dvr/settings")
    def set_dvr_settings(body: DvrSettingsBody):
        if body.dvr_dir is not None:
            store.set_setting("dvr_dir", body.dvr_dir)
        if body.pad_start_min is not None:
            store.set_setting("dvr_pad_start_min", body.pad_start_min)
        if body.pad_end_min is not None:
            store.set_setting("dvr_pad_end_min", body.pad_end_min)
        if body.detect_ads is not None:
            store.set_setting("dvr_detect_ads", body.detect_ads)
        if body.detect_markers is not None:
            store.set_setting("dvr_detect_markers", body.detect_markers)
        if body.auto_skip_ads is not None:
            store.set_setting("dvr_auto_skip_ads", body.auto_skip_ads)
        if body.auto_skip_preroll is not None:
            store.set_setting("dvr_auto_skip_preroll", body.auto_skip_preroll)
        if body.auto_skip_intro is not None:
            store.set_setting("dvr_auto_skip_intro", body.auto_skip_intro)
        if body.auto_skip_credits is not None:
            store.set_setting("dvr_auto_skip_credits", body.auto_skip_credits)
        if body.compress_hevc is not None:
            store.set_setting("dvr_compress_hevc", body.compress_hevc)
        if body.tmdb_api_key is not None:
            store.set_setting("tmdb_api_key", body.tmdb_api_key.strip())
        if body.thetvdb_api_key is not None:
            store.set_setting("thetvdb_api_key", body.thetvdb_api_key.strip())
        if body.retry_threshold is not None:
            store.set_setting("dvr_retry_threshold", max(0, int(body.retry_threshold)))
        if body.retry_max is not None:
            store.set_setting("dvr_retry_max", max(0, int(body.retry_max)))
        return get_dvr_settings()

    @router.get("/api/dvr/recordings/{rec_id}")
    def get_recording(rec_id: str):
        rec = store.get_recording(rec_id)
        if not rec:
            raise HTTPException(404, "Aufnahme nicht gefunden")
        return rec

    def _ep_sort_key(rec: dict) -> tuple:
        s = rec.get("season")
        e = rec.get("episode")
        return (
            s if s is not None else 10**9,
            e if e is not None else 10**9,
            rec.get("start") or rec.get("start_ts") or 0,
            rec.get("id") or "",
        )

    @router.get("/api/dvr/recordings/{rec_id}/next")
    def get_next_recording(rec_id: str):
        rec = store.get_recording(rec_id)
        if not rec:
            raise HTTPException(404, "Aufnahme nicht gefunden")
        if recording_kind(rec) != "show":
            return {"next": None}
        series_id = rec.get("series_id") or ""
        key = norm_key(rec.get("series_title") or rec.get("title") or "")
        playable = ("completed", "recording", "remuxing")
        eps = []
        for r in store.recordings():
            if recording_kind(r) != "show":
                continue
            r_key = norm_key(r.get("series_title") or r.get("title") or "")
            same_show = (series_id and r.get("series_id") == series_id) or (key and r_key == key)
            if not same_show:
                continue
            if r["id"] == rec_id or r.get("status") in playable:
                eps.append(r)
        eps.sort(key=_ep_sort_key)
        idx = next((i for i, r in enumerate(eps) if r["id"] == rec_id), -1)
        if idx < 0:
            return {"next": None}
        cur_se = (rec.get("season"), rec.get("episode"))
        has_se = cur_se[0] is not None and cur_se[1] is not None
        for cand in eps[idx + 1:]:
            if cand.get("status") not in playable:
                continue
            if has_se and (cand.get("season"), cand.get("episode")) == cur_se:
                continue
            item = dict(cand)
            item["media_type"] = recording_kind(item)
            return {"next": item}
        return {"next": None}

    @router.post("/api/dvr/recordings/{rec_id}/detect-ads")
    async def trigger_detect_ads(rec_id: str):
        rec = store.get_recording(rec_id)
        if not rec:
            raise HTTPException(404, "Aufnahme nicht gefunden")
        if rec.get("status") != "completed" or not rec.get("file_path"):
            raise HTTPException(400, "Aufnahme ist noch nicht abgeschlossen")
        store.update_recording(rec_id, ads_status="pending")
        c.dvr.schedule_ad_detection(rec_id, background=False)
        return {"ok": True, "ads_status": "pending"}

    @router.delete("/api/dvr/recordings/{rec_id}")
    def delete_recording(rec_id: str):
        rec = store.get_recording(rec_id)
        if rec is not None and rec.get("series_id"):
            c.series.skip(rec)            # scheduled: don't bring it back; finished: counts as seen
        elif rec is not None and rec.get("replaces_id") and rec.get("status") in ("scheduled", "warming"):
            if store.get_recording(rec["replaces_id"]) is not None:
                store.update_recording(rec["replaces_id"], retry_disabled=True)
        if not c.dvr.cancel(rec_id):
            raise HTTPException(404, "Aufnahme nicht gefunden")
        return {"ok": True}

    def series_view(rule: dict) -> dict:
        recs = [r for r in store.recordings() if r.get("series_id") == rule["id"]]
        out = {k: v for k, v in rule.items() if k not in ("have", "skipped")}
        out.update(episodes_have=len({v.get("label") or k for k, v in (rule.get("have") or {}).items()}),
                   scheduled=sum(r["status"] in ("scheduled", "warming") for r in recs),
                   recording=sum(r["status"] in ("recording", "remuxing") for r in recs),
                   completed=sum(r["status"] == "completed" for r in recs),
                   failed=sum(r["status"] == "failed" for r in recs))
        return out

    @router.get("/api/dvr/series")
    def list_series():
        return sorted((series_view(r) for r in store.series_rules()), key=lambda r: r["title"].lower())

    @router.post("/api/dvr/series")
    async def create_series(body: SeriesBody):
        ch = c.channel_or_404(body.channel_id)
        if not body.title.strip():
            raise HTTPException(400, "Titel fehlt")
        for r in store.series_rules():
            if r["channel_id"] == body.channel_id and r["title"].strip().lower() == body.title.strip().lower():
                return series_view(r)            # the same series twice is the same rule
        rule = new_rule(body.channel_id, body.title.strip(), channel_name=ch.name, match=body.match,
                        new_only=body.new_only, keep=body.keep)
        store.add_series(rule)
        await asyncio.to_thread(c.series.run)    # schedule what the guide already shows right away
        return series_view(store.get_series(rule["id"]))

    @router.post("/api/dvr/series/{rule_id}")
    async def patch_series(rule_id: str, body: SeriesPatchBody):
        if store.get_series(rule_id) is None:
            raise HTTPException(404, "Serie nicht gefunden")
        fields = {k: v for k, v in body.model_dump().items() if v is not None}
        if "match" in fields and fields["match"] not in ("exact", "prefix"):
            raise HTTPException(400, "match: exact oder prefix")
        if "keep" in fields:
            fields["keep"] = max(0, fields["keep"])
        store.update_series(rule_id, **fields)
        await asyncio.to_thread(c.series.run)
        return series_view(store.get_series(rule_id))

    @router.delete("/api/dvr/series/{rule_id}")
    def delete_series(rule_id: str, recordings: str = "keep"):
        """Removes the rule and its not yet finished recordings; `recordings=all` also deletes the finished ones."""
        if store.get_series(rule_id) is None:
            raise HTTPException(404, "Serie nicht gefunden")
        for r in store.recordings():
            if r.get("series_id") == rule_id and (recordings == "all" or r["status"] in ("scheduled", "warming")):
                c.dvr.cancel(r["id"])
        store.remove_series(rule_id)
        return {"ok": True}

    @router.patch("/api/dvr/recordings/{rec_id}")
    async def patch_recording(rec_id: str, body: RecordingMetaPatchBody):
        rec = store.get_recording(rec_id)
        if not rec:
            raise HTTPException(404, "Aufnahme nicht gefunden")
        fields = {k: v for k, v in body.model_dump().items() if v is not None}
        if "media_type" in fields and fields["media_type"] not in ("show", "movie", "unclassified"):
            raise HTTPException(400, "media_type: show, movie oder unclassified")
        if "poster_url" in fields and c.metadata:
            if fields["poster_url"]:
                key = await asyncio.to_thread(c.metadata.cache_image, fields["poster_url"])
                if key:
                    fields["poster_key"] = key
            else:
                fields["poster_key"] = ""
        season = fields.get("season", rec.get("season"))
        episode = fields.get("episode", rec.get("episode"))
        if season is not None or episode is not None:
            s_part = f"S{int(season):02d}" if season is not None else ""
            e_part = f"E{int(episode):02d}" if episode is not None else ""
            fields["ep_label"] = s_part + e_part
        store.update_recording(rec_id, **fields)
        updated = store.get_recording(rec_id)
        meta_keys = {"title", "series_title", "sub_title", "season", "episode", "year", "desc", "category", "media_type"}
        if updated and updated.get("status") == "completed" and updated.get("file_path") and (meta_keys & set(fields)):
            await asyncio.to_thread(c.dvr.retag_and_move, updated)
            updated = store.get_recording(rec_id)
        updated["media_type"] = recording_kind(updated)
        return updated

    @router.post("/api/dvr/organize")
    async def organize_recordings():
        """Move all completed recordings into Shows / Movies / Other and write MP4 metadata tags."""
        return await asyncio.to_thread(c.dvr.organize_all)

    @router.post("/api/dvr/compress", status_code=202)
    async def compress_recordings():
        """Start background HEVC compression of all completed recordings."""
        return c.dvr.start_compress_all()

    @router.get("/api/dvr/compress")
    def compress_status():
        return dict(c.dvr.compress_state)

    def _collect_shows() -> list[dict]:
        shows: dict[str, dict] = {}
        all_meta = store.all_show_meta()
        for rule in store.series_rules():
            k = norm_key(rule["title"])
            shows.setdefault(k, {"key": k, "title": rule["title"], "rule": series_view(rule), "recordings": []})
        for rec in store.recordings():
            if recording_kind(rec) != "show":
                continue
            stitle = (rec.get("series_title") or rec.get("title") or "").strip()
            k = norm_key(stitle)
            if not k:
                continue
            entry = shows.setdefault(k, {"key": k, "title": stitle, "rule": None, "recordings": []})
            entry["recordings"].append(rec)
        out = []
        for k, entry in shows.items():
            meta = all_meta.get(k) or {}
            recs = entry["recordings"]
            seasons = sorted({r["season"] for r in recs if r.get("season") is not None})
            has_unnumbered = any(r.get("season") is None for r in recs)
            out.append({
                "key": k,
                "title": meta.get("title") or entry["title"],
                "overview": meta.get("overview") or "",
                "year": meta.get("year") or "",
                "genres": meta.get("genres") or [],
                "poster_key": meta.get("poster_key") or "",
                "poster_url": meta.get("poster_url") or "",
                "provider": meta.get("provider") or "",
                "external_id": meta.get("external_id") or "",
                "rule": entry["rule"],
                "seasons": seasons,
                "has_unnumbered": has_unnumbered,
                "total": len(recs),
                "completed": sum(1 for r in recs if r.get("status") == "completed"),
                "scheduled": sum(1 for r in recs if r.get("status") in ("scheduled", "warming")),
                "recording": sum(1 for r in recs if r.get("status") in ("recording", "remuxing")),
            })
        return sorted(out, key=lambda s: s["title"].lower())

    @router.get("/api/dvr/shows")
    def list_shows():
        return _collect_shows()

    @router.post("/api/dvr/shows/enrich")
    async def enrich_shows():
        if c.metadata:
            for s in _collect_shows():
                if not s.get("poster_key") and not s.get("overview"):
                    await asyncio.to_thread(c.metadata.ensure_show_meta, s["title"], fetch_online=True)
        return _collect_shows()

    @router.post("/api/dvr/shows/meta")
    async def save_show_meta(body: ShowMetaPatchBody):
        if not c.metadata:
            raise HTTPException(503, "Metadaten-Dienst nicht verfügbar")
        fields = {k: v for k, v in body.model_dump().items() if k != "key" and v is not None}
        return await asyncio.to_thread(c.metadata.save_show_meta, body.key, fields)

    @router.post("/api/dvr/shows/{show_key}/detect-markers")
    async def trigger_show_markers(show_key: str):
        count = await c.dvr.detect_markers_for_show(show_key)
        return {"ok": True, "updated": count}

    @router.get("/api/dvr/metadata/search")
    async def search_metadata(q: str, type: str = "multi", provider: str = "auto"):
        if not c.metadata:
            return []
        return await asyncio.to_thread(c.metadata.search, q, type, provider)

    @router.get("/api/dvr/artwork/{key}")
    def get_artwork(key: str):
        path = c.metadata.artwork_path(key) if c.metadata else None
        if not path:
            raise HTTPException(404, "Bild nicht gefunden")
        return FileResponse(path, headers={"Cache-Control": "public, max-age=604800"})

    @router.get("/recordings/{rec_id}/live.m3u8")
    def recording_live(rec_id: str):
        """Watch a recording while it runs: an HLS event playlist from its start (seekable) to now."""
        rec = store.get_recording(rec_id)
        text = c.dvr.live_playlist(rec) if rec is not None else None
        if text is None:
            raise HTTPException(404, "Aufnahme läuft nicht")
        return Response(text, media_type="application/vnd.apple.mpegurl", headers=NO_STORE)

    @router.get("/recordings/{rec_id}/{segment}")
    def recording_live_segment(rec_id: str, segment: str):
        if not SEGMENT_RE.fullmatch(segment) or store.get_recording(rec_id) is None:
            raise HTTPException(404, "Segment nicht gefunden")
        path = c.dvr.live_dir(rec_id) / segment
        if not path.is_file():
            raise HTTPException(404, "Segment nicht gefunden")
        return FileResponse(path, media_type="video/mp2t", headers={"Cache-Control": "max-age=3600"})

    @router.get("/recordings/{rec_id}.mp4")
    def recording_file(rec_id: str):
        rec = store.get_recording(rec_id)
        if rec is None or rec["status"] != "completed" or not rec.get("file_path"):
            raise HTTPException(404, "Aufnahme nicht gefunden")
        return FileResponse(rec["file_path"], media_type="video/mp4", headers=NO_STORE)

    return router
