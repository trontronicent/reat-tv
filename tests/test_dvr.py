import asyncio
from pathlib import Path
from types import SimpleNamespace

import httpx

from app.dvr import DvrScheduler, new_recording, next_status, recording_interruptions, WARMUP_SECONDS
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


def _tick(sched):
    """One scheduler step, then wait for the remuxes it started (they run as background tasks)."""
    async def step():
        await sched.tick()
        await sched.settle()
    asyncio.run(step())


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

    _tick(sched)  # 100s out: still "scheduled" (warmup window is 60s)
    assert store.get_recording("r1")["status"] == "scheduled"

    sched._clock = lambda: NOW + 50  # 50s out: inside the warmup window
    _tick(sched)
    assert store.get_recording("r1")["status"] == "warming"

    sched._clock = lambda: NOW + 100  # start_ts reached
    _tick(sched)
    assert store.get_recording("r1")["status"] == "recording"
    assert sched._popen.calls[0].cmd[:2] == ["ffmpeg", "-hide_banner"]
    assert "http://127.0.0.1:8201/stream/zdf.m3u8" in sched._popen.calls[0].cmd
    out_arg = sched._popen.calls[0].cmd[-1]
    assert out_arg.endswith("[f=mpegts]r1.ts") and "r1.live/index.m3u8" in out_arg     # tee: file + live HLS

    sched._clock = lambda: NOW + 200  # stop_ts reached
    _tick(sched)
    rec_after = store.get_recording("r1")
    assert rec_after["status"] == "completed"
    assert Path(rec_after["file_path"]).parent.name == "Other" and rec_after["file_path"].endswith(".mp4")
    assert sched._procs == {}            # process handle cleaned up
    assert sched._popen.calls[0].terminated is True
    assert sched._run.calls[0][-1] == rec_after["file_path"]


def test_tick_marks_failed_when_remux_output_too_small(tmp_path):
    store, sched = make_scheduler(tmp_path, run=FakeRun(out_size=10), clock=lambda: NOW)
    rec = {"id": "r2", "channel_id": "zdf", "title": "x", "source": "manual",
          "start": NOW, "stop": NOW, "pad_start_min": 0, "pad_end_min": 0,
          "start_ts": NOW, "stop_ts": NOW, "status": "recording",
          "file_path": None, "error": None, "created_at": NOW}
    store.add_recording(rec)
    _tick(sched)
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
    _tick(sched)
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
    _tick(sched)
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
    _tick(sched)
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


def test_record_stall_counts_only_recording_on_channel(tmp_path):
    store, sched = make_scheduler(tmp_path)
    store.add_recording({"id": "rec1", "channel_id": "zdf", "title": "A", "source": "manual",
                         "start": NOW, "stop": NOW + 600, "pad_start_min": 0, "pad_end_min": 0,
                         "start_ts": NOW, "stop_ts": NOW + 600, "status": "recording",
                         "file_path": None, "error": None, "created_at": NOW})
    store.add_recording({"id": "warm1", "channel_id": "zdf", "title": "B", "source": "manual",
                         "start": NOW + 60, "stop": NOW + 660, "pad_start_min": 0, "pad_end_min": 0,
                         "start_ts": NOW + 60, "stop_ts": NOW + 660, "status": "warming",
                         "file_path": None, "error": None, "created_at": NOW})
    store.add_recording({"id": "other", "channel_id": "ard", "title": "C", "source": "manual",
                         "start": NOW, "stop": NOW + 600, "pad_start_min": 0, "pad_end_min": 0,
                         "start_ts": NOW, "stop_ts": NOW + 600, "status": "recording",
                         "file_path": None, "error": None, "created_at": NOW})
    assert sched.record_stall("zdf") == 1
    assert sched.record_stall("zdf") == 1
    r = store.get_recording("rec1")
    assert r["stalls"] == 2 and recording_interruptions(r) == 2
    assert store.get_recording("warm1").get("stalls") is None
    assert store.get_recording("other").get("stalls") is None


def test_restart_increments_restarts_and_interruptions(tmp_path):
    popen = FakePopen()
    store, sched = make_scheduler(tmp_path, popen=popen, clock=lambda: NOW + 10)
    store.add_recording({"id": "r4", "channel_id": "zdf", "title": "x", "source": "manual",
                         "start": NOW, "stop": NOW + 600, "pad_start_min": 0, "pad_end_min": 0,
                         "start_ts": NOW, "stop_ts": NOW + 600, "status": "recording",
                         "stalls": 1, "restarts": 0, "interruptions": 1,
                         "file_path": None, "error": None, "created_at": NOW})
    proc = popen(["ffmpeg"])
    proc.returncode = 1
    sched._procs["r4"] = proc
    _tick(sched)
    r = store.get_recording("r4")
    assert (r["stalls"], r["restarts"], recording_interruptions(r)) == (1, 1, 2)


