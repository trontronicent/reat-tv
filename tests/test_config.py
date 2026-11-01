from config import Settings, load_settings


def test_defaults():
    s = Settings()
    assert s.port == 8200
    assert s.playlist_url == "https://iptv-org.github.io/iptv/index.m3u"
    assert s.cast_host == "" and s.cast_name == ""
    assert s.idle_seconds == 30


def test_env_overrides(monkeypatch, tmp_path):
    monkeypatch.setenv("IPTV_PORT", "9001")
    monkeypatch.setenv("IPTV_CAST_HOST", "")
    monkeypatch.setenv("IPTV_DATA_DIR", str(tmp_path))
    s = load_settings()
    assert s.port == 9001
    assert s.cast_host == ""
    assert s.data_dir == tmp_path
