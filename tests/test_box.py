import pytest

import config
from app.proxy import is_local_target
from app.playlist import Channel
from tests.conftest import ZDF


def test_cast_status_reports_channel_id_from_play(env):
    r = env.client.post("/api/cast/play", json={"id": ZDF})
    assert r.status_code == 200
    st = env.client.get("/api/cast/status").json()
    assert st["channel_id"] == ZDF
    env.client.post("/api/cast/stop")
    assert env.client.get("/api/cast/status").json()["channel_id"] is None


def test_devices_lists_what_is_found_and_which_one_is_chosen(env):
    r = env.client.get("/api/cast/devices").json()
    assert r["devices"][0]["name"] == "Xiaomi TV-Box" and r["host"] == env.caster.host


def test_search_failure_is_a_readable_502(env):
    env.caster.fail = "kein mDNS"
    r = env.client.get("/api/cast/devices")
    assert r.status_code == 502 and "kein mDNS" in r.json()["detail"]


def test_choosing_a_box_is_applied_and_remembered(env):
    r = env.client.post("/api/cast/device", json={"host": " 10.0.0.9 ", "name": "Wohnzimmer"})
    assert r.json() == {"ok": True, "host": "10.0.0.9", "name": "Wohnzimmer"}
    assert (env.caster.host, env.caster.name) == ("10.0.0.9", "Wohnzimmer")
    assert env.client.get("/api/help").json()["cast"]["name"] == "Wohnzimmer"


def test_state_tells_whether_ffmpeg_exists(env):
    assert env.client.get("/api/state").json()["ffmpeg_ok"] in (True, False)


def test_defaults_do_not_point_at_anybody_s_box():
    s = config.Settings()
    assert s.cast_host == "" and s.cast_name == ""


def test_bad_port_variable_gives_a_plain_message(monkeypatch):
    monkeypatch.setenv("IPTV_PORT", "abc")
    with pytest.raises(SystemExit, match="IPTV_PORT"):
        config.load_settings()
    monkeypatch.setenv("IPTV_PORT", "70000")
    with pytest.raises(SystemExit):
        config.load_settings()


def ch(url):
    return Channel(id="a" * 12, name="x", url=url, logo="", group="", country="")


@pytest.mark.parametrize("url", ["http://127.0.0.1:32400/x", "http://localhost/x", "http://[::1]/x",
                                 "http://0.0.0.0:80/", "http://169.254.169.254/latest"])
def test_proxy_refuses_services_on_this_pc(url):
    assert is_local_target(url, ch("http://example.com/a.m3u8"))


def test_proxy_allows_normal_and_lan_sources():
    assert not is_local_target("https://cdn.example.com/a.ts", ch("http://example.com/a.m3u8"))
    assert not is_local_target("http://192.168.1.20:4022/udp/239.0.0.1:1234", None)


def test_proxy_allows_the_channel_s_own_local_source_only():
    own = ch("http://127.0.0.1:4022/udp/239.0.0.1:1234")
    assert not is_local_target("http://127.0.0.1:4022/udp/x", own)
    assert is_local_target("http://127.0.0.1:32400/x", own)


def test_proxy_route_returns_403_for_local_targets(env):
    r = env.client.get("/p", params={"u": "http://127.0.0.1:9/x"})
    assert r.status_code == 403