def _running(rec_id, start, stop, status="recording"):
    return {"id": rec_id, "channel_id": "zdf", "title": "x", "source": "manual", "start": start, "stop": stop,
            "pad_start_min": 0, "pad_end_min": 0, "start_ts": start, "stop_ts": stop, "status": status,
            "file_path": None, "error": None, "created_at": start}


def test_recording_without_a_process_after_an_app_restart_continues_into_the_next_part(tmp_path):
    store, sched = make_scheduler(tmp_path, clock=lambda: NOW)
    d = tmp_path / "recordings"
    d.mkdir()
    (d / "r7.ts").write_bytes(b"x")
    (d / "r7.part2.ts").write_bytes(b"x")          # written before the restart: must not be overwritten
    store.add_recording(_running("r7", NOW - 600, NOW + 600))
    _tick(sched)                      # fresh scheduler: knows no ffmpeg for r7
    assert store.get_recording("r7")["status"] == "recording"
    assert sched._popen.calls[-1].cmd[-1].endswith("r7.part3.ts")


def test_recording_stuck_in_remuxing_after_an_app_restart_is_finished(tmp_path):
    store, sched = make_scheduler(tmp_path, clock=lambda: NOW)
    store.add_recording(_running("r8", NOW - 600, NOW - 10, status="remuxing"))
    _tick(sched)
    r = store.get_recording("r8")
    assert r["status"] == "completed" and Path(r["file_path"]).parent.name == "Other" and r["file_path"].endswith(".mp4")


def test_dead_ffmpeg_is_restarted_with_growing_pauses_until_the_end_not_just_five_times(tmp_path):
    popen = FakePopen()
    t = [NOW]
    store, sched = make_scheduler(tmp_path, popen=popen, clock=lambda: t[0])
    store.add_recording(_running("r9", NOW - 10, NOW + 3600))
    restarts_at = []
    for step in range(0, 600, 5):                  # the source is dead for 10 minutes, ffmpeg dies at once
        t[0] = NOW + step
        if sched._procs.get("r9") is not None:
            sched._procs["r9"].returncode = 1
        n = len(popen.calls)
        _tick(sched)
        if len(popen.calls) > n:
            restarts_at.append(step)
    assert store.get_recording("r9")["status"] == "recording"     # still waiting for the source
    gaps = [b - a for a, b in zip(restarts_at, restarts_at[1:])]
    assert gaps[:4] == [10, 20, 40, 60] and max(gaps) == 60
    assert len(restarts_at) > 5
    t[0] = NOW + 3600                                               # the end: everything gets joined
    _tick(sched)
    assert store.get_recording("r9")["status"] in ("completed", "failed")


def test_restart_pause_resets_after_ffmpeg_ran_fine_for_a_while(tmp_path):
    popen = FakePopen()
    t = [NOW]
    store, sched = make_scheduler(tmp_path, popen=popen, clock=lambda: t[0])
    store.add_recording(_running("r10", NOW - 10, NOW + 3600))
    _tick(sched)                      # restart 1 (no process known)
    t[0] = NOW + 5; sched._procs["r10"].returncode = 1
    _tick(sched)                      # dies at once: wait 10 s
    t[0] = NOW + 10
    _tick(sched)                      # restart 2
    t[0] = NOW + 1000; sched._procs["r10"].returncode = 1     # ran fine for a long time, then died
    n = len(popen.calls)
    _tick(sched)
    assert len(popen.calls) == n + 1               # restarted right away, no leftover pause


def test_part_files_beyond_five_are_joined(tmp_path):
    _store, sched = make_scheduler(tmp_path)
    d = sched.recordings_dir()
    for name in ("r11.ts", "r11.part1.ts", "r11.part9.ts", "r11.part10.ts"):
        (d / name).write_bytes(b"x")
    assert [p.name for p in sched._part_paths("r11")] == ["r11.ts", "r11.part1.ts", "r11.part9.ts", "r11.part10.ts"]


def test_a_long_remux_does_not_hold_up_the_next_recording(tmp_path):
    import threading

    release = threading.Event()
    inner = FakeRun()

    def slow_run(cmd, **kw):
        release.wait(5)
        return inner(cmd, **kw)

    store, sched = make_scheduler(tmp_path, run=slow_run, clock=lambda: NOW)
    store.add_recording(_running("done", NOW - 600, NOW - 10))       # ended: needs its remux
    store.add_recording(_running("next", NOW, NOW + 600, status="warming"))

    async def step():
        await asyncio.wait_for(sched.tick(), 2)                       # returns while the remux still runs
        assert store.get_recording("done")["status"] == "remuxing"
        assert store.get_recording("next")["status"] == "recording"
        await sched.tick()                                            # a second tick must not start it twice
        release.set()
        await sched.settle()

    asyncio.run(step())
    assert store.get_recording("done")["status"] == "completed"
    assert sum("copy" in c for c in inner.calls) == 1                 # one remux, not two


