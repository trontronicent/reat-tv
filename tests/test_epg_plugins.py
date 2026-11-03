"""Programmdaten aus mehreren Quellen: Reihenfolge, Nachrücken, eigene Plugins."""
import json
import time
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app import epgplugins
from app.epg import COUNTRIES, COVER, EPGSHARE_URL, PLUTO_URL, EpgError, EpgService
from app.epgdb import EpgDb
from app.epgmatch import match_epgshare, match_labels
from app.playlist import Channel
from app.xmltv import EpgChannel
from tests.test_epg import CHANNELS, DE_XML, NOW, PLUTO_ID, PLUTO_XML, xml

DE_URL = EPGSHARE_URL.format(file=COUNTRIES["de"])
LONG = NOW + COVER + 3600
ZDF_LONG = xml("ZDF.de", "ZDF", [(NOW - 100, LONG, "Lang von epgshare")])
PLUTO_LONG = xml(PLUTO_ID, "00s Replay", [(NOW - 100, LONG, "Lang von Pluto")])


def make(tmp_path, files, calls=None):
    def download(url, dest):
        if calls is not None:
            calls.append(url)
        data = files[url]
        if isinstance(data, Exception):
            raise data
        dest.write_bytes(data)

    return EpgService(EpgDb(tmp_path / "e.sqlite"), tmp_path / "work", download=download, clock=lambda: NOW,
                      plugin_dir=tmp_path / "plugins")


def plugin(tmp_path, name, text):
    folder = tmp_path / "plugins"
    folder.mkdir(exist_ok=True)
    (folder / name).write_text(text, encoding="utf-8")


def on(*ids, order=None):
    return {"order": list(order or ids), "on": {i: True for i in ids}}


def json_plugin(tmp_path, name, url, match="auto"):
    plugin(tmp_path, f"{name}.json", json.dumps({"name": name.upper(), "url": url, "match": match}))


PY_ZDF = f'''
NAME = "Mein TV"

def fetch(ctx):
    yield ctx.programme(channel="ZDF", title="Von Python", start={NOW - 100}, stop={LONG})
'''


# ---- Reihenfolge und Nachrücken

def test_the_first_source_wins_and_the_next_only_gets_what_is_missing(tmp_path):
    seen = []
    json_plugin(tmp_path, "mein", "http://mein/tv.xml")
    svc = make(tmp_path, {"http://mein/tv.xml": ZDF_LONG, PLUTO_URL: PLUTO_LONG, DE_URL: DE_XML}, seen)
    orig = svc._load_xmltv

    def spy(source, url, matcher, channels, lo, hi):
        wanted[source] = [c.id for c in channels]
        return orig(source, url, matcher, channels, lo, hi)
    wanted = {}
    svc._load_xmltv = spy
    svc.refresh(CHANNELS, ["de"], on("plugin:mein", "pluto", "epgshare"))
    assert svc.db.now_next(NOW)["z1"]["now"]["title"] == "Lang von epgshare"
    assert wanted == {"plugin:mein": ["p1", "z1"], "pluto": ["p1"]}
    assert DE_URL not in seen                                  # alles versorgt: gar nicht erst geladen


def test_a_source_with_too_little_lets_the_next_one_take_over(tmp_path):
    json_plugin(tmp_path, "mein", "http://mein/tv.xml")
    svc = make(tmp_path, {"http://mein/tv.xml": DE_XML, DE_URL: ZDF_LONG})
    svc.refresh(CHANNELS, ["de"], on("plugin:mein", "epgshare"))
    assert svc.db.now_next(NOW)["z1"]["now"]["title"] == "Lang von epgshare"


def test_when_nobody_reaches_the_goal_the_most_programme_stays(tmp_path):
    short = xml("ZDF.de", "ZDF", [(NOW - 100, NOW + 300, "kurz")])
    json_plugin(tmp_path, "mein", "http://mein/tv.xml")
    svc = make(tmp_path, {"http://mein/tv.xml": DE_XML, DE_URL: short})
    svc.refresh(CHANNELS, ["de"], on("plugin:mein", "epgshare"))
    assert svc.db.now_next(NOW)["z1"]["now"]["title"] == "heute"
    assert svc.status()["mapped"] == 1


