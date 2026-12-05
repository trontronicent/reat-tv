"""Tests for intro, credits, and preroll marker detection (app/markers.py + comskip credits features)."""
from __future__ import annotations

import array
import math
import random

import pytest

from app import comskip, markers
from app.comskip import RecordingSignals, _FRAME_H, _FRAME_W, _frame_credits_features, _scroll_up_score


def _synth_pcm(seed: int, duration_s: float, *, amp: float = 12000.0, noise: float = 0.0) -> array.array:
    """Generate deterministic broadband harmonic PCM at 8 kHz (simulating music/speech)."""
    rng = random.Random(seed)
    n = int(duration_s * markers.AUDIO_SR)
    n_blocks = max(1, int(math.ceil(duration_s * 2)))  # 0.5s musical chords with harmonics
    chords = [
        [(rng.uniform(200, 500) * h, rng.uniform(0.15, 0.5) / h) for h in range(1, 7)]
        for _ in range(n_blocks)
    ]
    out = array.array("h", [0] * n)
    two_pi_sr = 2.0 * math.pi / markers.AUDIO_SR
    block_len = markers.AUDIO_SR // 2
    for i in range(n):
        val = 0.0
        for freq, weight in chords[min(n_blocks - 1, i // block_len)]:
            val += math.sin(two_pi_sr * freq * i) * weight
        val *= amp
        if noise:
            val += rng.uniform(-noise, noise)
        out[i] = max(-32767, min(32767, int(val)))
    return out


def _rand_fp(seed: int, length_s: float) -> list[int]:
    rng = random.Random(seed)
    return [rng.getrandbits(32) for _ in range(int(length_s * markers.FP_RATE))]


def _mutate_fp(fp: list[int], bit_flips: int, seed: int) -> list[int]:
    rng = random.Random(seed)
    out = []
    for h in fp:
        for _ in range(bit_flips):
            h ^= 1 << rng.randrange(32)
        out.append(h)
    return out


def _paste(base: list[int], clip: list[int], start_s: float) -> None:
    idx = int(start_s * markers.FP_RATE)
    for i, h in enumerate(clip):
        if 0 <= idx + i < len(base):
            base[idx + i] = h


# ---------------------------------------------------------------------------
# 1. Audio fingerprinting
# ---------------------------------------------------------------------------

def test_fingerprint_determinism_roundtrip_and_volume_invariance():
    pcm1 = _synth_pcm(42, 6.0, amp=14000.0)
    pcm_scaled = _synth_pcm(42, 6.0, amp=7000.0)
    pcm_noisy = _synth_pcm(42, 6.0, amp=7000.0, noise=150.0)
    pcm_other = _synth_pcm(99, 6.0, amp=14000.0)
    fp1 = markers.fingerprint_pcm(pcm1)
    fp_scaled = markers.fingerprint_pcm(pcm_scaled)
    fp_noisy = markers.fingerprint_pcm(pcm_noisy)
    fp_other = markers.fingerprint_pcm(pcm_other)
    assert len(fp1) >= 20
    assert markers.decode_fp(markers.encode_fp(fp1)) == fp1
    ham_scaled = sum((a ^ b).bit_count() for a, b in zip(fp1, fp_scaled)) / len(fp1)
    ham_noisy = sum((a ^ b).bit_count() for a, b in zip(fp1, fp_noisy)) / len(fp1)
    ham_other = sum((a ^ b).bit_count() for a, b in zip(fp1, fp_other)) / len(fp1)
    assert ham_scaled < 3.0
    assert ham_noisy < 8.5
    assert ham_other > 12.0


# ---------------------------------------------------------------------------
# 2. EPG-anchored search zones
# ---------------------------------------------------------------------------

def test_compute_zones_separates_preroll_intro_and_credits():
    z = markers.compute_zones(2100.0, pad_start_s=300.0, pad_end_s=300.0, ep_dur=1500.0, media_type="show")
    assert z["preroll"] is not None
    assert z["intro"] is not None
    assert z["credits"] is not None
    assert z["preroll"][0] == 0.0
    assert z["intro"][0] >= 200.0
    assert z["intro"][1] < z["credits"][0]
    assert z["credits"][0] >= 1100.0
    assert z["credits"][1] <= 2100.0

    # Movie has no intro zone, but has preroll & credits zones
    zm = markers.compute_zones(7200.0, pad_start_s=300.0, pad_end_s=300.0, ep_dur=6600.0, media_type="movie")
    assert zm["intro"] is None
    assert zm["preroll"] is not None
    assert zm["credits"] is not None


# ---------------------------------------------------------------------------
# 3. Back-to-back double-episode test (preroll credits + postroll intro + overlap)
# ---------------------------------------------------------------------------

def test_back_to_back_episodes_no_false_preroll_credits_or_postroll_intro():
    """Ep1 and Ep2 aired back-to-back with 5 min padding each.

    - Ep1 postroll contains Ep2's opening + Ep2's intro!
    - Ep2 preroll contains Ep1's ending + Ep1's credits + 4 min of identical overlap audio!
    Both episodes must still detect ONLY their own true intro and true credits,
    and Ep2 should detect preroll ending after Ep1's credits.
    """
    dur = 2100.0  # 35 min total (5 min pad + 25 min episode + 5 min pad)
    pad = 300.0
    ep_dur = 1500.0

    intro_theme = _rand_fp(100, 45.0)
    credits_theme = _rand_fp(200, 40.0)
    overlap_scene = _rand_fp(300, 180.0)  # shared back-to-back broadcast audio

    fp1 = _rand_fp(1, dur)
    fp2 = _rand_fp(2, dur)

    # Ep1: true intro at 380..425, true credits at 1680..1720
    _paste(fp1, intro_theme, 380.0)
    _paste(fp1, credits_theme, 1680.0)
    # Ep1 postroll (1760..2090) contains shared overlap + Ep2's intro at 1840..1885
    _paste(fp1, overlap_scene, 1760.0)
    _paste(fp1, _mutate_fp(intro_theme, 2, 11), 1840.0)

    # Ep2 preroll (0..290) contains Ep1's credits at 200..240 + shared overlap
    _paste(fp2, _mutate_fp(credits_theme, 2, 12), 200.0)
    _paste(fp2, _mutate_fp(overlap_scene, 1, 13), 40.0)
    # Ep2 true intro at 395..440, true credits at 1690..1730
    _paste(fp2, _mutate_fp(intro_theme, 3, 14), 395.0)
    _paste(fp2, _mutate_fp(credits_theme, 3, 15), 1690.0)

    # Ep2 visual credits signal also lights up during Ep1's credits in preroll (200..240)
    vis2 = [0.05] * int(dur)
    for t in range(200, 240):
        vis2[t] = 0.85

    sig2 = RecordingSignals(
        duration=dur,
        blacks=[(395.0, 395.4), (440.0, 440.5), (1690.0, 1690.4), (1730.0, 1730.5)],
        credits_visual=vis2,
    )
    res = markers.detect_markers(
        sig2,
        media_type="show",
        pad_start_s=pad,
        pad_end_s=pad,
        ep_dur=ep_dur,
        ads=[],
        target_fp=fp2,
        ref_episodes=[{
            "fp": fp1,
            "duration": dur,
            "pad_start_s": pad,
            "pad_end_s": pad,
            "ep_dur": ep_dur,
            "ads": [],
        }],
    )

    assert res["intro"] is not None
    assert abs(res["intro"]["start"] - 395.0) <= 2.0
    assert abs(res["intro"]["end"] - 440.0) <= 2.0
    assert res["intro"]["source"] == "audio_match"

    assert res["credits"] is not None
    assert abs(res["credits"]["start"] - 1690.0) <= 2.0
    assert abs(res["credits"]["end"] - 1730.0) <= 2.0
    assert res["credits"]["source"] == "audio_match"

    # Preroll should detect the end of Ep1's credits (~240s), NOT cut into Ep2's intro
    assert res["preroll"] is not None
    assert res["preroll"]["source"] == "prev_credits"
    assert 235.0 <= res["preroll"]["end"] <= 245.0
    assert res["preroll"]["end"] <= res["intro"]["start"]


# ---------------------------------------------------------------------------
# 4. Single-episode movie credits heuristic + visual features
# ---------------------------------------------------------------------------

def test_visual_credits_features_and_scroll_detection():
    # Build two consecutive 320x180 dark frames with white horizontal text lines scrolling up by 4 px
    def _make_credits_frame(y_offset: int) -> bytes:
        buf = bytearray([10] * (_FRAME_W * _FRAME_H))
        for line in range(6):
            y = 40 + line * 16 - y_offset
            if 22 <= y < 156:
                for x in range(80, 240, 8):
                    buf[y * _FRAME_W + x] = 220
                    buf[y * _FRAME_W + x + 1] = 220
        return bytes(buf)

    f0 = _make_credits_frame(0)
    f1 = _make_credits_frame(4)
    dt0, p0 = _frame_credits_features(f0)
    dt1, p1 = _frame_credits_features(f1)
    assert dt0 > 0.3
    assert dt1 > 0.3
    assert _scroll_up_score(p0, p1) > 0.6


def test_movie_credits_heuristic_respects_following_ad_and_rejects_fast_cuts():
    dur = 6000.0
    vis = [0.05] * int(dur)
    # Fast-cut trailer inside credits zone (5100..5140) should be penalized
    for t in range(5100, 5140):
        vis[t] = 0.60
    scene_cuts = [(float(t), 35.0) for t in range(5100, 5140)]
    # True rolling credits at 5400..5580, followed by an ad break at 5550..5700
    for t in range(5400, 5580):
        vis[t] = 0.80
    sig = RecordingSignals(
        duration=dur,
        blacks=[(5399.5, 5400.0)],
        scene_cuts=scene_cuts,
        credits_visual=vis,
    )
    res = markers.detect_markers(
        sig,
        media_type="movie",
        pad_start_s=300.0,
        pad_end_s=300.0,
        ep_dur=5400.0,
        ads=[{"start": 5550.0, "end": 5700.0, "label": "ad", "confidence": 0.9}],
    )
    assert res["intro"] is None
    assert res["credits"] is not None
    assert res["credits"]["source"] == "visual_credits"
    assert 5398.0 <= res["credits"]["start"] <= 5403.0
    assert res["credits"]["end"] <= 5550.0


# ---------------------------------------------------------------------------
# 5. Preroll anchors & order invariant
# ---------------------------------------------------------------------------

def test_preroll_ad_end_and_guard_against_intro():
    sig = RecordingSignals(duration=2100.0)
    # Ad ends at 285s (within pad_start=300s window) -> preroll [0..285]
    pr = markers.detect_preroll(
        sig,
        (0.0, 480.0),
        pad_start_s=300.0,
        ads=[{"start": 120.0, "end": 285.0, "label": "ad"}],
        intro={"start": 350.0, "end": 400.0, "confidence": 0.9, "source": "audio_match"},
    )
    assert pr is not None
    assert pr["source"] == "ad_end"
    assert pr["start"] == 0.0
    assert pr["end"] == 285.0

    # Order invariant trims/drops invalid overlap
    p, i, c = markers.enforce_order_invariant(
        {"start": 0.0, "end": 370.0, "confidence": 0.8, "source": "ad_end"},
        {"start": 350.0, "end": 400.0, "confidence": 0.95, "source": "audio_match"},
        {"start": 450.0, "end": 490.0, "confidence": 0.6, "source": "visual_credits"},
        ep_dur=1500.0,
    )
    assert p is not None and p["end"] == 350.0
    assert i is not None
    assert c is None  # too close to intro.end (450 - 400 < 0.35 * 1500)


def test_signals_cache_v3_persists_credits_visual_and_audio_fp(tmp_path):
    vp = tmp_path / "ep.mp4"
    vp.write_bytes(b"fake-video")
    fp = _rand_fp(7, 5.0)
    sig = RecordingSignals(
        duration=100.0,
        credits_visual=[0.1, 0.8, 0.9],
        audio_fp=markers.encode_fp(fp),
    )
    comskip.save_cached_signals(vp, sig)
    loaded = comskip.load_cached_signals(vp)
    assert loaded is not None
    assert loaded.credits_visual == [0.1, 0.8, 0.9]
    assert markers.decode_fp(loaded.audio_fp) == fp


def test_show_detect_markers_endpoint_matches_two_episodes(env, tmp_path):
    """POST /api/dvr/shows/{key}/detect-markers matches cached fingerprints across episodes."""
    dur = 2100.0
    intro_theme = _rand_fp(501, 45.0)
    credits_theme = _rand_fp(502, 40.0)
    fp1 = _rand_fp(510, dur)
    fp2 = _rand_fp(520, dur)
    _paste(fp1, intro_theme, 370.0)
    _paste(fp1, credits_theme, 1670.0)
    _paste(fp2, _mutate_fp(intro_theme, 2, 530), 390.0)
    _paste(fp2, _mutate_fp(credits_theme, 2, 531), 1685.0)

    for idx, (rec_id, fp) in enumerate([("ep1", fp1), ("ep2", fp2)], start=1):
        vp = tmp_path / f"show_e{idx}.mp4"
        vp.write_bytes(b"fake-mp4")
        comskip.save_cached_signals(vp, RecordingSignals(duration=dur, audio_fp=markers.encode_fp(fp)))
        env.store.add_recording({
            "id": rec_id,
            "channel_id": "ch1",
            "channel_name": "ProSieben",
            "title": "Test Show",
            "series_title": "Test Show",
            "series_id": "s1",
            "season": 1,
            "episode": idx,
            "start": 1_700_000_000 + idx * 3600,
            "stop": 1_700_000_000 + idx * 3600 + 1500,
            "pad_start_min": 5,
            "pad_end_min": 5,
            "start_ts": 1_700_000_000 + idx * 3600 - 300,
            "stop_ts": 1_700_000_000 + idx * 3600 + 1800,
            "status": "completed",
            "file_path": str(vp),
            "ads": [],
        })

    r = env.client.post("/api/dvr/shows/test%20show/detect-markers")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "updated": 2}

    ep1 = env.store.get_recording("ep1")
    ep2 = env.store.get_recording("ep2")
    assert ep1["intro"] is not None and abs(ep1["intro"]["start"] - 370.0) <= 2.0
    assert ep2["intro"] is not None and abs(ep2["intro"]["start"] - 390.0) <= 2.0
    assert ep1["credits"] is not None and abs(ep1["credits"]["start"] - 1670.0) <= 2.0
    assert ep2["credits"] is not None and abs(ep2["credits"]["start"] - 1685.0) <= 2.0


def test_fingerprint_invariant_to_half_hop_phase_shift():
    """A 125 ms (half-hop) broadcast start offset must still match with low Hamming distance."""
    pcm = _synth_pcm(77, 16.0, amp=13000.0)
    half_hop = markers.HOP_SAMPLES // 2  # 125 ms at 4 kHz
    fp_a = markers.fingerprint_pcm(pcm)
    fp_b = markers.fingerprint_pcm(pcm[half_hop:])
    n = min(len(fp_a), len(fp_b))
    assert n >= 40
    mean_ham = sum((a ^ b).bit_count() for a, b in zip(fp_a[:n], fp_b[:n])) / n
    assert mean_ham < 8.0


def test_compute_zones_handles_late_intro_after_cold_open_and_ad_break():
    """60-min shows with cold open + ad break before the title sequence still fit in intro_zone."""
    z = markers.compute_zones(4500.0, pad_start_s=300.0, pad_end_s=300.0, ep_dur=3900.0, media_type="show")
    assert z["intro"] is not None
    assert z["credits"] is not None
    assert z["intro"][1] >= 1500.0
    assert z["intro"][1] < z["credits"][0]
    assert z["preroll"] is not None
    assert z["preroll"][1] >= 550.0


def test_preroll_detects_late_drift_logo_dip_and_early_start_without_false_ad():
    # 1. Late start (+3m20s = 500.7s) with black + silence + animated logo dip
    logo = [0.8] * 600
    for t in range(499, 506):
        logo[t] = 0.15
    sig_late = RecordingSignals(
        duration=4500.0,
        blacks=[(494.5, 495.1), (499.5, 500.7)],
        silences=[(500.0, 500.9)],
        logo_scores=logo,
    )
    pr = markers.detect_preroll(sig_late, (0.0, 600.0), pad_start_s=300.0, ads=[], intro=None)
    assert pr is not None and pr["source"] == "transition"
    assert abs(pr["end"] - 500.7) <= 0.5

    # 2. Seamless transition without silence, corroborated by bumper cluster + logo dip
    logo2 = [0.8] * 600
    for t in range(414, 427):
        logo2[t] = 0.1
    sig_nosil = RecordingSignals(
        duration=4500.0,
        blacks=[(409.4, 410.2), (414.6, 416.0)],
        silences=[],
        logo_scores=logo2,
    )
    pr2 = markers.detect_preroll(sig_nosil, (0.0, 600.0), pad_start_s=300.0, ads=[], intro=None)
    assert pr2 is not None and pr2["source"] == "transition"
    assert abs(pr2["end"] - 416.0) <= 0.5

    # 3. Low-confidence ad starting right at pad_start_s (recap false positive) is ignored in favor of true transition
    sig_recap = RecordingSignals(
        duration=4200.0,
        blacks=[(285.8, 287.6), (292.0, 293.6)],
        silences=[(292.5, 293.4)],
    )
    pr3 = markers.detect_preroll(
        sig_recap,
        (0.0, 600.0),
        pad_start_s=300.0,
        ads=[{"start": 295.0, "end": 398.0, "label": "ad", "confidence": 0.56}],
        intro={"start": 976.0, "end": 1035.0, "confidence": 0.9, "source": "audio_match"},
    )
    assert pr3 is not None and pr3["source"] == "transition"
    assert abs(pr3["end"] - 293.6) <= 0.5

    # 4. Early start before an early intro (< pad_start_s)
    sig_early = RecordingSignals(
        duration=3900.0,
        blacks=[(79.8, 80.9), (88.5, 90.2)],
        silences=[(88.4, 90.1)],
    )
    pr4 = markers.detect_preroll(
        sig_early,
        (0.0, 600.0),
        pad_start_s=300.0,
        ads=[],
        intro={"start": 228.7, "end": 287.4, "confidence": 0.9, "source": "audio_match"},
    )
    assert pr4 is not None and pr4["source"] == "transition"
    assert abs(pr4["end"] - 90.2) <= 0.5


def test_legacy_signals_cache_without_audio_fp_version_marks_v1(tmp_path):
    import json

    vp = tmp_path / "old.mp4"
    vp.write_bytes(b"legacy-video")
    st = vp.stat()
    payload = {
        "version": comskip.SIGNALS_CACHE_VERSION,
        "file_size": st.st_size,
        "file_mtime": int(st.st_mtime),
        "signals": {
            "duration": 100.0,
            "audio_fp": markers.encode_fp(_rand_fp(9, 2.0)),
        },
    }
    comskip.signals_cache_path(vp).write_text(json.dumps(payload), encoding="utf-8")
    loaded = comskip.load_cached_signals(vp)
    assert loaded is not None
    assert loaded.audio_fp_version == 1
    assert loaded.audio_fp_version != markers.AUDIO_FP_VERSION
