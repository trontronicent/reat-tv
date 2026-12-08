"""A favorite whose address changed (new id) hands everything over to the channel under the new address."""
from app.playlist import channel_id
from tests.conftest import SAMPLE, ZDF

MOVED = SAMPLE.replace("http://up.example/zdf/index.m3u8", "http://new.example/zdf/index.m3u8")
ZDF2 = channel_id("http://new.example/zdf/index.m3u8")


def swap_list(env, text):
    env.lists["text"] = text
    assert env.client.post("/api/playlist", json={"url": "http://other.example/list.m3u"}).status_code == 200


def setup_zdf(env):
    env.client.post("/api/favorite", json={"id": ZDF, "on": True})
    env.client.post("/api/rename", json={"id": ZDF, "name": "Zweites"})
    num = env.store.plex_numbers([ZDF])[ZDF]
    env.store.add_series({"id": "r1", "channel_id": ZDF, "channel_name": "ZDF", "title": "Krimi",
                          "skipped": [f"{ZDF}:100"], "have": {}})
    for rid, status in (("planned", "scheduled"), ("done", "completed"), ("lost", "failed")):
        env.store.add_recording({"id": rid, "channel_id": ZDF, "status": status, "start": 0, "stop": 1})
    return num


def test_moved_favorite_takes_rules_planned_recordings_and_plex_number_along(env):
    num = setup_zdf(env)
    swap_list(env, MOVED)
    chans = {c["id"]: c for c in env.client.get("/api/channels").json()}
    assert ZDF not in chans                                   # no dead "kept" copy left behind
    assert chans[ZDF2]["favorite"] and chans[ZDF2]["name"] == "Zweites"
    assert env.store.plex_numbers([ZDF2])[ZDF2] == num        # Plex keeps its channel
    rule = env.store.get_series("r1")
    assert rule["channel_id"] == ZDF2 and rule["skipped"] == [f"{ZDF2}:100"]
    assert env.store.get_recording("planned")["channel_id"] == ZDF2
    assert env.store.get_recording("done")["channel_id"] == ZDF     # history stays as it was
    assert env.store.get_recording("lost")["channel_id"] == ZDF


def test_ambiguous_successor_is_left_for_the_user(env):
    setup_zdf(env)
    twice = MOVED + '#EXTINF:-1 tvg-id="ZDF.de@SD",ZDF\nhttp://third.example/zdf/index.m3u8\n'
    swap_list(env, twice)
    assert env.store.get_series("r1")["channel_id"] == ZDF
    cands = env.client.get(f"/api/channels/{ZDF}/successors").json()
    assert {c["id"] for c in cands} == {ZDF2, channel_id("http://third.example/zdf/index.m3u8")}
    r = env.client.post("/api/channels/replace", json={"old": ZDF, "new": ZDF2}).json()
    assert r["rules"] == 1 and r["recordings"] == 1
    assert env.store.get_series("r1")["channel_id"] == ZDF2
    assert ZDF2 in env.store.favorites() and ZDF not in env.store.favorites()


def test_other_name_is_not_taken_automatically(env):
    setup_zdf(env)
    swap_list(env, MOVED.replace(",ZDF\n", ",ZDF HD\n"))
    assert env.store.get_series("r1")["channel_id"] == ZDF


def test_successors_rank_name_and_tvg_match_before_a_single_match(env):
    setup_zdf(env)
    extra = ('#EXTINF:-1 tvg-id="ZDF.de@SD",Zweites Deutsches\nhttp://tvg.example/zdf/index.m3u8\n'
             '#EXTINF:-1 tvg-id="ZDF.de@SD",ZDF\nhttp://both.example/zdf/index.m3u8\n')
    swap_list(env, MOVED + extra)
    ids = [c["id"] for c in env.client.get(f"/api/channels/{ZDF}/successors").json()]
    assert ids[-1] == channel_id("http://tvg.example/zdf/index.m3u8")     # only the tvg-id matches: last
    assert set(ids[:-1]) == {ZDF2, channel_id("http://both.example/zdf/index.m3u8")}


def test_guide_relevant_covers_favorites_rules_and_planned_recordings(env):
    from app.channels import ChannelBook
    from app.playlist import Playlist

    store = env.store
    store.set_favorite("fav", True, {"id": "fav", "name": "F", "url": "http://f"})
    store.add_series({"id": "r9", "channel_id": "rule-ch", "title": "x"})
    store.add_recording({"id": "a", "channel_id": "planned-ch", "status": "scheduled"})
    store.add_recording({"id": "b", "channel_id": "old-ch", "status": "completed"})
    book = ChannelBook(store, Playlist.__new__(Playlist))
    rel = book.guide_relevant()
    assert {"fav", "rule-ch", "planned-ch"} <= rel and "old-ch" not in rel
