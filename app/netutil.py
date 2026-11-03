from __future__ import annotations

import ipaddress
import re
import socket


def pick_ip_for(target: str, ifaces: list[tuple[str, str]]) -> str | None:
    """Own IPv4 address that lies in the same subnet as `target`; otherwise the first
    non-loopback address; otherwise None."""
    t = ipaddress.ip_address(target)
    for ip, mask in ifaces:
        if t in ipaddress.ip_network(f"{ip}/{mask}", strict=False):
            return ip
    for ip, _ in ifaces:
        if not ip.startswith("127."):
            return ip
    return None


def local_ifaces() -> list[tuple[str, str]]:
    import psutil

    out = []
    for addrs in psutil.net_if_addrs().values():
        for a in addrs:
            if a.family == socket.AF_INET and a.netmask:
                out.append((a.address, a.netmask))
    return out


VIRTUAL_RE = re.compile(r"vethernet|vmware|virtualbox|vbox|hyper-v|wsl|docker|loopback|tap-|tun|bluetooth", re.I)


def classify_addr(ip: str, iface: str) -> str:
    """Kind of an address: loopback | linklocal | hotspot (Windows hotspot, 192.168.137.x) | virtual | lan"""
    if ip.startswith("127."):
        return "loopback"
    if ip.startswith("169.254."):
        return "linklocal"
    if ip.startswith("192.168.137."):
        return "hotspot"
    if VIRTUAL_RE.search(iface):
        return "virtual"
    return "lan"


def local_addrs() -> list[dict]:
    """All IPv4 addresses of this PC with interface name: [{iface, ip, mask, kind}]"""
    import psutil

    out = []
    for iface, addrs in psutil.net_if_addrs().items():
        for a in addrs:
            if a.family == socket.AF_INET and a.netmask:
                out.append({"iface": iface, "ip": a.address, "mask": a.netmask,
                            "kind": classify_addr(a.address, iface)})
    return out
