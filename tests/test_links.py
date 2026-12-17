"""Plugins, die ablaufende Stream-Adressen erneuern."""
import logging

import pytest

from app import epgplugins
from app.epgplugins import Plugin
from app.links import EVERY, MARGIN, MAX_404_RETRIES, RETRY, RETRY_404, Links, write_link
from app.playlist import Channel, Playlist, channel_id, parse_m3u

LIST = ('#EXTM3U\r\n#EXTINF:-1 tvg-id="A.de" rktv-plugin="mein" rktv-origin=" https://quelle.example/a" group-title="X",Eins\r\n'
        'https://cdn.example/alt.m3u8\r\n\r\n#EXTINF:-1,Zwei\r\nhttps://cdn.example/zwei.m3u8\r\n')


def test_the_id_stays_when_the_link_changes():
    a = parse_m3u(LIST)[0]
    b = parse_m3u(LIST.replace("alt.m3u8", "neu.m3u8"))[0]
    assert a.id == b.id and a.url != b.url
    assert (a.plugin, a.origin) == ("mein", "https://quelle.example/a")      # Leerzeichen am Anfang stören nicht


def test_channels_without_plugin_keep_their_id():
    ch = parse_m3u(LIST)[1]
    assert ch.id == channel_id("https://cdn.example/zwei.m3u8") and not ch.plugin


def test_only_the_link_changes_in_the_file(tmp_path):
    f = tmp_path / "l.m3u"
    f.write_bytes(LIST.encode("utf-8"))
    write_link(str(f), "https://cdn.example/alt.m3u8", "https://cdn.example/neu.m3u8")
    assert f.read_bytes() == LIST.replace("alt.m3u8", "neu.m3u8").encode("utf-8")
    assert not list(tmp_path.glob("*.tmp"))


def test_an_unknown_link_leaves_the_file_alone(tmp_path):
    f = tmp_path / "l.m3u"
    f.write_bytes(LIST.encode("utf-8"))
    with pytest.raises(ValueError):
        write_link(str(f), "https://gibt.es/nicht", "https://x/")
    assert f.read_bytes() == LIST.encode("utf-8")


class World:
    def __init__(self, tmp_path, answer):
        self.file = tmp_path / "l.m3u"
        self.file.write_bytes(LIST.encode("utf-8"))
        self.t = [1000.0]
        self.answer = answer
        self.calls = []
        self.events = []
        self.pl = Playlist(str(self.file), tmp_path / "cache.m3u")
        self.pl.refresh(force=True)
        self.plugin = Plugin("plugin:mein", "Mein", "python", tmp_path / "mein.py")
        self.links = Links(self.pl, lambda name: self.plugin if name == "mein" else None, tmp_path / "w",
                           lambda cid, restart: self.events.append((cid, restart)), clock=lambda: self.t[0])

    @property
    def ch(self):
        return self.pl.channels[0]


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path, ("https://cdn.example/neu.m3u8", None))

    def resolve(plugin, ch, work):
        w.calls.append(ch.url)
        if isinstance(w.answer, Exception):
            raise w.answer
        return w.answer
    monkeypatch.setattr(epgplugins, "resolve", resolve)
    return w


def test_a_new_link_lands_in_the_list_and_the_channel_keeps_its_id(world):
    cid = world.ch.id
    world.links.tick(set())
    assert world.ch.id == cid and world.ch.url == "https://cdn.example/neu.m3u8"
    assert b"neu.m3u8" in world.file.read_bytes() and world.events == [(cid, False)]


def test_without_expiry_a_running_stream_is_left_alone(world):
    world.links.tick({world.ch.id})
    assert world.events == [(world.ch.id, False)]


def test_a_running_stream_restarts_when_its_link_expires(world):
    world.answer = ("https://cdn.example/neu.m3u8", 9000)
    world.links.tick({world.ch.id})
    assert world.events == [(world.ch.id, True)]


def test_the_same_link_changes_nothing(world):
    world.answer = ("https://cdn.example/alt.m3u8", None)
    world.links.tick(set())
    assert world.events == [] and len(world.calls) == 1


def test_renewal_comes_before_the_expiry_and_not_every_minute(world):
    world.answer = ("https://cdn.example/alt.m3u8", 10_000)
    world.links.tick(set())
    world.t[0] = 10_000 - MARGIN - 1
    world.links.tick(set())
    assert len(world.calls) == 1
    world.t[0] = 10_000 - MARGIN
    world.links.tick(set())
    assert len(world.calls) == 2


def test_without_expiry_it_checks_every_half_hour(world):
    world.answer = ("https://cdn.example/alt.m3u8", None)
    world.links.tick(set())
    world.t[0] += EVERY - 1
    world.links.tick(set())
    world.t[0] += 1
    world.links.tick(set())
    assert len(world.calls) == 2


def test_a_failure_keeps_the_old_link_and_tries_again_later(world):
    world.answer = RuntimeError("Seite weg")
    world.links.tick(set())
    world.t[0] += RETRY - 1
    world.links.tick(set())
    assert len(world.calls) == 1 and world.ch.url == "https://cdn.example/alt.m3u8"
    world.t[0] += EVERY + 1
    world.links.tick(set())
    assert len(world.calls) == 2


def test_a_missing_plugin_is_reported_once(world, caplog):
    world.links.find = lambda name: None
    with caplog.at_level(logging.WARNING, logger="reat-tv"):
        world.links.tick(set())
        world.t[0] += EVERY + 1
        world.links.tick(set())
    assert world.calls == [] and len([r for r in caplog.records if "switched off" in r.message]) == 1


def test_lists_from_the_web_are_left_alone(world):
    world.pl.url = "https://liste.example/x.m3u"
    world.links.tick(set())
    assert world.calls == []


