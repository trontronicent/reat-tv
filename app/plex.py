"""Reat TV als virtueller Netzwerk-Tuner (HDHomeRun-Protokoll) für Plex Live TV & DVR.

Plex fragt Geräteinfo und Senderliste per HTTP ab, holt pro Sender einen MPEG-TS-Stream und bekommt das
Programm als XMLTV. Die Senderliste sind die Favoriten; hinter jedem Namen steht PLEX_TAG.
"""
from __future__ import annotations

import asyncio
import hashlib
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator, Callable
from datetime import datetime, timezone

from app.playlist import Channel
from app.transcode import build_ts_cmd

PLEX_TAG = "[Reat TV]"
TUNERS = 3                       # gleichzeitige Streams, die wir Plex anbieten
PREBUFFER_SECONDS = 8.0         # Modus "leicht": so lange sammeln, bevor die erste Ausgabe an Plex geht
PREBUFFER_BYTES = 24_000_000     # und nie mehr als das im Speicher halten
FIRST_BYTES_TIMEOUT = 25.0       # so lange darf ein Sender bis zum ersten Byte brauchen
TS_CHUNK = 65536
XML_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")

TsStream = Callable[[Channel], AsyncIterator[bytes]]


def guide_name(name: str) -> str:
    """Sendername für Plex: mit Anhang, aber nie doppelt."""
    name = name.strip()
    return name if name.endswith(PLEX_TAG) else f"{name} {PLEX_TAG}"


def device_id(seed: str) -> str:
    """Stabile 8-stellige Hex-Kennung des virtuellen Geräts (wie bei einem echten HDHomeRun)."""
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
    """rows: (Nummer, Name) -> Sendeliste des Tuners, nach Nummer sortiert."""
    return [{"GuideNumber": str(n), "GuideName": guide_name(name), "URL": f"{base}/auto/v{n}", "HD": 1}
            for n, name in sorted(rows)]


def _clean(text: str) -> str:
    return XML_BAD.sub("", text or "")


def _xmltv_time(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y%m%d%H%M%S +0000")


def build_xmltv(channels: list[tuple[int, str, str]], programmes: dict[int, list[dict]]) -> bytes:
    """channels: (Nummer, Name, Logo-URL); programmes: Nummer -> Sendungen.
    Kennung des Senders = Sendernummer; der erste Anzeigename (den Plex zeigt) ist der Name mit Anhang."""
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


def ffmpeg_ts_stream(ffmpeg: str, encoder: str | Callable[[], str] = "nvenc") -> TsStream:
    """Async-Generator, der die Quelle eines Senders mit ffmpeg (ohne Neukodieren) als MPEG-TS liefert.
    Wird er geschlossen (Plex trennt), wird ffmpeg beendet."""
    async def stream(ch: Channel, spec=None) -> AsyncIterator[bytes]:
        proc = subprocess.Popen(build_ts_cmd(ffmpeg, ch, spec, encoder() if callable(encoder) else encoder), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            while True:
                chunk = await asyncio.to_thread(proc.stdout.read1, TS_CHUNK)
                if not chunk:
                    return
                yield chunk
        finally:
            proc.kill()
            await asyncio.to_thread(proc.wait)
    return stream


def window(now: float | None = None) -> tuple[int, int]:
    """Zeitraum der Programmdaten für XMLTV: eine Stunde zurück, drei Tage voraus."""
    t = int(now if now is not None else time.time())
    return t - 3600, t + 3 * 86400
