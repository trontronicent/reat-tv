"""Intro, credits, and preroll marker detection for finished DVR recordings.

Zero heavy dependencies (pure Python + ffmpeg):
  - Compact Philips-Haitsma 32-bit audio fingerprints (4 Hz) cached inside `<rec>.signals.json`
  - EPG-anchored search zones (using pad_start_min, pad_end_min, stop - start) to structurally
    prevent false matches on previous-episode credits in preroll or next-episode intros in postroll
  - Same-zone cross-episode audio matching for series intros & outros (immune to back-to-back
    episode recording overlap)
  - Single-episode visual/audio heuristic fallback for credits (movies & shows with varying outros)
  - Preroll detection (ad end / previous-episode credits / broadcast transition) guarded against
    cutting into the actual show or intro
"""
from __future__ import annotations

import array
import base64
import logging
import math
import subprocess
import sys
import threading
from pathlib import Path

from app import comskip
from app.comskip import RecordingSignals

log = logging.getLogger("dvr")

AUDIO_FP_VERSION = 2  # v2: 500 ms Welch-averaged 4 kHz sub-frames (phase-shift invariant)
FP_RATE = 4           # hashes per second (0.25 s resolution)
AUDIO_SR = 4000       # 4 kHz mono PCM (Nyquist 2000 Hz = Philips-Haitsma 187..1969 Hz band)
HOP_SAMPLES = AUDIO_SR // FP_RATE  # 1000 samples = 0.25 s
SUB_HOP_SAMPLES = 250              # 62.5 ms sub-frame step (4 sub-frames per hop)
WELCH_SUBFRAMES = 8                # 8 x 62.5 ms = 500 ms overlapping Welch window (eliminates sub-hop phase blindness)
FFT_N = 256                        # 64 ms sub-frame window (15.625 Hz bin spacing)
_NUM_BANDS = 17                    # 17 bands -> 16 spectral-slope bits + 16 temporal-delta bits = 32-bit hash

# Precompute Hann window, bit-reversal permutation, radix-2 twiddles, and log-spaced band bins
_FFT_BITS = FFT_N.bit_length() - 1
_HANN = [0.5 * (1.0 - math.cos(2.0 * math.pi * i / (FFT_N - 1))) for i in range(FFT_N)]
_BITREV = [int(f"{i:0{_FFT_BITS}b}"[::-1], 2) for i in range(FFT_N)]
_TWIDDLES: list[list[tuple[float, float]]] = []
_size = 2
while _size <= FFT_N:
    half = _size // 2
    step = -2.0 * math.pi / _size
    _TWIDDLES.append([(math.cos(step * k), math.sin(step * k)) for k in range(half)])
    _size <<= 1