# ---- echte Prozesse

def plugin_file(tmp_path, text):
    f = tmp_path / "mein.py"
    f.write_text(text, encoding="utf-8")
    return Plugin("plugin:mein", "Mein", "python", f)


CH = Channel(id="a", name="Eins", url="https://cdn.example/alt.m3u8", plugin="mein", origin="https://quelle.example/a")


def test_a_plugin_gets_the_origin_and_answers_with_a_link(tmp_path):
    p = plugin_file(tmp_path, 'def stream_url(ctx):\n    return ctx.channel.origin + "/neu.m3u8"\n')
    assert epgplugins.resolve(p, CH, tmp_path / "w") == ("https://quelle.example/a/neu.m3u8", None)


def test_a_plugin_may_say_when_the_link_expires(tmp_path):
    p = plugin_file(tmp_path, 'def stream_url(ctx):\n    return {"url": "https://x.example/a.m3u8", "expires": 5000}\n')
    assert epgplugins.resolve(p, CH, tmp_path / "w") == ("https://x.example/a.m3u8", 5000)


@pytest.mark.parametrize("answer", ['"ftp://x"', "None", '{"expires": 1}', '{"url": "https://x/", "expires": "bald"}'])
def test_a_bad_answer_is_refused(tmp_path, answer):
    p = plugin_file(tmp_path, f"def stream_url(ctx):\n    return {answer}\n")
    with pytest.raises(RuntimeError):
        epgplugins.resolve(p, CH, tmp_path / "w")


def test_parallel_runs_of_one_plugin_do_not_share_files(tmp_path):
    """Link renewal and the guide fetch may run the same plugin at the same time: each needs its own files."""
    import dataclasses
    from concurrent.futures import ThreadPoolExecutor
    p = plugin_file(tmp_path, 'import time\ndef stream_url(ctx):\n    time.sleep(1)\n'
                              '    return ctx.channel.origin + "/neu.m3u8"\n')
    chans = [dataclasses.replace(CH, id=f"c{i}", origin=f"https://quelle.example/{i}") for i in range(4)]
    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(lambda c: epgplugins.resolve(p, c, tmp_path / "w")[0], chans))
    assert answers == [f"https://quelle.example/{i}/neu.m3u8" for i in range(4)]


def test_a_guide_plugin_without_fetch_is_no_error(tmp_path):
    p = plugin_file(tmp_path, "def stream_url(ctx):\n    return None\n")
    assert epgplugins.run(p, [CH], 0, 1, tmp_path / "w") == []


def test_a_plugin_without_origin_keeps_the_id_of_its_address():
    text = '#EXTM3U\n#EXTINF:-1 rktv-plugin="mein",A\nhttps://x.example/a\n#EXTINF:-1 rktv-plugin="mein",B\nhttps://x.example/b\n'
    a, b = parse_m3u(text)
    assert a.id == channel_id("https://x.example/a") and a.id != b.id


def test_a_favorite_follows_its_channel_to_the_new_id(env):
    url = "https://x.example/a.m3u8"
    env.lists["text"] = f'#EXTM3U\n#EXTINF:-1,A\n{url}\n'
    env.client.post("/api/playlist", json={"url": "http://l/1.m3u"})
    old = channel_id(url)
    env.client.post("/api/favorite", json={"id": old, "on": True})
    env.client.post("/api/rename", json={"id": old, "name": "Meiner"})
    number = env.client.get("/lineup.json").json()[0]["GuideNumber"]
    env.lists["text"] = f'#EXTM3U\n#EXTINF:-1 rktv-plugin="p" rktv-origin="http://o/",A\n{url}\n'
    env.client.post("/api/playlist", json={"url": "http://l/2.m3u"})
    rows = env.client.get("/api/channels").json()
    assert len(rows) == 1 and rows[0]["id"] != old and rows[0]["favorite"] and rows[0]["name"] == "Meiner"
    assert env.client.get("/lineup.json").json()[0]["GuideNumber"] == number


def test_404_retries_up_to_three_times_with_one_minute_interval(world):
    world.answer = ("https://cdn.example/alt.m3u8", 10_000)
    world.links.tick(set())
    assert len(world.calls) == 1

    world.links.report_404(world.ch.id)
    world.links.tick(set())
    assert len(world.calls) == 2

    world.t[0] += RETRY_404 - 1
    world.links.tick(set())
    assert len(world.calls) == 2

    world.t[0] += 1
    world.links.tick(set())
    assert len(world.calls) == 3

    world.t[0] += RETRY_404
    world.links.tick(set())
    assert len(world.calls) == 4

    world.t[0] += RETRY_404
    world.links.tick(set())
    assert len(world.calls) == 4

    world.links.report_404(world.ch.id)
    world.links.tick(set())
    assert len(world.calls) == 4


def test_404_retry_stops_when_new_link_arrives_and_restarts_active_stream(world):
    world.answer = ("https://cdn.example/alt.m3u8", None)
    world.links.tick(set())

    world.links.report_404(world.ch.id)
    world.answer = ("https://cdn.example/neu.m3u8", None)
    world.links.tick({world.ch.id})
    assert world.ch.url == "https://cdn.example/neu.m3u8"
    assert world.events == [(world.ch.id, True)]

    world.t[0] += RETRY_404
    world.links.tick({world.ch.id})
    assert len(world.calls) == 2

    world.links.report_404(world.ch.id)
    world.links.tick(set())
    assert len(world.calls) == 3


def test_404_ignored_for_channel_without_plugin(world):
    other = world.pl.channels[1]
    world.links.report_404(other.id)
    assert MAX_404_RETRIES == 3 and RETRY_404 == 60
    assert world.links._retry_404_left == {}
