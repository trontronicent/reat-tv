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


def test_build_cmd_maps_the_given_best_level_without_a_spec():
    # Fallback nach gescheiterter Pipeline: ohne Spec, aber die beste Stufe ist bekannt (nicht 0:v:0 = die kleinste)
    cmd = build_cmd("ffmpeg", CH, "cpu", Path("out"), video_index=4)
    assert cmd[cmd.index("-map") + 1] == "0:v:4"


def test_build_cmd_prefers_the_level_of_the_spec():
    spec = SimpleNamespace(video_index=2, codec="h264", vf="scale=1", kbit=8000)
    cmd = build_cmd("ffmpeg", CH, "cpu", Path("out"), spec, video_index=4)
    assert cmd[cmd.index("-map") + 1] == "0:v:2"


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

        for i in range(40):
            req = urllib.request.Request(f"{base}/seg{i:05d}.ts", data=f"data-{i}".encode(), method="PUT")
            with urllib.request.urlopen(req, timeout=2) as r:
                assert r.status == 200
        # ffmpeg's DELETE for rolled-off segments is ignored so lagging Wi-Fi clients still get 200 OK
        req_del = urllib.request.Request(f"{base}/seg00039.ts", method="DELETE")
        with urllib.request.urlopen(req_del, timeout=2) as r:
            assert r.status == 200
        req = urllib.request.Request(out_url, data=b"#EXTM3U\n#EXTINF:2,\nseg00039.ts\n", method="PUT")
        with urllib.request.urlopen(req, timeout=2) as r:
            assert r.status == 200

        assert "seg00039.ts" in m.read_playlist(CID)
        assert m.read_file(CID, "seg00039.ts") == b"data-39"
        assert m.read_file(CID, "seg00000.ts") is None  # älteste Segmente aus Ringpuffer verdrängt
        assert not (tmp_path / CID / "seg00039.ts").exists()
        assert not (tmp_path / CID / "index.m3u8").exists()

        # Stale generation PUT after restart is ignored
        m.ensure(CH, "nvenc")
        req_old = urllib.request.Request(f"{base}/seg00099.ts", data=b"stale", method="PUT")
        with urllib.request.urlopen(req_old, timeout=2) as r:
            assert r.status == 200
        assert m.read_file(CID, "seg00099.ts") is None
    finally:
        m.stop_all()


# ---- fMP4 with audio and video as separate renditions (Cast receiver)

def test_split_hls_args_write_master_and_one_playlist_per_track():
    from app.transcode import FMP4_SPLIT, hls_args
    args = hls_args("http://127.0.0.1:1/k/1", fmt=FMP4_SPLIT)
    assert args[args.index("-var_stream_map") + 1] == "v:0,agroup:aud a:0,agroup:aud,default:yes"
    assert args[args.index("-master_pl_name") + 1] == "index.m3u8"
    assert args[args.index("-hls_segment_type") + 1] == "fmp4" and "PUT" in args
    assert args[args.index("-hls_segment_filename") + 1] == "http://127.0.0.1:1/k/1/seg%v_%05d.m4s"
    assert args[-1] == "http://127.0.0.1:1/k/1/media%v.m3u8"     # flat names: the sink only knows key/gen/name


def test_split_master_playlist_gets_absolute_addresses_for_both_tracks():
    master = ('#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="group_aud",NAME="audio_1",DEFAULT=YES,'
              'CHANNELS="2",URI="media1.m3u8"\n#EXT-X-STREAM-INF:BANDWIDTH=1,CODECS="avc1.4d4020,mp4a.40.2",'
              'AUDIO="group_aud"\nmedia0.m3u8\n')
    out = rewrite_tx_playlist(master, "k-p")
    assert 'URI="/tx/k-p/media1.m3u8"' in out and "\n/tx/k-p/media0.m3u8\n" in out
    assert "#EXT-X-START" not in out                       # (belongs into the media playlists)
    media = '#EXTM3U\n#EXT-X-MAP:URI="init_1.mp4"\n#EXTINF:2.0,\nseg1_00000.m4s\n'
    out = rewrite_tx_playlist(media, "k-p")
    assert 'URI="/tx/k-p/init_1.mp4"' in out and "/tx/k-p/seg1_00000.m4s" in out and "#EXT-X-START" in out


