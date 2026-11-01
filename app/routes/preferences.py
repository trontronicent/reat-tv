"""Einstellungen: Übergangsbild, Wiedergabe, Bildqualität, Autostart, Netzwerke, Protokolle."""
from __future__ import annotations

import dataclasses
import logging

from fastapi import APIRouter, Depends, HTTPException, Request

from app import access, logos, logsetup, upscale
from app import autostart as autostart_mod
from app.core import Core
from app.planning import SLATE_MODES
from app.schemas import AutostartBody, LoggingBody, ModeBody, NetworkBody, PlaybackBody, QualityBody

log = logging.getLogger("reat-tv")
MODES = {"passthrough", "transcode", "auto"}


def build(c: Core) -> APIRouter:
    router = APIRouter()
    store, planner, settings = c.store, c.planner, c.settings
    this_pc = Depends(c.require_this_pc)
    logs = settings.data_dir / "logs"

    # ---- Protokolle
    @router.get("/api/logging")
    def get_logging(request: Request):
        files = sorted(({"name": p.name, "size": p.stat().st_size} for p in logs.glob("*.log*")), key=lambda f: f["name"]) if logs.exists() else []
        return {**c.log_config(), "this_pc": c.is_this_pc(request), "folder": str(logs.resolve()), "stored": files,
                "limits": logsetup.LIMITS, "levels": list(logsetup.LEVELS)}

    @router.post("/api/logging", dependencies=[this_pc])
    def set_logging(body: LoggingBody, request: Request):
        if body.level not in logsetup.LEVELS:
            raise HTTPException(400, "Ungültiger Modus")
        cfg = logsetup.clean(body.model_dump())
        store.set_setting("logging", cfg)
        logsetup.configure(logs, cfg)
        log.info("Logging: level %s, %s MB, %s old files", cfg["level"], cfg["max_mb"], cfg["files"])
        return get_logging(request)

    @router.get("/api/logging/tail", dependencies=[this_pc])            # Protokolle nennen Sender und Adressen
    def logging_tail(file: str = "errors", lines: int = 200):
        if file not in logsetup.FILES:
            raise HTTPException(404, "Datei nicht gefunden")
        return {"text": logsetup.tail(logs / logsetup.FILES[file], max(1, min(2000, lines)))}

    # ---- Übergangsbild
    @router.get("/api/slate")
    def get_slate_mode():
        return {"mode": planner.slate_mode(), "modes": list(SLATE_MODES), "available": logos.available()}

    @router.post("/api/slate")
    def set_slate_mode(body: ModeBody):
        if body.mode not in SLATE_MODES:
            raise HTTPException(400, "Ungültiger Modus")
        store.set_setting("slate", body.mode)
        return get_slate_mode()

    # ---- Wiedergabe
    @router.get("/api/playback/{cid}")
    def get_playback(cid: str):
        return planner.effective(cid)

    @router.post("/api/playback")
    def set_playback(body: PlaybackBody):
        if body.mode is not None and body.mode not in MODES:
            raise HTTPException(400, "Ungültiger Modus")
        if body.encoder is not None and body.encoder not in [e["id"] for e in planner.encoders()]:
            raise HTTPException(400, f"Encoder '{body.encoder}' ist auf diesem PC nicht verfügbar")
        if body.id is None or body.as_default:
            store.set_defaults(mode=body.mode, encoder=body.encoder)
        else:
            c.channel_or_404(body.id)
            store.set_channel_playback(body.id, mode=body.mode, encoder=body.encoder)
        return {"ok": True}

    # ---- Bildqualität
    @router.get("/api/quality")
    def get_quality():
        return {"targets": {t: dataclasses.asdict(planner.quality_for(t)) for t in upscale.TARGETS},
                "tiers": list(upscale.TIERS), "heights": list(upscale.HEIGHTS), "ai": planner.ai_ok}

    @router.post("/api/quality")
    def set_quality(body: QualityBody):
        if body.target not in upscale.TARGETS:
            raise HTTPException(400, "Unbekanntes Ziel")
        if body.tier not in upscale.TIERS:
            raise HTTPException(400, "Ungültige Stufe")
        if not (body.height in upscale.HEIGHTS or (body.height == upscale.AUTO and body.target == "browser")):
            raise HTTPException(400, "Ungültige Auflösung")
        if body.tier == "best" and not planner.ai_ok:
            raise HTTPException(400, "Höchste Stufe nicht verfügbar")
        saved = dict(store.get_setting("quality") or {})
        saved[body.target] = {"tier": body.tier, "height": body.height}
        store.set_setting("quality", saved)
        return {"ok": True}

    # ---- Windows-Autostart
    def autostart(call, *args):
        try:
            return call(*args)
        except autostart_mod.AutostartError as e:
            raise HTTPException(502, f"Autostart nicht möglich: {e}") from e

    @router.get("/api/autostart")
    def autostart_status():
        return autostart(c.autostart.status)

    @router.post("/api/autostart", dependencies=[this_pc])
    def autostart_set(body: AutostartBody):
        return autostart(c.autostart.set_enabled, body.enabled)

    # ---- Netzwerke
    def networks_view(request: Request) -> dict:
        nets, rules = c.net_provider(), store.get_setting("networks") or {}
        server = request.scope.get("server")
        here = access.find(nets, server[0]) if server else None
        return {"this_pc": c.is_this_pc(request),
                "networks": [{**n, "allowed": n["locked"] or bool(rules.get(n["id"], True)),
                              "current": bool(here and here["id"] == n["id"])} for n in nets]}

    @router.get("/api/networks")
    def get_networks(request: Request):
        return networks_view(request)

    @router.post("/api/networks", dependencies=[this_pc])
    def set_network(body: NetworkBody, request: Request):
        net = next((n for n in c.net_provider() if n["id"] == body.id), None)
        if net is None:
            raise HTTPException(404, "Unbekanntes Netzwerk")
        if net["locked"]:
            raise HTTPException(400, "Dieser PC lässt sich nicht sperren")
        rules = dict(store.get_setting("networks") or {})
        rules[net["id"]] = body.allowed
        store.set_setting("networks", rules)
        return networks_view(request)

    return router
