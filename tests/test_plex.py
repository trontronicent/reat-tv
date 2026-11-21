"""Reat TV als virtueller Plex-Tuner (HDHomeRun-Protokoll)."""
import xml.etree.ElementTree as ET

import app.plex as plex
from app.playlist import Channel, channel_id
from app.transcode import build_ts_cmd
from app.xmltv import Programme
from tests.conftest import FR, NOW, ZDF

CNN = channel_id("http://up.example/cnn/index.m3u8")


def fav(env, *ids):
    for cid in ids:
        env.client.post("/api/favorite", json={"id": cid, "on": True})


def lineup(env):
    return env.client.get("/lineup.json").json()


# ---- Gerät
def test_discover_describes_a_tuner(env):
    d = env.client.get("/discover.json").json()
    assert d["FriendlyName"] == "Reat TV" and d["TunerCount"] == plex.TUNERS
    assert d["BaseURL"] == "http://testserver" and d["LineupURL"] == "http://testserver/lineup.json"
    assert len(d["DeviceID"]) == 8 and int(d["DeviceID"], 16) >= 0
    assert env.client.get("/discover.json").json()["DeviceID"] == d["DeviceID"]  # stabil


def test_status_scan_and_device_xml(env):
    assert env.client.get("/lineup_status.json").json()["ScanInProgress"] == 0
    assert env.client.post("/lineup.post?scan=start").status_code == 200
    assert env.client.get("/lineup.post?scan=start").status_code == 200
    x = env.client.get("/device.xml")
    assert x.status_code == 200 and "Reat TV" in x.text and "<URLBase>http://testserver</URLBase>" in x.text
    ET.fromstring(x.text)


# ---- Senderliste
def test_lineup_is_the_favorites_with_the_reat_tv_tag(env):
    assert lineup(env) == []
    fav(env, ZDF, FR)
    got = lineup(env)
    assert [(c["GuideNumber"], c["GuideName"]) for c in got] == [("1", "ZDF [Reat TV]"), ("2", "France X [Reat TV]")]
    assert got[0]["URL"] == "http://testserver/auto/v1"


def test_lineup_uses_renamed_names_and_never_doubles_the_tag(env):
    fav(env, ZDF, FR)
    env.client.post("/api/rename", json={"id": ZDF, "name": "Zweites"})
    env.client.post("/api/rename", json={"id": FR, "name": "Fr [Reat TV]"})
    assert [c["GuideName"] for c in lineup(env)] == ["Zweites [Reat TV]", "Fr [Reat TV]"]


def test_numbers_are_stable_when_favorites_are_reordered_or_removed(env):
    fav(env, ZDF, FR)
    assert {c["GuideName"]: c["GuideNumber"] for c in lineup(env)} == {"ZDF [Reat TV]": "1", "France X [Reat TV]": "2"}
    env.client.post("/api/favorites/order", json={"ids": [FR, ZDF]})  # Plex hat die Nummern schon gesehen
    assert {c["GuideName"]: c["GuideNumber"] for c in lineup(env)} == {"ZDF [Reat TV]": "1", "France X [Reat TV]": "2"}
    env.client.post("/api/favorite", json={"id": ZDF, "on": False})
    fav(env, CNN)
    # ZDF fällt weg, CNN bekommt eine neue Nummer; die Nummer von FR bleibt, auch wenn ZDF später zurückkommt
    assert {c["GuideName"]: c["GuideNumber"] for c in lineup(env)} == {"France X [Reat TV]": "2", "CNN [Reat TV]": "3"}
    fav(env, ZDF)
    assert {c["GuideName"]: c["GuideNumber"] for c in lineup(env)}["ZDF [Reat TV]"] == "1"


def test_lineup_keeps_favorites_that_a_new_playlist_does_not_contain(env):
    fav(env, ZDF)
    env.lists["text"] = '#EXTM3U\n#EXTINF:-1,Neu\nhttp://new.example/n.m3u8\n'
    env.client.post("/api/playlist", json={"url": "http://other.example/l.m3u"})
    assert [c["GuideName"] for c in lineup(env)] == ["ZDF [Reat TV]"]


def test_api_plex_reports_channels_and_tuners(env):
    fav(env, ZDF)
    assert env.client.get("/api/plex").json() == {"channels": 1, "tuners": plex.TUNERS, "busy": 0, "tag": "[Reat TV]",
                                                  "playing": [], "streams": {}}


# ---- XMLTV
def seed_epg(env):
    env.epg.db.replace_source("pluto", {ZDF: "Z1"}, [
        Programme("Z1", NOW - 600, NOW + 1200, "Heute Show & Co", "Satire <hart>\x07", "Show"),
        Programme("Z1", NOW + 1200, NOW + 3600, "Nachrichten"),
        Programme("Z1", NOW + 10 * 86400, NOW + 10 * 86400 + 60, "Zu weit weg"),
    ])


