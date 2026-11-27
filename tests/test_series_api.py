import time

from app.xmltv import Programme
from tests.conftest import ZDF


def guide(env, *rows):
    env.epg.db.replace_source("t", {ZDF: "ZDF.de"}, [Programme("ZDF.de", s, s + 3600, t, "", "Krimi", sub_title=sub,
                                                               season=se, episode=e) for s, t, sub, se, e in rows])


def test_series_rule_schedules_skips_and_survives_delete(env):
    now = int(time.time())
    guide(env, (now + 3600, "Der Alte", "Mord im Park", 4, 2), (now + 7200, "heute", "", None, None),
          (now + 30000, "Der Alte", "Mord im Park", 4, 2), (now + 40000, "Der Alte", "Tod am See", 4, 3))
    r = env.client.post("/api/dvr/series", json={"channel_id": ZDF, "title": "Der Alte"})
    assert r.status_code == 200
    rule = r.json()
    assert rule["scheduled"] == 2 and "have" not in rule
    recs = sorted(env.client.get("/api/dvr/recordings").json(), key=lambda x: x["start"])
    assert [(x["ep_label"], x["sub_title"], x["series_id"]) for x in recs] == [
        ("S04E02", "Mord im Park", rule["id"]), ("S04E03", "Tod am See", rule["id"])]
    # same series again: same rule
    assert env.client.post("/api/dvr/series", json={"channel_id": ZDF, "title": "der alte"}).json()["id"] == rule["id"]
    # the user removes S04E03: it must not come back on the next planner run
    env.client.delete(f"/api/dvr/recordings/{recs[1]['id']}")
    env.client.post(f"/api/dvr/series/{rule['id']}", json={"keep": 0})      # (also runs the planner)
    assert [x["ep_label"] for x in env.client.get("/api/dvr/recordings").json()] == ["S04E02"]
    listed = env.client.get("/api/dvr/series").json()
    assert [(x["title"], x["scheduled"]) for x in listed] == [("Der Alte", 1)]
    # removing the rule removes its scheduled recordings
    assert env.client.delete(f"/api/dvr/series/{rule['id']}").json() == {"ok": True}
    assert env.client.get("/api/dvr/recordings").json() == [] and env.client.get("/api/dvr/series").json() == []


def test_series_rule_validation(env):
    assert env.client.post("/api/dvr/series", json={"channel_id": "nope", "title": "x"}).status_code == 404
    assert env.client.post("/api/dvr/series", json={"channel_id": ZDF, "title": " "}).status_code == 400
    assert env.client.post("/api/dvr/series/unknown", json={"paused": True}).status_code == 404
