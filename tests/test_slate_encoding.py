"""Das Logo-Stück wird als Halbbilder kodiert, sonst bricht Chrome beim Wechsel auf einen Halbbild-Sender ab."""
from types import SimpleNamespace

from app import slate


def test_logo_clip_is_encoded_interlaced(tmp_path, monkeypatch):
    monkeypatch.setattr(slate, "render_png", lambda path: path.write_bytes(b"png") or True)
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        (tmp_path / f"slate-v{slate.VERSION}.ts").write_bytes(b"x" * 2000)
        return SimpleNamespace(returncode=0)

    out = slate.ensure("ffmpeg", tmp_path, run=fake_run)
    cmd = seen["cmd"]
    assert out is not None
    assert "+ildct+ilme" in cmd[cmd.index("-flags") + 1]
    assert cmd[cmd.index("-profile:v") + 1] == "main"
