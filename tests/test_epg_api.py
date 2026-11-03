import time

from app.xmltv import Programme
from tests.conftest import FR, NOW, ZDF


def P(epg, a, b, title, desc="", cat=""):
    return Programme(epg, NOW + a, NOW + b, title, desc, cat)


def seed(env):
    env.epg.db.replace_source("pluto", {ZDF: "Z1"}, [
        P("Z1", -600, 1200, "Heute Show", "Satire", "Show"),
        P("Z1", 1200, 3600, "Nachrichten"),
    ])
    env.epg.db.set_status("pluto", True, "", 1, NOW)


def test_now(env):
    seed(env)
    got = env.client.get("/api/epg/now").json()
    assert got == {ZDF: {"now": {"title": "Heute Show", "start": NOW - 600, "stop": NOW + 1200},
                         "next": {"title": "Nachrichten", "start": NOW + 1200}}}


def test_channel_programmes(env):
    seed(env)
    got = env.client.get(f"/api/epg/channel/{ZDF}?hours=2").json()["programmes"]
    assert [(p["title"], p["desc"], p["category"]) for p in got] == [("Heute Show", "Satire", "Show"), ("Nachrichten", "", "")]
    assert env.client.get(f"/api/epg/channel/{FR}").json() == {"programmes": []}
    assert env.client.get("/api/epg/channel/unbekannt").status_code == 404


def test_channel_programmes_from_to_override(env):
    env.epg.db.replace_source("pluto", {ZDF: "Z1"}, [
        P("Z1", -3600, -600, "Fruehshow", "Morgenmagazin", "News"),
        P("Z1", -600, 1200, "Heute Show", "Satire", "Show"),
    ])
    env.epg.db.set_status("pluto", True, "", 1, NOW)
    # default (now-based) window can't see a programme that already ended before "now"
    default = env.client.get(f"/api/epg/channel/{ZDF}?hours=2").json()["programmes"]
    assert [p["title"] for p in default] == ["Heute Show"]
    # explicit from/to reaches it
    got = env.client.get(f"/api/epg/channel/{ZDF}?from={NOW - 3700}&to={NOW - 650}").json()["programmes"]
    assert [p["title"] for p in got] == ["Fruehshow"]


def test_channel_programmes_rejects_bad_window(env):
    assert env.client.get(f"/api/epg/channel/{ZDF}?from={NOW}&to={NOW - 1}").status_code == 400
    assert env.client.get(f"/api/epg/channel/{ZDF}?from={NOW}&to={NOW + 25 * 3600}").status_code == 400


def test_guide(env):
    seed(env)
    got = env.client.get(f"/api/epg/guide?ids={ZDF},{FR}&from={NOW - 100}&to={NOW + 1300}").json()
    assert list(got) == [ZDF] and [p["title"] for p in got[ZDF]] == ["Heute Show", "Nachrichten"]


def test_guide_limits(env):
    assert env.client.get(f"/api/epg/guide?ids={ZDF}&from=100&to=50").status_code == 400
    assert env.client.get(f"/api/epg/guide?ids={ZDF}&from=0&to={25 * 3600}").status_code == 400
    many = ",".join(f"id{i}" for i in range(61))
    assert env.client.get(f"/api/epg/guide?ids={many}&from=0&to=3600").status_code == 400


def test_status(env):
    seed(env)
    st = env.client.get("/api/epg/status").json()
    assert st["updated"] == NOW and st["mapped"] == 1 and st["running"] is False
    assert st["sources"][0]["source"] == "pluto"


def test_countries_get_and_set(env):
    got = env.client.get("/api/epg/countries").json()
    assert got["selected"] == ["de", "at", "ch"]
    assert {"code": "de", "label": "Deutschland"} in got["available"]
    r = env.client.post("/api/epg/countries", json={"countries": ["de", "fr"]})
    assert r.status_code == 200
    assert env.client.get("/api/epg/countries").json()["selected"] == ["de", "fr"]
    assert env.client.post("/api/epg/countries", json={"countries": ["xx"]}).status_code == 400


def test_refresh_starts_in_background_and_reports_failures(env):
    r = env.client.post("/api/epg/refresh")
    assert r.status_code == 202 and r.json()["started"] is True
    for _ in range(50):
        if not env.client.get("/api/epg/status").json()["running"]:
            break
        time.sleep(0.1)
    st = env.client.get("/api/epg/status").json()
    assert st["running"] is False
    assert all(not s["ok"] for s in st["sources"]) and st["sources"]
