from pathlib import Path

from tests.conftest import ui_text, ui_js


def test_epg_row_support_is_shipped(env):
    js = ui_js(env)
    assert "/api/epg/now" in js and "loadEpgNow" in js
    assert "let ROW = 64" in js and "--row" in js


def test_epg_card_and_settings_are_shipped(env):
    html = env.client.get("/").text
    for needle in ('id="epgcard"', 'id="epgnow"', 'id="epgnext"', 'id="epgset"', 'id="epgcountries"', 'id="epgRefresh"'):
        assert needle in html, needle
    js = ui_js(env)
    assert "/api/epg/channel/" in js and "/api/epg/countries" in js and "/api/epg/status" in js


def test_guide_tab_is_shipped(env):
    html = env.client.get("/").text
    for needle in ('id="tabGuide"', 'id="guide"', 'id="gPrev"', 'id="gNow"', 'id="gNext"', 'id="gcanvas"'):
        assert needle in html, needle
    js = ui_js(env)
    assert "/api/epg/guide" in js and "renderGuide" in js


def test_active_channel_markers_are_shipped(env):
    js = ui_js(env)
    for needle in ("localId", "boxChan", "refreshPlaying", "channel_id"):
        assert needle in js, needle
    for needle in ("Läuft im Browser", "Läuft auf der TV-Box", "Playing in the browser", "Playing on the TV box"):
        assert needle in ui_text(env), needle
    css = env.client.get("/static/style.css").text
    assert ".pb.here" in css and ".pb.box" in css


def test_whats_playing_overview_is_shipped(env):
    assert 'id="playcap"' in env.client.get("/").text
    assert "playcap" in ui_js(env)


def test_cast_does_not_stop_the_local_player(env):
    # Browser und Box dürfen gleichzeitig laufen: castHere darf stopLocal nicht aufrufen
    js = ui_js(env)
    body = js.split("async function castHere()")[1].split("async function retranscode")[0]
    assert "stopLocal()" not in body


def test_resume_works_even_if_another_channel_is_selected(env):
    js = ui_js(env)
    body = js.split("async function restoreSession()")[1].split("$('#plLoad')")[0]
    assert "res !== sel" in body  # der laufende Sender wird unabhängig vom gewählten fortgesetzt


def test_box_marker_survives_short_status_dropouts(env):
    # die Box hängt im Hotspot: einzelne leere/fehlgeschlagene Abfragen dürfen die Markierung nicht löschen
    js = ui_js(env)
    assert "BOX_GRACE" in js and "settleBoxChan" in js
    body = js.split("async function pollBox()")[1].split("$('#stopBtn')")[0]
    assert body.count("settleBoxChan(") == 2  # Erfolgs- und Fehlerpfad
    assert "boxChan = null" not in body


def test_player_has_no_scanline_overlay(env):
    # die Streifen lagen als ::after über dem Video und verschwanden nur im Vollbild
    css = env.client.get("/static/style.css").text
    assert ".screen::after" not in css and "repeating-linear-gradient" not in css


def test_page_cannot_scroll_sideways_on_phones(env):
    css = env.client.get("/static/style.css").text
    assert ".pl input { flex: 1 1 180px; min-width: 0; }" in css
    assert "overflow-x: clip" in css


def test_gentle_stream_test_is_shipped(env):
    assert 'id="testBtn"' in env.client.get("/").text
    js = ui_js(env)
    assert "/api/test" in js and "testStream" in js


def test_kept_channels_are_marked_in_the_list(env):
    js = ui_js(env)
    assert "c.kept" in js and "nicht in der aktuellen Liste" in ui_text(env)


def test_reloading_the_list_does_not_touch_the_players(env):
    # loadAll (Liste neu laden) darf weder den lokalen Player stoppen noch die Box
    js = ui_js(env)
    body = js.split("async function loadAll()")[1].split("// Nach dem Neuladen")[0]
    assert "stopLocal(" not in body and "playHere(" not in body and "castHere(" not in body
    assert "/api/cast/stop" not in body


def test_offline_marker_and_list_test_are_shipped(env):
    html = env.client.get("/").text
    for needle in ('id="testAll"', 'id="testStop"', 'id="testinfo"'):
        assert needle in html, needle
    js = ui_js(env)
    for needle in ("offBadge", "setOffline", "markOnline", "/api/testrun", "/api/online", "'playing'"):
        assert needle in js, needle
    css = env.client.get("/static/style.css").text
    assert ".offl" in css and ".row.off" in css


def test_playing_clears_the_offline_marker_for_browser_and_box(env):
    js = ui_js(env)
    assert "addEventListener('playing'" in js and "markOnline(localId)" in js
    assert "b.state === 'PLAYING'" in js and "markOnline(b.channel_id)" in js


def test_row_layout_name_line_and_programme_line_span_the_full_width(env):
    # drei Rasterzeilen: 1. Name + Badges (volle Breite), 2. Untertitel | Symbole, 3. "Jetzt" (volle Breite)
    css = env.client.get("/static/style.css").text
    for rule in (".row .nmrow { grid-column: 3 / -1; grid-row: 1; }", ".row .sub { grid-column: 3; grid-row: 2; }",
                 ".row .acts { grid-column: 4; grid-row: 2;", ".row .epg { grid-column: 3 / -1; grid-row: 3; }"):
        assert rule in css, rule
    assert "--row: 64px" in css and "height: var(--row)" in css  # app.js liest --row
    js = ui_js(env)
    row = js.split("function rowHtml(c, i) {")[1].split("function renderList")[0]
    assert '<div class="meta">' not in row and row.index('class="nmrow"') < row.index('class="sub"') < row.index('class="acts"')
    assert row.index('class="acts"') < row.index("${epg}")  # "Jetzt" kommt nach den Symbolen, nicht daneben


