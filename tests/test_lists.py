"""Gespeicherte Senderlisten."""
import time

import httpx

OTHER = "#EXTM3U\n#EXTINF:-1,Eins\nhttp://a.example/1.m3u8\n#EXTINF:-1,Zwei\nhttp://a.example/2.m3u8\n"


def lists(env):
    return env.client.get("/api/lists").json()


def urls(env):
    return [r["url"] for r in lists(env)["lists"]]


def test_a_loaded_list_is_remembered_with_its_size(env):
    assert env.client.post("/api/playlist", json={"url": "http://neu/liste.m3u"}).status_code == 200
    d = lists(env)
    assert d["active"] == "http://neu/liste.m3u"
    row = next(r for r in d["lists"] if r["url"] == "http://neu/liste.m3u")
    assert row["count"] == 3 and row["updated"]


def test_the_default_and_the_active_list_are_always_there(env):
    u = urls(env)
    assert env.settings.playlist_url in u and "http://pl/" in u


def test_a_failed_load_is_not_remembered(env):
    env.lists["text"] = "keine liste"
    assert env.client.post("/api/playlist", json={"url": "http://kaputt/x.m3u"}).status_code == 502
    assert "http://kaputt/x.m3u" not in urls(env)


def test_loading_twice_keeps_one_entry(env):
    for _ in range(2):
        env.client.post("/api/playlist", json={"url": "http://neu/liste.m3u"})
    assert urls(env).count("http://neu/liste.m3u") == 1


def test_a_list_can_be_removed_but_the_active_one_stays(env):
    env.client.post("/api/playlist", json={"url": "http://neu/a.m3u"})
    env.client.post("/api/playlist", json={"url": "http://neu/b.m3u"})
    env.client.post("/api/lists/remove", json={"url": "http://neu/a.m3u"})
    assert "http://neu/a.m3u" not in urls(env)
    env.client.post("/api/lists/remove", json={"url": "http://neu/b.m3u"})
    assert "http://neu/b.m3u" in urls(env)


def test_refreshing_another_list_only_updates_its_count(env):
    env.client.post("/api/lists/remember", json={"url": "http://neu/a.m3u"})
    env.lists["text"] = OTHER
    r = env.client.post("/api/lists/refresh", json={"url": "http://neu/a.m3u"}).json()
    assert next(x for x in r["lists"] if x["url"] == "http://neu/a.m3u")["count"] == 2
    assert r["active"] == "http://pl/"


def test_refreshing_the_active_list_replaces_it(env):
    env.lists["text"] = OTHER
    env.client.post("/api/lists/refresh", json={"url": "http://pl/"})
    assert len(env.client.get("/api/channels").json()) >= 2
    assert env.client.get("/api/state").json()["playlist"]["count"] == 2


def test_bad_addresses_are_refused(env):
    for path in ("remember", "refresh", "test"):
        assert env.client.post(f"/api/lists/{path}", json={"url": "ftp://x"}).status_code == 400


def test_a_saved_list_can_be_tested_without_loading_it_and_keeps_the_result(env):
    env.client.post("/api/lists/remember", json={"url": "http://neu/a.m3u"})
    env.lists["text"] = OTHER
    with env.client:
        assert env.client.post("/api/lists/test", json={"url": "http://neu/a.m3u"}).status_code == 202
        for _ in range(100):
            if not env.client.get("/api/testrun").json()["running"]:
                break
            time.sleep(0.05)
        row = next(x for x in lists(env)["lists"] if x["url"] == "http://neu/a.m3u")
    assert row["ok"] + row["offline"] == 2 and row["tested"]
    assert env.client.get("/api/state").json()["playlist"]["url"] == "http://pl/"


def test_filters_are_saved_replaced_and_removed(env):
    f = {"name": " Schweiz ", "q": "", "country": "ch", "group": "", "health": "ok"}
    assert env.client.post("/api/filters", json=f).json() == [{**f, "name": "Schweiz"}]
    f["country"] = "de"
    rows = env.client.post("/api/filters", json=f).json()
    assert len(rows) == 1 and rows[0]["country"] == "de"
    assert env.client.get("/api/filters").json() == rows
    assert env.client.post("/api/filters/remove", json={"name": "Schweiz"}).json() == []


def test_a_filter_needs_a_name(env):
    assert env.client.post("/api/filters", json={"name": "  "}).status_code == 400
