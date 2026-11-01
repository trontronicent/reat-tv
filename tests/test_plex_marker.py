"""Marker "läuft in Plex": der Server meldet, welche Sender Plex gerade abruft."""
import threading

from tests.conftest import FR, ZDF, ui_text, ui_js


def fav(env, *ids):
    for cid in ids:
        env.client.post("/api/favorite", json={"id": cid, "on": True})


def open_stream(env, path):
    """Plex-Stream öffnen und offen halten: -> (Thread, Ergebnis); env.ts.release.set() beendet ihn."""
    env.ts.release = threading.Event()
    env.ts.opened.clear()
    result = {}
    t = threading.Thread(target=lambda: result.update(r=env.client.get(path)))
    t.start()
    assert env.ts.opened.wait(5), "Stream wurde nicht geöffnet"
    return t, result


def test_playing_is_empty_without_streams(env):
    fav(env, ZDF)
    assert env.client.get("/api/plex").json()["playing"] == []


def test_a_running_plex_stream_is_reported_and_cleared_when_it_ends(env):
    fav(env, ZDF, FR)
    t, result = open_stream(env, "/auto/v1")
    info = env.client.get("/api/plex").json()
    assert info["playing"] == [ZDF] and info["busy"] == 1
    env.ts.release.set()
    t.join(5)
    assert result["r"].status_code == 200
    info = env.client.get("/api/plex").json()
    assert info["playing"] == [] and info["busy"] == 0


def test_failed_stream_never_shows_as_playing(env):
    fav(env, ZDF)
    env.ts.empty = True
    assert env.client.get("/auto/v1").status_code == 502
    assert env.client.get("/api/plex").json()["playing"] == []


def test_polling_api_plex_does_not_assign_channel_numbers(env):
    # die Oberfläche fragt /api/plex regelmäßig ab: das darf die Nummern nicht vorzeitig festlegen
    fav(env, ZDF, FR)
    env.client.get("/api/plex")
    env.client.post("/api/favorites/order", json={"ids": [FR, ZDF]})
    got = {c["GuideName"]: c["GuideNumber"] for c in env.client.get("/lineup.json").json()}
    assert got == {"France X [Reat TV]": "1", "ZDF [Reat TV]": "2"}


def test_playing_marker_is_shipped_in_the_ui(env):
    js = ui_js(env)
    for needle in ("pbPlex", "plexMap", "pollActivity", "playingClasses", "/api/activity"):
        assert needle in js, needle
    assert "Läuft in Plex" in ui_text(env) and "Playing in Plex" in ui_text(env)
    # Zeilen und Guide benutzen dieselben Klassen; Plex-Sender zählen auch für "LIVE" und die Übersicht
    assert js.count("playingClasses(") == 2  # Senderliste und Guide
    refresh = js.split("function refreshPlaying(force) {")[1].split("function ")[0]
    assert "isPlaying(selected.id)" in refresh and "pbPlex" in refresh and "plexMap.forEach" in refresh
    assert "plexCount(id) > 0" in js.split("const isPlaying")[1].split("\n")[0]
    css = env.client.get("/static/style.css").text
    for needle in (".pb.plex", ".row.on-plex", ".grow.on-plex .gch", "--plex:", ".row.on-here.on-box.on-plex"):
        assert needle in css, needle
