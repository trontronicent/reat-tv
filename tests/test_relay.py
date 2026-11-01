"""Übergangsbild: Vermittler-Playlist, Umschalten zwischen Logo und Sender, Rückfälle."""
import asyncio

import pytest

from app import relay
from app.relay import Relay, Seg
from tests.conftest import ZDF, build_env, ui_js
from tests.test_plex_marker import fav

SLATE = b"SLATE"


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FakeSource:
    def __init__(self):
        self.segs: list[Seg] | None = []
        self.data: dict[str, bytes | None] = {}
        self.alive_flag = True

    async def segments(self):
        return self.segs

    async def fetch(self, seg):
        return self.data.get(seg.id, b"X" * 10)

    def alive(self):
        return self.alive_flag


def lines(rel):
    return rel.playlist("/r/").splitlines()


def run(coro):
    return asyncio.run(coro)


async def settle():
    for _ in range(5):
        await asyncio.sleep(0)


# ---- Playlist

def test_it_starts_with_the_logo_so_the_player_gets_something_at_once():
    rel = Relay(FakeSource(), SLATE, Clock())
    pl = lines(rel)
    assert pl[:4] == ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:2", "#EXT-X-MEDIA-SEQUENCE:0"]
    assert pl.count("#EXTINF:2.000,") == 2
    # jedes Logo-Stück beginnt mit denselben Zeitstempeln: dazwischen muss eine Unterbrechung stehen (sonst überlappen sie,
    # und der Player dehnt den Ton auf die doppelte Länge: halbe Tonhöhe)
    assert pl.count("#EXT-X-DISCONTINUITY") == 1 and pl.index("#EXT-X-DISCONTINUITY") > pl.index("/r/0.ts")
    assert "/r/0.ts" in pl and "/r/1.ts" in pl


def test_real_segments_follow_the_logo_after_a_discontinuity():
    async def go():
        clock, src = Clock(), FakeSource()
        rel = Relay(src, SLATE, clock)
        rel.playlist()
        src.segs = [Seg("a.ts", 6.0)]
        await rel.step()
        await settle()
        clock.t += 0.5
        pl = rel.playlist("/r/").splitlines()
        i = next(k for k, ln in enumerate(pl) if ln == "#EXT-X-DISCONTINUITY" and pl[k + 1] == "#EXTINF:6.000,")
        assert pl[i + 2] == "/r/2.ts"
        assert rel.segment(2) == b"X" * 10 and rel.segment(0) == SLATE
        assert "#EXT-X-TARGETDURATION:6" in pl
    run(go())


def test_the_logo_comes_back_when_the_source_stalls_and_leaves_again():
    async def go():
        clock, src = Clock(), FakeSource()
        rel = Relay(src, SLATE, clock)
        rel.playlist()
        src.segs = [Seg("a.ts", 6.0)]
        await rel.step()
        await settle()
        clock.t += 0.5
        rel.playlist()
        kinds = lambda: [e.kind for e in rel.entries]
        assert kinds()[-1] == "seg"
        clock.t += 14                                   # nichts Neues: der Vorlauf ist aufgebraucht
        rel.playlist()
        i = max(k for k, e in enumerate(rel.entries) if e.kind == "seg")
        assert kinds()[-1] == "slate" and rel.entries[i + 1].kind == "slate" and rel.entries[i + 1].disc   # Unterbrechung nach dem Sender
        src.segs = [Seg("a.ts", 6.0), Seg("b.ts", 6.0)]
        await rel.step()
        await settle()
        clock.t += 1
        rel.playlist()
        assert kinds()[-1] == "seg" and rel.entries[-1].disc and rel.entries[-1].id == "b.ts"
    run(go())


def test_no_logo_flash_for_a_short_delay():
    async def go():
        clock, src = Clock(), FakeSource()
        rel = Relay(src, SLATE, clock)
        rel.playlist()
        src.segs = [Seg("a.ts", 6.0)]
        await rel.step()
        await settle()
        clock.t += 0.5
        rel.playlist()
        n = len(rel.entries)
        clock.t += 5.5                                  # Vorlauf noch über der Logo-Schwelle: abwarten
        rel.playlist()
        assert len(rel.entries) == n
    run(go())


