"""Outpost: holds the public port so Plex survives an app restart.

    Phone, TV box, Plex --> outpost (port 8200, all addresses) --> app (127.0.0.1 only, port 8201)

If the stream stays down for more than about 10 s, the Plex app gives up and the server deletes the session; "retry"
then asks for a dead session, and only a fresh tune in the EPG helps. That's why this process keeps running separately
from the app: if a tuner stream (`/auto/v<num>`) drops, Plex gets the slate until the app delivers again. Measured
against real Plex: same session, no error, clean switch to the slate and back.

All other requests are forwarded, each on its own connection ("Connection: close"): that way no request bypasses the
inserted headers. The app learns who arrived where via X-Reat-Client and X-Reat-Server (`access.BehindGateway`);
anything a client sends under those names itself is stripped.

Standard library only, and kept small: a restart of this process hits Plex, so it should rarely be needed.
"""
from __future__ import annotations

import asyncio
import logging
import re
import socket
import sys
from pathlib import Path

CHUNK = 65536
HOLD_SECONDS = 15.0               # how long a normal request waits for the app before getting a 503
SLATE_SECONDS = 2.0               # runtime of the slate file
GIVE_UP_SECONDS = 180.0           # this long without the app: give up on the tuner stream
ANSWER_SECONDS = 60.0             # the app never takes longer than this for the response head (Plex tuner waits for the first chunk)
TUNER = re.compile(rb"^GET /auto/v\d+[^ ]* HTTP/1\.[01]\r\n")
DROP = re.compile(rb"^(connection|proxy-connection|keep-alive|x-reat-[a-z]+):", re.I)
STREAM_HEAD = (b"HTTP/1.1 200 OK\r\nContent-Type: video/mp2t\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n")
BUSY = b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s"
DOWN_TEXT = b"Reat TV startet gerade neu.\n"


log = logging.getLogger("gateway").info


def rewrite_head(head: bytes, client: str, server: str) -> bytes:
    """Request head for the app: the connection ends with the response, and addresses come from here, not the client."""
    lines = head[:-4].split(b"\r\n")
    keep = [ln for ln in lines[1:] if not DROP.match(ln)]
    extra = [b"Connection: close", b"X-Reat-Client: " + client.encode(), b"X-Reat-Server: " + server.encode()]
    return b"\r\n".join([lines[0], *keep, *extra]) + b"\r\n\r\n"


async def body_chunks(reader, chunked: bool):
    """Response payload (uvicorn sends streams chunked, Plex gets them without)."""
    if not chunked:
        while True:
            data = await reader.read(CHUNK)
            if not data:
                return
            yield data
    while True:
        line = await reader.readline()
        if not line:
            raise ConnectionError("Strom abgerissen")
        size = int(line.strip().split(b";")[0] or b"0", 16)
        if size == 0:
            return
        yield await reader.readexactly(size)
        await reader.readexactly(2)


def close(writer) -> None:
    try:
        writer.close()
    except (OSError, RuntimeError):
        pass


def tune_socket(writer, keepalive: bool = True) -> None:
    """Disable Nagle and enable TCP keepalive so dead Wi-Fi sockets are detected quickly."""
    sock = writer.get_extra_info("socket")
    if sock is None:
        return
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    if not keepalive:
        return
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        raw = getattr(sock, "_sock", sock)
        if hasattr(socket, "SIO_KEEPALIVE_VALS") and hasattr(raw, "ioctl"):
            # Windows: (on/off, idle_ms=15s, interval_ms=5s)
            raw.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 15000, 5000))
    except OSError:
        pass


