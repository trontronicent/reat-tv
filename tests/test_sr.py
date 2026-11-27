"""Stufe "Hochwertig": Planung, Obergrenze, Rückfall und die Befehle der drei Prozesse."""
import subprocess
from pathlib import Path

from app import sr, upscale
from app.playlist import Channel
from tests.conftest import FR, ZDF
from tests.test_quality import set_q

CH = Channel(id="a" * 12, name="Test", url="http://x/index.m3u8", referrer="http://ref/")
SD = {"height": 576, "width": 720, "fps": 25.0, "dar": 16 / 9}


def spec(src=576, to=1080, fps=25.0, dar=16 / 9, vindex=None):
    return upscale.make_spec(upscale.plan(src, to, "best", fps=fps, ai_ok=True, src_w=upscale.square_size(src, dar)[0]),
                             "browser", vindex, src, dar=dar, fps=fps)


# ---- Befehle

def test_spec_carries_the_frame_sizes_with_square_pixels():
    s = spec()
    assert s.ai and s.src_size == (1024, 576) and s.out_size == (1920, 1080) and s.fps == 25.0
    s43 = spec(dar=4 / 3)
    assert s43.src_size == (768, 576) and s43.out_size == (1440, 1080)


def test_decoder_command_zero_bases_the_time_and_forces_a_constant_frame_rate():
    cmd = sr.decode_cmd("ffmpeg", CH, spec(vindex=3), 5555)
    assert cmd[cmd.index("-map") + 1] == "0:v:3"
    vf = cmd[cmd.index("-vf") + 1]
    assert vf.startswith("yadif=") and "scale=1024:576" in vf and "format=rgb24" in vf and vf.endswith("setpts=PTS-STARTPTS")
    assert cmd[cmd.index("-fps_mode") + 1] == "cfr" and cmd[cmd.index("-r") + 1] == "25"
    assert "pipe:1" in cmd and cmd[-1] == "tcp://127.0.0.1:5555" and "-referer" in cmd
    assert cmd[cmd.index("-af") + 1] == "aresample=async=1:first_pts=0"


def test_encoder_command_listens_first_and_keeps_the_audio_untouched():
    cmd = sr.encode_cmd("ffmpeg", "nvenc", spec(), Path("out"), 5555)
    tcp = next(i for i, x in enumerate(cmd) if x.startswith("tcp://"))
    raw = cmd.index("rawvideo")
    assert "listen=1" in cmd[tcp] and tcp < raw               # erst der Anschluss, sonst verklemmt sich der Start
    assert cmd[cmd.index("-video_size") + 1] == "1920x1080" and cmd[cmd.index("-framerate") + 1] == "25"
    assert cmd[cmd.index("-c:a") + 1] == "copy" and cmd[cmd.index("-c:v") + 1] == "h264_nvenc"
    assert cmd[cmd.index("-b:v") + 1] == "8000k" and "hls" in cmd
    assert cmd[cmd.index("-map") + 1] == "1:v:0"


def test_worker_command_gets_both_sizes():
    cfg = sr.SrConfig("py.exe", "model.pth")
    cmd = sr.worker_cmd(cfg, spec())
    assert cmd[0] == "py.exe" and cmd[cmd.index("--in") + 1] == "1024x576" and cmd[cmd.index("--out") + 1] == "1920x1080"


def test_config_needs_both_files(tmp_path):
    py, model = tmp_path / "python.exe", tmp_path / "m.pth"
    assert sr.config_from("", "") is None and sr.config_from(str(py), str(model)) is None
    py.write_text("x")
    model.write_text("x")
    assert sr.config_from(str(py), str(model)) == sr.SrConfig(str(py), str(model))


def test_selftest_needs_ok_and_exit_code_zero():
    cfg = sr.SrConfig("py", "m")
    run = lambda rc, out: (lambda *a, **k: subprocess.CompletedProcess(a, rc, out, b""))
    assert sr.selftest(cfg, run=run(0, b"ok\n")) is True
    assert sr.selftest(cfg, run=run(2, b"")) is False
    assert sr.selftest(cfg, run=run(0, b"falsche Groesse")) is False

    def boom(*a, **k):
        raise subprocess.TimeoutExpired("x", 1)
    assert sr.selftest(cfg, run=boom) is False


class FakeProc:
    def __init__(self, rc=None):
        self.rc, self.terminated = rc, False

    def poll(self):
        return self.rc

    def terminate(self):
        self.terminated = True
        self.rc = 0 if self.rc is None else self.rc

    kill = terminate

    def wait(self, timeout=None):
        return self.rc


def test_pipeline_lives_as_long_as_the_encoder_and_dies_with_any_broken_part():
    dec, mod, enc = FakeProc(), FakeProc(), FakeProc()
    pipe = sr.Pipeline([dec, mod, enc])
    assert pipe.poll() is None
    dec.rc = 0                                   # Quelle zu Ende, ohne Fehler: der Encoder macht fertig
    assert pipe.poll() is None
    mod.rc = 1                                   # Modell abgestürzt: alles beenden
    assert pipe.poll() == 1 and enc.terminated and dec.terminated
    enc.rc = 0
    assert sr.Pipeline([FakeProc(), FakeProc(), enc]).poll() == 0


