"""Zugang pro Netzwerk."""
import asyncio

import pytest
from fastapi.testclient import TestClient

from app import access
from tests.conftest import ZDF, build_env, ui_js

ADDRS = [
    {"iface": "Loopback Pseudo-Interface 1", "ip": "127.0.0.1", "mask": "255.0.0.0", "kind": "loopback"},
    {"iface": "WLAN", "ip": "10.29.153.9", "mask": "255.255.255.0", "kind": "lan"},
    {"iface": "Local Area Connection* 2", "ip": "192.168.137.1", "mask": "255.255.255.0", "kind": "hotspot"},
    {"iface": "WLAN 2", "ip": "10.29.153.77", "mask": "255.255.255.0", "kind": "lan"},      # gleiches Subnetz wie WLAN
    {"iface": "vEthernet (WSL)", "ip": "172.24.0.1", "mask": "255.255.240.0", "kind": "virtual"},
]
NETS = access.networks(ADDRS)


def test_one_entry_per_subnet_loopback_first():
    assert [n["id"] for n in NETS] == ["127.0.0.0/8", "10.29.153.0/24", "192.168.137.0/24", "172.24.0.0/20"]
    assert NETS[0]["locked"] and not NETS[1]["locked"]


def test_networks_not_mentioned_are_allowed():
    assert access.allowed(NETS, {}, "10.29.153.9") and access.allowed(NETS, {}, "192.168.137.1")


def test_a_blocked_network_is_blocked_for_every_address_in_it():
    rules = {"10.29.153.0/24": False}
    assert not access.allowed(NETS, rules, "10.29.153.9") and not access.allowed(NETS, rules, "10.29.153.77")
    assert access.allowed(NETS, rules, "192.168.137.1")


def test_this_pc_can_never_be_locked_out():
    assert access.allowed(NETS, {"127.0.0.0/8": False}, "127.0.0.1")


def test_unknown_addresses_are_not_blocked():
    assert access.allowed(NETS, {"10.29.153.0/24": False}, "8.8.8.8") and access.allowed(NETS, {}, "testserver")


def call(mw, scope):
    sent, reached = [], []

    async def app(scope, receive, send):
        reached.append(True)

    async def send(msg):
        sent.append(msg)

    scope = {"type": "http", **scope}
    mw.app = app
    asyncio.run(mw(scope, None, send))
    return sent, reached


def test_middleware_answers_403_and_never_reaches_the_app():
    mw = access.AccessMiddleware(None, lambda: {"10.29.153.0/24": False}, lambda: NETS)
    sent, reached = call(mw, {"server": ("10.29.153.9", 8200)})
    assert sent[0]["status"] == 403 and not reached and b"gesperrt" in sent[1]["body"]
    sent, reached = call(mw, {"server": ("192.168.137.1", 8200)})
    assert reached and not sent


def test_middleware_lets_everything_through_when_nothing_is_blocked():
    mw = access.AccessMiddleware(None, lambda: {}, lambda: NETS)
    assert call(mw, {"server": ("10.29.153.9", 8200)})[1]


def test_websocket_is_closed():
    mw = access.AccessMiddleware(None, lambda: {"10.29.153.0/24": False}, lambda: NETS)
    sent, reached = [], []

    async def send(msg):
        sent.append(msg)
    asyncio.run(mw({"type": "websocket", "server": ("10.29.153.9", 8200)}, None, send))
    assert sent == [{"type": "websocket.close", "code": 1008}]


def test_rules_are_read_fresh_so_changes_apply_at_once():
    rules = {}
    mw = access.AccessMiddleware(None, lambda: rules, lambda: NETS)
    assert call(mw, {"server": ("10.29.153.9", 8200)})[1]
    rules["10.29.153.0/24"] = False
    assert call(mw, {"server": ("10.29.153.9", 8200)})[0][0]["status"] == 403


# ---- API und der ganze Weg durch die App

@pytest.fixture
def net_env(tmp_path):
    env = build_env(tmp_path, net_provider=lambda: NETS)
    env.app = env.client.app
    return env


def test_api_lists_networks_with_state(net_env):
    d = net_env.client.get("/api/networks").json()
    assert d["this_pc"] is True and [n["id"] for n in d["networks"]][:2] == ["127.0.0.0/8", "10.29.153.0/24"]
    assert all(n["allowed"] for n in d["networks"])


def test_api_blocks_and_unblocks_and_remembers(net_env):
    d = net_env.client.post("/api/networks", json={"id": "10.29.153.0/24", "allowed": False}).json()
    assert next(n for n in d["networks"] if n["id"] == "10.29.153.0/24")["allowed"] is False
    assert net_env.settings and net_env.client.get("/api/networks").json()["networks"][1]["allowed"] is False
    net_env.client.post("/api/networks", json={"id": "10.29.153.0/24", "allowed": True})
    assert net_env.client.get("/api/networks").json()["networks"][1]["allowed"] is True


def test_api_refuses_the_impossible(net_env):
    assert net_env.client.post("/api/networks", json={"id": "127.0.0.0/8", "allowed": False}).status_code == 400
    assert net_env.client.post("/api/networks", json={"id": "1.2.3.0/24", "allowed": False}).status_code == 404


def test_only_this_pc_changes_the_networks(net_env):
    far = TestClient(net_env.app, client=("203.0.113.9", 5000))
    assert far.get("/api/networks").json()["this_pc"] is False
    assert far.post("/api/networks", json={"id": "10.29.153.0/24", "allowed": False}).status_code == 403


def test_a_blocked_network_gets_neither_the_page_nor_a_stream(net_env):
    net_env.client.post("/api/networks", json={"id": "10.29.153.0/24", "allowed": False})
    via_wlan = TestClient(net_env.app, base_url="http://10.29.153.9:8200")
    via_hotspot = TestClient(net_env.app, base_url="http://192.168.137.1:8200")
    for path in ("/", "/api/state", f"/stream/{ZDF}.m3u8", "/discover.json"):
        assert via_wlan.get(path).status_code == 403, path
        assert via_hotspot.get(path).status_code == 200, path
    assert net_env.client.get("/").status_code == 200                              # dieser PC bleibt erreichbar


def test_the_current_network_is_marked(net_env):
    via_hotspot = TestClient(net_env.app, base_url="http://192.168.137.1:8200")
    cur = [n["id"] for n in via_hotspot.get("/api/networks").json()["networks"] if n["current"]]
    assert cur == ["192.168.137.0/24"]


def test_settings_page_lists_the_networks(env):
    assert 'id="networkRows"' in env.client.get("/").text
    assert "/api/networks" in ui_js(env)
