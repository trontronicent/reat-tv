"""Slate image: the Reat TV logo, while a channel isn't yet being delivered stably.

A short MPEG-TS clip (2 s, 1280x720, 25 fps, H.264 + silent AAC audio), generated once and stored in
`data/`. It can be played back any number of times in a row, as long as a discontinuity is inserted
between plays.

It's encoded as interlaced frames (MBAFF): Chrome aborts with a decode error when switching from a
progressive clip to an interlaced channel (kabel eins, 1080i); the other way around (interlaced logo,
then progressive or interlaced) works fine. On a still image you can't see the difference anyway.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from app import logos

VERSION = 2                  # increment when the look changes
SEGMENT_SECONDS = 2.0
SIZE = (1280, 720)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def render_png(path: Path) -> bool:
    """The image: dark background, logo in the center. Without Pillow there's no slate image."""
    if not logos.available():
        return False
    from PIL import Image
    img = Image.new("RGB", SIZE, (7, 9, 12))
    badge = logos.draw_badge(150)
    img.paste(badge, ((SIZE[0] - badge.width) // 2, (SIZE[1] - badge.height) // 2), badge)
    img.save(path, "PNG")
    return True


def ensure(ffmpeg: str, folder: Path, run=subprocess.run) -> Path | None:
    """Path to the finished clip (created if needed), None if it can't be done."""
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
    """The logo as a raw yuv420p image of size width x height (for the mixer), with bars if the aspect
    ratio differs. Generated once per size."""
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