def test_xmltv_has_one_channel_per_favorite_with_number_ids_and_tagged_names(env):
    fav(env, ZDF, FR)
    seed_epg(env)
    r = env.client.get("/plex/xmltv.xml")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/xml")
    root = ET.fromstring(r.content)
    chans = {c.get("id"): [d.text for d in c.findall("display-name")] for c in root.findall("channel")}
    assert chans == {"1": ["ZDF [Reat TV]"], "2": ["France X [Reat TV]"]}  # genau ein Name: Plex zeigt "<Nr> <Name>"
    assert root.find("channel[@id='1']/icon").get("src").startswith("http://testserver/plex/logo/1.png?v=")
    progs = root.findall("programme")
    assert [(p.get("channel"), p.find("title").text) for p in progs] == [("1", "Heute Show & Co"), ("1", "Nachrichten")]
    first = progs[0]
    assert first.get("start").endswith(" +0000")
    assert first.find("desc").text == "Satire <hart>"       # Steuerzeichen entfernt, Sonderzeichen korrekt maskiert
    assert first.find("category").text == "Show"


def test_xmltv_times_are_utc_with_the_right_instant(env):
    fav(env, ZDF)
    seed_epg(env)
    p = ET.fromstring(env.client.get("/plex/xmltv.xml").content).find("programme")
    from datetime import datetime, timezone
    assert datetime.strptime(p.get("start"), "%Y%m%d%H%M%S %z").timestamp() == NOW - 600
    assert datetime.strptime(p.get("stop"), "%Y%m%d%H%M%S %z").timestamp() == NOW + 1200


def test_xmltv_without_favorites_is_valid_and_empty(env):
    root = ET.fromstring(env.client.get("/plex/xmltv.xml").content)
    assert root.tag == "tv" and not list(root)


# ---- Streams
def test_stream_delivers_the_source_as_mpegts(env):
    fav(env, ZDF)
    r = env.client.get("/auto/v1")
    assert r.status_code == 200 and r.headers["content-type"] == "video/mp2t"
    assert r.content == b"".join(env.ts.chunks) and env.ts.calls == [ZDF]
    assert env.ts.closed == [ZDF]                                   # Quelle wurde danach geschlossen
    assert env.client.get("/api/plex").json()["busy"] == 0           # Tuner wieder frei


def test_stream_of_unknown_number_is_404(env):
    fav(env, ZDF)
    assert env.client.get("/auto/v7").status_code == 404
    assert env.ts.calls == []


def test_stream_with_empty_source_is_502_and_frees_the_tuner(env):
    fav(env, ZDF)
    env.ts.empty = True
    assert env.client.get("/auto/v1").status_code == 502
    assert env.client.get("/api/plex").json()["busy"] == 0 and env.ts.closed == [ZDF]


def test_all_tuners_busy_is_503(env):
    fav(env, ZDF)
    import app.plex as p
    # alle Tuner als belegt ausgeben: der Zähler lebt in der App, daher mit TUNERS=0 prüfen
    old = p.TUNERS
    p.TUNERS = 0
    try:
        assert env.client.get("/auto/v1").status_code == 503
    finally:
        p.TUNERS = old


# ---- ffmpeg-Befehl
def test_ts_cmd_remuxes_without_reencoding():
    ch = Channel(id="a" * 12, name="n", url="http://x/y.m3u8", user_agent="UA/1", referrer="http://r/")
    cmd = build_ts_cmd("ffmpeg", ch)
    assert cmd[cmd.index("-i") + 1] == "http://x/y.m3u8" and cmd[cmd.index("-user_agent") + 1] == "UA/1"
    assert cmd[cmd.index("-referer") + 1] == "http://r/"
    assert cmd[cmd.index("-c") + 1] == "copy" and cmd[-1] == "pipe:1" and "mpegts" in cmd
    assert ["-map", "0:v:0?", "-map", "0:a:0?"] == [x for i, x in enumerate(cmd) if x == "-map" or cmd[i - 1] == "-map"]
    assert "-reconnect" in cmd
    assert cmd[cmd.index("-rw_timeout") + 1] == "10000000"
    assert cmd[cmd.index("-probesize") + 1] == "500000" and "nobuffer" in cmd[cmd.index("-fflags") + 1]  # schneller Start


def test_ts_cmd_lets_ffmpeg_pick_the_best_dash_variant():
    ch = Channel(id="b" * 12, name="vox", url="https://cdn.example/vox.mpd")
    assert "-map" not in build_ts_cmd("ffmpeg", ch)


def test_ffmpeg_ts_stream_logs_stderr_warnings(caplog):
    import asyncio
    import io
    import logging

    class _FakeProc:
        def __init__(self):
            self.stdout = io.BytesIO(b"ts-chunk")
            self.stderr = io.BytesIO(b"[hls @ 0x1] keepalive request failed\n\n")
            self.killed = False

        def kill(self):
            self.killed = True

        def wait(self):
            return 0

    proc = _FakeProc()
    stream_fn = plex.ffmpeg_ts_stream("ffmpeg", popen=lambda *a, **kw: proc)
    ch = Channel(id="c" * 12, name="VOX HD", url="http://up.example/vox.m3u8")

    async def collect():
        return [chunk async for chunk in stream_fn(ch)]

    with caplog.at_level(logging.WARNING, logger="plex"):
        chunks = asyncio.run(collect())

    assert chunks == [b"ts-chunk"]
    assert proc.killed
    assert any("Plex ffmpeg (VOX HD): [hls @ 0x1] keepalive request failed" in r.message for r in caplog.records)
