"""Reat TV as a virtual network tuner (HDHomeRun protocol) for Plex Live TV & DVR.

Plex queries device info and the channel list over HTTP, fetches an MPEG-TS stream per channel, and gets the
program guide as XMLTV. The channel list is the favorites; PLEX_TAG follows each name.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import re
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator, Callable
from datetime import datetime, timezone

from app.playlist import Channel
from app.transcode import build_ts_cmd

log = logging.getLogger("plex")

PLEX_TAG = "[Reat TV]"
TUNERS = 3                       # concurrent streams we offer Plex
PREBUFFER_SECONDS = 8.0         # "light" mode: collect this long before the first output goes to Plex
PREBUFFER_BYTES = 24_000_000     # and never hold more than this in memory
FIRST_BYTES_TIMEOUT = 25.0       # a channel may take this long until the first byte
TS_CHUNK = 65536
XML_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")

TsStream = Callable[[Channel], AsyncIterator[bytes]]


def guide_name(name: str) -> str:
    """Channel name for Plex: with the suffix, but never doubled."""
    name = name.strip()
    return name if name.endswith(PLEX_TAG) else f"{name} {PLEX_TAG}"


def device_id(seed: str) -> str:
    """Stable 8-digit hex identifier of the virtual device (like a real HDHomeRun)."""
    return hashlib.sha1(seed.encode("utf-8")).hexdigest()[:8].upper()


def discover(base: str, dev_id: str) -> dict:
    return {"FriendlyName": "Reat TV", "Manufacturer": "Silicondust", "ModelNumber": "HDTC-2US",
            "FirmwareName": "hdhomeruntc_atsc", "FirmwareVersion": "20190621", "DeviceID": dev_id,
            "DeviceAuth": "reattv", "TunerCount": TUNERS, "BaseURL": base, "LineupURL": f"{base}/lineup.json"}


def device_xml(base: str, dev_id: str) -> str:
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<root xmlns="urn:schemas-upnp-org:device-1-0"><specVersion><major>1</major><minor>0</minor></specVersion>'
            f"<URLBase>{base}</URLBase><device><deviceType>urn:schemas-upnp-org:device:MediaServer:1</deviceType>"
            "<friendlyName>Reat TV</friendlyName><manufacturer>Silicondust</manufacturer>"
            f"<modelName>HDTC-2US</modelName><modelNumber>HDTC-2US</modelNumber><serialNumber/>"
            f"<UDN>uuid:{dev_id}</UDN></device></root>")


def lineup(rows: list[tuple[int, str]], base: str) -> list[dict]:
    """rows: (number, name) -> the tuner's channel lineup, sorted by number."""
    return [{"GuideNumber": str(n), "GuideName": guide_name(name), "URL": f"{base}/auto/v{n}", "HD": 1}
            for n, name in sorted(rows)]


def _clean(text: str) -> str:
    return XML_BAD.sub("", text or "")


def _xmltv_time(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y%m%d%H%M%S +0000")


def build_xmltv(channels: list[tuple[int, str, str]], programmes: dict[int, list[dict]]) -> bytes:
    """channels: (number, name, logo URL); programmes: number -> programs.
    Channel identifier = channel number; the first display name (the one Plex shows) is the name with the suffix."""
    tv = ET.Element("tv", {"generator-info-name": "Reat TV"})
    for n, name, logo in sorted(channels):
        ch = ET.SubElement(tv, "channel", {"id": str(n)})
        ET.SubElement(ch, "display-name").text = _clean(guide_name(name))
        if logo:
            ET.SubElement(ch, "icon", {"src": _clean(logo)})
    for n, _name, _logo in sorted(channels):
        for p in programmes.get(n, []):
            el = ET.SubElement(tv, "programme", {"start": _xmltv_time(p["start"]), "stop": _xmltv_time(p["stop"]),
                                                 "channel": str(n)})
            ET.SubElement(el, "title").text = _clean(p["title"])
            if p.get("desc"):
                ET.SubElement(el, "desc").text = _clean(p["desc"])
            if p.get("category"):
                ET.SubElement(el, "category").text = _clean(p["category"])
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(tv, encoding="utf-8")


def _drain_stderr(pipe, channel_name: str) -> None:
    """Forward non-empty ffmpeg stderr lines to the application log until the pipe closes."""
    try:
        for raw in iter(pipe.readline, b""):
            line = raw.decode("utf-8", errors="replace").strip()
            if line:
                log.warning("Plex ffmpeg (%s): %s", channel_name, line)
    except OSError:
        pass
    finally:
        with contextlib.suppress(OSError):
            pipe.close()


def ffmpeg_ts_stream(ffmpeg: str, encoder: str | Callable[[], str] = "nvenc", popen=subprocess.Popen, origin=None) -> TsStream:
    """Async generator that serves a channel's source as MPEG-TS via ffmpeg (without re-encoding).
    If it's closed (Plex disconnects), ffmpeg is terminated."""
    async def stream(ch: Channel, spec=None) -> AsyncIterator[bytes]:
        src_ch, src_spec = origin.acquire(ch, spec) if origin is not None else (ch, spec)
        proc = popen(build_ts_cmd(ffmpeg, src_ch, src_spec, encoder() if callable(encoder) else encoder),
                     stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        err_thread = threading.Thread(target=_drain_stderr, args=(proc.stderr, ch.name), daemon=True) if proc.stderr else None
        if err_thread:
            err_thread.start()
        try:
            while True:
                chunk = await asyncio.to_thread(proc.stdout.read1, TS_CHUNK)
                if not chunk:
                    return
                yield chunk
        finally:
            proc.kill()
            await asyncio.to_thread(proc.wait)
            if err_thread:
                await asyncio.to_thread(err_thread.join, 1.0)
    return stream


def window(now: float | None = None) -> tuple[int, int]:
    """Time range of the program data for XMLTV: one hour back, three days ahead."""
    t = int(now if now is not None else time.time())
    return t - 3600, t + 3 * 86400
