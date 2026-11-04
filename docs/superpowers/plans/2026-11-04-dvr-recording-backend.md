# DVR Recording — Backend Engine Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the backend half of DVR recording — schedule a channel recording (from the guide or
picked manually), record it via the app's own relay URL with a ≥60 s prebuffer, remux to a playable
`.mp4`, and expose it all through a small JSON API. No UI in this plan — see
`docs/superpowers/specs/2026-11-04-dvr-recording-design.md` for the full feature design and the
planned follow-up UI plan.

**Architecture:** A new `app/dvr.py` module holds the pure scheduling logic (`new_recording`,
`next_status`) plus a `DvrScheduler` that owns ffmpeg subprocesses and drives state transitions on a
background tick (reusing the existing `Background.every` loop from `app/tasks.py`). Recordings persist
through new `Store` methods (`app/store.py`), mirroring the existing `favorites`/`fav_meta` pattern. A
new `app/routes/dvr.py` exposes `GET/POST /api/dvr/recordings`, `DELETE /api/dvr/recordings/{id}`, and
`GET /recordings/{id}.mp4` for playback, wired into `app/main.py`/`app/core.py` exactly like the
existing route modules.

**Tech Stack:** Python 3.12, FastAPI/Starlette, `subprocess.Popen`/`subprocess.run` for ffmpeg (same
pattern as `app/transcode.py`), `pytest` with the project's `env` fixture (`tests/conftest.py`).

---

## Reference: data shape

A `Recording` is a plain JSON-serializable `dict` (no dataclass — matches how `Store` already persists
`fav_meta` entries):

```python
{
    "id": "a1b2c3...",          # uuid4 hex
    "channel_id": "0123456789ab",
    "title": "Tagesschau",
    "source": "manual" | "guide",
    "start": 1_800_010_000,     # unix seconds: programme/manual start, WITHOUT padding
    "stop": 1_800_010_900,      # unix seconds: programme/manual stop, WITHOUT padding
    "pad_start_min": 0,
    "pad_end_min": 0,
    "start_ts": 1_800_010_000,  # start - pad_start_min*60: what the scheduler acts on
    "stop_ts": 1_800_010_900,   # stop + pad_end_min*60
    "status": "scheduled" | "warming" | "recording" | "remuxing" | "completed" | "failed",
    "file_path": None,          # set to the .mp4 path once "completed"
    "error": None,              # set once "failed"
    "created_at": 1_800_000_000,
}
```

---

### Task 1: Store persistence for recordings

**Files:**
- Modify: `app/store.py`
- Test: `tests/test_store.py`

- [ ] **Step 1: Write the failing tests**

Add to `tests/test_store.py`:

```python
def test_recordings_persist_and_update(tmp_path):
    p = tmp_path / "s.json"
    s = Store(p)
    assert s.recordings() == []
    rec = {"id": "r1", "channel_id": "zdf", "title": "Tagesschau", "status": "scheduled"}
    s.add_recording(rec)
    assert Store(p).get_recording("r1")["title"] == "Tagesschau"
    s.update_recording("r1", status="recording")
    assert Store(p).get_recording("r1")["status"] == "recording"
    assert [r["id"] for r in Store(p).recordings()] == ["r1"]


def test_recording_remove_and_missing_update_is_noop(tmp_path):
    p = tmp_path / "s.json"
    s = Store(p)
    s.update_recording("nope", status="recording")   # must not raise
    assert s.get_recording("nope") is None
    s.add_recording({"id": "r1", "channel_id": "zdf", "title": "x", "status": "scheduled"})
    s.remove_recording("r1")
    assert Store(p).recordings() == []
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `venv\Scripts\python.exe -m pytest tests/test_store.py -v -k recording`
Expected: FAIL with `AttributeError: 'Store' object has no attribute 'recordings'`

- [ ] **Step 3: Implement the Store methods**

In `app/store.py`, add `"recordings": {}` to the default dict in `__init__`:

```python
        self._d: dict = {"favorites": [], "fav_meta": {}, "names": {}, "settings": {}, "defaults": {},
                         "overrides": {}, "offline": {}, "plex_nums": {}, "recordings": {}}
