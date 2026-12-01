import io
import threading

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import screenhelper
from app.routes import screen


def test_stream_is_503_when_helper_not_running(monkeypatch):
    monkeypatch.setattr(screen, "HELPER", "http://127.0.0.1:9")      # nothing listens there
    app = FastAPI()
    app.include_router(screen.build(None))
    with TestClient(app) as client:
        r = client.get("/screen.ts")
        assert r.status_code == 503 and "nicht freigegeben" in r.json()["detail"]
        assert client.get("/api/screen/status").json() == {"available": False}


def test_audio_pump_fills_silence_at_wall_clock_rate(monkeypatch):
    # Windows sends no loopback data while nothing plays: the pump must keep feeding ffmpeg anyway
    monkeypatch.setattr(screenhelper, "CHUNK_S", 0.01)
    audio = screenhelper.Audio.__new__(screenhelper.Audio)
    audio.channels, audio._rate = 2, 48000
    audio._buf, audio._lock = bytearray(b"\x01\x00" * 4), threading.Lock()   # 2 frames captured
    out, stop = io.BytesIO(), threading.Event()
    threading.Timer(0.1, stop.set).start()
    audio.pump(out, stop)
    data = out.getvalue()
    chunk = 480 * 2 * 2
    assert len(data) >= 5 * chunk and len(data) % chunk == 0
    assert data[:8] == b"\x01\x00" * 4 and set(data[8:chunk]) == {0}


def test_ffmpeg_reads_audio_from_stdin_and_caps_at_1080p60():
    args = screenhelper.ffmpeg_args("ffmpeg", 8)
    assert args[args.index("-ac") + 1] == "8" and "pipe:0" in args
    assert any("scale=1920:1080" in a for a in args) and "libx264" in args      # leaves the GPU to games
    assert args[-1] == "pipe:1" and args[args.index("-f", args.index("pipe:0")) + 1] == "lavfi"


def _fake_helper(monkeypatch, script):
    import sys
    from http.server import ThreadingHTTPServer

    class FakeAudio:
        name, channels, rate = "fake", 2, screenhelper.RATE

        def pump(self, out, stop):
            stop.wait()

        def close(self):
            pass

    monkeypatch.setattr(screenhelper, "Audio", FakeAudio)
    monkeypatch.setattr(screenhelper, "keep_display_on", lambda on: None)
    monkeypatch.setattr(screenhelper, "ffmpeg_args", lambda ff, ch: [sys.executable, "-c", script])
    monkeypatch.setattr(screenhelper.Handler, "current", None)
    monkeypatch.setattr(screenhelper.Handler, "busy", threading.Lock())
    srv = ThreadingHTTPServer(("127.0.0.1", 0), screenhelper.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


STALLING = "import sys,time; sys.stdout.buffer.write(b'x'*188); sys.stdout.flush(); time.sleep(60)"


def test_stalled_stream_is_ended_by_the_watchdog(monkeypatch):
    import http.client, time
    monkeypatch.setattr(screenhelper, "STALL_S", 2)
    srv = _fake_helper(monkeypatch, STALLING)
    try:
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=20)
        c.request("GET", "/screen.ts")
        r = c.getresponse()
        t0 = time.monotonic()
        body = r.read()                       # returns once the watchdog closes the stream
        assert len(body) == 188 and time.monotonic() - t0 < 10
        for _ in range(50):
            if not screenhelper.Handler.busy.locked():
                break
            time.sleep(0.2)
        assert not screenhelper.Handler.busy.locked()
    finally:
        srv.shutdown()


def test_new_viewer_takes_over_a_stale_stream(monkeypatch):
    import http.client
    monkeypatch.setattr(screenhelper, "STALL_S", 600)
    monkeypatch.setattr(screenhelper, "TAKEOVER_S", 0)
    srv = _fake_helper(monkeypatch, STALLING)
    try:
        port = srv.server_address[1]
        a = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        a.request("GET", "/screen.ts")
        assert a.getresponse().status == 200
        b = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        b.request("GET", "/screen.ts")
        assert b.getresponse().status == 200   # not 409: the stale one was replaced
    finally:
        srv.shutdown()


def test_active_stream_still_gets_409(monkeypatch):
    import http.client
    monkeypatch.setattr(screenhelper, "STALL_S", 600)
    srv = _fake_helper(monkeypatch, STALLING)
    try:
        port = srv.server_address[1]
        a = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        a.request("GET", "/screen.ts")
        assert a.getresponse().status == 200
        b = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        b.request("GET", "/screen.ts")
        assert b.getresponse().status == 409
    finally:
        srv.shutdown()
