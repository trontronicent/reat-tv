"""Adresse, unter der Plex die Senderlogos der TV-Box nennt."""
import xml.etree.ElementTree as ET

import pytest

from tests.conftest import ZDF, build_env
from tests.test_access import NETS
from tests.test_plex_marker import fav


@pytest.fixture
def env(tmp_path):
    e = build_env(tmp_path, net_provider=lambda: NETS)
    fav(e, ZDF)
    return e


def icon(env, host):
    root = ET.fromstring(env.client.get("/plex/xmltv.xml", headers={"host": host}).content)
    return root.find("channel").find("icon").get("src")


def test_loopback_request_gets_the_hotspot_address_by_default(env):
    assert icon(env, "127.0.0.1:8200").startswith("http://192.168.137.1:8200/plex/logo/1.png")


def test_request_over_a_real_address_is_left_alone(env):
    assert icon(env, "10.29.153.9:8200").startswith("http://10.29.153.9:8200/plex/logo/1.png")


def test_chosen_address_wins_even_over_the_lan(env):
    r = env.client.post("/api/plex-address", json={"ip": "10.29.153.9"})
    assert r.status_code == 200 and r.json()["selected"] == "10.29.153.9"
    assert icon(env, "127.0.0.1:8200").startswith("http://10.29.153.9:8200/")
    assert icon(env, "192.168.137.1:8200").startswith("http://10.29.153.9:8200/")


def test_unknown_address_is_refused_and_options_skip_loopback(env):
    assert env.client.post("/api/plex-address", json={"ip": "8.8.8.8"}).status_code == 400
    ips = [o["ip"] for o in env.client.get("/api/plex-address").json()["options"]]
    assert "127.0.0.1" not in ips and "192.168.137.1" in ips


def test_empty_choice_goes_back_to_automatic(env):
    env.client.post("/api/plex-address", json={"ip": "10.29.153.9"})
    env.client.post("/api/plex-address", json={"ip": ""})
    assert icon(env, "127.0.0.1:8200").startswith("http://192.168.137.1:8200/")


def test_guide_icons_use_the_original_https_logo_by_default(tmp_path, monkeypatch):
    from tests import conftest
    monkeypatch.setattr(conftest, "SAMPLE", conftest.SAMPLE.replace("http://l/zdf.png", "https://l/zdf.png"))
    e = build_env(tmp_path, net_provider=lambda: NETS)
    fav(e, ZDF)
    assert icon(e, "127.0.0.1:8200") == "https://l/zdf.png"
    assert e.client.post("/api/plex-logos", json={"mode": "reat"}).status_code == 200
    assert "/plex/logo/1.png" in icon(e, "127.0.0.1:8200")


def test_http_logos_keep_our_own_icon_in_the_original_mode(env):
    assert "/plex/logo/1.png" in icon(env, "127.0.0.1:8200")      # ZDF hat nur eine HTTP-Adresse


def test_logo_mode_can_be_switched_and_rejects_nonsense(env):
    assert env.client.get("/api/plex-address").json()["logos"] == "original"
    assert env.client.post("/api/plex-logos", json={"mode": "reat"}).json()["logos"] == "reat"
    assert env.client.post("/api/plex-logos", json={"mode": "x"}).status_code == 400