```

Then add, after `get_playback` at the end of the class:

```python
    # DVR recordings: id -> dict (see docs/superpowers/specs/2026-11-04-dvr-recording-design.md)
    def recordings(self) -> list[dict]:
        return list(self._d["recordings"].values())

    def get_recording(self, rec_id: str) -> dict | None:
        rec = self._d["recordings"].get(rec_id)
        return dict(rec) if rec else None

    def add_recording(self, rec: dict) -> None:
        with self._lock:
            self._d["recordings"][rec["id"]] = rec
            self._save()

    def update_recording(self, rec_id: str, **fields) -> None:
        with self._lock:
            rec = self._d["recordings"].get(rec_id)
            if rec is not None:
                rec.update(fields)
                self._save()

    def remove_recording(self, rec_id: str) -> None:
        with self._lock:
            self._d["recordings"].pop(rec_id, None)
            self._save()
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `venv\Scripts\python.exe -m pytest tests/test_store.py -v -k recording`
Expected: 2 passed

- [ ] **Step 5: Commit**

```bash
git add app/store.py tests/test_store.py
git commit -m "dvr: persist recordings in Store"
```

---

### Task 2: Pure scheduling logic

**Files:**
- Create: `app/dvr.py`
- Test: `tests/test_dvr.py`

- [ ] **Step 1: Write the failing tests**

Create `tests/test_dvr.py`:

```python
from app.dvr import new_recording, next_status, WARMUP_SECONDS


def test_new_recording_applies_padding():
    rec = new_recording("zdf", "Tagesschau", 1000, 1900, channel_name="ZDF", pad_start_min=1,
                        pad_end_min=2, now=500)
    assert rec["start"] == 1000 and rec["stop"] == 1900
    assert rec["start_ts"] == 1000 - 60 and rec["stop_ts"] == 1900 + 120
    assert rec["status"] == "scheduled"
    assert rec["source"] == "manual"
    assert rec["channel_name"] == "ZDF"
    assert rec["created_at"] == 500
    assert rec["id"]  # non-empty


def test_next_status_scheduled_to_warming_at_warmup_window():
    rec = new_recording("zdf", "x", 1000, 1900)
    assert next_status(rec, now=1000 - WARMUP_SECONDS - 1) is None
    assert next_status(rec, now=1000 - WARMUP_SECONDS) == "warming"


def test_next_status_warming_to_recording_at_start():
    rec = new_recording("zdf", "x", 1000, 1900)
    rec["status"] = "warming"
    assert next_status(rec, now=999) is None
    assert next_status(rec, now=1000) == "recording"


def test_next_status_recording_to_remuxing_at_stop_or_on_dead_process():
    rec = new_recording("zdf", "x", 1000, 1900)
    rec["status"] = "recording"
    assert next_status(rec, now=1899, process_alive=True) is None
    assert next_status(rec, now=1900, process_alive=True) == "remuxing"
    assert next_status(rec, now=1500, process_alive=False) == "remuxing"


def test_next_status_terminal_states_never_advance():
    rec = new_recording("zdf", "x", 1000, 1900)
    for status in ("remuxing", "completed", "failed"):
        rec["status"] = status
        assert next_status(rec, now=10**9) is None
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `venv\Scripts\python.exe -m pytest tests/test_dvr.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.dvr'`

- [ ] **Step 3: Implement `app/dvr.py` (pure part only)**

