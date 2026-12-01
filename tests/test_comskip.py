"""Tests for app/comskip.py multi-signal commercial break detection."""
from app.comskip import (
    RecordingSignals,
    detect_ads,
    detect_logo_scores,
    find_ad_breaks,
    load_cached_signals,
    parse_ffmpeg_events,
    parse_ffmpeg_signals,
    save_cached_signals,
)


def test_parse_ffmpeg_events_extracts_blacks_silences_and_duration():
    stderr = """
  Duration: 01:05:10.50, start: 0.000000, bitrate: 3000 kb/s
[blackdetect @ 000001] black_start:600.0 black_end:600.5 black_duration:0.5
[silencedetect @ 000002] silence_start: 599.9
[silencedetect @ 000002] silence_end: 600.6 | silence_duration: 0.7
[blackdetect @ 000001] black_start:630.0 black_end:630.4 black_duration:0.4
"""
    blacks, silences, dur = parse_ffmpeg_events(stderr)
    assert dur == 3910.5
    assert blacks == [(600.0, 600.5), (630.0, 630.4)]
    assert silences == [(599.9, 600.6)]


def test_parse_ffmpeg_signals_extracts_scdet_and_ebur128():
    stderr = """
  Duration: 00:00:05.00, start: 0.000000
[Parsed_scdet_2 @ 001] lavfi.scd.score: 18.5, lavfi.scd.time: 2.44
[Parsed_ebur128_1 @ 002] t: 0.20 TARGET:-23 LUFS M: -24.0 S:-24.0 I: -24.0 LUFS LRA: 0.0 LU
[Parsed_ebur128_1 @ 002] t: 0.80 TARGET:-23 LUFS M: -22.0 S:-23.0 I: -23.0 LUFS LRA: 0.0 LU
[Parsed_ebur128_1 @ 002] t: 2.10 TARGET:-23 LUFS M: -18.0 S:-20.0 I: -20.0 LUFS LRA: 0.0 LU
"""
    sig = parse_ffmpeg_signals(stderr)
    assert sig.duration == 5.0
    assert sig.scene_cuts == [(2.44, 18.5)]
    assert sig.loudness[0] == -23.0
    assert sig.loudness[2] == -18.0


def test_find_ad_breaks_clusters_spots_and_ignores_single_fades():
    blacks = [
        (120.0, 120.6),
        (600.0, 600.5),
        (625.0, 625.4),
        (655.0, 655.5),
        (700.0, 700.4),
        (740.0, 740.5),
        (780.0, 780.6),
    ]
    silences = [
        (119.9, 120.7),
        (599.8, 600.6),
        (624.9, 625.5),
        (654.8, 655.6),
        (700.0, 700.6),
        (739.9, 740.7),
        (779.9, 780.8),
    ]
    ads = find_ad_breaks(blacks, silences, duration=3600.0)
    assert ads == [{"start": 600.0, "end": 780.6, "label": "ad"}]


def test_find_ad_breaks_filters_too_short_and_too_long_clusters():
    blacks = [(100.0, 100.4), (120.0, 120.4), (500.0, 500.4), (540.0, 540.4), (1900.0, 1900.4)]
    silences = [(100.0, 100.4), (120.0, 120.4), (500.0, 500.4), (540.0, 540.4), (1900.0, 1900.4)]
    assert find_ad_breaks(blacks, silences, duration=3600.0) == []


def test_detect_ads_runs_ffmpeg_and_returns_breaks(tmp_path):
    class Res:
        returncode = 0
        stderr = (
            b"  Duration: 00:30:00.00, start: 0.0\n"
            b"[blackdetect @ 1] black_start:300.0 black_end:300.5 black_duration:0.5\n"
            b"[silencedetect @ 2] silence_start: 300.0\n"
            b"[silencedetect @ 2] silence_end: 300.6 | silence_duration: 0.6\n"
            b"[blackdetect @ 1] black_start:360.0 black_end:360.5 black_duration:0.5\n"
            b"[silencedetect @ 2] silence_start: 360.0\n"
            b"[silencedetect @ 2] silence_end: 360.6 | silence_duration: 0.6\n"
            b"[blackdetect @ 1] black_start:420.0 black_end:420.5 black_duration:0.5\n"
            b"[silencedetect @ 2] silence_start: 420.0\n"
            b"[silencedetect @ 2] silence_end: 420.6 | silence_duration: 0.6\n"
        )
    seen = []

    def fake_run(cmd, **kw):
        seen.append(cmd)
        return Res()

    ads = detect_ads("ffmpeg", tmp_path / "test.mp4", run=fake_run)
    assert len(seen) == 1 and "blackdetect" in " ".join(seen[0])
    assert ads == [{"start": 300.0, "end": 420.5, "label": "ad"}]


def test_multisignal_logo_without_blacks_snaps_to_scdet_cut():
    # ProSieben Maxx style: zero black frames, logo drops at 1480s and returns at 1934s,
    # corroborated by loudness jump + rapid scdet cuts + silences.
    n = 2100
    logo = [0.98] * n
    loudness = [-24.0 + (i % 5) * 1.2 for i in range(n)]
    for t in range(1480, 1934):
        logo[t] = 0.0
        loudness[t] = -18.5
    cuts = [(1479.8, 25.0), (1932.4, 28.0)] + [(float(t), 18.0) for t in range(1485, 1930, 5)]
    silences = [(1479.8, 1480.1), (1600.0, 1600.4), (1750.0, 1750.3), (1932.2, 1932.4)]
    ads = find_ad_breaks([], silences, duration=float(n), logo_scores=logo, scene_cuts=cuts, loudness=loudness)
    assert len(ads) == 1
    assert ads[0]["start"] == 1479.8
    assert ads[0]["end"] == 1932.4
    assert ads[0]["confidence"] >= 0.7


