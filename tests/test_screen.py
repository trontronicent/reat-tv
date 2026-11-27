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
