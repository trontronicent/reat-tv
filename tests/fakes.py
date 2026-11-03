import asyncio
import threading

from app.cast import CastError, channel_from_content_id


class FakeCaster:
    host = "192.168.137.140"
    name = "Xiaomi TV-Box"
    configured = True

    def __init__(self):
        self.calls = []
        self.fail = None
        self.channel_id = None

    def resolve_host(self):
        return self.host

    def configure(self, host, name):
        self.host, self.name = host, name

    def list_devices(self, timeout=5.0):
        if self.fail:
            raise CastError(self.fail)
        return [{"name": "Xiaomi TV-Box", "host": "192.168.137.140", "model": "MiTV"}]

    def play(self, url, title, content_type):
        if self.fail:
            raise CastError(self.fail)
        self.calls.append((url, title, content_type))
        self.channel_id = channel_from_content_id(url)

    def stop(self):
        self.calls.append("stop")
        self.channel_id = None

    def set_volume(self, level):
        self.calls.append(("vol", level))

    def status(self):
        return {"online": True, "name": "Xiaomi TV-Box", "state": "PLAYING" if self.channel_id else "IDLE",
                "title": "ZDF", "volume": 0.5, "channel_id": self.channel_id}

    def close(self):
        pass


class FakeTranscoder:
    def jobs(self):
        return [{"key": k, "encoder": "nvenc", "age": 5} for k in self.running()]

    def __init__(self):
        self.started = []
        self.specs = []
        self.ai_running = 0
        self.keys = []
        self.stopped = []
        self.alive = True
        self.playlist = "#EXTM3U\n#EXTINF:2,\nseg00000.ts\n"

    def ensure(self, channel, encoder, spec=None, profile=""):
        self.started.append((channel.id, encoder))
        self.specs.append((profile, spec))

    def read_playlist(self, cid):
        return self.playlist

    def is_alive(self, cid):
        return self.alive

    def log_tail(self, cid):
        return "boom"

    def file_path(self, cid, name):
        return None

    def touch(self, cid):
        pass

    def ai_count(self):
        return self.ai_running

    def running(self):
        return list(self.keys)

    def stop_channel(self, cid):
        self.stopped.append(cid)

    def reap(self):
        pass

    def stop_all(self):
        pass


class FakeTs:
    """Ersatz für den ffmpeg-TS-Stream: liefert feste Blöcke; `empty` = Quelle liefert nichts.
    Mit `release` (threading.Event) bleibt der Strom nach dem ersten Block offen, bis es gesetzt wird;
    `opened` meldet dann, dass der Abnehmer streamt."""

    def __init__(self):
        self.calls = []
        self.specs = []
        self.closed = []
        self.empty = False
        self.release = None
        self.opened = threading.Event()
        self.chunks = [bytes([0x47]) + bytes(187)] * 3  # drei gueltige MPEG-TS-Pakete

    def __call__(self, channel, spec=None):
        self.calls.append(channel.id)
        self.specs.append(spec)

        async def gen():
            try:
                if self.empty:
                    return
                for i, c in enumerate(self.chunks):
                    yield c
                    if i == 0 and self.release is not None:
                        self.opened.set()
                        await asyncio.to_thread(self.release.wait, 10)
            finally:
                self.closed.append(channel.id)
        return gen()