```python
"""DVR: schedule a channel recording (from the guide or picked manually) and run it to completion.

A recording is recorded through the app's own relay URL (the same `/stream/<id>.m3u8` a browser or the
cast box uses) rather than hitting the source directly: that gets the existing prefetch/slate/
discontinuity handling in `app/relay.py` for free, and needs no changes there. See
docs/superpowers/specs/2026-11-04-dvr-recording-design.md for the full design.
"""
from __future__ import annotations

import asyncio
import logging
import subprocess
import time
import uuid
from pathlib import Path

import httpx

log = logging.getLogger("dvr")

WARMUP_SECONDS = 60          # the relay must be past its slate/ramp-up phase at least this long before recording starts
MIN_OUTPUT_BYTES = 100_000   # a remuxed file smaller than this means the source never really delivered anything
STOP_TIMEOUT = 10            # seconds to let ffmpeg end gracefully before killing it
REMUX_TIMEOUT = 120


def new_recording(channel_id: str, title: str, start: int, stop: int, *, channel_name: str = "", source: str = "manual",
                  pad_start_min: int = 0, pad_end_min: int = 0, now: int | None = None) -> dict:
    """A fresh Recording dict in status "scheduled". `start`/`stop` are the programme's (or manually
    chosen) times; `start_ts`/`stop_ts` are what the scheduler actually acts on, padding included.
    `channel_name` is the human-readable name at creation time (for the remux metadata comment) -
    kept on the Recording itself since the channel could be renamed or vanish from the playlist later."""
    return {
        "id": uuid.uuid4().hex,
        "channel_id": channel_id,
        "channel_name": channel_name,
        "title": title,
        "source": source,
        "start": start, "stop": stop,
        "pad_start_min": pad_start_min, "pad_end_min": pad_end_min,
        "start_ts": start - pad_start_min * 60,
        "stop_ts": stop + pad_end_min * 60,
        "status": "scheduled",
        "file_path": None,
        "error": None,
        "created_at": now if now is not None else int(time.time()),
    }


def next_status(rec: dict, now: int, process_alive: bool | None = None) -> str | None:
    """Pure decision: the status a Recording should move to next, or None to stay put.
    `process_alive` is only meaningful (and only checked) while `status == "recording"`: None means
    there's no process to ask about (scheduled/warming don't have one yet)."""
    status = rec["status"]
    if status == "scheduled" and now >= rec["start_ts"] - WARMUP_SECONDS:
        return "warming"
    if status == "warming" and now >= rec["start_ts"]:
        return "recording"
    if status == "recording" and (now >= rec["stop_ts"] or process_alive is False):
        return "remuxing"
    return None
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `venv\Scripts\python.exe -m pytest tests/test_dvr.py -v`
Expected: 5 passed

- [ ] **Step 5: Commit**

```bash
git add app/dvr.py tests/test_dvr.py
git commit -m "dvr: pure recording/state-transition logic"
```

---

### Task 3: Fake ffmpeg processes for tests

**Files:**
- Modify: `tests/fakes.py`

- [ ] **Step 1: Add `FakePopen`/`FakeRun` to `tests/fakes.py`**

No test-first step here — these are test infrastructure with no behavior of their own to assert;
Task 4 will exercise them. Add near the top, after the existing imports (check first whether `Path`
and `SimpleNamespace` are already imported — they are not, per the current file head, so add them):

```python
from pathlib import Path
from types import SimpleNamespace
```

Then add anywhere in the file (e.g. after `FakeTranscoder`):

```python
class FakePopenProcess:
    """Stand-in for a `subprocess.Popen` handle."""

    def __init__(self, cmd):
        self.cmd = cmd
        self.returncode = None    # None = still running
        self.terminated = False
        self.killed = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = 0

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9


class FakePopen:
    """Fake `subprocess.Popen` factory: records every command, hands back a controllable fake process."""

    def __init__(self):
        self.calls: list[FakePopenProcess] = []

    def __call__(self, cmd, **kwargs):
        proc = FakePopenProcess(cmd)
        self.calls.append(proc)
        return proc


class FakeRun:
    """Fake `subprocess.run` factory for the DVR remux step: writes a stub file of `out_size` bytes at
    the command's last argument (the output path) and returns a result object, instead of really
    running ffmpeg."""

    def __init__(self, out_size: int = 200_000, returncode: int = 0, stderr: bytes = b""):
        self.out_size, self.returncode, self.stderr = out_size, returncode, stderr
        self.calls: list[list[str]] = []

    def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)
        if self.returncode == 0:
            Path(cmd[-1]).write_bytes(b"0" * self.out_size)
        return SimpleNamespace(returncode=self.returncode, stdout=b"", stderr=self.stderr)
```

- [ ] **Step 2: Sanity-check the file still imports cleanly**

Run: `venv\Scripts\python.exe -c "import tests.fakes"`
Expected: no output, exit code 0

- [ ] **Step 3: Commit**

```bash
git add tests/fakes.py
git commit -m "dvr: add FakePopen/FakeRun test doubles"
```

---

### Task 4: `DvrScheduler` — warmup, recording, remux

**Files:**
- Modify: `app/dvr.py`
- Test: `tests/test_dvr.py`

- [ ] **Step 1: Write the failing tests**

Add to `tests/test_dvr.py` (new imports at top: `import asyncio`, `import httpx`, and
`from types import SimpleNamespace`; `from app.store import Store`; `from tests.fakes import FakePopen,
FakeRun`):

```python
import asyncio

import httpx
import pytest

from app.dvr import DvrScheduler
from app.store import Store
from tests.fakes import FakePopen, FakeRun

NOW = 1_800_000_000


def make_scheduler(tmp_path, *, popen=None, run=None, clock=None, client=None):
    store = Store(tmp_path / "store.json")
    settings = SimpleNamespace(ffmpeg="ffmpeg", app_port=8201, data_dir=tmp_path)
    client = client or httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200)))
    sched = DvrScheduler(store, client, settings, popen=popen or FakePopen(), run=run or FakeRun(),
                         clock=clock or (lambda: NOW))
    return store, sched


