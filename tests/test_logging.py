"""Protokolle: rollende Dateien, Stufen, Einstellungen über die API."""
import asyncio
import logging
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import logsetup as ls
from config import load_settings


@pytest.fixture
def logs(tmp_path):
    yield tmp_path / "logs"
    ls.shutdown()
    logging.getLogger().setLevel(logging.WARNING)


def cfg(level="info", max_mb=1, files=2):
    return {"level": level, "max_mb": max_mb, "files": files}


def flush():
    for h in logging.getLogger().handlers:
        h.flush()


def test_errors_land_in_both_files_and_info_only_in_the_main_one(logs):
    ls.configure(logs, cfg())
    logging.getLogger("x").info("nur info")
    logging.getLogger("x").error("kaputt")
    logging.getLogger("x").debug("zu fein")
    flush()
    main, err = (logs / "reat-tv.log").read_text("utf-8"), (logs / "errors.log").read_text("utf-8")
    assert "nur info" in main and "kaputt" in main and "zu fein" not in main
    assert "kaputt" in err and "nur info" not in err


def test_changing_the_level_applies_at_once(logs):
    ls.configure(logs, cfg())
    ls.configure(logs, cfg("debug"))
    logging.getLogger("x").debug("jetzt schon")
    ls.configure(logs, cfg("error"))
    logging.getLogger("x").info("nicht mehr")
    flush()
    text = (logs / "reat-tv.log").read_text("utf-8")
    assert "jetzt schon" in text and "nicht mehr" not in text
    assert len([h for h in logging.getLogger().handlers if h.get_name() == "reat-tv"]) == 2


def test_files_roll_and_old_ones_are_dropped(logs):
    ls.configure(logs, cfg())
    for h in logging.getLogger().handlers:
        if h.get_name() == "reat-tv":
            h.maxBytes = 200
    for i in range(100):
        logging.getLogger("x").warning("zeile %s %s", i, "x" * 40)
    flush()
    assert sorted(p.name for p in logs.glob("reat-tv.log*")) == ["reat-tv.log", "reat-tv.log.1", "reat-tv.log.2"]


def test_noisy_libraries_stay_quiet_even_in_debug(logs):
    ls.configure(logs, cfg("debug"))
    logging.getLogger("httpx").info("GET irgendwas")
    flush()
    assert not (logs / "reat-tv.log").exists() or "GET irgendwas" not in (logs / "reat-tv.log").read_text("utf-8")


def test_settings_are_clamped_and_bad_values_fall_back():
    assert ls.clean({"level": "laut", "max_mb": 9999, "files": "x"}) == {"level": "info", "max_mb": 100, "files": 3}
    assert ls.clean(None, {"level": "debug", "max_mb": 2, "files": 1}) == {"level": "debug", "max_mb": 2, "files": 1}


def test_access_keys_in_addresses_are_hidden():
    assert ls.mask("ffmpeg -i https://a.b/c.m3u8?token=geheim -f x") == "ffmpeg -i https://a.b/c.m3u8?... -f x"


def test_tail_gives_the_last_lines(tmp_path):
    p = tmp_path / "a.log"
    p.write_text("\n".join(str(i) for i in range(50)), "utf-8")
    assert ls.tail(p, 2) == "48\n49" and ls.tail(tmp_path / "fehlt.log") == ""


def run_app(app):
    scope = {"type": "http", "method": "GET", "path": "/x", "client": ("1.2.3.4", 1)}

    async def send(message):
        pass

    return asyncio.run(ls.RequestLog(app)(scope, None, send))


def test_a_crash_is_logged_with_its_traceback_and_still_raised(logs):
    ls.configure(logs, cfg())

    async def boom(scope, receive, send):
        raise RuntimeError("peng")

    with pytest.raises(RuntimeError):
        run_app(boom)
    flush()
    text = (logs / "errors.log").read_text("utf-8")
    assert "GET /x from 1.2.3.4" in text and "Traceback" in text and "peng" in text


def test_requests_show_up_only_in_debug(logs):
    async def fine(scope, receive, send):
        await send({"type": "http.response.start", "status": 200})

    ls.configure(logs, cfg())
    run_app(fine)
    ls.configure(logs, cfg("debug"))
    run_app(fine)
    flush()
    assert (logs / "reat-tv.log").read_text("utf-8").count("GET /x") == 1


def test_api_changes_and_shows_the_logs(env, logs, monkeypatch):
    r = env.client.get("/api/logging").json()
    assert r["level"] == "info" and r["files"] == 3 and r["this_pc"] is True
    assert env.client.post("/api/logging", json={"level": "laut"}).status_code == 400
    r = env.client.post("/api/logging", json={"level": "debug", "max_mb": 500, "files": 4}).json()
    assert (r["level"], r["max_mb"], r["files"]) == ("debug", 100, 4)
    assert "level debug" in env.client.get("/api/logging/tail", params={"file": "app"}).json()["text"]
    assert env.client.get("/api/logging/tail", params={"file": "../store"}).status_code == 404