def _build_band_edges() -> list[tuple[int, int]]:
    """17 log-spaced frequency bands spanning bins 12..126 (~187 Hz .. 1969 Hz)."""
    lo, hi = 12.0, float(FFT_N // 2 - 2)
    max_bin = FFT_N // 2
    ratio = (hi / lo) ** (1.0 / _NUM_BANDS)
    edges: list[tuple[int, int]] = []
    for b in range(_NUM_BANDS):
        f0 = int(round(lo * (ratio ** b)))
        f1 = int(round(lo * (ratio ** (b + 1))))
        if f1 <= f0:
            f1 = f0 + 1
        edges.append((min(f0, max_bin - 1), min(f1, max_bin)))
    return edges


_BAND_EDGES = _build_band_edges()


def _fft_power_pair(win_a: list[float], win_b: list[float]) -> tuple[list[float], list[float]]:
    """Compute power spectra of two real frames in one complex radix-2 FFT (2x speedup)."""
    re = [win_a[idx] for idx in _BITREV]
    im = [win_b[idx] for idx in _BITREV]
    size = 2
    stage = 0
    while size <= FFT_N:
        half = size // 2
        tw = _TWIDDLES[stage]
        for start in range(0, FFT_N, size):
            for k in range(half):
                wr, wi = tw[k]
                i1 = start + k
                i2 = i1 + half
                tr = wr * re[i2] - wi * im[i2]
                ti = wr * im[i2] + wi * re[i2]
                re[i2] = re[i1] - tr
                im[i2] = im[i1] - ti
                re[i1] += tr
                im[i1] += ti
        size <<= 1
        stage += 1
    half_n = FFT_N // 2
    pa = [0.0] * (half_n + 1)
    pb = [0.0] * (half_n + 1)
    pa[0] = re[0] * re[0]
    pb[0] = im[0] * im[0]
    pa[half_n] = re[half_n] * re[half_n]
    pb[half_n] = im[half_n] * im[half_n]
    for k in range(1, half_n):
        nk = FFT_N - k
        rk, ik = re[k], im[k]
        rnk, ink = re[nk], im[nk]
        ar = 0.5 * (rk + rnk)
        ai = 0.5 * (ik - ink)
        br = 0.5 * (ik + ink)
        bi = 0.5 * (rnk - rk)
        pa[k] = ar * ar + ai * ai
        pb[k] = br * br + bi * bi
    return pa, pb


def fingerprint_pcm(samples: array.array | list[int]) -> list[int]:
    """Compute phase-robust Philips-Haitsma 32-bit audio hashes (4 Hz) from 4 kHz mono s16 PCM.

    Averages 8 overlapping 64 ms sub-frames (500 ms Welch window) per 250 ms hop so arbitrary
    sub-hop broadcast start offsets never fall into a blind gap between FFT windows.
    """
    n = len(samples)
    win_span = (WELCH_SUBFRAMES - 1) * SUB_HOP_SAMPLES + FFT_N
    if n < win_span + HOP_SAMPLES:
        return []
    n_sf = (n - FFT_N) // SUB_HOP_SAMPLES + 1
    inv_norm = 1.0 / 32768.0
    hann = _HANN
    band_edges = _BAND_EDGES
    zero_win = [0.0] * FFT_N
    sub_bands: list[list[float]] = [[] for _ in range(n_sf)]
    for sf in range(0, n_sf, 2):
        p1 = sf * SUB_HOP_SAMPLES
        w1 = [samples[p1 + i] * inv_norm * hann[i] for i in range(FFT_N)]
        if sf + 1 < n_sf:
            p2 = (sf + 1) * SUB_HOP_SAMPLES
            w2 = [samples[p2 + i] * inv_norm * hann[i] for i in range(FFT_N)]
            pa, pb = _fft_power_pair(w1, w2)
            sub_bands[sf] = [sum(pa[b0:b1]) for b0, b1 in band_edges]
            sub_bands[sf + 1] = [sum(pb[b0:b1]) for b0, b1 in band_edges]
        else:
            pa, _ = _fft_power_pair(w1, zero_win)
            sub_bands[sf] = [sum(pa[b0:b1]) for b0, b1 in band_edges]

    step_sf = HOP_SAMPLES // SUB_HOP_SAMPLES
    hashes: list[int] = []
    prev_bands: list[float] | None = None
    for idx in range(0, n_sf - WELCH_SUBFRAMES + 1, step_sf):
        raw_bands = [0.0] * _NUM_BANDS
        for k in range(WELCH_SUBFRAMES):
            sb = sub_bands[idx + k]
            for b in range(_NUM_BANDS):
                raw_bands[b] += sb[b]
        floor = sum(raw_bands) * 1e-4 + 1e-9
        bands = [math.log(e + floor) for e in raw_bands]
        if prev_bands is not None:
            h = 0
            for m in range(16):
                cur_slope = bands[m] - bands[m + 1]
                prev_slope = prev_bands[m] - prev_bands[m + 1]
                if cur_slope > 0.0:
                    h |= (1 << m)
                if (cur_slope - prev_slope) > 0.0:
                    h |= (1 << (16 + m))
            hashes.append(h)
        prev_bands = bands
    return hashes


def encode_fp(hashes: list[int]) -> str:
    if not hashes:
        return ""
    arr = array.array("I", hashes)
    if sys.byteorder != "little":
        arr.byteswap()
    return base64.b64encode(arr.tobytes()).decode("ascii")


def decode_fp(b64: str) -> list[int]:
    if not b64:
        return []
    try:
        raw = base64.b64decode(b64)
        arr = array.array("I")
        arr.frombytes(raw)
        if sys.byteorder != "little":
            arr.byteswap()
        return list(arr)
    except Exception:
        return []


def extract_audio_fingerprint(
    ffmpeg: str,
    path: Path | str,
    *,
    timeout: int = 300,
    background: bool = True,
) -> list[int]:
    """Stream 8 kHz mono PCM from ffmpeg and compute 4 Hz audio fingerprint hashes."""
    cmd = [ffmpeg, "-hide_banner", "-nostats", "-loglevel", "error"]
    if background:
        cmd += ["-threads", "2"]
    cmd += [
        "-i", str(path),
        "-vn", "-ac", "1", "-ar", str(AUDIO_SR),
        "-f", "s16le", "-",
    ]
    kw: dict = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        flags = subprocess.CREATE_NO_WINDOW
        if background:
            flags |= getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x4000)
        kw["creationflags"] = flags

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

    chunks: list[bytes] = []
    err_chunks: list[bytes] = []

    def _drain_err() -> None:
        assert proc.stderr is not None
        try:
            while True:
                c = proc.stderr.read(16384)
                if not c:
                    break
                err_chunks.append(c)
        except OSError:
            pass

    th = threading.Thread(target=_drain_err, daemon=True)
    th.start()
    assert proc.stdout is not None
    try:
        while True:
            c = proc.stdout.read(65536)
            if not c:
                break
            chunks.append(c)
    finally:
        timer.cancel()
        try:
            proc.stdout.close()
        except OSError:
            pass
        th.join(timeout=5)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

    if timed_out.is_set():
        raise subprocess.TimeoutExpired(cmd, timeout)

    raw = b"".join(chunks)
    if len(raw) < (FFT_N + HOP_SAMPLES) * 2:
        return []
    if len(raw) % 2:
        raw = raw[:-1]
    pcm = array.array("h")
    pcm.frombytes(raw)
    if sys.byteorder != "little":
        pcm.byteswap()
    return fingerprint_pcm(pcm)