def test_tick_warms_then_starts_then_stops_and_remuxes_on_time(tmp_path):
    store, sched = make_scheduler(tmp_path, clock=lambda: NOW)
    rec = {"id": "r1", "channel_id": "zdf", "title": "Tagesschau", "source": "manual",
          "start": NOW + 100, "stop": NOW + 200, "pad_start_min": 0, "pad_end_min": 0,
          "start_ts": NOW + 100, "stop_ts": NOW + 200, "status": "scheduled",
          "file_path": None, "error": None, "created_at": NOW}
    store.add_recording(rec)

    asyncio.run(sched.tick())  # 100s out: still "scheduled" (warmup window is 60s)
    assert store.get_recording("r1")["status"] == "scheduled"

    sched._clock = lambda: NOW + 50  # 50s out: inside the warmup window
    asyncio.run(sched.tick())
    assert store.get_recording("r1")["status"] == "warming"

    sched._clock = lambda: NOW + 100  # start_ts reached
    asyncio.run(sched.tick())
    assert store.get_recording("r1")["status"] == "recording"
    assert sched._popen.calls[0].cmd[:2] == ["ffmpeg", "-hide_banner"]
    assert "http://127.0.0.1:8201/stream/zdf.m3u8" in sched._popen.calls[0].cmd
    out_arg = sched._popen.calls[0].cmd[-1]
    assert out_arg.endswith("r1.ts")

    sched._clock = lambda: NOW + 200  # stop_ts reached
    asyncio.run(sched.tick())
    rec_after = store.get_recording("r1")
    assert rec_after["status"] == "completed"
    assert rec_after["file_path"].endswith("r1.mp4")
    assert sched._procs == {}            # process handle cleaned up
    assert sched._popen.calls[0].terminated is True
    assert sched._run.calls[0][-1].endswith("r1.mp4")


def test_tick_marks_failed_when_remux_output_too_small(tmp_path):
    store, sched = make_scheduler(tmp_path, run=FakeRun(out_size=10), clock=lambda: NOW)
    rec = {"id": "r2", "channel_id": "zdf", "title": "x", "source": "manual",
          "start": NOW, "stop": NOW, "pad_start_min": 0, "pad_end_min": 0,
          "start_ts": NOW, "stop_ts": NOW, "status": "recording",
          "file_path": None, "error": None, "created_at": NOW}
    store.add_recording(rec)
    asyncio.run(sched.tick())
    rec_after = store.get_recording("r2")
    assert rec_after["status"] == "failed"
    assert rec_after["file_path"] is None
    assert "leer" in rec_after["error"]


def test_tick_marks_failed_when_ffmpeg_exits_nonzero_on_remux(tmp_path):
    store, sched = make_scheduler(tmp_path, run=FakeRun(returncode=1, stderr=b"boom"), clock=lambda: NOW)
    rec = {"id": "r3", "channel_id": "zdf", "title": "x", "source": "manual",
          "start": NOW, "stop": NOW, "pad_start_min": 0, "pad_end_min": 0,
          "start_ts": NOW, "stop_ts": NOW, "status": "recording",
          "file_path": None, "error": None, "created_at": NOW}
    store.add_recording(rec)
    asyncio.run(sched.tick())
    rec_after = store.get_recording("r3")
    assert rec_after["status"] == "failed" and "boom" in rec_after["error"]


def test_tick_moves_to_remuxing_when_ffmpeg_died_early(tmp_path):
    popen = FakePopen()
    store, sched = make_scheduler(tmp_path, popen=popen, clock=lambda: NOW)
    rec = {"id": "r4", "channel_id": "zdf", "title": "x", "source": "manual",
          "start": NOW - 10, "stop": NOW + 1000, "pad_start_min": 0, "pad_end_min": 0,
          "start_ts": NOW - 10, "stop_ts": NOW + 1000, "status": "recording",
          "file_path": None, "error": None, "created_at": NOW}
    store.add_recording(rec)
    proc = popen(["ffmpeg"])            # simulate the process that was already started for this recording
    sched._procs["r4"] = proc
    proc.returncode = 1                 # ffmpeg died on its own, long before stop_ts
    asyncio.run(sched.tick())
    assert store.get_recording("r4")["status"] in ("remuxing", "completed", "failed")
    assert "r4" not in sched._procs
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `venv\Scripts\python.exe -m pytest tests/test_dvr.py -v -k tick`
Expected: FAIL with `AttributeError: module 'app.dvr' has no attribute 'DvrScheduler'`

