import subprocess
from pathlib import Path
from types import SimpleNamespace

from app.playlist import Channel
from app.proxy import DEFAULT_UA
from app.transcode import (TranscodeManager, build_cmd, detect_encoders, rewrite_tx_playlist)

CID = "a" * 12
CH = Channel(id=CID, name="n", url="http://x/y.m3u8", user_agent="UA/1", referrer="http://r/")


def test_build_cmd_nvenc():
    cmd = build_cmd("ffmpeg", CH, "nvenc", Path("out"))
    assert cmd[0] == "ffmpeg"
    assert "h264_nvenc" in cmd
    assert cmd[cmd.index("-i") + 1] == "http://x/y.m3u8"
    assert cmd[cmd.index("-user_agent") + 1] == "UA/1"
    assert cmd[cmd.index("-referer") + 1] == "http://r/"
    assert cmd[cmd.index("-c:a") + 1] == "aac"
    assert cmd[-1].endswith("index.m3u8")


def test_build_cmd_maps_first_streams_for_hls_sources():
    cmd = build_cmd("ffmpeg", CH, "cpu", Path("out"))
    assert ["-map", "0:v:0?", "-map", "0:a:0?"] == [x for i, x in enumerate(cmd) if cmd[i - 1] == "-map" or x == "-map"]


def test_build_cmd_lets_ffmpeg_pick_the_best_dash_variant():
    # in DASH ist 0:v:0 die kleinste Stufe: ohne -map wählt ffmpeg selbst die beste (und lädt nur diese)
    ch = Channel(id=CID, name="vox", url="https://cdn.example/live/vox/browser-dash/vox.mpd?x=1")
    cmd = build_cmd("ffmpeg", ch, "nvenc", Path("out"))
    assert "-map" not in cmd and cmd[cmd.index("-i") + 1].endswith("vox.mpd?x=1")
    assert "h264_nvenc" in cmd and cmd[-1].endswith("index.m3u8")
    # Audio beginnt bei DASH später als das Video: mit Stille auffüllen, sonst fehlt in den ersten Segmenten der Ton
    assert cmd[cmd.index("-af") + 1] == "aresample=async=1:first_pts=0"
    assert cmd.index("-af") < cmd.index("-c:a")


def test_build_cmd_leaves_audio_untouched_for_hls_sources():
    assert "-af" not in build_cmd("ffmpeg", CH, "cpu", Path("out"))


def test_build_cmd_defaults_without_headers():
    ch = Channel(id=CID, name="n", url="http://x/y.m3u8")
    cmd = build_cmd("ffmpeg", ch, "cpu", Path("out"))
    assert "libx264" in cmd
    assert cmd[cmd.index("-user_agent") + 1] == DEFAULT_UA
    assert "-referer" not in cmd


def test_detect_encoders_lists_only_working():
    def run(cmd, **kw):
        ok = "h264_nvenc" in cmd or "libx264" in cmd
        return SimpleNamespace(returncode=0 if ok else 1)

    assert [e["id"] for e in detect_encoders("ffmpeg", run=run)] == ["nvenc", "cpu"]


def test_detect_encoders_survives_missing_ffmpeg():
    def run(cmd, **kw):
        raise FileNotFoundError()

    assert detect_encoders("nope", run=run) == []


def test_detect_encoders_survives_timeout():
    def run(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 1)

    assert detect_encoders("ffmpeg", run=run) == []


def test_rewrite_tx_playlist():
    text = "#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2.0,\nseg00001.ts\n"
    out = rewrite_tx_playlist(text, CID)
    assert f"/tx/{CID}/seg00001.ts" in out.splitlines()
    assert out.splitlines()[1] == "#EXT-X-TARGETDURATION:2"


class FakeProc:
    def __init__(self):
        self.alive = True
        self.terminated = False

    def poll(self):
        return None if self.alive else 1

    def terminate(self):
        self.terminated = True
        self.alive = False

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.alive = False


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def make(tmp_path):
    procs, clock = [], FakeClock()

    def popen(cmd, **kw):
        p = FakeProc()
        p.cmd = cmd
        procs.append(p)
        return p

    return TranscodeManager("ffmpeg", tmp_path, idle_seconds=30, popen=popen, clock=clock), procs, clock