def test_launch_starts_the_encoder_first_and_waits_until_it_listens():
    order = []
    ports = []

    def popen(cmd, **kw):
        order.append(Path(cmd[0]).name if cmd[0].endswith(("py", "py.exe")) else "ffmpeg:" + ("enc" if "-f" in cmd and cmd[cmd.index("-f") + 1] == "mpegts" else "dec"))
        return FakeProc()
    listening = iter([False, False, True])
    pipe = sr.launch(sr.SrConfig("py", "m"), "ffmpeg", CH, "nvenc", spec(), Path("out"), None, popen=popen,
                     is_listening=lambda port: next(listening), sleep=lambda s: order.append("wait"))
    assert order == ["ffmpeg:enc", "wait", "wait", "py", "ffmpeg:dec"]
    assert len(pipe.procs) == 3 and pipe.procs[-1] is not None


# ---- Planung im Server

def set_best(env, target="browser", height=1080):
    set_q(env, target, "best", height)


def test_the_highest_level_is_selectable_only_with_the_model(env, env_ai):
    assert env.client.get("/api/quality").json()["ai"] is False
    assert env_ai.client.get("/api/quality").json()["ai"] is True
    set_best(env_ai)
    assert env_ai.client.get("/api/quality").json()["targets"]["browser"]["tier"] == "best"


def test_a_standard_definition_channel_goes_through_the_model(env_ai):
    env_ai.sources[ZDF] = SD
    set_best(env_ai)
    env_ai.client.get(f"/stream/{ZDF}.m3u8?t=browser")
    (profile, s), = env_ai.tx.specs
    assert profile == "ai1080h264" and s.ai and s.src_size == (1024, 576) and s.out_size == (1920, 1080)


def test_a_heavy_channel_gets_lanczos_instead(env_ai):
    env_ai.sources[ZDF] = {"height": 720, "width": 1280, "fps": 50.0, "dar": 16 / 9}      # 720p50: zu viel für das Modell
    set_best(env_ai)
    env_ai.client.get(f"/stream/{ZDF}.m3u8?t=browser")
    assert env_ai.tx.specs[0][0] == "lanczos1080h264" and not env_ai.tx.specs[0][1].ai


def test_nothing_is_scaled_when_the_source_is_big_enough_even_at_the_highest_level(env_ai):
    env_ai.sources[ZDF] = {"height": 1080, "fps": 25.0}
    set_best(env_ai)
    env_ai.client.get(f"/stream/{ZDF}.m3u8?t=browser")
    assert env_ai.tx.started == []


def test_plex_never_waits_for_the_model(env_ai):
    from tests.test_plex_marker import fav
    fav(env_ai, ZDF)
    env_ai.sources[ZDF] = SD
    set_best(env_ai, "plex")
    assert env_ai.client.get("/auto/v1").status_code == 200
    s = env_ai.ts.specs[0]
    assert s is not None and not s.ai                      # Lanczos, kein Modell (Plex wartet höchstens 25 s)


def test_only_a_few_streams_use_the_model_at_once(env_ai):
    env_ai.sources[ZDF] = SD
    env_ai.sources[FR] = SD
    set_best(env_ai)
    env_ai.tx.ai_running, env_ai.tx.alive = sr.MAX_STREAMS, False     # voll belegt, und für diesen Sender läuft noch nichts
    env_ai.client.get(f"/stream/{ZDF}.m3u8?t=browser")
    assert not env_ai.tx.specs[0][1].ai and env_ai.tx.specs[0][0] == "lanczos1080h264"


def test_a_failing_pipeline_falls_back_to_lanczos_and_stays_there_for_a_while(env_ai):
    env_ai.sources[ZDF] = SD
    set_best(env_ai)
    env_ai.tx.playlist, env_ai.tx.alive = None, False       # jeder Job stirbt sofort
    assert env_ai.client.get(f"/stream/{ZDF}.m3u8?t=browser").status_code == 502
    assert [p for p, _ in env_ai.tx.specs] == ["ai1080h264", "lanczos1080h264"]     # erst Modell, dann Lanczos
    env_ai.client.get(f"/stream/{ZDF}.m3u8?t=browser")
    assert [p for p, _ in env_ai.tx.specs][-1] == "lanczos1080h264" and len(env_ai.tx.specs) == 3   # nicht noch einmal das Modell


def test_the_source_needs_a_known_aspect_ratio_for_the_model_but_not_for_lanczos(env_ai):
    env_ai.sources[ZDF] = {"height": 576, "fps": 25.0}      # kein "dar": 16:9 angenommen
    set_best(env_ai)
    env_ai.client.get(f"/stream/{ZDF}.m3u8?t=browser")
    assert env_ai.tx.specs[0][1].src_size == (1024, 576)


def test_the_model_tier_never_gets_split_audio_video(env_ai):
    # sr.launch writes plain HLS (index.m3u8): a split job would wait for media0.m3u8 forever and time out.
    env_ai.sources[ZDF] = SD
    env_ai.client.post("/api/cast/profile", json={"mode": "fmp4"})
    set_best(env_ai, "box")
    env_ai.client.get(f"/stream/{ZDF}.m3u8?t=box")
    ai_jobs = [fmt for (_p, s), fmt in zip(env_ai.tx.specs, env_ai.tx.fmts) if s is not None and s.ai]
    assert ai_jobs and "fmp4split" not in ai_jobs
