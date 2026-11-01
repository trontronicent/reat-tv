from app.netutil import pick_ip_for

IFACES = [("10.29.153.9", "255.255.255.0"),
          ("192.168.137.1", "255.255.255.0"),
          ("127.0.0.1", "255.0.0.0")]


def test_picks_interface_in_box_subnet():
    assert pick_ip_for("192.168.137.140", IFACES) == "192.168.137.1"


def test_picks_wlan_for_wlan_target():
    assert pick_ip_for("10.29.153.50", IFACES) == "10.29.153.9"


def test_falls_back_to_first_non_loopback():
    assert pick_ip_for("8.8.8.8", IFACES) == "10.29.153.9"


def test_none_when_only_loopback():
    assert pick_ip_for("8.8.8.8", [("127.0.0.1", "255.0.0.0")]) is None


def test_classify_addr():
    from app.netutil import classify_addr
    assert classify_addr("127.0.0.1", "Loopback Pseudo-Interface 1") == "loopback"
    assert classify_addr("169.254.10.2", "WLAN") == "linklocal"
    assert classify_addr("192.168.137.1", "Local Area Connection* 2") == "hotspot"
    assert classify_addr("172.24.0.1", "vEthernet (FSE HostVnic)") == "virtual"
    assert classify_addr("10.29.153.9", "WLAN") == "lan"


def test_local_addrs_lists_ipv4_with_interface_names(monkeypatch):
    import socket
    from types import SimpleNamespace

    import psutil
    from app.netutil import local_addrs

    fake = {"WLAN": [SimpleNamespace(family=socket.AF_INET, address="10.29.153.9", netmask="255.255.255.0"),
                     SimpleNamespace(family=socket.AF_INET6, address="fe80::1", netmask="ffff::")],
            "Leer": [SimpleNamespace(family=socket.AF_INET, address="1.2.3.4", netmask=None)]}
    monkeypatch.setattr(psutil, "net_if_addrs", lambda: fake)
    assert local_addrs() == [{"iface": "WLAN", "ip": "10.29.153.9", "mask": "255.255.255.0", "kind": "lan"}]