class Gateway:
    def __init__(self, app_port: int, slate_file=None, hold=HOLD_SECONDS, slate_seconds=SLATE_SECONDS, give_up=GIVE_UP_SECONDS,
                 sleep=asyncio.sleep):
        self.app_port, self.slate_file, self.hold, self.slate_seconds, self.give_up = app_port, slate_file, hold, slate_seconds, give_up
        self.sleep = sleep
        self._slate: bytes | None = None

    def slate(self) -> bytes:
        """The app's slate file (MPEG-TS). If it's missing, the stream stays briefly silent but the connection stays open."""
        if not self._slate and self.slate_file:
            try:
                self._slate = Path(self.slate_file()).read_bytes()
            except (OSError, TypeError):
                self._slate = None
        return self._slate or b""

    async def connect(self):
        r, w = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", self.app_port), 3)
        tune_socket(w, keepalive=False)
        return r, w

    async def handle(self, reader, writer) -> None:
        tune_socket(writer, keepalive=True)
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
        except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            close(writer)
            return
        peer, here = writer.get_extra_info("peername"), writer.get_extra_info("sockname")
        out = rewrite_head(head, peer[0], here[0])
        try:
            if TUNER.match(head):
                await self.tuner(out, reader, writer)
            else:
                await self.forward(out, reader, writer)
        except (OSError, EOFError, asyncio.IncompleteReadError, ConnectionError):
            pass                                                # the client is gone
        finally:
            close(writer)

    # ---- normale Anfragen
    async def forward(self, head: bytes, reader, writer) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.hold
        while True:
            try:
                app_r, app_w = await self.connect()
                break
            except (OSError, asyncio.TimeoutError):
                if loop.time() >= deadline:
                    writer.write(BUSY % (len(DOWN_TEXT), DOWN_TEXT))
                    await writer.drain()
                    return
                await self.sleep(0.25)
        upload = asyncio.ensure_future(self.copy(reader, app_w))
        try:
            app_w.write(head)
            await app_w.drain()
            await self.copy(app_r, writer)
        finally:
            upload.cancel()
            await asyncio.gather(upload, return_exceptions=True)
            close(app_w)

    @staticmethod
    async def copy(src, dst) -> None:
        while True:
            data = await src.read(CHUNK)
            if not data:
                return
            dst.write(data)
            await dst.drain()

    # ---- Tuner-Strom
    async def open_stream(self, head: bytes):
        """-> (reader, writer, response head). An exception means: the app isn't there."""
        app_r, app_w = await self.connect()
        try:
            app_w.write(head)
            await app_w.drain()
            answer = await asyncio.wait_for(app_r.readuntil(b"\r\n\r\n"), ANSWER_SECONDS)
        except BaseException:
            close(app_w)
            raise
        return app_r, app_w, answer

    async def tuner(self, head: bytes, reader, writer) -> None:
        stream = asyncio.ensure_future(self._tuner(head, writer))
        gone = asyncio.ensure_future(reader.read(1))            # Plex closes: the app needs to know (tuner, ffmpeg)
        try:
            await asyncio.wait({stream, gone}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            gone.cancel()
            stream.cancel()
            await asyncio.gather(stream, return_exceptions=True)
        if stream.done() and not stream.cancelled() and stream.exception():
            raise stream.exception()

    async def _tuner(self, head: bytes, writer) -> None:
        loop = asyncio.get_running_loop()
        started, lost_at = False, None                          # started: Plex has the head; lost_at: since when the app is missing
        while True:
            attempt = asyncio.ensure_future(self.open_stream(head))
            try:
                while not attempt.done():
                    if started:                                 # the slate keeps playing while reconnecting
                        writer.write(self.slate())
                        await writer.drain()
                    await asyncio.wait({attempt}, timeout=self.slate_seconds if started else 0.2)
                app_r, app_w, answer = attempt.result()
            except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError):
                if not started:                                 # app is currently restarting: Plex should keep the stream anyway
                    log("app unreachable, sending slate")
                    writer.write(STREAM_HEAD)
                    started = True
                lost_at = lost_at if lost_at is not None else loop.time()
                if loop.time() - lost_at > self.give_up:
                    log("app stayed away, stream ended")
                    return
                writer.write(self.slate())
                await writer.drain()
                await self.sleep(self.slate_seconds)
                continue
            finally:
                attempt.cancel()
            try:
                if b" 200 " not in answer.split(b"\r\n", 1)[0] + b" ":
                    if not started:                             # e.g. 503 "all tuners busy": Plex needs to see that
                        writer.write(answer)
                        await self.copy(app_r, writer)
                    return
                if not started:
                    writer.write(STREAM_HEAD)
                    started = True
                if lost_at is not None:
                    log(f"app back after {loop.time() - lost_at:.1f} s")
                lost_at = None
                try:
                    async for chunk in body_chunks(app_r, b"chunked" in answer.lower()):
                        writer.write(chunk)
                        await writer.drain()
                except (asyncio.IncompleteReadError, ValueError, ConnectionError) as e:
                    if writer.is_closing():
                        raise ConnectionError("Plex ist weg") from e
                lost_at = loop.time()
                log("app stream lost, sending slate")
            finally:
                close(app_w)


def newest_slate(folder: Path):
    files = sorted(folder.glob("slate-v*.ts"))
    return files[-1] if files else None


async def serve(port: int, gateway: Gateway, host: str = "0.0.0.0"):
    return await asyncio.start_server(gateway.handle, host, port)


async def main() -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from app import logsetup
    from config import load_settings

    s = load_settings()
    logsetup.configure(s.data_dir / "logs", logsetup.clean({"level": s.log_level, "max_mb": s.log_max_mb, "files": s.log_files}),
                       main="gateway", errors=False)
    gateway = Gateway(s.app_port, lambda: newest_slate(s.data_dir / "slate"))
    server = await serve(s.port, gateway)
    log(f"port {s.port} -> app on {s.app_port}")
    # Windows' ProactorEventLoop only notices Ctrl+C when its I/O wait returns; with no timer
    # running, that wait has no timeout, so Ctrl+C can be stuck until the next connection - or
    # forever while idle. This cheap, frequent wakeup keeps it responsive.
    async def pump_for_ctrlc(interval: float = 0.25) -> None:
        while True:
            await asyncio.sleep(interval)
    asyncio.create_task(pump_for_ctrlc())
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
