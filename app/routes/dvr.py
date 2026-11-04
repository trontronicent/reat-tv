"""DVR: schedule/list/cancel recordings, serve finished files for playback."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from app.core import Core
from app.dvr import new_recording
from app.schemas import DvrSettingsBody, RecordingBody

NO_STORE = {"Cache-Control": "no-store"}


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
        if not c.dvr.cancel(rec_id):
            raise HTTPException(404, "Aufnahme nicht gefunden")
        return {"ok": True}

    @router.get("/recordings/{rec_id}.mp4")
    def recording_file(rec_id: str):
        rec = store.get_recording(rec_id)
        if rec is None or rec["status"] != "completed" or not rec.get("file_path"):
            raise HTTPException(404, "Aufnahme nicht gefunden")
        return FileResponse(rec["file_path"], media_type="video/mp4", headers=NO_STORE)

    return router