def test_multisignal_hysteresis_bridges_short_bumper_and_snaps_to_black():
    # TELE 5 style: logo drops at 938s (black+silence at 939.7s), brief 10s logo bumper
    # at 1198..1208s, then resumes at 1485s.
    n = 1800
    logo = [0.99] * n
    loudness = [-25.0 + (i % 4) * 1.5 for i in range(n)]
    for t in range(938, 1485):
        logo[t] = 0.0
        loudness[t] = -19.0
    for t in range(1198, 1208):
        logo[t] = 0.95
    blacks = [(939.7, 939.9)]
    silences = [(939.6, 940.0), (1100.0, 1100.5), (1350.0, 1350.4)]
    cuts = [(float(t), 16.0) for t in range(945, 1480, 6)]
    ads = find_ad_breaks(blacks, silences, duration=float(n), logo_scores=logo, scene_cuts=cuts, loudness=loudness)
    assert len(ads) == 1
    assert ads[0]["start"] == 939.7
    assert ads[0]["end"] == 1485.0
    assert ads[0]["confidence"] >= 0.65


def test_multisignal_rejects_uncorroborated_bright_scene_logo_dip():
    # Bright scene where translucent logo fades to 0.25 for 60s, but loudness, cuts,
    # blacks, and silences stay completely show-like -> must NOT trigger an ad break!
    n = 600
    logo = [0.95] * n
    for t in range(200, 260):
        logo[t] = 0.25
    loudness = [-24.0 + (i % 6) * 1.5 for i in range(n)]
    cuts = [(float(t), 15.0) for t in range(10, n, 12)]  # steady show cut rate
    ads = find_ad_breaks([], [], duration=float(n), logo_scores=logo, scene_cuts=cuts, loudness=loudness)
    assert ads == []


def test_multisignal_works_without_logo_using_letterbox_loudness_and_cuts():
    # Logo-free 2.35:1 cinema movie switching to 16:9 commercials at 600..780s
    n = 1200
    letterbox = [0.95] * n
    loudness = [-26.0 + (i % 5) * 1.8 for i in range(n)]
    for t in range(600, 780):
        letterbox[t] = 0.0
        loudness[t] = -18.0
    cuts = [(float(t), 18.0) for t in range(600, 780, 4)]
    blacks = [(600.0, 600.4), (780.0, 780.4)]
    silences = [(600.0, 600.5), (660.0, 660.4), (720.0, 720.4), (780.0, 780.5)]
    ads = find_ad_breaks(blacks, silences, duration=float(n), scene_cuts=cuts, loudness=loudness, letterbox=letterbox)
    assert len(ads) == 1
    assert abs(ads[0]["start"] - 600.0) <= 5.0
    assert abs(ads[0]["end"] - 780.4) <= 5.0


def test_detect_logo_scores_rejects_letterbox_bar_and_finds_2d_logo():
    cw, ch = 90, 42
    n = 100
    blank = bytes([20] * (cw * ch))

    bar = bytearray([20] * (cw * ch))
    for y in range(20, ch):
        for x in range(cw):
            bar[y * cw + x] = 200
    bar_bytes = bytes(bar)

    logo_patch = bytearray([20] * (cw * ch))
    for y in range(10, 26):
        for x in range(30, 50):
            logo_patch[y * cw + x] = 220
    logo_bytes = bytes(logo_patch)

    corners = [
        [blank] * n,
        [blank if 40 <= i < 60 else logo_bytes for i in range(n)],
        [bar_bytes] * n,
        [blank] * n,
    ]
    corner_name, scores = detect_logo_scores(corners)
    assert corner_name == "TR"
    assert len(scores) == n
    assert scores[10] > 0.9
    assert scores[50] < 0.1


def test_signals_cache_roundtrip_and_invalidation(tmp_path):
    mp4 = tmp_path / "rec.mp4"
    mp4.write_bytes(b"fake video data")
    sig = RecordingSignals(
        duration=120.0,
        blacks=[(10.0, 10.4)],
        silences=[(9.9, 10.5)],
        scene_cuts=[(10.0, 22.5)],
        loudness=[-23.0, -21.5],
        logo_corner="TR",
        logo_scores=[0.9, 0.1],
        letterbox=[0.0, 0.0],
    )
    save_cached_signals(mp4, sig)
    loaded = load_cached_signals(mp4)
    assert loaded == sig

    # Modifying file invalidates cache
    mp4.write_bytes(b"different video data with new size")
    assert load_cached_signals(mp4) is None


def test_multisignal_handles_length_mismatch_between_logo_and_loudness():
    # Regression: loudness having 1 more second than logo_scores must not disable logo channel
    n = 600
    logo = [0.98] * n
    loudness = [-24.0 + (i % 4) * 1.5 for i in range(n + 2)]  # 2s longer than logo
    for t in range(200, 320):
        logo[t] = 0.0
        loudness[t] = -18.5
    cuts = [(float(t), 18.0) for t in range(200, 320, 5)]
    ads = find_ad_breaks([], [], duration=float(n + 2), logo_scores=logo, scene_cuts=cuts, loudness=loudness)
    assert len(ads) == 1
    assert abs(ads[0]["start"] - 200.0) <= 2.0
    assert abs(ads[0]["end"] - 320.0) <= 2.0

