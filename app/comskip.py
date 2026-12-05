"""Commercial break detection for finished DVR recordings using ffmpeg + multi-signal fusion.

Runs a single pass over the MP4 to extract six complementary signals:
  1. Stationary corner channel-logo presence (auto-learned 2D edge template at 1 fps)
  2. Letterbox / aspect-ratio bars (top/bottom vs middle luminance at 1 fps)
  3. Audio loudness & dynamic compression (`ebur128` Momentary LUFS, bucketed to 1 s)
  4. Full-framerate hard scene cuts (`scdet`)
  5. Black frames (`blackdetect`)
  6. Audio silences (`silencedetect`)

Signals are normalized and fused into a per-second commercial score with adaptive weights
and two-threshold hysteresis (no single signal decides alone), refined to sub-second
boundaries using full-framerate black frames and `scdet` cuts, and annotated with a
`confidence` score. Extracted signals are cached in `<recording>.signals.json` so
re-analysis and tuning run in milliseconds without re-decoding video.

Non-destructive: returns [{start, end, label, confidence}] intervals in seconds.
"""
from __future__ import annotations

import json
import logging
import math
import re
import subprocess
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path

log = logging.getLogger("dvr")

SIGNALS_CACHE_VERSION = 3

BLACK_RE = re.compile(r"black_start:([\d.]+)\s+black_end:([\d.]+)")
SILENCE_START_RE = re.compile(r"silence_start:\s*([\d.]+)")
SILENCE_END_RE = re.compile(r"silence_end:\s*([\d.]+)")
SCDET_RE = re.compile(r"lavfi\.scd\.score:\s*([\d.]+),\s*lavfi\.scd\.time:\s*([\d.]+)")
EBUR128_RE = re.compile(r"\bt:\s*([\d.]+)\s+.*?\bM:\s*([-\d.]+)")
DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):([\d.]+)")

_FRAME_W = 320
_FRAME_H = 180
# Inset corner boxes (name, x0, y0, x1, y1) inside 320x180 grayscale frames
_CORNERS: tuple[tuple[str, int, int, int, int], ...] = (
    ("TL", 6, 4, 96, 46),
    ("TR", _FRAME_W - 96, 4, _FRAME_W - 6, 46),
    ("BL", 6, _FRAME_H - 46, 96, _FRAME_H - 4),
    ("BR", _FRAME_W - 96, _FRAME_H - 46, _FRAME_W - 6, _FRAME_H - 4),
)


@dataclass
class RecordingSignals:
    """Cached multi-signal timeline extracted from a single ffmpeg pass."""
    duration: float | None = None
    blacks: list[tuple[float, float]] = field(default_factory=list)
    silences: list[tuple[float, float]] = field(default_factory=list)
    scene_cuts: list[tuple[float, float]] = field(default_factory=list)  # (time_sec, score)
    loudness: list[float] = field(default_factory=list)  # 1 value/sec (mean Momentary LUFS)
    logo_corner: str | None = None
    logo_scores: list[float] = field(default_factory=list)  # 1 value/sec [0..1]
    letterbox: list[float] = field(default_factory=list)  # 1 value/sec [0..1], high = dark bars
    credits_visual: list[float] = field(default_factory=list)  # 1 value/sec [0..1], high = dark text / scrolling credits
    audio_fp: str = ""  # base64-encoded uint32 Philips-Haitsma audio hashes (4 Hz)
    audio_fp_version: int = 2  # bump when audio_fp extraction algorithm changes


def parse_ffmpeg_events(stderr: str) -> tuple[list[tuple[float, float]], list[tuple[float, float]], float | None]:
    """Extract (black_intervals, silence_intervals, duration_sec) from ffmpeg filter output."""
    parsed = parse_ffmpeg_signals(stderr)
    return parsed.blacks, parsed.silences, parsed.duration


def parse_ffmpeg_signals(stderr: str) -> RecordingSignals:
    """Extract blacks, silences, full-framerate scene cuts, 1s LUFS loudness, and duration."""
    blacks: list[tuple[float, float]] = []
    silences: list[tuple[float, float]] = []
    scene_cuts: list[tuple[float, float]] = []
    lufs_buckets: dict[int, list[float]] = {}
    duration: float | None = None
    open_silence: float | None = None

    for line in stderr.splitlines():
        if duration is None:
            dm = DURATION_RE.search(line)
            if dm:
                h, m, s = int(dm.group(1)), int(dm.group(2)), float(dm.group(3))
                duration = h * 3600 + m * 60 + s
        bm = BLACK_RE.search(line)
        if bm:
            s, e = float(bm.group(1)), float(bm.group(2))
            if e >= s:
                blacks.append((s, e))
            continue
        cm = SCDET_RE.search(line)
        if cm:
            scene_cuts.append((float(cm.group(2)), float(cm.group(1))))
            continue
        em_lufs = EBUR128_RE.search(line)
        if em_lufs:
            t_sec = int(float(em_lufs.group(1)))
            val = float(em_lufs.group(2))
            if val > -70.0:
                lufs_buckets.setdefault(t_sec, []).append(val)
            continue
        sm = SILENCE_START_RE.search(line)
        if sm:
            open_silence = float(sm.group(1))
            continue
        em = SILENCE_END_RE.search(line)
        if em and open_silence is not None:
            e = float(em.group(1))
            if e >= open_silence:
                silences.append((open_silence, e))
            open_silence = None

    if open_silence is not None and duration is not None and duration >= open_silence:
        silences.append((open_silence, duration))

    loudness: list[float] = []
    if lufs_buckets:
        n_sec = max(max(lufs_buckets.keys()) + 1, int(duration) if duration else 0)
        loudness = [
            round(sum(lufs_buckets[t]) / len(lufs_buckets[t]), 2) if t in lufs_buckets else -70.0
            for t in range(n_sec)
        ]

    return RecordingSignals(
        duration=duration,
        blacks=blacks,
        silences=silences,
        scene_cuts=scene_cuts,
        loudness=loudness,
    )