def test_old_backlog_of_the_source_is_skipped_at_the_start():
    async def go():
        src = FakeSource()
        src.segs = [Seg(f"s{i}.ts", 6.0) for i in range(8)]
        rel = Relay(src, SLATE, Clock())
        await rel.step()
        assert [s.id for s in rel.queue] == ["s5.ts", "s6.ts", "s7.ts"]
        await rel.step()                                # nichts doppelt
        assert len(rel.queue) == 3
    run(go())


def test_window_slides_and_discontinuity_sequence_counts_the_removed_ones():
    clock = Clock()
    rel = Relay(FakeSource(), SLATE, clock)
    rel.playlist()
    for i in range(12):                                 # laufend Logo-Stücke, ohne dass etwas ankommt
        clock.t += 2
        rel.playlist()
    assert len(rel.entries) == relay.WINDOW
    assert rel.entries[0].seq == rel.next_seq - relay.WINDOW
    assert rel.disc_dropped == rel.next_seq - relay.WINDOW - 1       # jedes Logo-Stück hat eine (außer dem allerersten)
    assert rel.segment(rel.next_seq - relay.HISTORY) == SLATE and rel.segment(0) is None   # sehr alte sind weg


def test_discontinuity_sequence_goes_up_when_a_marked_entry_leaves_the_window():
    async def go():
        clock, src = Clock(), FakeSource()
        rel = Relay(src, SLATE, clock)
        rel.playlist()
        src.segs = [Seg("a.ts", 6.0)]
        await rel.step()
        await settle()
        for _ in range(14):
            clock.t += 3
            rel.playlist()
        assert rel.disc_dropped >= 1
        assert f"#EXT-X-DISCONTINUITY-SEQUENCE:{rel.disc_dropped}" in rel.playlist()
    run(go())


def test_failed_downloads_are_left_out():
    async def go():
        clock, src = Clock(), FakeSource()
        src.data["bad.ts"] = None
        rel = Relay(src, SLATE, clock)
        rel.playlist()
        src.segs = [Seg("bad.ts", 6.0), Seg("good.ts", 6.0)]
        await rel.step()
        await settle()
        clock.t += 1
        rel.playlist()
        assert [e.id for e in rel.entries if e.kind == "seg"] == ["good.ts"]
    run(go())


# ---- Quellen, die man so nicht vermitteln kann

@pytest.mark.parametrize("text", ["#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI=\"k\"\n#EXTINF:4,\na.ts\n",
                                  "#EXTM3U\n#EXT-X-MAP:URI=\"init.mp4\"\n#EXTINF:4,\na.m4s\n",
                                  "#EXTM3U\n#EXTINF:4,\na.ts\n#EXT-X-ENDLIST\n", "#EXTM3U\n"])
def test_unsupported_playlists_are_refused(text):
    assert relay.parse_media(text, "http://x/") is None


def test_media_playlist_is_parsed_with_absolute_urls():
    segs = relay.parse_media("#EXTM3U\n#EXTINF:4.5,\nsub/a.ts\n#EXTINF:4,\nhttp://y/b.ts\n", "http://x/live/index.m3u8")
    assert [(s.id, s.dur) for s in segs] == [("http://x/live/sub/a.ts", 4.5), ("http://y/b.ts", 4.0)]


class FakeHttp:
    def __init__(self, pages):
        self.pages, self.asked = pages, []

    async def get(self, url, headers=None, timeout=None):
        self.asked.append(url)
        body = self.pages.get(url)

        class R:
            status_code = 200 if body is not None else 404
            text = body or ""
            content = (body or "").encode()
        R.url = url
        return R


def test_http_source_resolves_a_master_playlist_once():
    from app.streamtest import pick_variant
    pages = {"http://x/m.m3u8": "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1,RESOLUTION=640x360\nlow.m3u8\n"
                                "#EXT-X-STREAM-INF:BANDWIDTH=9,RESOLUTION=1920x1080\nhigh.m3u8\n",
             "http://x/high.m3u8": "#EXTM3U\n#EXTINF:4,\na.ts\n"}
    http = FakeHttp(pages)
    src = relay.HttpSource(http, "http://x/m.m3u8", {}, pick_variant)
    segs = run(src.segments())
    assert [s.id for s in segs] == ["http://x/a.ts"]
    run(src.segments())
    assert http.asked.count("http://x/m.m3u8") == 1                 # der Master wird nur einmal gelesen


def test_http_source_gives_up_on_encrypted_streams_only_at_the_start():
    from app.streamtest import pick_variant
    http = FakeHttp({"http://x/a.m3u8": "#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI=\"k\"\n#EXTINF:4,\na.ts\n"})
    assert run(relay.HttpSource(http, "http://x/a.m3u8", {}, pick_variant).segments()) is None
    assert run(relay.HttpSource(FakeHttp({}), "http://x/none.m3u8", {}, pick_variant).segments()) is None


