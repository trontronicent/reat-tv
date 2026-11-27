"""Episode identity: which season/episode a programme is, and keys that tell two airings of the same episode apart.

Layers, most reliable first (`source` says which one gave the number):
- "epg":     the guide's <episode-num> ("S2 E5", "S1 E3/10", "E12", "S2 E20 P1/2", xmltv_ns "1.4." which is 0-based)
- "text":    patterns in the sub-title, title or description ("Staffel 3, Folge 7", "S03E07", "3x07", "Folge 12")
- "learned": numbers seen in any EPG file for the same title + sub-title (sister channel, repeat, CH copy of a DE show)
- external lookups (app/episodelookup.py) label an episode but never decide that it is a duplicate.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

ONSCREEN_RE = re.compile(r"^\s*(?:S\s*(\d{1,3}))?\s*(?:E\s*(\d{1,5}))?(?:\s*/\s*\d+)?(?:\s*P\s*(\d{1,2})\s*/\s*\d+)?\s*$", re.I)
PLAIN_NUM_RE = re.compile(r"^\s*(\d{1,4})\s*$")
TEXT_PATTERNS = [   # (regex, has season) - first hit wins; "Teil 1/2" is a part, never an episode
    (re.compile(r"\bS(?:taffel)?\s*(\d{1,3})\s*[,/.]?\s*(?:E|Ep\.?|Folge|Episode)\s*(\d{1,4})\b", re.I), True),
    (re.compile(r"\bStaffel\s+(\d{1,3})\s*[,:/-]?\s*(?:Folge|Episode|Ep\.?)\s+(\d{1,4})\b", re.I), True),
    (re.compile(r"\b(?:Season|Saison|Stagione|Temporada)\s+(\d{1,3})\s*[,:/-]?\s*(?:Episode|[ée]pisode|Episodio|Ep\.?)\s+(\d{1,4})\b", re.I), True),
    (re.compile(r"(?<![\d/.:])(\d{1,2})x(\d{2,3})(?![\d/])"), True),
    (re.compile(r"\b(?:Folge|Episode|[ée]pisode|Episodio)\s+(\d{1,5})\b(?!\s*/)", re.I), False),
]
PART_RE = re.compile(r"\s*\((\d{1,2})\)\s*$|\s*[-–:]?\s*Teil\s+(\d{1,2})\s*$", re.I)
GENERIC_SUBTITLES = {"", "folge", "episode", "teil", "neu", "new", "live", "wiederholung", "tba", "tbd", "n/a"}


@dataclass(frozen=True)
class Number:
    season: int | None
    episode: int | None
    part: int | None = None
    source: str = ""

    @property
    def label(self) -> str:
        """'S03E07', 'E4123' (no season), 'S03' (no episode); a part becomes ' (Teil 2)'."""
        s = (f"S{self.season:02d}" if self.season is not None else "") + (f"E{self.episode:02d}" if self.episode is not None else "")
        return s + (f" (Teil {self.part})" if self.part else "")

    @property
    def complete(self) -> bool:
        return self.episode is not None


def norm(s: str) -> str:
    return re.sub(r"[^0-9a-zäöüßàâçéèêëîïôûùüÿñæœ]+", "", (s or "").lower())


def parse_onscreen(text: str) -> Number | None:
    m = ONSCREEN_RE.match(text or "")
    if m and (m.group(1) or m.group(2)):
        return Number(_int(m.group(1)), _int(m.group(2)), _int(m.group(3)), "epg")
    m = PLAIN_NUM_RE.match(text or "")          # UK "onscreen 12": a bare episode number
    if m:
        return Number(None, int(m.group(1)), None, "epg")
    return None


def parse_xmltv_ns(text: str) -> Number | None:
    """'season.episode.part', each 0-based and optionally '/total': '1.4.' -> S02E05, '.6.' -> E07, '2..' -> S03."""
    parts = (text or "").replace(" ", "").split(".")
    if len(parts) < 2:
        return None

    def one(p: str) -> int | None:
        p = p.split("/")[0]
        return int(p) + 1 if p.isdigit() else None

    season, episode = one(parts[0]), one(parts[1])
    part = one(parts[2]) if len(parts) > 2 else None
    if season is None and episode is None:
        return None
    return Number(season, episode, part, "epg")


def parse_episode_num(system: str, text: str) -> Number | None:
    system = (system or "").lower()
    if system == "xmltv_ns":
        return parse_xmltv_ns(text)
    if system in ("onscreen", "common", ""):
        return parse_onscreen(text)
    return None


def best(*numbers: Number | None) -> Number | None:
    """The most complete of several numbers (season+episode beats episode beats season)."""
    cands = [n for n in numbers if n is not None]
    if not cands:
        return None
    return max(cands, key=lambda n: (n.episode is not None, n.season is not None))


def from_text(*texts: str) -> Number | None:
    for text in texts:
        if not text:
            continue
        for rx, with_season in TEXT_PATTERNS:
            m = rx.search(text)
            if m:
                if with_season:
                    return Number(int(m.group(1)), int(m.group(2)), None, "text")
                return Number(None, int(m.group(1)), None, "text")
    return None


def split_part(sub_title: str) -> tuple[str, int | None]:
    """'Allein (2)' -> ('Allein', 2); 'Doppelt - Teil 1' -> ('Doppelt', 1)."""
    m = PART_RE.search(sub_title or "")
    if not m:
        return sub_title, None
    return sub_title[:m.start()], int(m.group(1) or m.group(2))


def subtitle_key(title: str, sub_title: str) -> str:
    """The normalized episode title, or '' when it can't tell episodes apart (empty, generic, the series title)."""
    s = norm(sub_title)
    if s in GENERIC_SUBTITLES or s == norm(title) or len(s) < 3:
        return ""
    return s


def desc_key(desc: str) -> str:
    s = norm(desc)[:200]
    return hashlib.sha1(s.encode()).hexdigest()[:16] if len(s) >= 40 else ""


def identities(title: str, sub_title: str, desc: str, number: Number | None, *, desc_ok: bool = True) -> set[str]:
    """Keys under which this episode is known; two airings with a shared key are the same episode.
    `desc_ok` is False when the description doesn't tell episodes apart (the same synopsis on every episode)."""
    keys = set()
    # parts of a double episode often share the episode title (and description): keep them apart
    part = f":p{number.part}" if number is not None and number.part else ""
    if number is not None and number.episode is not None:
        keys.add(f"num:{number.season if number.season is not None else '-'}:{number.episode}:{number.part or 0}")
    if sk := subtitle_key(title, sub_title):
        keys.add(f"sub:{sk}{part}")
    if desc_ok and (dk := desc_key(desc)):
        keys.add(f"desc:{dk}{part}")
    return keys


def strong(keys: set[str]) -> bool:
    """Evidence good enough to skip an airing as already recorded: a number from the guide/text/learned table or an
    exact episode title. A description hash alone only labels."""
    return any(k.startswith(("num:", "sub:")) for k in keys)


def _int(s: str | None) -> int | None:
    return int(s) if s else None
