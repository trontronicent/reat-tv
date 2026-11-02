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
        # fav_meta: Sender-Daten der Favoriten, damit sie einen Playlist-Wechsel überleben
        # offline: Sender, deren letzter Test fehlschlug: Id -> {"t": Unix-Zeit, "error": Meldung}
        # plex_nums: feste Sendernummern für Plex (Id -> Nummer), werden nie neu vergeben
        self._d: dict = {"favorites": [], "fav_meta": {}, "names": {}, "settings": {}, "defaults": {},
                         "overrides": {}, "offline": {}, "plex_nums": {}}
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self._d.update(loaded)
            except (OSError, ValueError) as e:                  # kaputt: nicht beim nächsten Speichern überschreiben
                logging.getLogger("store").error("%s unreadable, moved aside: %s", self.path, type(e).__name__)
                try:
                    os.replace(self.path, self.path.with_suffix(".defekt.json"))
                except OSError:
                    pass
        # Stream-Eigenschaften aller getesteten Sender: eigene Datei, damit store.json klein bleibt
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

    # Favoriten
    def is_favorite(self, cid: str) -> bool:
        return cid in self._d["favorites"]

    def favorites(self) -> list[str]:
        return list(self._d["favorites"])

    def set_favorite(self, cid: str, on: bool, channel: dict | None = None) -> None:
        with self._lock:
            favs = self._d["favorites"]
            if on and cid not in favs:
                favs.append(cid)  # neue Favoriten kommen ans Ende der eigenen Reihenfolge
            elif not on and cid in favs:
                favs.remove(cid)
            if on and channel:
                self._d["fav_meta"][cid] = channel
            elif not on:
                self._d["fav_meta"].pop(cid, None)
            self._save()

    def favorite_channel(self, cid: str) -> dict | None:
        """Gespeicherte Sender-Daten eines Favoriten (auch wenn die aktuelle Playlist ihn nicht mehr kennt)."""
        meta = self._d["fav_meta"].get(cid)
        return dict(meta) if meta and cid in self._d["favorites"] else None

    def sync_favorites(self, current: dict[str, dict]) -> None:
        """Gespeicherte Daten der Favoriten mit der aktuellen Playlist abgleichen (Logo, Gruppe …).
        Favoriten, die dort fehlen, behalten ihre alten Daten."""
        with self._lock:
            changed = False
            for cid in self._d["favorites"]:
                if cid in current and self._d["fav_meta"].get(cid) != current[cid]:
                    self._d["fav_meta"][cid] = current[cid]
                    changed = True
            if changed:
                self._save()

    def move_favorite(self, old: str, new: str) -> None:
        """Ein Favorit hat eine neue ID bekommen: Platz, Plex-Nummer und eigener Name ziehen mit um."""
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

    def set_favorite_order(self, ids: list[str]) -> None:
        """Eigene Reihenfolge setzen. Nicht genannte Favoriten werden hinten angehängt,
        unbekannte oder doppelte IDs ignoriert."""
        with self._lock:
            current = set(self._d["favorites"])
            ordered: list[str] = []
            for cid in ids:
                if cid in current and cid not in ordered:
                    ordered.append(cid)
            ordered += [c for c in self._d["favorites"] if c not in ordered]
            self._d["favorites"] = ordered
            self._save()

    # Sendernummern für Plex: einmal vergeben, bleiben sie stabil (Plex merkt sich Sender und Programm über die Nummer)
    def plex_numbers(self, cids: list[str]) -> dict[str, int]:
        """Nummern der genannten Sender; neue Sender bekommen die nächste freie Nummer (in der Reihenfolge der Liste)."""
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

    # Offline-Markierung (Ergebnis des Stream-Tests; ein Erfolg hebt sie wieder auf)
    def offline_info(self, cid: str) -> dict | None:
        return self._d["offline"].get(cid)

    def info_for(self, cid: str) -> dict | None:
        """Eigenschaften des Streams (Auflösung, Bitraten, Codecs) aus dem letzten erfolgreichen Test."""
        return self._info.get(cid)

    def set_checks(self, results: list[tuple]) -> None:
        """Testergebnisse (Id, ok, Fehlermeldung[, Eigenschaften]) übernehmen, mit je einem Speichern.
        Ein Erfolg hebt die Offline-Markierung auf; ein Fehlschlag verwirft veraltete Eigenschaften."""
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

    # Anzeigenamen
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

    # Allgemeine Einstellungen
    def get_setting(self, key: str, default=None):
        return self._d["settings"].get(key, default)

    def set_setting(self, key: str, value) -> None:
        with self._lock:
            self._d["settings"][key] = value
            self._save()

    # Wiedergabe (Modus/Encoder): globaler Standard + Override pro Sender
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
