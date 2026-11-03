"""Access per network: whoever comes in over a given network (network card) may use the app (UI and streams).

What matters is the address of this PC where the connection arrived (scope["server"]), not the client's: this lets
you e.g. lock Wi-Fi while leaving the hotspot open. This PC itself (127.x) is always allowed, so you can never lock
yourself out. Anything not locked is allowed (including newly appearing networks).
"""
from __future__ import annotations

import ipaddress
import json
import time

from app.netutil import classify_addr, local_addrs

CACHE_SECONDS = 10


def networks(addrs: list[dict] | None = None) -> list[dict]:
    """All networks of this PC, one per subnet: [{id (CIDR), iface, ip, mask, kind, locked}]"""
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
    """May a connection that arrived at `local_ip` through? Unknown and loopback: yes."""
    net = find(nets, local_ip)
    if net is None or net["locked"]:
        return True
    return bool(rules.get(net["id"], True))


class BehindGateway:
    """Behind the outpost (`app/gateway.py`), everything comes from 127.0.0.1: the real addresses are in its headers.
    They're only trusted from this PC; nobody from outside reaches the app's port."""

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
    """Pure ASGI: responds with 403 for a locked network, before the app sees anything."""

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
