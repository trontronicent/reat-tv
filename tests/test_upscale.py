"""Hochskalieren: die Entscheidung, ob ein Sender überhaupt skaliert werden muss."""
import pytest

from app import upscale as u

MASTER = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360,CODECS="avc1.4d401e,mp4a.40.2"
low.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=300000,CODECS="mp4a.40.2"
audio.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=4000000,RESOLUTION=1280x720,CODECS="avc1.4d401f,mp4a.40.2"
hd.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=960x540
mid.m3u8
"""


# ---- Notwendigkeits-Check

def test_a_source_that_is_already_1080p_is_not_scaled_at_1080p():
    p = u.plan(1080, 1080, "good")
    assert p.kind == "passthrough" and not p.scales and not p.encodes and p.reason == "big_enough"


@pytest.mark.parametrize("tier", ["good", "best"])
def test_bigger_sources_are_never_scaled_or_shrunk(tier):
    assert u.plan(1440, 1080, tier, ai_ok=True).kind == "passthrough"
    assert u.plan(2160, 1080, tier, ai_ok=True).kind == "passthrough"


def test_smaller_source_is_upscaled():
    p = u.plan(576, 1080, "good")
    assert p.kind == "lanczos" and p.target_h == 1080 and p.scales and p.encodes
    assert u.plan(1080, 1440, "good").kind == "lanczos"
    assert u.plan(684, 1080, "good").kind == "lanczos"


def test_unknown_height_is_never_guessed():
    for h in (None, 0, -1):
        p = u.plan(h, 1080, "good")
        assert p.kind == "passthrough" and p.reason == "unknown"


def test_tier_off_and_original_leave_the_stream_alone():
    assert u.plan(576, 1080, "off").reason == "off"
    assert u.plan(576, 0, "good").reason == "original"
    assert u.plan(576, 1080, "kaputt").kind == "passthrough"


def test_forced_transcode_without_scaling_stays_a_plain_encode():
    # DASH oder Modus "Neu kodieren": kodiert wird ohnehin, aber ohne Skalierung, wenn die Quelle groß genug ist
    assert u.plan(1080, 1080, "good", must_encode=True).kind == "encode"
    assert u.plan(576, 0, "good", must_encode=True).kind == "encode"
    assert u.plan(576, 1080, "good", must_encode=True).kind == "lanczos"


def test_highest_tier_uses_the_model_only_when_it_is_there_and_fast_enough():
    assert u.plan(576, 1080, "best", fps=25, ai_ok=True).kind == "ai"
    assert u.plan(576, 1080, "best", fps=25, ai_ok=False) == u.Plan("lanczos", 1080, "no_ai")
    heavy = u.plan(720, 1080, "best", fps=50, ai_ok=True)
    assert heavy.kind == "lanczos" and heavy.reason == "too_heavy"


# ---- Einstellungen

def test_quality_parsing_cleans_up_bad_input():
    assert u.parse_quality(None, "box") == u.Quality("off", 0)
    assert u.parse_quality({"tier": "good", "height": 1440}, "box") == u.Quality("good", 1440)
    assert u.parse_quality({"tier": "x", "height": 999}, "box") == u.Quality("off", 0)
    assert u.parse_quality({"tier": "good", "height": "auto"}, "browser").height == "auto"
    assert u.parse_quality({"tier": "good", "height": "auto"}, "box").height == 0   # auto gibt es nur im Browser
    assert u.parse_quality({"tier": "good", "height": True}, "box").height == 0


def test_browser_target_comes_from_the_screen():
    assert [u.screen_height(x) for x in (None, 0, 800, 999, 1080, 1200, 1440, 1999, 2160)] == [0, 0, 0, 0, 1080, 1080, 1440, 1440, 2160]


# ---- Spec und Profile

def test_spec_only_exists_when_scaling():
    assert u.make_spec(u.Plan("passthrough"), "box") is None
    assert u.make_spec(u.Plan("encode"), "box") is None


def test_scale_filter_never_shrinks_and_keeps_the_aspect_ratio():
    s = u.make_spec(u.plan(576, 1080, "good"), "browser")
    assert "h='max(ih,1080)'" in s.vf and "*dar/2" in s.vf and s.vf.endswith("setsar=1") and s.vf.startswith("yadif=")


def test_codec_and_bitrate_follow_target_and_height():
    assert u.make_spec(u.plan(576, 1080, "good"), "box").codec == "h264"
    assert u.make_spec(u.plan(576, 2160, "good"), "box").codec == "hevc"
    assert u.make_spec(u.plan(576, 2160, "good"), "browser").codec == "h264"
    assert u.make_spec(u.plan(576, 2160, "good"), "plex").codec == "h264"
    assert u.make_spec(u.plan(576, 1080, "good"), "box").kbit == 8000
    assert u.make_spec(u.plan(576, 2160, "good"), "box").kbit == 16000


def test_same_settings_share_one_profile():
    a = u.make_spec(u.plan(576, 1080, "good"), "browser")
    b = u.make_spec(u.plan(576, 1080, "good"), "box")
    p = u.plan(576, 1080, "good")
    assert u.profile_of(p, a) == u.profile_of(p, b) == "lanczos1080h264"
    assert u.profile_of(u.Plan("encode"), None) == ""


# ---- Master-Playlist

def test_best_variant_is_found_by_height_and_counts_only_video_variants():
    vs = u.video_variants(MASTER)
    assert [(v.index, v.height) for v in vs] == [(0, 360), (1, 720), (2, 540)]   # die reine Audiostufe zählt nicht
    best = u.best_variant(MASTER)
    assert best.index == 1 and best.height == 720 and best.width == 1280


def test_media_playlists_have_no_variants():
    assert not u.is_master("#EXTM3U\n#EXTINF:4,\nseg.ts\n") and u.best_variant("#EXTM3U\n") is None
    assert u.is_master(MASTER)
