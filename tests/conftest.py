from types import SimpleNamespace

import io

import httpx
import pytest
from PIL import Image
from fastapi.testclient import TestClient

from app.epg import EpgService
from app.epgdb import EpgDb
from app.main import create_app
from app.playlist import Playlist, channel_id
from app.store import Store
from config import Settings
from tests.fakes import FakeCaster, FakeTranscoder, FakeTs

SAMPLE = '''#EXTM3U
#EXTINF:-1 tvg-id="ZDF.de@SD" tvg-logo="http://l/zdf.png" group-title="General",ZDF
http://up.example/zdf/index.m3u8
#EXTINF:-1 tvg-id="CNN.us@HD" group-title="News",CNN
http://up.example/cnn/index.m3u8
#EXTINF:-1 tvg-id="X.fr@SD" http-user-agent="UA/9" group-title="News",France X
http://up.example/fr/index.m3u8
'''
ZDF = channel_id("http://up.example/zdf/index.m3u8")
FR = channel_id("http://up.example/fr/index.m3u8")
def make_png(size=(300, 150), color=(40, 160, 60, 255)) -> bytes:
    out = io.BytesIO()
    Image.new("RGBA", size, color).save(out, "PNG")
    return out.getvalue()


class Sources(dict):
    """Was die (gefälschte) Quelle an Auflösung hat; `asked` zeichnet auf, nach welchen Sendern gefragt wurde."""
    def __init__(self):
        super().__init__()
        self.asked = []

    def get(self, key, default=None):
        self.asked.append(key)
        return super().get(key, default)


ENCODERS = [{"id": "nvenc", "label": "NVIDIA NVENC"}, {"id": "cpu", "label": "CPU (x264)"}]
NOW = 1_800_000_000


def build_env(tmp_path, slate="off", **app_kwargs):
    seen = []

    def upstream(req):
        seen.append(req)
        if req.url.path.startswith("/forbidden"):  # Logo-Server, der Programme aussperrt (wie Wikimedia ohne Kontaktangabe)
            return httpx.Response(403, content=b"robot policy")
        if req.url.path.endswith(".png"):  # Senderlogo: ein 300 x 150 großes grünes Bild
            return httpx.Response(200, headers={"content-type": "image/png"}, content=make_png())
        if "/keyed/" in req.url.path:  # verschlüsselte Quelle: lässt sich nicht mit Übergangsbild vermitteln
            return httpx.Response(200, headers={"content-type": "application/vnd.apple.mpegurl"},
                                  content=b'#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="k"\n#EXTINF:4,\nseg1.ts\n')
        if req.url.path.endswith("index.m3u8"):  # valid HLS so real hls.js (in UI tests) accepts it; app/proxy.py passes upstream bytes through as-is, so a malformed real upstream is a separate, pre-existing concern not covered by this fixture
            return httpx.Response(200, headers={"content-type": "application/vnd.apple.mpegurl"},
                                  content=b"#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\nseg1.ts\n")
        return httpx.Response(200, headers={"content-type": "video/mp2t"}, content=b"TSDATA")

    settings = Settings(data_dir=tmp_path, cast_host="192.168.137.140", port=8200)
    lists = {"text": SAMPLE}  # Test kann die Playlist austauschen: env.lists["text"] = ...; POST /api/playlist
    playlist = Playlist("http://pl/", tmp_path / "playlist.m3u", fetch=lambda u: lists["text"])
    playlist.refresh(force=True)
    client = httpx.AsyncClient(transport=httpx.MockTransport(upstream), follow_redirects=True)
    store = Store(tmp_path / "store.json")
    tx, caster, ts = FakeTranscoder(), FakeCaster(), FakeTs()
    epg = EpgService(EpgDb(tmp_path / "epg.sqlite"), tmp_path / "epgwork",
                     download=lambda url, dest: (_ for _ in ()).throw(RuntimeError("kein Netz im Test")),
                     clock=lambda: NOW)
    sources = Sources()  # Sender-Id -> {"height": ..., "width": ..., "fps": ..., "vindex": ...}: was die Quelle "hat"
    app = create_app(settings, client=client, playlist=playlist, store=store, transcoder=tx, caster=caster,
                     encoders=ENCODERS, epg=epg, ts_stream=ts, source_probe=lambda ch: sources.get(ch.id, {}), slate_bytes=b"SLATE",
                     episode_lookup=False, **app_kwargs)    # no internet in tests
    test_client = TestClient(app)
    test_client.post("/api/slate", json={"mode": slate})    # die meisten Tests wollen die Streams unverändert (ohne Übergangsbild)
    return SimpleNamespace(client=test_client, app=app, seen=seen, tx=tx, caster=caster, settings=settings, epg=epg,
                           lists=lists, ts=ts, sources=sources, store=store)


@pytest.fixture
def env(tmp_path):
    return build_env(tmp_path)


@pytest.fixture
def env_slate(tmp_path):
    """Wie env, aber mit Übergangsbild (Modus "leicht")."""
    return build_env(tmp_path, slate="light")


@pytest.fixture
def env_ai(tmp_path):
    """Wie env, aber das Modell für "Hochwertig" gilt als vorhanden (es läuft nichts echtes)."""
    return build_env(tmp_path, sr_ready=True)


def ui_text(env) -> str:
    """Alles, was die Oberfläche an Text ausliefert: Seite, Skript und beide Wörterbücher."""
    paths = ["/", "/static/app.js", "/static/settings.js", "/static/boot.js", "/static/i18n.js", "/static/i18n.de.js", "/static/i18n.en.js"]
    return "\n".join(env.client.get(p).text for p in paths)


def ui_js(env) -> str:
    """Die Skripte der Oberfläche zusammen."""
    return "\n".join(env.client.get(f"/static/{name}.js").text for name in ("app", "settings", "boot"))
