"""Windows-Autostart über die Aufgabenplanung (ohne echte Aufgabe: PowerShell wird nachgestellt)."""
import json
import subprocess
from pathlib import Path
from tests.conftest import ui_js

import pytest

from app import autostart as a


class FakePs:
    """Spielt eine Aufgabenplanung nach und merkt sich, was ausgeführt wurde."""

    def __init__(self, exists=False, enabled=False, fail=None):
        self.exists, self.enabled, self.fail, self.scripts = exists, enabled, fail, []

    def __call__(self, cmd, **kw):
        script = cmd[-1]
        self.scripts.append(script)
        if self.fail:
            return subprocess.CompletedProcess(cmd, 1, b"", self.fail.encode())
        if "Get-ScheduledTask" in script:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"exists": self.exists, "enabled": self.enabled}).encode(), b"")
        if "Register-ScheduledTask" in script:
            self.exists = self.enabled = True
        elif "Enable-ScheduledTask" in script:
            self.enabled = True
        elif "Disable-ScheduledTask" in script:
            self.enabled = False
        return subprocess.CompletedProcess(cmd, 0, b"", b"")


@pytest.fixture(autouse=True)
def on_windows(monkeypatch):
    monkeypatch.setattr(a, "supported", lambda: True)


def test_first_activation_creates_the_task_once():
    ps = FakePs()
    assert a.status(run=ps) == {"supported": True, "exists": False, "enabled": False}
    st = a.set_enabled(True, run=ps)
    assert st == {"supported": True, "exists": True, "enabled": True}
    assert sum("Register-ScheduledTask" in s for s in ps.scripts) == 1


def test_later_activation_only_enables_the_existing_task():
    ps = FakePs(exists=True, enabled=False)
    assert a.set_enabled(True, run=ps)["enabled"] is True
    assert not any("Register-ScheduledTask" in s for s in ps.scripts)
    assert any("Enable-ScheduledTask" in s for s in ps.scripts)


def test_deactivation_switches_off_and_never_creates():
    ps = FakePs(exists=True, enabled=True)
    assert a.set_enabled(False, run=ps)["enabled"] is False
    assert not any("Register-ScheduledTask" in s for s in ps.scripts)
    ps = FakePs()                                   # gibt es nicht: nichts zu deaktivieren, nichts anlegen
    assert a.set_enabled(False, run=ps) == {"supported": True, "exists": False, "enabled": False}
    assert not any("Register-ScheduledTask" in s or "Disable-ScheduledTask" in s for s in ps.scripts)


def test_the_task_starts_start_ps1_hidden_at_logon_without_admin_rights():
    script = a.create_script("ReatTV", Path(r"J:\stream-googlecast"))
    assert r'-File "J:\stream-googlecast\start.ps1"' in script and "-WindowStyle Hidden" in script
    assert "-AtLogOn" in script and "-RunLevel Limited" in script and "PT20S" in script
    assert "-ExecutionTimeLimit ([TimeSpan]::Zero)" in script                 # darf unbegrenzt laufen


def test_quotes_in_names_are_escaped():
    assert a._q("a'b") == "'a''b'"


def test_failure_becomes_an_error():
    with pytest.raises(a.AutostartError, match="Zugriff"):
        a.set_enabled(True, run=FakePs(fail="Zugriff verweigert\nzweite Zeile"))


def test_not_windows_is_reported_not_crashed(monkeypatch):
    monkeypatch.setattr(a, "supported", lambda: False)
    assert a.status() == {"supported": False, "exists": False, "enabled": False}
    with pytest.raises(a.AutostartError):
        a.set_enabled(True)


# ---- API

class FakeAutostart:
    AutostartError = a.AutostartError

    def __init__(self):
        self.state = {"supported": True, "exists": False, "enabled": False}
        self.error = None

    def status(self):
        if self.error:
            raise a.AutostartError(self.error)
        return self.state

    def set_enabled(self, enabled):
        if self.error:
            raise a.AutostartError(self.error)
        self.state = {"supported": True, "exists": True, "enabled": enabled}
        return self.state


@pytest.fixture
def auto_env(tmp_path):
    from tests.conftest import build_env
    fake = FakeAutostart()
    env = build_env(tmp_path, autostart=fake)
    env.fake = fake
    return env


def test_api_reports_and_switches(auto_env):
    assert auto_env.client.get("/api/autostart").json() == {"supported": True, "exists": False, "enabled": False}
    r = auto_env.client.post("/api/autostart", json={"enabled": True})
    assert r.status_code == 200 and r.json()["enabled"] is True
    assert auto_env.client.post("/api/autostart", json={"enabled": False}).json()["enabled"] is False


def test_api_turns_errors_into_a_message(auto_env):
    auto_env.fake.error = "kaputt"
    assert auto_env.client.get("/api/autostart").status_code == 502
    r = auto_env.client.post("/api/autostart", json={"enabled": True})
    assert r.status_code == 502 and "kaputt" in r.json()["detail"]


def test_only_this_pc_may_change_it(auto_env):
    r = auto_env.client.post("/api/autostart", json={"enabled": True}, headers={"host": "x"})
    assert r.status_code == 200                       # TestClient gilt als lokal
    from app import core as main
    assert "192.168.1.5" not in main.LOCAL_HOSTS and "127.0.0.1" in main.LOCAL_HOSTS


def test_settings_page_has_the_autostart_button(env):
    html = env.client.get("/").text
    assert 'id="autostartCard"' in html and 'id="autoBtn"' in html
    assert "/api/autostart" in ui_js(env)


def test_the_page_loads_the_autostart_state_at_startup(env):
    lines = ui_js(env).splitlines()
    assert "loadAutostart();" in lines and "loadNetworks();" in lines
