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


def test_cast_optimize_enables_smooth_hls_and_recasts(env):
    from app.transcode import hls_args
    assert "-flags" in hls_args("x") and "+cgop" in hls_args("x")
    assert "4" in hls_args("x", hls_time=4)

    r = env.client.post("/api/cast/optimize", json={"id": ZDF})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert env.tx.hls_time == 4
    assert env.store.get_setting("cast_smooth") is True
    assert env.client.get("/api/cast/status").json()["smooth"] is True
    assert len(env.caster.calls) == 1


def test_cast_profiles_and_xiaomi_auto_detection(env):
    from app.cast import is_xiaomi_box
    from app.transcode import hls_args, rewrite_tx_playlist

    assert is_xiaomi_box("Xiaomi TV-Box")
    assert is_xiaomi_box("Wohnzimmer", manufacturer="Xiaomi", model="MiBOX4")
    assert not is_xiaomi_box("Chromecast Ultra", manufacturer="Google", model="Chromecast Ultra")

    # Standard-Fallback bei unbekannter Box im Auto-Modus
    env.caster.name = "Chromecast"
    st = env.client.get("/api/cast/status").json()
    assert st["profile"] == "auto" and st["effective_profile"] == "standard"

    # Wird eine Xiaomi-Box erkannt, schaltet Auto automatisch auf fMP4
    env.caster.manufacturer = "Xiaomi"
    assert env.client.get("/api/cast/status").json()["effective_profile"] == "fmp4"

    # Manuelles Profil überschreibt Auto-Erkennung
    r = env.client.post("/api/cast/profile", json={"mode": "standard"})
    assert r.status_code == 200 and r.json()["effective_profile"] == "standard"
    assert env.client.post("/api/cast/profile", json={"mode": "fmp4"}).json()["effective_profile"] == "fmp4"

    # fMP4 HLS args & playlist rewriting inkl. #EXT-X-MAP
    args = hls_args("x", fmt="fmp4")
    assert "-hls_segment_type" in args and "fmp4" in args and "init.mp4" in args
    m3u8 = '#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\n#EXTINF:2.0,\nseg00000.m4s\n'
    rewritten = rewrite_tx_playlist(m3u8, "abc-fmp4")
    assert 'URI="/tx/abc-fmp4/init.mp4"' in rewritten and "/tx/abc-fmp4/seg00000.m4s" in rewritten


def test_box_with_fmp4_gets_split_audio_video_master_playlist(env):
    # Muxed fMP4 lands in one MSE SourceBuffer on the Cast receiver ('sequence' mode): gaps, a seek every ~3 s.
    env.client.post("/api/cast/profile", json={"mode": "fmp4"})
    env.tx.playlist = "#EXTM3U\n" + "".join(f"#EXTINF:2,\nseg0_{i:05d}.m4s\n" for i in range(3))
    env.tx.master = ('#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="group_aud",NAME="a",URI="media1.m3u8"\n'
                     '#EXT-X-STREAM-INF:BANDWIDTH=1,AUDIO="group_aud"\nmedia0.m3u8\n')
    r = env.client.get(f"/stream/{ZDF}.m3u8?t=box")
    assert r.status_code == 200, r.text
    assert env.tx.fmts[-1] == "fmp4split"
    assert "#EXT-X-STREAM-INF" in r.text and 'URI="/tx/' in r.text and "/media0.m3u8" in r.text


def test_split_falls_back_to_muxed_fmp4_for_channels_known_without_audio(env):
    env.client.post("/api/cast/profile", json={"mode": "fmp4"})
    env.tx.playlist = "#EXTM3U\n" + "".join(f"#EXTINF:2,\nseg{i:05d}.m4s\n" for i in range(3))
    env.store._info[ZDF] = {"vc": "H.264", "stab": {"cat": "top"}}          # probed: video only
    assert env.client.get(f"/stream/{ZDF}.m3u8?t=box").status_code == 200
    assert env.tx.fmts[-1] == "fmp4"
    env.store._info[ZDF] = {"stab": {"cat": "top"}}                         # only the stability grading: assume audio
    env.client.get(f"/stream/{ZDF}.m3u8?t=box")
    assert env.tx.fmts[-1] == "fmp4split"