- [ ] **Step 3: Implement `DvrScheduler`**

Append to `app/dvr.py`:

```python
class DvrScheduler:
    def __init__(self, store, client: httpx.AsyncClient, settings, *, popen=subprocess.Popen,
                run=subprocess.run, clock=time.time):
        self.store, self.client, self.settings = store, client, settings
        self._popen, self._run, self._clock = popen, run, clock
        self._procs: dict[str, object] = {}     # recording id -> ffmpeg process handle, while "recording"

    def _stream_url(self, channel_id: str) -> str:
        return f"http://127.0.0.1:{self.settings.app_port}/stream/{channel_id}.m3u8"

    def recordings_dir(self) -> Path:
        d = Path(self.store.get_setting("dvr_dir") or (self.settings.data_dir / "recordings"))
        d.mkdir(parents=True, exist_ok=True)
        return d

    async def _warm(self, rec: dict) -> None:
        try:
            await self.client.get(self._stream_url(rec["channel_id"]), timeout=5)
        except httpx.HTTPError:
            pass   # next tick tries again; by start_ts the relay is warm either way (same path a player uses)

    def _start_recording(self, rec: dict) -> None:
        out = self.recordings_dir() / f"{rec['id']}.ts"
        cmd = [self.settings.ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostdin",
              "-i", self._stream_url(rec["channel_id"]), "-c", "copy", "-f", "mpegts", str(out)]
        log.info("DVR %s: recording %s -> %s", rec["id"], rec["channel_id"], out)
        self._procs[rec["id"]] = self._popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def _stop_recording(self, rec_id: str) -> None:
        proc = self._procs.pop(rec_id, None)
        if proc is None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=STOP_TIMEOUT)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def _remux(self, rec: dict) -> tuple[str, str | None, str | None]:
        """-> (status, file_path, error). Runs in a worker thread (see tick()) - ffmpeg -c copy is fast
        but not instant, and this must not block the event loop."""
        ts_path = self.recordings_dir() / f"{rec['id']}.ts"
        mp4_path = self.recordings_dir() / f"{rec['id']}.mp4"
        comment = f"{rec.get('channel_name') or rec['channel_id']} – {rec['title']}"
        cmd = [self.settings.ffmpeg, "-hide_banner", "-loglevel", "warning", "-y", "-i", str(ts_path),
              "-c", "copy", "-metadata", f"comment={comment}", str(mp4_path)]
        try:
            result = self._run(cmd, capture_output=True, timeout=REMUX_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as e:
            return "failed", None, str(e)
        ts_path.unlink(missing_ok=True)
        if result.returncode != 0:
            return "failed", None, (result.stderr or b"").decode("utf-8", "replace")[-500:]
        if not mp4_path.is_file() or mp4_path.stat().st_size < MIN_OUTPUT_BYTES:
            mp4_path.unlink(missing_ok=True)
            return "failed", None, "Aufnahme ist leer (Quelle nicht erreichbar?)"
        return "completed", str(mp4_path), None

    async def tick(self) -> None:
        now = int(self._clock())
        for rec in self.store.recordings():
            if rec["status"] not in ("scheduled", "warming", "recording"):
                continue
            proc = self._procs.get(rec["id"])
            alive = proc.poll() is None if proc is not None else None
            nxt = next_status(rec, now, process_alive=alive)
            if nxt is None:
                if rec["status"] == "warming":
                    await self._warm(rec)
                continue
            if nxt == "warming":
                self.store.update_recording(rec["id"], status="warming")
            elif nxt == "recording":
                self._start_recording(rec)
                self.store.update_recording(rec["id"], status="recording")
            elif nxt == "remuxing":
                self._stop_recording(rec["id"])
                self.store.update_recording(rec["id"], status="remuxing")
                status, path, error = await asyncio.to_thread(self._remux, rec)
                self.store.update_recording(rec["id"], status=status, file_path=path, error=error)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `venv\Scripts\python.exe -m pytest tests/test_dvr.py -v`
Expected: 9 passed

- [ ] **Step 5: Commit**

```bash
git add app/dvr.py tests/test_dvr.py
git commit -m "dvr: DvrScheduler warmup/recording/remux tick"
```

---

### Task 5: Cancel and shutdown

**Files:**
- Modify: `app/dvr.py`
- Test: `tests/test_dvr.py`

- [ ] **Step 1: Write the failing tests**

Add to `tests/test_dvr.py`:

```python
def test_cancel_stops_process_and_removes_entry(tmp_path):
    popen = FakePopen()
    store, sched = make_scheduler(tmp_path, popen=popen, clock=lambda: NOW)
    store.add_recording({"id": "r5", "channel_id": "zdf", "title": "x", "source": "manual",
                        "start": NOW, "stop": NOW, "pad_start_min": 0, "pad_end_min": 0,
                        "start_ts": NOW, "stop_ts": NOW, "status": "recording",
                        "file_path": None, "error": None, "created_at": NOW})
    sched._procs["r5"] = popen(["ffmpeg"])
    assert sched.cancel("r5") is True
    assert store.get_recording("r5") is None
    assert popen.calls[-1].terminated is True
    assert sched.cancel("r5") is False       # already gone


