"""Vorposten: hält den öffentlichen Port, damit Plex einen Neustart der App übersteht.

    Handy, TV-Box, Plex --> Vorposten (Port 8200, alle Adressen) --> App (nur 127.0.0.1, Port 8201)

Bleibt bei Plex länger als etwa 10 s der Strom aus, gibt die Plex-App auf und der Server löscht die Sitzung; "Erneut
versuchen" fragt dann eine tote Sitzung an, nur ein neues Abstimmen im EPG hilft. Darum läuft dieser Prozess getrennt von
der App weiter: Reißt ein Tuner-Strom (`/auto/v<Nr>`) ab, bekommt Plex das Logo, bis die App wieder liefert. Mit echtem
Plex gemessen: gleiche Sitzung, kein Fehler, sauberer Wechsel aufs Logo und zurück.

Alle anderen Anfragen werden durchgereicht, jede auf ihrer eigenen Verbindung ("Connection: close"): So geht keine
Anfrage an den eingefügten Kopfzeilen vorbei. Die App erfährt über X-Reat-Client und X-Reat-Server, wer wo ankam
(`access.BehindGateway`); was ein Client unter diesen Namen selbst schickt, wird entfernt.

Nur Standardbibliothek und klein halten: Ein Neustart dieses Prozesses trifft Plex, er soll also selten nötig sein.
"""
from __future__ import annotations

import asyncio
import logging
import re
import sys
from pathlib import Path

CHUNK = 65536
HOLD_SECONDS = 15.0               # so lange wartet eine normale Anfrage auf die App, bevor sie 503 bekommt
SLATE_SECONDS = 2.0               # Laufzeit der Logo-Datei
GIVE_UP_SECONDS = 180.0           # so lange ohne App: Tuner-Strom aufgeben
ANSWER_SECONDS = 60.0             # länger braucht die App nicht bis zum Kopf der Antwort (Plex-Tuner wartet auf den ersten Block)
TUNER = re.compile(rb"^GET /auto/v\d+[^ ]* HTTP/1\.[01]\r\n")
DROP = re.compile(rb"^(connection|proxy-connection|keep-alive|x-reat-[a-z]+):", re.I)
STREAM_HEAD = (b"HTTP/1.1 200 OK\r\nContent-Type: video/mp2t\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n")
BUSY = b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s"
DOWN_TEXT = b"Reat TV startet gerade neu.\n"


log = logging.getLogger("gateway").info


def rewrite_head(head: bytes, client: str, server: str) -> bytes:
    """Anfragekopf für die App: Verbindung endet mit der Antwort, Adressen kommen von hier und nicht vom Client."""
    lines = head[:-4].split(b"\r\n")
    keep = [ln for ln in lines[1:] if not DROP.match(ln)]
    extra = [b"Connection: close", b"X-Reat-Client: " + client.encode(), b"X-Reat-Server: " + server.encode()]
    return b"\r\n".join([lines[0], *keep, *extra]) + b"\r\n\r\n"


async def body_chunks(reader, chunked: bool):
    """Nutzdaten der Antwort (uvicorn schickt Ströme chunked, Plex bekommt sie ohne)."""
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


class Gateway:
    def __init__(self, app_port: int, slate_file=None, hold=HOLD_SECONDS, slate_seconds=SLATE_SECONDS, give_up=GIVE_UP_SECONDS,
                 sleep=asyncio.sleep):
        self.app_port, self.slate_file, self.hold, self.slate_seconds, self.give_up = app_port, slate_file, hold, slate_seconds, give_up
        self.sleep = sleep
        self._slate: bytes | None = None

    def slate(self) -> bytes:
        """Logo-Datei der App (MPEG-TS). Fehlt sie, bleibt der Strom kurz still, die Verbindung aber offen."""
        if not self._slate and self.slate_file:
            try:
                self._slate = Path(self.slate_file()).read_bytes()
            except (OSError, TypeError):
                self._slate = None
        return self._slate or b""

    async def connect(self):
        return await asyncio.wait_for(asyncio.open_connection("127.0.0.1", self.app_port), 3)

    async def handle(self, reader, writer) -> None:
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
            pass                                                # der Client ist weg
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
        """-> (reader, writer, Antwortkopf). Eine Ausnahme heißt: die App ist nicht da."""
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
        gone = asyncio.ensure_future(reader.read(1))            # Plex schließt: die App muss es erfahren (Tuner, ffmpeg)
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
        started, lost_at = False, None                          # started: Plex hat den Kopf; lost_at: seit wann fehlt die App
        while True:
            attempt = asyncio.ensure_future(self.open_stream(head))
            try:
                while not attempt.done():
                    if started:                                 # Logo läuft, solange neu verbunden wird
                        writer.write(self.slate())
                        await writer.drain()
                    await asyncio.wait({attempt}, timeout=self.slate_seconds if started else 0.2)
                app_r, app_w, answer = attempt.result()
            except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError):
                if not started:                                 # App startet gerade neu: Plex soll den Strom trotzdem behalten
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
                    if not started:                             # z. B. 503 "Alle Tuner belegt": Plex muss das sehen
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
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