def test_the_order_decides(tmp_path):
    json_plugin(tmp_path, "mein", "http://mein/tv.xml")
    files = {"http://mein/tv.xml": xml("ZDF.de", "ZDF", [(NOW - 100, LONG, "Mein")]), DE_URL: ZDF_LONG}
    svc = make(tmp_path, files)
    svc.refresh(CHANNELS, ["de"], on("epgshare", "plugin:mein"))
    assert svc.db.now_next(NOW)["z1"]["now"]["title"] == "Lang von epgshare"
    svc.refresh(CHANNELS, ["de"], on("epgshare", "plugin:mein", order=["plugin:mein", "epgshare"]))
    assert svc.db.now_next(NOW)["z1"]["now"]["title"] == "Mein"


def test_a_failing_plugin_keeps_its_data_and_the_next_stays_out(tmp_path):
    json_plugin(tmp_path, "mein", "http://mein/tv.xml")
    files = {"http://mein/tv.xml": ZDF_LONG, DE_URL: xml("ZDF.de", "ZDF", [(NOW, LONG, "Andere")])}
    svc = make(tmp_path, files)
    prefs = on("plugin:mein", "epgshare")
    svc.refresh(CHANNELS, ["de"], prefs)
    files["http://mein/tv.xml"] = EpgError("HTTP 500")
    svc.refresh(CHANNELS, ["de"], prefs)
    assert svc.db.now_next(NOW)["z1"]["now"]["title"] == "Lang von epgshare"


def test_a_failing_plugin_without_data_hands_over_to_the_next(tmp_path):
    json_plugin(tmp_path, "mein", "http://mein/tv.xml")
    svc = make(tmp_path, {"http://mein/tv.xml": EpgError("HTTP 500"), DE_URL: ZDF_LONG})
    svc.refresh(CHANNELS, ["de"], on("plugin:mein", "epgshare"))
    assert svc.db.now_next(NOW)["z1"]["now"]["title"] == "Lang von epgshare"


def test_switching_a_source_off_removes_its_data(tmp_path):
    json_plugin(tmp_path, "mein", "http://mein/tv.xml")
    svc = make(tmp_path, {"http://mein/tv.xml": ZDF_LONG})
    svc.refresh(CHANNELS, [], on("plugin:mein"))
    assert "z1" in svc.db.now_next(NOW)
    svc.refresh(CHANNELS, [], {"on": {"pluto": False, "epgshare": False}})
    assert svc.db.now_next(NOW) == {}


def test_without_channels_nothing_runs_and_the_next_hour_tries_again(tmp_path):
    svc = make(tmp_path, {PLUTO_URL: PLUTO_LONG})
    assert svc.refresh([], []) is False
    assert svc.status()["updated"] is None
    assert svc.refresh_if_stale(CHANNELS, []) is True


# ---- Katalog

def test_built_in_sources_are_on_and_keep_todays_order(tmp_path):
    assert [(r["id"], r["enabled"]) for r in make(tmp_path, {}).catalog()] == [("pluto", True), ("epgshare", True)]


def test_a_new_plugin_is_off_at_the_end_and_never_runs_on_its_own(tmp_path):
    plugin(tmp_path, "boese.py", f"open(r'{tmp_path / 'lief'}', 'w')\nNAME = 'X'\ndef fetch(ctx):\n    return []\n")
    svc = make(tmp_path, {PLUTO_URL: PLUTO_XML})
    rows = svc.catalog()
    assert (rows[-1]["id"], rows[-1]["enabled"], rows[-1]["name"]) == ("plugin:boese", False, "X")
    svc.refresh(CHANNELS, [])
    assert not (tmp_path / "lief").exists()


