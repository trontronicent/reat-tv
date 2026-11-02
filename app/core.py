"""Verdrahtung: baut alle Dienste der App und reicht sie gesammelt an die Router."""
from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass, field

import httpx
from fastapi import HTTPException, Request

from app import access, logsetup, netutil, pipe, plex, sr, stats
from app import autostart as autostart_mod
from app.activity import Activity
from app.cast import CastController
from app.channels import ChannelBook
from app.epg import COUNTRIES, DEFAULT_COUNTRIES, EpgService
from app.epgdb import EpgDb
from app.planning import Planner
from app.playlist import Channel, Playlist
from app.relays import RelayHub
from app.store import Store
from app.streaminfo import make_probe
from app.streamtest import BatchTest
from app.tasks import Background
from app.transcode import TranscodeManager
from config import Settings

LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}   # nur von diesem PC darf man den Autostart ändern


@dataclass
class Core:
    settings: Settings
    store: Store
    playlist: Playlist
    client: httpx.AsyncClient
    book: ChannelBook
    planner: Planner
    transcoder: TranscodeManager
    relays: RelayHub
    activity: Activity
    caster: CastController
    epg: EpgService
    ts_stream: object
    autostart: object
    net_provider: object
    probe: object
    batch: BatchTest
    meter: stats.Meter
    numbers: stats.Stats
    background: Background
    dev_id: str
    list_test_url: str | None = None                                  # welche gespeicherte Liste gerade getestet wird
    test_lock: asyncio.Lock = field(default_factory=asyncio.Lock)     # Einzeltests laufen strikt nacheinander

    @staticmethod
    def is_this_pc(request: Request) -> bool:
        """Kommt die Anfrage von diesem PC selbst (auch über seine eigene LAN-Adresse)?"""
        host = request.client.host if request.client else ""
        return host in LOCAL_HOSTS or host in {a["ip"] for a in netutil.local_addrs()}

    def require_this_pc(self, request: Request) -> None:
        if not self.is_this_pc(request):
            raise HTTPException(403, "Nur an diesem PC möglich")

    def channel_or_404(self, cid: str) -> Channel:
        ch = self.book.lookup(cid)
        if ch is None:
            raise HTTPException(404, "Sender nicht gefunden")
        return ch

    def selected_countries(self) -> list[str]:
        return [c for c in self.store.get_setting("epg_countries", list(DEFAULT_COUNTRIES)) if c in COUNTRIES]

    def start_epg_refresh(self) -> None:
        threading.Thread(target=lambda: self.epg.refresh(self.book.with_kept(), self.selected_countries(), self.epg_prefs()), daemon=True).start()

    def epg_prefs(self) -> dict:
        return self.store.get_setting("epg_sources") or {}

    def log_config(self) -> dict:
        s = self.settings
        return logsetup.clean(self.store.get_setting("logging"), logsetup.clean({"level": s.log_level, "max_mb": s.log_max_mb, "files": s.log_files}))


def build_core(settings: Settings, *, client=None, playlist=None, store=None, transcoder=None, caster=None, encoders=None, epg=None,
               ts_stream=None, source_probe=None, sr_ready=None, autostart=None, net_provider=None, slate_bytes=None) -> Core:
    """Die Schlüsselwörter ersetzen Dienste (für die Tests); ohne sie entstehen die echten."""
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    store = store or Store(settings.data_dir / "store.json")
    if playlist is None:
        playlist = Playlist(store.get_setting("playlist_url") or settings.playlist_url,
                            settings.data_dir / "playlist.m3u", settings.refresh_hours * 3600)
        playlist.load()
    client = client or httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(20, read=60))
    book = ChannelBook(store, playlist)
    book.sync_favorites()
    planner = Planner(settings, store, book, client, encoders, source_probe, sr_ready, slate_bytes)
    sr_cfg = planner.sr_cfg

    def start_job(ch, enc, spec, d, log):
        """Pipeline für den Transcoder: mit Mischpult und Logo ("immer") oder nur mit dem Modell ("Hochwertig")."""
        if spec.pipe:
            return pipe.launch(sr_cfg, settings.ffmpeg, ch, enc, spec, d, log, planner.frame_for(spec))
        return sr.launch(sr_cfg, settings.ffmpeg, ch, enc, spec, d, log)

    transcoder = transcoder or TranscodeManager(settings.ffmpeg, settings.data_dir / "tx", settings.idle_seconds, ai_launch=start_job)
    planner.transcoder = transcoder
    background = Background()
    relays = RelayHub(planner, transcoder, client, background, slate_bytes)

    def release(cid: str) -> None:
        relays.close_channel(cid)
        transcoder.stop_channel(cid)

    if ts_stream is None:                                            # Plex-Tuner: Quelle als MPEG-TS
        def encoder() -> str:
            return planner.effective("")["encoder"] or "nvenc"

        plain_ts = plex.ffmpeg_ts_stream(settings.ffmpeg, encoder)   # (bei Hochskalierung neu kodiert)
        pipe_ts = pipe.ts_stream(settings.ffmpeg, encoder, sr_cfg, planner.frame_for, settings.data_dir)

        def ts_stream(ch, spec=None):
            return pipe_ts(ch, spec) if spec is not None and spec.pipe else plain_ts(ch, spec)

    saved_box = store.get_setting("cast") or {}                      # die in den Einstellungen gewählte Box geht der Vorgabe vor
    probe = make_probe(settings.ffmpeg)                              # ffprobe auf dem Muster: Codecs, Auflösung (fehlt ffprobe: None)
    meter = stats.Meter(None, lambda num: getattr(book.by_number(num), "id", None))
    return Core(settings=settings, store=store, playlist=playlist, client=client, book=book, planner=planner, transcoder=transcoder, relays=relays,
                activity=Activity(release),
                caster=caster or CastController(saved_box.get("host", settings.cast_host), saved_box.get("name", settings.cast_name)),
                epg=epg or EpgService(EpgDb(settings.data_dir / "epg.sqlite"), settings.data_dir / "epg", plugin_dir=settings.data_dir / "plugins"),
                ts_stream=ts_stream, autostart=autostart or autostart_mod, net_provider=net_provider or access.networks, probe=probe,
                batch=BatchTest(client, store.set_checks, probe=probe), meter=meter, numbers=stats.Stats(meter), background=background,
                dev_id=plex.device_id(str(settings.data_dir.resolve())))