def test_cancel_deletes_file_of_a_completed_recording(tmp_path):
    store, sched = make_scheduler(tmp_path)
    f = tmp_path / "r6.mp4"
    f.write_bytes(b"data")
    store.add_recording({"id": "r6", "channel_id": "zdf", "title": "x", "source": "manual",
                        "start": NOW, "stop": NOW, "pad_start_min": 0, "pad_end_min": 0,
                        "start_ts": NOW, "stop_ts": NOW, "status": "completed",
                        "file_path": str(f), "error": None, "created_at": NOW})
    assert sched.cancel("r6") is True
    assert not f.exists()


def test_shutdown_stops_every_running_process(tmp_path):
    popen = FakePopen()
    _store, sched = make_scheduler(tmp_path, popen=popen)
    sched._procs["a"] = popen(["ffmpeg"])
    sched._procs["b"] = popen(["ffmpeg"])
    sched.shutdown()
    assert sched._procs == {}
    assert all(p.terminated for p in popen.calls)
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `venv\Scripts\python.exe -m pytest tests/test_dvr.py -v -k "cancel or shutdown"`
Expected: FAIL with `AttributeError: 'DvrScheduler' object has no attribute 'cancel'`

- [ ] **Step 3: Implement `cancel`/`shutdown`**

Append to the `DvrScheduler` class in `app/dvr.py`:

```python
    def cancel(self, rec_id: str) -> bool:
        """Stop/remove a recording, whatever state it's in. True if it existed."""
        rec = self.store.get_recording(rec_id)
        if rec is None:
            return False
        self._stop_recording(rec_id)
        path = rec.get("file_path")
        if path:
            Path(path).unlink(missing_ok=True)
        self.store.remove_recording(rec_id)
        return True

    def shutdown(self) -> None:
        for rec_id in list(self._procs):
            self._stop_recording(rec_id)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `venv\Scripts\python.exe -m pytest tests/test_dvr.py -v`
Expected: 12 passed

- [ ] **Step 5: Commit**

```bash
git add app/dvr.py tests/test_dvr.py
git commit -m "dvr: cancel a recording, stop everything on shutdown"
```

---

### Task 6: Wire `DvrScheduler` into `Core`

**Files:**
- Modify: `app/core.py`

- [ ] **Step 1: Add the import and `dvr` field**

In `app/core.py`, add to the imports:

```python
import subprocess
import time
```

(alongside the existing `import asyncio` / `import threading` at the top), and:

```python
from app.dvr import DvrScheduler
```

alongside the other `from app....` imports. Add a `dvr: DvrScheduler` field to the `Core` dataclass,
placed with the other no-default fields (before `list_test_url`):

```python
    background: Background
    dev_id: str
    dvr: DvrScheduler
    list_test_url: str | None = None
```

- [ ] **Step 2: Build it in `build_core`**

Add `dvr_popen=None, dvr_run=None, dvr_clock=None` to `build_core`'s keyword arguments (these let
tests substitute fakes, exactly like `transcoder`/`caster` already do):

```python
def build_core(settings: Settings, *, client=None, playlist=None, store=None, transcoder=None, caster=None, encoders=None, epg=None,
               ts_stream=None, source_probe=None, sr_ready=None, autostart=None, net_provider=None, slate_bytes=None,
               dvr_popen=None, dvr_run=None, dvr_clock=None) -> Core:
```

Just before the final `return Core(...)`, add:

```python
    dvr = DvrScheduler(store, client, settings, popen=dvr_popen or subprocess.Popen,
                       run=dvr_run or subprocess.run, clock=dvr_clock or time.time)
