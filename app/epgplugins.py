"""Custom sources for programme data: JSON and Python plugins in the `data/plugins` folder.

A JSON plugin just names an XMLTV address. A Python plugin runs in its own process (`epgrunner.py`), and is never
imported here: a plugin only runs once it's enabled.
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import psutil

from app.playlist import Channel, is_web
from app.xmltv import Programme

RUNNER = Path(__file__).with_name("epgrunner.py")
TIMEOUT = 120.0                   # how long a Python plugin may run
LINK_TIMEOUT = 30.0               # less when renewing an address
MAX_OUTPUT = 80 * 1024 * 1024     # this many bytes of programmes we accept
MATCHES = ("auto", "tvg-id", "name")
NAME_RE = re.compile(r"""^NAME\s*=\s*["'](.+?)["']\s*(?:#.*)?$""", re.M)
FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
LOG_MARK = "@@reat-log@@"         # as in epgrunner.py
LOG_LEVELS = {"debug": logging.DEBUG, "info": logging.INFO, "warning": logging.WARNING, "error": logging.ERROR}
MAX_LOG_LINES = 500               # this many lines of a run go into the log
plog = logging.getLogger("plugin")


@dataclass(frozen=True)
class Plugin:
    id: str
    name: str
    kind: str                     # "json" or "python"
    path: Path
    url: str = ""
    match: str = "auto"
    error: str = ""               # what's wrong with the file (it then stays off)
    links: bool = False           # has `stream_url`, so can renew addresses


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
    """All plugins in the folder, by filename. Files starting with _ don't count (helper files, templates)."""
    if folder is None or not folder.is_dir():
        return []
    readers = {".json": _read_json, ".py": _read_python}
    return [readers[p.suffix.lower()](p, f"plugin:{p.stem}") for p in sorted(folder.iterdir())
            if p.is_file() and p.suffix.lower() in readers and not p.name.startswith("_")]


def _row(c: Channel) -> dict:
    return {"id": c.id, "name": c.name, "tvg_id": c.tvg_id, "url": c.url, "country": c.country, "group": c.group, "origin": c.origin}


def _problem(stderr: str) -> str:
    lines = [line.strip() for line in stderr.splitlines() if line.strip() and not line.startswith(LOG_MARK)]
    return lines[-1][:200] if lines else "Plugin failed"


def relay_log(plugin: Plugin, stderr: str) -> None:
    """The entries from `ctx.log` into the log: `[plugin-name] text` at the level the plugin chose.
    Anything else on stderr (print, traceback) gets added as debug."""
    name = plugin.path.stem
    for line in stderr.splitlines()[-MAX_LOG_LINES:]:
        if line.startswith(LOG_MARK):
            _, _, rest = line.partition(" ")
            level, _, text = rest.partition(" ")
            plog.log(LOG_LEVELS.get(level, logging.INFO), "[%s] %s", name, text[:2000])
        elif line.strip():
            plog.debug("[%s] %s", name, line.strip()[:2000])


def _kill_tree(proc: subprocess.Popen) -> None:
    """With children: the venv's Python starts the actual Python as a child process."""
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
    """The programmes of a plugin."""
    return _execute(plugin, {"channels": [_row(c) for c in channels], "start": lo, "stop": hi}, work_dir, timeout, max_output)


def resolve(plugin: Plugin, channel: Channel, work_dir: Path, timeout: float = LINK_TIMEOUT) -> tuple[str, int | None]:
    """The current address of a channel and when it expires (if the plugin knows)."""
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
    """Run the plugin and read its lines. Raises RuntimeError if it fails, hangs, or delivers too much."""
    work_dir.mkdir(parents=True, exist_ok=True)
    # Unique per call: link renewal and the guide fetch can run the same plugin at the same time.
    token = uuid.uuid4().hex[:8]
    out, err, job = (work_dir / f"{plugin.path.stem}.{token}.{name}" for name in ("jsonl", "err", "job"))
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
        stderr_text = err.read_text(encoding="utf-8", errors="replace")
        relay_log(plugin, stderr_text)
        if failure:
            raise RuntimeError(failure)
        if proc.returncode != 0:
            raise RuntimeError(_problem(stderr_text))
        if not out.exists():
            return []
        with open(out, encoding="utf-8") as f:
            return [json.loads(line) for line in f]
    finally:
        for path in (out, err, job):
            path.unlink(missing_ok=True)


def _num(v) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 100000 else None


def programmes(rows: list[dict], lo: int, hi: int) -> list[Programme]:
    """The programmes within the window; `channel` is still the plugin's own value (matching happens afterward)."""
    out = []
    for r in rows:
        start, stop = r["start"], r["stop"]
        if r["title"] and start < hi and (stop is None or stop > lo):
            out.append(Programme(r["channel"], start, stop, r["title"], r["desc"], r["category"],
                                 sub_title=str(r.get("sub_title") or ""), season=_num(r.get("season")),
                                 episode=_num(r.get("episode"))))
    return out