def ensure_audio_fingerprint(
    ffmpeg: str,
    video_path: Path | str,
    signals: RecordingSignals,
    *,
    timeout: int = 300,
    background: bool = True,
    save: bool = True,
) -> list[int]:
    """Return decoded audio fingerprint, extracting & caching it into signals if absent or outdated."""
    if signals.audio_fp and signals.audio_fp_version == AUDIO_FP_VERSION:
        fp = decode_fp(signals.audio_fp)
        if fp:
            return fp
    fp = extract_audio_fingerprint(ffmpeg, video_path, timeout=timeout, background=background)
    if fp:
        signals.audio_fp = encode_fp(fp)
        signals.audio_fp_version = AUDIO_FP_VERSION
        if save:
            comskip.save_cached_signals(video_path, signals)
    return fp


# ---------------------------------------------------------------------------
# EPG-anchored search zones
# ---------------------------------------------------------------------------

def compute_zones(
    duration: float,
    *,
    pad_start_s: float = 0.0,
    pad_end_s: float = 0.0,
    ep_dur: float | None = None,
    media_type: str = "show",
) -> dict[str, tuple[float, float] | None]:
    """Compute EPG-anchored (lo, hi) search zones in seconds.

    Structurally separates preroll, intro, and credits so previous-episode credits in preroll
    and next-episode intros in postroll cannot leak into the wrong zone.
    """
    if duration <= 60.0:
        return {"preroll": None, "intro": None, "credits": None}
    pad_s = max(0.0, min(pad_start_s, duration * 0.45))
    pad_e = max(0.0, min(pad_end_s, duration * 0.45))
    nom_dur = ep_dur if (ep_dur is not None and ep_dur > 60.0) else max(60.0, duration - pad_s - pad_e)

    # Preroll zone: only meaningful if recording actually has start padding.
    # Allow up to +5 min EPG broadcast drift (capped by intro.start later in detect_preroll).
    preroll_zone: tuple[float, float] | None = None
    if pad_s >= 30.0:
        pr_hi = min(duration * 0.35, pad_s + 300.0)
        if pr_hi >= 30.0:
            preroll_zone = (0.0, pr_hi)

    # Intro zone: series only, anchored around expected show start, never reaching into postroll.
    # Cap at 22 min (1320 s) so shows with a cold open + commercial break before the title sequence still fit.
    intro_zone: tuple[float, float] | None = None
    if media_type == "show":
        in_lo = max(0.0, pad_s - 90.0)
        in_hi = min(duration - pad_e - 60.0, pad_s + min(0.42 * nom_dur, 1320.0))
        if in_hi - in_lo >= 30.0:
            intro_zone = (in_lo, in_hi)

    # Credits zone: second half / end of actual programme, never in preroll
    credits_zone: tuple[float, float] | None = None
    if media_type == "show":
        cr_lo = max(pad_s + 0.55 * nom_dur, duration - pad_e - 600.0)
        cr_hi = min(duration, duration - pad_e + 180.0)
    else:
        cr_lo = max(0.72 * duration, duration - pad_e - 900.0)
        cr_hi = min(duration, duration - pad_e + 180.0)
    if cr_hi - cr_lo >= 20.0:
        credits_zone = (cr_lo, cr_hi)

    return {"preroll": preroll_zone, "intro": intro_zone, "credits": credits_zone}