```

And add `dvr=dvr` to the `Core(...)` constructor call (anywhere among the keyword arguments).

- [ ] **Step 3: Verify the app still boots**

Run: `venv\Scripts\python.exe -m pytest tests/test_api.py -v`
Expected: all passed (this exercises `build_core`/`create_app` end-to-end; a wiring mistake shows up
as a startup error here)

- [ ] **Step 4: Commit**

```bash
git add app/core.py
git commit -m "dvr: wire DvrScheduler into Core"
```

---

### Task 7: Background tick and graceful shutdown

**Files:**
- Modify: `app/main.py`

- [ ] **Step 1: Add the tick loop**

In `app/main.py`, inside `start_background(c)`, add (next to the other `async def ...loop()` helpers):

```python
    async def dvr_loop():
        await c.dvr.tick()
```

and register it with the others:

```python
    bg.every(10, dvr_loop, first_pause=True)
```

- [ ] **Step 2: Stop recordings cleanly on shutdown**

In `create_app`'s `lifespan`, add `c.dvr.shutdown()` next to the other teardown calls:

```python
        c.background.stop()
        c.dvr.shutdown()
        c.batch.stop()
```

- [ ] **Step 3: Run the full suite**

Run: `venv\Scripts\python.exe -m pytest -q`
Expected: all passed (no behavior changed yet for existing routes/tests; this just starts/stops a new
background loop)

- [ ] **Step 4: Commit**

```bash
git add app/main.py
git commit -m "dvr: run the scheduler tick in the background, stop it on shutdown"
```

---

### Task 8: HTTP API

**Files:**
- Modify: `app/schemas.py`
- Create: `app/routes/dvr.py`
- Modify: `app/main.py`
- Modify: `tests/conftest.py`
- Test: `tests/test_dvr_api.py`

- [ ] **Step 1: Expose the test `Store` instance on `env`**

The padding-default test below needs to change a setting the running app will actually read -
`build_env` currently lets `build_core` construct its own internal `Store`, which the test can't reach.
Construct it in `build_env` instead and pass it through, exactly like `playlist`/`tx`/`caster` already
are. In `tests/conftest.py`, add the import:

```python
from app.store import Store
```

In `build_env`, construct the store before `create_app` and pass it in:

```python
    store = Store(tmp_path / "store.json")
```

(place it next to the `client = httpx.AsyncClient(...)` line), pass `store=store` into the
`create_app(...)` call, and add `store=store` to the returned `SimpleNamespace(...)`. This changes
nothing for existing tests — `build_core` already does `store = store or Store(settings.data_dir /
"store.json")`, the exact same construction, so every other test keeps behaving identically; it's now
just also reachable as `env.store`.

- [ ] **Step 2: Write the failing tests**

Create `tests/test_dvr_api.py`:

```python
from tests.conftest import ZDF


def test_create_list_and_delete_recording(env):
    r = env.client.post("/api/dvr/recordings", json={"channel_id": ZDF, "title": "Tagesschau",
                                                      "start": 2_000_000_000, "stop": 2_000_000_900})
    assert r.status_code == 200
    rec = r.json()
    assert rec["channel_id"] == ZDF and rec["status"] == "scheduled" and rec["source"] == "manual"

    listed = env.client.get("/api/dvr/recordings").json()
    assert [x["id"] for x in listed] == [rec["id"]]

    assert env.client.delete(f"/api/dvr/recordings/{rec['id']}").status_code == 200
    assert env.client.get("/api/dvr/recordings").json() == []
    assert env.client.delete(f"/api/dvr/recordings/{rec['id']}").status_code == 404


def test_create_recording_applies_padding_defaults_and_overrides(env):
    # No settings-UI endpoint for this exists yet (that's the follow-up UI plan) - set the default
    # directly on the store the running app reads from.
    env.store.set_setting("dvr_pad_start_min", 5)
    r = env.client.post("/api/dvr/recordings", json={"channel_id": ZDF, "title": "x",
                                                      "start": 2_000_000_000, "stop": 2_000_000_900})
    assert r.json()["start_ts"] == 2_000_000_000 - 5 * 60

    r2 = env.client.post("/api/dvr/recordings", json={"channel_id": ZDF, "title": "x",
                                                       "start": 2_000_000_000, "stop": 2_000_000_900,
                                                       "pad_start_min": 1})
    assert r2.json()["start_ts"] == 2_000_000_000 - 60


def test_create_recording_rejects_unknown_channel_and_bad_range(env):
    assert env.client.post("/api/dvr/recordings", json={"channel_id": "nope", "title": "x",
                                                        "start": 1, "stop": 2}).status_code == 404
    assert env.client.post("/api/dvr/recordings", json={"channel_id": ZDF, "title": "x",
                                                        "start": 100, "stop": 50}).status_code == 400


