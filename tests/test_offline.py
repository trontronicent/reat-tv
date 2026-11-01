"""Offline-Markierung und Test einer ganzen Liste."""
import asyncio

import httpx

from app.playlist import Channel
from app.store import Store
from app import logsetup
from app.streamtest import DEAD_AFTER, SKIPPED, BatchTest
from tests.conftest import FR, ZDF

TS = (b"\x47" + b"\x00" * 187) * 4


def chans(env):
    return {c["id"]: c for c in env.client.get("/api/channels").json()}


def fake_check(ok, error=None):
    async def check(client, ch, timeout=0, probe=None):
        return {"ok": ok, "kind": "HLS", "media": "MPEG-TS", "detail": "", "bytes": 1, "ms": 1, "error": error,
                "info": {"res": "1280x720", "h": 720, "vc": "H.264"} if ok else {}}
    return check


# ---- Store
def test_store_marks_and_clears_offline(tmp_path):
    s = Store(tmp_path / "s.json")
    s.set_checks([("a", False, "Status 404"), ("b", True, None)])
    assert s.offline_info("a")["error"] == "Status 404" and s.offline_info("b") is None
    assert Store(tmp_path / "s.json").offline_info("a")["error"] == "Status 404"  # bleibt gespeichert
    s.set_checks([("a", True, None)])
    assert s.offline_info("a") is None and Store(tmp_path / "s.json").offline_info("a") is None


# ---- Einzeltest und Markierung über die API
def test_single_test_marks_channel_offline_and_success_clears_it(env, monkeypatch):
    r = env.client.post("/api/test", json={"id": ZDF})  # Test-Upstream liefert nur 6 Byte: kein Video
    assert r.json()["ok"] is False
    c = chans(env)[ZDF]
    assert c["offline"] is True and "keine Videodaten" in c["offline_msg"]
    assert "offline" not in chans(env)[FR]
    monkeypatch.setattr("app.streamtest.check_stream", fake_check(True))
    assert env.client.post("/api/test", json={"id": ZDF}).json()["ok"] is True
    assert "offline" not in chans(env)[ZDF]


def test_playing_the_channel_clears_the_marker(env, monkeypatch):
    monkeypatch.setattr("app.streamtest.check_stream", fake_check(False, "Status 404"))
    env.client.post("/api/test", json={"id": ZDF})
    assert chans(env)[ZDF]["offline"] is True
    assert env.client.post("/api/online", json={"id": ZDF}).status_code == 200
    assert "offline" not in chans(env)[ZDF]
    assert env.client.post("/api/online", json={"id": "nope"}).status_code == 404


def test_offline_marker_survives_a_playlist_change_and_restart_of_the_list(env, monkeypatch):
    monkeypatch.setattr("app.streamtest.check_stream", fake_check(False, "Status 404"))
    env.client.post("/api/test", json={"id": ZDF})
    env.client.post("/api/playlist", json={"url": "http://pl/"})
    assert chans(env)[ZDF]["offline"] is True


# ---- Batch
def make_batch(handler, **kw):
    saved = []
    async def go(chs):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            b = BatchTest(client, saved.extend, pause=0, **kw)
            b.start(chs)
            await b.wait()
            return b
    return go, saved


def channels(n):
    return [Channel(id=f"c{i}", name=f"S{i}", url=f"http://up.example/{i}/index.m3u8") for i in range(n)]


def handler_ok_except(bad):
    def handler(req):
        i = req.url.path.split("/")[1]
        if i in bad:
            return httpx.Response(404)
        if req.url.path.endswith(".m3u8"):
            return httpx.Response(200, content=b"#EXTM3U\n#EXTINF:4,\nseg.ts\n")
        return httpx.Response(200, content=TS)
    return handler


def test_batch_tests_every_channel_once_and_reports_changes():
    go, saved = make_batch(handler_ok_except({"1", "3"}), flush_every=2)
    b = asyncio.run(go(channels(5)))
    assert (b.running, b.total, b.done, b.ok, b.offline) == (False, 5, 5, 3, 2)
    assert sorted(i for i, ok, *_ in saved if not ok) == ["c1", "c3"] and len(saved) == 5  # alles gespeichert
    st = b.status(since=3)
    assert st["next"] == 5 and len(st["changes"]) == 2
    assert b.status(since=999)["changes"] == [] and b.status(since=-5)["next"] == 5


def test_batch_runs_few_at_a_time():
    live = {"now": 0, "max": 0}

    async def handler(req):
        live["now"] += 1
        live["max"] = max(live["max"], live["now"])
        await asyncio.sleep(0.02)
        live["now"] -= 1
        return httpx.Response(404)

    go, _ = make_batch(handler, concurrency=3, per_host=99)
    asyncio.run(go(channels(12)))
    assert live["max"] == 3


