"""Eigene Quellen für Programmdaten: JSON- und Python-Plugins im Ordner `data/plugins`.

Ein JSON-Plugin nennt nur eine XMLTV-Adresse. Ein Python-Plugin läuft in einem eigenen Prozess (`epgrunner.py`), dabei wird
es hier nie importiert: Ein Plugin läuft erst, wenn es eingeschaltet ist.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import psutil

from app.playlist import Channel, is_web
from app.xmltv import Programme

RUNNER = Path(__file__).with_name("epgrunner.py")
TIMEOUT = 120.0                   # so lange darf ein Python-Plugin laufen
LINK_TIMEOUT = 30.0               # beim Erneuern einer Adresse weniger
MAX_OUTPUT = 80 * 1024 * 1024     # so viele Bytes Sendungen nehmen wir an
MATCHES = ("auto", "tvg-id", "name")
NAME_RE = re.compile(r"""^NAME\s*=\s*["'](.+?)["']\s*(?:#.*)?$""", re.M)
FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@dataclass(frozen=True)
class Plugin:
    id: str
    name: str
    kind: str                     # "json" oder "python"
    path: Path
    url: str = ""
    match: str = "auto"
    error: str = ""               # was an der Datei nicht stimmt (sie bleibt dann aus)
    links: bool = False           # hat `stream_url`, kann also Adressen erneuern


def _read_json(path: Path, pid: str) -> Plugin:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        url, match = data["url"], data.get("match", "auto")
        if not isinstance(url, str) or not is_web(url):
            raise ValueError("url must be an http(s) address")
        if match not in MATCHES:
            raise ValueError(f"match must be one of {', '.join(MATCHES)}")
        return Plugin(pid, str(data.get("name") or path.stem), "json", path, url=url, match=match)
    except (OSError, ValueError, KeyError, TypeError) as e:
        return Plugin(pid, path.stem, "json", path, error=f"{type(e).__name__}: {e}"[:200])


def _read_python(path: Path, pid: str) -> Plugin:
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as e:
        return Plugin(pid, path.stem, "python", path, error=type(e).__name__)
    found = NAME_RE.search(text)
    return Plugin(pid, found.group(1) if found else path.stem, "python", path, links="def stream_url" in text)


def discover(folder: Path | None) -> list[Plugin]:
    """Alle Plugins im Ordner, nach Dateiname. Dateien mit _ am Anfang zählen nicht (Hilfsdateien, Vorlagen)."""
    if folder is None or not folder.is_dir():
        return []
    readers = {".json": _read_json, ".py": _read_python}
    return [readers[p.suffix.lower()](p, f"plugin:{p.stem}") for p in sorted(folder.iterdir())
            if p.is_file() and p.suffix.lower() in readers and not p.name.startswith("_")]


def _row(c: Channel) -> dict:
    return {"id": c.id, "name": c.name, "tvg_id": c.tvg_id, "url": c.url, "country": c.country, "group": c.group, "origin": c.origin}


def _problem(stderr: str) -> str:
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    return lines[-1][:200] if lines else "Plugin failed"


def _kill_tree(proc: subprocess.Popen) -> None:
    """Mit Kindern: Das Python der venv startet das eigentliche Python als Kindprozess."""
    try:
        family = [*psutil.Process(proc.pid).children(recursive=True)]
    except psutil.Error:
        family = []
    proc.kill()
    for child in family:
        try:
            child.kill()
        except psutil.Error:
            pass
    proc.wait()
    psutil.wait_procs(family, timeout=5)


def run(plugin: Plugin, channels: list[Channel], lo: int, hi: int, work_dir: Path,
        timeout: float = TIMEOUT, max_output: int = MAX_OUTPUT) -> list[dict]:
    """Die Sendungen eines Plugins."""
    return _execute(plugin, {"channels": [_row(c) for c in channels], "start": lo, "stop": hi}, work_dir, timeout, max_output)


def resolve(plugin: Plugin, channel: Channel, work_dir: Path, timeout: float = LINK_TIMEOUT) -> tuple[str, int | None]:
    """Die aktuelle Adresse eines Senders und wann sie abläuft (falls das Plugin es weiß)."""
    rows = _execute(plugin, {"channel": _row(channel)}, work_dir, timeout, 1024 * 1024)
    answer = rows[0] if rows else None
    if isinstance(answer, str):
        answer = {"url": answer}
    url, ends = (answer.get("url"), answer.get("expires")) if isinstance(answer, dict) else (None, None)
    if not isinstance(url, str) or not is_web(url):
        raise RuntimeError("Plugin gave no http(s) address")
    if ends is not None and (isinstance(ends, bool) or not isinstance(ends, (int, float))):
        raise RuntimeError("expires must be seconds since 1970")
    return url, None if ends is None else int(ends)


def _execute(plugin: Plugin, task: dict, work_dir: Path, timeout: float, max_output: int) -> list:
    """Das Plugin ausführen und seine Zeilen lesen. Wirft RuntimeError, wenn es scheitert, hängt oder zu viel liefert."""
    work_dir.mkdir(parents=True, exist_ok=True)
    out, err, job = (work_dir / f"{plugin.path.stem}.{name}" for name in ("jsonl", "err", "job"))
    job.write_text(json.dumps(task), encoding="utf-8")
    try:
        with open(job, "rb") as stdin, open(err, "wb") as stderr:
            proc = subprocess.Popen([sys.executable, str(RUNNER), str(plugin.path), str(out)], stdin=stdin,
                                    stdout=subprocess.DEVNULL, stderr=stderr, cwd=plugin.path.parent, creationflags=FLAGS)
        ends = time.monotonic() + timeout
        failure = ""
        while proc.poll() is None and not failure:
            time.sleep(0.05)
            if time.monotonic() > ends:
                failure = f"Plugin took longer than {timeout:g} s"
            elif out.exists() and out.stat().st_size > max_output:
                failure = f"Plugin delivered more than {max_output // 2**20} MB"
        if failure:
            _kill_tree(proc)
            raise RuntimeError(failure)
        if proc.returncode != 0:
            raise RuntimeError(_problem(err.read_text(encoding="utf-8", errors="replace")))
        if not out.exists():
            return []
        with open(out, encoding="utf-8") as f:
            return [json.loads(line) for line in f]
    finally:
        for path in (out, err, job):
            path.unlink(missing_ok=True)


def programmes(rows: list[dict], lo: int, hi: int) -> list[Programme]:
    """Die Sendungen im Fenster; `channel` ist noch die Angabe des Plugins (die Zuordnung kommt danach)."""
    out = []
    for r in rows:
        start, stop = r["start"], r["stop"]
        if r["title"] and start < hi and (stop is None or stop > lo):
            out.append(Programme(r["channel"], start, stop, r["title"], r["desc"], r["category"]))
    return out
