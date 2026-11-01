"""Wie läuft ein Sender zu einem Ziel: Wiedergabe-Einstellung, Auflösung der Quelle, Skalierung, Pipeline."""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

import httpx

from app import slate, sr, upscale
from app.channels import ChannelBook
from app.playlist import Channel
from app.proxy import upstream_headers
from app.store import Store
from app.streaminfo import find_ffprobe, probe_best
from app.transcode import detect_encoders
from config import Settings

log = logging.getLogger("reat-tv")
ENCODER_PREFERENCE = ("nvenc", "qsv", "amf", "cpu")
SOURCE_TTL = 600      # So lange gilt die ermittelte Auflösung einer Quelle, so lange bleibt ein Rückfall stehen (Sekunden)
SLATE_MODES = ("off", "light", "full")


class Planner:
    def __init__(self, settings: Settings, store: Store, book: ChannelBook, client: httpx.AsyncClient, encoders=None, source_probe=None,
                 sr_ready=None, slate_bytes=None):
        self.settings, self.store, self.book, self.client = settings, store, book, client
        self.source_probe, self.slate_bytes = source_probe, slate_bytes
        self.transcoder = None                               # (setzt build_core: der Transcoder braucht umgekehrt die Logo-Bilder von hier)
        self._encoders = encoders
        self.sr_cfg = sr.config_from(settings.sr_python, settings.sr_model)   # Modell für "Hochwertig" (fehlt: Stufe nicht verfügbar)
        self.sr_test_pending = bool(self.sr_cfg) and sr_ready is None
        self.ai_ok = bool(sr_ready)                          # wird beim Start per Selbsttest gesetzt
        self.ai_bad: dict[str, float] = {}                   # Sender, bei denen die Pipeline scheiterte: eine Weile Lanczos
        self.pipe_bad: dict[str, float] = {}                 # Sender, die sich nicht über die Pipeline schicken ließen
        self.frames: dict[tuple[int, int], Path] = {}        # Logo als rohes Bild je Ausgabegröße (für das Mischpult)
        self.sources: dict[str, tuple[float, str, dict]] = {}   # Sender-Id -> (Zeit, URL, {height, width, fps, vindex})
        self.ffprobe = find_ffprobe(settings.ffmpeg)

    # ---- Einstellungen
    def encoders(self) -> list[dict]:
        if self._encoders is None:
            self._encoders = detect_encoders(self.settings.ffmpeg)
        return self._encoders

    def slate_mode(self) -> str:
        v = self.store.get_setting("slate", "light")
        return v if v in SLATE_MODES else "light"

    @staticmethod
    def recently(failures: dict[str, float], cid: str) -> bool:
        return time.monotonic() - failures.get(cid, -1e9) <= SOURCE_TTL

    def in_pipeline(self, cid: str) -> bool:
        return self.slate_mode() == "full" and not self.recently(self.pipe_bad, cid)

    def effective(self, cid: str) -> dict:
        pb = self.store.get_playback(cid)
        avail = [e["id"] for e in self.encoders()]
        enc = pb["encoder"] if pb["encoder"] in avail else next((k for k in ENCODER_PREFERENCE if k in avail), None)
        out = {"mode": pb["mode"], "encoder": enc}
        ch = self.book.lookup(cid)
        if ch is not None and ch.is_dash:  # DASH kann weder hls.js noch die Durchleitung: immer umkodieren
            out.update(mode="transcode", forced="dash")
        elif self.in_pipeline(cid):        # alles läuft über die Pipeline, also wird immer neu kodiert (Einstellung passt sich an)
            out.update(mode="transcode", forced="pipeline")
        return out

    def quality_for(self, target: str) -> upscale.Quality:
        return upscale.parse_quality((self.store.get_setting("quality") or {}).get(target), target)

    # ---- Quelle
    async def _from_master(self, ch: Channel) -> dict:
        """Ohne ffprobe: Auflösung der besten Stufe aus dem Master-Playlist (falls es einer ist)."""
        try:
            r = await self.client.get(ch.url, headers=upstream_headers(ch), timeout=8)
            text = r.text[:200_000] if r.status_code == 200 else ""
        except httpx.HTTPError:
            return {}
        v = upscale.best_variant(text) if upscale.is_master(text) else None
        if not v or not v.height:
            return {}
        return {"height": v.height, "width": v.width, "fps": v.fps, "vindex": v.index, "dar": v.width / v.height if v.width else None}

    async def source_info(self, ch: Channel, need_dar: bool = False) -> dict:
        hit = self.sources.get(ch.id)
        if hit and hit[1] == ch.url and time.monotonic() - hit[0] < SOURCE_TTL and (not need_dar or hit[2].get("dar")):
            return hit[2]
        if self.source_probe:
            info = await asyncio.to_thread(self.source_probe, ch)
        else:  # erst der Master-Playlist (schnell), ffprobe nur wenn der nichts hergibt (Einzel-Playlist, DASH, ungewöhnlich)
            info = {} if ch.is_dash else await self._from_master(ch)
            if (not info.get("height") or (need_dar and not info.get("dar"))) and self.ffprobe:
                info = await asyncio.to_thread(probe_best, self.ffprobe, ch)
        if not info.get("height"):                       # zuletzt: Ergebnis eines früheren Stream-Tests
            h = (self.store.info_for(ch.id) or {}).get("h")
            info = {"height": h} if h else {}
        self.sources[ch.id] = (time.monotonic(), ch.url, info)
        return info

    # ---- Plan
    def _model_allowed(self, ch: Channel, target: str, tier: str) -> bool:
        # Modell nur für Browser und TV-Box (Plex wartet höchstens 25 s auf das erste Byte) und nicht für Sender,
        # bei denen die Pipeline gerade scheiterte
        return self.ai_ok and tier == "best" and target != "plex" and not self.recently(self.ai_bad, ch.id)

    def _model_free(self, ch: Channel, target: str, height: int, full: bool) -> bool:
        """Höchstens MAX_STREAMS gleichzeitig; ein schon laufender Job zählt nicht neu."""
        family = upscale.codec_family(target, height)
        running = self.transcoder.is_alive(f"{ch.id}-ai{height}{family}p" if full else f"{ch.id}-ai{height}{family}")
        return running or self.transcoder.ai_count() < sr.MAX_STREAMS

    async def plan_for(self, ch: Channel, target: str, screen: int | None = None):
        """-> (Plan, Spec oder None, effektive Wiedergabe). Gefragt wird die Quelle nur, wenn skaliert oder die Pipeline
        genutzt werden soll."""
        pb = self.effective(ch.id)
        must = pb["mode"] == "transcode" and pb.get("forced") != "pipeline"   # "immer" erzwingt es nur für Sender in der Pipeline
        q = self.quality_for(target)
        height = upscale.screen_height(screen) if q.height == upscale.AUTO else int(q.height)
        full = self.in_pipeline(ch.id)
        if q.tier == "off" or not height:
            p, spec, info = upscale.plan(None, height, q.tier, must_encode=must), None, {}
        else:
            ai_ok = self._model_allowed(ch, target, q.tier)
            info = await self.source_info(ch, need_dar=ai_ok or full)
            h = info.get("height")
            src_w = upscale.square_size(h, info.get("dar"))[0] if h else None
            if ai_ok and h and h < height:
                ai_ok = self._model_free(ch, target, height, full)
            p = upscale.plan(h, height, q.tier, fps=info.get("fps"), must_encode=must, ai_ok=ai_ok, src_w=src_w)
            spec = upscale.make_spec(p, target, info.get("vindex"), h, dar=info.get("dar"), fps=info.get("fps"), pipe=full)
        if full:
            if not info:        # kurz nachsehen (gecacht): die Pipeline braucht Größe und Bildrate, bevor sie startet
                try:
                    info = await asyncio.wait_for(self.source_info(ch, need_dar=True), 4)
                except (asyncio.TimeoutError, Exception):   # (Python 3.10: die Zeitüberschreitung ist keine `Exception`-Unterart von TimeoutError)
                    info = {}
            if spec is None:
                p, spec = upscale.make_pipe_plan(p, target, info.get("vindex"), info.get("height"),
                                                 dar=info.get("dar"), fps=info.get("fps"))
        log.debug("Plan %s for %s: %s, spec %s, playback %s", ch.name, target, p, spec, pb)
        return p, spec, pb

    # ---- Logo als rohes Bild
    def frame_for(self, spec) -> Path:
        return self.frames[spec.out_size]

    async def ensure_frame(self, spec) -> bool:
        """Das Logo in der Ausgabegröße der Pipeline bereitlegen. False, wenn es nicht geht (dann ohne Pipeline)."""
        if spec.out_size in self.frames:
            return True
        path = Path("slate-test") if self.slate_bytes else await asyncio.to_thread(
            slate.frame_file, self.settings.ffmpeg, self.settings.data_dir / "slate", *spec.out_size)
        if path is None:
            return False
        self.frames[spec.out_size] = path
        return True
