from app.playlist import channel_id
from tests.conftest import FR, ZDF


def test_index_served(env):
    r = env.client.get("/")
    assert r.status_code == 200 and "IPTV Cast" in r.text


def test_channels_list(env):
    chans = env.client.get("/api/channels").json()
    zdf = next(c for c in chans if c["id"] == ZDF)
    assert zdf == {"id": ZDF, "name": "ZDF", "original": "ZDF", "logo": "http://l/zdf.png",
                   "group": "General", "country": "de", "favorite": False, "renamed": False,
                   "fav_pos": None}
    assert len(chans) == 3


def test_favorite_and_rename_and_reset(env):
    env.client.post("/api/favorite", json={"id": ZDF, "on": True})
    env.client.post("/api/rename", json={"id": ZDF, "name": "Zweites"})
    zdf = next(c for c in env.client.get("/api/channels").json() if c["id"] == ZDF)
    assert zdf["favorite"] is True and zdf["name"] == "Zweites"
    assert zdf["original"] == "ZDF" and zdf["renamed"] is True
    env.client.post("/api/rename", json={"id": ZDF, "name": ""})
    zdf = next(c for c in env.client.get("/api/channels").json() if c["id"] == ZDF)
    assert zdf["name"] == "ZDF" and zdf["renamed"] is False


def test_favorites_have_positions_and_can_be_reordered(env):
    cnn = channel_id("http://up.example/cnn/index.m3u8")
    for cid in (ZDF, FR, cnn):
        env.client.post("/api/favorite", json={"id": cid, "on": True})

    def pos():
        return {c["id"]: c["fav_pos"] for c in env.client.get("/api/channels").json()}

    assert pos() == {ZDF: 0, FR: 1, cnn: 2}
    r = env.client.post("/api/favorites/order", json={"ids": [cnn, ZDF, "unbekannt"]})
    assert r.status_code == 200
    assert pos() == {cnn: 0, ZDF: 1, FR: 2}
    env.client.post("/api/favorite", json={"id": ZDF, "on": False})
    assert pos() == {cnn: 0, ZDF: None, FR: 1}


def test_unknown_channel_is_404(env):
    assert env.client.post("/api/favorite", json={"id": "nope", "on": True}).status_code == 404


def test_state(env):
    s = env.client.get("/api/state").json()
    assert s["countries"] == ["de", "fr", "us"]
    assert s["groups"] == ["General", "News"]
    assert [e["id"] for e in s["encoders"]] == ["nvenc", "cpu"]
    assert s["playlist"]["count"] == 3
    assert s["defaults"] == {"mode": "passthrough", "encoder": "nvenc"}


def test_stream_passthrough_rewrites_playlist(env):
    r = env.client.get(f"/stream/{ZDF}.m3u8")
    assert r.status_code == 200
    assert f"/p?u=http%3A%2F%2Fup.example%2Fzdf%2Fseg1.ts&c={ZDF}" in r.text


def test_p_uses_channel_headers(env):
    url = "http%3A%2F%2Fup.example%2Ffr%2Fseg1.ts"
    r = env.client.get(f"/p?u={url}&c={FR}")
    assert r.content == b"TSDATA"
    assert env.seen[-1].headers["user-agent"] == "UA/9"


def test_streams_send_cors_headers_for_cast_receiver(env):
    # Der Cast-Receiver ist eine Web-App und liest Antworten nur mit CORS-Header.
    h = {"Origin": "https://receiver.example"}
    r = env.client.get(f"/stream/{ZDF}.m3u8", headers=h)
    assert r.headers["access-control-allow-origin"] == "*"
    url = "http%3A%2F%2Fup.example%2Ffr%2Fseg1.ts"
    assert env.client.get(f"/p?u={url}&c={FR}", headers=h).headers["access-control-allow-origin"] == "*"


def test_p_rejects_non_http(env):
    assert env.client.get("/p?u=file%3A%2F%2F%2Fc%3A%2Fx").status_code == 400


def test_playback_default_prefers_best_encoder(env):
    assert env.client.get(f"/api/playback/{ZDF}").json() == {"mode": "passthrough", "encoder": "nvenc"}


def test_transcode_mode_serves_rewritten_playlist(env):
    r = env.client.post("/api/playback", json={"id": ZDF, "mode": "transcode", "encoder": "cpu"})
    assert r.status_code == 200
    r = env.client.get(f"/stream/{ZDF}.m3u8")
    assert f"/tx/{ZDF}/seg00000.ts" in r.text
    assert env.tx.started == [(ZDF, "cpu")]


def test_unavailable_encoder_rejected(env):
    r = env.client.post("/api/playback", json={"id": ZDF, "mode": "transcode", "encoder": "amf"})
    assert r.status_code == 400


def test_invalid_mode_rejected(env):
    assert env.client.post("/api/playback", json={"id": ZDF, "mode": "x"}).status_code == 400


def test_as_default_sets_global(env):
    env.client.post("/api/playback", json={"id": ZDF, "mode": "transcode", "encoder": "cpu", "as_default": True})
    assert env.client.get(f"/api/playback/{FR}").json() == {"mode": "transcode", "encoder": "cpu"}


def test_dead_ffmpeg_gives_502_with_log(env):
    env.client.post("/api/playback", json={"id": ZDF, "mode": "transcode", "encoder": "cpu"})
    env.tx.playlist, env.tx.alive = None, False
    r = env.client.get(f"/stream/{ZDF}.m3u8")
    assert r.status_code == 502 and "boom" in r.json()["detail"]


def test_tx_file_bad_name_is_404(env):
    assert env.client.get(f"/tx/{ZDF}/..%5Csecret").status_code == 404
    assert env.client.get(f"/tx/{ZDF}/missing.ts").status_code == 404


def test_cast_play_uses_pc_ip_in_box_subnet(env, monkeypatch):
    monkeypatch.setattr("app.netutil.local_ifaces", lambda: [("10.29.153.9", "255.255.255.0"),
                                                          ("192.168.137.1", "255.255.255.0")])
    r = env.client.post("/api/cast/play", json={"id": ZDF})
    assert r.status_code == 200
    url, title, ctype = env.caster.calls[0]
    assert url == f"http://192.168.137.1:8200/stream/{ZDF}.m3u8?t=box"
    assert title == "ZDF" and ctype == "application/x-mpegURL"


def test_cast_play_error_is_502(env, monkeypatch):
    monkeypatch.setattr("app.netutil.local_ifaces", lambda: [("192.168.137.1", "255.255.255.0")])
    env.caster.fail = "TV-Box nicht erreichbar"
    r = env.client.post("/api/cast/play", json={"id": ZDF})
    assert r.status_code == 502 and "nicht erreichbar" in r.json()["detail"]


def test_cast_status_stop_volume(env):
    assert env.client.get("/api/cast/status").json()["online"] is True
    assert env.client.post("/api/cast/stop").status_code == 200
    assert env.client.post("/api/cast/volume", json={"level": 0.3}).status_code == 200
    assert env.caster.calls == ["stop", ("vol", 0.3)]


def test_set_playlist_url_validates(env):
    assert env.client.post("/api/playlist", json={"url": "ftp://x"}).status_code == 400
