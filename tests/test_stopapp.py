"""Beenden über /api/stop: tötet den ganzen Prozessbaum anhand der PID, nicht per Signal."""
from tests.conftest import ui_js

from app import stopapp


class FakeProc:
    def __init__(self, pid, kids=(), kill_fails=False):
        self.pid, self._kids, self.kill_fails, self.killed = pid, list(kids), kill_fails, False

    def children(self, recursive=False):
        return list(self._kids)

    def kill(self):
        if self.kill_fails:
            raise FakePsutil.Error("weg")
        self.killed = True


class FakePsutil:
    class Error(Exception):
        pass

    CONN_LISTEN = "LISTEN"

    def __init__(self, listeners, by_pid):
        self._listeners, self._by_pid, self.waited = listeners, by_pid, []

    def net_connections(self, kind="tcp"):
        return self._listeners

    def Process(self, pid):
        if pid not in self._by_pid:
            raise self.Error("kein solcher Prozess")
        return self._by_pid[pid]

    def wait_procs(self, procs, timeout=None):
        self.waited.append(list(procs))


class Conn:
    def __init__(self, status, port, pid):
        self.status, self.pid = status, pid
        self.laddr = type("A", (), {"port": port})()


def stop_and_wait(*ports, sleep=lambda s: None, **kw):
    t = stopapp.stop_now(*ports, delay=0, sleep=sleep, **kw)
    t.join(timeout=1)


def test_kills_the_listener_and_its_children_on_both_ports():
    gw, app_proc, child = FakeProc(100), FakeProc(200), FakeProc(201)
    app_proc._kids = [child]
    ps = FakePsutil([Conn("LISTEN", 8200, 100), Conn("LISTEN", 8201, 200), Conn("CLOSE_WAIT", 9999, 999)],
                    {100: gw, 200: app_proc})
    stop_and_wait(8200, 8201, psutil_mod=ps)
    assert gw.killed and app_proc.killed and child.killed


def test_ignores_a_port_nobody_listens_on():
    ps = FakePsutil([], {})
    stop_and_wait(8200, 8201, psutil_mod=ps)   # kein Crash, nichts zu tun


def test_a_process_that_is_already_gone_is_not_an_error():
    ps = FakePsutil([Conn("LISTEN", 8200, 100)], {})     # Process(100) wirft - schon weg
    stop_and_wait(8200, psutil_mod=ps)


def test_one_child_refusing_to_die_does_not_stop_the_others():
    stubborn = FakeProc(301, kill_fails=True)
    app_proc = FakeProc(200, kids=[stubborn])
    ps = FakePsutil([Conn("LISTEN", 8201, 200)], {200: app_proc})
    stop_and_wait(8201, psutil_mod=ps)
    assert app_proc.killed and not stubborn.killed


def test_the_pids_to_kill_are_decided_before_the_delay():
    gw = FakeProc(100)
    ps = FakePsutil([Conn("LISTEN", 8200, 100)], {100: gw})
    seen = []
    stop_and_wait(8200, sleep=lambda s: seen.append(gw.killed), psutil_mod=ps)
    assert seen == [False]      # beim Schlafen noch am Leben: die PID-Liste stand schon fest, getötet wird erst danach
    assert gw.killed


# ---- API

def test_api_stop_kills_both_ports(env, monkeypatch):
    calls = []
    monkeypatch.setattr("app.routes.preferences.stopapp.stop_now", lambda *a, **kw: calls.append(a))
    r = env.client.post("/api/stop")
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert calls == [(env.settings.port, env.settings.app_port)]


def test_only_this_pc_may_stop_it(env, monkeypatch):
    monkeypatch.setattr("app.routes.preferences.stopapp.stop_now", lambda *a, **kw: None)
    r = env.client.post("/api/stop", headers={"host": "x"})
    assert r.status_code == 200          # TestClient gilt als lokal


def test_settings_page_has_the_stop_button(env):
    html = env.client.get("/").text
    assert 'id="stopAppCard"' in html and 'id="stopAppBtn"' in html
    assert "/api/stop" in ui_js(env)
