"""Wiring: builds all the app's services and hands them to the routers as a bundle."""
from __future__ import annotations

import asyncio
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx
from fastapi import HTTPException, Request

from app import access, logsetup, netutil, pipe, plex, sr, stats
from app import autostart as autostart_mod
from app.activity import Activity
from app.cast import CastController, is_xiaomi_box
from app.channels import ChannelBook
from app.dvr import DvrScheduler
from app.epg import COUNTRIES, DEFAULT_COUNTRIES, EpgService
from app.epgdb import EpgDb
from app.episodelookup import EpisodeLookup
from app.fallbacks import FallbackPool
from app.metadata import MetadataService
from app.planning import Planner
from app.playlist import Channel, Playlist
from app.relays import RelayHub
from app.series import SeriesPlanner, media_duration
from app.store import Store
from app.streaminfo import make_probe
from app.streamtest import BatchTest
from app.tasks import Background
from app.transcode import TranscodeManager
from config import Settings

LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}   # autostart may only be changed from this PC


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
    dvr: DvrScheduler
    series: object = None                                            # app.series.SeriesPlanner
    metadata: MetadataService | None = None
    fallbacks: FallbackPool | None = None
    on_stream_404: Callable[[str], None] | None = None
    list_test_url: str | None = None                                  # which saved list is currently being tested
    test_lock: asyncio.Lock = field(default_factory=asyncio.Lock)     # individual tests run strictly one after another

    def report_stream_404(self, cid: str) -> None:
        if self.on_stream_404 is not None:
            self.on_stream_404(cid)

    @staticmethod
    def is_this_pc(request: Request) -> bool:
        """Does the request come from this PC itself (also via its own LAN address)?"""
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

    def cast_profile_mode(self) -> str:
        mode = self.store.get_setting("cast_profile") or "auto"
        return mode if mode in ("auto", "standard", "fmp4") else "auto"

    def effective_cast_profile(self) -> str:
        mode = self.cast_profile_mode()
        if mode in ("standard", "fmp4"):
            return mode
        return "fmp4" if is_xiaomi_box("", getattr(self.caster, "manufacturer", ""),
                                       getattr(self.caster, "model", "")) else "standard"

    def selected_countries(self) -> list[str]:
        return [c for c in self.store.get_setting("epg_countries", list(DEFAULT_COUNTRIES)) if c in COUNTRIES]

    def start_epg_refresh(self) -> bool:
        """Guide refresh in a thread. False if one is running already (EpgService.refresh also refuses a second)."""
        if self.epg.running:
            return False
        threading.Thread(target=lambda: self.epg.refresh(self.book.with_kept(), self.selected_countries(), self.epg_prefs()), daemon=True).start()
        return True

    def epg_prefs(self) -> dict:
        return self.store.get_setting("epg_sources") or {}

    def log_config(self) -> dict:
        s = self.settings
        return logsetup.clean(self.store.get_setting("logging"), logsetup.clean({"level": s.log_level, "max_mb": s.log_max_mb, "files": s.log_files}))


def build_core(settings: Settings, *, client=None, playlist=None, store=None, transcoder=None, caster=None, encoders=None, epg=None,
               ts_stream=None, source_probe=None, sr_ready=None, autostart=None, net_provider=None, slate_bytes=None,
               dvr_popen=None, dvr_run=None, dvr_clock=None, episode_lookup=True) -> Core:
    """The keyword arguments substitute services (for tests); without them, the real ones are created."""
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    store = store or Store(settings.data_dir / "store.json")
    if playlist is None:
        playlist = Playlist(store.get_setting("playlist_url") or settings.playlist_url,
                            settings.data_dir / "playlist.m3u", settings.refresh_hours * 3600)
        playlist.load()
    client = client or httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(20, read=60))
    fallbacks = FallbackPool(store, playlist, settings.data_dir / "lists")
    book = ChannelBook(store, playlist, fallbacks=fallbacks)
    moved = book.sync_favorites()      # a favorite whose address changed hands over to the new id
    planner = Planner(settings, store, book, client, encoders, source_probe, sr_ready, slate_bytes)
    sr_cfg = planner.sr_cfg

    def start_job(ch, enc, spec, d, log, fmt="mpegts"):
        """Pipeline for the transcoder: with mixer and logo ("always") or just the model ("high quality")."""
        if spec.pipe:
            return pipe.launch(sr_cfg, settings.ffmpeg, ch, enc, spec, d, log, planner.frame_for(spec),
                               hls_time=transcoder.hls_time, fmt=fmt)
        return sr.launch(sr_cfg, settings.ffmpeg, ch, enc, spec, d, log)

    transcoder = transcoder or TranscodeManager(settings.ffmpeg, settings.data_dir / "tx", settings.idle_seconds,
                                                ai_launch=start_job, hls_time=2)
    planner.transcoder = transcoder
    background = Background()
    relays = RelayHub(planner, transcoder, client, background, slate_bytes)

    def release(cid: str) -> None:
        relays.close_channel(cid)
        transcoder.stop_channel(cid)

    if ts_stream is None:                                            # Plex tuner: source as MPEG-TS
        def encoder() -> str:
            return planner.effective("")["encoder"] or "nvenc"

        plain_ts = plex.ffmpeg_ts_stream(settings.ffmpeg, encoder)   # (re-encoded on upscaling)
        pipe_ts = pipe.ts_stream(settings.ffmpeg, encoder, sr_cfg, planner.frame_for, settings.data_dir)

        def ts_stream(ch, spec=None):
            return pipe_ts(ch, spec) if spec is not None and spec.pipe else plain_ts(ch, spec)

    saved_box = store.get_setting("cast") or {}                      # the box chosen in settings takes priority over the default
    probe = make_probe(settings.ffmpeg)                              # ffprobe on the sample: codecs, resolution (ffprobe missing: None)
    meter = stats.Meter(None, lambda num: getattr(book.by_number(num), "id", None))
    dvr = DvrScheduler(store, client, settings, popen=dvr_popen or subprocess.Popen,
                       run=dvr_run or subprocess.run, clock=dvr_clock or time.time)
    epg = epg or EpgService(EpgDb(settings.data_dir / "epg.sqlite"), settings.data_dir / "epg", plugin_dir=settings.data_dir / "plugins")
    lookup = EpisodeLookup(epg.db._con, epg.db._lock) if episode_lookup else None
    series = SeriesPlanner(store, epg.db, dvr, probe_duration=media_duration(settings.ffmpeg), lookup=lookup,
                           book=book, clock=dvr_clock or time.time)
    metadata = MetadataService(store, settings.data_dir / "posters")
    core = Core(settings=settings, store=store, playlist=playlist, client=client, book=book, planner=planner, transcoder=transcoder, relays=relays,
                activity=Activity(release),
                caster=caster or CastController(saved_box.get("host", settings.cast_host), saved_box.get("name", settings.cast_name)),
                epg=epg, series=series, metadata=metadata, fallbacks=fallbacks,
                ts_stream=ts_stream, autostart=autostart or autostart_mod, net_provider=net_provider or access.networks, probe=probe,
                batch=BatchTest(client, store.set_checks, probe=probe), meter=meter, numbers=stats.Stats(meter), background=background,
                dev_id=plex.device_id(str(settings.data_dir.resolve())), dvr=dvr)
    if moved:
        core.start_epg_refresh()            # the guide is keyed to the channel id
    relays.on_404 = core.report_stream_404
    return core
