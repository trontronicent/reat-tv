"""Zahlen für das Dashboard. Alles hier hat eine feste Obergrenze: Verlauf als Ringpuffer, Geräte auf MAX_CLIENTS begrenzt,
Sender fallen heraus, sobald nichts mehr fließt. Teures (Prozessbaum, Grafikkarte) läuft nur, solange jemand hinschaut."""
from __future__ import annotations

import json
import re
import subprocess
import time
from collections import OrderedDict, deque

STEP = 3.0                        # Sekunden zwischen zwei Messpunkten
POINTS = 300                      # 15 Minuten Verlauf
MAX_CLIENTS = 64                  # so viele Geräte merkt sich die Liste (die ältesten fallen heraus)
VIEW_SECONDS = 15.0               # so lange nach der letzten Abfrage gilt das Dashboard als offen
NEIGHBOR_SECONDS = 60.0           # Nachbarn im Netz: nicht öfter neu abfragen
CAST_SECONDS = 300.0              # Cast-Suche (dauert 5 s): selten
SERIES = ("out", "in", "streams", "cpu", "gpu", "ram")
CHANNEL_PATH = re.compile(r"^/(?:tx|relay|stream)/([0-9a-f]{12})")
PLEX_PATH = re.compile(r"^/auto/v(\d+)")
PROXY_CHANNEL = re.compile(rb"(?:^|&)c=([0-9a-f]{12})")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def kind_of(agent: str) -> str:
    """Grobe Geräteart aus dem User-Agent (nur als Hinweis). Plex und Cast zuerst: sie enthalten auch "Android" oder "Chrome"."""
    a = agent.lower()
    for needle, kind in (("crkey", "cast"), ("plex", "plex"), ("lavf", "plex"), ("iphone", "phone"), ("ipad", "tablet"), ("android", "android"),
                         ("windows", "windows"), ("macintosh", "mac"), ("linux", "linux"), ("vlc", "player")):
        if needle in a:
            return kind
    return "other"


class Meter:
    """Reines ASGI: zählt, was an wen und für welchen Sender hinausgeht. Pro Block nur ein paar Wörterbuchzugriffe."""

    def __init__(self, app, plex_channel=lambda num: None, clock=time.time):
        self.app, self.plex_channel, self.clock = app, plex_channel, clock
        self.sent = 0                                       # Bytes insgesamt
        self.channels: dict[str, int] = {}                  # Sender-Id -> Bytes
        self.clients: OrderedDict[str, dict] = OrderedDict()

    def channel_of(self, scope) -> str | None:
        path = scope.get("path") or ""
        m = CHANNEL_PATH.match(path)
        if m:
            return m[1]
        m = PLEX_PATH.match(path)
        if m:
            return self.plex_channel(int(m[1]))
        if path == "/p":
            m = PROXY_CHANNEL.search(scope.get("query_string") or b"")
            return m[1].decode() if m else None
        return None

    def client(self, scope) -> dict:
        ip = (scope.get("client") or ("?",))[0]
        c = self.clients.get(ip)
        if c is None:
            agent = next((v for k, v in scope.get("headers") or [] if k == b"user-agent"), b"").decode("latin-1")[:160]
            c = self.clients[ip] = {"ip": ip, "agent": agent, "kind": kind_of(agent), "bytes": 0, "requests": 0, "first": self.clock(), "last": 0.0}
            while len(self.clients) > MAX_CLIENTS:
                self.clients.popitem(last=False)
        self.clients.move_to_end(ip)
        return c

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        c, cid = self.client(scope), self.channel_of(scope)
        c["requests"] += 1
        c["last"] = self.clock()

        async def counted(message):
            if message["type"] == "http.response.body":
                n = len(message.get("body") or b"")
                self.sent += n
                c["bytes"] += n
                c["last"] = self.clock()
                if cid:
                    self.channels[cid] = self.channels.get(cid, 0) + n
            await send(message)

        await self.app(scope, receive, counted)


def read_gpu(run=subprocess.run) -> dict | None:
    """Grafikkarte über nvidia-smi. None: keine NVIDIA-Karte oder kein Treiber."""
    try:
        r = run(["nvidia-smi", "--query-gpu=name,utilization.gpu,utilization.encoder,memory.used,memory.total", "--format=csv,noheader,nounits"],
                capture_output=True, timeout=3, creationflags=NO_WINDOW)
        name, gpu, enc, used, total = [x.strip() for x in r.stdout.decode().splitlines()[0].split(",")]
        return {"name": name, "util": float(gpu), "encoder": float(enc), "mem_used": float(used), "mem_total": float(total)}
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def read_neighbors(run=subprocess.run) -> list[dict]:
    """Geräte, die Windows im Netz kennt (Sprache des Systems egal: JSON mit Zahlen statt Text)."""
    script = ("Get-NetNeighbor -AddressFamily IPv4 -State Reachable,Stale,Delay,Probe -ErrorAction SilentlyContinue | "
              "Select-Object IPAddress,LinkLayerAddress,InterfaceAlias | ConvertTo-Json -Compress")
    try:
        r = run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, timeout=10, creationflags=NO_WINDOW)
        rows = json.loads(r.stdout or b"[]")
    except (OSError, subprocess.SubprocessError, ValueError):
        return []
    rows = [rows] if isinstance(rows, dict) else rows
    out = []
    for row in rows:
        ip, mac = row.get("IPAddress") or "", (row.get("LinkLayerAddress") or "").upper()
        if not mac or mac.startswith(("FF-FF", "01-00-5E", "33-33", "00-00-00-00")) or ip.endswith(".255") or ip.split(".")[0] in ("224", "239"):
            continue
        out.append({"ip": ip, "mac": mac, "iface": row.get("InterfaceAlias") or "",
                    "random_mac": mac[1:2] in ("2", "6", "A", "E")})   # selbst vergebene Adresse (Handys im WLAN): kein Hersteller ablesbar
    return out[:256]


