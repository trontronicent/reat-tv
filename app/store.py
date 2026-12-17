from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path


class Store:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self._lock = threading.RLock()
        # fav_meta: channel data of the favorites, so they survive a playlist change
        # offline: channels whose last test failed: id -> {"t": unix time, "error": message}
        # plex_nums: fixed channel numbers for Plex (id -> number), never reassigned
        self._d: dict = {"favorites": [], "fav_meta": {}, "names": {}, "settings": {}, "defaults": {},
                         "overrides": {}, "offline": {}, "plex_nums": {}, "recordings": {}, "series": {}, "show_meta": {},
                         "fallbacks": {}}
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self._d.update(loaded)
            except (OSError, ValueError) as e:                  # broken: don't overwrite it on the next save
                logging.getLogger("store").error("%s unreadable, moved aside: %s", self.path, type(e).__name__)
                try:
                    os.replace(self.path, self.path.with_suffix(".defekt.json"))
                except OSError:
                    pass
        # stream properties of all tested channels: separate file, so store.json stays small
        self.info_path = self.path.with_name("stream_info.json")
        self._info: dict[str, dict] = {}
        if self.info_path.exists():
            try:
                loaded = json.loads(self.info_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self._info = loaded
            except (OSError, ValueError):
                pass

    def _save_info(self) -> None:
        tmp = self.info_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._info, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, self.info_path)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._d, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    # favorites
    def is_favorite(self, cid: str) -> bool:
        return cid in self._d["favorites"]

    def favorites(self) -> list[str]:
        with self._lock:
            return list(self._d["favorites"])

    def set_favorite(self, cid: str, on: bool, channel: dict | None = None) -> None:
        with self._lock:
            favs = self._d["favorites"]
            if on and cid not in favs:
                favs.append(cid)  # new favorites go to the end of the custom order
            elif not on and cid in favs:
                favs.remove(cid)
            if on and channel:
                self._d["fav_meta"][cid] = channel
            elif not on:
                self._d["fav_meta"].pop(cid, None)
            self._save()

    def favorite_channel(self, cid: str) -> dict | None:
        """Stored channel data of a favorite (even if the current playlist no longer knows it)."""
        meta = self._d["fav_meta"].get(cid)
        return dict(meta) if meta and cid in self._d["favorites"] else None

    def sync_favorites(self, current: dict[str, dict]) -> None:
        """Reconcile stored favorite data with the current playlist (logo, group, ...).
        Favorites missing there keep their old data."""
        with self._lock:
            changed = False
            for cid in self._d["favorites"]:
                if cid in current and self._d["fav_meta"].get(cid) != current[cid]:
                    self._d["fav_meta"][cid] = current[cid]
                    changed = True
            if changed:
                self._save()

    def move_favorite(self, old: str, new: str) -> None:
        """A favorite got a new id: its position, Plex number, and custom name move along with it."""
        with self._lock:
            favs = self._d["favorites"]
            if old not in favs or new in favs:
                return
            favs[favs.index(old)] = new
            self._d["fav_meta"].pop(old, None)
            for table in ("plex_nums", "names"):
                if old in self._d[table]:
                    self._d[table][new] = self._d[table].pop(old)
            self._save()

    def move_channel(self, old: str, new: str, meta: dict | None = None, new_name: str = "") -> dict:
        """The channel moved to a new address (new id): everything keyed to the old id follows - favorite position,
        Plex number, custom name, playback settings, series rules and recordings not started yet. Finished recordings
        keep the old id as history. -> counts of what moved."""
        moved = {"rules": 0, "recordings": 0}
        if not old or not new or old == new:
            return moved
        with self._lock:
            favs = self._d["favorites"]
            if old in favs:
                at = favs.index(old)
                favs[at] = new
                self._d["favorites"] = [c for i, c in enumerate(favs) if c != new or i == at]
            self._d["fav_meta"].pop(old, None)
            if meta and new in self._d["favorites"]:
                self._d["fav_meta"][new] = meta
            for table in ("plex_nums", "names", "overrides", "fallbacks"):
                if old in self._d[table]:
                    self._d[table][new] = self._d[table].pop(old)
            self._d["offline"].pop(old, None)
            for r in self._d["series"].values():
                if r.get("channel_id") == old:
                    r["channel_id"] = new
                    if new_name:
                        r["channel_name"] = new_name
                    r["skipped"] = [f"{new}:{s[len(old) + 1:]}" if s.startswith(old + ":") else s
                                    for s in r.get("skipped") or []]
                    moved["rules"] += 1
            for rec in self._d["recordings"].values():
                if rec.get("channel_id") == old and rec.get("status") in ("scheduled", "warming"):
                    rec["channel_id"] = new
                    if new_name:
                        rec["channel_name"] = new_name
                    moved["recordings"] += 1
            self._save()
        return moved

    def set_favorite_order(self, ids: list[str]) -> None:
        """Set a custom order. Favorites not listed are appended at the end,
        unknown or duplicate ids are ignored."""
        with self._lock:
            current = set(self._d["favorites"])
            ordered: list[str] = []
            for cid in ids:
                if cid in current and cid not in ordered:
                    ordered.append(cid)
            ordered += [c for c in self._d["favorites"] if c not in ordered]
            self._d["favorites"] = ordered
            self._save()

    # channel numbers for Plex: once assigned, they stay stable (Plex tracks channel and program by the number)
    def plex_numbers(self, cids: list[str]) -> dict[str, int]:
        """Numbers of the given channels; new channels get the next free number (in the order of the list)."""
        with self._lock:
            nums = self._d["plex_nums"]
            changed = False
            for cid in cids:
                if cid not in nums:
                    nums[cid] = max(nums.values(), default=0) + 1
                    changed = True
            if changed:
                self._save()
            return {cid: nums[cid] for cid in cids}

    # offline marker (result of the stream test; a success clears it again)
    def offline_info(self, cid: str) -> dict | None:
        return self._d["offline"].get(cid)

    def info_for(self, cid: str) -> dict | None:
        """Stream properties (resolution, bitrates, codecs) from the last successful test."""
        return self._info.get(cid)

    def set_stability(self, cid: str, stab: dict) -> None:
        """Update only the stability classification of a channel without discarding probe metadata."""
        with self._lock:
            info = dict(self._info.get(cid) or {})
            if info.get("stab") == stab:
                return
            info["stab"] = stab
            self._info[cid] = info
            if stab.get("cat") != "offline" and self._d["offline"].pop(cid, None) is not None:
                self._save()
            self._save_info()

    def set_checks(self, results: list[tuple]) -> None:
        """Apply test results (id, ok, error message[, properties]), with at most one save each.
        A success clears the offline marker; a failure drops stale properties."""
        with self._lock:
            changed = info_changed = False
            for cid, ok, error, *rest in results:
                info = rest[0] if rest else None
                if ok:
                    changed |= self._d["offline"].pop(cid, None) is not None
                    if info and self._info.get(cid) != info:
                        self._info[cid] = info
                        info_changed = True
                else:
                    self._d["offline"][cid] = {"t": int(time.time()), "error": error or ""}
                    changed = True
                    info_changed |= self._info.pop(cid, None) is not None
            if changed:
                self._save()
            if info_changed:
                self._save_info()

    # display names
    def display_name(self, cid: str, original: str) -> str:
        return self._d["names"].get(cid) or original

    def is_renamed(self, cid: str) -> bool:
        return cid in self._d["names"]

    def rename(self, cid: str, name: str) -> None:
        with self._lock:
            name = name.strip()
            if name:
                self._d["names"][cid] = name
            else:
                self._d["names"].pop(cid, None)
            self._save()

    # general settings
    def get_setting(self, key: str, default=None):
        return self._d["settings"].get(key, default)

    def set_setting(self, key: str, value) -> None:
        with self._lock:
            self._d["settings"][key] = value
            self._save()

    # playback (mode/encoder): global default + per-channel override
    def set_defaults(self, mode: str | None = None, encoder: str | None = None) -> None:
        with self._lock:
            if mode is not None:
                self._d["defaults"]["mode"] = mode
            if encoder is not None:
                self._d["defaults"]["encoder"] = encoder
            self._save()

    def set_channel_playback(self, cid: str, mode: str | None = None, encoder: str | None = None) -> None:
        with self._lock:
            ov = self._d["overrides"].setdefault(cid, {})
            if mode is not None:
                ov["mode"] = mode
            if encoder is not None:
                ov["encoder"] = encoder
            self._save()

    def clear_channel_playback(self, cid: str) -> None:
        with self._lock:
            self._d["overrides"].pop(cid, None)
            self._save()

    def get_playback(self, cid: str) -> dict:
        d, ov = self._d["defaults"], self._d["overrides"].get(cid, {})
        return {"mode": ov.get("mode") or d.get("mode") or "passthrough",
                "encoder": ov.get("encoder") or d.get("encoder")}

    # DVR recordings: id -> dict (see docs/superpowers/specs/2026-11-04-dvr-recording-design.md)
    def recordings(self) -> list[dict]:
        """Copies: changes go through update_recording (the series planner runs in a worker thread)."""
        with self._lock:
            return [dict(r) for r in self._d["recordings"].values()]

    def get_recording(self, rec_id: str) -> dict | None:
        with self._lock:
            rec = self._d["recordings"].get(rec_id)
            return dict(rec) if rec else None

    def add_recording(self, rec: dict) -> None:
        with self._lock:
            self._d["recordings"][rec["id"]] = dict(rec)
            self._save()

    def update_recording(self, rec_id: str, **fields) -> None:
        with self._lock:
            rec = self._d["recordings"].get(rec_id)
            if rec is not None:
                rec.update(fields)
                self._save()

    def remove_recording(self, rec_id: str) -> None:
        with self._lock:
            self._d["recordings"].pop(rec_id, None)
            self._save()

    # series rules: id -> dict (see app/series.py)
    def series_rules(self) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._d["series"].values()]

    def get_series(self, rule_id: str) -> dict | None:
        with self._lock:
            r = self._d["series"].get(rule_id)
            return dict(r) if r else None

    def add_series(self, rule: dict) -> None:
        with self._lock:
            self._d["series"][rule["id"]] = rule
            self._save()

    def update_series(self, rule_id: str, **fields) -> None:
        with self._lock:
            r = self._d["series"].get(rule_id)
            if r is not None:
                r.update(fields)
                self._save()

    def remove_series(self, rule_id: str) -> None:
        with self._lock:
            self._d["series"].pop(rule_id, None)
            self._save()

    # show metadata (posters, overview, year, genres) keyed by normalized show title
    def get_show_meta(self, key: str) -> dict | None:
        with self._lock:
            m = self._d.setdefault("show_meta", {}).get(key)
            return dict(m) if m else None

    def set_show_meta(self, key: str, meta: dict) -> None:
        with self._lock:
            self._d.setdefault("show_meta", {})[key] = meta
            self._save()

    def all_show_meta(self) -> dict[str, dict]:
        with self._lock:
            return {k: dict(v) for k, v in self._d.setdefault("show_meta", {}).items()}

    # per-channel fallback preferences: id -> {"order": [url, ...], "blocked": [url, ...]}
    def fallbacks_for(self, cid: str) -> dict:
        with self._lock:
            raw = self._d.setdefault("fallbacks", {}).get(cid)
            if not isinstance(raw, dict):
                return {"order": [], "blocked": []}
            return {"order": list(raw.get("order") or []), "blocked": list(raw.get("blocked") or [])}

    def set_fallbacks(self, cid: str, order: list[str], blocked: list[str]) -> dict:
        clean_order = list(dict.fromkeys(u.strip() for u in order if isinstance(u, str) and u.strip()))
        clean_blocked = list(dict.fromkeys(u.strip() for u in blocked if isinstance(u, str) and u.strip()))
        with self._lock:
            table = self._d.setdefault("fallbacks", {})
            if not clean_order and not clean_blocked:
                table.pop(cid, None)
            else:
                table[cid] = {"order": clean_order, "blocked": clean_blocked}
            self._save()
        return {"order": clean_order, "blocked": clean_blocked}
