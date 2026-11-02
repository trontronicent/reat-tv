"""Führt ein Python-Plugin für Programmdaten in einem eigenen Prozess aus.

Eigenständiges Skript (nur Standardbibliothek): Es liest die Aufgabe als JSON von stdin, ruft `fetch(ctx)` des Plugins auf
und schreibt jede Sendung als JSON-Zeile in die Datei `out`. Für einen Sender ruft es stattdessen `stream_url(ctx)` auf. Hängt oder stürzt ein Plugin ab, trifft das nur diesen Prozess.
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
    """Sekunden seit 1970 aus einer Zahl, einem ISO-Text oder einem datetime (ohne Zeitzone: Ortszeit dieses PCs)."""
    if isinstance(value, datetime):
        return int(value.timestamp())
    if isinstance(value, str):
        return int(datetime.fromisoformat(value.strip()).timestamp())
    if isinstance(value, (int, float)):
        return int(value)
    raise ValueError(f"Not a time: {value!r}")


class Context:
    """Das, was ein Plugin bekommt: die Sender ohne Daten, das Zeitfenster und einfache Hilfen."""

    def __init__(self, job: dict):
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
    sys.stdout = sys.stderr                                     # ein print() im Plugin stört so nichts
    spec = importlib.util.spec_from_file_location(f"reat_plugin_{plugin.stem}", plugin)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    ctx = Context(job)
    with open(out, "w", encoding="utf-8") as f:
        if ctx.channel is not None:
            f.write(json.dumps(module.stream_url(ctx)) + "\n")
        elif hasattr(module, "fetch"):                          # (ein Plugin kann auch nur Adressen erneuern)
            for row in module.fetch(ctx) or ():
                f.write(json.dumps(row) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
