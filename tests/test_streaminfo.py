import asyncio
import json
import subprocess
import xml.etree.ElementTree as ET
from types import SimpleNamespace

import httpx

from app import streaminfo
from app.playlist import Channel
from app.store import Store
from app.streaminfo import dash_info, hls_master_info, probe_info, split_codecs
from app.streamtest import check_stream
from tests.conftest import ZDF
from tests.test_streamtest import DASH_CH, INIT, MPD, TS, dash_handler

MASTER = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=640x360,CODECS="avc1.4d401e,mp4a.40.2"
lo/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=5200000,AVERAGE-BANDWIDTH=4300000,RESOLUTION=1920x1080,FRAME-RATE=50.000,CODECS="avc1.640028,mp4a.40.2"
hi/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=64000,CODECS="mp4a.40.5"
audio/index.m3u8
"""


def test_split_codecs():
    assert split_codecs("avc1.4d401f,mp4a.40.2") == ("H.264", "AAC")
    assert split_codecs("hvc1.2.4.L120.B0, ec-3") == ("HEVC", "E-AC-3")
    assert split_codecs("mp4a.40.5") == (None, "HE-AAC")
    assert split_codecs("") == (None, None) and split_codecs("zzz") == (None, None)


def test_hls_master_info_describes_the_best_video_variant():
    assert hls_master_info(MASTER) == {"res": "1920x1080", "h": 1080, "fps": 50, "vc": "H.264", "ac": "AAC",
                                       "tbr": 4300, "n": 2}  # Audio-Stufe zählt nicht als Variante; AVERAGE vor PEAK
    assert hls_master_info("#EXTM3U\n#EXTINF:4,\nseg.ts\n") == {}


def test_dash_info_has_video_and_audio_bitrates():
    period = ET.fromstring(MPD).find("{*}Period")  # das Test-Manifest nennt keine Codecs
    assert dash_info(period) == {"res": "1280x720", "h": 720, "vbr": 4200, "abr": 128, "n": 2}


def test_dash_info_reads_codecs_and_frame_rate():
    mpd = MPD.replace('<Representation id="hi=4" bandwidth="4200000" width="1280" height="720"/>',
                      '<Representation id="hi=4" bandwidth="4200000" width="1280" height="720" frameRate="50" '
                      'codecs="avc1.640020"/>').replace('<Representation id="aud=1" bandwidth="128000"/>',
                      '<Representation id="aud=1" bandwidth="128000" codecs="mp4a.40.2"/>')
    assert dash_info(ET.fromstring(mpd).find("{*}Period")) == {
        "res": "1280x720", "h": 720, "fps": 50, "vc": "H.264", "vbr": 4200, "ac": "AAC", "abr": 128, "n": 2}


def test_probe_info_parses_ffprobe_json(monkeypatch):
    out = {"streams": [
        {"codec_type": "video", "codec_name": "h264", "width": 1280, "height": 720, "avg_frame_rate": "50/1",
         "bit_rate": "3500000"},
        {"codec_type": "audio", "codec_name": "aac", "bit_rate": "128000"}]}
    seen = {}

    def run(cmd, **kw):
        seen["cmd"], seen["input"] = cmd, kw["input"]
        return SimpleNamespace(stdout=json.dumps(out).encode())

    monkeypatch.setattr(subprocess, "run", run)
    assert probe_info("ffprobe", b"DATA") == {"res": "1280x720", "h": 720, "fps": 50, "vc": "H.264", "vbr": 3500,
                                              "ac": "AAC", "abr": 128}
    assert seen["input"] == b"DATA" and seen["cmd"][0] == "ffprobe" and "pipe:0" in seen["cmd"]


def test_probe_info_survives_a_missing_or_failing_ffprobe(monkeypatch):
    def boom(*a, **k):
        raise FileNotFoundError("ffprobe")

    monkeypatch.setattr(subprocess, "run", boom)
    assert probe_info("nope", b"x") == {}
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=b"kein json"))
    assert probe_info("ffprobe", b"x") == {}
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=b'{"streams":[{"codec_type":"video","avg_frame_rate":"0/0"}]}'))
    assert probe_info("ffprobe", b"x") == {}


def test_make_probe_is_none_without_ffprobe(monkeypatch):
    monkeypatch.setattr(streaminfo, "find_ffprobe", lambda ffmpeg: None)
    assert streaminfo.make_probe("ffmpeg") is None


# ---- im Test einer Quelle
def run(handler, ch, probe=None):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await check_stream(client, ch, probe=probe)
    return asyncio.run(go())


def test_hls_master_values_win_and_the_sample_fills_the_gaps():
    def handler(req):
        p = req.url.path
        if p == "/live/index.m3u8":
            return httpx.Response(200, content=MASTER.encode())
        if p.endswith("index.m3u8"):
            return httpx.Response(200, content=b"#EXTM3U\n#EXTINF:4,\nseg.ts\n")
        return httpx.Response(200, content=TS)

    # das Muster stammt von der besten Stufe: Master-Werte (Auflösung, Codecs) bleiben, es ergänzt nur Audio-Bitrate
    r = run(handler, Channel(id="m", name="M", url="http://up.example/live/index.m3u8"),
            probe=lambda data: {"res": "1280x720", "h": 720, "vc": "MPEG-2", "ac": "MP2", "abr": 96})
    assert r["ok"] and r["info"] == {"res": "1920x1080", "h": 1080, "fps": 50, "vc": "H.264", "ac": "AAC",
                                     "abr": 96, "tbr": 4300, "vbr": 4204, "n": 2}


PLUTO_MASTER = """#EXTM3U
#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=640930,SUBTITLES="subs",AUDIO="audio"
low/playlist.m3u8
#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=3321280,SUBTITLES="subs",AUDIO="audio"
best/playlist.m3u8
#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=1042180,SUBTITLES="subs",AUDIO="audio"
mid/playlist.m3u8
"""
KEY = bytes(range(16))
ENC_MEDIA = ('#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:7404\n#EXT-X-KEY:METHOD=AES-128,URI="https://k.example/key",IV=0x76\n'
             "#EXTINF:5,\nseg-a.ts\n#EXT-X-KEY:METHOD=AES-128,URI=\"https://k.example/key\",IV=0x77\n#EXTINF:5,\nseg-b.ts\n")
CIPHER = bytes(range(256)) * 300  # sieht wie Zufall aus: kein TS-Sync-Byte am Anfang


def pluto_handler(seen):
    def handler(req):
        seen.append(req)
        p = req.url.path
        if p == "/m.m3u8":
            return httpx.Response(200, content=PLUTO_MASTER.encode())
        if p.endswith("playlist.m3u8"):
            return httpx.Response(200, content=ENC_MEDIA.encode())
        if p == "/key":
            return httpx.Response(200, content=KEY)
        return httpx.Response(206, headers={"content-range": "bytes 0-65535/2000000"}, content=CIPHER)
    return handler


def test_encrypted_hls_without_resolution_in_the_master_is_decrypted_for_the_info():
    seen, calls = [], []

    def probe(data, decrypt=None):
        calls.append((len(data), decrypt))
        return {"res": "1920x1080", "h": 1080, "fps": 25, "vc": "H.264", "ac": "AAC", "abr": 100}

    r = run(pluto_handler(seen), Channel(id="p", name="N24", url="http://up.example/m.m3u8"), probe=probe)
    assert r["ok"] and r["media"] == "HLS (AES-128)"
    assert r["info"] == {"res": "1920x1080", "h": 1080, "fps": 25, "vc": "H.264", "ac": "AAC", "abr": 100,
                         "tbr": 3321, "vbr": 3221, "n": 3}
    # Muster der besten Stufe, nur das letzte Segment, Schlüssel einmal geholt; IV aus der Playlist (0x77)
    assert [q.url.path for q in seen] == ["/m.m3u8", "/best/playlist.m3u8", "/best/seg-b.ts", "/key"]
    assert calls == [(65536, (KEY.hex(), "77".rjust(32, "0")))]


def test_encrypted_hls_uses_the_media_sequence_number_as_iv_when_the_playlist_has_none():
    seen, calls = [], []
    no_iv = ENC_MEDIA.replace(",IV=0x76", "").replace(",IV=0x77", "")

    def handler(req):
        if req.url.path.endswith("playlist.m3u8"):
            return httpx.Response(200, content=no_iv.encode())
        return pluto_handler(seen)(req)

    run(handler, Channel(id="p", name="N", url="http://up.example/m.m3u8"),
        probe=lambda data, decrypt=None: calls.append(decrypt) or {})
    assert calls == [(KEY.hex(), f"{7405:x}".rjust(32, "0"))]  # MEDIA-SEQUENCE 7404 + Index des zweiten Segments


def test_encrypted_hls_without_ffprobe_is_still_ok_but_has_no_codec_info():
    r = run(pluto_handler([]), Channel(id="p", name="N", url="http://up.example/m.m3u8"), probe=None)
    assert r["ok"] and r["media"] == "HLS (AES-128)" and r["info"] == {"tbr": 3321, "n": 3}


def test_encrypted_hls_with_a_missing_key_is_a_failure():
    def handler(req):
        return httpx.Response(404) if req.url.path == "/key" else pluto_handler([])(req)

    r = run(handler, Channel(id="p", name="N", url="http://up.example/m.m3u8"))
    assert not r["ok"] and "404" in r["error"]


def test_encrypted_hls_with_a_broken_key_is_a_failure():
    def handler(req):
        return httpx.Response(200, content=b"zu kurz") if req.url.path == "/key" else pluto_handler([])(req)

    r = run(handler, Channel(id="p", name="N", url="http://up.example/m.m3u8"))
    assert not r["ok"] and "Schlüssel" in r["error"]


def test_other_encryption_methods_are_not_decrypted_but_do_not_fail():
    enc = ENC_MEDIA.replace("AES-128", "SAMPLE-AES")
    calls = []

    def handler(req):
        return httpx.Response(200, content=enc.encode()) if req.url.path.endswith("playlist.m3u8") else pluto_handler([])(req)

    r = run(handler, Channel(id="p", name="N", url="http://up.example/m.m3u8"), probe=lambda *a: calls.append(a) or {})
    assert r["ok"] and r["media"] == "HLS (SAMPLE-AES)" and calls == []


def test_media_playlist_uses_the_sample_and_derives_total_bitrate_from_segment_size():  # noqa: E302
    def handler(req):
        if req.url.path.endswith(".m3u8"):
            return httpx.Response(200, content=b"#EXTM3U\n#EXTINF:2.000,\na.ts\n#EXTINF:4.000,\nb.ts\n")
        return httpx.Response(206, headers={"content-range": "bytes 0-767/2000000"}, content=TS)

    r = run(handler, Channel(id="p", name="P", url="http://up.example/p/index.m3u8"),
            probe=lambda data: {"res": "1280x720", "h": 720, "vc": "H.264", "ac": "AAC", "abr": 128})
    assert r["info"]["tbr"] == 4000 and r["info"]["vbr"] == 3872  # 2 MB in 4 s = 4000 kbit/s, minus Audio
    assert r["info"]["res"] == "1280x720" and r["info"]["vc"] == "H.264"


def test_total_bitrate_needs_a_known_segment_size():
    def handler(req):
        if req.url.path.endswith(".m3u8"):
            return httpx.Response(200, content=b"#EXTM3U\n#EXTINF:4,\na.ts\n")
        return httpx.Response(206, content=TS)  # keine Gesamtgröße

    r = run(handler, Channel(id="p", name="P", url="http://up.example/p/index.m3u8"), probe=lambda d: {"vc": "H.264"})
    assert r["info"] == {"vc": "H.264"}


def test_direct_stream_without_probe_has_no_info():
    r = run(lambda req: httpx.Response(200, content=TS), Channel(id="d", name="D", url="http://up.example/live.ts"))
    assert r["ok"] and r["info"] == {}


def test_dash_test_returns_manifest_info():
    r = run(dash_handler(), DASH_CH)
    assert r["info"]["vbr"] == 4200 and r["info"]["abr"] == 128 and r["info"]["res"] == "1280x720"


def test_failed_test_has_empty_info():
    assert run(lambda req: httpx.Response(404), DASH_CH)["info"] == {}


# ---- Speicher und API
def test_store_keeps_info_separately_and_drops_it_when_the_channel_goes_offline(tmp_path):
    s = Store(tmp_path / "store.json")
    s.set_checks([("a", True, None, {"res": "1280x720", "h": 720})])
    assert s.info_for("a") == {"res": "1280x720", "h": 720}
    assert (tmp_path / "stream_info.json").exists() and not (tmp_path / "store.json").exists()  # eigene Datei
    assert Store(tmp_path / "store.json").info_for("a") == {"res": "1280x720", "h": 720}
    s.set_checks([("a", True, None)])                       # ok ohne neue Info: bleibt
    assert s.info_for("a") is not None
    s.set_checks([("a", False, "Status 404", {})])          # offline: veraltete Info weg
    assert s.info_for("a") is None and Store(tmp_path / "store.json").info_for("a") is None


def test_channels_api_reports_info_only_for_tested_channels(env, monkeypatch):
    async def fake(client, ch, timeout=0, probe=None):
        return {"ok": True, "kind": "HLS", "media": "MPEG-TS", "detail": "", "bytes": 1, "ms": 1, "error": None,
                "info": {"res": "1920x1080", "h": 1080, "vc": "H.264", "ac": "AAC", "vbr": 4000, "abr": 128}}

    monkeypatch.setattr("app.streamtest.check_stream", fake)
    assert env.client.post("/api/test", json={"id": ZDF}).json()["info"]["h"] == 1080
    got = {c["id"]: c for c in env.client.get("/api/channels").json()}
    assert got[ZDF]["info"]["vbr"] == 4000
    assert all("info" not in c for cid, c in got.items() if cid != ZDF)


def test_probe_info_decrypts_with_the_given_key_and_iv(monkeypatch):
    seen = {}

    def run_(cmd, **kw):
        seen["cmd"] = cmd
        return SimpleNamespace(stdout=json.dumps({"streams": [{"codec_type": "audio", "codec_name": "aac"}]}).encode())

    monkeypatch.setattr(subprocess, "run", run_)
    assert probe_info("ffprobe", b"x" * 32, decrypt=("aa" * 16, "00" * 15 + "77")) == {"ac": "AAC"}
    cmd = seen["cmd"]
    assert cmd[cmd.index("-decryption_key") + 1] == "aa" * 16 and cmd[cmd.index("-decryption_iv") + 1] == "00" * 15 + "77"
    assert cmd[cmd.index("-i") + 1] == "crypto+pipe:0" and cmd[cmd.index("-f") + 1] == "mpegts"


def test_probe_info_without_decrypt_reads_plain_input(monkeypatch):
    seen = {}
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: seen.update(cmd=cmd) or SimpleNamespace(stdout=b"{}"))
    probe_info("ffprobe", b"x")
    assert "-decryption_key" not in seen["cmd"] and seen["cmd"][seen["cmd"].index("-i") + 1] == "pipe:0"
