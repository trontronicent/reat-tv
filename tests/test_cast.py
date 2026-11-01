from types import SimpleNamespace

import pytest

from app.cast import CastController, CastError


class FakeMC:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = []
        self.events = []
        self.status = SimpleNamespace(player_state="PLAYING", title="ZDF",
                                      content_id="http://192.168.137.1:8200/stream/81694ead1774.m3u8")

    def launch(self, callback_function=None):
        self.events.append("launch")

    def play_media(self, url, ctype, **kw):
        if self.fail:
            raise RuntimeError("socket closed")
        self.events.append("play")
        self.calls.append((url, ctype, kw))

    def block_until_active(self, timeout=None):
        pass


class FakeRC:
    def __init__(self):
        self.volumes = []

    def set_volume(self, v):
        self.volumes.append(v)


class FakeCC:
    def __init__(self, fail=False):
        self.media_controller = FakeMC(fail)
        self.rc = FakeRC()
        self.socket_client = SimpleNamespace(is_connected=True, receiver_controller=self.rc)
        self.status = SimpleNamespace(volume_level=0.5)
        self.quit = False
        self.disconnected = False

    def wait(self, timeout=None):
        pass

    def quit_app(self):
        self.quit = True

    def disconnect(self, timeout=None):
        self.disconnected = True


def make(ccs, probe=True, discover=None):
    made = []

    def factory(host, name):
        cc = ccs[len(made)]
        made.append((host, name))
        return cc

    return CastController("192.168.137.140", "Xiaomi TV-Box", factory=factory,
                          prober=lambda host: probe, discover=discover or (lambda name: None)), made


def test_play_sends_media():
    cc = FakeCC()
    ctrl, made = make([cc])
    ctrl.play("http://pc/stream/a.m3u8", "ZDF", "application/x-mpegURL")
    assert made == [("192.168.137.140", "Xiaomi TV-Box")]
    url, ctype, kw = cc.media_controller.calls[0]
    assert (url, ctype) == ("http://pc/stream/a.m3u8", "application/x-mpegURL")
    assert kw["title"] == "ZDF" and kw["stream_type"] == "LIVE"


def test_play_launches_default_receiver_before_loading():
    # Läuft auf der Box eine andere App (z. B. Plex), lehnt diese den LOAD sofort ab.
    cc = FakeCC()
    ctrl, _ = make([cc])
    ctrl.play("u", "t", "application/x-mpegURL")
    assert cc.media_controller.events == ["launch", "play"]


def test_play_retries_once_with_fresh_connection():
    bad, good = FakeCC(fail=True), FakeCC()
    ctrl, made = make([bad, good])
    ctrl.play("u", "t", "application/x-mpegURL")
    assert bad.disconnected is True
    assert good.media_controller.calls


def test_play_raises_casterror_after_second_failure():
    ctrl, _ = make([FakeCC(fail=True), FakeCC(fail=True)])
    with pytest.raises(CastError):
        ctrl.play("u", "t", "x")


def test_offline_box_raises_and_status_offline():
    ctrl, _ = make([], probe=False)
    with pytest.raises(CastError):
        ctrl.play("u", "t", "x")
    assert ctrl.status() == {"online": False, "name": "Xiaomi TV-Box", "state": None,
                             "title": None, "volume": None, "channel_id": None, "configured": True}


def test_without_a_box_nothing_is_tried_and_the_error_says_what_to_do():
    ctrl = CastController("", "", prober=lambda h: pytest.fail("kein Host: nichts probieren"),
                          discover=lambda n: pytest.fail("kein Name: nichts suchen"))
    with pytest.raises(CastError, match="eingerichtet"):
        ctrl.play("u", "t", "x")
    assert ctrl.status()["configured"] is False


def test_configure_switches_the_box_and_drops_the_old_connection():
    cc = FakeCC()
    ctrl = CastController("192.168.137.140", "A", factory=lambda h, n: cc, prober=lambda h: True)
    ctrl.play("u", "t", "x")
    ctrl.configure("10.0.0.5", "B")
    assert (ctrl.host, ctrl.name, ctrl.configured) == ("10.0.0.5", "B", True)
    assert cc.disconnected
    ctrl.configure("", "")
    assert not ctrl.configured


