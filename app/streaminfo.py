"""Stream-Eigenschaften aus Manifest und Mediendaten-Muster: Auflösung, Bitraten, Codecs.

Ergebnis ist ein flaches Dict, in dem nur bekannte Werte stehen:
  res "1280x720", h 720, fps 50, vc "H.264", ac "AAC",
  vbr / abr / tbr = Video- / Audio- / Gesamtbitrate in kbit/s, n = Zahl der Qualitätsstufen.
Bei mehreren Stufen gelten die Werte der besten Stufe.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

from app.proxy import DEFAULT_UA

# Präfix des Codec-Strings (RFC 6381) bzw. ffprobe-Name -> Anzeigename
_VIDEO = (("avc", "H.264"), ("h264", "H.264"), ("hvc", "HEVC"), ("hev", "HEVC"), ("hevc", "HEVC"),
          ("mp4v", "MPEG-4"), ("mpeg4", "MPEG-4"), ("mpeg2video", "MPEG-2"), ("vp09", "VP9"), ("vp9", "VP9"),
          ("av01", "AV1"), ("av1", "AV1"))
_AUDIO = (("mp4a.40.5", "HE-AAC"), ("mp4a.40.29", "HE-AAC"), ("mp4a.40.34", "MP3"), ("mp4a.6b", "MP3"),
          ("mp4a", "AAC"), ("aac", "AAC"), ("ac-3", "AC-3"), ("ac3", "AC-3"), ("ec-3", "E-AC-3"),
          ("eac3", "E-AC-3"), ("mp3", "MP3"), ("mp2", "MP2"), ("opus", "Opus"), ("vorbis", "Vorbis"))


def _name(table, codec: str) -> str | None:
    c = codec.strip().lower()
    return next((label for prefix, label in table if c.startswith(prefix)), None)


def split_codecs(codecs: str) -> tuple[str | None, str | None]:
    """"avc1.4d401f,mp4a.40.2" -> ("H.264", "AAC")"""
    vc = ac = None
    for part in codecs.split(","):
        vc = vc or _name(_VIDEO, part)
        ac = ac or _name(_AUDIO, part)
    return vc, ac


def _fps(value) -> float | None:
    try:
        if isinstance(value, str) and "/" in value:
            a, b = value.split("/", 1)
            v = float(a) / float(b)
        else:
            v = float(value)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    return round(v, 2) if 1 <= v <= 240 else None


def _kbit(bits) -> int | None:
    try:
        v = int(float(bits))
    except (TypeError, ValueError):
        return None
    return round(v / 1000) if v > 0 else None


def clean(info: dict) -> dict:
    """Unbekannte Werte entfernen; ganzzahlige Bildraten als int."""
    out = {k: v for k, v in info.items() if v not in (None, "", 0)}
    if isinstance(out.get("fps"), float) and out["fps"].is_integer():
        out["fps"] = int(out["fps"])
    return out


def _res(width, height) -> dict:
    try:
        w, h = int(width), int(height)
    except (TypeError, ValueError):
        return {}
    return {"res": f"{w}x{h}", "h": h} if w > 0 and h > 0 else {}


_ATTR_RE = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')


def _attrs(line: str) -> dict[str, str]:
    return {k: v.strip('"') for k, v in _ATTR_RE.findall(line.split(":", 1)[-1])}


def _bandwidth(attrs: dict[str, str]) -> int:
    v = attrs.get("AVERAGE-BANDWIDTH") or attrs.get("BANDWIDTH") or ""
    return int(v) if v.isdigit() else 0


def hls_master_info(text: str) -> dict:
    """Beste Stufe eines HLS-Master-Playlists (höchste Bandbreite, bevorzugt mit Video)."""
    variants = [_attrs(ln.strip()) for ln in text.splitlines() if ln.strip().startswith("#EXT-X-STREAM-INF")]
    if not variants:
        return {}
    bw = _bandwidth
    with_video = [a for a in variants if a.get("RESOLUTION") or (split_codecs(a.get("CODECS", ""))[0])]
    best = max(with_video or variants, key=bw)
    w, _, h = best.get("RESOLUTION", "").partition("x")
    vc, ac = split_codecs(best.get("CODECS", ""))
    return clean({**_res(w, h), "fps": _fps(best.get("FRAME-RATE")), "vc": vc, "ac": ac,
                  "tbr": _kbit(bw(best)), "n": len(with_video or variants)})


def dash_info(period) -> dict:
    """Beste Video- und Audiostufe eines DASH-Manifests (Period-Element, Namensräume egal)."""
    video, audio = [], []
    for aset in period.findall("{*}AdaptationSet"):
        for rep in aset.findall("{*}Representation"):
            mime = aset.get("mimeType") or rep.get("mimeType") or ""
            kind = aset.get("contentType") or mime.split("/")[0]
            row = (int(rep.get("bandwidth") or 0), aset, rep)
            if kind == "video" or rep.get("width"):
                video.append(row)
            elif kind == "audio" or rep.get("audioSamplingRate"):
                audio.append(row)
    info: dict = {"n": len(video)}
    if video:
        bw, aset, rep = max(video, key=lambda r: r[0])
        vc, _ = split_codecs(rep.get("codecs") or aset.get("codecs") or "")
        info.update(_res(rep.get("width") or aset.get("maxWidth"), rep.get("height") or aset.get("maxHeight")),
                    fps=_fps(rep.get("frameRate") or aset.get("frameRate")), vc=vc, vbr=_kbit(bw))
    if audio:
        bw, aset, rep = max(audio, key=lambda r: r[0])
        _, ac = split_codecs(rep.get("codecs") or aset.get("codecs") or "")
        info.update(ac=ac, abr=_kbit(bw))
    return clean(info)


def probe_info(ffprobe: str, data: bytes, timeout: float = 6.0, decrypt: tuple[str, str] | None = None) -> dict:
    """ffprobe auf einem kleinen Muster (Anfang eines Segments): Codecs, Auflösung, Bildrate, Bitraten.
    `decrypt` = (Schlüssel, IV) als Hex für AES-128-verschlüsselte HLS-Abschnitte (das Muster muss dann ein
    Vielfaches von 16 Byte lang sein)."""
    src = (["-decryption_key", decrypt[0], "-decryption_iv", decrypt[1], "-f", "mpegts", "-i", "crypto+pipe:0"]
           if decrypt else ["-i", "pipe:0"])
    try:
        r = subprocess.run([ffprobe, "-v", "error", "-hide_banner", "-print_format", "json", "-show_streams", *src], check=False,
                           input=data, capture_output=True, timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        streams = json.loads(r.stdout or b"{}").get("streams", [])
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}
    info: dict = {}
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if v:
        info.update(_res(v.get("width"), v.get("height")),
                    fps=_fps(v.get("avg_frame_rate")) or _fps(v.get("r_frame_rate")),
                    vc=_name(_VIDEO, v.get("codec_name") or ""), vbr=_kbit(v.get("bit_rate")))
    if a:
        info.update(ac=_name(_AUDIO, a.get("codec_name") or ""), abr=_kbit(a.get("bit_rate")))
    return clean(info)


def find_ffprobe(ffmpeg: str) -> str | None:
    """ffprobe liegt neben ffmpeg oder im PATH."""
    sibling = Path(ffmpeg).with_name("ffprobe" + Path(ffmpeg).suffix)
    if sibling.parent != Path(".") and sibling.exists():
        return str(sibling)
    return shutil.which("ffprobe")


def make_probe(ffmpeg: str) -> Callable[..., dict] | None:
    """Probe-Funktion (Muster[, (Schlüssel, IV)]) -> Eigenschaften, oder None ohne ffprobe."""
    path = find_ffprobe(ffmpeg)
    return (lambda data, decrypt=None: probe_info(path, data, decrypt=decrypt)) if path else None


def fill_missing(base: dict, extra: dict, keys=("res", "h", "fps", "vc", "ac", "vbr", "abr", "tbr")) -> dict:
    """Werte aus `extra` nur übernehmen, wo `base` nichts hat."""
    return clean({**{k: extra.get(k) for k in keys}, **base})


def with_video_bitrate(info: dict) -> dict:
    """Video-Bitrate aus Gesamt- minus Audio-Bitrate schätzen, wenn nur diese bekannt sind."""
    if not info.get("vbr") and info.get("tbr") and info.get("abr") and info["tbr"] > info["abr"]:
        info = {**info, "vbr": info["tbr"] - info["abr"]}
    return info


def probe_best(ffprobe: str, ch) -> dict:
    """Auflösung der besten Videostufe per ffprobe (bei Master-Playlists die höchste) und deren Position (0:v:N)."""
    cmd = [ffprobe, "-v", "error", "-hide_banner", "-user_agent", ch.user_agent or DEFAULT_UA]
    if ch.referrer:
        cmd += ["-referer", ch.referrer]
    cmd += ["-rw_timeout", "10000000", "-analyzeduration", "2000000", "-probesize", "1000000",
            "-print_format", "json", "-show_streams", "-select_streams", "v", ch.url]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=25, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        streams = json.loads(r.stdout or b"{}").get("streams", [])
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}
    if not streams:
        return {}
    i, best = max(enumerate(streams), key=lambda x: x[1].get("height") or 0)
    num, _, den = str(best.get("avg_frame_rate") or best.get("r_frame_rate") or "0/1").partition("/")
    try:
        fps = float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        fps = 0.0
    w, h = best.get("width") or 0, best.get("height") or 0
    try:
        a, _, b = str(best.get("display_aspect_ratio") or "").partition(":")
        dar = float(a) / float(b) if float(b) > 0 else None
    except ValueError:
        dar = None
    dar = dar or (w / h if w and h else None)
    return {"height": h or None, "width": w or None, "fps": fps or None, "dar": dar, "vindex": i if len(streams) > 1 else None}
