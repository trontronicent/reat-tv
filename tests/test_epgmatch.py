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


def test_epgshare_strips_quality_tokens_and_aliases():
    epg = [
        EpgChannel("ORF.3.at", ("ORF 3",)),
        EpgChannel("ZDFinfo.de", ("ZDFinfo",)),
        EpgChannel("SRF.zwei.ch", ("SRF zwei",)),
        EpgChannel("NITRO.de", ("NITRO",)),
        EpgChannel("nick.de", ("nick",)),
        EpgChannel("Nickelodeon.ch", ("Nickelodeon",)),
    ]
    chans = [
        ch("o", "ORF III HD (720p)", "ORFIII.at@HD"),
        ch("z", "zdf info HD", "zdfinfohd.de"),
        ch("s", "SRF2 FHD", "SRF2.ch"),
        ch("n", "nitro. HD", "rtlnitro.de"),
        ch("k", "comedy central+1 D", "nickelodeon.de"),
    ]
    assert match_epgshare(chans, epg) == {
        "o": "ORF.3.at",
        "z": "ZDFinfo.de",
        "s": "SRF.zwei.ch",
        "n": "NITRO.de",
        "k": "nick.de",
    }


def test_epgshare_uhd_channel_in_epg_is_its_own_channel():
    # "CANAL+ UHD" in the EPG is another programme: it must neither take "Canal+ HD" nor block it
    epg = [EpgChannel("CANAL+.fr", ("CANAL+",)), EpgChannel("CANAL+.UHD.fr", ("CANAL+ UHD",))]
    assert match_epgshare([ch("c", "Canal+ HD", "CanalPlus.fr")], epg) == {"c": "CANAL+.fr"}
    assert match_epgshare([ch("u", "CANAL+ UHD", "")], epg) == {"u": "CANAL+.UHD.fr"}
    # in a playlist UHD is only the stream quality
    assert match_epgshare([ch("p", "3+ UHD", "3Plus.ch@SD")], [EpgChannel("3+.ch", ("3+",))]) == {"p": "3+.ch"}


def test_epgshare_us2_suffix_and_east_feed_disambiguation():
    epg = [
        EpgChannel("Syfy.HD.us2", ("Syfy HD",)),
        EpgChannel("Syfy.HD.(Pacific).us2", ("Syfy HD (Pacific)",)),
        EpgChannel("SyFy.de", ("SyFy",)),
    ]
    assert match_epgshare([ch("sy", "SYFY (720p)", "SYFY.us@East")], epg) == {"sy": "Syfy.HD.us2"}
    assert match_epgshare([ch("syp", "SYFY", "SYFY.us@Pacific")], epg) == {"syp": "Syfy.HD.(Pacific).us2"}
