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
        if callback_function:
            callback_function(True, None)

    def play_media(self, url, ctype, **kw):
        if self.fail:
            raise RuntimeError("socket closed")
        self.events.append("play")
        self.calls.append((url, ctype, kw))

    def block_until_active(self, timeout=None):
        self.events.append("block")


class FakeRC:
    def __init__(self):
        self.volumes = []

    def set_volume(self, v):
        self.volumes.append(v)


class FakeCC:
    def __init__(self, fail=False):
        self.media_controller = FakeMC(fail)
        self.rc = FakeRC()
        self.socket_client = SimpleNamespace(is_connected=True, receiver_controller=self.rc,
                                             app_namespaces=["urn:x-cast:com.google.cast.media"])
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
    assert cc.media_controller.events[:2] == ["launch", "play"]


def test_play_waits_for_launch_callback_not_for_media_session():
    # block_until_active before the LOAD waits for a media session that cannot exist yet: always the full timeout.
    import time as _t

    class SlowSessionMC(FakeMC):
        def block_until_active(self, timeout=None):
            if "play" not in self.events:
                _t.sleep(timeout or 0)
            super().block_until_active(timeout)

    cc = FakeCC()
    cc.media_controller = SlowSessionMC()
    ctrl, _ = make([cc])
    t0 = _t.monotonic()
    ctrl.play("u", "t", "application/x-mpegURL")
    assert _t.monotonic() - t0 < 1.0
    assert cc.media_controller.events[:2] == ["launch", "play"]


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
    assert ctrl.status() == {"online": True, "name": "Xiaomi TV-Box", "host": "192.168.137.140",
                             "state": "PLAYING", "title": "ZDF", "volume": 0.5, "channel_id": "81694ead1774"}


def test_status_waits_for_media_status_after_fresh_connect():
    # frisch verbunden ist der Media-Status leer: die erste Antwort darf nicht "nichts läuft" sagen
    cc = FakeCC()
    mc = cc.media_controller
    mc.status.player_state = None
    mc.update_status = lambda: setattr(mc.status, "player_state", "PLAYING")
    ctrl, _ = make([cc])
    st = ctrl.status()
    assert st["state"] == "PLAYING" and st["channel_id"] == "81694ead1774"



def test_status_does_not_launch_receiver_over_another_app():
    # the Reat TV Android app (or Plex, YouTube) has no media namespace: asking for the media status would make
    # pychromecast launch the Default Media Receiver over it on every fresh connection, e.g. after a server restart
    cc = FakeCC()
    cc.socket_client.app_namespaces = ["urn:x-cast:com.example.other"]
    mc = cc.media_controller
    mc.status.player_state = None
    asked = []
    mc.update_status = lambda: asked.append(1)
    ctrl, _ = make([cc])
    st = ctrl.status()
    assert asked == [] and st["online"] is True and st["channel_id"] is None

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


def test_device_info_collects_mdns_and_eureka_details():
    from app.cast import _device_info

    c = SimpleNamespace(
        cast_info=SimpleNamespace(
            friendly_name="Xiaomi TV-Box",
            host="192.168.137.142",
            port=8009,
            model_name="MiTV-AFMU0",
            manufacturer="Xiaomi",
            cast_type="cast",
            uuid="625466a6-9520-118a-1f87-650d3e4fb2a2",
            services=[SimpleNamespace(name="MiTV._googlecast._tcp.local.")],
        )
    )
    info = _device_info(c, eureka_prober=lambda h: {"firmware": "3.72.446070", "connection": "wifi", "uptime": 120})
    assert info["name"] == "Xiaomi TV-Box"
    assert info["manufacturer"] == "Xiaomi"
    assert info["firmware"] == "3.72.446070"
    assert info["connection"] == "wifi"
    assert info["uptime"] == 120
    assert info["services"] == ["MiTV._googlecast._tcp.local."]


def test_status_includes_extended_device_and_media_fields():
    cc = FakeCC()
    cc.app_id = "CC1AD845"
    cc.app_display_name = "Default Media Receiver"
    cc.cast_info = SimpleNamespace(model_name="MiTV-AFMU0", manufacturer="Xiaomi")
    cc.status.volume_muted = False
    cc.status.is_stand_by = False
    cc.media_controller.status.content_type = "application/vnd.apple.mpegurl"
    cc.media_controller.status.stream_type = "LIVE"
    ctrl, _ = make([cc])
    st = ctrl.status()
    assert st["app_id"] == "CC1AD845"
    assert st["app_name"] == "Default Media Receiver"
    assert st["model"] == "MiTV-AFMU0"
    assert st["media"]["stream_type"] == "LIVE"


def test_status_rediscovers_box_when_ip_changes():
    cc = FakeCC()
    made = []
    ctrl = CastController(
        "192.168.137.140", "Xiaomi TV-Box",
        factory=lambda h, n: made.append(h) or cc,
        prober=lambda host: host == "192.168.137.142",
        discover=lambda name: "192.168.137.142",
    )
    st = ctrl.status()
    assert st["online"] is True
    assert st["host"] == "192.168.137.142"
    assert ctrl.host == "192.168.137.142"
    assert made == ["192.168.137.142"]


def test_status_throttles_discovery_when_box_stays_offline():
    calls = []
    ctrl = CastController(
        "192.168.137.140", "Xiaomi TV-Box",
        prober=lambda host: False,
        discover=lambda name: calls.append(name) or None,
    )
    assert ctrl.status()["online"] is False
    assert ctrl.status()["online"] is False
    assert calls == ["Xiaomi TV-Box"]