def test_a_broken_json_plugin_is_listed_but_cannot_be_on(tmp_path):
    plugin(tmp_path, "kaputt.json", "{nicht json")
    plugin(tmp_path, "ohne.json", '{"name": "x", "url": "ftp://x"}')
    plugin(tmp_path, "_vorlage.py", "x = 1")
    svc = make(tmp_path, {})
    rows = {r["id"]: r for r in svc.catalog(on("plugin:kaputt"))}
    assert rows["plugin:kaputt"]["error"] and rows["plugin:kaputt"]["enabled"] is False
    assert rows["plugin:ohne"]["error"] and "plugin:_vorlage" not in rows


def test_json_plugins_can_match_by_name_only():
    epg = [EpgChannel("X.de", ("ZDF",))]
    ch = [Channel(id="z", name="ZDF", url="u", tvg_id="Y.de")]
    assert match_epgshare(ch, epg, by="name") == {"z": "X.de"}
    assert match_epgshare(ch, epg, by="tvg-id") == {}


def test_plugins_may_name_a_channel_by_id_tvg_id_or_name():
    ch = [Channel(id="a", name="Eins", url="u"), Channel(id="b", name="B", url="u", tvg_id="Zwei.de"), Channel(id="c", name="Drei", url="u")]
    assert match_labels(ch, {"a", "Zwei.de", "Drei"}) == {"a": "a", "b": "Zwei.de", "c": "Drei"}


# ---- Python-Plugins (echte Prozesse)

def test_a_python_plugin_delivers_programmes_and_may_print(tmp_path):
    plugin(tmp_path, "mein.py", 'print("hallo")\n' + PY_ZDF)
    svc = make(tmp_path, {})
    svc.refresh(CHANNELS, [], on("plugin:mein"))
    assert svc.db.now_next(NOW)["z1"]["now"]["title"] == "Von Python"
    assert not list((tmp_path / "work").iterdir())


def test_a_plugin_logs_under_its_id_and_level(tmp_path, caplog):
    plugin(tmp_path, "reattv-adult.py", 'def fetch(ctx):\n    ctx.log.info("hallo %s", "Welt")\n    ctx.log.warning("zwei\\nzeilen")\n    print("roh")\n    return []\n')
    p = epgplugins.discover(tmp_path / "plugins")[0]
    with caplog.at_level("DEBUG", logger="plugin"):
        epgplugins.run(p, CHANNELS, 0, 1, tmp_path / "work")
    got = [(r.levelname, r.getMessage()) for r in caplog.records if r.name == "plugin"]
    assert got == [("INFO", "[reattv-adult] hallo Welt"), ("WARNING", "[reattv-adult] zwei zeilen"), ("DEBUG", "[reattv-adult] roh")]


def test_log_lines_do_not_hide_a_crash_message(tmp_path, caplog):
    plugin(tmp_path, "mein.py", 'def fetch(ctx):\n    raise ValueError("kaputt")\n')
    p = epgplugins.discover(tmp_path / "plugins")[0]
    with pytest.raises(RuntimeError, match="kaputt"):
        epgplugins.run(p, CHANNELS, 0, 1, tmp_path / "work")


def test_a_python_plugin_only_sees_the_missing_channels(tmp_path):
    plugin(tmp_path, "mein.py", f'''
def fetch(ctx):
    return [ctx.programme(channel=c.id, title=c.name, start=ctx.start, stop={LONG}) for c in ctx.channels]
''')
    svc = make(tmp_path, {PLUTO_URL: PLUTO_LONG})
    svc.refresh(CHANNELS, [], on("pluto", "plugin:mein"))
    now = svc.db.now_next(NOW)
    assert now["p1"]["now"]["title"] == "Lang von Pluto" and now["z1"]["now"]["title"] == "ZDF"