def test_list_devices_is_sorted_and_failures_become_casterror():
    ctrl = CastController("", "", lister=lambda t: [{"name": "b", "host": "2", "model": ""}, {"name": "A", "host": "1", "model": ""}])
    assert [d["name"] for d in ctrl.list_devices()] == ["A", "b"]
    def boom(t):
        raise OSError("kein mDNS")
    with pytest.raises(CastError, match="Suche"):
        CastController("", "", lister=boom).list_devices()


def test_discovery_fallback_updates_host():
    cc = FakeCC()
    made = []
    ctrl = CastController("192.168.137.140", "Xiaomi TV-Box",
                          factory=lambda h, n: made.append(h) or cc,
                          prober=lambda host: host == "192.168.137.77",
                          discover=lambda name: "192.168.137.77")
    ctrl.play("u", "t", "x")
    assert ctrl.host == "192.168.137.77"
    assert made == ["192.168.137.77"]


def test_status_when_connected():
    cc = FakeCC()
    ctrl, _ = make([cc])
    ctrl.play("u", "t", "x")
    assert ctrl.status() == {"online": True, "name": "Xiaomi TV-Box", "state": "PLAYING",
                             "title": "ZDF", "volume": 0.5, "channel_id": "81694ead1774"}


def test_status_waits_for_media_status_after_fresh_connect():
    # frisch verbunden ist der Media-Status leer: die erste Antwort darf nicht "nichts läuft" sagen
    cc = FakeCC()
    mc = cc.media_controller
    mc.status.player_state = None
    mc.update_status = lambda: setattr(mc.status, "player_state", "PLAYING")
    ctrl, _ = make([cc])
    st = ctrl.status()
    assert st["state"] == "PLAYING" and st["channel_id"] == "81694ead1774"


def test_status_does_not_hang_when_box_reports_no_media(monkeypatch):
    monkeypatch.setattr("app.cast.MEDIA_STATUS_WAIT", 0.2)
    cc = FakeCC()
    mc = cc.media_controller
    mc.status.player_state = None
    mc.update_status = lambda: None
    ctrl, _ = make([cc])
    assert ctrl.status()["channel_id"] is None


@pytest.mark.parametrize("state", ["PLAYING", "BUFFERING", "PAUSED", "LOADING"])
def test_status_reports_channel_while_active(state):
    cc = FakeCC()
    ctrl, _ = make([cc])
    ctrl.play("u", "t", "x")
    cc.media_controller.status.player_state = state
    assert ctrl.status()["channel_id"] == "81694ead1774"


@pytest.mark.parametrize("state", ["IDLE", "UNKNOWN", None])
def test_status_has_no_channel_when_box_is_not_playing(state):
    cc = FakeCC()
    ctrl, _ = make([cc])
    ctrl.play("u", "t", "x")
    cc.media_controller.status.player_state = state
    assert ctrl.status()["channel_id"] is None


def test_status_ignores_foreign_streams():
    # läuft etwas anderes auf der Box (Plex, YouTube, fremde URL), gehört es keinem unserer Sender
    cc = FakeCC()
    ctrl, _ = make([cc])
    ctrl.play("u", "t", "x")
    for foreign in ("https://plex.example/video/1234", None, "http://pc/stream/zzz.m3u8"):
        cc.media_controller.status.content_id = foreign
        assert ctrl.status()["channel_id"] is None


def test_stop_quits_app_and_volume_clamps():
    cc = FakeCC()
    ctrl, _ = make([cc])
    ctrl.stop()
    assert cc.quit is True
    ctrl.set_volume(1.7)
    ctrl.set_volume(-1)
    assert cc.rc.volumes == [1.0, 0.0]


def test_close_disconnects():
    cc = FakeCC()
    ctrl, _ = make([cc])
    ctrl.play("u", "t", "x")
    ctrl.close()
    assert cc.disconnected is True


def test_a_failing_search_for_the_box_is_a_casterror():
    def boom(name):
        raise OSError("kein mDNS")
    with pytest.raises(CastError, match="Suche"):
        CastController("", "Box", prober=lambda h: False, discover=boom).resolve_host()
