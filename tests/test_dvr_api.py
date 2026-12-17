from tests.conftest import ZDF


def test_create_list_and_delete_recording(env):
    r = env.client.post("/api/dvr/recordings", json={"channel_id": ZDF, "title": "Tagesschau",
                                                      "start": 2_000_000_000, "stop": 2_000_000_900})
    assert r.status_code == 200
    rec = r.json()
    assert rec["channel_id"] == ZDF and rec["status"] == "scheduled" and rec["source"] == "manual"

    listed = env.client.get("/api/dvr/recordings").json()
    assert [x["id"] for x in listed] == [rec["id"]]

    assert env.client.delete(f"/api/dvr/recordings/{rec['id']}").status_code == 200
    assert env.client.get("/api/dvr/recordings").json() == []
    assert env.client.delete(f"/api/dvr/recordings/{rec['id']}").status_code == 404


def test_create_recording_applies_padding_defaults_and_overrides(env):
    # No settings-UI endpoint for this exists yet (that's the follow-up UI plan) - set the default
    # directly on the store the running app reads from.
    env.store.set_setting("dvr_pad_start_min", 5)
    r = env.client.post("/api/dvr/recordings", json={"channel_id": ZDF, "title": "x",
                                                      "start": 2_000_000_000, "stop": 2_000_000_900})
    assert r.json()["start_ts"] == 2_000_000_000 - 5 * 60

    r2 = env.client.post("/api/dvr/recordings", json={"channel_id": ZDF, "title": "x",
                                                       "start": 2_000_000_000, "stop": 2_000_000_900,
                                                       "pad_start_min": 1})
    assert r2.json()["start_ts"] == 2_000_000_000 - 60


def test_create_recording_rejects_unknown_channel_and_bad_range(env):
    assert env.client.post("/api/dvr/recordings", json={"channel_id": "nope", "title": "x",
                                                        "start": 1, "stop": 2}).status_code == 404
    assert env.client.post("/api/dvr/recordings", json={"channel_id": ZDF, "title": "x",
                                                        "start": 100, "stop": 50}).status_code == 400


def test_recording_file_not_found_until_completed(env):
    r = env.client.post("/api/dvr/recordings", json={"channel_id": ZDF, "title": "x",
                                                      "start": 2_000_000_000, "stop": 2_000_000_900})
    rec_id = r.json()["id"]
    assert env.client.get(f"/recordings/{rec_id}.mp4").status_code == 404


def test_dvr_settings_get_default_and_post_updates(env):
    r = env.client.get("/api/dvr/settings")
    assert r.status_code == 200
    body = r.json()
    assert body["pad_start_min"] == 5 and body["pad_end_min"] == 5
    assert body["dvr_dir"]   # non-empty default path

    r2 = env.client.post("/api/dvr/settings", json={"pad_start_min": 7, "pad_end_min": 3, "retry_threshold": 2, "retry_max": 4})
    assert r2.json() == {"dvr_dir": body["dvr_dir"], "pad_start_min": 7, "pad_end_min": 3,
                         "detect_ads": True, "detect_markers": True,
                         "auto_skip_ads": False, "auto_skip_preroll": False,
                         "auto_skip_intro": False, "auto_skip_credits": False,
                         "tmdb_api_key": "", "thetvdb_api_key": "",
                         "retry_threshold": 2, "retry_max": 4, "compress_hevc": False}
    assert env.client.post("/api/dvr/settings", json={"compress_hevc": True}).json()["compress_hevc"] is True
    assert env.client.post("/api/dvr/compress").status_code == 202
    assert env.client.get("/api/dvr/compress").status_code == 200
    assert env.client.get("/api/dvr/settings").json()["pad_start_min"] == 7

    r3 = env.client.post("/api/dvr/settings", json={
        "auto_skip_ads": True, "auto_skip_preroll": True,
        "auto_skip_intro": True, "auto_skip_credits": True,
    })
    s3 = r3.json()
    assert s3["auto_skip_ads"] is True
    assert s3["auto_skip_preroll"] is True
    assert s3["auto_skip_intro"] is True
    assert s3["auto_skip_credits"] is True


