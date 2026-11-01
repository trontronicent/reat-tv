"""Plex-Senderlogos: Sender-Logo mit REAT-TV-Badge unten rechts."""
import io

import app.logos as logos
from PIL import Image
from tests.conftest import FR, ZDF, make_png

GREEN = (40, 160, 60, 255)


def open_png(data: bytes) -> Image.Image:
    return Image.open(io.BytesIO(data)).convert("RGBA")


def close(a, b, tol=40):
    return all(abs(x - y) <= tol for x, y in zip(a, b))


def pixels(img):
    """Alle Pixel (Pillow 14 ersetzt getdata durch get_flattened_data)."""
    return list(img.get_flattened_data() if hasattr(img, "get_flattened_data") else img.getdata())


# ---- Badge
def test_badge_is_the_site_logo_mark_plus_wordmark_on_a_dark_plate():
    b = logos.draw_badge(96)
    w, h = b.size
    assert h == 96 and 2.6 <= w / h <= 3.6                      # breite Platte (Zeichen + Schriftzug)
    assert b.getpixel((0, 0))[3] == 0                          # Ecke abgerundet: transparent
    left, right = b.crop((0, 0, w // 3, h)), b.crop((w // 2, 0, w, h))
    assert any(close(p, logos.LIVE, 25) for p in pixels(left)), "roter Aufnahmepunkt links fehlt"
    assert not any(close(p, logos.LIVE, 25) for p in pixels(right))
    assert any(close(p, logos.CYAN, 25) for p in pixels(left)), "Bildschirmrahmen (cyan) fehlt"
    assert any(close(p, logos.TEXT, 25) for p in pixels(right)), 'Schriftzug "REAT TV" (hell) fehlt'
    assert any(close(p, logos.CYAN, 25) for p in pixels(right)), 'Zeile "IPTV · CAST" (cyan) fehlt'
    assert close(b.getpixel((w // 2, 8))[:3], logos.PLATE[:3], 6) and b.getpixel((w // 2, 8))[3] > 200  # dunkle Platte


def test_wordmark_lines_are_equally_wide_like_on_the_site():
    b = logos.draw_badge(120)
    w, h = b.size
    right = b.crop((w // 2, 0, w, h))

    def span(colour, y0, y1):
        xs = [x for x in range(right.width) for y in range(y0, y1)
              if close(right.getpixel((x, y)), colour, 40)]
        return (min(xs), max(xs)) if xs else None

    title, sub = span(logos.TEXT, 10, h // 2), span(logos.CYAN, h // 2, h - 10)
    assert title and sub and abs((title[1] - title[0]) - (sub[1] - sub[0])) <= 0.12 * (title[1] - title[0])


def test_badge_stays_readable_and_is_drawn_without_the_site_fonts(monkeypatch):
    monkeypatch.setattr(logos, "HEAD_FONTS", ("/gibt/es/nicht.ttf",))
    monkeypatch.setattr(logos, "MONO_FONTS", ("/gibt/es/nicht.ttf",))
    b = logos.draw_badge(90)                                    # Ersatzschrift von Pillow, dann fetter gezeichnet
    w, h = b.size
    assert 2.4 <= w / h <= 3.8 and any(close(p, logos.TEXT, 25) for p in pixels(b.crop((w // 2, 0, w, h))))


# ---- Rendern
def test_badge_sits_in_the_bottom_right_corner_of_the_logo():
    out = open_png(logos.render_logo(make_png((300, 150), GREEN), "ZDF"))
    assert out.size == (300, 150)                                # Größe bleibt (zwischen 256 und 512)
    assert close(out.getpixel((10, 10)), GREEN, 2)               # oben links unverändert
    assert close(out.getpixel((150, 20)), GREEN, 2)
    assert not close(out.getpixel((300 - 9, 150 - 9)), GREEN, 30)  # unten rechts: Badge statt Grün
    assert any(close(p, logos.LIVE, 30) for p in pixels(out.crop((150, 90, 300, 150))))  # Zeichen im Badge
    assert any(close(p, logos.TEXT, 30) for p in pixels(out.crop((150, 90, 300, 150))))  # Schriftzug im Badge
    assert not any(close(p, logos.LIVE, 30) for p in pixels(out.crop((0, 0, 150, 75))))  # sonst nirgends


def badge_box(out):
    """Rechteck aller Pixel, die nicht Logo-Grün sind (also das Badge)."""
    xs, ys = [], []
    for y in range(out.height):
        for x in range(out.width):
            if not close(out.getpixel((x, y)), GREEN, 6):
                xs.append(x)
                ys.append(y)
    return min(xs), min(ys), max(xs), max(ys)


def test_badge_is_wide_but_never_wider_than_62_percent_of_the_logo():
    for size in ((300, 150), (512, 60), (256, 256), (400, 400), (1600, 800)):
        out = open_png(logos.render_logo(make_png(size, GREEN), "X"))
        x0, y0, x1, y1 = badge_box(out)
        assert (x1 - x0 + 1) <= 0.62 * out.width + 3, size
        assert x1 >= out.width - 12 and y1 >= out.height - 12, size            # sitzt unten rechts
        assert x0 > out.width * 0.3 and y0 > out.height * 0.2, size            # und bedeckt nicht das ganze Logo


def test_transparent_logo_areas_stay_transparent():
    logo = Image.new("RGBA", (300, 300), (0, 0, 0, 0))
    logo.paste((255, 255, 255, 255), (100, 100, 200, 200))
    buf = io.BytesIO()
    logo.save(buf, "PNG")
    out = open_png(logos.render_logo(buf.getvalue(), "X"))
    assert out.getpixel((5, 5))[3] == 0 and out.getpixel((150, 150)) == (255, 255, 255, 255)


def test_small_logos_are_scaled_up_and_large_ones_down():
    assert open_png(logos.render_logo(make_png((64, 32)), "S")).size == (256, 128)
    assert open_png(logos.render_logo(make_png((1600, 800)), "B")).size == (512, 256)
    assert open_png(logos.render_logo(make_png((100, 500)), "H")).size == (100, 500)  # hochkant: längste Seite zählt


def test_very_wide_logo_keeps_its_shape_and_the_badge_fits():
    out = open_png(logos.render_logo(make_png((512, 60)), "W"))
    assert out.size == (512, 60)
    assert out.getpixel((490, 40))[3] > 0 and close(out.getpixel((8, 8)), GREEN, 2)


def test_unreadable_or_missing_logo_becomes_an_initials_tile_with_badge():
    for source in (None, b"", b"<svg xmlns='http://www.w3.org/2000/svg'/>", b"kein bild"):
        out = open_png(logos.render_logo(source, "VOX HD [Reat TV]"))
        assert out.size == (logos.TILE, logos.TILE)
        colors = set(pixels(out))
        assert len(colors) > 10 and any(close(c, logos.LIVE, 30) for c in colors)   # Text, Badge
    # Beschriftung: ganzer Name ohne [Zusätze] und (Klammern), in Großbuchstaben
    assert logos._label("VOX HD [Reat TV]") == "VOX HD" and logos._label("") == "TV" and logos._label("[x]") == "TV"
    assert logos._label("ORF 2 (720p)") == "ORF 2" and logos._label("kabel eins  Doku") == "KABEL EINS DOKU"


def test_similar_names_get_different_tiles():
    # früher hießen alle ORF-Sender nur "ORF", und "kabel eins Doku" wurde zu "KABE"
    tiles = {n: logos.render_logo(None, n) for n in ("ORF 1", "ORF 2", "ORF III HD", "kabel eins", "kabel eins Doku")}
    assert len(set(tiles.values())) == len(tiles)


def test_long_names_are_wrapped_and_still_fit_the_tile():
    out = open_png(logos.render_logo(None, "Ein wirklich sehr langer Sendername mit vielen Wörtern HD"))
    assert out.size == (logos.TILE, logos.TILE)
    margin = int(logos.TILE * 0.06)  # Text bleibt innerhalb der Kachel (ohne Badge-Ecke): links/oben bleibt Rand
    assert all(out.getpixel((x, y))[:3] == logos.TILE_BG[:3] for x in range(8, margin) for y in range(20, 200, 40))


def test_logo_key_changes_with_url_name_and_badge_version(monkeypatch):
    a = logos.logo_key("http://l/a.png", "ZDF")
    assert a == logos.logo_key("http://l/a.png", "ZDF")
    assert a != logos.logo_key("http://l/b.png", "ZDF") and a != logos.logo_key("http://l/a.png", "ZDF2")
    monkeypatch.setattr(logos, "BADGE_VERSION", logos.BADGE_VERSION + 1)
    assert a != logos.logo_key("http://l/a.png", "ZDF")


def test_wikimedia_svg_is_replaced_by_its_png_rendering():
    svg = "https://upload.wikimedia.org/wikipedia/commons/a/ab/Name.svg"
    # Wikimedia erlaubt nur feste Vorschau-Breiten: 500 statt 512 (sonst Fehler 400)
    assert logos.source_url(svg) == "https://upload.wikimedia.org/wikipedia/commons/thumb/a/ab/Name.svg/500px-Name.svg.png"
    thumb = "https://upload.wikimedia.org/wikipedia/commons/thumb/3/3f/N.svg/960px-N.svg.png"
    assert logos.source_url(thumb) == thumb
    assert logos.source_url("https://x.example/logo.svg") == "https://x.example/logo.svg"
    assert logos.source_url("https://x.example/logo.png") == "https://x.example/logo.png"


# ---- Endpunkt und XMLTV
def fav(env, *ids):
    for cid in ids:
        env.client.post("/api/favorite", json={"id": cid, "on": True})


def test_logo_endpoint_serves_the_logo_with_badge_and_caches_it(env):
    fav(env, ZDF)
    r = env.client.get("/plex/logo/1.png")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert "max-age" in r.headers["cache-control"]
    img = open_png(r.content)
    assert img.size == (300, 150) and any(close(p, logos.LIVE, 30) for p in pixels(img.crop((150, 90, 300, 150))))
    env.client.get("/plex/logo/1.png")
    assert sum(q.url.path == "/zdf.png" for q in env.seen) == 1            # Logo nur einmal geladen
    cached = list((env.settings.data_dir / "plexlogos").glob("*.png"))
    assert len(cached) == 1 and cached[0].name.startswith(ZDF)


def test_logo_downloads_identify_themselves_honestly(env):
    fav(env, ZDF)
    env.client.get("/plex/logo/1.png")
    ua = next(q.headers["user-agent"] for q in env.seen if q.url.path == "/zdf.png")
    assert ua == logos.USER_AGENT and "ReatTV" in ua and "Mozilla" not in ua  # kein Browser-Tarnname


def test_user_agent_carries_the_contact_the_user_configured():
    assert logos.user_agent("") == logos.USER_AGENT == logos.user_agent("   ")
    assert logos.user_agent("me@example.org") == "ReatTV/1.0 (private home-use IPTV tool; non-commercial; me@example.org)"


def test_configured_contact_is_sent_with_logo_downloads(env):
    env.settings.logo_contact = "me@example.org"
    fav(env, ZDF)
    env.client.get("/plex/logo/1.png")
    ua = next(q.headers["user-agent"] for q in env.seen if q.url.path == "/zdf.png")
    assert ua.endswith("non-commercial; me@example.org)")


def test_contact_setting_is_read_from_the_environment(monkeypatch):
    from config import load_settings
    monkeypatch.setenv("IPTV_LOGO_CONTACT", "me@example.org")
    assert load_settings().logo_contact == "me@example.org"
    monkeypatch.delenv("IPTV_LOGO_CONTACT")
    assert load_settings().logo_contact == ""


def swap_logo(env, url):
    env.lists["text"] = env.lists["text"].replace("http://l/zdf.png", url)
    env.client.post("/api/playlist", json={"url": "http://other.example/l.m3u"})


def test_failed_logo_download_shows_a_tile_but_is_not_cached_for_good(env):
    fav(env, ZDF)
    swap_logo(env, "http://l/forbidden.png")
    r = env.client.get("/plex/logo/1.png")
    assert r.status_code == 200 and open_png(r.content).size == (logos.TILE, logos.TILE)
    assert r.headers["cache-control"] == "no-cache"
    assert not list((env.settings.data_dir / "plexlogos").glob("*.png"))      # nichts dauerhaft gespeichert


def test_failed_logo_download_is_not_retried_every_time_but_after_a_while(env, monkeypatch):
    import time
    fav(env, ZDF)
    swap_logo(env, "http://l/forbidden.png")
    tries = lambda: sum(q.url.path == "/forbidden.png" for q in env.seen)  # noqa: E731
    env.client.get("/plex/logo/1.png")
    env.client.get("/plex/logo/1.png")
    assert tries() == 1                                    # Plex fragt oft nach: den Logo-Server nicht jedes Mal belasten
    real, offset = time.monotonic, [0]
    monkeypatch.setattr(time, "monotonic", lambda: real() + offset[0])
    offset[0] = 700                                        # nach der Wartezeit wird es erneut versucht
    env.client.get("/plex/logo/1.png")
    assert tries() == 2


def test_logo_endpoint_without_a_logo_gives_the_initials_tile(env):
    fav(env, FR)  # "France X" hat kein Logo in der Playlist
    r = env.client.get("/plex/logo/1.png")
    assert r.status_code == 200 and open_png(r.content).size == (logos.TILE, logos.TILE)


def test_logo_endpoint_survives_an_unreadable_image(env):
    fav(env, ZDF)
    swap_logo(env, "http://l/gone.jpg")                    # der Test-Server liefert dafür Datenmüll statt eines Bildes
    r = env.client.get("/plex/logo/1.png")
    assert r.status_code == 200 and open_png(r.content).size == (logos.TILE, logos.TILE)  # Kachel statt Fehler


def test_logo_changes_are_rendered_again_and_old_files_removed(env):
    fav(env, ZDF)
    env.client.get("/plex/logo/1.png")
    env.client.post("/api/rename", json={"id": ZDF, "name": "Zweites"})
    env.client.get("/plex/logo/1.png")
    cached = list((env.settings.data_dir / "plexlogos").glob("*.png"))
    assert len(cached) == 1                                                    # alte Datei aufgeräumt


def test_logo_endpoint_unknown_number_is_404(env):
    fav(env, ZDF)
    assert env.client.get("/plex/logo/9.png").status_code == 404


def test_without_pillow_the_original_logo_is_served(env, monkeypatch):
    monkeypatch.setattr("app.logos.available", lambda: False)
    fav(env, ZDF, FR)
    r = env.client.get("/plex/logo/1.png")
    assert r.status_code == 200 and r.content == make_png()                    # unverändert, ohne Badge
    assert env.client.get("/plex/logo/2.png").status_code == 404               # FR hat gar kein Logo


def test_xmltv_icons_point_to_our_badged_logos(env):
    fav(env, ZDF, FR)
    import xml.etree.ElementTree as ET
    root = ET.fromstring(env.client.get("/plex/xmltv.xml").content)
    src = {c.get("id"): c.find("icon").get("src") for c in root.findall("channel")}
    assert src["1"] == f"http://testserver/plex/logo/1.png?v={logos.logo_key('http://l/zdf.png', 'ZDF')}"
    assert src["2"] == f"http://testserver/plex/logo/2.png?v={logos.logo_key('', 'France X')}"   # auch ohne Logo
