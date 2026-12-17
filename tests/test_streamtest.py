import asyncio

import httpx

from app.playlist import Channel
from app.streamtest import PROBE_BYTES, check_stream, classify
from tests.conftest import ZDF

TS = (b"\x47" + b"\x00" * 187) * 4  # vier gültige MPEG-TS-Pakete
CH = Channel(id="c1", name="Test", url="http://up.example/live/index.m3u8", user_agent="UA/1")


def run(handler, ch=CH, **kw):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await check_stream(client, ch, **kw)
    return asyncio.run(go())


def hls(text, ct="application/vnd.apple.mpegurl"):
    return httpx.Response(200, headers={"content-type": ct}, content=text.encode())


MASTER = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080
hi/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360
lo/index.m3u8
"""
MEDIA = "#EXTM3U\n#EXTINF:4,\nseg1.ts\n#EXTINF:4,\nseg2.ts\n"


def test_checks_the_best_variant_but_reads_only_a_small_sample_of_the_newest_segment():
    paths = []

    def handler(req):
        paths.append(req.url.path)
        if req.url.path == "/live/index.m3u8":
            return hls(MASTER)
        if req.url.path == "/live/hi/index.m3u8":
            return hls(MEDIA)
        return httpx.Response(200, headers={"content-type": "video/mp2t"}, content=TS)

    r = run(handler)
    assert r["ok"] and r["kind"] == "HLS" and r["media"] == "MPEG-TS"
    assert r["detail"] == "1920x1080 · 5000 kbit/s" and r["bytes"] == len(TS)
    assert paths == ["/live/index.m3u8", "/live/hi/index.m3u8", "/live/hi/seg2.ts"]  # keine zweite Stufe
    assert r["bytes"] <= PROBE_BYTES


def test_variant_that_answers_with_garbage_is_reported_not_raised():
    # früher: ungültige URL aus Binärdaten -> unbehandelte Ausnahme, die einen ganzen Listen-Lauf beenden würde
    def handler(req):
        return hls(MASTER) if req.url.path == "/live/index.m3u8" else httpx.Response(200, content=TS)

    r = run(handler)
    assert not r["ok"] and "ungültig" in r["error"]


def test_unexpected_errors_become_a_failed_result():
    def handler(req):
        raise ValueError("kaputt")

    r = run(handler)
    assert not r["ok"] and "ValueError" in r["error"]


def test_requests_are_small_and_use_the_channel_headers():
    seen = []

    def handler(req):
        seen.append(req)
        return hls(MEDIA) if req.url.path.endswith(".m3u8") else httpx.Response(200, content=TS)

    assert run(handler)["ok"]
    assert all(q.headers["user-agent"] == "UA/1" for q in seen)
    assert seen[-1].headers["range"] == f"bytes=0-{PROBE_BYTES - 1}"  # Segment: nur die ersten Bytes anfordern
    assert all("range" not in q.headers for q in seen[:-1])             # Playlists ohne Range


def test_reads_at_most_the_probe_size_from_a_segment():
    big = TS * 2000  # ~1,5 MB

    def handler(req):
        return hls(MEDIA) if req.url.path.endswith(".m3u8") else httpx.Response(200, content=big)

    r = run(handler)
    assert r["ok"] and r["bytes"] == PROBE_BYTES


def test_direct_stream_without_playlist():
    ch = Channel(id="c2", name="Direkt", url="http://up.example/live.ts")
    r = run(lambda req: httpx.Response(200, headers={"content-type": "video/mp2t"}, content=TS), ch)
    assert r["ok"] and r["kind"] == "Direktstream" and r["media"] == "MPEG-TS"


def test_upstream_error_status_is_reported():
    r = run(lambda req: httpx.Response(403))
    assert not r["ok"] and "403" in r["error"]


def test_segment_error_status_is_reported():
    r = run(lambda req: hls(MEDIA) if req.url.path.endswith(".m3u8") else httpx.Response(404))
    assert not r["ok"] and "404" in r["error"]


def test_html_error_page_is_not_a_stream():
    r = run(lambda req: hls(MEDIA) if req.url.path.endswith(".m3u8")
            else httpx.Response(200, headers={"content-type": "text/html"}, content=b"<html>" + b"x" * 400))
    assert not r["ok"] and "keine Videodaten" in r["error"]


def test_empty_html_answer_is_not_a_stream():
    # Quelle antwortet 200, liefert aber nichts (z. B. abgeschaltete Sender)
    r = run(lambda req: httpx.Response(200, headers={"content-type": "text/html"}, content=b""))
    assert not r["ok"] and "leere Antwort" in r["error"]


def test_empty_playlist_is_reported():
    r = run(lambda req: hls("#EXTM3U\n#EXT-X-ENDLIST\n"))
    assert not r["ok"] and "keine Abschnitte" in r["error"]


def test_connection_error_is_reported():
    def handler(req):
        raise httpx.ConnectError("boom")

    r = run(handler)
    assert not r["ok"] and "antwortet nicht" in r["error"]


def test_overall_timeout_is_reported():
    async def slow(req):
        await asyncio.sleep(5)

    r = run(slow, timeout=0.3)
    assert not r["ok"] and "Keine Antwort" in r["error"]


def test_read_timeout_is_reported():
    def handler(req):
        raise httpx.ReadTimeout("zu langsam")

    r = run(handler)
    assert not r["ok"] and "antwortet nicht" in r["error"]


MPD = """<?xml version="1.0" encoding="utf-8"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="dynamic">
  <Period>
    <BaseURL>../_shared/</BaseURL>
    <AdaptationSet contentType="audio" mimeType="audio/mp4">
      <SegmentTemplate initialization="a-$RepresentationID$-init.mp4" media="a-$Time$.mp4"/>
      <Representation id="aud=1" bandwidth="128000"/>
    </AdaptationSet>
    <AdaptationSet contentType="video" mimeType="video/mp4">
      <SegmentTemplate initialization="v-$RepresentationID$-init.mp4" media="v-$RepresentationID$-$Time$.mp4"/>
      <Representation id="hi=4" bandwidth="4200000" width="1280" height="720"/>
      <Representation id="lo=1" bandwidth="700000" width="768" height="432"/>
    </AdaptationSet>
  </Period>