class Bound:
    """Hängt den Meter in die App (add_middleware baut seine Klassen selbst)."""

    def __init__(self, app, meter: Meter):
        meter.app, self.meter = app, meter

    async def __call__(self, scope, receive, send):
        await self.meter(scope, receive, send)


class Stats:
    def __init__(self, meter: Meter, clock=time.monotonic, psutil_mod=None, gpu=read_gpu, neighbors=read_neighbors):
        if psutil_mod is None:
            import psutil as psutil_mod
        self.meter, self.clock, self.ps, self.read_gpu, self.read_neighbors = meter, clock, psutil_mod, gpu, neighbors
        self.series = {k: deque(maxlen=POINTS) for k in SERIES}
        self.viewed = -1e9
        self.rates: dict[str, float] = {}                   # Sender-Id -> Mbit/s
        self.gpu: dict | None = None
        self.gpu_ok = True
        self.rss_mb, self.procs = 0.0, 0
        self.neighbors: list[dict] = []
        self.neighbors_at, self.cast_at = -1e9, -1e9
        self.cast: list[dict] = []
        self._last: dict | None = None
        self.me = None

    def looking(self) -> bool:
        return self.clock() - self.viewed < VIEW_SECONDS

    def _tree(self) -> None:
        try:
            self.me = self.me or self.ps.Process()
            procs = [self.me, *self.me.children(recursive=True)]
        except self.ps.Error:
            return
        rss = 0
        for p in procs:
            try:
                rss += p.memory_info().rss
            except self.ps.Error:
                pass
        self.rss_mb, self.procs = rss / 1e6, len(procs)

    def sample(self, streams: int) -> None:
        """Ein Messpunkt. Läuft im Hintergrund-Thread alle STEP Sekunden."""
        now = self.clock()
        nics = self.ps.net_io_counters(pernic=True)
        rx = sum(v.bytes_recv for k, v in nics.items() if "loopback" not in k.lower())
        last = self._last
        self._last = {"t": now, "rx": rx, "sent": self.meter.sent, "channels": dict(self.meter.channels)}
        if last is None or now <= last["t"]:
            return
        dt = now - last["t"]

        def mbit(n: float) -> float:
            return max(0.0, n) * 8 / 1e6 / dt

        self.rates = {cid: round(mbit(n - last["channels"].get(cid, 0)), 2)
                      for cid, n in self._last["channels"].items() if n > last["channels"].get(cid, 0)}
        for cid in [c for c in self.meter.channels if c not in self.rates]:   # still: Zähler verwerfen, die Liste wächst nicht
            del self.meter.channels[cid]
            self._last["channels"].pop(cid, None)
        if self.looking():
            self._tree()
            if self.gpu_ok:
                self.gpu = self.read_gpu()
                self.gpu_ok = self.gpu is not None
        s = self.series
        s["out"].append(round(mbit(self._last["sent"] - last["sent"]), 2))
        s["in"].append(round(mbit(rx - last["rx"]), 2))
        s["streams"].append(streams)
        s["cpu"].append(round(self.ps.cpu_percent(None), 1))
        s["gpu"].append(self.gpu["util"] if self.gpu and self.looking() else None)
        s["ram"].append(round(self.rss_mb, 1) if self.looking() else None)

    def memory(self) -> dict:
        m = self.ps.virtual_memory()
        return {"used": round(m.used / 1e9, 1), "total": round(m.total / 1e9, 1), "percent": m.percent}

    def history(self) -> dict:
        return {k: list(v) for k, v in self.series.items()}

    def refresh_neighbors(self) -> None:
        self.neighbors_at = self.clock()
        self.neighbors = self.read_neighbors()

    def neighbors_stale(self) -> bool:
        return self.clock() - self.neighbors_at > NEIGHBOR_SECONDS

    def cast_stale(self) -> bool:
        return self.clock() - self.cast_at > CAST_SECONDS

    def devices(self) -> list[dict]:
        """Eine Zeile je Gerät: was Windows kennt, was uns anfragt, was sich als Cast meldet, zusammengeführt nach Adresse."""
        rows: dict[str, dict] = {}

        def row(ip):
            return rows.setdefault(ip, {"ip": ip, "mac": None, "iface": None, "random_mac": False, "kind": None, "agent": None, "name": None,
                                        "model": None, "bytes": 0, "requests": 0, "last": None, "connected": False, "cast": False})
        for n in self.neighbors:
            row(n["ip"]).update(n)
        for c in list(self.meter.clients.values()):
            r = row(c["ip"])
            r.update(kind=c["kind"], agent=c["agent"], bytes=c["bytes"], requests=c["requests"], last=round(c["last"]))
            r["connected"] = time.time() - c["last"] < 30
        for d in self.cast:
            r = row(d["host"])
            r.update(name=d.get("name"), model=d.get("model"), cast=True, kind=r["kind"] or "cast")
        return sorted(rows.values(), key=lambda r: (not r["connected"], not r["cast"], -(r["bytes"] or 0), r["ip"]))[:MAX_CLIENTS * 2]