# ---------------------------------------------------------------------------
# Same-zone cross-episode audio matching
# ---------------------------------------------------------------------------

def _ad_mask(length: int, ads: list[dict] | None, rate: int = FP_RATE) -> bytearray:
    mask = bytearray(length)
    if not ads:
        return mask
    for a in ads:
        s = max(0, int(float(a.get("start", 0.0)) * rate))
        e = min(length, int(math.ceil(float(a.get("end", 0.0)) * rate)))
        for idx in range(s, e):
            mask[idx] = 1
    return mask


def match_zone_pair(
    fp_a: list[int],
    zone_a: tuple[float, float],
    fp_b: list[int],
    zone_b: tuple[float, float],
    *,
    ads_a: list[dict] | None = None,
    ads_b: list[dict] | None = None,
    min_dur: float = 10.0,
    max_dur: float = 135.0,
    max_hamming: int = 9,
    max_gap_s: float = 2.5,
) -> tuple[float, float, float] | None:
    """Find the strongest matching audio segment between zone_a of fp_a and zone_b of fp_b.

    Uses 4x 8-bit chunk inverted indexing to find candidate diagonals in O(N), then verifies
    exact 32-bit Hamming distances along the top diagonals.
    Returns `(start_sec_in_a, end_sec_in_a, confidence)` or `None`.
    """
    a0 = max(0, int(zone_a[0] * FP_RATE))
    a1 = min(len(fp_a), int(zone_a[1] * FP_RATE))
    b0 = max(0, int(zone_b[0] * FP_RATE))
    b1 = min(len(fp_b), int(zone_b[1] * FP_RATE))
    na = a1 - a0
    nb = b1 - b0
    min_frames = max(4, int(min_dur * FP_RATE))
    max_frames = int(max_dur * FP_RATE)
    if na < min_frames or nb < min_frames:
        return None

    mask_a = _ad_mask(len(fp_a), ads_a)
    mask_b = _ad_mask(len(fp_b), ads_b)

    # Build 4 x 256-bucket inverted indices on zone_b (excluding ads)
    inv: list[list[list[int]]] = [[[] for _ in range(256)] for _ in range(4)]
    for j in range(nb):
        if mask_b[b0 + j]:
            continue
        h = fp_b[b0 + j]
        inv[0][h & 0xFF].append(j)
        inv[1][(h >> 8) & 0xFF].append(j)
        inv[2][(h >> 16) & 0xFF].append(j)
        inv[3][(h >> 24) & 0xFF].append(j)

    # Accumulate diagonal offset votes (stride 2 on fp_a for speed)
    diag_votes: dict[int, int] = {}
    for i in range(0, na, 2):
        if mask_a[a0 + i]:
            continue
        h = fp_a[a0 + i]
        c0, c1, c2, c3 = h & 0xFF, (h >> 8) & 0xFF, (h >> 16) & 0xFF, (h >> 24) & 0xFF
        for bucket in (inv[0][c0], inv[1][c1], inv[2][c2], inv[3][c3]):
            if len(bucket) > 64:
                continue  # ignore uninformative/silent buckets
            for j in bucket:
                d = j - i
                diag_votes[d] = diag_votes.get(d, 0) + 1

    if not diag_votes:
        return None

    # Take top candidate diagonals (deduplicated within +-2 frames)
    top_diags: list[int] = []
    for d, _votes in sorted(diag_votes.items(), key=lambda kv: kv[1], reverse=True):
        if all(abs(d - prev) > 2 for prev in top_diags):
            top_diags.append(d)
            if len(top_diags) >= 14:
                break

    max_gap_frames = max(2, int(max_gap_s * FP_RATE))
    best: tuple[float, float, float, float] | None = None  # (rank_score, start_s, end_s, conf)

    for d_center in top_diags:
        for d in (d_center, d_center - 1, d_center + 1):
            i_start = max(0, -d)
            i_end = min(na, nb - d)
            if i_end - i_start < min_frames:
                continue

            # Scan contiguous runs where Hamming distance <= max_hamming (allowing short gaps)
            run_start: int | None = None
            last_good = -1
            good_count = 0
            ham_sum = 0

            def _flush(rs: int, lg: int, gc: int, hs: int) -> None:
                nonlocal best
                span = lg - rs + 1
                if span < min_frames or span > max_frames:
                    return
                density = gc / span
                if density < 0.60:
                    return
                mean_ham = hs / gc if gc else 32.0
                if mean_ham > max_hamming - 0.5:
                    return
                sim = max(0.0, min(1.0, (12.0 - mean_ham) / 10.0))
                conf = round(min(0.99, 0.45 + 0.35 * sim + 0.20 * density), 3)
                # Prefer strong similarity and plausible duration
                rank = conf * math.sqrt(min(span, 90 * FP_RATE))
                if best is None or rank > best[0]:
                    best = (rank, (a0 + rs) / FP_RATE, (a0 + lg + 1) / FP_RATE, conf)

            for i in range(i_start, i_end):
                j = i + d
                if mask_a[a0 + i] or mask_b[b0 + j]:
                    if run_start is not None and (i - last_good) > max_gap_frames:
                        _flush(run_start, last_good, good_count, ham_sum)
                        run_start = None
                    continue
                dist = (fp_a[a0 + i] ^ fp_b[b0 + j]).bit_count()
                if dist <= max_hamming:
                    if run_start is None:
                        run_start = i
                        good_count = 0
                        ham_sum = 0
                    last_good = i
                    good_count += 1
                    ham_sum += dist
                elif run_start is not None and (i - last_good) > max_gap_frames:
                    _flush(run_start, last_good, good_count, ham_sum)
                    run_start = None

            if run_start is not None:
                _flush(run_start, last_good, good_count, ham_sum)

    if best is None:
        return None
    return (best[1], best[2], best[3])


