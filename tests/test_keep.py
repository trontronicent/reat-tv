"""Ein Wechsel der Playlist darf weder Favoriten noch laufende Streams betreffen."""
from app.playlist import channel_id
from tests.conftest import FR, ZDF

OTHER = '''#EXTM3U
#EXTINF:-1 tvg-id="N.de@SD" group-title="News",Neu
http://new.example/n/index.m3u8
'''
NEU = channel_id("http://new.example/n/index.m3u8")


def swap_list(env, text=OTHER):
    env.lists["text"] = text
    r = env.client.post("/api/playlist", json={"url": "http://other.example/list.m3u"})
    assert r.status_code == 200


def chans(env):
    return {c["id"]: c for c in env.client.get("/api/channels").json()}


def test_favorites_survive_a_playlist_change(env):
    env.client.post("/api/favorite", json={"id": ZDF, "on": True})
    env.client.post("/api/favorite", json={"id": FR, "on": True})
    swap_list(env)
    c = chans(env)
    assert set(c) == {NEU, ZDF, FR}
    assert c[ZDF]["favorite"] and c[ZDF]["kept"] and c[ZDF]["name"] == "ZDF" and c[ZDF]["logo"] == "http://l/zdf.png"
    assert c[ZDF]["fav_pos"] == 0 and c[FR]["fav_pos"] == 1
    assert "kept" not in c[NEU]


def test_kept_favorites_stay_playable_and_keep_their_headers(env):
    env.client.post("/api/favorite", json={"id": FR, "on": True})
    swap_list(env)
    assert env.client.get(f"/stream/{FR}.m3u8").status_code == 200
    assert env.seen[-1].headers["user-agent"] == "UA/9"  # Sender-Eigenschaften stammen aus dem Snapshot


def test_kept_favorite_can_be_removed_and_is_then_gone(env):
    env.client.post("/api/favorite", json={"id": ZDF, "on": True})
    swap_list(env)
    assert env.client.post("/api/favorite", json={"id": ZDF, "on": False}).status_code == 200
    assert ZDF not in chans(env)
    assert env.client.get(f"/stream/{ZDF}.m3u8").status_code == 404


def test_rename_and_order_survive_a_playlist_change(env):
    env.client.post("/api/favorite", json={"id": ZDF, "on": True})
    env.client.post("/api/rename", json={"id": ZDF, "name": "Zweites"})
    swap_list(env)
    assert chans(env)[ZDF]["name"] == "Zweites"


def test_returning_to_the_old_list_merges_without_duplicates(env):
    env.client.post("/api/favorite", json={"id": ZDF, "on": True})
    swap_list(env)
    from tests.conftest import SAMPLE
    swap_list(env, SAMPLE)
    c = env.client.get("/api/channels").json()
    assert [x["id"] for x in c].count(ZDF) == 1
    assert "kept" not in next(x for x in c if x["id"] == ZDF)


def test_favorites_are_refreshed_from_the_new_list(env):
    env.client.post("/api/favorite", json={"id": ZDF, "on": True})
    from tests.conftest import SAMPLE
    swap_list(env, SAMPLE.replace("zdf.png", "zdf2.png"))
    swap_list(env)  # ZDF fehlt jetzt: der Snapshot hat das neue Logo
    assert chans(env)[ZDF]["logo"] == "http://l/zdf2.png"


def test_running_stream_survives_a_playlist_change(env):
    # läuft ein Sender, der in der neuen Liste fehlt und kein Favorit ist, muss er weiter abrufbar bleiben
    assert env.client.get(f"/stream/{FR}.m3u8").status_code == 200
    swap_list(env)
    assert env.client.get(f"/stream/{FR}.m3u8").status_code == 200
    r = env.client.get(f"/p?u=http%3A%2F%2Fup.example%2Ffr%2Fseg1.ts&c={FR}")
    assert r.content == b"TSDATA"
    assert env.seen[-1].headers["user-agent"] == "UA/9"
    assert chans(env)[FR]["kept"] is True


def test_stream_that_never_ran_is_gone_after_a_playlist_change(env):
    swap_list(env)
    assert env.client.get(f"/stream/{ZDF}.m3u8").status_code == 404
    assert ZDF not in chans(env)


def test_idle_stream_is_forgotten_after_the_ttl(env, monkeypatch):
    import app.channels as m
    assert env.client.get(f"/stream/{FR}.m3u8").status_code == 200
    swap_list(env)
    monkeypatch.setattr(m, "ACTIVE_TTL", 0)
    assert env.client.get(f"/stream/{FR}.m3u8").status_code == 404
    assert FR not in chans(env)


DASH_LIST = '''#EXTM3U
#EXTINF:-1 tvg-id="vox.de",VOX HD
https://cdn.example/live/vox/browser-dash/vox.mpd
'''
VOX = channel_id("https://cdn.example/live/vox/browser-dash/vox.mpd")


def test_dash_channel_is_always_transcoded_for_the_browser(env):
    swap_list(env, DASH_LIST)
    pb = env.client.get(f"/api/playback/{VOX}").json()
    assert pb["mode"] == "transcode" and pb["forced"] == "dash" and pb["encoder"] == "nvenc"
    # auch ein ausdrücklich gesetzter Durchleit-Modus ändert daran nichts
    env.client.post("/api/playback", json={"id": VOX, "mode": "passthrough"})
    r = env.client.get(f"/stream/{VOX}.m3u8")
    assert r.status_code == 200 and f"/tx/{VOX}/seg00000.ts" in r.text
    assert env.tx.started == [(VOX, "nvenc")]
    assert all(q.url.path != "/live/vox/browser-dash/vox.mpd" for q in env.seen)  # nie roh durchgereicht


def test_dash_channel_is_cast_as_hls_without_probing_the_source(env, monkeypatch):
    monkeypatch.setattr("app.netutil.local_ifaces", lambda: [("192.168.137.1", "255.255.255.0")])
    swap_list(env, DASH_LIST)
    r = env.client.post("/api/cast/play", json={"id": VOX})
    assert r.status_code == 200
    url, _title, ctype = env.caster.calls[0]
    assert url.endswith(f"/stream/{VOX}.m3u8?t=box") and ctype == "application/x-mpegURL"
    assert env.seen == []  # die Quelle wurde nicht angefasst, ffmpeg holt sie selbst


def test_normal_channels_do_not_report_forced_mode(env):
    assert "forced" not in env.client.get(f"/api/playback/{ZDF}").json()


def test_failed_playlist_load_changes_nothing(env):
    env.client.post("/api/favorite", json={"id": ZDF, "on": True})
    env.lists["text"] = "kaputt"
    assert env.client.post("/api/playlist", json={"url": "http://bad.example/"}).status_code == 502
    c = chans(env)
    assert set(c) == {ZDF, FR, channel_id("http://up.example/cnn/index.m3u8")}
    assert "kept" not in c[ZDF]