def test_cancelling_during_the_remux_leaves_no_recording_behind(tmp_path):
    import threading

    release = threading.Event()
    inner = FakeRun()

    def slow_run(cmd, **kw):
        release.wait(5)
        return inner(cmd, **kw)

    store, sched = make_scheduler(tmp_path, run=slow_run, clock=lambda: NOW)
    store.add_recording(_running("gone", NOW - 600, NOW - 10))

    async def step():
        await sched.tick()
        sched.cancel("gone")
        release.set()
        await sched.settle()

    asyncio.run(step())
    assert store.get_recording("gone") is None


def test_recording_target_path_and_media_tags_for_shows_movies_and_other(tmp_path):
    from app.dvr import media_tags, recording_target_path

    show = {"id": "s1", "title": "Stargate", "series_id": "sr1", "series_title": "Stargate",
            "season": 4, "episode": 19, "sub_title": "Das Licht: Teil 1?", "year": "2001",
            "channel_name": "TELE 5", "category": "Sci-Fi", "desc": "Info", "start": NOW}
    p_show = recording_target_path(tmp_path, show)
    assert p_show == tmp_path / "Shows" / "Stargate" / "Season 04" / "Stargate - S04E19 - Das Licht Teil 1.mp4"
    stags = media_tags(show)
    assert "media_type=10" in stags and "show=Stargate" in stags and "season_number=4" in stags and "episode_sort=19" in stags

    movie = {"id": "m1", "title": "Matrix", "media_type": "movie", "year": "1999",
             "channel_name": "Pro7", "category": "Action", "desc": "Neo", "start": NOW}
    p_movie = recording_target_path(tmp_path, movie)
    assert p_movie == tmp_path / "Movies" / "Matrix (1999).mp4"
    mtags = media_tags(movie)
    assert "media_type=9" in mtags and "title=Matrix" in mtags and "date=1999" in mtags

    other = {"id": "o1", "title": "Tagesschau", "media_type": "unclassified", "start": NOW}
    p_other = recording_target_path(tmp_path, other)
    assert p_other.parent == tmp_path / "Other" and p_other.name.startswith("Tagesschau - ") and p_other.suffix == ".mp4"
    assert "title=Tagesschau" in media_tags(other)


def test_organize_all_moves_mp4_and_signals_and_retags(tmp_path):
    store, sched = make_scheduler(tmp_path, clock=lambda: NOW)
    rec_dir = sched.recordings_dir()
    old_mp4 = rec_dir / "legacy1.mp4"
    old_sig = rec_dir / "legacy1.signals.json"
    old_mp4.write_bytes(b"x" * 200_000)
    old_sig.write_text('{"ok": true}', encoding="utf-8")
    store.add_recording({
        "id": "legacy1", "channel_id": "t5", "channel_name": "TELE 5", "title": "Stargate",
        "series_id": "sr1", "series_title": "Stargate", "season": 5, "episode": 1, "sub_title": "Todfeinde",
        "source": "series", "start": NOW, "stop": NOW + 3600, "pad_start_min": 0, "pad_end_min": 0,
        "start_ts": NOW, "stop_ts": NOW + 3600, "status": "completed",
        "file_path": str(old_mp4), "error": None, "created_at": NOW,
    })

    summary = sched.organize_all()
    assert summary == {"total": 1, "moved": 1, "retagged": 1, "errors": 0}
    new_path = Path(store.get_recording("legacy1")["file_path"])
    assert new_path == rec_dir / "Shows" / "Stargate" / "Season 05" / "Stargate - S05E01 - Todfeinde.mp4"
    assert new_path.is_file() and not old_mp4.exists()
    assert new_path.with_suffix(".signals.json").is_file() and not old_sig.exists()


def test_compress_recording_replaces_when_smaller_and_skips_when_already_hevc(tmp_path):
    store, sched = make_scheduler(tmp_path, run=FakeRun(out_size=120_000), clock=lambda: NOW)
    rec_dir = sched.recordings_dir()
    mp4 = rec_dir / "Other" / "Test - 2026-12-14.mp4"
    mp4.parent.mkdir(parents=True, exist_ok=True)
    mp4.write_bytes(b"x" * 300_000)
    rec = {
        "id": "c1", "channel_id": "zdf", "title": "Test", "source": "manual",
        "start": NOW, "stop": NOW + 100, "pad_start_min": 0, "pad_end_min": 0,
        "start_ts": NOW, "stop_ts": NOW + 100, "status": "completed",
        "file_path": str(mp4), "error": None, "created_at": NOW,
    }
    store.add_recording(rec)

    res = sched.compress_recording(rec)
    assert res["compressed"] is True and res["saved_bytes"] == 180_000
    assert store.get_recording("c1")["video_codec"] == "hevc"

    res2 = sched.compress_recording(store.get_recording("c1"))
    assert res2["compressed"] is False and res2["skipped"] is True
