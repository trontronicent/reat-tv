"""Übergangsbild: das Reat-TV-Logo, solange ein Sender noch nicht stabil ausgeliefert wird.

Ein kurzes MPEG-TS-Stück (2 s, 1280x720, 25 Bilder/s, H.264 + stiller AAC-Ton), einmal erzeugt und in `data/` abgelegt.
Es lässt sich beliebig oft hintereinander abspielen, wenn man dazwischen eine Unterbrechung (Discontinuity) setzt.

Kodiert ist es als Halbbilder (interlaced, MBAFF): Chrome bricht beim Wechsel von einem progressiven Stück auf einen
Halbbild-Sender (kabel eins, 1080i) mit einem Dekodierfehler ab, umgekehrt (Halbbild-Logo, dann progressiv oder Halbbild)
geht es. Bei einem stehenden Bild sieht man keinen Unterschied.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from app import logos

VERSION = 2                  # bei geänderter Optik hochzählen
SEGMENT_SECONDS = 2.0
SIZE = (1280, 720)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def render_png(path: Path) -> bool:
    """Das Bild: dunkler Grund, Logo in der Mitte. Ohne Pillow gibt es kein Übergangsbild."""
    if not logos.available():
        return False
    from PIL import Image
    img = Image.new("RGB", SIZE, (7, 9, 12))
    badge = logos.draw_badge(150)
    img.paste(badge, ((SIZE[0] - badge.width) // 2, (SIZE[1] - badge.height) // 2), badge)
    img.save(path, "PNG")
    return True


def ensure(ffmpeg: str, folder: Path, run=subprocess.run) -> Path | None:
    """Pfad zum fertigen Stück (wird bei Bedarf erzeugt), None wenn es nicht geht."""
    folder.mkdir(parents=True, exist_ok=True)
    ts = folder / f"slate-v{VERSION}.ts"
    if ts.exists() and ts.stat().st_size > 1000:
        return ts
    png = folder / f"slate-v{VERSION}.png"
    if not render_png(png):
        return None
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-loop", "1", "-framerate", "25", "-i", str(png),
           "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", f"{SEGMENT_SECONDS:g}",
           "-c:v", "libx264", "-preset", "veryfast", "-tune", "stillimage", "-pix_fmt", "yuv420p", "-profile:v", "main",
           "-flags", "+ildct+ilme", "-x264-params", "tff=1:bframes=2:ref=2",
           "-g", "25", "-keyint_min", "25", "-r", "25", "-c:a", "aac", "-b:a", "64k", "-ac", "2",
           "-f", "mpegts", "-muxdelay", "0", str(ts)]
    try:
        r = run(cmd, capture_output=True, timeout=60, creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0 or not ts.exists():
        ts.unlink(missing_ok=True)
        return None
    return ts


def frame_file(ffmpeg: str, folder: Path, width: int, height: int, run=subprocess.run) -> Path | None:
    """Das Logo als ein rohes yuv420p-Bild der Größe width x height (für das Mischpult), mit Rändern, wenn das
    Seitenverhältnis abweicht. Je Größe einmal erzeugt."""
    folder.mkdir(parents=True, exist_ok=True)
    out = folder / f"slate-v{VERSION}-{width}x{height}.yuv"
    if out.exists() and out.stat().st_size == width * height * 3 // 2:
        return out
    png = folder / f"slate-v{VERSION}.png"
    if not png.exists() and not render_png(png):
        return None
    vf = (f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
          f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=0x07090c,format=yuv420p")
    try:
        r = run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(png), "-vf", vf, "-frames:v", "1",
                 "-f", "rawvideo", str(out)], capture_output=True, timeout=30, creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0 or not out.exists() or out.stat().st_size != width * height * 3 // 2:
        out.unlink(missing_ok=True)
        return None
    return out
