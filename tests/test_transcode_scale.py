"""ffmpeg-Aufruf und Jobs, wenn hochskaliert wird."""
import subprocess
from pathlib import Path

from app import upscale as u
from app.playlist import Channel
from app.transcode import TranscodeManager, build_cmd, build_ts_cmd, job_key, CID_RE

CH = Channel(id="a" * 12, name="Test", url="http://x/index.m3u8")
DASH = Channel(id="b" * 12, name="Dash", url="http://x/live.mpd")


def spec(target="browser", src=576, to=1080, vindex=None):
    return u.make_spec(u.plan(src, to, "good"), target, vindex, src)


def test_scaled_command_has_filter_bitrate_and_explicit_stream():
    cmd = build_cmd("ffmpeg", CH, "nvenc", Path("out"), spec(vindex=2))
    assert cmd[cmd.index("-map") + 1] == "0:v:2"                       # beste Stufe, nicht die erste
    vf = cmd[cmd.index("-vf") + 1]
    assert "h='max(ih,1080)'" in vf and "flags=lanczos" in vf and vf.endswith("setsar=1")
    assert cmd[cmd.index("-b:v") + 1] == "8000k" and cmd[cmd.index("-maxrate") + 1] == "10000k"
    assert cmd[cmd.index("-c:v") + 1] == "h264_nvenc"


def test_without_a_spec_nothing_changes():
    cmd = build_cmd("ffmpeg", CH, "nvenc", Path("out"))
    assert "-vf" not in cmd and "-b:v" not in cmd and cmd[cmd.index("-map") + 1] == "0:v:0?"


def test_hevc_for_the_box_in_4k_with_a_fallback_for_the_cpu():
    s = spec("box", 1080, 2160)
    assert s.codec == "hevc"
    assert "hevc_nvenc" in build_cmd("ffmpeg", CH, "nvenc", Path("out"), s)
    assert "libx264" in build_cmd("ffmpeg", CH, "cpu", Path("out"), s)    # x265 ist für Live zu langsam


def test_dash_keeps_its_own_stream_choice_but_gets_the_filter():
    cmd = build_cmd("ffmpeg", DASH, "nvenc", Path("out"), spec())
    assert "-map" not in cmd and "-vf" in cmd and "-af" in cmd


def test_plex_stream_copies_unless_scaling():
    plain = build_ts_cmd("ffmpeg", CH)
    assert plain[plain.index("-c") + 1] == "copy" and "-vf" not in plain
    cmd = build_ts_cmd("ffmpeg", CH, spec("plex"), "nvenc")
    assert "-vf" in cmd and cmd[cmd.index("-c:a") + 1] == "copy" and cmd[cmd.index("-c:v") + 1] == "h264_nvenc"
    assert "-c" not in cmd and cmd[-1] == "pipe:1"


def test_job_keys_and_validation():
    assert job_key("a" * 12) == "a" * 12 and job_key("a" * 12, "lanczos1080h264") == "a" * 12 + "-lanczos1080h264"
    assert CID_RE.match("a" * 12 + "-lanczos1080h264") and not CID_RE.match("a" * 12 + "-../x")
    assert not CID_RE.match("../" + "a" * 9)


class FakeProc:
    def __init__(self):
        self.dead = False

    def poll(self):
        return 0 if self.dead else None

    def terminate(self):
        self.dead = True

    def wait(self, timeout=None):
        return 0

    kill = terminate


def test_two_profiles_of_one_channel_run_side_by_side(tmp_path):
    procs = []

    def popen(cmd, **kw):
        procs.append(FakeProc())
        return procs[-1]
    m = TranscodeManager("ffmpeg", tmp_path, popen=popen)
    m.ensure(CH, "nvenc", spec(), "lanczos1080h264")
    m.ensure(CH, "nvenc", spec("box", 576, 2160), "lanczos2160hevc")
    assert len(procs) == 2 and not procs[0].dead and not procs[1].dead
    assert m.is_alive(job_key(CH.id, "lanczos1080h264")) and m.is_alive(job_key(CH.id, "lanczos2160hevc"))
    m.ensure(CH, "nvenc", spec(), "lanczos1080h264")           # gleicher Job: nicht neu starten
    assert len(procs) == 2
    m.stop_all()
    assert all(p.dead for p in procs)