def test_recording_file_not_found_until_completed(env):
    r = env.client.post("/api/dvr/recordings", json={"channel_id": ZDF, "title": "x",
                                                      "start": 2_000_000_000, "stop": 2_000_000_900})
    rec_id = r.json()["id"]
    assert env.client.get(f"/recordings/{rec_id}.mp4").status_code == 404
```

- [ ] **Step 3: Run tests to verify they fail**

Run: `venv\Scripts\python.exe -m pytest tests/test_dvr_api.py -v`
Expected: FAIL with 404s (route doesn't exist yet)

- [ ] **Step 4: Add `RecordingBody` schema**

In `app/schemas.py`, add:

```python
class RecordingBody(BaseModel):
    channel_id: str
    title: str
    start: int
    stop: int
    source: str = "manual"
    pad_start_min: int | None = None
    pad_end_min: int | None = None
```

- [ ] **Step 5: Implement `app/routes/dvr.py`**

```python
"""DVR: schedule/list/cancel recordings, serve finished files for playback."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from app.core import Core
from app.dvr import new_recording
from app.schemas import RecordingBody

NO_STORE = {"Cache-Control": "no-store"}


def build(c: Core) -> APIRouter:
    router = APIRouter()
    store = c.store

    @router.get("/api/dvr/recordings")
    def list_recordings():
        return sorted(store.recordings(), key=lambda r: r["start_ts"])

    @router.post("/api/dvr/recordings")
    def create_recording(body: RecordingBody):
        ch = c.channel_or_404(body.channel_id)
        if body.stop <= body.start:
            raise HTTPException(400, "Ende muss nach dem Start liegen")
        pad_start = body.pad_start_min if body.pad_start_min is not None else store.get_setting("dvr_pad_start_min", 0)
        pad_end = body.pad_end_min if body.pad_end_min is not None else store.get_setting("dvr_pad_end_min", 0)
        rec = new_recording(body.channel_id, body.title, body.start, body.stop, channel_name=ch.name,
                            source=body.source, pad_start_min=pad_start, pad_end_min=pad_end)
        store.add_recording(rec)
        return rec

    @router.delete("/api/dvr/recordings/{rec_id}")
    def delete_recording(rec_id: str):
        if not c.dvr.cancel(rec_id):
            raise HTTPException(404, "Aufnahme nicht gefunden")
        return {"ok": True}

    @router.get("/recordings/{rec_id}.mp4")
    def recording_file(rec_id: str):
        rec = store.get_recording(rec_id)
        if rec is None or rec["status"] != "completed" or not rec.get("file_path"):
            raise HTTPException(404, "Aufnahme nicht gefunden")
        return FileResponse(rec["file_path"], media_type="video/mp4", headers=NO_STORE)

    return router
```

- [ ] **Step 6: Register the router**

In `app/main.py`, add `dvr` to the route-module import:

```python
from app.routes import box, checks, dvr, guide, library, preferences, status, streams, tuner
```

and to the registration loop:

```python
    for module in (library, preferences, streams, checks, status, tuner, box, guide, dvr):
        app.include_router(module.build(c))
```

- [ ] **Step 7: Run the tests to verify they pass**

Run: `venv\Scripts\python.exe -m pytest tests/test_dvr_api.py -v`
Expected: 4 passed

- [ ] **Step 8: Commit**

```bash
git add app/schemas.py app/routes/dvr.py app/main.py tests/conftest.py tests/test_dvr_api.py
git commit -m "dvr: HTTP API for scheduling, listing, cancelling and playing back recordings"
```

---

### Task 9: Full suite and wrap-up

**Files:** none (verification only)

- [ ] **Step 1: Run the entire test suite**

Run: `venv\Scripts\python.exe -m pytest -q`
Expected: all passed, no new warnings

- [ ] **Step 2: Update `ideas.md`**

In `ideas.md`, replace the "DVR / recording" entry with:

```markdown
## DVR / recording — backend done, UI pending
Backend engine (schedule, record via the relay URL, remux, API) is implemented — see
`docs/superpowers/specs/2026-11-04-dvr-recording-design.md`. Still needed: the UI (menu item,
planning page, record button in the guide dialog, settings fields for storage path and default
padding) — a separate plan, written after this one.
```

- [ ] **Step 3: Commit**

```bash
git add ideas.md
git commit -m "dvr: note backend completion in ideas.md"
```
