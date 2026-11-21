"""Bildqualität: Einstellungen pro Ziel und die Prüfung, ob ein Sender überhaupt hochgerechnet werden muss."""
from app.upscale import Spec
from tests.conftest import FR, ZDF
from tests.test_plex_marker import fav


def set_q(env, target, tier, height):
    r = env.client.post("/api/quality", json={"target": target, "tier": tier, "height": height})
    assert r.status_code == 200, r.text


# ---- Einstellungen

def test_defaults_change_nothing(env):
    q = env.client.get("/api/quality").json()
    assert q["targets"] == {t: {"tier": "off", "height": 0} for t in ("browser", "box", "plex")}
    assert q["tiers"] == ["off", "good", "best"] and q["heights"] == [0, 720, 1080, 1440, 2160] and q["ai"] is False


def test_original_and_720_can_be_saved_with_a_tier(env):
    set_q(env, "box", "good", 0)
    set_q(env, "plex", "good", 720)
    q = env.client.get("/api/quality").json()["targets"]
    assert q["box"] == {"tier": "good", "height": 0} and q["plex"] == {"tier": "good", "height": 720}


def test_settings_are_saved_per_target(env):
    set_q(env, "box", "good", 2160)
    set_q(env, "browser", "good", "auto")
    q = env.client.get("/api/quality").json()["targets"]
    assert q["box"] == {"tier": "good", "height": 2160} and q["browser"] == {"tier": "good", "height": "auto"}
    assert q["plex"] == {"tier": "off", "height": 0}


def test_bad_settings_are_refused(env):
    def post(**kw):
        return env.client.post("/api/quality", json={"target": "box", "tier": "good", "height": 1080, **kw})
    assert post(target="radio").status_code == 400
    assert post(tier="ultra").status_code == 400
    assert post(height=999).status_code == 400
    assert post(height="auto").status_code == 400            # "automatisch" gibt es nur im Browser
    assert post(tier="best").status_code == 400              # das Modell ist (noch) nicht da


# ---- Notwendigkeits-Check an den echten Wegen

def test_nothing_is_scaled_by_default(env):
    env.sources[ZDF] = {"height": 576}
    assert env.client.get(f"/stream/{ZDF}.m3u8?t=browser").status_code == 200
    assert env.tx.started == []


def test_a_small_source_is_upscaled_for_the_browser(env):
    env.sources[ZDF] = {"height": 576, "width": 1024}
    set_q(env, "browser", "good", 1080)
    r = env.client.get(f"/stream/{ZDF}.m3u8?t=browser")
    assert r.status_code == 200 and f"/tx/{ZDF}-lanczos1080h264/seg00000.ts" in r.text
    (profile, spec), = env.tx.specs
    assert profile == "lanczos1080h264" and isinstance(spec, Spec) and spec.codec == "h264" and spec.kbit == 8000
    assert "max(ih,1080)" in spec.vf


def test_a_source_that_is_already_big_enough_is_left_alone(env):
    # 1080p-Quelle bei Stufe 1080p: weder skaliert noch neu kodiert, auf keinem der drei Wege
    fav(env, ZDF)
    env.sources[ZDF] = {"height": 1080}
    for target in ("browser", "box", "plex"):
        set_q(env, target, "good", 1080)
    assert env.client.get(f"/stream/{ZDF}.m3u8?t=browser").status_code == 200
    assert env.client.get("/auto/v1").status_code == 200
    assert env.ts.specs == [None]                                       # Plex: Quelle unverändert
    env.client.post("/api/cast/play", json={"id": ZDF})
    assert env.client.get(f"/stream/{ZDF}.m3u8?t=box").status_code == 200   # was die Box danach abruft
    assert env.tx.started == []                                             # durchgereicht, nicht neu kodiert


def test_bigger_than_the_target_is_left_alone_too(env):
    env.sources[ZDF] = {"height": 2160}
    set_q(env, "browser", "good", 1080)
    env.client.get(f"/stream/{ZDF}.m3u8?t=browser")
    assert env.tx.started == []


def test_unknown_height_is_not_guessed(env):
    set_q(env, "browser", "good", 1080)          # env.sources weiß nichts zu ZDF
    assert env.client.get(f"/stream/{ZDF}.m3u8?t=browser").status_code == 200
    assert env.tx.started == []


def test_forced_transcode_without_need_stays_a_plain_encode(env):
    env.sources[ZDF] = {"height": 1080}
    set_q(env, "browser", "good", 1080)
    env.client.post("/api/playback", json={"id": ZDF, "mode": "transcode", "encoder": "cpu"})
    env.client.get(f"/stream/{ZDF}.m3u8?t=browser")
    assert env.tx.started == [(ZDF, "cpu")] and env.tx.specs == [("", None)]


def test_browser_automatic_follows_the_screen(env):
    env.sources[ZDF] = {"height": 720}
    set_q(env, "browser", "good", "auto")
    env.client.get(f"/stream/{ZDF}.m3u8?t=browser&sh=800")        # Handy: nicht hochrechnen
    assert env.tx.started == []
    env.client.get(f"/stream/{ZDF}.m3u8?t=browser&sh=2160")
    assert env.tx.specs[-1][0] == "lanczos2160h264"


def test_browser_and_box_get_their_own_jobs(env):
    env.sources[ZDF] = {"height": 576}
    set_q(env, "browser", "good", 1080)
    set_q(env, "box", "good", 2160)
    env.client.get(f"/stream/{ZDF}.m3u8?t=browser")
    env.client.get(f"/stream/{ZDF}.m3u8?t=box")
    assert [p for p, _ in env.tx.specs] == ["lanczos1080h264", "lanczos2160hevc"]


def test_casting_a_scaled_stream_sends_hls(env):
    env.sources[ZDF] = {"height": 576}
    set_q(env, "box", "good", 1080)
    r = env.client.post("/api/cast/play", json={"id": ZDF})
    assert r.status_code == 200 and r.json()["url"].endswith(f"/stream/{ZDF}.m3u8?t=box")
    assert env.caster.calls[-1][2] == "application/x-mpegURL"


def test_plex_gets_a_scaled_stream_only_when_needed(env):
    fav(env, ZDF, FR)
    env.sources[ZDF] = {"height": 576}
    env.sources[FR] = {"height": 1080}
    set_q(env, "plex", "good", 1080)
    assert env.client.get("/auto/v1").status_code == 200
    assert env.client.get("/auto/v2").status_code == 200
    spec_zdf, spec_fr = env.ts.specs
    assert isinstance(spec_zdf, Spec) and spec_zdf.codec == "h264" and spec_fr is None


def test_plex_stays_untouched_by_default(env):
    fav(env, ZDF)
    env.sources[ZDF] = {"height": 576}
    assert env.client.get("/auto/v1").status_code == 200
    assert env.ts.specs == [None]


def test_the_source_is_only_looked_up_when_scaling_is_on_and_only_once(env):
    env.sources[ZDF] = {"height": 576}
    calls = env.sources.asked
    env.client.get(f"/stream/{ZDF}.m3u8?t=browser")
    assert calls == []                                            # alles aus: keine Abfrage, kein ffprobe
    set_q(env, "browser", "good", 1080)
    env.client.get(f"/stream/{ZDF}.m3u8?t=browser")
    env.client.get(f"/stream/{ZDF}.m3u8?t=browser")
    assert calls == [ZDF]                                         # zweimal gestreamt, einmal nachgesehen
