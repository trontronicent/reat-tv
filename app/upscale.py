"""Hochskalieren: Stufen, Zielauflösung und die Prüfung, ob ein Sender es überhaupt braucht.

Alles hier ist reine Logik ohne Netz und ohne ffmpeg, damit sich die Entscheidung genau testen lässt:
Ist die Quelle schon so groß wie das Ziel (oder größer), wird nichts skaliert und nichts neu kodiert.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from app.streaminfo import split_codecs
from app.streamtest import BANDWIDTH_RE, CODECS_RE, RESOLUTION_RE

FRAME_RATE_RE = re.compile(r"FRAME-RATE=([\d.]+)")

TARGETS = ("browser", "box", "plex")
TIERS = ("off", "good", "best")             # aus, Lanczos, Real-ESRGAN
HEIGHTS = (0, 1080, 1440, 2160)             # 0 = Original
AUTO = "auto"                               # nur Browser: Zielhöhe aus der Bildschirmgröße

# Zielbitrate in kbit/s nach Codec und Höhe. Ohne feste Rate würde NVENC das hochgerechnete Bild wieder zerdrücken.
BITRATE = {("h264", 1080): 8000, ("h264", 1440): 14000, ("h264", 2160): 25000,
           ("hevc", 1080): 5000, ("hevc", 1440): 9000, ("hevc", 2160): 16000}

# Rechenbudget für das Modell (Bildpunkte pro Sekunde der Quelle): 576p25 läuft mit gut 30 Bildern/s, 720p50 nicht.
AI_MAX_PIXELS_PER_SECOND = 576 * 1024 * 30


@dataclass(frozen=True)
class Quality:
    tier: str = "off"
    height: int | str = 0                   # 0 = Original, AUTO nur beim Browser


def parse_quality(raw, target: str) -> Quality:
    """Gespeicherte oder gesendete Angabe -> gültige Quality (Unbrauchbares wird zu 'aus / Original')."""
    raw = raw if isinstance(raw, dict) else {}
    tier = raw.get("tier") if raw.get("tier") in TIERS else "off"
    h = raw.get("height")
    if h == AUTO and target == "browser":
        return Quality(tier, AUTO)
    return Quality(tier, h if h in HEIGHTS and isinstance(h, int) else 0)


def screen_height(px: int | None) -> int:
    """Zielhöhe für den Browser aus seiner Bildschirmhöhe in echten Pixeln; kleine Bildschirme: nichts hochrechnen."""
    if not px or px < 1000:
        return 0
    return 2160 if px >= 2000 else 1440 if px >= 1300 else 1080


@dataclass(frozen=True)
class Plan:
    kind: str = "passthrough"               # passthrough | encode | lanczos | ai | pipe (Pipeline ohne Skalierung)
    target_h: int = 0
    reason: str = ""                        # off | original | unknown | big_enough | no_ai | too_heavy

    @property
    def scales(self) -> bool:
        return self.kind in ("lanczos", "ai")

    @property
    def encodes(self) -> bool:
        return self.kind != "passthrough"


def plan(src_h: int | None, target_h: int, tier: str, *, fps: float | None = None, must_encode: bool = False,
         ai_ok: bool = False, src_w: int | None = None) -> Plan:
    """Was tun mit einer Quelle der Höhe `src_h`, wenn `target_h` gewünscht ist?

    Skaliert wird nur, wenn die Quelle kleiner als das Ziel ist. Alles andere (aus, Original, Höhe unbekannt,
    Quelle schon groß genug) lässt den Stream unverändert: ohne Neukodieren, es sei denn `must_encode`
    (Modus "Neu kodieren" oder DASH). Eine unbekannte Höhe wird nie geraten."""
    base = Plan("encode" if must_encode else "passthrough")
    if tier not in TIERS or tier == "off":
        return Plan(base.kind, 0, "off")
    if not target_h:
        return Plan(base.kind, 0, "original")
    if not src_h or src_h <= 0:
        return Plan(base.kind, 0, "unknown")
    if src_h >= target_h:
        return Plan(base.kind, 0, "big_enough")
    if tier == "good":
        return Plan("lanczos", target_h)
    if not ai_ok:
        return Plan("lanczos", target_h, "no_ai")
    if (src_w or round(src_h * 16 / 9)) * src_h * (fps or 25) > AI_MAX_PIXELS_PER_SECOND:
        return Plan("lanczos", target_h, "too_heavy")
    return Plan("ai", target_h)


def codec_family(target: str, target_h: int) -> str:
    """HEVC nur für die TV-Box in 4K (H.264 4K schafft sie nicht sicher); Browser und Plex bekommen H.264."""
    return "hevc" if target == "box" and target_h >= 2160 else "h264"


@dataclass(frozen=True)
class Spec:
    """Was ffmpeg zusätzlich tun soll, wenn skaliert wird."""
    vf: str                                 # Filterkette
    codec: str                              # h264 | hevc
    kbit: int                               # Zielbitrate
    video_index: int | None = None          # Videostrom der besten Stufe in einem Master-Playlist (None = erster)
    ai: bool = False                        # Bild geht durch das Modell, bevor es kodiert wird
    src_h: int | None = None                # Höhe der Quelle
    src_size: tuple[int, int] | None = None  # Bildgröße (quadratische Pixel), mit der das Modell rechnet
    out_size: tuple[int, int] | None = None  # Bildgröße nach dem Modell
    fps: float = 25.0                       # feste Bildrate der Pipeline
    pipe: bool = False                      # läuft über die Pipeline mit Übergangsbild (Modus "immer")


def scale_filter(target_h: int) -> str:
    """Lanczos auf die Zielhöhe. Die Breite folgt dem Darstellungsverhältnis und das Ergebnis hat quadratische Pixel
    (SD-Quellen sind meist 720x576 mit 16:9 gemeint). `max` ist die Sicherung: es wird nie verkleinert.
    yadif greift nur bei Bildern, die als Halbbilder markiert sind."""
    h = f"max(ih,{target_h})"
    return f"yadif=mode=0:deint=interlaced,scale=w='trunc({h}*dar/2)*2':h='{h}':flags=lanczos,setsar=1"


def even(x: float) -> int:
    return max(2, round(x / 2) * 2)


def square_size(height: int, dar: float | None) -> tuple[int, int]:
    """Breite und Höhe bei quadratischen Pixeln (Darstellungsverhältnis; ohne Angabe 16:9)."""
    return even(height * (dar or 16 / 9)), even(height)


def bitrate_for(family: str, height: int) -> int:
    """Zielbitrate (kbit/s) für beliebige Höhen: die Tabelle gilt für 1080/1440/2160, darunter wird abgestuft."""
    if (family, height) in BITRATE:
        return BITRATE[(family, height)]
    base = 3000 if height <= 576 else 5000 if height <= 720 else 8000 if height <= 1080 else 14000 if height <= 1440 else 25000
    return round(base * (0.6 if family == "hevc" else 1))


def make_spec(p: Plan, target: str, video_index: int | None = None, src_h: int | None = None, *,
              dar: float | None = None, fps: float | None = None, pipe: bool = False) -> Spec | None:
    if not p.scales:
        return None
    family = codec_family(target, p.target_h)
    ai = p.kind == "ai"
    return Spec(vf=scale_filter(p.target_h), codec=family, kbit=bitrate_for(family, p.target_h),
                video_index=video_index, ai=ai, src_h=src_h,
                src_size=square_size(src_h, dar) if ai and src_h else None,
                out_size=square_size(p.target_h, dar) if ai or pipe else None,
                fps=min(fps or 25.0, 60.0), pipe=pipe)


PIPE_MAX_HEIGHT = 1080   # größer als das schafft der Weg über rohe Bilder nicht gemütlich (4K: 12 MB je Bild)


def make_pipe_plan(p: Plan, target: str, video_index: int | None, src_h: int | None, *, dar: float | None = None,
                   fps: float | None = None) -> tuple[Plan, Spec | None]:
    """Modus "immer": der Sender geht durch die Pipeline. Skaliert wird wie geplant, sonst bleibt die Größe der Quelle.
    Es wird nie verkleinert und nichts geraten: Ist die Höhe unbekannt oder liegt Quelle oder Ziel über 1080p, bleibt der
    Sender außerhalb der Pipeline (Spec None) und läuft wie im Modus "leicht"."""
    if p.scales:
        if p.target_h > PIPE_MAX_HEIGHT:
            return p, None
        return p, make_spec(p, target, video_index, src_h, dar=dar, fps=fps, pipe=True)
    if not src_h or src_h > PIPE_MAX_HEIGHT:
        return p, None
    family = codec_family(target, src_h)
    spec = Spec(vf="", codec=family, kbit=bitrate_for(family, src_h), video_index=video_index, src_h=src_h,
                out_size=square_size(src_h, dar), fps=min(fps or 25.0, 60.0), pipe=True)
    return Plan("pipe", src_h, p.reason), spec


def profile_of(p: Plan, spec: Spec | None) -> str:
    """Kurzer Name für den Job im Transcoder: gleiche Einstellungen teilen sich einen ffmpeg-Prozess."""
    if spec is None:
        return ""
    return f"{p.kind}{p.target_h}{spec.codec}" + ("p" if spec.pipe else "")


# ---- Master-Playlist: welche Stufe ist die beste und wie hoch ist sie?

@dataclass(frozen=True)
class Variant:
    index: int                              # Position unter den Video-Stufen (so zählt ffmpeg: 0:v:N)
    height: int | None
    width: int | None
    bandwidth: int
    fps: float | None = None


def video_variants(text: str) -> list[Variant]:
    lines = [ln.strip() for ln in text.splitlines()]
    out: list[Variant] = []
    for ln in lines:
        if not ln.startswith("#EXT-X-STREAM-INF"):
            continue
        res, codecs, bw = RESOLUTION_RE.search(ln), CODECS_RE.search(ln), BANDWIDTH_RE.search(ln)
        if not res and not (codecs and split_codecs(codecs.group(1))[0]):
            continue                         # reine Audiostufe
        w, h = (int(x) for x in res.group(1).split("x")) if res else (None, None)
        fr = FRAME_RATE_RE.search(ln)
        out.append(Variant(len(out), h, w, int(bw.group(1)) if bw else 0, float(fr.group(1)) if fr else None))
    return out


def best_variant(text: str) -> Variant | None:
    vs = video_variants(text)
    return max(vs, key=lambda v: (v.height or 0, v.bandwidth)) if vs else None


def is_master(text: str) -> bool:
    return "#EXT-X-STREAM-INF" in text
