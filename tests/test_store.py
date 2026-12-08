from app.store import Store


def test_favorites_persist(tmp_path):
    p = tmp_path / "s.json"
    s = Store(p)
    assert s.is_favorite("a") is False
    s.set_favorite("a", True)
    assert Store(p).is_favorite("a") is True
    s.set_favorite("a", False)
    assert Store(p).is_favorite("a") is False


def test_favorites_keep_insertion_order(tmp_path):
    p = tmp_path / "s.json"
    s = Store(p)
    for cid in ("a", "b", "c"):
        s.set_favorite(cid, True)
    assert s.favorites() == ["a", "b", "c"]
    s.set_favorite("b", False)
    s.set_favorite("b", True)  # neu hinzugefügt -> ans Ende
    s.set_favorite("a", True)  # schon Favorit -> Position bleibt
    assert Store(p).favorites() == ["a", "c", "b"]


def test_favorite_order_can_be_set(tmp_path):
    p = tmp_path / "s.json"
    s = Store(p)
    for cid in ("a", "b", "c"):
        s.set_favorite(cid, True)
    s.set_favorite_order(["c", "a"])  # b nicht genannt -> hinten angehängt
    assert s.favorites() == ["c", "a", "b"]
    s.set_favorite_order(["b", "zzz", "c", "b"])  # unbekannt/doppelt ignoriert
    assert Store(p).favorites() == ["b", "c", "a"]


def test_rename_and_reset(tmp_path):
    p = tmp_path / "s.json"
    s = Store(p)
    assert s.display_name("a", "Original") == "Original"
    s.rename("a", "  Mein Name ")
    assert s.display_name("a", "Original") == "Mein Name"
    assert s.is_renamed("a") is True
    assert Store(p).display_name("a", "Original") == "Mein Name"
    s.rename("a", "   ")  # leer = zurücksetzen
    assert s.display_name("a", "Original") == "Original"
    assert s.is_renamed("a") is False


def test_settings(tmp_path):
    s = Store(tmp_path / "s.json")
    assert s.get_setting("playlist_url") is None
    s.set_setting("playlist_url", "http://x/")
    assert Store(tmp_path / "s.json").get_setting("playlist_url") == "http://x/"


def test_playback_defaults_and_overrides(tmp_path):
    p = tmp_path / "s.json"
    s = Store(p)
    assert s.get_playback("a") == {"mode": "passthrough", "encoder": None}
    s.set_defaults(mode="transcode", encoder="nvenc")
    assert s.get_playback("a") == {"mode": "transcode", "encoder": "nvenc"}
    s.set_channel_playback("a", mode="passthrough", encoder=None)
    assert s.get_playback("a") == {"mode": "passthrough", "encoder": "nvenc"}
    s.set_channel_playback("a", mode=None, encoder="cpu")
    assert Store(p).get_playback("a") == {"mode": "passthrough", "encoder": "cpu"}
    s.clear_channel_playback("a")
    assert s.get_playback("a") == {"mode": "transcode", "encoder": "nvenc"}


def test_corrupt_file_is_ignored(tmp_path):
    p = tmp_path / "s.json"
    p.write_text("{not json", encoding="utf-8")
    s = Store(p)
    assert s.is_favorite("a") is False
    s.set_favorite("a", True)
    assert Store(p).is_favorite("a") is True


def test_a_broken_store_file_is_kept_aside_not_overwritten(tmp_path):
    p = tmp_path / "store.json"
    p.write_text("{kaputt", encoding="utf-8")
    Store(p).set_setting("x", 1)
    assert (tmp_path / "store.defekt.json").read_text(encoding="utf-8") == "{kaputt"


def test_recordings_persist_and_update(tmp_path):
    p = tmp_path / "s.json"
    s = Store(p)
    assert s.recordings() == []
    rec = {"id": "r1", "channel_id": "zdf", "title": "Tagesschau", "status": "scheduled"}
    s.add_recording(rec)
    assert Store(p).get_recording("r1")["title"] == "Tagesschau"
    s.update_recording("r1", status="recording")
    assert Store(p).get_recording("r1")["status"] == "recording"
    assert [r["id"] for r in Store(p).recordings()] == ["r1"]


def test_recording_remove_and_missing_update_is_noop(tmp_path):
    p = tmp_path / "s.json"
    s = Store(p)
    s.update_recording("nope", status="recording")   # must not raise
    assert s.get_recording("nope") is None
    s.add_recording({"id": "r1", "channel_id": "zdf", "title": "x", "status": "scheduled"})
    s.remove_recording("r1")
    assert Store(p).recordings() == []


def test_recordings_are_copies_so_a_worker_thread_cannot_change_them_behind_the_lock(tmp_path):
    from app.store import Store

    s = Store(tmp_path / "store.json")
    rec = {"id": "r1", "status": "scheduled"}
    s.add_recording(rec)
    rec["status"] = "changed"                       # the caller's dict is not the stored one
    s.recordings()[0]["status"] = "changed too"
    assert s.get_recording("r1")["status"] == "scheduled"
