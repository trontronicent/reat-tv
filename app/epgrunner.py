"""Runs a Python program-data plugin in its own process.

Standalone script (standard library only): it reads the job as JSON from stdin, calls the plugin's `fetch(ctx)`,
and writes each program as a JSON line to the `out` file. For a single channel it calls `stream_url(ctx)` instead.
If a plugin hangs or crashes, only this process is affected.
"""
from __future__ import annotations

import importlib.util
import json
import sys
import urllib.request
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace


def timestamp(value) -> int:
    """Seconds since 1970 from a number, an ISO string, or a datetime (without timezone: local time of this PC)."""
    if isinstance(value, datetime):
        return int(value.timestamp())
    if isinstance(value, str):
        return int(datetime.fromisoformat(value.strip()).timestamp())
    if isinstance(value, (int, float)):
        return int(value)
    raise ValueError(f"Not a time: {value!r}")


LOG_MARK = "@@reat-log@@"          # lines with this marker on stderr are log entries (epgplugins reads them)


class PluginLog:
    """`ctx.log.info("...")` and friends: ends up in Reat TV's log as [plugin name] with the level."""

    def _write(self, level: str, message, args) -> None:
        text = str(message) % args if args else str(message)
        sys.stderr.write(f"{LOG_MARK} {level} {' '.join(text.split())}\n")
        sys.stderr.flush()

    def debug(self, message, *args) -> None: self._write("debug", message, args)
    def info(self, message, *args) -> None: self._write("info", message, args)
    def warning(self, message, *args) -> None: self._write("warning", message, args)
    def error(self, message, *args) -> None: self._write("error", message, args)


class Context:
    """What a plugin gets: the channels without data, the time window, and simple helpers."""

    def __init__(self, job: dict):
        self.log = PluginLog()
        self.channels = [SimpleNamespace(**ch) for ch in job.get("channels", [])]
        self.start, self.stop = job.get("start"), job.get("stop")
        self.channel = SimpleNamespace(**job["channel"]) if "channel" in job else None

    def get_text(self, url: str, headers: dict | None = None, timeout: float = 30) -> str:
        request = urllib.request.Request(url, headers={"User-Agent": "ReatTV", **(headers or {})})
        with urllib.request.urlopen(request, timeout=timeout) as r:
            return r.read().decode(r.headers.get_content_charset() or "utf-8", errors="replace")

    def get_json(self, url: str, headers: dict | None = None, timeout: float = 30):
        return json.loads(self.get_text(url, headers, timeout))

    def programme(self, channel: str, title: str, start, stop=None, desc: str = "", category: str = "") -> dict:
        return {"channel": str(channel), "title": str(title), "start": timestamp(start),
                "stop": None if stop is None else timestamp(stop), "desc": str(desc or ""), "category": str(category or "")}


def main() -> int:
    plugin, out = Path(sys.argv[1]), Path(sys.argv[2])
    job = json.load(sys.stdin)
    sys.stdout = sys.stderr                                     # this way a print() in the plugin can't interfere
    spec = importlib.util.spec_from_file_location(f"reat_plugin_{plugin.stem}", plugin)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    ctx = Context(job)
    with open(out, "w", encoding="utf-8") as f:
        if ctx.channel is not None:
            f.write(json.dumps(module.stream_url(ctx)) + "\n")
        elif hasattr(module, "fetch"):                          # (a plugin can also just renew URLs)
            for row in module.fetch(ctx) or ():
                f.write(json.dumps(row) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
