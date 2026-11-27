from __future__ import annotations

import re
from collections import defaultdict

from app.playlist import Channel
from app.xmltv import EpgChannel

PLUTO_ID_RE = re.compile(r"[0-9a-f]{24}")
BRACKETS_RE = re.compile(r"\([^)]*\)|\[[^\]]*\]")
# Quality tokens: in a playlist "UHD"/"4K" only describe the stream ("3+ UHD" is 3+). In the EPG they name a channel of
# its own ("CANAL+ UHD", "Sky Sport UHD": other programme), so the EPG side keeps them, otherwise "CANAL+" and
# "CANAL+ UHD" would share a key and neither could be picked.
QUALITY_RE = re.compile(r"(?i)(?:\b(?:f?hd|uhd|sd|4k)\b|(?<=[a-z0-9])(?:f?hd|uhd|sd)(?=\.|$))")
EPG_QUALITY_RE = re.compile(r"(?i)(?:\b(?:f?hd|sd)\b|(?<=[a-z0-9])(?<!u)(?:f?hd|sd)(?=\.|$))")
ALIASES = {
    "orfiii": "orf3",
    "srf2": "srfzwei",
    "rtlnitro": "nitro",
    "nickelodeon": "nick",
}


def normalize(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _suffix(s: str) -> str:
    """Country suffix of an ID ('ZDF.de' -> 'de', 'Syfy.HD.us2' -> 'us'), otherwise ''."""
    if "." not in s:
        return ""
    tail = s.rsplit(".", 1)[1].lower().rstrip("0123456789")
    return tail if 2 <= len(tail) <= 3 and tail.isalpha() else ""


def _strip_suffix(s: str) -> str:
    return s.rsplit(".", 1)[0] if _suffix(s) else s


def _canon(s: str, quality=QUALITY_RE) -> str:
    key = normalize(quality.sub("", BRACKETS_RE.sub("", s)))
    return ALIASES.get(key, key)


def match_pluto(channels: list[Channel], epg_channels: list[EpgChannel]) -> dict[str, str]:
    ids = {c.id for c in epg_channels}
    out: dict[str, str] = {}
    for ch in channels:
        for cand in PLUTO_ID_RE.findall(ch.url):
            if cand in ids:
                out[ch.id] = cand
                break
    return out


def _pick(cands: list[str] | None, base: str, cc: str, strict: bool, feed: str = "") -> str | None:
    if not cands:
        return None
    uniq = sorted(set(cands))
    if strict and cc:
        uniq = [c for c in uniq if not _suffix(c) or _suffix(c) == cc]
    if len(uniq) > 1 and feed in ("east", "west", "pacific"):
        if feed == "east":
            filt = [c for c in uniq if "pacific" not in c.lower() and "west" not in c.lower()]
        else:
            filt = [c for c in uniq if "pacific" in c.lower() or "west" in c.lower()]
        if filt:
            uniq = filt
    if len(uniq) == 1:
        return uniq[0]
    exact = [c for c in uniq if c == base]
    if len(exact) == 1:
        return exact[0]
    same = [c for c in uniq if cc and _suffix(c) == cc]
    return same[0] if len(same) == 1 else None


def match_epgshare(channels: list[Channel], epg_channels: list[EpgChannel], by: str = "auto") -> dict[str, str]:
    """`by`: "auto" (ID first, then name), "tvg-id" or "name"."""
    by_id: dict[str, list[str]] = defaultdict(list)
    by_name: dict[str, list[str]] = defaultdict(list)
    by_canon: dict[str, list[str]] = defaultdict(list)
    for c in epg_channels:
        by_id[normalize(c.id)].append(c.id)
        if stem := _canon(_strip_suffix(c.id), EPG_QUALITY_RE):
            by_canon[stem].append(c.id)
        for n in c.names:
            key = normalize(BRACKETS_RE.sub("", n))
            if key:
                by_name[key].append(c.id)
            if ck := _canon(n, EPG_QUALITY_RE):
                by_canon[ck].append(c.id)
    out: dict[str, str] = {}
    for ch in channels:
        base, _, feed = ch.tvg_id.partition("@")
        feed = feed.lower()
        cc = _suffix(base)
        picked = _pick(by_id.get(normalize(base)), base, cc, strict=False, feed=feed) if base and by != "name" else None
        if picked is None and by != "tvg-id":
            name_key = normalize(BRACKETS_RE.sub("", ch.name))
            if name_key:
                picked = _pick(by_name.get(name_key), base, cc, strict=True, feed=feed)
        if picked is None and base and by != "name":
            if ck := _canon(_strip_suffix(base)):
                picked = _pick(by_canon.get(ck), base, cc, strict=True, feed=feed)
        if picked is None and by != "tvg-id":
            if ck := _canon(ch.name):
                picked = _pick(by_canon.get(ck), base, cc, strict=True, feed=feed)
        if picked:
            out[ch.id] = picked
    return out


def match_labels(channels: list[Channel], labels: set[str]) -> dict[str, str]:
    """Channels of a plugin: it names our id, the tvg-id, or the name."""
    ids = {ch.id: ch.id for ch in channels if ch.id in labels}
    rest = [ch for ch in channels if ch.id not in ids]
    return ids | match_epgshare(rest, [EpgChannel(x, (x,)) for x in labels if x not in ids])
