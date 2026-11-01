from __future__ import annotations

import re
import socket
import threading
import time
import uuid

ACTIVE_STATES = {"PLAYING", "BUFFERING", "PAUSED", "LOADING"}
MEDIA_STATUS_WAIT = 2.0  # Sekunden, die status() nach einer frischen Verbindung auf den Media-Status wartet
STREAM_RE =re.compile(r"/stream/([0-9a-f]{12})\.m3u8")


class CastError(Exception):
    pass


def channel_from_content_id(content_id: str | None) -> str | None:
    """Sender-ID aus dem Stream-Link, den wir der Box geschickt haben (`/stream/<id>.m3u8`)."""
    m = STREAM_RE.search(content_id or "")
    return m.group(1) if m else None


def _probe_port(host: str) -> bool:
    try:
        with socket.create_connection((host, 8009), timeout=1.5):
            return True
    except OSError:
        return False


def _default_factory(host: str, name: str):
    import pychromecast

    return pychromecast.get_chromecast_from_host(
        (host, 8009, uuid.uuid5(uuid.NAMESPACE_DNS, host), None, name))


def _default_discover(name: str) -> str | None:
    import pychromecast

    casts, browser = pychromecast.get_listed_chromecasts(friendly_names=[name], discovery_timeout=5)
    try:
        return casts[0].cast_info.host if casts else None
    finally:
        browser.stop_discovery()


def _default_list(timeout: float) -> list[dict]:
    import pychromecast

    casts, browser = pychromecast.get_chromecasts(timeout=timeout)
    try:
        return [{"name": c.cast_info.friendly_name, "host": c.cast_info.host, "model": c.cast_info.model_name}
                for c in casts]
    finally:
        browser.stop_discovery()


class CastController:
    def __init__(self, host: str, name: str, factory=None, prober=None, discover=None, lister=None):
        self.host = host
        self._name = name
        self._list = lister or _default_list
        self._factory = factory or _default_factory
        self._probe = prober or _probe_port
        self._discover = discover or _default_discover
        self._cc = None
        self._cc_host = None
        self._lock = threading.RLock()

    @property
    def name(self) -> str:
        return self._name

    @property
    def configured(self) -> bool:
        return bool(self.host or self._name)

    def configure(self, host: str, name: str) -> None:
        """Eine andere Box wählen (oder mit leeren Angaben keine): die alte Verbindung wird verworfen."""
        with self._lock:
            self._drop()
            self._cc_host = None
            self.host, self._name = host, name

    def list_devices(self, timeout: float = 5.0) -> list[dict]:
        """Cast-Geräte im Netz (mDNS), für die Auswahl in den Einstellungen."""
        try:
            return sorted(self._list(timeout), key=lambda d: d["name"].lower())
        except Exception as e:
            raise CastError(f"Suche nach TV-Boxen fehlgeschlagen: {e}") from e

    def resolve_host(self) -> str:
        with self._lock:
            if not self.configured:
                raise CastError("Keine TV-Box eingerichtet (Einstellungen, Netzwerk)")
            if self.host and self._probe(self.host):
                return self.host
            if not self._name:
                raise CastError("TV-Box nicht erreichbar")
            try:
                found = self._discover(self._name)
            except Exception as e:                              # (mDNS: kein Netz, Port belegt, Firewall)
                raise CastError(f"Suche nach TV-Boxen fehlgeschlagen: {e}") from e
            if found:
                self.host = found
                return found
            raise CastError("TV-Box nicht erreichbar")

    def _is_connected(self) -> bool:
        try:
            return bool(self._cc and self._cc.socket_client.is_connected)
        except Exception:
            return False

    def _drop(self) -> None:
        cc, self._cc = self._cc, None
        if cc is not None:
            try:
                cc.disconnect(timeout=3)
            except Exception:
                pass

    def _connect(self):
        host = self.resolve_host()
        if self._cc is not None and self._cc_host == host and self._is_connected():
            return self._cc
        self._drop()
        try:
            cc = self._factory(host, self._name)
            cc.wait(timeout=10)
        except Exception as e:
            raise CastError(f"Verbindung zur TV-Box fehlgeschlagen: {e}") from e
        self._cc, self._cc_host = cc, host
        return cc

    @staticmethod
    def _await_media_status(cc) -> None:
        """Direkt nach dem Verbinden ist der Media-Status noch leer: laufendes Programm kurz abwarten,
        sonst zeigt die erste Antwort "nichts läuft", obwohl die Box gerade einen Stream spielt."""
        mc = cc.media_controller
        try:
            mc.update_status()
        except Exception:
            return
        deadline = time.monotonic() + MEDIA_STATUS_WAIT
        while getattr(mc.status, "player_state", None) in (None, "UNKNOWN") and time.monotonic() < deadline:
            time.sleep(0.1)

    def play(self, url: str, title: str, content_type: str) -> None:
        with self._lock:
            for attempt in (1, 2):
                try:
                    mc = self._connect().media_controller
                    # Läuft eine fremde App (z. B. Plex), lehnt sie den LOAD sofort ab:
                    # erst den Default Media Receiver starten (No-op, falls er schon läuft).
                    mc.launch()
                    mc.block_until_active(timeout=15)
                    mc.play_media(url, content_type, title=title, stream_type="LIVE")
                    mc.block_until_active(timeout=15)
                    return
                except CastError:
                    raise
                except Exception as e:
                    self._drop()
                    if attempt == 2:
                        raise CastError(f"Cast fehlgeschlagen: {e}") from e

    def stop(self) -> None:
        with self._lock:
            self._connect().quit_app()

    def set_volume(self, level: float) -> None:
        with self._lock:
            level = max(0.0, min(1.0, float(level)))
            self._connect().socket_client.receiver_controller.set_volume(level)

    def status(self) -> dict:
        offline = {"online": False, "name": self._name, "state": None, "title": None, "volume": None,
                   "channel_id": None, "configured": self.configured}
        with self._lock:
            fresh = not self._is_connected()
            if fresh:
                if not (self.host and self._probe(self.host)):
                    return offline
                try:
                    self._connect()
                except CastError:
                    return {**offline, "online": True}
            cc = self._cc
            if fresh:
                self._await_media_status(cc)
            ms = cc.media_controller.status
            state = getattr(ms, "player_state", None)
            # nur solange die Box wirklich spielt, und nur für Streams, die von uns stammen
            channel_id = channel_from_content_id(getattr(ms, "content_id", None)) if state in ACTIVE_STATES else None
            return {"online": True, "name": self._name, "state": state,
                    "title": getattr(ms, "title", None),
                    "volume": getattr(cc.status, "volume_level", None),
                    "channel_id": channel_id}

    def close(self) -> None:
        with self._lock:
            self._drop()
