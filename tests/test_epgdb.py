import sqlite3

import pytest

from app.epgdb import EpgDb, fill_stops
from app.xmltv import Programme

NOW = 1_800_000_000


def P(epg, start, stop, title, desc="", cat=""):
    return Programme(epg, start, stop, title, desc, cat)


@pytest.fixture
def db(tmp_path):
    d = EpgDb(tmp_path / "e.sqlite")
    yield d
    d.close()


def test_fill_stops_fills_dedupes_and_drops():
    got = fill_stops([P("E", 100, None, "a"), P("E", 200, None, "b"), P("E", 200, 250, "dup"),
                      P("E", 300, None, "last"), P("F", 400, 399, "kaputt")])
    # dup (gleicher Start wie b) fällt weg; last hat keine Folgesendung im Kanal -> weg;
    # kaputt (Ende vor Start, anderer Kanal) -> weg
    assert [(p.title, p.start, p.stop) for p in got] == [("a", 100, 200), ("b", 200, 300)]


def seed(db):
    db.replace_source("pluto", {"c1": "P1"}, [
        P("P1", NOW - 600, NOW + 1200, "A", "Beschreibung A", "Film"),
        P("P1", NOW + 1200, NOW + 3600, "B"),
        P("P1", NOW + 3600, NOW + 7200, "C"),
    ])


def test_now_next(db):
    seed(db)
    assert db.now_next(NOW) == {"c1": {"now": {"title": "A", "start": NOW - 600, "stop": NOW + 1200},
                                      "next": {"title": "B", "start": NOW + 1200}}}


def test_channel_without_current_programme_is_not_listed(db):
    db.replace_source("pluto", {"c2": "P2"}, [P("P2", NOW + 600, NOW + 1200, "später")])
    assert db.now_next(NOW) == {}


def test_channel_programmes_and_guide_windows(db):
    seed(db)
    got = db.channel_programmes("c1", NOW, NOW + 4000)
    assert [(p["title"], p["desc"], p["category"]) for p in got] == [("A", "Beschreibung A", "Film"), ("B", "", ""), ("C", "", "")]
    assert [p["title"] for p in db.channel_programmes("c1", NOW + 1300, NOW + 3000)] == ["B"]
    g = db.guide(["c1", "unbekannt"], NOW - 100, NOW + 1300)
    assert list(g) == ["c1"] and [p["title"] for p in g["c1"]] == ["A", "B"]
    assert db.guide([], 0, 1) == {}


def test_replace_source_replaces_only_that_source(db):
    seed(db)
    db.replace_source("epgshare:de", {"z1": "ZDF.de"}, [P("ZDF.de", NOW - 60, NOW + 60, "Z")])
    db.replace_source("pluto", {"c1": "P1"}, [P("P1", NOW - 60, NOW + 60, "Neu")])
    now = db.now_next(NOW)
    assert now["c1"]["now"]["title"] == "Neu" and now["z1"]["now"]["title"] == "Z"


def test_failed_write_rolls_back(db):
    seed(db)
    with pytest.raises(sqlite3.IntegrityError):
        db.replace_source("pluto", {"c1": "P1"}, [P("P1", 1, 2, None)])
    assert db.now_next(NOW)["c1"]["now"]["title"] == "A"


def test_later_source_wins_for_the_same_channel(db):
    db.replace_source("epgshare:de", {"c1": "X"}, [P("X", NOW - 60, NOW + 60, "alt")])
    db.replace_source("pluto", {"c1": "P1"}, [P("P1", NOW - 60, NOW + 60, "neu")])
    assert db.now_next(NOW)["c1"]["now"]["title"] == "neu"


def test_status_and_failure_keep_data_info(db):
    assert db.status() == {"updated": None, "mapped": 0, "sources": []}
    db.set_status("pluto", True, "", 5, 1000)
    db.set_failed("pluto", "boom", 2000)
    st = db.status()
    assert st["updated"] == 1000
    assert st["sources"] == [{"source": "pluto", "ok": False, "checked": 2000, "message": "boom", "channels": 5}]


def test_prune_sources(db):
    seed(db)
    db.replace_source("epgshare:de", {"z1": "ZDF.de"}, [P("ZDF.de", NOW - 60, NOW + 60, "Z")])
    db.set_status("epgshare:de", True, "", 1, 1)
    db.prune_sources({"pluto"})
    assert list(db.now_next(NOW)) == ["c1"]
    assert [s["source"] for s in db.status()["sources"]] == []  # pluto hat noch keinen Status-Eintrag
