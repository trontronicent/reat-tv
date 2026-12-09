"""Modus "Übergangsbild: immer": Mischpult, Befehle der Pipeline, Planung im Server."""
import io
import json
from pathlib import Path

import pytest

from app import mixer as mx, pipe, sr, upscale as u
from app.playlist import Channel
from tests.conftest import FR, ZDF, build_env
from tests.test_plex_marker import fav
from tests.test_quality import set_q

W, H, FPS = 16, 8, 25.0
FRAME = W * H * 3 // 2
SLATE = b"S" * FRAME


def frame(n: int) -> bytes:
    return bytes([n % 250 + 1]) * FRAME


class Out(io.BytesIO):
    def sendall(self, data):
        self.write(data)


def make(clock=None):
    v, a = io.BytesIO(), Out()
    return mx.Mixer(W, H, FPS, SLATE, v, a, clock or (lambda: 0.0)), v, a


def frames_of(buf: io.BytesIO) -> list[bytes]:
    data = buf.getvalue()
    return [data[i:i + FRAME] for i in range(0, len(data), FRAME)]


def feed(m, frames=0, audio_seconds=0.0, start=0):
    for i in range(frames):
        m.push_video(frame(start + i))
    m.push_audio(bytes(int(audio_seconds * mx.RATE) * mx.SAMPLE_BYTES))


# ---- Mischpult

