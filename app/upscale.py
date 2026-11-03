"""Upscaling: tiers, target resolution, and the check whether a channel even needs it.

Everything here is pure logic without network and without ffmpeg, so the decision can be tested
precisely: if the source is already as big as the target (or bigger), nothing is scaled and nothing
re-encoded.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from app.streaminfo import split_codecs
from app.streamtest import BANDWIDTH_RE, CODECS_RE, RESOLUTION_RE

FRAME_RATE_RE = re.compile(r"FRAME-RATE=([\d.]+)")

TARGETS = ("browser", "box", "plex")
TIERS = ("off", "good", "best")             # off, Lanczos, Real-ESRGAN
HEIGHTS = (0, 1080, 1440, 2160)             # 0 = original
AUTO = "auto"                               # browser only: target height from screen size

# Target bitrate in kbit/s by codec and height. Without a fixed rate NVENC would crush the upscaled image again.
BITRATE = {("h264", 1080): 8000, ("h264", 1440): 14000, ("h264", 2160): 25000,
           ("hevc", 1080): 5000, ("hevc", 1440): 9000, ("hevc", 2160): 16000}

# Compute budget for the model (pixels per second of the source): 576p25 runs fine at a good 30 fps, 720p50 doesn't.
AI_MAX_PIXELS_PER_SECOND = 576 * 1024 * 30


@dataclass(frozen=True)
class Quality:
    tier: str = "off"
    height: int | str = 0                   # 0 = original, AUTO only for the browser


def parse_quality(raw, target: str) -> Quality:
    """Stored or submitted value -> valid Quality (anything unusable becomes 'off / original')."""
    raw = raw if isinstance(raw, dict) else {}
    tier = raw.get("tier") if raw.get("tier") in TIERS else "off"
    h = raw.get("height")
    if h == AUTO and target == "browser":
        return Quality(tier, AUTO)
    return Quality(tier, h if h in HEIGHTS and isinstance(h, int) else 0)


def screen_height(px: int | None) -> int:
    """Target height for the browser from its screen height in real pixels; small screens: never upscale."""
    if not px or px < 1000:
        return 0
    return 2160 if px >= 2000 else 1440 if px >= 1300 else 1080


@dataclass(frozen=True)
class Plan:
    kind: str = "passthrough"               # passthrough | encode | lanczos | ai | pipe (pipeline without scaling)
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
    """What to do with a source of height `src_h` when `target_h` is wanted?

    Scaling happens only if the source is smaller than the target. Everything else (off, original,
    height unknown, source already big enough) leaves the stream unchanged: without re-encoding, unless
    `must_encode` (mode "re-encode" or DASH). An unknown height is never guessed."""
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
    """HEVC only for the TV box in 4K (it can't reliably handle H.264 4K); browser and Plex get H.264."""
    return "hevc" if target == "box" and target_h >= 2160 else "h264"


@dataclass(frozen=True)
class Spec:
    """What ffmpeg should additionally do when scaling."""
    vf: str                                 # filter chain
    codec: str                              # h264 | hevc
    kbit: int                               # target bitrate
    video_index: int | None = None          # video stream of the best level in a master playlist (None = first)
    ai: bool = False                        # image goes through the model before being encoded
    src_h: int | None = None                # height of the source
    src_size: tuple[int, int] | None = None  # image size (square pixels) that the model computes with
    out_size: tuple[int, int] | None = None  # image size after the model
    fps: float = 25.0                       # fixed frame rate of the pipeline
    pipe: bool = False                      # runs through the pipeline with slate image (mode "always")


def scale_filter(target_h: int) -> str:
    """Lanczos to the target height. Width follows the display aspect ratio and the result has square
    pixels (SD sources are usually 720x576 meant as 16:9). `max` is the safeguard: it never shrinks.
    yadif only kicks in for frames marked as interlaced."""
    h = f"max(ih,{target_h})"
    return f"yadif=mode=0:deint=interlaced,scale=w='trunc({h}*dar/2)*2':h='{h}':flags=lanczos,setsar=1"


def even(x: float) -> int:
    return max(2, round(x / 2) * 2)


def square_size(height: int, dar: float | None) -> tuple[int, int]:
    """Width and height with square pixels (display aspect ratio; defaults to 16:9 if not given)."""
    return even(height * (dar or 16 / 9)), even(height)


def bitrate_for(family: str, height: int) -> int:
    """Target bitrate (kbit/s) for arbitrary heights: the table applies to 1080/1440/2160, below that it's scaled down."""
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


PIPE_MAX_HEIGHT = 1080   # bigger than this, the raw-image path isn't comfortable (4K: 12 MB per frame)


def make_pipe_plan(p: Plan, target: str, video_index: int | None, src_h: int | None, *, dar: float | None = None,
                   fps: float | None = None) -> tuple[Plan, Spec | None]:
    """Mode "always": the channel goes through the pipeline. Scaling happens as planned, otherwise the
    source's size is kept. It never shrinks and never guesses: if the height is unknown or source or
    target is above 1080p, the channel stays outside the pipeline (Spec None) and runs like in mode "light"."""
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
    """Short name for the job in the transcoder: identical settings share one ffmpeg process."""
    if spec is None:
        return ""
    return f"{p.kind}{p.target_h}{spec.codec}" + ("p" if spec.pipe else "")


# ---- Master playlist: which level is the best, and how high is it?

@dataclass(frozen=True)
class Variant:
    index: int                              # position among the video levels (this is how ffmpeg counts: 0:v:N)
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
            continue                         # pure audio level
        w, h = (int(x) for x in res.group(1).split("x")) if res else (None, None)
        fr = FRAME_RATE_RE.search(ln)
        out.append(Variant(len(out), h, w, int(bw.group(1)) if bw else 0, float(fr.group(1)) if fr else None))
    return out


def best_variant(text: str) -> Variant | None:
    vs = video_variants(text)
    return max(vs, key=lambda v: (v.height or 0, v.bandwidth)) if vs else None


def is_master(text: str) -> bool:
    return "#EXT-X-STREAM-INF" in text