def test_dvr_settings_post_partial_body_only_changes_given_fields(env):
    env.client.post("/api/dvr/settings", json={"pad_start_min": 5, "pad_end_min": 5})
    env.client.post("/api/dvr/settings", json={"pad_start_min": 9})
    r = env.client.get("/api/dvr/settings").json()
    assert r["pad_start_min"] == 9 and r["pad_end_min"] == 5


def test_live_playlist_while_recording_and_end_marker_after(env):
    from pathlib import Path
    rec = env.client.post("/api/dvr/recordings", json={"channel_id": ZDF, "title": "x",
                                                        "start": 2_000_000_000, "stop": 2_000_000_900}).json()
    rid = rec["id"]
    assert env.client.get(f"/recordings/{rid}/live.m3u8").status_code == 404          # nothing recorded yet
    live = Path(env.client.get("/api/dvr/settings").json()["dvr_dir"]) / f"{rid}.live"
    live.mkdir(parents=True)
    (live / "index.m3u8").write_text("#EXTM3U\n#EXT-X-PLAYLIST-TYPE:EVENT\n#EXTINF:4.0,\nseg00000.ts\n", encoding="utf-8")
    (live / "seg00000.ts").write_bytes(b"TS" * 100)
    env.store.update_recording(rid, status="recording")
    r = env.client.get(f"/recordings/{rid}/live.m3u8")
    assert r.status_code == 200 and "seg00000.ts" in r.text and "ENDLIST" not in r.text
    assert env.client.get(f"/recordings/{rid}/seg00000.ts").content == b"TS" * 100
    assert env.client.get(f"/recordings/{rid}/..%5Cstore.json").status_code == 404       # only segment names
    assert env.client.get(f"/recordings/{rid}/index.m3u8").status_code == 404
    env.store.update_recording(rid, status="remuxing")                                   # ffmpeg was stopped hard
    assert env.client.get(f"/recordings/{rid}/live.m3u8").text.endswith("#EXT-X-ENDLIST\n")
    env.client.delete(f"/api/dvr/recordings/{rid}")
    assert not live.exists()


def test_recording_classification_and_shows_endpoint(env):
    rec = env.client.post("/api/dvr/recordings", json={"channel_id": ZDF, "title": "Stargate",
                                                        "start": 2_000_000_000, "stop": 2_000_000_900}).json()
    rid = rec["id"]
    assert env.client.get("/api/dvr/recordings").json()[0]["media_type"] == "unclassified"

    patched = env.client.patch(f"/api/dvr/recordings/{rid}", json={
        "media_type": "show", "series_title": "Stargate", "season": 4, "episode": 19, "sub_title": "Das Licht"
    }).json()
    assert patched["media_type"] == "show"
    assert patched["ep_label"] == "S04E19"

    shows = env.client.get("/api/dvr/shows").json()
    assert len(shows) == 1
    assert shows[0]["title"] == "Stargate"
    assert shows[0]["seasons"] == [4]

    meta = env.client.post("/api/dvr/shows/meta", json={
        "key": "stargate", "title": "Stargate SG-1", "year": "1997", "overview": "Sci-Fi"
    }).json()
    assert meta["title"] == "Stargate SG-1"
    assert env.client.get("/api/dvr/shows").json()[0]["title"] == "Stargate SG-1"


def test_next_episode_orders_by_index_not_recording_time(env):
    def add(title, start, status, season=None, episode=None, media_type="show"):
        r = env.client.post("/api/dvr/recordings", json={
            "channel_id": ZDF, "title": title, "start": start, "stop": start + 900
        }).json()
        env.store.update_recording(r["id"], status=status, media_type=media_type,
                                   series_title="Stargate", season=season, episode=episode)
        return r["id"]

    # Recorded out of episode order: S01E02 first, then S02E01, then S01E03 (scheduled), then S01E01
    e12 = add("Stargate", 2_000_000_100, "completed", season=1, episode=2)
    e21 = add("Stargate", 2_000_000_150, "completed", season=2, episode=1)
    _e13_sched = add("Stargate", 2_000_000_200, "scheduled", season=1, episode=3)
    e11 = add("Stargate", 2_000_000_300, "completed", season=1, episode=1)
    e11_dup = add("Stargate", 2_000_000_400, "completed", season=1, episode=1)
    movie = add("Stargate Movie", 2_000_000_500, "completed", media_type="movie")

    assert env.client.get(f"/api/dvr/recordings/{e11}/next").json()["next"]["id"] == e12
    assert env.client.get(f"/api/dvr/recordings/{e11_dup}/next").json()["next"]["id"] == e12
    assert env.client.get(f"/api/dvr/recordings/{e12}/next").json()["next"]["id"] == e21
    assert env.client.get(f"/api/dvr/recordings/{e21}/next").json()["next"] is None
    assert env.client.get(f"/api/dvr/recordings/{movie}/next").json()["next"] is None
    assert env.client.get("/api/dvr/recordings/missing/next").status_code == 404


