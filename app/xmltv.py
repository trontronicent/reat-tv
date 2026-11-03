from __future__ import annotations

import gzip
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

TIME_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})(\d{2})?(\d{2})?(\d{2})?\s*([+-]\d{4})?$")


@dataclass(frozen=True)
class EpgChannel:
    id: str
    names: tuple[str, ...]


@dataclass(frozen=True)
class Programme:
    epg_id: str
    start: int
    stop: int | None
    title: str
    desc: str = ""
    category: str = ""


def parse_xmltv_time(s: str) -> int | None:
    """XMLTV time ('20261030040000 +0200') as Unix seconds UTC; without a zone UTC applies."""
    m = TIME_RE.match((s or "").strip())
    if not m:
        return None
    y, mo, d, h, mi, se, tz = m.groups()
    try:
        dt = datetime(int(y), int(mo), int(d), int(h or 0), int(mi or 0), int(se or 0), tzinfo=timezone.utc)
    except ValueError:
        return None
    offset = 0
    if tz:
        offset = (1 if tz[0] == "+" else -1) * (int(tz[1:3]) * 3600 + int(tz[3:5]) * 60)
    return int(dt.timestamp()) - offset


def _open(path):
    p = Path(path)
    with open(p, "rb") as f:
        gz = f.read(2) == b"\x1f\x8b"
    return gzip.open(p, "rb") if gz else open(p, "rb")


def _text(el: ET.Element, tag: str) -> str:
    child = el.find(tag)
    return (child.text or "").strip() if child is not None else ""


def read_channels(path) -> list[EpgChannel]:
    """All <channel> elements. Programmes are discarded immediately (memory)."""
    out: list[EpgChannel] = []
    with _open(path) as f:
        for _event, el in ET.iterparse(f, events=("end",)):
            if el.tag == "channel":
                names = tuple(t for t in ((n.text or "").strip() for n in el.findall("display-name")) if t)
                out.append(EpgChannel(el.get("id", ""), names))
                el.clear()
            elif el.tag == "programme":
                el.clear()
    return out


def read_programmes(path, wanted: set[str], lo: int, hi: int) -> Iterator[Programme]:
    """Programmes of the channels in `wanted` that touch the window [lo, hi). End can be None."""
    with _open(path) as f:
        for _event, el in ET.iterparse(f, events=("end",)):
            if el.tag != "programme":
                continue
            cid = el.get("channel", "")
            if cid in wanted:
                start = parse_xmltv_time(el.get("start", ""))
                stop = parse_xmltv_time(el.get("stop", ""))
                title = _text(el, "title")
                if title and start is not None and start < hi and (stop is None or stop > lo):
                    yield Programme(cid, start, stop, title, _text(el, "desc"), _text(el, "category"))
            el.clear()
