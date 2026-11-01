"""Aktivitätsanzeige: Plex und Browser können mehrere Streams gleichzeitig abrufen, auch vom selben Sender."""
import threading

from tests.conftest import FR, ZDF, build_env
import pytest
from tests.test_plex_marker import fav, open_stream


def test_nothing_runs_at_first(env):
    assert env.client.get("/api/activity").json() == {"browser": {}, "plex": {}, "scaling": [], "tuners": 3, "busy": 0}


def test_two_plex_streams_of_one_channel_are_counted_twice(env):
    fav(env, ZDF, FR)
    t1, _ = open_stream(env, "/auto/v1")
    t2, _ = open_stream(env, "/auto/v1")
    t3, _ = open_stream(env, "/auto/v2")
    act = env.client.get("/api/activity").json()
    assert act["plex"] == {ZDF: 2, FR: 1} and act["busy"] == 3
    info = env.client.get("/api/plex").json()
    assert info["playing"] == sorted([ZDF, FR]) and info["streams"] == {ZDF: 2, FR: 1}
    env.ts.release.set()
    for t in (t1, t2, t3):
        t.join(5)
    assert env.client.get("/api/activity").json()["plex"] == {}


def test_browser_windows_report_what_they_play(env):
    env.client.post("/api/viewing", json={"client": "pc", "id": ZDF})
    env.client.post("/api/viewing", json={"client": "phone", "id": ZDF})
    env.client.post("/api/viewing", json={"client": "tablet", "id": FR})
    assert env.client.get("/api/activity").json()["browser"] == {ZDF: 2, FR: 1}


def test_a_window_switching_channel_is_counted_once(env):
    env.client.post("/api/viewing", json={"client": "pc", "id": ZDF})
    env.client.post("/api/viewing", json={"client": "pc", "id": FR})
    assert env.client.get("/api/activity").json()["browser"] == {FR: 1}


def test_a_window_that_stops_is_removed(env):
    env.client.post("/api/viewing", json={"client": "pc", "id": ZDF})
    env.client.post("/api/viewing", json={"client": "pc", "id": None})
    assert env.client.get("/api/activity").json()["browser"] == {}


def test_a_window_that_goes_silent_expires(env, monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr("app.activity.time.monotonic", lambda: clock["t"])
    env.client.post("/api/viewing", json={"client": "pc", "id": ZDF})
    clock["t"] += 20
    assert env.client.get("/api/activity").json()["browser"] == {ZDF: 1}
    clock["t"] += 20  # 40 s ohne Lebenszeichen
    assert env.client.get("/api/activity").json()["browser"] == {}


def test_running_upscales_are_listed(env):
    env.tx.keys = [ZDF, f"{FR}-lanczos1080h264", f"{ZDF}-ai2160hevc", f"{FR}-encode"]   # nur Hochrechnungen zählen
    for cid in (ZDF, FR):                                                             # und nur von Sendern, die jemand sieht
        env.client.post("/api/viewing", json={"client": cid, "id": cid})
    assert env.client.get("/api/activity").json()["scaling"] == [
        {"id": FR, "kind": "lanczos", "height": 1080}, {"id": ZDF, "kind": "ai", "height": 2160}]


def test_jobs_of_channels_nobody_watches_do_not_show_up(env):
    env.tx.keys = [f"{ZDF}-lanczos1080h264", f"{FR}-lanczos1080h264"]
    env.client.post("/api/viewing", json={"client": "pc", "id": FR})
    assert [s["id"] for s in env.client.get("/api/activity").json()["scaling"]] == [FR]


def test_a_freshly_requested_channel_shows_up_before_the_window_reports(env):
    env.sources[ZDF] = {"height": 576}
    env.client.post("/api/quality", json={"target": "browser", "tier": "good", "height": 1080})
    env.client.get(f"/stream/{ZDF}.m3u8?t=browser")
    env.tx.keys = [f"{ZDF}-lanczos1080h264"]
    assert [s["id"] for s in env.client.get("/api/activity").json()["scaling"]] == [ZDF]


def test_switching_channels_stops_the_old_ones_job_at_once(env):
    for cid in (ZDF, FR, None):
        env.client.post("/api/viewing", json={"client": "pc", "id": cid})
    assert env.tx.stopped == [ZDF, FR]                                   # beim Wechsel und beim Beenden


def test_a_channel_someone_else_still_watches_keeps_running(env):
    env.client.post("/api/viewing", json={"client": "pc", "id": ZDF})
    env.client.post("/api/viewing", json={"client": "phone", "id": ZDF})
    env.client.post("/api/viewing", json={"client": "pc", "id": FR})
    assert env.tx.stopped == []
    env.client.post("/api/viewing", json={"client": "phone", "id": None})
    assert env.tx.stopped == [ZDF]


def test_the_channel_on_the_tv_box_keeps_running(env):
    env.client.post("/api/cast/play", json={"id": ZDF})
    env.client.post("/api/viewing", json={"client": "pc", "id": ZDF})
    env.client.post("/api/viewing", json={"client": "pc", "id": FR})
    assert env.tx.stopped == []
    env.client.post("/api/cast/stop")                                    # Box gestoppt: nun wird der Job frei
    assert env.tx.stopped == [ZDF]


def test_switching_away_also_drops_the_logo_playlist(slate_env):
    slate_env.client.get(f"/stream/{ZDF}.m3u8?t=browser")
    assert slate_env.client.get(f"/relay/{ZDF}/0.ts").status_code == 200
    slate_env.client.post("/api/viewing", json={"client": "pc", "id": ZDF})
    slate_env.client.post("/api/viewing", json={"client": "pc", "id": FR})
    assert slate_env.client.get(f"/relay/{ZDF}/0.ts").status_code == 404


@pytest.fixture
def slate_env(tmp_path):
    return build_env(tmp_path, slate="light")
