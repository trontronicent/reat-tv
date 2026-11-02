from __future__ import annotations

import sqlite3
import threading
from dataclasses import replace
from pathlib import Path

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
"""

JOIN = "mapping m JOIN programme p ON p.source = m.source AND p.epg_id = m.epg_id"


def fill_stops(programmes: list[Programme]) -> list[Programme]:
    """Doppelte (Kanal, Start) entfernen; fehlendes Ende = Start der nächsten Sendung;
    ohne Ende oder mit Ende <= Start verwerfen."""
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

    def close(self) -> None:
        with self._lock:
            self._con.close()

    def _rows(self, sql: str, args: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._con.execute(sql, args).fetchall()

    def replace_source(self, source: str, mapping: dict[str, str], programmes: list[Programme]) -> None:
        """Daten einer Quelle atomar ersetzen. Bei Fehler bleibt alles wie vorher."""
        rows = fill_stops(programmes)
        with self._lock:
            c = self._con
            c.execute("BEGIN")
            try:
                c.execute("DELETE FROM mapping WHERE source = ?", (source,))
                c.execute("DELETE FROM programme WHERE source = ?", (source,))
                c.executemany("INSERT OR REPLACE INTO mapping VALUES (?, ?, ?)",
                              [(cid, source, eid) for cid, eid in mapping.items()])
                c.executemany("INSERT INTO programme VALUES (?, ?, ?, ?, ?, ?, ?)",
                              [(source, p.epg_id, p.start, p.stop, p.title, p.desc, p.category) for p in rows])
                c.execute("COMMIT")
            except Exception:
                c.execute("ROLLBACK")
                raise

    def coverage(self, source: str, lo: int, hi: int) -> dict[str, int]:
        """Sekunden in [lo, hi), die eine Quelle je Sender abdeckt."""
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
        """Fehler vermerken, ohne Anzahl und letzten Erfolg zu verlieren."""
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
            f"SELECT p.start, p.stop, p.title, p.desc, p.category FROM {JOIN} "
            "WHERE m.channel_id = ? AND p.stop > ? AND p.start < ? ORDER BY p.start", (cid, lo, hi))
        return [{"start": r[0], "stop": r[1], "title": r[2], "desc": r[3], "category": r[4]} for r in rows]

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
