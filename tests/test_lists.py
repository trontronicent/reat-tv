"""Gespeicherte Senderlisten."""
import time

import httpx
from fastapi.testclient import TestClient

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


def write_list(tmp_path, name="meine.m3u", text=OTHER, encoding="utf-8"):
    f = tmp_path / name
    f.write_text(text, encoding=encoding)
    return str(f)


def test_a_local_file_loads_like_a_list_and_is_remembered(env, tmp_path):
    path = write_list(tmp_path)
    assert env.client.post("/api/playlist", json={"url": path}).json()["count"] == 2
    d = lists(env)
    assert d["active"] == path and next(r for r in d["lists"] if r["url"] == path)["count"] == 2
    assert [c["name"] for c in env.client.get("/api/channels").json()] == ["Eins", "Zwei"]


def test_a_path_copied_from_explorer_keeps_working_with_its_quotes(env, tmp_path):
    path = write_list(tmp_path)
    assert env.client.post("/api/playlist", json={"url": f'"{path}"'}).status_code == 200
    assert lists(env)["active"] == path


def test_a_file_saved_by_notepad_with_a_bom_is_read(env, tmp_path):
    path = write_list(tmp_path, text=OTHER.replace("Eins", "Zürich"), encoding="utf-8-sig")
    assert env.client.post("/api/playlist", json={"url": path}).json()["count"] == 2
    assert env.client.get("/api/channels").json()[0]["name"] == "Zürich"


def test_refresh_reads_the_changed_file(env, tmp_path):
    path = write_list(tmp_path)
    env.client.post("/api/playlist", json={"url": path})
    (tmp_path / "meine.m3u").write_text(OTHER + "#EXTINF:-1,Drei\nhttp://a.example/3.m3u8\n", encoding="utf-8")
    assert env.client.post("/api/lists/refresh", json={"url": path}).status_code == 200
    assert len(env.client.get("/api/channels").json()) == 3


def test_a_missing_or_empty_file_is_reported_and_the_old_list_stays(env, tmp_path):
    before = lists(env)["active"]
    assert env.client.post("/api/playlist", json={"url": str(tmp_path / "fehlt.m3u")}).status_code == 502
    assert env.client.post("/api/playlist", json={"url": write_list(tmp_path, text="#EXTM3U\n")}).status_code == 502
    assert lists(env)["active"] == before


def test_only_full_paths_to_playlist_files_are_accepted(env, tmp_path):
    secret = write_list(tmp_path, "geheim.txt")
    for bad in (secret, "meine.m3u", "..\\meine.m3u", "file:///C:/x.m3u"):
        assert env.client.post("/api/playlist", json={"url": bad}).status_code == 400, bad


def test_an_oversized_file_is_refused(env, tmp_path, monkeypatch):
    monkeypatch.setattr("app.playlist.MAX_FILE_BYTES", 10)
    assert env.client.post("/api/playlist", json={"url": write_list(tmp_path)}).status_code == 502


def test_local_files_are_only_for_this_pc(env, tmp_path):
    path = write_list(tmp_path)
    far = TestClient(env.client.app, client=("203.0.113.9", 5000))
    for route in ("/api/playlist", "/api/lists/remember", "/api/lists/refresh", "/api/lists/test"):
        assert far.post(route, json={"url": path}).status_code == 403, route


def test_new_channels_fetch_their_guide_right_away(env, monkeypatch):
    runs = []
    monkeypatch.setattr(env.epg, "refresh", lambda *a: runs.append(a))
    env.lists["text"] = OTHER
    env.client.post("/api/lists/refresh", json={"url": "http://pl/"})
    env.client.post("/api/lists/refresh", json={"url": "http://pl/"})
    for _ in range(50):
        if runs:
            break
        time.sleep(0.02)
    assert len(runs) == 1                                      # beim zweiten Mal ist nichts neu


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
