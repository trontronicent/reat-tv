import os
import time

from app.playlist import Channel, Playlist, channel_id, country_from_tvg_id, parse_m3u

def test_dash_urls_are_detected():
    from app.playlist import Channel
    mk = lambda u: Channel(id="x", name="n", url=u)  # noqa: E731
    assert mk("https://h/live/vox/browser-dash/vox.mpd").is_dash
    assert mk("https://h/a/B.MPD?token=1").is_dash
    assert not mk("https://h/a/index.m3u8?x=/b.mpd").is_dash
    assert not mk("https://h/a/live.ts").is_dash


SAMPLE = '''#EXTM3U
#EXTINF:-1 tvg-id="00sReplay.us@SD" tvg-logo="http://l/a.png" group-title="Movies",00s Replay
https://jmp2.uk/plu-1.m3u8
#EXTINF:-1 tvg-id="1Plus1International.ua@SD" tvg-logo="http://l/b.png" http-user-agent="Mozilla/5.0 X" group-title="General",1+1 International
#EXTVLCOPT:http-user-agent=Mozilla/5.0 X
#EXTVLCOPT:http-referrer=https://ref.example/
http://158.101.222.193:88/play.php?id=1
#EXTINF:-1 tvg-id="NoCountry" group-title="A, B",Name, with comma
http://x.example/c.m3u8
#EXTINF:-1 group-title="Broken",No URL follows
#EXTINF:-1 tvg-id="Dup.de@SD" group-title="General",Dup One
http://dup.example/d.m3u8
#EXTINF:-1 tvg-id="Dup.de@HD" group-title="General",Dup Two
http://dup.example/d.m3u8
'''


def test_country_from_tvg_id():
    assert country_from_tvg_id("ZDF.de@SD") == "de"
    assert country_from_tvg_id("Foo.bar.us@HD") == "us"
    assert country_from_tvg_id("Plain.uk") == "uk"
    assert country_from_tvg_id("NoCountry") == ""
    assert country_from_tvg_id("") == ""


def test_parse_basic_fields():
    ch = parse_m3u(SAMPLE)[0]
    assert ch.name == "00s Replay"
    assert ch.url == "https://jmp2.uk/plu-1.m3u8"
    assert ch.logo == "http://l/a.png"
    assert ch.group == "Movies"
    assert ch.country == "us"
    assert ch.tvg_id == "00sReplay.us@SD"
    assert ch.id == channel_id(ch.url)
    assert len(ch.id) == 12


def test_parse_user_agent_and_referrer():
    ch = parse_m3u(SAMPLE)[1]
    assert ch.name == "1+1 International"
    assert ch.user_agent == "Mozilla/5.0 X"
    assert ch.referrer == "https://ref.example/"
    assert ch.url == "http://158.101.222.193:88/play.php?id=1"


def test_parse_comma_inside_quoted_attribute_and_name():
    ch = parse_m3u(SAMPLE)[2]
    assert ch.group == "A, B"
    assert ch.name == "Name, with comma"
    assert ch.country == ""


def test_parse_skips_extinf_without_url():
    names = [c.name for c in parse_m3u(SAMPLE)]
    assert "No URL follows" not in names


def test_playlist_dedupes_same_url(tmp_path):
    pl = Playlist("http://pl/", tmp_path / "p.m3u", fetch=lambda u: SAMPLE)
    assert pl.refresh(force=True) is True
    urls = [c.url for c in pl.channels]
    assert urls.count("http://dup.example/d.m3u8") == 1
    assert pl.get(channel_id("http://dup.example/d.m3u8")).name == "Dup One"


def test_playlist_cache_roundtrip(tmp_path):
    cache = tmp_path / "p.m3u"
    Playlist("http://pl/", cache, fetch=lambda u: SAMPLE).refresh(force=True)
    fresh = Playlist("http://pl/", cache, fetch=lambda u: (_ for _ in ()).throw(AssertionError("no fetch")))
    fresh.load()
    assert len(fresh.channels) == 4
    assert fresh.refresh() is False  # cache frisch -> kein Abruf


def test_playlist_refresh_when_stale(tmp_path):
    cache = tmp_path / "p.m3u"
    calls = []
    pl = Playlist("http://pl/", cache, refresh_seconds=60, fetch=lambda u: calls.append(u) or SAMPLE)
    pl.refresh(force=True)
    old = time.time() - 3600
    os.utime(cache, (old, old))
    assert pl.refresh() is True
    assert len(calls) == 2


def test_playlist_error_keeps_old_list(tmp_path):
    cache = tmp_path / "p.m3u"
    pl = Playlist("http://pl/", cache, fetch=lambda u: SAMPLE)
    pl.refresh(force=True)

    def boom(u):
        raise RuntimeError("offline")

    pl._fetch = boom
    assert pl.refresh(force=True) is False
    assert pl.error == "Playlist nicht ladbar (RuntimeError)"
    assert len(pl.channels) == 4


def test_set_url_failure_restores_old_url(tmp_path):
    pl = Playlist("http://old/", tmp_path / "p.m3u", fetch=lambda u: SAMPLE if u == "http://old/" else "garbage")
    pl.refresh(force=True)
    assert pl.set_url("http://new/") is False
    assert pl.url == "http://old/"
    assert pl.error
    assert pl.set_url("http://old/") is True


def test_netplus_dash_is_read_as_hls_and_others_stay():
    c = Channel("a" * 12, "VOX", "https://viamotionhsi.netplus.ch/live/eds/vox/browser-dash/vox.mpd").preferred()
    assert c.url == "https://viamotionhsi.netplus.ch/live/eds/vox/browser-HLS8/vox.m3u8" and not c.is_dash
    other = Channel("a" * 12, "X", "https://cdn.example.com/live/browser-dash/a.mpd")
    assert other.preferred() is other and other.is_dash


def test_a_failed_download_gives_a_message_without_the_text_of_the_operating_system(tmp_path):
    def fail(url):
        raise OSError("Der Zielcomputer verweigerte die Verbindung")
    pl = Playlist("http://pl/", tmp_path / "p.m3u", fetch=fail)
    assert pl.refresh(force=True) is False and pl.error == "Playlist nicht ladbar (OSError)"
