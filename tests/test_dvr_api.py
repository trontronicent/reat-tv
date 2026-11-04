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
    assert body["pad_start_min"] == 0 and body["pad_end_min"] == 0
    assert body["dvr_dir"]   # non-empty default path

    r2 = env.client.post("/api/dvr/settings", json={"pad_start_min": 7, "pad_end_min": 3})
    assert r2.json() == {"dvr_dir": body["dvr_dir"], "pad_start_min": 7, "pad_end_min": 3}
    assert env.client.get("/api/dvr/settings").json()["pad_start_min"] == 7


def test_dvr_settings_post_partial_body_only_changes_given_fields(env):
    env.client.post("/api/dvr/settings", json={"pad_start_min": 5, "pad_end_min": 5})
    env.client.post("/api/dvr/settings", json={"pad_start_min": 9})
    r = env.client.get("/api/dvr/settings").json()
    assert r["pad_start_min"] == 9 and r["pad_end_min"] == 5