def test_times_may_be_iso_text_and_a_missing_stop_is_filled(tmp_path):
    plugin(tmp_path, "mein.py", '''
def fetch(ctx):
    yield ctx.programme("ZDF", "A", "2027-01-15T08:00:00+00:00")
    yield ctx.programme("ZDF", "B", "2027-01-15T09:00:00+00:00", "2027-01-15T10:00:00+00:00")
''')
    at = int(datetime.fromisoformat("2027-01-15T08:30:00+00:00").timestamp())
    svc = make(tmp_path, {})
    svc._clock = lambda: at
    svc.refresh(CHANNELS, [], on("plugin:mein"))
    got = svc.db.now_next(at)["z1"]
    assert got["now"]["title"] == "A" and got["next"]["title"] == "B" and got["now"]["stop"] == at + 1800


def test_a_crashing_plugin_reports_its_error_and_the_rest_goes_on(tmp_path):
    plugin(tmp_path, "mein.py", 'def fetch(ctx):\n    raise ValueError("Seite kaputt")\n')
    svc = make(tmp_path, {PLUTO_URL: PLUTO_LONG})
    svc.refresh(CHANNELS, [], on("plugin:mein", "pluto"))
    by = {s["source"]: s for s in svc.status()["sources"]}
    assert by["plugin:mein"]["ok"] is False and "Seite kaputt" in by["plugin:mein"]["message"]
    assert by["pluto"]["ok"] is True


def test_a_hanging_plugin_is_killed(tmp_path):
    plugin(tmp_path, "mein.py", "import time\ndef fetch(ctx):\n    time.sleep(30)\n    return []\n")
    p = epgplugins.discover(tmp_path / "plugins")[0]
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="longer than"):
        epgplugins.run(p, CHANNELS, 0, 1, tmp_path / "work", timeout=0.3)
    assert time.monotonic() - started < 10


def test_a_plugin_writing_too_much_is_stopped(tmp_path):
    plugin(tmp_path, "mein.py", 'def fetch(ctx):\n    while True:\n        yield ctx.programme("Z", "x" * 10000, 1, 2)\n')
    p = epgplugins.discover(tmp_path / "plugins")[0]
    with pytest.raises(RuntimeError, match="more than"):
        epgplugins.run(p, CHANNELS, 0, 1, tmp_path / "work", timeout=20, max_output=1024 * 1024)


# ---- Schnittstelle

def test_sources_are_listed_saved_and_reordered(env):
    assert [s["id"] for s in env.client.get("/api/epg/sources").json()["sources"]] == ["pluto", "epgshare"]
    r = env.client.post("/api/epg/sources", json={"order": ["epgshare", "pluto"], "enabled": ["epgshare"]})
    rows = r.json()["sources"]
    assert [(s["id"], s["enabled"]) for s in rows] == [("epgshare", True), ("pluto", False)]


def test_unknown_sources_are_refused(env):
    assert env.client.post("/api/epg/sources", json={"order": ["xx"], "enabled": []}).status_code == 400


def test_a_python_plugin_can_only_be_switched_on_at_this_pc(env):
    folder = env.settings.data_dir / "plugins"
    folder.mkdir(parents=True)
    (folder / "mein.py").write_text("def fetch(ctx):\n    return []\n", encoding="utf-8")
    env.epg.plugin_dir = folder
    body = {"order": ["pluto", "epgshare", "plugin:mein"], "enabled": ["pluto", "plugin:mein"]}
    far = TestClient(env.client.app, client=("203.0.113.9", 5000))
    assert far.post("/api/epg/sources", json=body).status_code == 403
    assert env.client.post("/api/epg/sources", json=body).status_code == 200


def test_only_plugins_with_stream_url_renew_links(tmp_path):
    plugin(tmp_path, "nur_epg.py", "def fetch(ctx):\n    return []\n")
    plugin(tmp_path, "links.py", "def stream_url(ctx):\n    return 'https://x/'\n")
    svc = make(tmp_path, {})
    prefs = on("plugin:nur_epg", "plugin:links")
    assert svc.link_plugin("nur_epg", prefs) is None
    assert svc.link_plugin("links", prefs).id == "plugin:links"
    assert svc.link_plugin("links") is None                    # ausgeschaltet