def test_stream_properties_are_shown_behind_the_name(env):
    js = ui_js(env)
    assert "infoBadges" in js and "setInfo" in js and "applyResult" in js
    name_line = js.split('<div class="nmrow">')[1].split('<div class="sub">')[0]
    assert name_line.index("${offBadge(c)}") < name_line.index("${infoBadges(c)}") < name_line.index("${badgesFor(c.id)}")
    css = env.client.get("/static/style.css").text
    assert ".mi " in css and "@container" in css and ".row .nmrow { container-type: inline-size; }" in css


def test_settings_live_in_their_own_tab(env):
    html = env.client.get("/").text
    assert 'id="tabSettings"' in html and 'id="settings"' in html
    settings = html.split('<div id="settings">')[1].split('<section id="right"')[0]
    for needle in ('id="mode"', 'id="encoder"', 'id="applyPb"', 'id="plurl"', 'id="plLoad"', 'id="epgcountries"', 'id="epgRefresh"'):
        assert needle in settings, needle
    # nichts davon steht mehr beim Sender, und die Plex-Angaben gibt es nur noch in der Hilfe
    right = html.split('<section id="right"')[1]
    for needle in ('id="mode"', 'id="pb"', 'id="plexset"', 'id="plexTuner"', 'id="epgset"', 'id="plurl"'):
        assert needle not in right, needle
    js = ui_js(env)
    assert "settings-mode" in js and "refreshPlexInfo" not in js and "plexTuner" not in js
    assert "main.settings-mode #settings" in env.client.get("/static/style.css").text


def test_footer_banner(env):
    html = env.client.get("/").text
    assert "made with" in html and "rkayswiss / Reat Kay" in html


def test_frontend_assets_served(env):
    for path, needle in [("/", 'id="list"'), ("/static/app.js", "ROW"), ("/static/style.css", "#list"),
                         ("/static/vendor/hls.min.js", "Hls")]:
        r = env.client.get(path)
        assert r.status_code == 200, path
        assert needle in r.text, path


def test_phone_layout_has_menu_views_and_mini_bar(env):
    html = env.client.get("/").text
    assert "viewport-fit=cover" in html
    for ident in ('id="menuBtn"', 'id="drawer"', 'id="scrim"', 'id="mini"', 'id="filterBtn"', "/static/mobile.js"):
        assert ident in html, ident
    css = env.client.get("/static/style.css").text
    phone = css.split("/* ---------- Handy und kleines Tablet (bis 820 px)")[1]
    for rule in ('body[data-view="player"] #left { display: none; }', 'body:not([data-view="player"]) #right { display: none; }',
                 "#drawer { display: flex;", "body.nav-open #drawer", ".player { display: contents; }", "--row: 88px",
                 "font-size: 16px; min-height: 44px", "(max-height: 520px)", "env(safe-area-inset-bottom"):
        assert rule in phone, rule
    js = env.client.get("/static/mobile.js").text
    assert "popstate" in js and "history.pushState" in js and "inert" in js     # Zurück-Taste und Fokus beim offenen Menü
    assert "has-sel" in ui_js(env)


def test_row_height_comes_from_the_stylesheet(env):
    js = ui_js(env)
    assert "readRow()" in js and "getPropertyValue('--row')" in js
    assert "addEventListener('resize'" in js


def test_static_files_are_revalidated_not_kept_blindly(env):
    r = env.client.get("/static/style.css")
    assert r.headers["cache-control"] == "no-cache" and r.headers.get("etag")
    assert env.client.get("/static/style.css", headers={"if-none-match": r.headers["etag"]}).status_code == 304
    html = env.client.get("/").text
    assert "/static/style.css?v=" in html and "/static/mobile.js?v=" in html


def test_no_native_browser_dialogs_are_used(env):
    import re
    for name in ("app.js", "mobile.js"):
        js = env.client.get(f"/static/{name}").text
        assert not re.search(r"(?<![\w.])(prompt|confirm|alert)\(", js), name       # eigene Dialoge: askText / askConfirm
    html = env.client.get("/").text
    assert '<dialog id="dlg"' in html and 'id="dlgInput"' in html
    assert "showModal()" in ui_js(env)


def test_license_credit_and_notices_ship_with_the_repo():
    root = Path(__file__).resolve().parent.parent
    lic = (root / "LICENSE").read_text(encoding="utf-8")
    assert "rkayswiss / Reat Kay" in lic and "rkayswiss / Reat Kay" in (root / "app/static/index.html").read_text(encoding="utf-8")
    assert "based on Reat TV by Reat Kay (https://github.com/trontronicent/reat-tv)" in lic
    notices = (root / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    assert "hls.js" in notices and "Apache-2.0" in notices and (root / "app/static/vendor/hls.js.LICENSE").exists()