def detect_logo_scores(corners_per_frame: list[list[bytes]]) -> tuple[str | None, list[float]]:
    """Auto-learn a stationary corner broadcast logo via 2D signed gradients and score each 1fps frame.

    Uses geometric mean of horizontal and vertical edge energy (`sqrt(ex * ey)`) so 1D
    letterbox/pillarbox bars are rejected while 2D channel logos stand out cleanly.
    Returns `(corner_name, scores)` or `(None, [])` if no reliable broadcast logo is present.
    """
    if not corners_per_frame or not corners_per_frame[0]:
        return None, []
    n = len(corners_per_frame[0])
    if n < 30:
        return None, []

    step = max(1, n // 400)
    sample_idx = list(range(0, n, step))
    ns = len(sample_idx)

    best = None
    best_score_2d = 0.0

    for ci, (name, x0, y0, x1, y1) in enumerate(_CORNERS):
        cw, ch = x1 - x0, y1 - y0
        gw, gh = cw - 1, ch - 1
        m = gw * gh
        sum_dx = [0.0] * m
        sum_dy = [0.0] * m
        patches = corners_per_frame[ci]
        for idx in sample_idx:
            p = patches[idx]
            k = 0
            for y in range(gh):
                row = y * cw
                nrow = (y + 1) * cw
                for x in range(gw):
                    v = p[row + x]
                    sum_dx[k] += p[row + x + 1] - v
                    sum_dy[k] += p[nrow + x] - v
                    k += 1
        mdx = [v / ns for v in sum_dx]
        mdy = [v / ns for v in sum_dy]
        mask = [k for k in range(m) if (mdx[k] * mdx[k] + mdy[k] * mdy[k]) >= 16.0]
        if len(mask) < 15:
            continue
        ex = sum(abs(mdx[k]) for k in mask)
        ey = sum(abs(mdy[k]) for k in mask)
        score_2d = math.sqrt(ex * ey)
        density = score_2d / len(mask)
        if score_2d > best_score_2d and score_2d >= 350.0 and density >= 5.5:
            best_score_2d = score_2d
            best = (ci, name, cw, gw, mask, mdx, mdy)

    if best is None:
        return None, []

    ci, name, cw, gw, mask, mdx, mdy = best
    offsets = [((k // gw) * cw + (k % gw), mdx[k], mdy[k]) for k in mask]
    tmpl_norm_sq = sum(tx * tx + ty * ty for _, tx, ty in offsets)
    if tmpl_norm_sq < 1e-6:
        return None, []
    tmpl_norm = math.sqrt(tmpl_norm_sq)

    scores: list[float] = []
    for p in corners_per_frame[ci]:
        dot = 0.0
        fnorm_sq = 0.0
        for off, tx, ty in offsets:
            v = p[off]
            gx = p[off + 1] - v
            gy = p[off + cw] - v
            dot += gx * tx + gy * ty
            fnorm_sq += gx * gx + gy * gy
        if fnorm_sq < 1e-6:
            scores.append(0.0)
        else:
            fnorm = math.sqrt(fnorm_sq)
            cos = dot / (fnorm * tmpl_norm)
            mag = min(1.0, fnorm / (tmpl_norm * 0.5))
            scores.append(round(max(0.0, cos * mag), 3))

    present_ratio = sum(1 for s in scores if s >= 0.45) / n
    if present_ratio < 0.25:
        return None, []
    return name, scores


def _frame_letterbox_score(buf: bytes) -> float:
    """Return [0..1] indicating dark top+bottom letterbox bars vs middle content."""
    # Sample top 10% (rows 2..18), bottom 10% (rows 162..178), and middle (rows 50..130)
    top = buf[2 * _FRAME_W : 18 * _FRAME_W : 16]
    bot = buf[162 * _FRAME_W : 178 * _FRAME_W : 16]
    mid = buf[50 * _FRAME_W : 130 * _FRAME_W : 32]
    if not top or not mid:
        return 0.0
    bar_luma = (sum(top) + sum(bot)) / (len(top) + len(bot))
    mid_luma = sum(mid) / len(mid)
    if mid_luma < 18.0:
        return 0.0  # whole frame is dark, not specifically letterboxed
    # Strong letterbox when bars are near black (<= 22) while content is brighter
    if bar_luma >= 32.0:
        return 0.0
    return round(max(0.0, min(1.0, (32.0 - bar_luma) / 16.0)), 3)


def _frame_credits_features(buf: bytes) -> tuple[float, list[float]]:
    """Extract (dark_text_score, row_profile) from a 320x180 grayscale frame.

    Samples rows 20..158 (step 2) and cols 32..284 (step 4) for speed (~4.5k px/frame).
    """
    dark = 0
    bright_edges = 0
    total = 0
    profile: list[float] = []
    for y in range(20, 160, 2):
        row_off = y * _FRAME_W
        row = buf[row_off + 32 : row_off + 288 : 4]
        n_col = len(row)
        if not n_col:
            continue
        profile.append(sum(row) / n_col)
        prev = row[0]
        for v in row:
            if v <= 42:
                dark += 1
            elif v >= 105 and abs(v - prev) >= 40:
                bright_edges += 1
            prev = v
        total += n_col
    if total == 0:
        return 0.0, profile
    dark_frac = dark / total
    edge_frac = bright_edges / total
    # Classic credits: >=55% dark background + 0.6%..38% crisp bright text strokes
    dark_part = _clamp((dark_frac - 0.55) / 0.30)
    edge_part = _clamp((edge_frac - 0.006) / 0.04) * _clamp((0.40 - edge_frac) / 0.15)
    return dark_part * edge_part, profile


def _scroll_up_score(prev_prof: list[float], cur_prof: list[float]) -> float:
    """Detect upward vertical scrolling between two consecutive 1fps row profiles."""
    n = min(len(prev_prof), len(cur_prof))
    if n < 24:
        return 0.0

    def _corr(a: list[float], b: list[float]) -> float:
        m = len(a)
        ma = sum(a) / m
        mb = sum(b) / m
        num = 0.0
        va = 0.0
        vb = 0.0
        for x, y in zip(a, b):
            dx = x - ma
            dy = y - mb
            num += dx * dy
            va += dx * dx
            vb += dy * dy
        if va < 4.0 * m or vb < 4.0 * m:
            return 0.0  # flat/blank frame
        return num / math.sqrt(va * vb)

    c0 = _corr(prev_prof[:n], cur_prof[:n])
    best = 0.0
    # Shift in 2-px row steps: 1..8 => 2..16 px/s upward scroll at 180p
    for s in range(1, 9):
        c = _corr(prev_prof[s:n], cur_prof[: n - s])
        if c > best:
            best = c
    if best >= 0.72 and best > c0 + 0.08:
        return _clamp((best - 0.65) / 0.30)
    return 0.0


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if x < lo else (hi if x > hi else x)


def _median(vals: list[float]) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    return s[len(s) // 2]


def _median_smooth(values: list[float], radius: int = 2) -> list[float]:
    n = len(values)
    out: list[float] = []
    for i in range(n):
        win = sorted(values[max(0, i - radius) : min(n, i + radius + 1)])
        out.append(win[len(win) // 2])
    return out


def _overlaps_near(a: tuple[float, float], b: tuple[float, float], tol: float) -> bool:
    return a[0] <= b[1] + tol and b[0] <= a[1] + tol


def _silences_bridge(silences: list[tuple[float, float]], a: float, b: float, max_silent_gap: float = 55.0) -> bool:
    """True if [a, b] has regular silence transitions (typical spot cadence, no long uninterrupted scene)."""
    pts = [a, *(s[0] for s in silences if a < s[0] < b), b]
    return all(pts[i + 1] - pts[i] <= max_silent_gap for i in range(len(pts) - 1))


def _fit_len(arr: list[float], n: int) -> list[float]:
    if len(arr) >= n:
        return arr[:n]
    return arr + [arr[-1]] * (n - len(arr))


def _build_per_second_scores(
    n: int,
    blacks: list[tuple[float, float]],
    silences: list[tuple[float, float]],
    logo_scores: list[float] | None,
    scene_cuts: list[tuple[float, float]] | None,
    loudness: list[float] | None,
    letterbox: list[float] | None,
    anchor_tolerance: float,
) -> tuple[list[float], bool]:
    """Combine all available signals into a weighted per-second commercial score in [0..1].

    Returns `(ad_scores, has_logo)`.
    """
    logo_arr = _fit_len(logo_scores, n) if (logo_scores and len(logo_scores) >= 30) else None
    has_logo = bool(logo_arr and sum(1 for s in logo_arr if s >= 0.45) / n >= 0.25)

    # 1. Logo absence signal
    s_logo: list[float] | None = None
    if has_logo and logo_arr is not None:
        med = _median_smooth(logo_arr, radius=2)
        s_logo = [_clamp((0.50 - v) / 0.40) for v in med]

    # 2. Letterbox change signal (only active if the show itself is letterboxed >= 50% of runtime)
    s_lbox: list[float] | None = None
    if letterbox and len(letterbox) >= 30:
        lb_med = _median_smooth(_fit_len(letterbox, n), radius=3)
        if _median(lb_med) >= 0.65:
            s_lbox = [_clamp((0.55 - v) / 0.40) for v in lb_med]

    # 3. Audio loudness & compression signal
    s_loud: list[float] | None = None
    if loudness and len(loudness) >= 30:
        valid = [v for v in loudness[:n] if v > -60.0]
        if len(valid) >= 30:
            # Pad/trim to n
            arr = (loudness[:n] + [valid[-1]] * max(0, n - len(loudness)))[:n]
            # 21s rolling mean and std
            roll_mean = [0.0] * n
            roll_std = [0.0] * n
            for i in range(n):
                win = [v for v in arr[max(0, i - 10) : min(n, i + 11)] if v > -60.0]
                if win:
                    mu = sum(win) / len(win)
                    roll_mean[i] = mu
                    roll_std[i] = math.sqrt(sum((v - mu) ** 2 for v in win) / len(win))
                else:
                    roll_mean[i] = -70.0
                    roll_std[i] = 0.0
            base_mean = _median([v for v in roll_mean if v > -60.0])
            base_std = max(1.0, _median([v for v in roll_std if v > 0.0]))
            s_loud = [
                _clamp(
                    0.70 * _clamp((roll_mean[i] - (base_mean + 0.5)) / 4.5)
                    + 0.30 * _clamp((base_std - roll_std[i]) / base_std)
                )
                for i in range(n)
            ]

    # 4. Full-framerate hard scene-cut density (30s centered window)
    s_cuts: list[float] | None = None
    if scene_cuts:
        cut_bins = [0] * n
        for t, sc in scene_cuts:
            idx = int(t)
            if 0 <= idx < n and sc >= 12.0:
                cut_bins[idx] += 1
        # Prefix sum for O(n) 30s window count
        pref = [0] * (n + 1)
        for i in range(n):
            pref[i + 1] = pref[i] + cut_bins[i]
        rates = [pref[min(n, i + 15)] - pref[max(0, i - 15)] for i in range(n)]
        base_rate = max(2.0, _median([float(r) for r in rates]))
        s_cuts = [_clamp((rates[i] - base_rate) / max(4.0, base_rate)) for i in range(n)]

    # 5. Black + silence transition density (45s centered window)
    s_bs: list[float] | None = None
    if blacks or silences:
        ev_bins = [0.0] * n
        for b in blacks:
            idx = int(b[0])
            if 0 <= idx < n:
                strong = any(_overlaps_near(b, s, anchor_tolerance) for s in silences)
                ev_bins[idx] += 0.45 if strong else 0.25
        for s in silences:
            idx = int(s[0])
            if 0 <= idx < n:
                ev_bins[idx] += 0.10
        pref_ev = [0.0] * (n + 1)
        for i in range(n):
            pref_ev[i + 1] = pref_ev[i] + ev_bins[i]
        s_bs = [_clamp(pref_ev[min(n, i + 23)] - pref_ev[max(0, i - 22)]) for i in range(n)]

    # Assemble active channels with adaptive weights
    channels: list[tuple[float, list[float]]] = []
    if s_logo is not None:
        channels.append((0.55, s_logo))
        if s_lbox is not None:
            channels.append((0.20, s_lbox))
        if s_loud is not None:
            channels.append((0.15, s_loud))
        if s_cuts is not None:
            channels.append((0.15, s_cuts))
        if s_bs is not None:
            channels.append((0.15, s_bs))
    else:
        if s_lbox is not None:
            channels.append((0.35, s_lbox))
        if s_loud is not None:
            channels.append((0.30, s_loud))
        if s_cuts is not None:
            channels.append((0.30, s_cuts))
        if s_bs is not None:
            channels.append((0.40, s_bs))

    if not channels:
        return [0.0] * n, False

    total_w = sum(w for w, _ in channels)
    ad_scores = [
        sum(w * arr[i] for w, arr in channels) / total_w
        for i in range(n)
    ]
    return ad_scores, has_logo


def _snap_boundary(
    t: float,
    blacks: list[tuple[float, float]],
    silences: list[tuple[float, float]],
    scene_cuts: list[tuple[float, float]] | None,
    *,
    is_start: bool,
    anchor_tolerance: float = 1.5,
) -> float:
    """Refine a 1-second boundary using full-framerate black frames, `scdet` cuts, and silences."""
    # Tighter windows avoid jumping to an adjacent spot boundary
    lo = t - (2.5 if is_start else 3.5)
    hi = t + (3.5 if is_start else 2.0)

    cand_blacks = [b for b in blacks if lo <= (b[0] if is_start else b[1]) <= hi]
    if cand_blacks:
        strong = [b for b in cand_blacks if any(_overlaps_near(b, s, anchor_tolerance) for s in silences)]
        pool = strong or cand_blacks
        chosen = min(pool, key=lambda b: abs((b[0] if is_start else b[1]) - t))
        return chosen[0] if is_start else chosen[1]

    if scene_cuts:
        cand_cuts = [(ct, sc) for ct, sc in scene_cuts if lo <= ct <= hi and sc >= 14.0]
        if cand_cuts:
            with_sil = [
                (ct, sc) for ct, sc in cand_cuts
                if any(_overlaps_near((ct, ct), s, 1.0) for s in silences)
            ]
            if with_sil:
                return min(with_sil, key=lambda c: abs(c[0] - t))[0]
            # Only snap to an unaccompanied hard cut if it is right on the transition (<= 2.0s)
            near_strong = [(ct, sc) for ct, sc in cand_cuts if sc >= 22.0 and abs(ct - t) <= 2.0]
            if near_strong:
                return min(near_strong, key=lambda c: abs(c[0] - t))[0]

    # Silence right on the 1s transition (<= 1.5s) gives sub-second precision without jumping to next spot
    near_sils = [s for s in silences if abs((s[0] if is_start else s[1]) - t) <= 1.5]
    if near_sils:
        chosen = min(near_sils, key=lambda s: abs((s[0] if is_start else s[1]) - t))
        return chosen[0] if is_start else chosen[1]

    return t


def _find_breaks_multisignal(
    blacks: list[tuple[float, float]],
    silences: list[tuple[float, float]],
    duration: float | None,
    *,
    logo_scores: list[float] | None,
    scene_cuts: list[tuple[float, float]] | None,
    loudness: list[float] | None,
    letterbox: list[float] | None,
    min_break: float,
    max_break: float,
    merge_gap: float,
    anchor_tolerance: float,
) -> list[dict]:
    """Per-second weighted multi-signal fusion with two-threshold hysteresis & cut snapping."""
    lengths = [len(x) for x in (logo_scores, loudness, letterbox) if x]
    if duration is not None:
        lengths.append(int(duration))
    n = max(lengths) if lengths else 0
    if n < int(min_break):
        return []

    ad_scores, has_logo = _build_per_second_scores(
        n, blacks, silences, logo_scores, scene_cuts, loudness, letterbox, anchor_tolerance
    )
    # Two-threshold hysteresis (enter higher, exit lower) prevents chatter at boundaries
    enter_th = 0.55 if has_logo else 0.52
    exit_th = 0.36 if has_logo else 0.35

    raw: list[list[float]] = []
    in_ad = False
    start = 0
    for i, sc in enumerate(ad_scores):
        if not in_ad and sc >= enter_th:
            in_ad = True
            start = i
        elif in_ad and sc < exit_th:
            in_ad = False
            if i - start >= 8:
                raw.append([float(start), float(i)])
    if in_ad and n - start >= 8:
        raw.append([float(start), float(n)])

    if not raw:
        return []

    # Trim leading/trailing ramp seconds when logo is available so boundaries sit right on logo drop/re-entry
    if has_logo and logo_scores is not None:
        logo_med = _median_smooth(_fit_len(logo_scores, n), radius=2)
        for seg in raw:
            s_i, e_i = int(seg[0]), int(seg[1])
            while s_i > 0 and logo_med[s_i - 1] < 0.40 and (int(seg[0]) - s_i) < 10:
                s_i -= 1
            while s_i < e_i and logo_med[s_i] >= 0.40:
                s_i += 1
            while e_i < n and logo_med[e_i] < 0.40 and (e_i - int(seg[1])) < 10:
                e_i += 1
            while e_i > s_i and logo_med[e_i - 1] >= 0.40:
                e_i -= 1
            seg[0], seg[1] = float(s_i), float(e_i)
        raw = [seg for seg in raw if seg[1] - seg[0] >= 8.0]
        if not raw:
            return []

    # Merge across short mid-break bumpers (<= 15s always; <= merge_gap with corroboration)
    merged: list[list[float]] = [raw[0]]
    for s, e in raw[1:]:
        prev_s, prev_e = merged[-1]
        gap = s - prev_e
        if (e - prev_s) <= max_break:
            if gap <= 15.0:
                merged[-1][1] = e
                continue
            if gap <= merge_gap:
                i0, i1 = int(prev_e), min(n, int(s))
                island_score = sum(ad_scores[i0:i1]) / max(1, i1 - i0)
                has_black = any(prev_e - 1.0 <= b[0] <= s + 1.0 for b in blacks)
                if island_score >= 0.22 or has_black:
                    merged[-1][1] = e
                    continue
        merged.append([s, e])

    out: list[dict] = []
    for s, e in merged:
        dur_seg = e - s
        if dur_seg < min_break:
            continue
        if dur_seg > max_break:
            log.warning("Skipping candidate break %.1f..%.1fs (%.0fs > max_break %.0fs)", s, e, dur_seg, max_break)
            continue

        i0, i1 = max(0, int(s)), min(n, int(e))
        conf = sum(ad_scores[i0:i1]) / max(1, i1 - i0)
        if conf < 0.50:
            continue

        snapped_s = 0.0 if s <= 5.0 else _snap_boundary(
            s, blacks, silences, scene_cuts, is_start=True, anchor_tolerance=anchor_tolerance
        )
        if duration is not None and e >= duration - 5.0:
            snapped_e = duration
        else:
            snapped_e = _snap_boundary(
                e, blacks, silences, scene_cuts, is_start=False, anchor_tolerance=anchor_tolerance
            )

        if duration is not None:
            snapped_s = max(0.0, min(snapped_s, duration))
            snapped_e = max(0.0, min(snapped_e, duration))
        if min_break <= (snapped_e - snapped_s) <= max_break:
            out.append({
                "start": round(snapped_s, 1),
                "end": round(snapped_e, 1),
                "label": "ad",
                "confidence": round(conf, 2),
            })

    return out


def _find_breaks_black_silence(
    blacks: list[tuple[float, float]],
    silences: list[tuple[float, float]],
    duration: float | None = None,
    *,
    min_break: float = 45.0,
    max_break: float = 1200.0,
    max_gap: float = 75.0,
    merge_gap: float = 45.0,
    anchor_tolerance: float = 1.5,
) -> list[dict]:
    """Fallback heuristic when only black+silence events are available."""
    if not blacks and not silences:
        return []

    events: list[tuple[float, float, bool]] = []
    for b in sorted(blacks):
        strong = any(_overlaps_near(b, s, anchor_tolerance) for s in silences)
        events.append((b[0], b[1], strong))

    if not events:
        return []

    clusters: list[list[tuple[float, float, bool]]] = [[events[0]]]
    for ev in events[1:]:
        if ev[0] - clusters[-1][-1][1] <= max_gap:
            clusters[-1].append(ev)
        else:
            clusters.append([ev])

    sorted_silences = sorted(silences)
    boundaries: list[tuple[float, float, int]] = []
    for cl in clusters:
        strong_indices = [i for i, (_, _, strong) in enumerate(cl) if strong]
        s, e = cl[0][0], cl[-1][1]
        if len(strong_indices) >= 2:
            boundaries.append((s, e, len(strong_indices)))
        elif len(cl) >= 2 and (strong_indices or any(_overlaps_near((s, e), sil, 4.0) for sil in sorted_silences)):
            boundaries.append((s, e, max(1, len(strong_indices))))

    bridged: list[tuple[float, float, bool]] = []
    i = 0
    while i < len(boundaries):
        s, e, sc = boundaries[i]
        if (e - s) < min_break and i + 1 < len(boundaries):
            ns, ne, _ = boundaries[i + 1]
            if 60.0 <= (ns - e) <= 480.0 and (ne - s) <= max_break and _silences_bridge(sorted_silences, e, ns):
                bridged.append((s, ne, True))
                i += 2
                continue
        if sc >= 2:
            bridged.append((s, e, False))
        i += 1

    raw_blocks: list[tuple[float, float]] = []
    for start, end, was_bridged in bridged:
        if start <= 180.0 and _silences_bridge(sorted_silences, 0.0, start, max_silent_gap=45.0):
            start = 0.0
        if not was_bridged:
            orig_end = prev = end
            for ss, se in sorted_silences:
                if prev < ss <= orig_end + merge_gap and (ss - prev) <= 25.0 and (se - start) <= max_break:
                    end = prev = max(end, se)
        if min_break <= (end - start) <= max_break:
            raw_blocks.append((start, end))

    if not raw_blocks:
        return []

    merged: list[list[float]] = [[raw_blocks[0][0], raw_blocks[0][1]]]
    for s, e in raw_blocks[1:]:
        if s - merged[-1][1] <= merge_gap and (e - merged[-1][0]) <= max_break:
            merged[-1][1] = e
        else:
            merged.append([s, e])

    out: list[dict] = []
    for s, e in merged:
        if duration is not None:
            s = max(0.0, min(s, duration))
            e = max(0.0, min(e, duration))
        if e - s >= min_break:
            out.append({"start": round(s, 1), "end": round(e, 1), "label": "ad"})
    return out


def find_ad_breaks(
    blacks: list[tuple[float, float]],
    silences: list[tuple[float, float]],
    duration: float | None = None,
    *,
    logo_scores: list[float] | None = None,
    scene_cuts: list[tuple[float, float]] | None = None,
    loudness: list[float] | None = None,
    letterbox: list[float] | None = None,
    min_break: float = 45.0,
    max_break: float = 1200.0,
    max_gap: float = 75.0,
    merge_gap: float = 45.0,
    anchor_tolerance: float = 1.5,
) -> list[dict]:
    """Detect commercial break intervals via weighted multi-signal fusion or black+silence fallback."""
    if logo_scores or scene_cuts or loudness or letterbox:
        return _find_breaks_multisignal(
            blacks,
            silences,
            duration,
            logo_scores=logo_scores,
            scene_cuts=scene_cuts,
            loudness=loudness,
            letterbox=letterbox,
            min_break=min_break,
            max_break=max_break,
            merge_gap=merge_gap,
            anchor_tolerance=anchor_tolerance,
        )
    return _find_breaks_black_silence(
        blacks,
        silences,
        duration,
        min_break=min_break,
        max_break=max_break,
        max_gap=max_gap,
        merge_gap=merge_gap,
        anchor_tolerance=anchor_tolerance,
    )


def signals_cache_path(video_path: Path | str) -> Path:
    return Path(video_path).with_suffix(".signals.json")


def load_cached_signals(video_path: Path | str) -> RecordingSignals | None:
    """Load cached RecordingSignals if present and matching video size/mtime + schema version."""
    vp = Path(video_path)
    cp = signals_cache_path(vp)
    if not cp.exists() or not vp.exists():
        return None
    try:
        st = vp.stat()
        raw = json.loads(cp.read_text(encoding="utf-8"))
        if (
            raw.get("version") not in (2, SIGNALS_CACHE_VERSION)
            or raw.get("file_size") != st.st_size
            or raw.get("file_mtime") != int(st.st_mtime)
        ):
            return None
        s = raw["signals"]
        return RecordingSignals(
            duration=s.get("duration"),
            blacks=[tuple(x) for x in s.get("blacks", [])],
            silences=[tuple(x) for x in s.get("silences", [])],
            scene_cuts=[tuple(x) for x in s.get("scene_cuts", [])],
            loudness=s.get("loudness", []),
            logo_corner=s.get("logo_corner"),
            logo_scores=s.get("logo_scores", []),
            letterbox=s.get("letterbox", []),
            credits_visual=s.get("credits_visual", []),
            audio_fp=s.get("audio_fp", ""),
            audio_fp_version=int(s.get("audio_fp_version", 1)) if s.get("audio_fp") else 2,
        )
    except Exception as exc:
        log.debug("Ignoring invalid signals cache %s: %s", cp.name, exc)
        return None


def save_cached_signals(video_path: Path | str, signals: RecordingSignals) -> None:
    """Persist RecordingSignals alongside the video file for fast re-analysis."""
    vp = Path(video_path)
    if not vp.exists():
        return
    try:
        st = vp.stat()
        payload = {
            "version": SIGNALS_CACHE_VERSION,
            "file_size": st.st_size,
            "file_mtime": int(st.st_mtime),
            "signals": asdict(signals),
        }
        signals_cache_path(vp).write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    except OSError as exc:
        log.debug("Could not write signals cache for %s: %s", vp.name, exc)


def _extract_signals_streaming(
    cmd: list[str], *, creationflags: int, timeout: int
) -> tuple[str, list[list[bytes]], list[float], list[float]]:
    """Run ffmpeg with a hard wall-clock timeout, streaming 1fps frames while draining stderr."""
    kw: dict = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
    if creationflags:
        kw["creationflags"] = creationflags
    proc = subprocess.Popen(cmd, **kw)
    timed_out = threading.Event()

    def _on_timeout() -> None:
        timed_out.set()
        try:
            proc.kill()
        except OSError:
            pass

    timer = threading.Timer(timeout, _on_timeout)
    timer.daemon = True
    timer.start()

    err_chunks: list[bytes] = []

    def _drain_stderr() -> None:
        assert proc.stderr is not None
        try:
            while True:
                chunk = proc.stderr.read(65536)
                if not chunk:
                    break
                err_chunks.append(chunk)
        except OSError:
            pass

    th = threading.Thread(target=_drain_stderr, daemon=True)
    th.start()

    frame_size = _FRAME_W * _FRAME_H
    corners: list[list[bytes]] = [[] for _ in _CORNERS]
    letterbox: list[float] = []
    credits_visual: list[float] = []
    prev_prof: list[float] | None = None
    assert proc.stdout is not None
    try:
        while True:
            buf = proc.stdout.read(frame_size)
            if len(buf) < frame_size:
                break
            for ci, (_, x0, y0, x1, y1) in enumerate(_CORNERS):
                corners[ci].append(b"".join(buf[y * _FRAME_W + x0 : y * _FRAME_W + x1] for y in range(y0, y1)))
            letterbox.append(_frame_letterbox_score(buf))
            dark_text, prof = _frame_credits_features(buf)
            scroll = _scroll_up_score(prev_prof, prof) if prev_prof is not None else 0.0
            prev_prof = prof
            score = (0.65 * dark_text + 0.55 * scroll) if dark_text > 0.15 else (0.75 * scroll)
            credits_visual.append(round(_clamp(score), 3))
    except Exception:
        try:
            proc.kill()
        except OSError:
            pass
        raise
    finally:
        timer.cancel()
        try:
            proc.stdout.close()
        except OSError:
            pass
        th.join(timeout=10)
        try:
            rc = proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            rc = proc.wait(timeout=5)

    if timed_out.is_set():
        raise subprocess.TimeoutExpired(cmd, timeout)

    stderr = b"".join(err_chunks).decode("utf-8", "replace")
    if rc != 0 and "Duration:" not in stderr:
        raise RuntimeError(f"ffmpeg exited with {rc}: {stderr[-300:]}")
    return stderr, corners, letterbox, credits_visual


def extract_recording_signals(
    ffmpeg: str,
    path: Path | str,
    *,
    timeout: int = 900,
    background: bool = True,
    use_cache: bool = True,
    force_refresh: bool = False,
) -> RecordingSignals:
    """Extract (or load cached) multi-signal timeline for `path`."""
    p = Path(path)
    prev_audio_fp = ""
    prev_audio_fp_version = 2
    if use_cache or force_refresh:
        cached = load_cached_signals(p)
        if cached is not None:
            if not force_refresh:
                return cached
            prev_audio_fp = cached.audio_fp or ""
            prev_audio_fp_version = cached.audio_fp_version

    cmd = [ffmpeg, "-hide_banner", "-nostats"]
    if background:
        cmd += ["-threads", "2"]
    cmd += [
        "-i", str(p),
        "-vf", f"scale={_FRAME_W}:{_FRAME_H},blackdetect=d=0.04:pix_th=0.15,scdet=t=12:s=0,fps=1,format=gray",
        "-an", "-f", "rawvideo", "-pix_fmt", "gray", "-",
        "-vn", "-af", "silencedetect=n=-35dB:d=0.18,ebur128=framelog=info", "-f", "null", "-",
    ]
    creationflags = 0
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        creationflags = subprocess.CREATE_NO_WINDOW
        if background:
            creationflags |= getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x4000)

    stderr, corners, letterbox, credits_visual = _extract_signals_streaming(cmd, creationflags=creationflags, timeout=timeout)
    signals = parse_ffmpeg_signals(stderr)
    corner_name, logo_scores = detect_logo_scores(corners)
    signals.logo_corner = corner_name
    signals.logo_scores = logo_scores
    signals.letterbox = letterbox
    signals.credits_visual = credits_visual
    if prev_audio_fp:
        signals.audio_fp = prev_audio_fp
        signals.audio_fp_version = prev_audio_fp_version
    if use_cache or force_refresh:
        save_cached_signals(p, signals)
    return signals


def detect_ads(
    ffmpeg: str,
    path: Path | str,
    *,
    run=None,
    timeout: int = 900,
    background: bool = True,
    use_cache: bool = True,
    force_refresh: bool = False,
) -> list[dict]:
    """Run single-pass multi-signal ad detection on `path` and return detected ad breaks.

    `background=True` throttles threads & process priority for post-recording scans;
    `background=False` runs at full speed for manual re-analysis.
    """
    p = Path(path)
    if run is not None:
        cmd = [ffmpeg, "-hide_banner", "-nostats"]
        if background:
            cmd += ["-threads", "2"]
        cmd += [
            "-i", str(p),
            "-vf", f"scale={_FRAME_W}:{_FRAME_H},blackdetect=d=0.04:pix_th=0.15,scdet=t=12:s=0,fps=1,format=gray",
            "-an", "-f", "rawvideo", "-pix_fmt", "gray", "-",
            "-vn", "-af", "silencedetect=n=-35dB:d=0.18,ebur128=framelog=info", "-f", "null", "-",
        ]
        kw: dict = {"capture_output": True, "timeout": timeout}
        if hasattr(subprocess, "CREATE_NO_WINDOW"):
            flags = subprocess.CREATE_NO_WINDOW
            if background:
                flags |= getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x4000)
            kw["creationflags"] = flags
        res = run(cmd, **kw)
        stderr = (res.stderr or b"").decode("utf-8", "replace")
        if res.returncode != 0 and "Duration:" not in stderr:
            raise RuntimeError(f"ffmpeg exited with {res.returncode}: {stderr[-300:]}")
        signals = parse_ffmpeg_signals(stderr)
        return find_ad_breaks(
            signals.blacks,
            signals.silences,
            signals.duration,
            scene_cuts=signals.scene_cuts or None,
            loudness=signals.loudness or None,
        )

    signals = extract_recording_signals(ffmpeg, p, timeout=timeout, background=background,
                                        use_cache=use_cache, force_refresh=force_refresh)
    log.info(
        "Ad scan %s: dur=%.0fs logo=%s blacks=%d silences=%d cuts=%d lufs=%d",
        p.name,
        signals.duration or 0.0,
        signals.logo_corner or "none",
        len(signals.blacks),
        len(signals.silences),
        len(signals.scene_cuts),
        len(signals.loudness),
    )
    return find_ad_breaks(
        signals.blacks,
        signals.silences,
        signals.duration,
        logo_scores=signals.logo_scores or None,
        scene_cuts=signals.scene_cuts or None,
        loudness=signals.loudness or None,
        letterbox=signals.letterbox or None,
    )
