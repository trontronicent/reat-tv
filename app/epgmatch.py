from __future__ import annotations

import re
from collections import defaultdict

from app.playlist import Channel
from app.xmltv import EpgChannel

PLUTO_ID_RE = re.compile(r"[0-9a-f]{24}")
BRACKETS_RE = re.compile(r"\([^)]*\)|\[[^\]]*\]")


def normalize(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _suffix(s: str) -> str:
    """Länderendung einer ID ('ZDF.de' -> 'de'), sonst ''."""
    if "." not in s:
        return ""
    tail = s.rsplit(".", 1)[1].lower()
    return tail if 2 <= len(tail) <= 3 and tail.isalpha() else ""


def match_pluto(channels: list[Channel], epg_channels: list[EpgChannel]) -> dict[str, str]:
    ids = {c.id for c in epg_channels}
    out: dict[str, str] = {}
    for ch in channels:
        for cand in PLUTO_ID_RE.findall(ch.url):
            if cand in ids:
                out[ch.id] = cand
                break
    return out


def _pick(cands: list[str] | None, base: str, cc: str, strict: bool) -> str | None:
    if not cands:
        return None
    uniq = sorted(set(cands))
    if strict and cc:
        uniq = [c for c in uniq if not _suffix(c) or _suffix(c) == cc]
    if len(uniq) == 1:
        return uniq[0]
    exact = [c for c in uniq if c == base]
    if len(exact) == 1:
        return exact[0]
    same = [c for c in uniq if cc and _suffix(c) == cc]
    return same[0] if len(same) == 1 else None


def match_epgshare(channels: list[Channel], epg_channels: list[EpgChannel], by: str = "auto") -> dict[str, str]:
    """`by`: "auto" (erst die ID, dann der Name), "tvg-id" oder "name"."""
    by_id: dict[str, list[str]] = defaultdict(list)
    by_name: dict[str, list[str]] = defaultdict(list)
    for c in epg_channels:
        by_id[normalize(c.id)].append(c.id)
        for n in c.names:
            key = normalize(BRACKETS_RE.sub("", n))
            if key:
                by_name[key].append(c.id)
    out: dict[str, str] = {}
    for ch in channels:
        base = ch.tvg_id.split("@")[0]
        cc = _suffix(base)
        picked = _pick(by_id.get(normalize(base)), base, cc, strict=False) if base and by != "name" else None
        if picked is None and by != "tvg-id":
            name_key = normalize(BRACKETS_RE.sub("", ch.name))
            if name_key:
                picked = _pick(by_name.get(name_key), base, cc, strict=True)
        if picked:
            out[ch.id] = picked
    return out


def match_labels(channels: list[Channel], labels: set[str]) -> dict[str, str]:
    """Sender eines Plugins: Es nennt unsere ID, die tvg-id oder den Namen."""
    ids = {ch.id: ch.id for ch in channels if ch.id in labels}
    rest = [ch for ch in channels if ch.id not in ids]
    return ids | match_epgshare(rest, [EpgChannel(x, (x,)) for x in labels if x not in ids])