def test_only_this_pc_may_read_or_change_the_logs(env, logs):
    far = TestClient(env.client.app, client=("203.0.113.9", 5000))
    assert far.get("/api/logging/tail").status_code == 403
    assert far.post("/api/logging", json={"level": "debug"}).status_code == 403


def test_gitignore_covers_logs():
    from pathlib import Path
    text = (Path(__file__).resolve().parent.parent / ".gitignore").read_text("utf-8").split()
    assert "data/" in text and "logs/" in text and "*.log" in text


def test_defaults_can_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("IPTV_LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("IPTV_LOG_MAX_MB", "7")
    s = load_settings()
    assert s.log_level == "debug" and s.log_max_mb == 7


def test_every_log_text_is_english():
    root = Path(__file__).resolve().parent.parent / "app"
    german = re.compile(r"[äöüÄÖÜß]|\b(und|oder|nicht|nach|von|für|mit|Sender|Quelle|Fehler|Bilder|Neustart|gestartet|beendet|fehlgeschlagen|läuft|keine?|Stufe)\b")
    call = re.compile(r"""(?:\blog(?:ger)?\.(?:debug|info|warning|error|exception|critical)|\.(?:critical|error)|self\.log|\blog|print)\(\s*f?["']([^"']*)""")
    bad = [(p.name, m[1]) for p in root.rglob("*.py") for m in call.finditer(p.read_text("utf-8")) if german.search(m[1])]
    assert not bad, bad


def test_server_messages_are_translated_for_the_logs():
    assert ls.english("Alle Tuner belegt") != "Alle Tuner belegt" and ls.english("Alle Tuner belegt").isascii()
    assert ls.english("TV-Box nicht erreichbar") == "TV box not reachable"
    assert "kaputt" in ls.english("Cast fehlgeschlagen: kaputt") and "fehlgeschlagen" not in ls.english("Cast fehlgeschlagen: kaputt")
    assert ls.english("something else") == "something else"


def test_plugin_entries_show_only_the_bracketed_name(tmp_path):
    import logging
    from app import logsetup
    logsetup.configure(tmp_path, logsetup.clean({}))
    try:
        logging.getLogger("plugin").info("[reattv-adult] hallo")
        for h in logging.getLogger().handlers:
            h.flush()
        line = (tmp_path / "reat-tv.log").read_text("utf-8").strip()
        assert line.endswith("INFO    [reattv-adult] hallo") and "plugin" not in line
    finally:
        logsetup.shutdown()


def test_tail_filtered_reads_across_rotated_files(tmp_path):
    (tmp_path / "reat-tv.log.1").write_text("2026 INFO [alpha] old\n2026 DEBUG http: noise\n", "utf-8")
    (tmp_path / "reat-tv.log").write_text("2026 DEBUG http: a\n2026 INFO [alpha] new\n2026 DEBUG http: b\n", "utf-8")
    assert ls.tail_filtered(tmp_path / "reat-tv.log", ("[alpha]",), 5) == "2026 INFO [alpha] old\n2026 INFO [alpha] new"
    assert ls.tail_filtered(tmp_path / "reat-tv.log", ("[alpha]",), 1) == "2026 INFO [alpha] new"


def test_api_lists_installed_plugins_and_filters_tail(env, logs):
    pdir = env.settings.data_dir / "plugins"
    env.epg.plugin_dir = pdir
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "my-plug.py").write_text('NAME = "My Plug"\ndef fetch(ctx):\n    return []\n', "utf-8")
    (pdir / "other.json").write_text('{"name": "Other", "url": "https://example.com/x.xml"}', "utf-8")

    r = env.client.get("/api/logging").json()
    assert r["plugins"] == [
        {"id": "my-plug", "name": "My Plug", "kind": "python"},
        {"id": "other", "name": "Other", "kind": "json"},
    ]

    ls.configure(logs, cfg("debug"))
    logging.getLogger("plugin").info("[my-plug] fetched 3")
    logging.getLogger("reat-tv").info("Link plugin my-plug failed for X: RuntimeError")
    for i in range(10):
        logging.getLogger("http").debug("GET /api/poll %s", i)
    flush()

    text = env.client.get("/api/logging/tail", params={"file": "app", "lines": 5, "plugin": "my-plug"}).json()["text"]
    assert "[my-plug] fetched 3" in text and "Link plugin my-plug failed" in text and "GET /api/poll" not in text