def test_batch_can_be_stopped_and_keeps_results():
    async def handler(req):
        await asyncio.sleep(0.05)
        return httpx.Response(404)

    async def go():
        saved = []
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            b = BatchTest(client, saved.extend, concurrency=1, pause=0)
            b.start(channels(50))
            await asyncio.sleep(0.2)
            b.stop()
            await b.wait()
            return b, saved

    b, saved = asyncio.run(go())
    assert not b.running and 0 < b.done < 50 and len(saved) == b.done  # bisherige Ergebnisse gespeichert


def test_batch_refuses_a_second_start_while_running():
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(404))) as client:
            b = BatchTest(client, lambda r: None, pause=0.05)
            b.start(channels(3))
            try:
                b.start(channels(1))
            except RuntimeError as e:
                b.stop()
                await b.wait()
                return str(e)
    assert asyncio.run(go()) == "Test läuft bereits"


def test_testrun_api_runs_in_background_and_marks_offline(env, monkeypatch):
    monkeypatch.setattr("app.streamtest.check_stream", fake_check(False, "Status 404"))
    with env.client as c:
        r = c.post("/api/testrun", json={"ids": [ZDF, FR, ZDF, "unbekannt"]})
        assert r.status_code == 202 and r.json()["total"] == 2  # doppelte und unbekannte Ids entfallen
        for _ in range(100):
            st = c.get("/api/testrun").json()
            if not st["running"]:
                break
            import time
            time.sleep(0.05)
        assert not st["running"] and st["done"] == 2 and st["offline"] == 2
        assert {x["id"] for x in c.get("/api/testrun?since=0").json()["changes"]} == {ZDF, FR}
        assert c.get("/api/testrun?since=2").json()["changes"] == []
        got = {x["id"]: x for x in c.get("/api/channels").json()}
        assert got[ZDF]["offline"] and got[FR]["offline"]


def test_testrun_api_validates(env):
    assert env.client.post("/api/testrun", json={"ids": []}).status_code == 400
    assert env.client.post("/api/testrun", json={"ids": ["unbekannt"]}).status_code == 400
    st = env.client.get("/api/testrun").json()
    assert st["running"] is False and st["total"] == 0 and st["changes"] == []
    assert env.client.post("/api/testrun/stop").status_code == 200


def batch_of(handler, channels, **kw):
    async def t():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            saved = []
            b = BatchTest(client, saved.extend, flush_every=1, **kw)
            b.start(channels)
            await b.wait()
            return b, saved
    return asyncio.run(t())


def many(host, n, start=0):
    return [Channel(f"{i + start:012x}", f"S{i}", f"http://{host}/{i}.m3u8") for i in range(n)]


def test_one_server_never_gets_more_than_its_share():
    running, peak = {}, {}

    async def handler(req):
        host = req.url.host
        running[host] = running.get(host, 0) + 1
        peak[host] = max(peak.get(host, 0), running[host])
        await asyncio.sleep(0.005)
        running[host] -= 1
        return httpx.Response(404)

    b, _ = batch_of(handler, many("gross", 12) + many("klein", 3, 50))
    assert b.done == 15 and peak["gross"] == 2


def test_other_servers_are_not_held_up_by_a_big_one():
    seen = []

    async def handler(req):
        seen.append(req.url.host)
        await asyncio.sleep(0.005)
        return httpx.Response(404)

    batch_of(handler, many("gross", 30) + many("klein", 2, 50))
    assert seen.index("klein") < 6


def test_a_dead_server_is_skipped_after_a_few_failures():
    calls = []

    def handler(req):
        calls.append(req.url.host)
        raise httpx.ConnectError("weg")

    b, saved = batch_of(handler, many("tot", 40))
    assert b.done == 40 and b.offline == 40 and len(calls) <= DEAD_AFTER + 2
    assert sum(1 for r in saved if r[2] == SKIPPED) >= 35


def test_a_server_that_answered_once_is_never_skipped():
    calls = []

    def handler(req):
        calls.append(req.url.path)
        if req.url.path == "/0.m3u8":
            return httpx.Response(200, content=b"#EXTM3U\n#EXTINF:4,\nseg.ts\n")
        if req.url.path.endswith(".ts"):
            return httpx.Response(200, content=b"\x47" + bytes(187) + b"\x47" + bytes(187))
        raise httpx.ConnectError("weg")

    b, saved = batch_of(handler, many("wackel", 8), per_host=1)
    assert not [r for r in saved if r[2] == SKIPPED]
    assert b.ok == 1 and b.offline == 7


def test_the_skip_text_is_translated():
    assert logsetup.english(SKIPPED) == "Server not responding (skipped in the test)"
