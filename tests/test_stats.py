"""Dashboard: Zähler, Obergrenzen, API."""
import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import stats as st


class FakePs:
    Error = Exception

    def __init__(self):
        self.rx = 0

    def net_io_counters(self, pernic=True):
        return {"WLAN": SimpleNamespace(bytes_recv=self.rx), "Loopback Pseudo-Interface 1": SimpleNamespace(bytes_recv=10**12)}

    def cpu_percent(self, _):
        return 12.5

    def Process(self):
        return SimpleNamespace(children=lambda recursive: [], memory_info=lambda: SimpleNamespace(rss=50_000_000))

    def virtual_memory(self):
        return SimpleNamespace(used=4e9, total=8e9, percent=50)


def rig():
    t = [0.0]
    meter = st.Meter(None)
    s = st.Stats(meter, clock=lambda: t[0], psutil_mod=FakePs(), gpu=lambda: {"util": 3.0, "encoder": 1.0, "mem_used": 1, "mem_total": 2, "name": "x"})
    return s, meter, t


def http(path, ip="10.0.0.2", agent=b"Mozilla Android", query=b""):
    return {"type": "http", "path": path, "query_string": query, "client": (ip, 1), "headers": [(b"user-agent", agent)]}


def serve(meter, scope, n=1000):
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200})
        await send({"type": "http.response.body", "body": bytes(n)})

    async def send(message):
        pass

    meter.app = app
    asyncio.run(meter(scope, None, send))


def test_bytes_are_counted_per_channel_and_device():
    _, m, _ = rig()
    serve(m, http("/tx/81dc8394760a-x/seg1.ts"))
    serve(m, http("/p", query=b"u=a&c=81dc8394760a"), 500)
    serve(m, http("/api/state", ip="10.0.0.3", agent=b"Plex"), 10)
    assert m.sent == 1510 and m.channels == {"81dc8394760a": 1500}
    assert m.clients["10.0.0.2"]["bytes"] == 1500 and m.clients["10.0.0.2"]["kind"] == "android" and m.clients["10.0.0.3"]["kind"] == "plex"


def test_the_plex_tuner_path_maps_to_its_channel():
    m = st.Meter(None, lambda num: "a" * 12 if num == 7 else None)
    serve(m, http("/auto/v7"))
    assert m.channels == {"a" * 12: 1000}


def test_devices_are_capped_and_the_oldest_go_first():
    _, m, _ = rig()
    for i in range(st.MAX_CLIENTS + 20):
        serve(m, http("/x", ip=f"10.0.1.{i}"), 1)
    assert len(m.clients) == st.MAX_CLIENTS and "10.0.1.0" not in m.clients


def test_history_never_grows_past_its_limit():
    s, m, t = rig()
    for _ in range(st.POINTS + 50):
        t[0] += st.STEP
        s.sample(1)
    assert all(len(v) == st.POINTS for v in s.series.values())


def test_rates_are_megabit_and_silent_channels_are_forgotten():
    s, m, t = rig()
    s.sample(0)
    m.sent += 3_000_000
    m.channels["c" * 12] = 3_000_000
    s.ps.rx = 1_500_000
    t[0] += 3
    s.sample(1)
    assert s.series["out"][-1] == 8.0 and s.series["in"][-1] == 4.0 and s.rates == {"c" * 12: 8.0}
    t[0] += 3
    s.sample(1)
    assert not s.rates and not m.channels


def test_expensive_numbers_are_only_read_while_someone_looks():
    s, m, t = rig()
    calls = []
    s.read_gpu = lambda: calls.append(1) or {"util": 1.0}
    s.sample(0)
    t[0] += 3
    s.sample(0)
    assert not calls and s.series["gpu"][-1] is None and s.series["ram"][-1] is None
    s.viewed = t[0]
    t[0] += 3
    s.sample(0)
    assert calls and s.series["ram"][-1] == 50.0


def test_a_pc_without_nvidia_is_asked_once():
    s, m, t = rig()
    calls = []
    s.read_gpu = lambda: calls.append(1)
    s.viewed = 1e9
    for _ in range(4):
        t[0] += 3
        s.sample(0)
    assert len(calls) == 1


def test_devices_merge_by_address():
    s, m, t = rig()
    serve(m, http("/x", ip="10.0.0.9"))
    s.neighbors = [{"ip": "10.0.0.9", "mac": "AA-BB", "iface": "WLAN", "random_mac": True}, {"ip": "10.0.0.5", "mac": "CC", "iface": "WLAN", "random_mac": False}]
    s.cast = [{"name": "Box", "host": "10.0.0.5", "model": "MiTV"}]
    rows = {r["ip"]: r for r in s.devices()}
    assert rows["10.0.0.9"]["connected"] and rows["10.0.0.9"]["mac"] == "AA-BB" and rows["10.0.0.9"]["kind"] == "android"
    assert rows["10.0.0.5"]["name"] == "Box" and rows["10.0.0.5"]["cast"] and not rows["10.0.0.5"]["connected"]


def test_neighbors_are_read_without_broadcast_entries():
    out = b'[{"IPAddress":"10.0.0.2","LinkLayerAddress":"42-40-95-7B-64-1C","InterfaceAlias":"WLAN"},{"IPAddress":"10.0.0.255","LinkLayerAddress":"FF-FF-FF-FF-FF-FF","InterfaceAlias":"WLAN"}]'
    rows = st.read_neighbors(lambda *a, **k: SimpleNamespace(stdout=out))
    assert [r["ip"] for r in rows] == ["10.0.0.2"] and rows[0]["random_mac"] is True


def test_gpu_failure_is_none():
    assert st.read_gpu(lambda *a, **k: (_ for _ in ()).throw(OSError())) is None


def test_the_api_answers_and_hides_devices_from_other_machines(env):
    r = env.client.get("/api/dashboard").json()
    assert r["this_pc"] is True and set(st.SERIES) == set(r["series"]) and r["points"] == st.POINTS
    far = TestClient(env.client.app, client=("203.0.113.9", 5000)).get("/api/dashboard").json()
    assert far["this_pc"] is False and far["devices"] == []


def test_a_running_stream_appears_with_its_channel(env):
    env.client.get("/api/channels")
    assert env.client.get("/api/dashboard").json()["streams"] == []
