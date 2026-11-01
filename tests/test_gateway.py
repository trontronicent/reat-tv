"""Vorposten mit echten Sockets: eine kleine Ersatz-App dahinter, die sich beenden und wieder starten lässt."""
import asyncio
import socket

import config
import pytest

from app.access import BehindGateway
from app.gateway import Gateway, newest_slate, rewrite_head, serve

SLATE = b"LOGO"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeApp:
    def __init__(self, port):
        self.port, self.server, self.heads, self.clients, self.closed = port, None, [], [], asyncio.Event()
        self.answer = b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 2\r\n\r\nok"
        self.stream = False

    async def handle(self, r, w):
        self.heads.append(await r.readuntil(b"\r\n\r\n"))
        self.clients.append(w)
        if not self.stream:
            w.write(self.answer)
            await w.drain()
            w.close()
            return
        w.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
        w.write(b"6\r\nSENDER\r\n")
        await w.drain()
        await r.read()                                  # bis der Vorposten trennt
        self.closed.set()

    async def start(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", self.port)

    async def stop(self):
        self.server.close()
        for w in self.clients:
            w.transport.abort()
        self.clients.clear()
        await self.server.wait_closed()


class Rig:
    async def __aenter__(self):
        self.app = FakeApp(free_port())
        self.port = free_port()
        self.gw = Gateway(self.app.port, None, hold=0.3, slate_seconds=0.05, give_up=30)
        self.gw.slate = lambda: SLATE
        self.server = await serve(self.port, self.gw, "127.0.0.1")
        return self

    async def __aexit__(self, *a):
        self.server.close()
        if self.app.server:
            await self.app.stop()

    async def ask(self, text: bytes):
        r, w = await asyncio.open_connection("127.0.0.1", self.port)
        w.write(text)
        await w.drain()
        return r, w

    async def get(self, path="/x", extra=b""):
        r, w = await self.ask(b"GET " + path.encode() + b" HTTP/1.1\r\nHost: pc:8200\r\n" + extra + b"\r\n")
        data = await asyncio.wait_for(r.read(), 5)
        w.close()
        return data


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 20))


async def until(r, needle, limit=2000):
    seen = b""
    while needle not in seen and len(seen) < limit:
        d = await asyncio.wait_for(r.read(256), 5)
        assert d, seen
        seen += d
    assert needle in seen
    return seen


def test_requests_go_through_with_real_addresses_and_spoofed_ones_removed():
    async def t():
        async with Rig() as g:
            await g.app.start()
            data = await g.get(extra=b"X-Reat-Client: 6.6.6.6\r\nConnection: keep-alive\r\n")
            head = g.app.heads[0]
            assert data.endswith(b"ok") and b"Host: pc:8200" in head and b"Connection: close" in head
            assert b"6.6.6.6" not in head and b"keep-alive" not in head and b"X-Reat-Client: 127.0.0.1" in head
    run(t())


def test_a_second_request_cannot_slip_past_the_header_rewrite():
    head = rewrite_head(b"GET / HTTP/1.1\r\nx-reat-server: 1.1.1.1\r\nHost: a\r\n\r\n", "2.2.2.2", "3.3.3.3")
    assert head.count(b"X-Reat-Server") == 1 and b"1.1.1.1" not in head and head.endswith(b"\r\n\r\n")


def test_a_post_body_reaches_the_app():
    async def t():
        async with Rig() as g:
            got = []

            async def handle(r, w):
                await r.readuntil(b"\r\n\r\n")
                got.append(await r.readexactly(3))
                w.write(g.app.answer)
                await w.drain()
                w.close()
            g.app.handle = handle
            await g.app.start()
            r, w = await g.ask(b"POST /api HTTP/1.1\r\nContent-Length: 3\r\n\r\nabc")
            assert (await asyncio.wait_for(r.read(), 5)).endswith(b"ok") and got == [b"abc"]
            w.close()
    run(t())


def test_without_the_app_normal_requests_wait_a_little_then_get_503():
    async def t():
        async with Rig() as g:
            assert b" 503 " in await g.get()
    run(t())


