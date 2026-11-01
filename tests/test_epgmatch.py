from app.epgmatch import match_epgshare, match_pluto, normalize
from app.playlist import Channel
from app.xmltv import EpgChannel


def ch(cid, name, tvg, url="http://x.example/y.m3u8"):
    return Channel(id=cid, name=name, url=url, tvg_id=tvg)


def test_normalize():
    assert normalize("ARD.alpha.de") == "ardalphade"
    assert normalize("Das Erste (HD)") == "daserstehd"
    assert normalize("") == ""


def test_pluto_matches_24_hex_id_in_stream_url():
    chans = [
        ch("p1", "00s Replay", "00sReplay.us@SD", "https://jmp2.uk/plu-62ba60f059624e000781c436.m3u8"),
        ch("p2", "Andere", "A.us@SD", "https://jmp2.uk/plu-aaaaaaaaaaaaaaaaaaaaaaaa.m3u8"),
        ch("p3", "Ohne ID", "B.us@SD", "http://x.example/live"),
    ]
    epg = [EpgChannel("62ba60f059624e000781c436", ("00s Replay",)), EpgChannel("ffffffffffffffffffffffff", ("X",))]
    assert match_pluto(chans, epg) == {"p1": "62ba60f059624e000781c436"}


def test_epgshare_exact_id_without_quality_suffix():
    assert match_epgshare([ch("a", "ZDF", "ZDF.de@SD")], [EpgChannel("ZDF.de", ("ZDF",))]) == {"a": "ZDF.de"}


def test_epgshare_normalized_id():
    got = match_epgshare([ch("b", "ARD alpha", "ARDalpha.de@SD")], [EpgChannel("ARD.alpha.de", ("ARD alpha",))])
    assert got == {"b": "ARD.alpha.de"}


def test_epgshare_name_fallback_ignores_brackets():
    got = match_epgshare([ch("c", "ProSieben (1080p)", "ProSiebenFoo.de@SD")], [EpgChannel("ProSieben.de", ("ProSieben",))])
    assert got == {"c": "ProSieben.de"}


def test_epgshare_name_match_in_wrong_country_is_rejected():
    got = match_epgshare([ch("d", "Das Erste (720p)", "DasErste.at@SD")], [EpgChannel("Das.Erste.de", ("Das Erste",))])
    assert got == {}


def test_epgshare_ambiguity_prefers_exact_then_gives_up():
    epg = [EpgChannel("A.B.de", ("A B",)), EpgChannel("AB.de", ("AB",))]
    assert match_epgshare([ch("e", "Egal", "AB.de@SD")], epg) == {"e": "AB.de"}
    assert match_epgshare([ch("f", "Egal", "a_b.de@SD")], epg) == {}


def test_epgshare_ignores_channels_without_ids_or_names():
    assert match_epgshare([ch("g", "", "")], [EpgChannel("X.de", ("X",))]) == {}
