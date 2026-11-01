import calendar
import gzip

from app.xmltv import EpgChannel, parse_xmltv_time, read_channels, read_programmes


def utc(*parts):
    return calendar.timegm(parts)


XML = '''<?xml version="1.0" encoding="UTF-8"?>
<tv>
  <channel id="ZDF.de"><display-name>ZDF</display-name><display-name lang="de">ZDF HD</display-name></channel>
  <channel id="Pluto1"><display-name>Pluto Eins</display-name></channel>
  <programme start="20261030040000 +0000" stop="20261030043000 +0000" channel="ZDF.de">
    <title lang="de">hallo deutschland</title><desc>Magazin &amp; mehr</desc><category>Magazin</category>
  </programme>
  <programme start="20261030060000 +0200" channel="ZDF.de"><title>Ohne Ende</title></programme>
  <programme start="20261031000000 +0000" stop="20261031010000 +0000" channel="ZDF.de"><title>Morgen</title></programme>
  <programme start="20261029000000 +0000" stop="20261029010000 +0000" channel="ZDF.de"><title>Gestern</title></programme>
  <programme start="20261030040000 +0000" stop="20261030050000 +0000" channel="Pluto1"><title>Andere</title></programme>
</tv>'''


def test_parse_xmltv_time():
    assert parse_xmltv_time("20261030040000 +0000") == utc(2026, 10, 30, 4, 0, 0)
    assert parse_xmltv_time("20261030040000 +0200") == utc(2026, 10, 30, 2, 0, 0)
    assert parse_xmltv_time("20261030040000 -0130") == utc(2026, 10, 30, 5, 30, 0)
    assert parse_xmltv_time("20261030040000") == utc(2026, 10, 30, 4, 0, 0)  # ohne Zone: UTC
    assert parse_xmltv_time("202610300400") == utc(2026, 10, 30, 4, 0, 0)  # ohne Sekunden


def test_parse_xmltv_time_invalid():
    assert parse_xmltv_time("") is None
    assert parse_xmltv_time("morgen") is None
    assert parse_xmltv_time("20261330040000 +0000") is None  # Monat 13


def test_read_channels(tmp_path):
    p = tmp_path / "e.xml"
    p.write_text(XML, encoding="utf-8")
    assert read_channels(p) == [EpgChannel("ZDF.de", ("ZDF", "ZDF HD")), EpgChannel("Pluto1", ("Pluto Eins",))]


def test_read_programmes_filters_channel_and_window(tmp_path):
    p = tmp_path / "e.xml"
    p.write_text(XML, encoding="utf-8")
    lo, hi = utc(2026, 10, 30, 0, 0, 0), utc(2026, 10, 31, 0, 0, 0)
    got = list(read_programmes(p, {"ZDF.de"}, lo, hi))
    assert [g.title for g in got] == ["hallo deutschland", "Ohne Ende"]
    first, second = got
    assert (first.start, first.stop) == (utc(2026, 10, 30, 4, 0, 0), utc(2026, 10, 30, 4, 30, 0))
    assert first.desc == "Magazin & mehr" and first.category == "Magazin" and first.epg_id == "ZDF.de"
    assert second.stop is None and second.start == utc(2026, 10, 30, 4, 0, 0)  # 06:00 +0200


def test_gzip_and_plain_are_both_read(tmp_path):
    plain = tmp_path / "plain.xml"
    plain.write_text(XML, encoding="utf-8")
    gz = tmp_path / "x.xml.gz"
    gz.write_bytes(gzip.compress(XML.encode("utf-8")))
    assert read_channels(plain) == read_channels(gz)


def test_broken_xml_raises(tmp_path):
    import xml.etree.ElementTree as ET

    p = tmp_path / "bad.xml"
    p.write_text("<html><body>Fehler", encoding="utf-8")
    try:
        read_channels(p)
    except ET.ParseError:
        return
    raise AssertionError("ParseError erwartet")