# ---- Lebenslauf

def test_it_closes_when_nobody_watches_any_more():
    async def go():
        clock = Clock()
        rel = Relay(FakeSource(), SLATE, clock)
        rel.playlist()
        clock.t += relay.IDLE_SECONDS + 1
        await asyncio.wait_for(rel.run(), 5)
        assert rel.closed and not rel.failed
    run(go())


def test_it_gives_up_when_the_own_ffmpeg_is_dead_and_never_delivered(monkeypatch):
    async def go():
        src = FakeSource()
        src.alive_flag = False
        rel = Relay(src, SLATE, Clock())
        monkeypatch.setattr(relay, "POLL", 0.01)
        await asyncio.wait_for(rel.run(), 5)
        assert rel.failed and rel.closed
    run(go())


# ---- im Server

@pytest.fixture
def slate_env(tmp_path):
    return build_env(tmp_path, slate="light")


def test_stream_returns_the_relay_playlist_with_the_logo_first(slate_env):
    r = slate_env.client.get(f"/stream/{ZDF}.m3u8?t=box")
    assert r.status_code == 200 and "mpegurl" in r.headers["content-type"].lower()
    assert f"/relay/{ZDF}/0.ts" in r.text and "#EXT-X-MEDIA-SEQUENCE:0" in r.text
    assert slate_env.client.get(f"/relay/{ZDF}/0.ts").content == b"SLATE"
    assert slate_env.client.get(f"/relay/{ZDF}/99.ts").status_code == 404
    assert slate_env.client.get("/relay/nope/0.ts").status_code == 404


def test_off_leaves_the_stream_untouched(env):
    r = env.client.get(f"/stream/{ZDF}.m3u8")
    assert "/relay/" not in r.text and "/p?u=" in r.text


def test_unsupported_source_falls_back_to_the_old_way(slate_env):
    slate_env.lists["text"] += "#EXTINF:-1,Keyed\nhttp://up.example/keyed/index.m3u8\n"
    slate_env.client.post("/api/playlist", json={"url": "http://pl2/"})
    from app.playlist import channel_id
    cid = channel_id("http://up.example/keyed/index.m3u8")
    r = slate_env.client.get(f"/stream/{cid}.m3u8")
    assert r.status_code == 200 and "/relay/" not in r.text and "/p?u=" in r.text


def test_scaled_streams_start_with_the_logo_instead_of_making_the_player_wait(slate_env):
    slate_env.sources[ZDF] = {"height": 576}
    slate_env.client.post("/api/quality", json={"target": "browser", "tier": "good", "height": 1080})
    slate_env.tx.playlist = None                        # ffmpeg liefert noch nichts
    r = slate_env.client.get(f"/stream/{ZDF}.m3u8?t=browser")
    assert r.status_code == 200 and f"/relay/{ZDF}-lanczos1080h264/0.ts" in r.text
    assert slate_env.tx.started == [(ZDF, "nvenc")]


def test_slate_setting_is_saved_and_checked(env):
    assert env.client.get("/api/slate").json()["mode"] == "off"
    assert env.client.post("/api/slate", json={"mode": "light"}).json()["mode"] == "light"
    assert env.client.post("/api/slate", json={"mode": "wild"}).status_code == 400
    assert env.client.get("/api/slate").json()["modes"] == ["off", "light", "full"]


def test_plex_prebuffer_changes_nothing_in_the_data(slate_env):
    fav(slate_env, ZDF)
    r = slate_env.client.get("/auto/v1")
    assert r.status_code == 200 and r.content == b"".join(slate_env.ts.chunks)


def test_settings_page_has_the_slate_switch(env):
    assert 'id="slateMode"' in env.client.get("/").text
    lines = ui_js(env).splitlines()
    assert "loadSlate();" in lines and any("/api/slate" in ln for ln in lines)


def test_every_logo_piece_after_the_first_is_marked_as_a_discontinuity():
    clock = Clock()
    rel = Relay(FakeSource(), SLATE, clock)
    rel.playlist()
    for _ in range(6):
        clock.t += 2
        rel.playlist()
    slates = [e for e in rel.entries if e.kind == "slate"]
    assert len(slates) >= 5 and all(e.disc for e in slates[1:])
