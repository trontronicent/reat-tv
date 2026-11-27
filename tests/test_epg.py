import gzip
import time

import pytest

from app.epg import COUNTRIES, EPGSHARE_URL, PLUTO_URL, EpgError, EpgService, write_limited
from app.epgdb import EpgDb
from app.playlist import Channel

NOW = 1_800_000_000
PLUTO_ID = "62ba60f059624e000781c436"


def xt(sec):
    return time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(sec))


def xml(channel_id, name, rows):
    progs = "".join(f'<programme start="{xt(a)}" stop="{xt(b)}" channel="{channel_id}"><title>{t}</title></programme>'
                    for a, b, t in rows)
    return gzip.compress(f'<?xml version="1.0"?><tv><channel id="{channel_id}"><display-name>{name}</display-name>'
                         f'</channel>{progs}</tv>'.encode("utf-8"))


PLUTO_XML = xml(PLUTO_ID, "00s Replay", [(NOW - 600, NOW + 1200, "Film A"), (NOW + 1200, NOW + 3600, "Film B")])
DE_XML = xml("ZDF.de", "ZDF", [(NOW - 100, NOW + 900, "heute")])
CHANNELS = [
    Channel(id="p1", name="00s Replay", url=f"https://jmp2.uk/plu-{PLUTO_ID}.m3u8", tvg_id="00sReplay.us@SD"),
    Channel(id="z1", name="ZDF", url="http://x.example/zdf.m3u8", tvg_id="ZDF.de@SD"),
]
DE_URL = EPGSHARE_URL.format(file=COUNTRIES["de"])


def make(tmp_path, files, clock=None):
    def download(url, dest):
        data = files[url]
        if isinstance(data, Exception):
            raise data
        dest.write_bytes(data)

    return EpgService(EpgDb(tmp_path / "e.sqlite"), tmp_path / "work", download=download,
                      clock=clock or (lambda: NOW))


def test_refresh_loads_all_sources(tmp_path):
    svc = make(tmp_path, {PLUTO_URL: PLUTO_XML, DE_URL: DE_XML})
    assert svc.refresh(CHANNELS, ["de"]) is True
    now = svc.db.now_next(NOW)
    assert now["p1"]["now"]["title"] == "Film A" and now["p1"]["next"]["title"] == "Film B"
    assert now["z1"]["now"]["title"] == "heute"
    st = svc.status()
    assert st["running"] is False and st["mapped"] == 2 and st["updated"] == NOW
    assert {s["source"]: s["ok"] for s in st["sources"]} == {"pluto": True, "epgshare:de": True}
    assert not list((tmp_path / "work").glob("*.xml.gz"))  # Temp-Dateien aufgeräumt


def test_failing_source_does_not_stop_others_or_lose_data(tmp_path):
    files = {PLUTO_URL: PLUTO_XML, DE_URL: DE_XML}
    svc = make(tmp_path, files)
    svc.refresh(CHANNELS, ["de"])
    files[DE_URL] = EpgError("HTTP 404")
    svc.refresh(CHANNELS, ["de"])
    by = {s["source"]: s for s in svc.status()["sources"]}
    assert by["epgshare:de"]["ok"] is False and by["epgshare:de"]["message"] == "HTTP 404"
    assert by["epgshare:de"]["channels"] == 1 and by["pluto"]["ok"] is True
    assert svc.db.now_next(NOW)["z1"]["now"]["title"] == "heute"  # alte Daten bleiben


def test_html_instead_of_xml_is_a_failure_not_a_crash(tmp_path):
    svc = make(tmp_path, {PLUTO_URL: b"<html><body>Fehler", DE_URL: DE_XML})
    svc.refresh(CHANNELS, ["de"])
    by = {s["source"]: s for s in svc.status()["sources"]}
    assert by["pluto"]["ok"] is False and by["epgshare:de"]["ok"] is True


def test_removed_country_is_pruned_and_unknown_codes_ignored(tmp_path):
    svc = make(tmp_path, {PLUTO_URL: PLUTO_XML, DE_URL: DE_XML})
    svc.refresh(CHANNELS, ["de", "xx"])
    svc.refresh(CHANNELS, [])
    assert [s["source"] for s in svc.status()["sources"]] == ["pluto"]
    assert list(svc.db.now_next(NOW)) == ["p1"]


def test_second_refresh_is_refused_while_running(tmp_path):
    svc = make(tmp_path, {PLUTO_URL: PLUTO_XML})
    svc._lock.acquire()
    try:
        assert svc.refresh(CHANNELS, []) is False
    finally:
        svc._lock.release()


def test_refresh_if_stale(tmp_path):
    t = [NOW]
    svc = make(tmp_path, {PLUTO_URL: PLUTO_XML}, clock=lambda: t[0])
    assert svc.refresh_if_stale(CHANNELS, []) is True      # noch nie geladen
    assert svc.refresh_if_stale(CHANNELS, []) is False     # frisch
    t[0] = NOW + 21 * 3600
    assert svc.refresh_if_stale(CHANNELS, []) is True      # älter als 20 h


def test_write_limited_enforces_size_cap(tmp_path):
    dest = tmp_path / "f.bin"
    write_limited([b"a" * 10, b"b" * 10], dest, 100)
    assert dest.read_bytes() == b"a" * 10 + b"b" * 10
    with pytest.raises(EpgError):
        write_limited([b"a" * 60, b"b" * 60], dest, 100)


def test_refresh_reports_progress_and_resets(tmp_path):
    seen = []
    files = {PLUTO_URL: PLUTO_XML, DE_URL: DE_XML}
    svc = make(tmp_path, files)
    orig_dl = svc._download

    def spy(url, dest):
        seen.append(dict(svc.progress))
        orig_dl(url, dest)

    svc._download = spy
    assert svc.status()["progress"] is None
    assert svc.refresh(CHANNELS, ["de"]) is True
    assert svc.status()["progress"] is None
    assert [(p["done"], p["total"], p["current"]) for p in seen] == [
        (0, 2, "pluto"),
        (1, 2, "epgshare:de"),
    ]
    assert seen[1]["mapped"] == 1
