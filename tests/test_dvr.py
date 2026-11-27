import asyncio
from types import SimpleNamespace

import httpx

from app.dvr import DvrScheduler, new_recording, next_status, WARMUP_SECONDS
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
    assert out_arg.endswith("[f=mpegts]r1.ts") and "r1.live/index.m3u8" in out_arg     # tee: file + live HLS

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


def test_tick_restarts_ffmpeg_into_new_part_when_it_died_early(tmp_path):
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
    assert store.get_recording("r4")["status"] == "recording"
    assert sched._procs["r4"] is not proc          # a fresh ffmpeg took over
    assert sched._popen.calls[-1].cmd[-1].endswith("r4.part1.ts")


def test_failed_remux_keeps_the_raw_ts(tmp_path):
    store, sched = make_scheduler(tmp_path, run=FakeRun(returncode=1, stderr=b"boom"), clock=lambda: NOW)
    (tmp_path / "recordings").mkdir()
    ts = tmp_path / "recordings" / "r6.ts"
    ts.write_bytes(b"x" * 10)
    rec = {"id": "r6", "channel_id": "zdf", "title": "x", "source": "manual",
          "start": NOW, "stop": NOW, "pad_start_min": 0, "pad_end_min": 0,
          "start_ts": NOW, "stop_ts": NOW, "status": "recording",
          "file_path": None, "error": None, "created_at": NOW}
    store.add_recording(rec)
    asyncio.run(sched.tick())
    assert store.get_recording("r6")["status"] == "failed"
    assert ts.exists()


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
