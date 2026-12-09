"""Hilfe-Tab: alle Adressen, Plex-, Cast- und Systemangaben."""
from tests.conftest import FR, ZDF, ui_text, ui_js

ADDRS = [
    {"iface": "vEthernet (FSE HostVnic)", "ip": "172.24.0.1", "mask": "255.255.240.0", "kind": "virtual"},
    {"iface": "Local Area Connection* 2", "ip": "192.168.137.1", "mask": "255.255.255.0", "kind": "hotspot"},
    {"iface": "WLAN", "ip": "10.29.153.9", "mask": "255.255.255.0", "kind": "lan"},
    {"iface": "Loopback Pseudo-Interface 1", "ip": "127.0.0.1", "mask": "255.0.0.0", "kind": "loopback"},
    {"iface": "Ethernet", "ip": "169.254.7.7", "mask": "255.255.0.0", "kind": "linklocal"},
]


def help_json(env, monkeypatch, addrs=ADDRS):
    monkeypatch.setattr("app.netutil.local_addrs", lambda: addrs)
    r = env.client.get("/api/help")
    assert r.status_code == 200
    return r.json()


def test_lists_every_reachable_address_with_the_port(env, monkeypatch):
    h = help_json(env, monkeypatch)
    assert h["port"] == 8200 and h["you"] == "testserver"
    got = [(a["hostport"], a["kind"]) for a in h["addresses"]]
    # Reihenfolge: localhost, Netzwerk, Hotspot, virtuell, zuletzt der Computername; Link-Local entfällt
    assert got[:4] == [("127.0.0.1:8200", "loopback"), ("10.29.153.9:8200", "lan"),
                       ("192.168.137.1:8200", "hotspot"), ("172.24.0.1:8200", "virtual")]
    assert got[4][1] == "hostname" and got[4][0].endswith(":8200") and len(got) == 5
    assert all(a["url"] == f"http://{a['hostport']}" for a in h["addresses"])
    assert not any("169.254" in a["url"] for a in h["addresses"])


def test_marks_the_address_the_tv_box_uses(env, monkeypatch):
    h = help_json(env, monkeypatch)  # Box 192.168.137.140 -> Hotspot-Adresse
    assert [a["hostport"] for a in h["addresses"] if a["for_box"]] == ["192.168.137.1:8200"]
    assert h["cast"] == {"name": "Xiaomi TV-Box", "host": "192.168.137.140", "pc_ip": "192.168.137.1",
                         "stream": "http://192.168.137.1:8200/stream/<id>.m3u8"}


def test_cast_without_a_matching_address(env, monkeypatch):
    h = help_json(env, monkeypatch, addrs=[])
    assert h["cast"]["pc_ip"] is None and h["cast"]["stream"] is None
    assert [a["kind"] for a in h["addresses"]] == ["hostname"]


def test_plex_block_has_all_connection_details_and_the_numbered_favorites(env, monkeypatch):
    env.client.post("/api/favorite", json={"id": ZDF, "on": True})
    env.client.post("/api/favorite", json={"id": FR, "on": True})
    p = help_json(env, monkeypatch)["plex"]
    assert p["tuner"] == "127.0.0.1:8200" and p["xmltv"] == "http://127.0.0.1:8200/plex/xmltv.xml"
    assert p["discover"].endswith("/discover.json") and p["lineup"].endswith("/lineup.json")
    assert p["stream"] == "http://127.0.0.1:8200/auto/v<n>" and p["tag"] == "[Reat TV]"
    assert p["tuners"] == 3 and p["busy"] == 0
    assert p["device_id"] == env.client.get("/discover.json").json()["DeviceID"]
    assert p["channels"] == [{"nr": 1, "name": "ZDF [Reat TV]"}, {"nr": 2, "name": "France X [Reat TV]"}]


def test_system_block(env, monkeypatch):
    s = help_json(env, monkeypatch)["system"]
    assert s["channels"] == 3 and s["playlist_url"] == "http://pl/"
    assert s["encoders"] == ["NVIDIA NVENC", "CPU (x264)"] and isinstance(s["ffprobe"], bool)
    assert s["data_dir"] and s["ffmpeg"]


def test_help_tab_is_shipped(env):
    html = env.client.get("/").text
    for needle in ('id="tabHelp"', 'id="help"', 'id="helpAddrs"', 'id="helpPlex"', 'id="helpCast"', 'id="helpSys"',
                   'id="helpNumList"'):
        assert needle in html, needle
    for needle in ("Probleme in Plex", "Senderzuordnungen", "Problems in Plex", "channel mappings"):
        assert needle in ui_text(env), needle
    js = ui_js(env)
    for needle in ("loadHelp", "/api/help", "help-mode", "copyText", "button.copy"):
        assert needle in js, needle
    css = env.client.get("/static/style.css").text
    assert "main.help-mode #help" in css and "main.help-mode #right" in css


def test_every_tab_is_restored_after_a_reload(env):
    # since 2.1 the open tab (also recordings, settings and help) survives a reload
    js = ui_js(env)
    assert "remember('tab', t);" in js
    assert "['all', 'fav', 'guide', 'dvr', 'settings', 'help'].includes(savedTab)" in js
