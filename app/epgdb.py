from __future__ import annotations

import sqlite3
import threading
from dataclasses import replace
from pathlib import Path

from app.episodes import Number, norm
from app.xmltv import Programme

SCHEMA = """
CREATE TABLE IF NOT EXISTS mapping(
    channel_id TEXT PRIMARY KEY, source TEXT NOT NULL, epg_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS programme(
    source TEXT NOT NULL, epg_id TEXT NOT NULL, start INTEGER NOT NULL, stop INTEGER NOT NULL,
    title TEXT NOT NULL, desc TEXT NOT NULL DEFAULT '', category TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS programme_idx ON programme(source, epg_id, start);
CREATE TABLE IF NOT EXISTS source_status(
    source TEXT PRIMARY KEY, ok INTEGER NOT NULL, checked INTEGER NOT NULL, ok_at INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '', channels INTEGER NOT NULL DEFAULT 0);
-- season/episode seen in any guide file for a series title + episode title; outlives the 2-day programme window
CREATE TABLE IF NOT EXISTS learned_episode(
    title TEXT NOT NULL, sub_title TEXT NOT NULL, season INTEGER, episode INTEGER NOT NULL, part INTEGER,
    seen INTEGER NOT NULL, PRIMARY KEY (title, sub_title));
"""
# columns added after the first release: (name, type); existing databases get them via ALTER TABLE
PROGRAMME_EXTRA = (("sub_title", "TEXT NOT NULL DEFAULT ''"), ("season", "INTEGER"), ("episode", "INTEGER"),
                   ("part", "INTEGER"), ("repeat", "INTEGER NOT NULL DEFAULT 0"), ("icon", "TEXT NOT NULL DEFAULT ''"),
                   ("year", "TEXT NOT NULL DEFAULT ''"))
PROGRAMME_COLS = ("source", "epg_id", "start", "stop", "title", "desc", "category", *(c for c, _ in PROGRAMME_EXTRA))
LEARN_KEEP = 400 * 86400      # forget learned numbers not seen for this long

JOIN = "mapping m JOIN programme p ON p.source = m.source AND p.epg_id = m.epg_id"


def fill_stops(programmes: list[Programme]) -> list[Programme]:
    """Remove duplicate (channel, start); missing end = start of the next programme;
    discard if there's no end or end <= start."""
    seen: set[tuple[str, int]] = set()
    uniq: list[Programme] = []
    for p in sorted(programmes, key=lambda p: (p.epg_id, p.start)):
        key = (p.epg_id, p.start)
        if key not in seen:
            seen.add(key)
            uniq.append(p)
    out: list[Programme] = []
    for i, p in enumerate(uniq):
        stop = p.stop
        if stop is None and i + 1 < len(uniq) and uniq[i + 1].epg_id == p.epg_id:
            stop = uniq[i + 1].start
        if stop is not None and stop > p.start:
            out.append(replace(p, stop=stop))
    return out


