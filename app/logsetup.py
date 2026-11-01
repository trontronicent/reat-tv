"""Protokolle in `data/logs/`, rollend (Größe und Anzahl einstellbar, im laufenden Betrieb):

    reat-tv.log   alles ab der gewählten Stufe     errors.log   nur Warnungen und Fehler, auch im Modus "Debug" gut lesbar
    gateway.log   der Vorposten (eigener Prozess, eigene Datei: Windows kann nicht rollen, was ein anderer offen hält)

Stufen: "error" (nur Warnungen und Fehler), "info" (Standard), "debug" (zusätzlich jede Anfrage, Planung und ffmpeg-Befehle).
Nur Standardbibliothek: Der Vorposten nutzt das auch.
"""
from __future__ import annotations

import functools
import logging
import re
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

LEVELS = {"error": logging.WARNING, "info": logging.INFO, "debug": logging.DEBUG}
DEFAULTS = {"level": "info", "max_mb": 5, "files": 3}
LIMITS = {"max_mb": (1, 100), "files": (1, 20)}
FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
FILES = {"app": "reat-tv.log", "errors": "errors.log", "gateway": "gateway.log"}
QUIET = ("httpx", "httpcore", "pychromecast", "zeroconf", "casttube", "asyncio", "multipart", "PIL")  # auch bei Debug still
POLLS = ("/api/activity", "/api/cast/status", "/api/viewing", "/api/epg/status", "/api/epg/now")     # laufen im Sekundentakt
URL_QUERY = re.compile(r"(https?://[^\s?\"']+)\?[^\s\"']*")

log = logging.getLogger("http")


def mask(text: str) -> str:
    """Abfrageteil von Adressen ausblenden: Dort stehen bei manchen Quellen Zugangsschlüssel."""
    return URL_QUERY.sub(r"\1?...", text)


@functools.lru_cache(maxsize=1)
def _server_messages() -> list[tuple[re.Pattern, str]]:
    """Muster und englische Fassung der Servermeldungen, aus den Dateien der Oberfläche."""
    static = Path(__file__).resolve().parent / "static"
    try:
        words = dict(re.findall(r"^\s*'(srv\.\w+)':\s*'((?:[^'\\]|\\.)*)'", (static / "i18n.en.js").read_text("utf-8"), re.M))
        rows = re.findall(r"^\s*\[/(.+)/, '(srv\.\w+)'\],?\s*$", (static / "i18n.js").read_text("utf-8"), re.M)
        return [(re.compile(rx), words[key]) for rx, key in rows if key in words]
    except (OSError, re.error):
        return []


def english(msg: str) -> str:
    """Englische Fassung einer Servermeldung für die Protokolle (die immer englisch sind, egal welche Sprache die Oberfläche
    hat). Die Übersetzungen stehen schon für die Oberfläche in i18n.js und i18n.en.js; Unbekanntes bleibt, wie es ist."""
    for rx, template in _server_messages():
        m = rx.match(msg)
        if m:
            text = template
            for i, value in enumerate(m.groups()):
                text = text.replace(f"{{{i}}}", value or "")
            return text.replace("\\'", "'")
    return msg


def clean(raw: dict | None, base: dict | None = None) -> dict:
    """Gültige Einstellungen: was fehlt oder falsch ist, kommt aus `base` oder den Vorgaben."""
    out = {**DEFAULTS, **(base or {})}
    raw = raw or {}
    if raw.get("level") in LEVELS:
        out["level"] = raw["level"]
    for key, (low, high) in LIMITS.items():
        try:
            out[key] = max(low, min(high, int(raw.get(key, out[key]))))
        except (TypeError, ValueError):
            pass
    return out


def _handler(path: Path, level: int, cfg: dict) -> RotatingFileHandler:
    h = RotatingFileHandler(path, maxBytes=cfg["max_mb"] * 1_000_000, backupCount=cfg["files"], encoding="utf-8", delay=True)
    h.setLevel(level)
    h.setFormatter(logging.Formatter(FORMAT))
    h.set_name("reat-tv")
    return h


def shutdown() -> None:
    """Unsere Dateien schließen (die Handler anderer bleiben)."""
    root = logging.getLogger()
    for h in [x for x in root.handlers if x.get_name() == "reat-tv"]:
        root.removeHandler(h)
        h.close()


def configure(folder: Path, cfg: dict, main: str = "app", errors: bool = True) -> None:
    """Setzt die Protokolle (neu). Mehrfach aufrufbar, die Einstellungen greifen sofort."""
    folder.mkdir(parents=True, exist_ok=True)
    shutdown()
    level = LEVELS[cfg["level"]]
    root = logging.getLogger()
    root.setLevel(level)
    root.addHandler(_handler(folder / FILES[main], level, cfg))
    if errors:
        root.addHandler(_handler(folder / FILES["errors"], logging.WARNING, cfg))
    for name in QUIET:
        logging.getLogger(name).setLevel(logging.WARNING)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):      # uvicorn hat eigene Ausgaben: auch in die Dateien
        logging.getLogger(name).propagate = True
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)    # Anfragen protokolliert RequestLog


def tail(path: Path, lines: int = 200, block: int = 256_000) -> str:
    """Die letzten Zeilen einer Datei, ohne sie ganz zu lesen."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - block))
            data = f.read()
    except OSError:
        return ""
    return "\n".join(data.decode("utf-8", "replace").splitlines()[-lines:])


class RequestLog:
    """Reines ASGI: Abstürze mit Traceback und Status ab 500 als Fehler, bei "debug" jede Anfrage mit Dauer."""

    def __init__(self, app, clock=time.monotonic):
        self.app, self.clock = app, clock

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started, status = self.clock(), [0]

        async def spy(message):
            if message["type"] == "http.response.start":
                status[0] = message["status"]
            await send(message)

        what = f'{scope.get("method")} {scope.get("path")} from {(scope.get("client") or ("?",))[0]}'
        try:
            await self.app(scope, receive, spy)
        except Exception:
            log.exception("Crash in %s", what)
            raise
        ms = (self.clock() - started) * 1000
        if status[0] >= 500:
            log.warning("%s: status %s after %.0f ms", what, status[0], ms)
        elif log.isEnabledFor(logging.DEBUG) and scope.get("path") not in POLLS:
            log.debug("%s: status %s after %.0f ms", what, status[0], ms)


def uncaught(tp, value, tb) -> None:
    logging.getLogger("crash").critical("Unhandled error", exc_info=(tp, value, tb))
    sys.__excepthook__(tp, value, tb)
