import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VERSION = "2.2"


@dataclass
class Settings:
    port: int = 8200         # öffentlicher Port: der Vorposten (app/gateway.py)
    app_port: int = 0        # Port der App dahinter, nur auf 127.0.0.1 (0 = port + 1)
    playlist_url: str = "https://iptv-org.github.io/iptv/index.m3u"
    data_dir: Path = field(default_factory=lambda: ROOT / "data")
    cast_host: str = ""      # TV-Box (Google Cast): leer = in den Einstellungen wählen
    cast_name: str = ""
    ffmpeg: str = field(default_factory=lambda: shutil.which("ffmpeg") or "ffmpeg")
    refresh_hours: int = 12  # die Senderliste (GitHub) wird so oft neu geholt; gewechselte Adressen ziehen dabei um
    idle_seconds: int = 30
    sr_python: str = ""      # Python mit PyTorch für die Stufe "Hochwertig" (leer = Stufe nicht verfügbar)
    sr_model: str = ""       # Modelldatei realesr-general-x4v3.pth
    log_level: str = "info"  # error | info | debug (in den Einstellungen änderbar)
    log_max_mb: int = 5      # Größe einer Protokolldatei
    log_files: int = 3       # so viele alte Dateien bleiben
    logo_contact: str = ""  # Kontaktangabe im User-Agent der Logo-Downloads (Wikimedia verlangt sie von Programmen)


def load_settings() -> Settings:
    s = Settings()
    env = os.environ
    if "IPTV_PORT" in env:
        try:
            s.port = int(env["IPTV_PORT"])
            if not 1 <= s.port <= 65535:
                raise ValueError
        except ValueError:
            raise SystemExit(f"IPTV_PORT muss eine Zahl von 1 bis 65535 sein, nicht {env['IPTV_PORT']!r}.") from None
    if "IPTV_APP_PORT" in env:
        s.app_port = int(env["IPTV_APP_PORT"])
    s.app_port = s.app_port or s.port + 1
    if s.app_port == s.port:
        raise SystemExit("IPTV_APP_PORT muss sich von IPTV_PORT unterscheiden.")
    if "IPTV_PLAYLIST_URL" in env:
        s.playlist_url = env["IPTV_PLAYLIST_URL"]
    if "IPTV_DATA_DIR" in env:
        s.data_dir = Path(env["IPTV_DATA_DIR"])
    if "IPTV_CAST_HOST" in env:
        s.cast_host = env["IPTV_CAST_HOST"]
    if "IPTV_CAST_NAME" in env:
        s.cast_name = env["IPTV_CAST_NAME"]
    if "IPTV_FFMPEG" in env:
        s.ffmpeg = env["IPTV_FFMPEG"]
    s.sr_python = env.get("IPTV_SR_PYTHON", s.sr_python)
    s.sr_model = env.get("IPTV_SR_MODEL", s.sr_model)
    s.log_level = env.get("IPTV_LOG_LEVEL", s.log_level).lower()
    if env.get("IPTV_LOG_MAX_MB", "").isdigit():
        s.log_max_mb = int(env["IPTV_LOG_MAX_MB"])
    if env.get("IPTV_LOG_FILES", "").isdigit():
        s.log_files = int(env["IPTV_LOG_FILES"])
    if "IPTV_LOGO_CONTACT" in env:
        s.logo_contact = env["IPTV_LOGO_CONTACT"]
    return s