def _snap_boundary(t: float, signals: RecordingSignals, *, tol: float = 2.5, prefer: str = "nearest") -> float:
    """Snap a boundary timestamp to the nearest black frame, silence, or strong scene cut."""
    candidates: list[tuple[float, float]] = []  # (weighted_dist, snapped_time)
    for bs, be in signals.blacks:
        pt = be if prefer == "end" else bs
        d = abs(pt - t)
        if d <= tol:
            candidates.append((d * 0.65, pt))
    for ss, se in signals.silences:
        pt = se if prefer == "end" else ss
        d = abs(pt - t)
        if d <= tol:
            candidates.append((d * 0.85, pt))
    for ct, sc in signals.scene_cuts:
        if sc < 20.0:
            continue
        d = abs(ct - t)
        if d <= tol:
            candidates.append((d * 0.75, ct))
    if not candidates:
        return round(t, 2)
    candidates.sort(key=lambda x: x[0])
    return round(candidates[0][1], 2)


def match_zone_multi(
    target_fp: list[int],
    target_zone: tuple[float, float],
    target_signals: RecordingSignals,
    target_ads: list[dict] | None,
    refs: list[tuple[list[int], tuple[float, float], list[dict] | None]],
    *,
    min_dur: float = 10.0,
    max_dur: float = 135.0,
) -> dict | None:
    """Match target_zone against up to 8 reference episodes; combine consensus if multiple agree."""
    if not target_fp or not refs:
        return None
    matches: list[tuple[float, float, float]] = []
    for ref_fp, ref_zone, ref_ads in refs[:8]:
        if not ref_fp:
            continue
        m = match_zone_pair(
            target_fp, target_zone, ref_fp, ref_zone,
            ads_a=target_ads, ads_b=ref_ads,
            min_dur=min_dur, max_dur=max_dur,
        )
        if m is not None:
            matches.append(m)
    if not matches:
        return None

    # Cluster overlapping matches (within 6 s) and pick strongest cluster
    clusters: list[list[tuple[float, float, float]]] = []
    for m in matches:
        placed = False
        for cl in clusters:
            if any(m[0] <= x[1] + 6.0 and x[0] <= m[1] + 6.0 for x in cl):
                cl.append(m)
                placed = True
                break
        if not placed:
            clusters.append([m])

    clusters.sort(key=lambda cl: (len(cl), sum(x[2] for x in cl)), reverse=True)
    win = clusters[0]
    win_starts = sorted(x[0] for x in win)
    win_ends = sorted(x[1] for x in win)
    start = win_starts[len(win_starts) // 2]
    end = win_ends[len(win_ends) // 2]
    conf = max(x[2] for x in win)
    if len(win) >= 2:
        conf = min(0.99, round(conf + 0.06, 3))

    start = _snap_boundary(start, target_signals, tol=2.5, prefer="start")
    end = _snap_boundary(end, target_signals, tol=2.5, prefer="end")
    if end - start < min_dur * 0.8:
        return None
    return {
        "start": round(start, 2),
        "end": round(end, 2),
        "confidence": round(conf, 3),
        "source": "audio_match",
    }


# ---------------------------------------------------------------------------
# Single-episode credits heuristic (movies & shows without matching outro)
# ---------------------------------------------------------------------------

def detect_credits_heuristic(
    signals: RecordingSignals,
    zone: tuple[float, float],
    ads: list[dict] | None = None,
    *,
    min_dur: float = 15.0,
    max_dur: float = 360.0,
) -> dict | None:
    """Detect end credits in `zone` using visual dark-text/scroll score + scene-cut rate."""
    vis = signals.credits_visual
    if not vis or len(vis) < 30:
        return None
    n = len(vis)
    lo = max(0, int(zone[0]))
    hi = min(n, int(math.ceil(zone[1])))
    if hi - lo < int(min_dur):
        return None

    # Build 1s ad mask and 1s scene-cut density
    ad_sec = bytearray(n)
    for a in ads or []:
        s = max(0, int(float(a.get("start", 0.0))))
        e = min(n, int(math.ceil(float(a.get("end", 0.0)))))
        for t in range(s, e):
            ad_sec[t] = 1

    cut_counts = [0] * n
    for ct, sc in signals.scene_cuts:
        if sc >= 15.0:
            ti = int(ct)
            if 0 <= ti < n:
                cut_counts[ti] += 1

    # Smooth credits_visual with 5s median and penalize rapid cutting (trailers/promos)
    scores = [0.0] * (hi - lo)
    for idx, t in enumerate(range(lo, hi)):
        if ad_sec[t]:
            continue
        win = sorted(vis[max(lo, t - 2) : min(hi, t + 3)])
        v = win[len(win) // 2]
        local_cuts = sum(cut_counts[max(0, t - 4) : min(n, t + 5)]) / 9.0
        if local_cuts > 0.35:
            v *= max(0.0, 1.0 - (local_cuts - 0.35) * 2.0)
        scores[idx] = v

    # Two-threshold hysteresis run extraction
    runs: list[tuple[int, int, float]] = []
    in_run = False
    rs = 0
    for idx, sc in enumerate(scores):
        if not in_run and sc >= 0.45:
            in_run = True
            rs = idx
        elif in_run and sc < 0.25:
            runs.append((lo + rs, lo + idx, sum(scores[rs:idx]) / max(1, idx - rs)))
            in_run = False
    if in_run:
        runs.append((lo + rs, hi, sum(scores[rs:]) / max(1, len(scores) - rs)))

    # Merge runs separated by <= 4 s (e.g. a brief black card between credit sections)
    merged: list[tuple[int, int, float]] = []
    for s, e, mean_sc in runs:
        if merged and s - merged[-1][1] <= 4 and not any(ad_sec[t] for t in range(merged[-1][1], s)):
            ps, pe, psc = merged[-1]
            tot = (pe - ps) + (e - s)
            merged[-1] = (ps, e, (psc * (pe - ps) + mean_sc * (e - s)) / max(1, tot))
        else:
            merged.append((s, e, mean_sc))

    best: tuple[float, int, int, float] | None = None
    for s, e, mean_sc in merged:
        dur = e - s
        if dur < min_dur or dur > max_dur or mean_sc < 0.42:
            continue
        rank = mean_sc * math.sqrt(min(dur, 180))
        if best is None or rank > best[0]:
            best = (rank, s, e, mean_sc)

    if best is None:
        return None
    _, s, e, mean_sc = best
    start = _snap_boundary(float(s), signals, tol=3.0, prefer="start")
    end = _snap_boundary(float(e), signals, tol=3.0, prefer="end")
    # Never overlap a following ad break
    for a in ads or []:
        as_ = float(a.get("start", 0.0))
        if start < as_ < end:
            end = round(as_, 2)
    if end - start < min_dur * 0.8:
        return None
    conf = round(min(0.92, 0.40 + 0.52 * mean_sc), 3)
    return {
        "start": round(start, 2),
        "end": round(end, 2),
        "confidence": conf,
        "source": "visual_credits",
    }


# ---------------------------------------------------------------------------
# Preroll detection (skipping previous show / opening ads from DVR padding)
# ---------------------------------------------------------------------------

def detect_preroll(
    signals: RecordingSignals,
    zone: tuple[float, float],
    *,
    pad_start_s: float,
    ads: list[dict] | None = None,
    intro: dict | None = None,
) -> dict | None:
    """Detect preroll `[0, show_start]` inside `zone`, never cutting into `intro`."""
    z_lo, z_hi = zone
    max_end = min(z_hi, float(intro["start"])) if intro else z_hi
    if max_end < 15.0:
        return None

    # 1. Commercial break ending near expected programme start.
    # Reject low-confidence breaks that only begin right around/after pad_start_s (often fast-cut recaps).
    ad_lo = max(15.0, pad_start_s - 180.0)
    ad_candidates = []
    for a in ads or []:
        a_start = float(a.get("start", 0.0))
        a_end = float(a.get("end", 0.0))
        a_conf = float(a.get("confidence", 1.0))
        if not (ad_lo <= a_end <= max_end):
            continue
        if a_start >= max(30.0, pad_start_s - 20.0) and a_conf < 0.65:
            continue
        ad_candidates.append(a_end)
    if ad_candidates:
        show_start = max(ad_candidates)
        return {
            "start": 0.0,
            "end": round(show_start, 2),
            "confidence": 0.86,
            "source": "ad_end",
        }

    # 2. Previous-episode credits occurring inside the preroll window
    prev_cr_zone = (z_lo, min(max_end, pad_start_s + 240.0))
    prev_cr = detect_credits_heuristic(signals, prev_cr_zone, ads=ads, min_dur=10.0, max_dur=180.0)
    if prev_cr and prev_cr["end"] >= 15.0:
        show_start = float(prev_cr["end"])
        # Advance past a short black/silence bumper (<= 15 s) right after previous credits
        for bs, be in signals.blacks:
            if show_start <= bs <= show_start + 5.0 and be <= max_end and be - show_start <= 15.0:
                show_start = be
        return {
            "start": 0.0,
            "end": round(min(show_start, max_end), 2),
            "confidence": round(min(0.85, prev_cr["confidence"]), 3),
            "source": "prev_credits",
        }

    # 3. Hard broadcast transition (black + silence / logo transition / bumper cluster) near pad_start_s.
    # If intro was found earlier than pad_start_s, allow searching down to 15 s so early starts are caught.
    tr_lo = 15.0 if (intro and float(intro["start"]) < pad_start_s) else max(15.0, pad_start_s - 180.0)
    tr_hi = min(max_end, pad_start_s + 270.0)
    best_tr: tuple[float, float] | None = None  # (score, time)
    logo = signals.logo_scores
    for bs, be in signals.blacks:
        if not (tr_lo <= be <= tr_hi):
            continue
        b_dur = be - bs
        has_sil = any(ss <= be + 2.0 and se >= bs - 2.0 for ss, se in signals.silences)
        if not has_sil and b_dur < 0.35:
            continue
        prox = max(0.0, 1.0 - abs(be - pad_start_s) / 300.0)
        score = 0.45 + 0.25 * prox + (0.20 if has_sil else 0.0) + (0.10 if b_dur >= 0.8 else 0.0)

        # Logo evidence: either classic post-ad re-entry (off -> on) OR animated start-of-show
        # logo dip/re-entry (on before bumper -> briefly altered/off at start -> back on within 25 s)
        if logo and int(bs) >= 5 and int(be) + 5 < len(logo):
            before = sum(logo[int(bs) - 5 : int(bs)]) / 5.0
            after = sum(logo[int(be) : int(be) + 5]) / 5.0
            if after - before >= 0.25:
                score += 0.25
            elif int(bs) >= 12 and int(be) + 25 < len(logo):
                pre_hi = max(logo[int(bs) - 12 : int(bs) - 1])
                dip_lo = min(logo[int(bs) : int(be) + 8])
                post_hi = max(logo[int(be) + 4 : int(be) + 25])
                if pre_hi >= 0.45 and dip_lo < 0.38 and post_hi >= 0.45:
                    score += 0.20

        # Broadcast bumper / compressed end-credits cadence: another black >= 0.4 s within 15 s before bs
        if any(bs - 15.0 <= pbs and pbe <= bs - 0.5 and (pbe - pbs) >= 0.4 for pbs, pbe in signals.blacks):
            score += 0.15

        if best_tr is None or score > best_tr[0]:
            best_tr = (score, be)

    if best_tr is not None and best_tr[0] >= 0.72:
        return {
            "start": 0.0,
            "end": round(best_tr[1], 2),
            "confidence": round(min(0.82, best_tr[0] * 0.75), 3),
            "source": "transition",
        }

    return None


# ---------------------------------------------------------------------------
# Order invariant & orchestration
# ---------------------------------------------------------------------------

def enforce_order_invariant(
    preroll: dict | None,
    intro: dict | None,
    credits: dict | None,
    *,
    ep_dur: float,
) -> tuple[dict | None, dict | None, dict | None]:
    """Ensure 0 <= preroll.end <= intro.start < intro.end << credits.start < credits.end."""
    if preroll and intro and preroll["end"] > intro["start"]:
        if intro["start"] >= 15.0:
            preroll = dict(preroll, end=round(intro["start"], 2))
        else:
            preroll = None

    min_body = max(60.0, 0.35 * ep_dur)
    if intro and credits and (credits["start"] - intro["end"]) < min_body:
        # Keep the higher-confidence marker
        if intro.get("confidence", 0.0) >= credits.get("confidence", 0.0):
            credits = None
        else:
            intro = None

    if preroll and credits and (credits["start"] - preroll["end"]) < min_body:
        if credits.get("confidence", 0.0) >= preroll.get("confidence", 0.0):
            preroll = None
        else:
            credits = None

    return preroll, intro, credits


def detect_markers(
    signals: RecordingSignals,
    *,
    media_type: str = "show",
    pad_start_s: float = 0.0,
    pad_end_s: float = 0.0,
    ep_dur: float | None = None,
    ads: list[dict] | None = None,
    target_fp: list[int] | None = None,
    ref_episodes: list[dict] | None = None,
) -> dict[str, dict | None]:
    """Detect `{preroll, intro, credits}` for one recording using signals + optional sibling refs.

    Each item in `ref_episodes` is a dict:
      `{fp: list[int], duration: float, pad_start_s: float, pad_end_s: float, ep_dur: float|None, ads: list[dict]}`
    """
    dur = signals.duration or 0.0
    if dur <= 60.0:
        return {"preroll": None, "intro": None, "credits": None}

    nom_dur = ep_dur if (ep_dur is not None and ep_dur > 60.0) else max(60.0, dur - pad_start_s - pad_end_s)
    zones = compute_zones(
        dur,
        pad_start_s=pad_start_s,
        pad_end_s=pad_end_s,
        ep_dur=nom_dur,
        media_type=media_type,
    )

    fp = target_fp if target_fp is not None else decode_fp(signals.audio_fp)

    # 1. Intro (series cross-episode audio matching, same-zone only)
    intro: dict | None = None
    if media_type == "show" and zones["intro"] and fp and ref_episodes:
        intro_refs: list[tuple[list[int], tuple[float, float], list[dict] | None]] = []
        for ref in ref_episodes:
            rz = compute_zones(
                ref["duration"],
                pad_start_s=ref.get("pad_start_s", 0.0),
                pad_end_s=ref.get("pad_end_s", 0.0),
                ep_dur=ref.get("ep_dur"),
                media_type="show",
            )
            if rz["intro"] and ref.get("fp"):
                intro_refs.append((ref["fp"], rz["intro"], ref.get("ads")))
        intro = match_zone_multi(
            fp, zones["intro"], signals, ads, intro_refs,
            min_dur=10.0, max_dur=135.0,
        )

    # 2. Credits: cross-episode audio match first (series), then single-episode visual heuristic (shows & movies)
    credits: dict | None = None
    if zones["credits"]:
        if media_type == "show" and fp and ref_episodes:
            cr_refs: list[tuple[list[int], tuple[float, float], list[dict] | None]] = []
            for ref in ref_episodes:
                rz = compute_zones(
                    ref["duration"],
                    pad_start_s=ref.get("pad_start_s", 0.0),
                    pad_end_s=ref.get("pad_end_s", 0.0),
                    ep_dur=ref.get("ep_dur"),
                    media_type="show",
                )
                if rz["credits"] and ref.get("fp"):
                    cr_refs.append((ref["fp"], rz["credits"], ref.get("ads")))
            credits = match_zone_multi(
                fp, zones["credits"], signals, ads, cr_refs,
                min_dur=10.0, max_dur=180.0,
            )
        if credits is None:
            credits = detect_credits_heuristic(
                signals, zones["credits"], ads=ads,
                min_dur=15.0, max_dur=360.0 if media_type != "show" else 180.0,
            )

    # 3. Preroll (guarded by intro.start)
    preroll: dict | None = None
    if zones["preroll"]:
        preroll = detect_preroll(
            signals, zones["preroll"],
            pad_start_s=pad_start_s,
            ads=ads,
            intro=intro,
        )

    preroll, intro, credits = enforce_order_invariant(preroll, intro, credits, ep_dur=nom_dur)
    return {"preroll": preroll, "intro": intro, "credits": credits}
