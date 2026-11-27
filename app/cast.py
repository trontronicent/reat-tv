from __future__ import annotations

import json
import logging
import re
import socket
import threading
import time
import urllib.request
import uuid

log = logging.getLogger("cast")

ACTIVE_STATES = {"PLAYING", "BUFFERING", "PAUSED", "LOADING"}
MEDIA_STATUS_WAIT = 2.0  # seconds status() waits for the media status after a fresh connection
LAUNCH_WAIT = 15.0       # seconds play() waits at most for the Default Media Receiver to start
MEDIA_NAMESPACE = "urn:x-cast:com.google.cast.media"
DISCOVER_COOLDOWN = 30.0  # seconds between mDNS rediscovery attempts while status() sees the box offline
STREAM_RE = re.compile(r"/stream/([0-9a-f]{12})\.m3u8")


class CastError(Exception):
    pass


def channel_from_content_id(content_id: str | None) -> str | None:
    """Channel id from the stream link we sent to the box (`/stream/<id>.m3u8`)."""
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


def _probe_eureka(host: str, timeout: float = 1.5) -> dict:
    """Best-effort query of Chromecast / Android TV local HTTP info endpoint on port 8008."""
    try:
        with urllib.request.urlopen(f"http://{host}:8008/setup/eureka_info?options=detail", timeout=timeout) as r:
            raw = json.loads(r.read(65536).decode("utf-8", errors="replace"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    fw = raw.get("cast_build_revision") or raw.get("build_version")
    if fw:
        out["firmware"] = str(fw)
    if raw.get("locale"):
        out["locale"] = str(raw["locale"])
    if "ethernet_connected" in raw:
        out["connection"] = "ethernet" if raw["ethernet_connected"] else "wifi"
    if isinstance(raw.get("uptime"), (int, float)):
        out["uptime"] = round(raw["uptime"])
    if "has_update" in raw:
        out["has_update"] = bool(raw["has_update"])
    if isinstance(raw.get("version"), int):
        out["eureka_version"] = raw["version"]
    mac = raw.get("mac_address")
    if mac and mac != "00:00:00:00:00:00":
        out["mac_address"] = str(mac)
    if raw.get("ssid"):
        out["ssid"] = str(raw["ssid"])
    return out


def _device_info(c, eureka_prober=_probe_eureka) -> dict:
    ci = c.cast_info
    services = sorted(getattr(s, "name", str(s)) for s in (getattr(ci, "services", None) or ()))
    info: dict = {
        "name": ci.friendly_name,
        "host": ci.host,
        "port": getattr(ci, "port", None),
        "model": ci.model_name,
        "manufacturer": getattr(ci, "manufacturer", None),
        "cast_type": getattr(ci, "cast_type", None),
        "uuid": str(ci.uuid) if getattr(ci, "uuid", None) else None,
        "services": services,
    }
    if ci.host:
        info.update(eureka_prober(ci.host))
    return {k: v for k, v in info.items() if v is not None and v != []}


def _default_list(timeout: float) -> list[dict]:
    import pychromecast

    casts, browser = pychromecast.get_chromecasts(timeout=timeout)
    try:
        return [_device_info(c) for c in casts]
    finally:
        browser.stop_discovery()


def is_xiaomi_box(name: str = "", manufacturer: str = "", model: str = "") -> bool:
    """Detect Xiaomi / Mi Box Cast receivers where Default Media Receiver needs fMP4 HLS."""
    text = f"{name or ''} {manufacturer or ''} {model or ''}".lower()
    return "xiaomi" in text or "mi box" in text


class CastController:
    def __init__(self, host: str, name: str, factory=None, prober=None, discover=None, lister=None):
        self.host = host
        self._name = name
        self.manufacturer = ""
        self.model = ""
        self._list = lister or _default_list
        self._factory = factory or _default_factory
        self._probe = prober or _probe_port
        self._discover = discover or _default_discover
        self._cc = None
        self._cc_host = None
        self._last_discover = -1e9
        self._lock = threading.RLock()

    @property
    def name(self) -> str:
        return self._name

    @property
    def configured(self) -> bool:
        return bool(self.host or self._name)

    def configure(self, host: str, name: str) -> None:
        """Pick a different box (or none, with empty values): the old connection is dropped."""
        with self._lock:
            self._drop()
            self._cc_host = None
            self._last_discover = -1e9
            self.manufacturer = ""
            self.model = ""
            self.host, self._name = host, name

    def list_devices(self, timeout: float = 5.0) -> list[dict]:
        """Cast devices on the network (mDNS), for the picker in settings."""
        try:
            devs = sorted(self._list(timeout), key=lambda d: d["name"].lower())
            for d in devs:
                if (self.host and d.get("host") == self.host) or (self._name and d.get("name") == self._name):
                    self.manufacturer = d.get("manufacturer") or ""
                    self.model = d.get("model") or ""
                    break
            return devs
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
            self._last_discover = time.monotonic()
            try:
                found = self._discover(self._name)
            except Exception as e:                              # (mDNS: no network, port taken, firewall)
                raise CastError(f"Suche nach TV-Boxen fehlgeschlagen: {e}") from e
            if found:
                if found != self.host:
                    log.info("TV-Box %s unter neuer IP %s gefunden", self._name, found)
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
        """Right after connecting, the media status is still empty: briefly wait for a running program,
        otherwise the first response shows "nothing playing" even though the box is currently playing a stream."""
        mc = cc.media_controller
        # Only ask when the running app speaks the media namespace. Otherwise pychromecast's send_message LAUNCHES
        # the Default Media Receiver to answer it, which pulls the box out of whatever it shows, e.g. the Reat TV
        # Android app, on every fresh connection (after each server restart).
        if MEDIA_NAMESPACE not in (getattr(cc.socket_client, "app_namespaces", None) or ()):
            return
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
                    # If a foreign app (e.g. Plex) is running, it rejects the LOAD immediately:
                    # start the Default Media Receiver first (no-op if it's already running).
                    # Wait for the launch callback (the receiver reports the app as running, ~3 s), not for
                    # block_until_active: that waits for a media session, which only exists after the LOAD,
                    # so it always ran into its full timeout here (15 s lost on every cast).
                    launched = threading.Event()
                    mc.launch(callback_function=lambda *_a: launched.set())
                    launched.wait(LAUNCH_WAIT)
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
                    if not (self._name and time.monotonic() - self._last_discover >= DISCOVER_COOLDOWN):
                        return offline
                    try:
                        self.resolve_host()
                    except CastError:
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
            # only while the box is actually playing, and only for streams that come from us
            channel_id = channel_from_content_id(getattr(ms, "content_id", None)) if state in ACTIVE_STATES else None
            media = {
                k: v for k, v in {
                    "content_type": getattr(ms, "content_type", None),
                    "stream_type": getattr(ms, "stream_type", None),
                    "current_time": getattr(ms, "current_time", None),
                    "duration": getattr(ms, "duration", None),
                    "idle_reason": getattr(ms, "idle_reason", None),
                    "playback_rate": getattr(ms, "playback_rate", None),
                }.items() if v is not None
            }
            ci = getattr(cc, "cast_info", None)
            cs = getattr(cc, "status", None)
            out = {
                "online": True, "name": self._name, "host": self.host, "state": state,
                "title": getattr(ms, "title", None),
                "volume": getattr(cs, "volume_level", None),
                "channel_id": channel_id,
            }
            if ci is not None:
                self.model = getattr(ci, "model_name", None) or self.model
                self.manufacturer = getattr(ci, "manufacturer", None) or self.manufacturer
            extra = {
                k: v for k, v in {
                    "volume_muted": getattr(cs, "volume_muted", None),
                    "is_stand_by": getattr(cs, "is_stand_by", None),
                    "app_id": getattr(cc, "app_id", None),
                    "app_name": getattr(cc, "app_display_name", None),
                    "model": getattr(ci, "model_name", None),
                    "manufacturer": getattr(ci, "manufacturer", None),
                }.items() if v is not None
            }
            out.update(extra)
            if media:
                out["media"] = media
            return out

    def close(self) -> None:
        with self._lock:
            self._drop()