def test_a_normal_request_waits_for_the_app_coming_back():
    async def t():
        async with Rig() as g:
            ask = asyncio.ensure_future(g.get())
            await asyncio.sleep(0.05)
            await g.app.start()
            assert (await ask).endswith(b"ok")
    run(t())


def test_tuner_errors_of_the_app_reach_plex_unchanged():
    async def t():
        async with Rig() as g:
            g.app.answer = b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 4\r\nConnection: close\r\n\r\nvoll"
            await g.app.start()
            assert (await g.get("/auto/v1")).startswith(b"HTTP/1.1 503")
    run(t())


def test_the_tuner_stream_survives_the_app_going_away_and_coming_back():
    async def t():
        async with Rig() as g:
            g.app.stream = True
            await g.app.start()
            r, w = await g.ask(b"GET /auto/v7?transcode=heavy HTTP/1.1\r\nHost: a\r\n\r\n")
            seen = await until(r, b"SENDER")
            assert b"video/mp2t" in seen and b"chunked" not in seen
            await g.app.stop()
            await until(r, SLATE)
            await g.app.start()
            await until(r, b"SENDER")
            assert b"/auto/v7?transcode=heavy" in g.app.heads[-1]
            w.close()
    run(t())


def test_plex_reconnecting_while_the_app_is_down_gets_the_logo_then_the_channel():
    async def t():
        async with Rig() as g:
            g.app.stream = True
            r, w = await g.ask(b"GET /auto/v7 HTTP/1.1\r\nHost: a\r\n\r\n")
            assert b" 200 " in await until(r, SLATE)
            await g.app.start()
            await until(r, b"SENDER")
            w.close()
    run(t())


def test_when_plex_leaves_the_app_is_told_at_once():
    async def t():
        async with Rig() as g:
            g.app.stream = True
            await g.app.start()
            r, w = await g.ask(b"GET /auto/v7 HTTP/1.1\r\nHost: a\r\n\r\n")
            await until(r, b"SENDER")
            w.close()
            await asyncio.wait_for(g.app.closed.wait(), 5)
    run(t())


def test_the_stream_ends_when_the_app_stays_away():
    async def t():
        async with Rig() as g:
            g.gw.give_up = 0.1
            r, w = await g.ask(b"GET /auto/v7 HTTP/1.1\r\nHost: a\r\n\r\n")
            assert await asyncio.wait_for(r.read(), 8) is not None
            while await asyncio.wait_for(r.read(4096), 8):
                pass
            w.close()
    run(t())


def test_the_newest_logo_file_is_used(tmp_path):
    assert newest_slate(tmp_path) is None
    (tmp_path / "slate-v1.ts").write_bytes(b"1")
    (tmp_path / "slate-v2.ts").write_bytes(b"2")
    assert newest_slate(tmp_path).name == "slate-v2.ts"


def scope_of(client, headers):
    seen = {}

    async def app(scope, receive, send):
        seen.update(scope)

    asyncio.run(BehindGateway(app)({"type": "http", "client": client, "server": ("127.0.0.1", 8201), "headers": headers}, None, None))
    return seen


def test_the_app_believes_the_addresses_only_from_this_pc():
    h = [(b"x-reat-client", b"192.168.1.5"), (b"x-reat-server", b"192.168.1.2")]
    s = scope_of(("127.0.0.1", 5000), h)
    assert s["client"][0] == "192.168.1.5" and s["server"][0] == "192.168.1.2"
    s = scope_of(("192.168.1.9", 5000), h)
    assert s["client"][0] == "192.168.1.9" and s["server"][0] == "127.0.0.1"


def test_the_app_port_follows_the_public_port(monkeypatch):
    monkeypatch.setenv("IPTV_PORT", "9000")
    assert config.load_settings().app_port == 9001
    monkeypatch.setenv("IPTV_APP_PORT", "9100")
    assert config.load_settings().app_port == 9100
    monkeypatch.setenv("IPTV_APP_PORT", "9000")
    with pytest.raises(SystemExit):
        config.load_settings()