</MPD>"""
INIT = b"\x00\x00\x00\x18ftypiso5\x00\x00\x00\x01iso5mp41" + b"\x00" * 40
DASH_CH = Channel(id="d1", name="VOX", url="http://up.example/live/vox/browser-dash/vox.mpd")


def dash_handler(mpd=MPD, init=INIT, seen=None):
    def handler(req):
        if seen is not None:
            seen.append(req)
        if req.url.path.endswith(".mpd"):
            return httpx.Response(200, headers={"content-type": "application/dash+xml"}, content=mpd.encode())
        return httpx.Response(200, headers={"content-type": "video/mp4"}, content=init)
    return handler


def test_dash_checks_manifest_and_only_the_small_init_segment_of_the_lowest_video_variant():
    seen = []
    r = run(dash_handler(seen=seen), DASH_CH)
    assert r["ok"] and r["kind"] == "DASH" and r["media"] == "fMP4"
    assert r["detail"] == "768x432 · 700 kbit/s" and r["bytes"] == len(INIT)
    # BaseURL ../_shared/ relativ zum Manifest, Stufe lo=1, kein Mediensegment
    assert [q.url.path for q in seen] == ["/live/vox/browser-dash/vox.mpd", "/live/vox/_shared/v-lo=1-init.mp4"]


def test_dash_with_drm_is_reported():
    drm = MPD.replace("<AdaptationSet contentType=\"video\"", "<AdaptationSet contentType=\"video\"", 1).replace(
        "<SegmentTemplate initialization=\"v-", "<ContentProtection schemeIdUri=\"urn:uuid:edef8ba9\"/><SegmentTemplate initialization=\"v-")
    r = run(dash_handler(drm), DASH_CH)
    assert not r["ok"] and "DRM" in r["error"]


def test_dash_broken_manifest_and_missing_video_are_reported():
    assert "nicht lesbar" in run(dash_handler("<MPD><Period></MPD>"), DASH_CH)["error"]
    audio_only = (MPD.replace('contentType="video" mimeType="video/mp4"', 'contentType="audio" mimeType="audio/mp4"')
                  .replace(' width="1280" height="720"', "").replace(' width="768" height="432"', ""))
    assert "ohne Videostufe" in run(dash_handler(audio_only), DASH_CH)["error"]
    assert "nicht lesbar" in run(dash_handler('<!DOCTYPE x [<!ENTITY a "b">]><MPD/>'), DASH_CH)["error"]


def test_dash_init_segment_that_is_no_video_is_reported():
    r = run(dash_handler(init=b"<html>" + b"x" * 100), DASH_CH)
    assert not r["ok"] and "keine Videodaten" in r["error"]


def test_dash_without_segment_template_only_checks_the_manifest():
    plain = MPD.replace('<SegmentTemplate initialization="v-$RepresentationID$-init.mp4" media="v-$RepresentationID$-$Time$.mp4"/>', "")
    r = run(dash_handler(plain), DASH_CH)
    assert r["ok"] and r["media"] == "nur Manifest geprüft"


def test_classify():
    assert classify(TS) == "MPEG-TS"
    assert classify(b"\x00\x00\x00\x20ftypiso5" + b"\x01" * 300) == "fMP4"
    assert classify(b"<html>" + b"a" * 300) is None
    assert classify(b"\x47" * 10) is None  # zu kurz


# ---- API
def test_api_test_endpoint_reports_result(env):
    r = env.client.post("/api/test", json={"id": ZDF})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False and "keine Videodaten" in body["error"]  # Test-Upstream liefert nur 6 Byte


def test_api_test_unknown_channel_is_404(env):
    assert env.client.post("/api/test", json={"id": "nope"}).status_code == 404


def test_api_test_never_starts_ffmpeg_or_touches_the_box(env):
    env.client.post("/api/playback", json={"id": ZDF, "mode": "transcode"})
    env.client.post("/api/test", json={"id": ZDF})
    assert env.tx.started == [] and env.caster.calls == []


def test_classify_stability():
    from app.streamtest import classify_stability
    assert classify_stability(60.0, 0, 0, 0, 0.0, 1) == "offline"
    assert classify_stability(60.0, 5_000_000, 15, 0, 0.0, 0) == "stable"
    assert classify_stability(60.0, 3_000_000, 8, 1, 12.0, 0) == "unstable"
    assert classify_stability(60.0, 1_000_000, 3, 2, 26.0, 0) == "unusable"
    assert classify_stability(60.0, 1_000_000, 3, 3, 15.0, 0) == "unusable"
    assert classify_stability(60.0, 1_000_000, 3, 0, 0.0, 3) == "unusable"


def test_check_stability_hls_stable_and_stalled():
    from app.streamtest import check_stability
    t = [0.0]
    seq = [100]

    async def fake_sleep(dt):
        t[0] += dt

    def hls_ok(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith(".m3u8"):
            s = seq[0]
            seq[0] += 1
            body = f"#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:{s}\n#EXTINF:4.0,\nseg{s}.ts\n"
            return httpx.Response(200, text=body, headers={"content-type": "application/vnd.apple.mpegurl"})
        return httpx.Response(200, content=TS)

    async def go_ok():
        async with httpx.AsyncClient(transport=httpx.MockTransport(hls_ok)) as c:
            return await check_stability(c, CH, duration=6.0, poll_interval=2.0, stall_after=5.0,
                                         sleep=fake_sleep, clock=lambda: t[0])

    r_ok = asyncio.run(go_ok())
    assert r_ok["ok"] and r_ok["stability"] == "stable"
    assert r_ok["stalls"] == 0 and r_ok["errors"] == 0 and r_ok["segments"] >= 2
    assert r_ok["info"]["stab"]["cat"] == "stable"

    # Frozen playlist (same segment repeated): triggers stall -> unstable/unusable
    t[0] = 0.0

    def hls_frozen(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith(".m3u8"):
            body = "#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:1\n#EXTINF:4.0,\nseg1.ts\n"
            return httpx.Response(200, text=body, headers={"content-type": "application/vnd.apple.mpegurl"})
        return httpx.Response(200, content=TS)

    async def go_frozen():
        async with httpx.AsyncClient(transport=httpx.MockTransport(hls_frozen)) as c:
            return await check_stability(c, CH, duration=10.0, poll_interval=2.0, stall_after=4.0,
                                         sleep=fake_sleep, clock=lambda: t[0])

    r_frozen = asyncio.run(go_frozen())
    assert r_frozen["ok"] and r_frozen["stalls"] >= 1
    assert r_frozen["stability"] in ("unstable", "unusable")


def test_api_test_extended_endpoint(env):
    assert env.client.post("/api/test/extended", json={"id": "nope"}).status_code == 404
    r = env.client.post("/api/test/extended", json={"id": ZDF, "duration": 1.0})
    assert r.status_code == 200
    assert r.json()["stability"] == "offline"
    assert r.json()["ok"] is False


def test_http_error_captures_diagnostic_headers():
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(441, headers={"server": "Parking/1.0", "location": "https://x.test/a?token=secret"})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await check_stream(c, CH)

    res = asyncio.run(go())
    assert res["ok"] is False
    assert res["error"] == "Quelle antwortet mit Status 441 [server: Parking/1.0, location: https://x.test/a?...]"
