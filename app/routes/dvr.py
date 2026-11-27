"""DVR: schedule/list/cancel recordings, series rules, serve finished files and running recordings for playback."""
from __future__ import annotations

import asyncio
import re

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, Response

from app.core import Core
from app.dvr import new_recording
from app.schemas import DvrSettingsBody, RecordingBody, SeriesBody, SeriesPatchBody
from app.series import new_rule

NO_STORE = {"Cache-Control": "no-store"}
SEGMENT_RE = re.compile(r"seg\d{5,6}\.ts")


def build(c: Core) -> APIRouter:
    router = APIRouter()
    store = c.store

    @router.get("/api/dvr/recordings")
    def list_recordings():
        return sorted(store.recordings(), key=lambda r: r["start_ts"])

    @router.post("/api/dvr/recordings")
    def create_recording(body: RecordingBody):
        ch = c.channel_or_404(body.channel_id)
        if body.stop <= body.start:
            raise HTTPException(400, "Ende muss nach dem Start liegen")
        pad_start = body.pad_start_min if body.pad_start_min is not None else store.get_setting("dvr_pad_start_min", 0)
        pad_end = body.pad_end_min if body.pad_end_min is not None else store.get_setting("dvr_pad_end_min", 0)
        rec = new_recording(body.channel_id, body.title, body.start, body.stop, channel_name=ch.name,
                            source=body.source, pad_start_min=pad_start, pad_end_min=pad_end)
        store.add_recording(rec)
        return rec

    @router.get("/api/dvr/settings")
    def get_dvr_settings():
        return {"dvr_dir": store.get_setting("dvr_dir") or str(c.dvr.recordings_dir()),
                "pad_start_min": store.get_setting("dvr_pad_start_min", 0),
                "pad_end_min": store.get_setting("dvr_pad_end_min", 0)}

    @router.post("/api/dvr/settings")
    def set_dvr_settings(body: DvrSettingsBody):
        if body.dvr_dir is not None:
            store.set_setting("dvr_dir", body.dvr_dir)
        if body.pad_start_min is not None:
            store.set_setting("dvr_pad_start_min", body.pad_start_min)
        if body.pad_end_min is not None:
            store.set_setting("dvr_pad_end_min", body.pad_end_min)
        return get_dvr_settings()

    @router.delete("/api/dvr/recordings/{rec_id}")
    def delete_recording(rec_id: str):
        rec = store.get_recording(rec_id)
        if rec is not None and rec.get("series_id"):
            c.series.skip(rec)            # scheduled: don't bring it back; finished: counts as seen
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