class EpgDb:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._con = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        with self._lock:
            self._con.executescript(SCHEMA)
            have = {r[1] for r in self._con.execute("PRAGMA table_info(programme)")}
            for col, typ in PROGRAMME_EXTRA:
                if col not in have:
                    self._con.execute(f"ALTER TABLE programme ADD COLUMN {col} {typ}")

    def close(self) -> None:
        with self._lock:
            self._con.close()

    def _rows(self, sql: str, args: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._con.execute(sql, args).fetchall()

    def replace_source(self, source: str, mapping: dict[str, str], programmes: list[Programme]) -> None:
        """Atomically replace a source's data. On error everything stays as before."""
        rows = fill_stops(programmes)
        with self._lock:
            c = self._con
            c.execute("BEGIN")
            try:
                c.execute("DELETE FROM mapping WHERE source = ?", (source,))
                c.execute("DELETE FROM programme WHERE source = ?", (source,))
                c.executemany("INSERT OR REPLACE INTO mapping VALUES (?, ?, ?)",
                              [(cid, source, eid) for cid, eid in mapping.items()])
                c.executemany(f"INSERT INTO programme({','.join(PROGRAMME_COLS)}) VALUES ({','.join('?' * len(PROGRAMME_COLS))})",
                              [(source, p.epg_id, p.start, p.stop, p.title, p.desc, p.category, p.sub_title,
                                p.season, p.episode, p.part, int(p.repeat), p.icon, p.year) for p in rows])
                c.execute("COMMIT")
            except Exception:
                c.execute("ROLLBACK")
                raise

    def coverage(self, source: str, lo: int, hi: int) -> dict[str, int]:
        """Seconds in [lo, hi) that a source covers, per channel."""
        return dict(self._rows(
            f"SELECT m.channel_id, SUM(MIN(p.stop, ?) - MAX(p.start, ?)) FROM {JOIN} "
            "WHERE m.source = ? AND p.stop > ? AND p.start < ? GROUP BY m.channel_id", (hi, lo, source, lo, hi)))

    def prune_sources(self, keep: set[str]) -> None:
        marks = ",".join("?" * len(keep))
        with self._lock:
            for table in ("mapping", "programme", "source_status"):
                self._con.execute(f"DELETE FROM {table} WHERE source NOT IN ({marks})", tuple(keep))

    def set_status(self, source: str, ok: bool, message: str, channels: int, checked: int) -> None:
        with self._lock:
            self._con.execute(
                "INSERT OR REPLACE INTO source_status(source, ok, checked, ok_at, message, channels) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (source, int(ok), checked, checked if ok else 0, message, channels))

    def set_failed(self, source: str, message: str, checked: int) -> None:
        """Record an error without losing the count and last success."""
        with self._lock:
            self._con.execute(
                "INSERT INTO source_status(source, ok, checked, ok_at, message, channels) VALUES (?, 0, ?, 0, ?, 0) "
                "ON CONFLICT(source) DO UPDATE SET ok = 0, checked = excluded.checked, message = excluded.message",
                (source, checked, message))

    def status(self) -> dict:
        rows = self._rows("SELECT source, ok, checked, ok_at, message, channels FROM source_status ORDER BY source")
        mapped = self._rows("SELECT COUNT(*) FROM mapping")[0][0]
        updated = max((r[3] for r in rows), default=0)
        return {"updated": updated or None, "mapped": mapped,
                "sources": [{"source": r[0], "ok": bool(r[1]), "checked": r[2], "message": r[4], "channels": r[5]}
                            for r in rows]}

    def now_next(self, now: int, horizon: int = 6 * 3600) -> dict:
        rows = self._rows(
            f"SELECT m.channel_id, p.start, p.stop, p.title FROM {JOIN} "
            "WHERE p.stop > ? AND p.start < ? ORDER BY m.channel_id, p.start", (now, now + horizon))
        out: dict[str, dict] = {}
        for cid, start, stop, title in rows:
            e = out.setdefault(cid, {"now": None, "next": None})
            if e["now"] is None and start <= now < stop:
                e["now"] = {"title": title, "start": start, "stop": stop}
            elif e["now"] is not None and e["next"] is None and start >= e["now"]["stop"]:
                e["next"] = {"title": title, "start": start}
        return {cid: e for cid, e in out.items() if e["now"]}

    def channel_programmes(self, cid: str, lo: int, hi: int) -> list[dict]:
        rows = self._rows(
            f"SELECT p.start, p.stop, p.title, p.desc, p.category, p.sub_title, p.season, p.episode, p.part, "
            f"p.repeat, p.icon, p.year FROM {JOIN} "
            "WHERE m.channel_id = ? AND p.stop > ? AND p.start < ? ORDER BY p.start", (cid, lo, hi))
        return [{"start": r[0], "stop": r[1], "title": r[2], "desc": r[3], "category": r[4], "sub_title": r[5],
                 "season": r[6], "episode": r[7], "part": r[8], "repeat": bool(r[9]), "icon": r[10], "year": r[11]}
                for r in rows]

    def programmes_in_window(self, lo: int, hi: int) -> list[dict]:
        rows = self._rows(
            f"SELECT m.channel_id, p.start, p.stop, p.title, p.desc, p.category, p.sub_title, p.season, p.episode, p.part, "
            f"p.repeat, p.icon, p.year FROM {JOIN} "
            "WHERE p.stop > ? AND p.start < ? ORDER BY p.start", (lo, hi))
        return [{"channel_id": r[0], "start": r[1], "stop": r[2], "title": r[3], "desc": r[4], "category": r[5],
                 "sub_title": r[6], "season": r[7], "episode": r[8], "part": r[9], "repeat": bool(r[10]),
                 "icon": r[11], "year": r[12]}
                for r in rows]

    def learn(self, items: list[tuple[str, str, Number]], now: int) -> None:
        """Remember season/episode per (series title, episode title) from a guide file."""
        rows = {}
        for title, sub, num in items:
            t, s = norm(title), norm(sub)
            if t and s and num.episode is not None:
                rows[(t, s)] = (t, s, num.season, num.episode, num.part, now)
        if not rows:
            return
        with self._lock:
            self._con.executemany("INSERT OR REPLACE INTO learned_episode VALUES (?, ?, ?, ?, ?, ?)", list(rows.values()))
            self._con.execute("DELETE FROM learned_episode WHERE seen < ?", (now - LEARN_KEEP,))

    def learned(self, title: str, sub_title: str) -> Number | None:
        r = self._rows("SELECT season, episode, part FROM learned_episode WHERE title = ? AND sub_title = ?",
                       (norm(title), norm(sub_title)))
        return Number(r[0][0], r[0][1], r[0][2], "learned") if r else None

    def guide(self, ids: list[str], lo: int, hi: int) -> dict[str, list[dict]]:
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        rows = self._rows(
            f"SELECT m.channel_id, p.start, p.stop, p.title FROM {JOIN} "
            f"WHERE m.channel_id IN ({marks}) AND p.stop > ? AND p.start < ? ORDER BY m.channel_id, p.start",
            (*ids, lo, hi))
        out: dict[str, list[dict]] = {}
        for cid, start, stop, title in rows:
            out.setdefault(cid, []).append({"start": start, "stop": stop, "title": title})
        return out