def test_ensure_starts_once_and_reuses(tmp_path):
    m, procs, _ = make(tmp_path)
    m.ensure(CH, "cpu")
    m.ensure(CH, "cpu")
    assert len(procs) == 1
    assert m.is_alive(CID) is True


def test_ensure_restarts_on_encoder_change(tmp_path):
    m, procs, _ = make(tmp_path)
    m.ensure(CH, "cpu")
    m.ensure(CH, "nvenc")
    assert len(procs) == 2
    assert procs[0].terminated is True
    assert "h264_nvenc" in procs[1].cmd


def test_reap_stops_idle_jobs_only(tmp_path):
    m, procs, clock = make(tmp_path)
    m.ensure(CH, "cpu")
    clock.t = 20
    m.reap()
    assert procs[0].terminated is False
    m.touch(CID)
    clock.t = 45
    m.reap()
    assert procs[0].terminated is False  # zuletzt bei t=20 berührt
    clock.t = 60
    m.reap()
    assert procs[0].terminated is True
    assert m.is_alive(CID) is False


def test_read_playlist_waits_for_first_segment(tmp_path):
    m, _, _ = make(tmp_path)
    m.ensure(CH, "cpu")
    assert m.read_playlist(CID) is None
    d = tmp_path / CID
    (d / "index.m3u8").write_text("#EXTM3U\n#EXT-X-TARGETDURATION:2\n", encoding="utf-8")
    assert m.read_playlist(CID) is None
    (d / "index.m3u8").write_text("#EXTM3U\n#EXTINF:2,\nseg00000.ts\n", encoding="utf-8")
    assert "seg00000.ts" in m.read_playlist(CID)


def test_file_path_validates_names(tmp_path):
    m, _, _ = make(tmp_path)
    m.ensure(CH, "cpu")
    (tmp_path / CID / "seg00000.ts").write_bytes(b"x")
    assert m.file_path(CID, "seg00000.ts") == tmp_path / CID / "seg00000.ts"
    assert m.file_path(CID, "missing.ts") is None
    assert m.file_path(CID, "..\\secret") is None
    assert m.file_path("../etc", "seg00000.ts") is None


def test_log_tail(tmp_path):
    m, _, _ = make(tmp_path)
    m.ensure(CH, "cpu")
    (tmp_path / CID / "ffmpeg.log").write_text("x" * 1000 + "Connection refused", encoding="utf-8")
    assert m.log_tail(CID).endswith("Connection refused")
    assert len(m.log_tail(CID)) <= 400


def test_stop_all(tmp_path):
    m, procs, _ = make(tmp_path)
    m.ensure(CH, "cpu")
    m.stop_all()
    assert procs[0].terminated is True


def test_in_memory_sink_receives_put_and_evicts_old_segments(tmp_path):
    import urllib.request

    m, procs, _ = make(tmp_path)
    m.ensure(CH, "cpu")
    try:
        out_url = procs[0].cmd[-1]
        assert out_url.startswith("http://127.0.0.1:") and out_url.endswith("/index.m3u8")
        base = out_url.rsplit("/", 1)[0]

        for i in range(21):
            req = urllib.request.Request(f"{base}/seg{i:05d}.ts", data=f"data-{i}".encode(), method="PUT")
            with urllib.request.urlopen(req, timeout=2) as r:
                assert r.status == 200
        req = urllib.request.Request(out_url, data=b"#EXTM3U\n#EXTINF:2,\nseg00020.ts\n", method="PUT")
        with urllib.request.urlopen(req, timeout=2) as r:
            assert r.status == 200

        assert "seg00020.ts" in m.read_playlist(CID)
        assert m.read_file(CID, "seg00020.ts") == b"data-20"
        assert m.read_file(CID, "seg00000.ts") is None  # älteste Segmente aus Ringpuffer verdrängt
        assert not (tmp_path / CID / "seg00020.ts").exists()
        assert not (tmp_path / CID / "index.m3u8").exists()

        # Stale generation PUT after restart is ignored
        m.ensure(CH, "nvenc")
        req_old = urllib.request.Request(f"{base}/seg00099.ts", data=b"stale", method="PUT")
        with urllib.request.urlopen(req_old, timeout=2) as r:
            assert r.status == 200
        assert m.read_file(CID, "seg00099.ts") is None
    finally:
        m.stop_all()
