"""Logs in `data/logs/`, rotating (size and count configurable, while running):

    reat-tv.log   everything from the chosen level up     errors.log   warnings and errors only, readable even in "debug" mode
    gateway.log   the outpost (its own process, its own file: Windows can't rotate a file another process has open)

Levels: "error" (warnings and errors only), "info" (default), "debug" (also every request, scheduling, and ffmpeg commands).
Standard library only: the outpost uses this too.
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
PLUGIN_FORMAT = "%(asctime)s %(levelname)-7s %(message)s"
PLUGIN_LOGGER = "plugin"                                                                            # entries from ctx.log
FILES = {"app": "reat-tv.log", "errors": "errors.log", "gateway": "gateway.log"}
QUIET = ("httpx", "httpcore", "pychromecast", "zeroconf", "casttube", "asyncio", "multipart", "PIL")  # quiet even at debug level
POLLS = ("/api/activity", "/api/cast/status", "/api/viewing", "/api/epg/status", "/api/epg/now")     # polled every second
URL_QUERY = re.compile(r"(https?://[^\s?\"']+)\?[^\s\"']*")

log = logging.getLogger("http")


def mask(text: str) -> str:
    """Hide the query part of addresses: some sources put access keys there."""
    return URL_QUERY.sub(r"\1?...", text)


@functools.lru_cache(maxsize=1)
def _server_messages() -> list[tuple[re.Pattern, str]]:
    """Patterns and English version of server messages, from the UI's files."""
    static = Path(__file__).resolve().parent / "static"
    try:
        words = dict(re.findall(r"^\s*'(srv\.\w+)':\s*'((?:[^'\\]|\\.)*)'", (static / "i18n.en.js").read_text("utf-8"), re.M))
        rows = re.findall(r"^\s*\[/(.+)/, '(srv\.\w+)'\],?\s*$", (static / "i18n.js").read_text("utf-8"), re.M)
        return [(re.compile(rx), words[key]) for rx, key in rows if key in words]
    except (OSError, re.error):
        return []


def english(msg: str) -> str:
    """English version of a server message, for the logs (which are always in English, whatever language the UI
    is in). The translations already exist for the UI in i18n.js and i18n.en.js; unknown messages are left as is."""
    for rx, template in _server_messages():
        m = rx.match(msg)
        if m:
            text = template
            for i, value in enumerate(m.groups()):
                text = text.replace(f"{{{i}}}", value or "")
            return text.replace("\\'", "'")
    return msg


def clean(raw: dict | None, base: dict | None = None) -> dict:
    """Valid settings: whatever is missing or wrong is taken from `base` or the defaults."""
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


class _Formatter(logging.Formatter):
    """Plugin entries already carry their name as `[plugin-name]` in the text: no logger name in front of it."""

    plain = logging.Formatter(PLUGIN_FORMAT)

    def format(self, record: logging.LogRecord) -> str:
        return self.plain.format(record) if record.name == PLUGIN_LOGGER else super().format(record)


def _handler(path: Path, level: int, cfg: dict) -> RotatingFileHandler:
    h = RotatingFileHandler(path, maxBytes=cfg["max_mb"] * 1_000_000, backupCount=cfg["files"], encoding="utf-8", delay=True)
    h.setLevel(level)
    h.setFormatter(_Formatter(FORMAT))
    h.set_name("reat-tv")
    return h


def shutdown() -> None:
    """Close our own files (other handlers stay)."""
    root = logging.getLogger()
    for h in [x for x in root.handlers if x.get_name() == "reat-tv"]:
        root.removeHandler(h)
        h.close()


def configure(folder: Path, cfg: dict, main: str = "app", errors: bool = True) -> None:
    """(Re)configures the logs. Callable multiple times, settings take effect immediately."""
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
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):      # uvicorn has its own output: into the files too
        logging.getLogger(name).propagate = True
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)    # requests are logged by RequestLog


def tail(path: Path, lines: int = 200, block: int = 256_000) -> str:
    """The last lines of a file, without reading all of it."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - block))
            data = f.read()
    except OSError:
        return ""
    return "\n".join(data.decode("utf-8", "replace").splitlines()[-lines:])


def _log_files(path: Path) -> list[Path]:
    """Current log file followed by its rotated backups (.1, .2, ...), newest first."""
    def backup_num(p: Path) -> int:
        suffix = p.name[len(path.name) + 1:]
        return int(suffix) if suffix.isdigit() else 999

    backups = sorted(path.parent.glob(f"{path.name}.*"), key=backup_num) if path.parent.exists() else []
    return [p for p in (path, *backups) if p.is_file()]


def tail_filtered(path: Path, tokens: tuple[str, ...], lines: int = 200) -> str:
    """The last `lines` matching entries across `path` and its rotated backups."""
    hits: list[str] = []
    for file in _log_files(path):
        try:
            text = file.read_text("utf-8", "replace")
        except OSError:
            continue
        for line in reversed(text.splitlines()):
            if any(tok in line for tok in tokens):
                hits.append(line)
                if len(hits) >= lines:
                    hits.reverse()
                    return "\n".join(hits)
    hits.reverse()
    return "\n".join(hits)


class RequestLog:
    """Plain ASGI: crashes with traceback and status 500+ logged as errors, and at "debug" level every request with its duration."""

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