def test_it_shows_the_logo_until_enough_of_the_channel_is_there():
    m, v, a = make()
    for _ in range(3):
        m.tick()
    assert frames_of(v) == [SLATE] * 3 and not m.live
    assert len(a.getvalue()) == 3 * (mx.RATE // 25) * 4            # auch beim Logo läuft der Ton (Stille) im Takt


def test_it_switches_to_the_channel_once_a_second_is_buffered_and_keeps_the_order():
    m, v, a = make()
    feed(m, frames=int(FPS), audio_seconds=1.0)
    m.tick()
    assert m.live and frames_of(v)[0] == frame(0)
    m.tick()
    assert frames_of(v)[1] == frame(1)


def test_a_little_video_without_sound_stays_on_the_logo():
    m, v, a = make()
    feed(m, frames=int(FPS), audio_seconds=0.1)
    m.tick()
    assert not m.live


def test_a_channel_that_never_sends_sound_starts_silently_after_a_while():
    t = [0.0]
    m, v, a = make(lambda: t[0])
    feed(m, frames=int(FPS))
    m.tick()
    t[0] = mx.NO_AUDIO_SECONDS - 0.1
    m.tick()
    assert not m.live
    t[0] = mx.NO_AUDIO_SECONDS
    a.seek(0), a.truncate()
    m.tick()
    assert m.live and frames_of(v)[-1] == frame(0)
    assert a.getvalue() == bytes(len(a.getvalue())) and a.getvalue()


def test_the_wait_for_sound_starts_when_the_pictures_are_ready():
    t = [0.0]
    m, v, a = make(lambda: t[0])
    t[0] = mx.NO_AUDIO_SECONDS * 2
    m.tick()
    feed(m, frames=int(FPS))
    m.tick()
    assert not m.live


def test_sound_that_starts_late_joins_at_its_frame():
    t = [0.0]
    m, v, a = make(lambda: t[0])
    feed(m, frames=int(FPS) * 2)
    m.tick()
    t[0] = mx.NO_AUDIO_SECONDS
    for _ in range(5):
        m.tick()
    assert m.live and m.v_out == 5
    m.push_audio(samples(mx.RATE * mx.SAMPLE_BYTES))                             # der Decoder füllt ab Position 0 auf
    a.seek(0), a.truncate()
    m.tick()
    assert first_sample(a, 0) == 5 * mx.RATE // 25 + 1


def test_the_logo_comes_back_when_the_source_runs_dry_and_the_sound_is_dropped():
    m, v, a = make()
    feed(m, frames=int(FPS), audio_seconds=1.0)
    for _ in range(int(FPS)):
        m.tick()                                        # alles Gepufferte ausgeben
    assert m.live
    m.tick()                                            # Puffer leer: Logo
    assert not m.live and frames_of(v)[-1] == SLATE
    feed(m, frames=int(FPS), audio_seconds=1.0, start=100)
    m.tick()
    assert m.live and frames_of(v)[-1] == frame(100)


def test_the_video_lead_keeps_a_whole_audio_packet_ahead():
    # ffmpeg liest s16le in Paketen zu 1024 Samples; bei 50 fps bringt ein Tick nur 960 (libx264 hing ohne Vorlauf)
    assert mx.video_lead(25) == 1 and mx.video_lead(50) == 2 and mx.video_lead(60) == 2
    assert all(mx.video_lead(f) * mx.RATE / f >= mx.PCM_PACKET_SAMPLES for f in (23.976, 25, 29.97, 30, 50, 59.94, 60))
    assert mx.video_lead(0) == 1


def test_the_lead_writer_holds_back_frames_but_keeps_their_order():
    out = io.BytesIO()
    w = mx.VideoLead(out, 2)
    for n in range(5):
        w.write(frame(n))
        w.flush()
    assert frames_of(out) == [frame(0), frame(1), frame(2)]


def test_every_tick_writes_exactly_one_picture_and_the_matching_sound_without_drift():
    m, v, a = make()
    feed(m, frames=100, audio_seconds=5.0)
    for _ in range(100):
        m.tick()
    assert len(frames_of(v)) == 100
    assert len(a.getvalue()) == 4 * round(mx.RATE * 100 / FPS)      # 4 s Ton für 4 s Bild, auch bei krummen Raten


def test_missing_sound_is_filled_with_silence_not_skipped():
    m, v, a = make()
    feed(m, frames=int(FPS), audio_seconds=0.5)
    for _ in range(int(FPS)):
        m.tick()
    assert len(a.getvalue()) == 4 * round(mx.RATE * FPS / FPS)
    assert a.getvalue()[-100:] == bytes(100)


def test_ntsc_rates_do_not_drift():
    v, a = io.BytesIO(), Out()
    m = mx.Mixer(W, H, 29.97, SLATE, v, a, lambda: 0.0)
    for _ in range(300):
        m.tick()
    assert len(a.getvalue()) == 4 * round(mx.RATE * 300 / 29.97)


def test_it_gives_up_only_after_the_source_has_been_silent_for_very_long():
    t = [0.0]
    m, v, a = make(lambda: t[0])
    assert m.tick() is True
    t[0] = mx.GIVE_UP - 1
    assert m.tick() is True
    t[0] = mx.GIVE_UP + 1
    assert m.tick() is False


def test_a_filled_buffer_is_no_stall_even_when_the_encoder_is_slow():
    t = [0.0]
    m, v, a = make(lambda: t[0])
    t[0] = 100.0
    for i in range(m.max_frames):
        m.vq.append(frame(i))
    assert not m.stalled(mx.STALL_SECONDS)                          # solange der Puffer voll ist, hängt die Quelle nicht
    m.vq.popleft()
    assert m.stalled(mx.STALL_SECONDS)


def test_partial_buffer_below_fill_on_slate_still_detects_stall():
    t = [0.0]
    m, v, a = make(lambda: t[0])
    feed(m, frames=m.fill - 1, audio_seconds=0.5)
    t[0] = mx.STALL_SECONDS + 1
    assert m.tick() is True
    assert not m.live
    assert m.stalled(mx.STALL_SECONDS)


def test_frames_of_an_old_source_run_are_dropped_and_the_buffers_start_clean():
    m, v, a = make()
    feed(m, frames=5, audio_seconds=1.0)
    old = m.gen
    new = m.new_source()
    assert new == old + 1 and not m.vq and not m.aq
    m.push_video(frame(1), old)                                     # Nachzügler des alten Laufs
    m.push_video(frame(2), new)
    assert list(m.vq) == [frame(2)]


def test_a_blocked_reader_of_the_old_run_is_released_by_the_restart():
    import threading
    m, v, a = make()
    for i in range(m.max_frames):
        m.push_video(frame(i), m.gen)
    t = threading.Thread(target=m.push_video, args=(frame(9), m.gen), daemon=True)
    t.start()
    t.join(0.3)
    assert t.is_alive()
    m.new_source()
    t.join(2)
    assert not t.is_alive() and not m.vq


def samples(n_bytes):
    """Ton, an dem sich die Position ablesen lässt: jedes Sample trägt seine Nummer (linker Kanal, 16 Bit)."""
    return b"".join(int(i % 30000 + 1).to_bytes(2, "little") + bytes(2) for i in range(n_bytes // mx.SAMPLE_BYTES))


def first_sample(a, tick):
    per = mx.RATE // int(FPS) * mx.SAMPLE_BYTES
    return int.from_bytes(a.getvalue()[tick * per:tick * per + 2], "little")


def test_audio_stays_with_its_frame_when_the_audio_buffer_is_ahead():
    m, v, a = make()
    m.push_audio(samples(3 * mx.RATE * mx.SAMPLE_BYTES))
    feed(m, frames=int(FPS))
    for _ in range(3):
        m.tick()
    assert m.live and first_sample(a, 0) == 1 and first_sample(a, 1) == 1921


def test_a_source_pause_keeps_the_audio_for_the_frames_that_follow():
    m, v, a = make()
    m.push_audio(samples(2 * mx.RATE * mx.SAMPLE_BYTES))
    feed(m, frames=int(FPS))
    for _ in range(int(FPS) + 5):                                      # Bilder aufgebraucht, 5 Takte Logo
        m.tick()
    assert not m.live
    feed(m, frames=int(FPS))
    m.tick()
    assert m.live
    assert first_sample(a, int(FPS) + 5) == (int(FPS) * 1920) % 30000 + 1        # genau dort geht der Ton weiter, wo das Bild weitergeht


def test_old_audio_is_skipped_when_the_frames_are_further_along():
    m, v, a = make()
    feed(m, frames=int(FPS))
    m.push_audio(samples(mx.RATE * mx.SAMPLE_BYTES))
    m.tick()
    m.v_out = 10                                                       # das Bild ist schon bei Takt 10
    m.tick()
    assert first_sample(a, 1) == 19201


def test_a_half_filled_tick_is_plain_silence_not_a_scrap_of_sound():
    m, v, a = make()
    m.push_audio(samples(int(0.5 * mx.RATE) * mx.SAMPLE_BYTES))
    feed(m, frames=int(FPS) * 3)
    per = mx.RATE // int(FPS) * mx.SAMPLE_BYTES
    while len(a.getvalue()) < per * 14:
        m.tick()
    assert a.getvalue()[-per:] == bytes(per)


def test_while_the_logo_runs_a_full_audio_buffer_never_blocks_the_decoder():
    m, v, a = make()
    import threading
    t = threading.Thread(target=m.push_audio, args=(bytes(m.max_audio + 4000),), daemon=True)
    t.start()
    t.join(2)
    assert not t.is_alive() and len(m.aq) <= m.max_audio


def test_dropping_audio_keeps_whole_samples_with_an_uneven_tail():
    m, v, a = make()
    m.push_audio(bytes(m.max_audio + 3))                               # TCP liefert auch halbe Samples
    assert (m.a_in - len(m.aq)) % mx.SAMPLE_BYTES == 0


# ---- Aufsicht über die Quelle

class FakeGroup:
    """Ein Decoder, der n Bilder liefert und dann hängt (oder endet)."""

    def __init__(self, frames=0, ends=False):
        self.stdout = io.BytesIO(b"".join(frame(i) for i in range(frames)))
        self.ends, self.killed, self.waited = ends, False, False

    def poll(self):
        return 0 if self.ends or self.killed else None

    def kill(self):
        self.killed = True

    def wait(self):
        self.waited = True


class World:
    """Falsche Uhr: sleep() lässt sie vorgehen; nach `rounds` Neustarts hört die Aufsicht auf."""

    def __init__(self, groups, rounds):
        self.t, self.groups, self.rounds, self.spawned, self.slept, self.logs = 0.0, list(groups), rounds, [], [], []
        self.m, _, _ = make(lambda: self.t)
        self.src = mx.Source(self.m, self.spawn, clock=lambda: self.t, sleep=self.sleep, log=self.logs.append)

    def spawn(self):
        g = self.groups.pop(0)
        self.spawned.append(g)
        return g

    def sleep(self, x):
        import time
        time.sleep(0.01)                                               # der Lese-Thread bekommt Zeit, die Bilder abzuliefern
        self.slept.append(x)
        self.t += x
        if self.m.vq:                                                  # und der Takt gibt sie aus (sonst gälte ein voller Puffer)
            self.m.last_seen = self.t
            self.m.vq.clear()
        if self.m.restarts >= self.rounds:
            self.src.stop = True


def test_a_decoder_that_hangs_after_some_frames_is_killed_and_restarted():
    w = World([FakeGroup(frames=30)], rounds=1)
    w.src.once()
    first = w.spawned[0]
    assert first.killed and first.waited                              # der hängende Decoder ist weg
    assert w.m.restarts == 1 and "no frame" in w.logs[0]
    assert w.t >= mx.STALL_SECONDS                                    # nicht früher als nach der Frist


def test_a_decoder_that_never_delivers_gets_more_time_for_the_first_picture():
    w = World([FakeGroup(frames=0)], rounds=1)
    w.src.once()
    assert w.t >= mx.FIRST_FRAME_SECONDS
    assert "after start" in w.logs[0]


def test_an_ended_decoder_is_restarted_and_does_not_end_the_stream():
    w = World([FakeGroup(frames=10, ends=True) for _ in range(3)], rounds=2)
    w.src.run()
    assert len(w.spawned) == 2 and w.m.restarts == 2
    assert all("exited" in x for x in w.logs)
    assert w.m.tick() is True                                          # das Mischpult selbst läuft weiter


def test_restarts_back_off_up_to_a_cap():
    w = World([FakeGroup(frames=0, ends=True) for _ in range(8)], rounds=6)
    w.src.run()
    pauses = [x for x in w.slept if x not in (mx.CHECK,)]
    assert pauses[:5] == [2.0, 5.0, 10.0, 30.0, 30.0]


def test_a_healthy_run_resets_the_pause(monkeypatch):
    monkeypatch.setattr(mx, "HEALTHY_SECONDS", 10.0)                   # (der Lauf hier liefert kurz, hängt dann 15 s)
    ok = FakeGroup(frames=int(FPS) * 2)
    w = World([FakeGroup(frames=0, ends=True), ok, FakeGroup(frames=0, ends=True)], rounds=3)
    w.src.run()
    pauses = [x for x in w.slept if x != mx.CHECK]
    assert pauses[0] == 2.0 and pauses[1] == 2.0                       # nach dem gesunden Lauf wieder die kleine Pause


def test_nothing_of_the_old_run_survives_into_the_new_one():
    w = World([FakeGroup(frames=40)], rounds=1)
    w.m.push_audio(b"\x01\x02\x03")                                   # halbes Sample vom alten Lauf
    w.src.once()
    assert w.m.gen == 1 and len(w.m.aq) == 0


def test_a_wrong_sized_logo_is_refused():
    with pytest.raises(ValueError):
        mx.Mixer(W, H, FPS, b"x", io.BytesIO(), Out())


def test_video_backpressure_blocks_instead_of_growing(monkeypatch):
    import threading
    monkeypatch.setattr(mx, "MAX_VIDEO_BYTES", FRAME * 4)
    m, v, a = make()
    for i in range(4):
        m.push_video(frame(i))
    t = threading.Thread(target=m.push_video, args=(frame(9),), daemon=True)
    t.start()
    t.join(0.3)
    assert t.is_alive() and len(m.vq) == 4                # Puffer voll: der Decoder muss warten
    m.fill = 99                                           # (nicht live)
    m.live = True
    m.tick()
    t.join(2)
    assert not t.is_alive() and len(m.vq) == 4


# ---- Befehle

CH = Channel(id="a" * 12, name="T", url="http://x/index.m3u8", referrer="http://r/")


def pipe_spec(src_h=576, to=0, ai=False, target="browser"):
    p = u.plan(src_h, to, "good" if not ai else "best", fps=25.0, ai_ok=ai, src_w=1024)
    p, spec = u.make_pipe_plan(p, target, 2, src_h, dar=16 / 9, fps=25.0)
    return p, spec


def test_without_scaling_the_pipeline_keeps_the_size_of_the_source():
    p, s = pipe_spec(576)
    assert p.kind == "pipe" and s.pipe and s.out_size == (1024, 576) and s.vf == ""
    assert pipe_spec(1080)[1].out_size == (1920, 1080)
    assert pipe_spec(720)[1].out_size == (1280, 720)


def test_nothing_is_shrunk_or_guessed_so_big_or_unknown_sources_stay_out_of_the_pipeline():
    assert pipe_spec(2160)[1] is None                       # 4K: weder verkleinern noch durch rohe Bilder schicken
    assert pipe_spec(1440)[1] is None
    p, spec = u.make_pipe_plan(u.Plan("passthrough"), "box", None, None)
    assert spec is None and p.kind == "passthrough"          # Höhe unbekannt: nicht raten (früher: 720p)
    p, spec = u.make_pipe_plan(u.plan(576, 2160, "good"), "box", None, 576, dar=16 / 9)
    assert p.kind == "lanczos" and spec is None              # Ziel über 1080p: normaler Lanczos-Job, nicht die Pipeline


def test_scaling_still_applies_inside_the_pipeline():
    p, s = pipe_spec(576, to=1080)
    assert p.kind == "lanczos" and s.out_size == (1920, 1080) and s.pipe and s.kbit == 8000
    assert u.profile_of(p, s) == "lanczos1080h264p"             # eigener Job, kollidiert nicht mit dem normalen Lanczos


def test_profiles_for_the_pipeline_are_valid_job_keys():
    from app.transcode import CID_RE, job_key
    for p, s in (pipe_spec(576), pipe_spec(576, to=2160, target="box"), pipe_spec(576, to=1080, ai=True)):
        assert CID_RE.match(job_key("a" * 12, u.profile_of(p, s))), u.profile_of(p, s)


def test_decoder_command_gives_raw_frames_and_raw_sound_at_a_constant_rate():
    p, s = pipe_spec(576)
    cmd = pipe.decode_cmd("ffmpeg", CH, s, 4000)
    assert cmd[cmd.index("-map") + 1] == "0:v:2" and "-referer" in cmd
    vf = cmd[cmd.index("-vf") + 1]
    assert "scale=1024:576" in vf and "format=yuv420p" in vf and vf.endswith("setpts=PTS-STARTPTS")
    assert cmd[cmd.index("-fps_mode") + 1] == "cfr" and cmd[cmd.index("-f") + 1] == "rawvideo"
    assert cmd[-3:] == ["-f", "s16le", "tcp://127.0.0.1:4000"]


def test_with_the_model_the_decoder_hands_small_rgb_frames_to_it():
    p, s = pipe_spec(576, to=1080, ai=True)
    vf = pipe.decode_cmd("ffmpeg", CH, s, 4000)
    assert "scale=1024:576" in vf[vf.index("-vf") + 1] and "format=rgb24" in vf[vf.index("-vf") + 1]


def test_encoder_listens_first_and_writes_hls_or_ts():
    p, s = pipe_spec(576)
    hls = pipe.encode_cmd("ffmpeg", "nvenc", s, Path("out"), 4001)
    assert hls.index("-i") < hls.index("pipe:0") and "listen=1" in hls[hls.index("-i") + 1]       # Anschluss vor dem Video
    assert "hls" in hls and hls[hls.index("-framerate") + 1] == "25"
    ts = pipe.encode_cmd("ffmpeg", "nvenc", s, None, 4001)
    assert ts[-1] == "pipe:1" and "mpegts" in ts and "hls" not in ts


def test_mixer_command_gets_size_rate_logo_and_ports():
    p, s = pipe_spec(576)
    cmd = pipe.mixer_cmd(s, Path("logo.yuv"), 5000, 5001, ["ffmpeg", "-i", "x y"])
    assert cmd[cmd.index("--size") + 1] == "1024x576" and cmd[cmd.index("--audio-in") + 1] == "5000"
    assert cmd[cmd.index("--audio-out") + 1] == "5001" and cmd[cmd.index("--slate") + 1] == "logo.yuv"
    assert json.loads(cmd[cmd.index("--decoder") + 1]) == ["ffmpeg", "-i", "x y"] and "--worker" not in cmd
    cmd = pipe.mixer_cmd(s, Path("logo.yuv"), 5000, 5001, ["a"], ["w", "1"])
    assert json.loads(cmd[cmd.index("--worker") + 1]) == ["w", "1"]


class Proc:
    def __init__(self, cmd, kw):
        self.cmd, self.kw, self.rc = cmd, kw, None

    def poll(self):
        return self.rc

    def kill(self):
        self.rc = -9

    terminate = kill

    def wait(self, timeout=None):
        return self.rc


def test_launch_order_is_encoder_then_mixer_and_it_waits_for_each_port():
    started, asked = [], []

    def popen(cmd, **kw):
        started.append(Proc(cmd, kw))
        return started[-1]
    p, s = pipe_spec(576)
    pl = pipe.launch(None, "ffmpeg", CH, "nvenc", s, Path("out"), None, Path("logo.yuv"), popen=popen,
                     is_listening=lambda port: asked.append(port) or True, sleep=lambda x: None)
    kinds = ["enc" if "-framerate" in x.cmd else "mix" if "--slate" in x.cmd else "dec" for x in started]
    assert kinds == ["enc", "mix"] and len(asked) == 2 and len(pl.procs) == 2      # den Decoder startet das Mischpult selbst
    assert pl.procs[-1] is started[0]                            # der Encoder bestimmt, ob die Pipeline lebt
    dec = json.loads(started[1].cmd[started[1].cmd.index("--decoder") + 1])
    assert dec[0] == "ffmpeg" and dec[-1].startswith("tcp://127.0.0.1:")


def test_launch_with_the_model_hands_the_worker_to_the_mixer_too():
    started = []
    p, s = pipe_spec(576, to=1080, ai=True)
    pl = pipe.launch(sr.SrConfig("py", "m"), "ffmpeg", CH, "nvenc", s, Path("out"), None, Path("l.yuv"),
                     popen=lambda cmd, **kw: started.append(Proc(cmd, kw)) or started[-1],
                     is_listening=lambda port: True, sleep=lambda x: None)
    assert len(pl.procs) == 2 and "srworker" in started[1].cmd[started[1].cmd.index("--worker") + 1]


# ---- im Server

@pytest.fixture
def full_env(tmp_path):
    return build_env(tmp_path, slate="full")


def test_full_mode_sends_every_stream_through_the_pipeline_and_forces_transcode(full_env):
    full_env.sources[ZDF] = {"height": 576, "width": 720, "fps": 25.0, "dar": 16 / 9}
    full_env.tx.playlist = "#EXTM3U\n" + "".join(f"#EXTINF:2,\nseg{i:05d}.ts\n" for i in range(3))  # the box waits for 3
    assert full_env.client.get(f"/api/playback/{ZDF}").json()["forced"] == "pipeline"
    r = full_env.client.get(f"/stream/{ZDF}.m3u8?t=box")
    assert r.status_code == 200 and f"/tx/{ZDF}-pipe576h264p/" in r.text
    (profile, spec), = full_env.tx.specs
    assert profile == "pipe576h264p" and spec.pipe and spec.out_size == (1024, 576)


def test_a_big_enough_channel_still_goes_through_but_is_not_scaled(full_env):
    full_env.sources[ZDF] = {"height": 1080, "fps": 50.0, "dar": 16 / 9}
    set_q(full_env, "browser", "good", 1080)
    full_env.client.get(f"/stream/{ZDF}.m3u8?t=browser")
    (profile, spec), = full_env.tx.specs
    assert profile == "pipe1080h264p" and spec.out_size == (1920, 1080) and spec.fps == 50.0


def test_scaling_runs_inside_the_pipeline_in_full_mode(full_env):
    full_env.sources[ZDF] = {"height": 576, "fps": 25.0, "dar": 16 / 9}
    set_q(full_env, "browser", "good", 1080)
    full_env.client.get(f"/stream/{ZDF}.m3u8?t=browser")
    assert full_env.tx.specs[0][0] == "lanczos1080h264p" and full_env.tx.specs[0][1].pipe


def test_plex_gets_the_pipeline_with_the_logo_and_no_prebuffer_in_full_mode(full_env):
    fav(full_env, ZDF)
    full_env.sources[ZDF] = {"height": 576, "fps": 25.0, "dar": 16 / 9}
    assert full_env.client.get("/auto/v1").status_code == 200
    spec = full_env.ts.specs[0]
    assert spec is not None and spec.pipe and spec.out_size == (1024, 576)


def test_a_failing_pipeline_falls_back_to_the_light_way_for_that_channel(full_env):
    full_env.sources[ZDF] = {"height": 576, "fps": 25.0, "dar": 16 / 9}
    full_env.tx.playlist, full_env.tx.alive = None, False
    assert full_env.client.get(f"/stream/{ZDF}.m3u8?t=box").status_code == 502
    assert [p for p, _ in full_env.tx.specs][0] == "pipe576h264p"
    full_env.tx.specs.clear()
    full_env.tx.playlist, full_env.tx.alive = "#EXTM3U\n#EXTINF:2,\nseg00000.ts\n", True
    r = full_env.client.get(f"/stream/{ZDF}.m3u8?t=box")
    assert r.status_code == 200 and "/relay/" in r.text          # nicht noch einmal die Pipeline: wie im Modus "leicht"
    assert full_env.client.get(f"/api/playback/{ZDF}").json().get("forced") is None


def test_the_fmp4_fallback_after_a_failed_pipeline_takes_the_best_level(full_env):
    # ORF 1: Pipeline scheitert, der Ersatz lief mit -map 0:v:0 = 512x288 statt der 720p-Stufe (Index 4)
    full_env.client.post("/api/cast/profile", json={"mode": "fmp4"})
    full_env.sources[ZDF] = {"height": 720, "fps": 50.0, "dar": 16 / 9, "vindex": 4}
    full_env.tx.playlist, full_env.tx.alive = None, False
    assert full_env.client.get(f"/stream/{ZDF}.m3u8?t=box").status_code == 502
    assert full_env.tx.specs[-1][1] is None                     # (der Ersatz lief ohne Spec)
    assert full_env.tx.video_indexes[-1] == 4


def test_changing_the_mode_adapts_the_playback_setting_automatically(env):
    assert env.client.get(f"/api/playback/{ZDF}").json().get("forced") is None
    env.client.post("/api/slate", json={"mode": "full"})
    assert env.client.get(f"/api/playback/{ZDF}").json()["forced"] == "pipeline"
    env.client.post("/api/slate", json={"mode": "off"})
    assert env.client.get(f"/api/playback/{ZDF}").json().get("forced") is None


def test_scaling_list_ignores_plain_pipeline_jobs(full_env):
    full_env.tx.keys = [f"{ZDF}-pipe576h264p", f"{FR}-lanczos1080h264p"]
    for cid in (ZDF, FR):
        full_env.client.post("/api/viewing", json={"client": cid, "id": cid})
    assert full_env.client.get("/api/activity").json()["scaling"] == [{"id": FR, "kind": "lanczos", "height": 1080}]


def test_a_4k_source_is_left_alone_in_full_mode(full_env):
    full_env.sources[ZDF] = {"height": 2160, "fps": 25.0, "dar": 16 / 9}
    r = full_env.client.get(f"/stream/{ZDF}.m3u8?t=box")
    assert r.status_code == 200 and full_env.tx.started == []                 # kein Neukodieren, keine Pipeline
    assert "/relay/" in r.text                                                # aber das Logo am Anfang wie im Modus "leicht"


def test_an_unknown_height_is_left_alone_too(full_env):
    r = full_env.client.get(f"/stream/{ZDF}.m3u8?t=box")                      # full_env.sources weiß nichts zu ZDF
    assert r.status_code == 200 and full_env.tx.started == [] and "/relay/" in r.text


def test_plex_gets_the_prebuffer_instead_for_those_channels(full_env):
    fav(full_env, ZDF)
    full_env.sources[ZDF] = {"height": 2160, "fps": 25.0}
    assert full_env.client.get("/auto/v1").status_code == 200
    assert full_env.ts.specs == [None]


def test_a_decoder_that_cannot_start_is_retried_and_does_not_kill_the_supervisor():
    t = [0.0]
    m, _, _ = make(lambda: t[0])
    logs, calls = [], []

    def spawn():
        calls.append(1)
        raise FileNotFoundError("ffmpeg")

    def sleep(x):
        t[0] += x
        if len(calls) >= 3:
            src.stop = True

    src = mx.Source(m, spawn, clock=lambda: t[0], sleep=sleep, log=logs.append)
    src.run()
    assert len(calls) == 3 and "cannot start" in logs[0]


def test_the_plex_log_starts_over_when_it_gets_big(tmp_path):
    p = tmp_path / "pipe-plex.log"
    p.write_bytes(b"x" * 50)
    pipe.open_log(p, limit=10).close()
    assert p.stat().st_size == 0 and (tmp_path / "pipe-plex.old.log").stat().st_size == 50