def test_split_job_counts_video_segments_and_serves_the_master(tmp_path):
    import urllib.request

    from app.transcode import FMP4_SPLIT
    m, procs, _ = make(tmp_path)
    m.ensure(CH, "cpu", fmt=FMP4_SPLIT)
    try:
        base = procs[0].cmd[-1].rsplit("/", 1)[0]

        def put(name, data):
            req = urllib.request.Request(f"{base}/{name}", data=data, method="PUT")
            with urllib.request.urlopen(req, timeout=2) as r:
                assert r.status == 200

        put("init_0.mp4", b"i0")
        put("init_1.mp4", b"i1")
        assert m.read_playlist(CID) is None and m.entry_playlist(CID) is None
        for i in range(40):
            put(f"seg0_{i:05d}.m4s", b"v")
            put(f"seg1_{i:05d}.m4s", b"a")
        put("media0.m3u8", b'#EXTM3U\n#EXT-X-MAP:URI="init_0.mp4"\n#EXTINF:2,\nseg0_00039.m4s\n')
        put("media1.m3u8", b'#EXTM3U\n#EXT-X-MAP:URI="init_1.mp4"\n#EXTINF:2,\nseg1_00039.m4s\n')
        assert "seg0_00039.m4s" in m.read_playlist(CID)         # progress = the video playlist
        assert m.entry_playlist(CID) is None                     # master not written yet
        put("index.m3u8", b'#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1,AUDIO="group_aud"\nmedia0.m3u8\n')
        assert "#EXT-X-STREAM-INF" in m.entry_playlist(CID)
        assert m.read_file(CID, "media1.m3u8").startswith(b"#EXTM3U")
        # both init segments survive the eviction, which keeps twice as many segments (two tracks)
        assert m.read_file(CID, "init_0.mp4") == b"i0" and m.read_file(CID, "init_1.mp4") == b"i1"
        assert m.read_file(CID, "seg0_00039.m4s") == b"v" and m.read_file(CID, "seg1_00039.m4s") == b"a"
        assert m.read_file(CID, "seg0_00000.m4s") is None
    finally:
        m.stop_all()


def test_stalled_job_is_detected_and_restarted(tmp_path):
    m, procs, clock = make(tmp_path)
    try:
        m.ensure(CH, "cpu")
        job = m._jobs[CID]
        m._put(CID, job.gen, "index.m3u8", b"#EXTM3U\n#EXTINF:2,\nseg00000.ts\n")
        assert m.is_alive(CID) is True
        clock.t = 15
        m.touch(CID)
        assert m.is_alive(CID) is True
        # No output for > stale_seconds (20s): job is deadlocked even though proc.poll() is None
        clock.t = 25
        m.touch(CID)
        assert m.is_alive(CID) is False
        m.ensure(CH, "cpu")
        assert len(procs) == 2
        assert procs[0].terminated is True
        assert m.is_alive(CID) is True
    finally:
        m.stop_all()


def test_reap_kills_stalled_job_even_when_touched(tmp_path):
    m, procs, clock = make(tmp_path)
    try:
        m.ensure(CH, "cpu")
        job = m._jobs[CID]
        m._put(CID, job.gen, "index.m3u8", b"#EXTM3U\n#EXTINF:2,\nseg00000.ts\n")
        clock.t = 25
        m.touch(CID)  # client still polling stale playlist
        m.reap()
        assert procs[0].terminated is True
        assert m.is_alive(CID) is False
    finally:
        m.stop_all()