def test_keep_stops_automatic_retries_and_cancels_the_planned_one(env):
    from app.dvr import new_recording
    old = new_recording(ZDF, "Film", 1_000_000_000, 1_000_003_600, now=1)
    old.update(status="completed", stalls=0, restarts=2)
    retry = new_recording(ZDF, "Film", 2_000_000_000, 2_000_003_600, now=1)
    retry["replaces_id"] = old["id"]
    env.store.add_recording(old)
    env.store.add_recording(retry)
    listed = {x["id"]: x for x in env.client.get("/api/dvr/recordings").json()}
    assert listed[old["id"]]["retry"]["state"] == "planned"
    assert listed[retry["id"]]["retry"] is None

    assert env.client.post(f"/api/dvr/recordings/{old['id']}/keep").status_code == 200
    listed = {x["id"]: x for x in env.client.get("/api/dvr/recordings").json()}
    assert list(listed) == [old["id"]] and listed[old["id"]]["retry"]["state"] == "off"

    assert env.client.post(f"/api/dvr/recordings/{old['id']}/retry").status_code == 200
    assert env.client.get("/api/dvr/recordings").json()[0]["retry"]["state"] == "searching"
    assert env.client.post("/api/dvr/recordings/nope/keep").status_code == 404


def test_dvr_storage_endpoint_and_state(env):
    r = env.client.get("/api/dvr/storage")
    assert r.status_code == 200
    data = r.json()
    assert data["level"] in ("ok", "low", "critical")
    assert len(data["drives"]) >= 1
    assert data["drives"][0]["active"] is True

    state = env.client.get("/api/state")
    assert state.status_code == 200
    assert "dvr_storage" in state.json()


def test_dvr_storage_levels_and_multi_drive(env, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from app import dvr as dvr_mod

    rec_dir = tmp_path / "active_dvr"
    other_dir = tmp_path / "other_dvr"
    rec_dir.mkdir()
    other_dir.mkdir()
    other_file = other_dir / "movie.mp4"
    other_file.write_bytes(b"x")

    env.store.set_setting("dvr_dir", str(rec_dir))
    rec = dvr_mod.new_recording("c1", "Old Movie", 1000, 2000)
    rec["status"] = "completed"
    rec["file_path"] = str(other_file)
    env.store.add_recording(rec)

    gib = 1024**3
    usage_by_path = {
        str(rec_dir): SimpleNamespace(total=100 * gib, used=88 * gib, free=12 * gib),
        str(other_file): SimpleNamespace(total=200 * gib, used=197 * gib, free=3 * gib),
        str(other_dir): SimpleNamespace(total=200 * gib, used=197 * gib, free=3 * gib),
    }
    dev_by_path = {
        str(rec_dir): 101,
        str(other_file): 202,
        str(other_dir): 202,
    }
    import stat as stat_mod
    real_stat = dvr_mod.os.stat
    monkeypatch.setattr(dvr_mod.shutil, "disk_usage", lambda p: usage_by_path[str(p)])
    monkeypatch.setattr(
        dvr_mod.os,
        "stat",
        lambda p, *a, **kw: SimpleNamespace(st_dev=dev_by_path[str(p)], st_mode=stat_mod.S_IFDIR) if str(p) in dev_by_path else real_stat(p, *a, **kw),
    )

    st = env.client.get("/api/dvr/storage").json()
    assert st["level"] == "critical"
    assert len(st["drives"]) == 2
    assert len(st["warnings"]) == 2
    assert st["drives"][0]["level"] == "low"
    assert st["drives"][1]["level"] == "critical"
