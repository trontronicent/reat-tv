import gzip

import pytest

from app import episodes as ep
from app.epgdb import EpgDb
from app.xmltv import read_programmes


@pytest.mark.parametrize("text,expected", [
    ("S26 E12", (26, 12, None)),
    ("S1 E3/10", (1, 3, None)),          # DE: "of 10"
    ("E12", (None, 12, None)),
    ("S2", (2, None, None)),
    ("S2 E20 P1/2", (2, 20, 1)),        # double episode, part 1
    ("S3E7", (3, 7, None)),
    ("12", (None, 12, None)),           # UK onscreen: bare number
    ("Teil 1/2", None),
])
def test_onscreen(text, expected):
    n = ep.parse_onscreen(text)
    assert (None if n is None else (n.season, n.episode, n.part)) == expected


@pytest.mark.parametrize("text,expected", [
    ("0.0.", (1, 1, None)),             # 0-based: first episode of the first season
    ("1.4.", (2, 5, None)),
    (".6.", (None, 7, None)),
    ("2..", (3, None, None)),
    ("2.6/10.", (3, 7, None)),
    ("0.1.0/2", (1, 2, 1)),
    ("..", None),
    ("x", None),
])
def test_xmltv_ns(text, expected):
    n = ep.parse_xmltv_ns(text)
    assert (None if n is None else (n.season, n.episode, n.part)) == expected


@pytest.mark.parametrize("texts,expected", [
    (("Staffel 3, Folge 7",), (3, 7)),
    (("Kristalle glänzen ewig", "Krimiserie, Staffel 2 Folge 11. Jerry ..."), (2, 11)),
    (("S03E07",), (3, 7)),
    (("Saison 2, épisode 5",), (2, 5)),
    (("3x07",), (3, 7)),
    (("Folge 4123",), (None, 4123)),
    (("Teil 1/2",), None),
    (("Folge 1/2",), None),              # that's a part again
    (("Am 24.12. um 20:15",), None),
    (("Nachrichten",), None),
])
def test_from_text(texts, expected):
    n = ep.from_text(*texts)
    assert (None if n is None else (n.season, n.episode)) == expected


def test_label():
    assert ep.Number(3, 1).label == "S03E01"
    assert ep.Number(None, 4123).label == "E4123"
    assert ep.Number(2, 20, 2).label == "S02E20 (Teil 2)"


def test_identities_and_strength():
    keys = ep.identities("Watzmann ermittelt", "Kristalle glänzen ewig", "Auf dem Weg zu einer Fortbildung landet Jerry im Graben ...",
                         ep.Number(2, 11, None, "epg"))
    assert {k.split(":")[0] for k in keys} == {"num", "sub", "desc"} and ep.strong(keys)
    # a sub-title that is just the series title (or generic) is no identity; a description alone is weak
    only_desc = ep.identities("Tagesschau", "Tagesschau", "Die wichtigsten Nachrichten des Tages aus aller Welt.", None)
    assert {k.split(":")[0] for k in only_desc} == {"desc"} and not ep.strong(only_desc)
    assert ep.identities("X", "Folge", "", None) == set()
    assert ep.identities("X", "", "Same synopsis for every episode of the series, all season long.", None, desc_ok=False) == set()


DE_SNIPPET = """<?xml version="1.0" encoding="UTF-8"?>
<tv>
  <channel id="Das.Erste.de"><display-name>Das Erste</display-name></channel>
  <channel id="One.de"><display-name>ONE</display-name></channel>
  <programme start="20261127080500 +0000" stop="20261127085500 +0000" channel="Das.Erste.de">
    <title lang="de">Watzmann ermittelt</title>
    <sub-title lang="de">Kristalle glänzen ewig</sub-title>
    <desc lang="de">Auf dem Weg zu einer Fortbildung landet Jerry mit seinem Auto im Graben.</desc>
    <date>2023</date>
    <icon src="https://example.org/w.jpg" />
    <episode-num system="onscreen">S2 E20 P1/2</episode-num>
    <previously-shown />
  </programme>
  <programme start="20261127200000 +0000" stop="20261127204500 +0000" channel="One.de">
    <title lang="de">Watzmann ermittelt</title>
    <sub-title lang="de">Die letzte Tour</sub-title>
    <episode-num system="xmltv_ns">1.4.</episode-num>
  </programme>
</tv>"""


def test_xmltv_reads_episode_fields_and_learns_from_every_channel(tmp_path):
    path = tmp_path / "de.xml.gz"
    path.write_bytes(gzip.compress(DE_SNIPPET.encode()))
    learned = []
    rows = list(read_programmes(path, {"Das.Erste.de"}, 0, 2**40, learn=lambda t, s, n: learned.append((t, s, n))))
    assert len(rows) == 1
    p = rows[0]
    assert (p.sub_title, p.season, p.episode, p.part, p.repeat, p.icon, p.year) == \
        ("Kristalle glänzen ewig", 2, 20, 1, True, "https://example.org/w.jpg", "2023")
    # the ONE programme is not wanted, but its number is learned
    assert [(t, s, n.season, n.episode) for t, s, n in learned] == [
        ("Watzmann ermittelt", "Kristalle glänzen ewig", 2, 20), ("Watzmann ermittelt", "Die letzte Tour", 2, 5)]

    db = EpgDb(tmp_path / "epg.sqlite")
    db.learn(learned, now=1000)
    n = db.learned("WATZMANN ERMITTELT", "Die letzte Tour!")      # normalized lookup
    assert (n.season, n.episode, n.source) == (2, 5, "learned")
    assert db.learned("Watzmann ermittelt", "Unbekannt") is None
    db.close()


def test_epgdb_migrates_old_programme_table(tmp_path):
    import sqlite3
    path = tmp_path / "old.sqlite"
    con = sqlite3.connect(path)
    con.executescript("""CREATE TABLE programme(source TEXT NOT NULL, epg_id TEXT NOT NULL, start INTEGER NOT NULL,
        stop INTEGER NOT NULL, title TEXT NOT NULL, desc TEXT NOT NULL DEFAULT '', category TEXT NOT NULL DEFAULT '');
        INSERT INTO programme VALUES ('s', 'e', 1, 2, 'Old', '', '');""")
    con.commit()
    con.close()
    db = EpgDb(path)
    cols = {r[1] for r in db._rows("PRAGMA table_info(programme)")}
    assert {"sub_title", "season", "episode", "part", "repeat", "icon", "year"} <= cols
    assert db._rows("SELECT title, sub_title, season, repeat FROM programme") == [("Old", "", None, 0)]
    db.close()
