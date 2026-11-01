"""Zugang pro Netzwerk: wer über welches Netzwerk (Netzwerkkarte) kommt, darf die App (Oberfläche und Streams) nutzen.

Maßgeblich ist die Adresse dieses PCs, an der die Verbindung ankam (scope["server"]), nicht die des Clients: So lässt
sich z. B. das WLAN sperren und der Hotspot freigeben. Dieser PC selbst (127.x) ist immer erlaubt, also kann man sich
nie selbst aussperren. Was nicht gesperrt wurde, ist erlaubt (auch neu auftauchende Netzwerke).
"""
from __future__ import annotations

import ipaddress
import json
import time

from app.netutil import classify_addr, local_addrs

CACHE_SECONDS = 10


def networks(addrs: list[dict] | None = None) -> list[dict]:
    """Alle Netzwerke dieses PCs, eines je Subnetz: [{id (CIDR), iface, ip, mask, kind, locked}]"""
    seen: dict[str, dict] = {}
    for a in addrs if addrs is not None else local_addrs():
        net = ipaddress.ip_network(f"{a['ip']}/{a['mask']}", strict=False)
        seen.setdefault(str(net), {"id": str(net), "iface": a["iface"], "ip": a["ip"], "mask": a["mask"],
                                   "kind": a.get("kind") or classify_addr(a["ip"], a["iface"]),
                                   "locked": a["ip"].startswith("127.")})
    order = {"loopback": 0, "lan": 1, "hotspot": 2, "virtual": 3, "linklocal": 4}
    return sorted(seen.values(), key=lambda n: (order.get(n["kind"], 9), n["iface"], n["ip"]))


def find(nets: list[dict], local_ip: str) -> dict | None:
    try:
        ip = ipaddress.ip_address(local_ip)
    except ValueError:
        return None
    return next((n for n in nets if ip in ipaddress.ip_network(n["id"])), None)


def allowed(nets: list[dict], rules: dict, local_ip: str) -> bool:
    """Darf eine Verbindung, die an `local_ip` ankam, durch? Unbekanntes und Loopback: ja."""
    net = find(nets, local_ip)
    if net is None or net["locked"]:
        return True
    return bool(rules.get(net["id"], True))


class BehindGateway:
    """Hinter dem Vorposten (`app/gateway.py`) kommt alles von 127.0.0.1: Die echten Adressen stehen in seinen Kopfzeilen.
    Geglaubt wird ihnen nur von diesem PC aus; von außen erreicht niemand den Port der App."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket") and (scope.get("client") or ("",))[0] in ("127.0.0.1", "::1"):
            h = dict(scope.get("headers") or [])
            client, server = h.get(b"x-reat-client"), h.get(b"x-reat-server")
            if client and server:
                scope = {**scope, "client": (client.decode("latin-1"), 0),
                         "server": (server.decode("latin-1"), (scope.get("server") or ("", 0))[1])}
        await self.app(scope, receive, send)


class AccessMiddleware:
    """Reines ASGI: antwortet bei gesperrtem Netzwerk mit 403, bevor die App etwas sieht."""

    def __init__(self, app, get_rules, get_networks=networks, clock=time.monotonic):
        self.app, self.get_rules, self.get_networks, self.clock = app, get_rules, get_networks, clock
        self._cache: tuple[float, list[dict]] | None = None

    def nets(self) -> list[dict]:
        now = self.clock()
        if self._cache is None or now - self._cache[0] > CACHE_SECONDS:
            self._cache = (now, self.get_networks())
        return self._cache[1]

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket") and scope.get("server"):
            rules = self.get_rules()
            if rules and not allowed(self.nets(), rules, scope["server"][0]):
                if scope["type"] == "http":
                    body = json.dumps({"detail": "Zugriff über dieses Netzwerk gesperrt"}, ensure_ascii=False).encode()
                    await send({"type": "http.response.start", "status": 403,
                                "headers": [(b"content-type", b"application/json; charset=utf-8"),
                                            (b"content-length", str(len(body)).encode()), (b"cache-control", b"no-store")]})
                    await send({"type": "http.response.body", "body": body})
                else:
                    await send({"type": "websocket.close", "code": 1008})
                return
        await self.app(scope, receive, send)
