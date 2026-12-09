import socket
import threading
import time

import pytest
import uvicorn
from playwright.sync_api import sync_playwright

from tests.conftest import NOW, ZDF
from tests.test_epg_api import P


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class LiveServer:
    def __init__(self, app):
        self.port = free_port()
        config = uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning")
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        self.thread.start()
        for _ in range(100):
            if getattr(self.server, "started", False):
                return
            time.sleep(0.05)
        raise RuntimeError("live_server did not start in time")

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5)


# live_server runs the real FastAPI lifespan (unlike TestClient, which skips it).
# Safe here: build_env() passes a fake ENCODERS list, so Planner._encoders is
# already set and start_background()'s detect_encoders() probe never runs; and
# Settings() leaves sr_python/sr_model unset, so sr_cfg is None, sr_test_pending
# is False, and check_model() skips the real sr.selftest() call too.
@pytest.fixture
def live_server(env):
    srv = LiveServer(env.app)
    srv.start()
    yield srv
    srv.stop()


# Hand-rolled instead of pytest-playwright's auto-wired browser/page fixtures:
# their session-scoped sync API clashes with this project's asyncio.run()-based
# tests (both want the thread's event loop), so we drive sync_playwright() ourselves.
@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True, args=["--mute-audio"])
        yield b
        b.close()


@pytest.fixture
def page(browser):
    context = browser.new_context()
    pg = context.new_page()
    yield pg
    context.close()


VIEWPORTS = [
    pytest.param({"width": 1920, "height": 1080}, id="desktop-1920"),
    pytest.param({"width": 960, "height": 1080}, id="desktop-960-halfsize"),
    pytest.param({"width": 390, "height": 844}, id="mobile-390"),
]


def wait_app_ready(page):
    """Waits for app.js to actually run and populate real channel data, not just
    for the static placeholder markup that's present in index.html before any JS runs.
    `channels` is a top-level `let` in a plain (non-module) script, so it never
    attaches to `window` -- `window.channels` is always undefined; check it bare."""
    page.wait_for_function("typeof channels !== 'undefined' && channels.length > 0")


@pytest.mark.parametrize("viewport", VIEWPORTS)
def test_page_loads(live_server, page, viewport):
    page.set_viewport_size(viewport)
    page.goto(live_server.url)
    wait_app_ready(page)


def seed_guide(env):
    env.epg.db.replace_source("pluto", {ZDF: "Z1"}, [
        P("Z1", -600, 1200, "Heute Show", "Satire", "Show"),
    ])
    env.epg.db.set_status("pluto", True, "", 1, NOW)
    env.epg.now = lambda: NOW


def open_guide(page, live_server, env):
    seed_guide(env)
    # The backend's clock is the fixed NOW; pin the browser's clock to it too,
    # otherwise the guide window (anchored on Date.now()) misses the programme.
    page.clock.set_fixed_time(NOW)
    page.goto(live_server.url)
    wait_app_ready(page)   # don't evaluate against `channels` before app.js has fetched it
    page.evaluate("id => (channels.find(c => c.id === id).favorite = true)", ZDF)
    if page.locator("#menuBtn").is_visible():   # mobile viewport: tabs live in the drawer, not the page bar
        page.click("#menuBtn")
    page.click("#tabGuide")


def test_guide_block_has_start_stop_attrs(live_server, page, env):
    page.set_viewport_size({"width": 1920, "height": 1080})
    open_guide(page, live_server, env)
    block = page.locator(".gp", has_text="Heute Show")
    block.wait_for()
    assert block.get_attribute("data-start") == str(NOW - 600)
    assert block.get_attribute("data-stop") == str(NOW + 1200)


DESKTOP_VIEWPORTS = VIEWPORTS[:2]


@pytest.mark.parametrize("viewport", DESKTOP_VIEWPORTS)
def test_clicking_show_opens_dialog_without_opening_player(live_server, page, env, viewport):
    page.set_viewport_size(viewport)
    open_guide(page, live_server, env)
    page.locator(".gp", has_text="Heute Show").click()
    dlg = page.locator("#showDlg")
    assert dlg.get_attribute("open") is not None
    assert "Heute Show" in page.locator("#showDlgTitle").inner_text()
    # the player must not have been forced open/selected by just viewing details
    assert page.locator("#title").inner_text() != "ZDF"


def test_dialog_shows_description_for_past_show(live_server, page, env):
    page.set_viewport_size({"width": 1920, "height": 1080})
    env.epg.db.replace_source("pluto", {ZDF: "Z1"}, [
        P("Z1", -3600, -600, "Fruehshow", "Morgenmagazin", "News"),
        P("Z1", -600, 1200, "Heute Show", "Satire", "Show"),
    ])
    env.epg.db.set_status("pluto", True, "", 1, NOW)
    env.epg.now = lambda: NOW
    page.clock.set_fixed_time(NOW)
    page.goto(live_server.url)
    wait_app_ready(page)
    page.evaluate("id => (channels.find(c => c.id === id).favorite = true)", ZDF)
    page.click("#tabGuide")
    page.locator(".gp", has_text="Fruehshow").click()
    body = page.locator("#showDlgBody")
    body.wait_for()
    assert "Morgenmagazin" in body.inner_text()
    assert "News" in page.locator("#showDlg").inner_text()


def test_dialog_close_leaves_playback_untouched(live_server, page, env):
    page.set_viewport_size({"width": 1920, "height": 1080})
    open_guide(page, live_server, env)
    page.click("#tabAll")
    page.locator(".row", has_text="ZDF").click()
    page.click("#watchBtn")
    page.wait_for_function("typeof localId !== 'undefined' && localId !== null")
    page.click("#tabGuide")
    page.locator(".gp", has_text="Heute Show").click()
    page.locator("#showDlg").press("Escape")
    page.locator("#showDlg").wait_for(state="hidden")
    assert page.evaluate("localId") == ZDF   # still the same channel, dialog never touched it


def test_dialog_cast_button_switches_cast(live_server, page, env):
    page.set_viewport_size({"width": 1920, "height": 1080})
    open_guide(page, live_server, env)
    page.locator(".gp", has_text="Heute Show").click()
    page.click("#showDlgCast")
    page.locator("#showDlg").wait_for(state="hidden")
    page.wait_for_function("typeof boxChan !== 'undefined' && boxChan !== null", timeout=6000)
    assert page.evaluate("boxChan") == env.caster.channel_id


def test_dialog_watch_button_switches_local_playback(live_server, page, env):
    page.set_viewport_size({"width": 1920, "height": 1080})
    open_guide(page, live_server, env)
    page.locator(".gp", has_text="Heute Show").click()
    page.click("#showDlgWatch")
    page.locator("#showDlg").wait_for(state="hidden")
    page.wait_for_function("typeof localId !== 'undefined' && localId !== null", timeout=6000)
    assert page.evaluate("localId") == ZDF


def test_mobile_guide_show_click_does_not_open_player(live_server, page, env):
    page.set_viewport_size({"width": 390, "height": 844})
    open_guide(page, live_server, env)
    page.locator(".gp", has_text="Heute Show").click()
    assert page.locator("#showDlg").get_attribute("open") is not None
    assert page.evaluate("document.body.dataset.view") == "guide"   # stayed on the guide pane, didn't switch to "player"


def all_channel_ids(env):
    return [c["id"] for c in env.client.get("/api/channels").json()]


def test_zap_continues_cast_not_just_local(live_server, page, env):
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(live_server.url)
    wait_app_ready(page)
    if page.locator("#menuBtn").is_visible():   # mobile viewport: tabs live in the drawer, not the page bar
        page.click("#menuBtn")
    page.click("#tabAll")
    page.locator(".row").first.click()
    page.click("#castBtn")
    page.wait_for_function("typeof boxChan !== 'undefined' && boxChan !== null", timeout=6000)
    casted_before = page.evaluate("boxChan")
    page.click("#nextCh")
    page.wait_for_function("(before) => boxChan !== null && boxChan !== before", arg=casted_before, timeout=6000)
    assert page.evaluate("selected.id") == page.evaluate("boxChan")


def test_zap_rapid_double_tap_keeps_the_cast_chain(live_server, page, env):
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(live_server.url)
    wait_app_ready(page)
    if page.locator("#menuBtn").is_visible():   # mobile viewport: tabs live in the drawer, not the page bar
        page.click("#menuBtn")
    page.click("#tabAll")
    page.locator(".row").first.click()
    page.click("#castBtn")
    page.wait_for_function("typeof boxChan !== 'undefined' && boxChan !== null", timeout=6000)
    page.click("#nextCh")
    page.click("#nextCh")  # fired immediately after, before the first cast POST necessarily resolved
    page.wait_for_function(
        "boxChan !== null && selected && selected.id === boxChan", timeout=6000)
    assert page.evaluate("selected.id") == page.evaluate("boxChan")


def test_zap_rapid_double_tap_keeps_local_playback_in_sync(live_server, page, env):
    # Not cast-related: a rapid double-tap while only playing locally (no box involved) must not
    # leave `selected` and `localId` pointing at different channels. Forces the exact ordering a
    # passive rapid-click test can't reliably trigger (see test_zap_second_tap_wins_... below):
    # the SECOND tap's /api/playback/<id> GET is released before the FIRST tap's.
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(live_server.url)
    wait_app_ready(page)
    if page.locator("#menuBtn").is_visible():   # mobile viewport: tabs live in the drawer, not the page bar
        page.click("#menuBtn")
    page.click("#tabAll")
    page.locator(".row").first.click()
    page.click("#watchBtn")
    page.wait_for_function("typeof localId !== 'undefined' && localId !== null")

    held = []
    page.route("**/api/playback/*", lambda route: held.append(route))
    try:
        page.click("#nextCh")
        for _ in range(100):
            if len(held) >= 1:
                break
            page.wait_for_timeout(50)
        assert len(held) == 1, "the first tap's playback lookup never arrived"
        page.click("#nextCh")
        for _ in range(100):
            if len(held) >= 2:
                break
            page.wait_for_timeout(50)
        assert len(held) == 2, "the second tap's playback lookup never arrived while the first was held open"
        held[1].continue_()   # the second (newer) tap resolves first
        held[0].continue_()   # the first (now-stale) tap resolves after
        page.wait_for_function("selected && selected.id === localId", timeout=6000)
        assert page.evaluate("selected.id") == page.evaluate("localId")
    finally:
        page.unroute("**/api/playback/*")


def test_zap_second_tap_wins_even_if_first_select_still_pending(live_server, page, env):
    # Forces the exact ordering a passive rapid-click test can't reliably trigger: the SECOND
    # tap's /api/playback/<id> GET (inside select()) is released before the FIRST tap's.
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(live_server.url)
    wait_app_ready(page)
    if page.locator("#menuBtn").is_visible():
        page.click("#menuBtn")
    page.click("#tabAll")
    page.locator(".row").first.click()
    page.click("#castBtn")
    page.wait_for_function("typeof boxChan !== 'undefined' && boxChan !== null", timeout=6000)

    held = []
    page.route("**/api/playback/*", lambda route: held.append(route))
    try:
        page.click("#nextCh")
        for _ in range(100):
            if len(held) >= 1:
                break
            page.wait_for_timeout(50)   # time.sleep() wouldn't let Playwright's own event delivery run at all
        assert len(held) == 1, "the first tap's playback lookup never arrived"
        page.click("#nextCh")
        for _ in range(100):
            if len(held) >= 2:
                break
            page.wait_for_timeout(50)
        assert len(held) == 2, "the second tap's playback lookup never arrived while the first was held open"
        held[1].continue_()   # the second (newer) tap resolves first
        held[0].continue_()   # the first (now-stale) tap resolves after
        page.wait_for_function("boxChan !== null && selected && selected.id === boxChan", timeout=6000)
        assert page.evaluate("selected.id") == page.evaluate("boxChan")
    finally:
        page.unroute("**/api/playback/*")


def test_zap_cast_requests_are_never_sent_concurrently(live_server, page, env):
    # Proves castHere() calls triggered by zap() are genuinely serialized at the network level,
    # not just "usually fast enough not to overlap": holds the first /api/cast/play request open,
    # fires a second tap, and asserts a second request cannot be sent until the first is released.
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(live_server.url)
    wait_app_ready(page)
    if page.locator("#menuBtn").is_visible():
        page.click("#menuBtn")
    page.click("#tabAll")
    page.locator(".row").first.click()
    page.click("#castBtn")
    page.wait_for_function("typeof boxChan !== 'undefined' && boxChan !== null", timeout=6000)

    held = []
    page.route("**/api/cast/play", lambda route: held.append(route))
    try:
        page.click("#nextCh")
        for _ in range(100):
            if len(held) >= 1:
                break
            page.wait_for_timeout(50)   # time.sleep() wouldn't let Playwright's own event delivery run at all
        assert len(held) == 1, "expected exactly one in-flight cast request"
        page.click("#nextCh")
        page.wait_for_timeout(300)   # give a non-serialized implementation a chance to send a second request too early
        assert len(held) == 1, "a second cast request was sent before the first settled: calls are not serialized"
        held[0].continue_()   # release the first; only now may the second be sent
        for _ in range(100):
            if len(held) >= 2:
                break
            page.wait_for_timeout(50)
        assert len(held) == 2
        held[1].continue_()
        page.wait_for_function("boxChan !== null && selected && selected.id === boxChan", timeout=6000)
        assert page.evaluate("selected.id") == page.evaluate("boxChan")
    finally:
        page.unroute("**/api/cast/play")


def test_zap_rapid_double_tap_keeps_both_local_and_cast_in_sync(live_server, page, env):
    # Both chains active at once (watching locally AND casting the same channel): a rapid
    # double-tap must converge both localId and boxChan onto the second tap's target, not just one.
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(live_server.url)
    wait_app_ready(page)
    if page.locator("#menuBtn").is_visible():
        page.click("#menuBtn")
    page.click("#tabAll")
    page.locator(".row").first.click()
    page.click("#watchBtn")
    page.wait_for_function("typeof localId !== 'undefined' && localId !== null")
    page.click("#castBtn")
    page.wait_for_function("typeof boxChan !== 'undefined' && boxChan !== null", timeout=6000)

    held = []
    page.route("**/api/playback/*", lambda route: held.append(route))
    try:
        page.click("#nextCh")
        for _ in range(100):
            if len(held) >= 1:
                break
            page.wait_for_timeout(50)
        assert len(held) == 1, "the first tap's playback lookup never arrived"
        page.click("#nextCh")
        for _ in range(100):
            if len(held) >= 2:
                break
            page.wait_for_timeout(50)
        assert len(held) == 2, "the second tap's playback lookup never arrived while the first was held open"
        held[1].continue_()   # the second (newer) tap resolves first
        held[0].continue_()   # the first (now-stale) tap resolves after
        page.wait_for_function(
            "selected && selected.id === localId && boxChan !== null && selected.id === boxChan", timeout=6000)
        assert page.evaluate("selected.id") == page.evaluate("localId")
        assert page.evaluate("selected.id") == page.evaluate("boxChan")
    finally:
        page.unroute("**/api/playback/*")


def test_zap_select_failure_does_not_leave_cast_chain_stuck(live_server, page, env):
    # If select() fails mid-switch while a cast chain was active, castChainActive must clear
    # (not get stuck true), or a later, unrelated zap() would spuriously try to cast too.
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(live_server.url)
    wait_app_ready(page)
    if page.locator("#menuBtn").is_visible():
        page.click("#menuBtn")
    page.click("#tabAll")
    page.locator(".row").first.click()
    page.click("#castBtn")
    page.wait_for_function("typeof boxChan !== 'undefined' && boxChan !== null", timeout=6000)

    failed = []

    def fail_once(route):
        failed.append(route.request.url)
        route.fulfill(status=500, body="boom")

    page.route("**/api/playback/*", fail_once)
    page.click("#nextCh")   # this zap()'s select() will reject
    page.wait_for_timeout(300)
    page.unroute("**/api/playback/*")
    assert len(failed) == 1, "the forced failure never happened"

    cast_calls = []

    def record_and_continue(route):
        cast_calls.append(route.request.url)
        route.continue_()

    page.route("**/api/cast/play", record_and_continue)
    try:
        page.click("#nextCh")   # a fresh zap(): if the flag were stuck true, this would also try to cast
        page.wait_for_timeout(500)
        assert not cast_calls, "castChainActive was stuck true after the earlier failure: an unrequested cast was sent"
    finally:
        page.unroute("**/api/cast/play")


def test_mini_bar_quick_switch_and_disabled_state(live_server, page, env):
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(live_server.url)
    wait_app_ready(page)
    if page.locator("#menuBtn").is_visible():
        page.click("#menuBtn")
    page.click("#tabAll")
    rows = page.locator(".row")
    rows.first.click()
    page.click("#watchBtn")
    page.wait_for_function("typeof localId !== 'undefined' && localId !== null")
    if page.locator("#menuBtn").is_visible():
        page.click("#menuBtn")
    # #tabFav would empty the list (this env has no favorites), leaving zap() a no-op; use #tabAll
    # instead, which still leaves the player pane so the mini-bar (not #prevCh) is driving zap.
    page.click("#tabAll")
    before = page.evaluate("selected.id")
    page.click("#miniNext")
    page.wait_for_function(
        "(before) => selected && selected.id !== before && localId === selected.id", arg=before, timeout=6000
    )
    assert page.evaluate("localId") == page.evaluate("selected.id")
    # walk to the end of the list and confirm #miniNext disables there. Waiting for localId to
    # catch up (not just selected.id) matters: localId only updates inside playHere()'s async HLS
    # callback, strictly after chrome() has already run synchronously -- so by the time this
    # condition is true, the disabled state chrome() just computed is guaranteed up to date.
    n = len(all_channel_ids(env))
    for _ in range(n + 2):
        if page.locator("#miniNext").is_disabled():
            break
        cur = page.evaluate("selected.id")
        page.click("#miniNext")
        page.wait_for_function(
            "(before) => selected && selected.id !== before && localId === selected.id", arg=cur, timeout=6000)
    page.wait_for_function("document.querySelector('#miniNext').disabled", timeout=6000)
    assert page.locator("#miniNext").is_disabled()


def test_mini_bar_title_not_overflowing_at_360(live_server, page, env):
    page.set_viewport_size({"width": 360, "height": 740})
    page.goto(live_server.url)
    wait_app_ready(page)
    if page.locator("#menuBtn").is_visible():
        page.click("#menuBtn")
    page.click("#tabAll")
    page.locator(".row").first.click()
    page.click("#watchBtn")
    page.wait_for_function("typeof localId !== 'undefined' && localId !== null")
    if page.locator("#menuBtn").is_visible():
        page.click("#menuBtn")
    page.click("#tabAll")  # leave the player pane so #mini is actually shown (it's hidden on [data-view="player"])
    mini_box = page.locator("#mini").bounding_box()
    assert mini_box is not None, "#mini not rendered"
    assert mini_box["width"] <= 360
    title_box = page.locator("#miniTitle").bounding_box()
    assert title_box is not None, "#miniTitle not rendered"
    assert title_box["width"] > 0   # title still has visible room, not collapsed to 0
    # #mini clips overflow silently (overflow:hidden), so a button pushed past its right edge
    # would just vanish rather than fail a naive "does it overlap the title" check -- the real
    # failure mode this needs to catch is any button's box falling outside #mini's own box.
    mini_right = mini_box["x"] + mini_box["width"]
    for sel in ("#miniPrev", "#miniNext", "#miniStop", "#miniPlay"):
        box = page.locator(sel).bounding_box()
        assert box is not None, f"{sel} not rendered"
        assert box["width"] > 0, f"{sel} was squeezed to zero width"
        assert box["x"] >= mini_box["x"] - 1, f"{sel} starts before #mini's left edge"
        assert box["x"] + box["width"] <= mini_right + 1, f"{sel} overflows past #mini's right edge"


def test_dialog_scroll_does_not_trigger_drawer_swipe(live_server, browser, env):
    # Needs its own touch-enabled context (page.touchscreen requires has_touch=True);
    # scoped here rather than on the shared `page` fixture, since has_touch flips the
    # `pointer: coarse` media query for every test in this module, including desktop ones.
    context = browser.new_context(has_touch=True)
    page = context.new_page()
    try:
        page.set_viewport_size({"width": 390, "height": 844})
        open_guide(page, live_server, env)
        page.locator(".gp", has_text="Heute Show").click()
        page.locator("#showDlg").wait_for(state="visible")
        box = page.locator("#showDlgBody").bounding_box()
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + 5)
        page.touchscreen.tap(box["x"] + box["width"] / 2, box["y"] + 5)
        assert page.evaluate("document.body.classList.contains('nav-open')") is False
    finally:
        context.close()


def test_back_button_closes_dialog_not_the_pane(live_server, page, env):
    page.set_viewport_size({"width": 390, "height": 844})
    open_guide(page, live_server, env)
    page.locator(".gp", has_text="Heute Show").click()
    page.locator("#showDlg").wait_for(state="visible")
    page.go_back()
    page.locator("#showDlg").wait_for(state="hidden")
    assert page.evaluate("document.body.dataset.view") == "guide"


def test_back_button_does_not_double_pop_history(live_server, page, env):
    # dialog.close() fires its 'close' event as a queued task, not synchronously -- so an
    # over-pop from the close listener's history.back() wouldn't show up by the time a bare
    # assert right after go_back() runs. A sentinel entry pushed *underneath* the dialog's
    # own entry makes a second, unwanted pop visible: if the close listener also calls
    # history.back() after popstate already closed the dialog, the sentinel gets consumed too.
    page.set_viewport_size({"width": 390, "height": 844})
    open_guide(page, live_server, env)
    page.evaluate("history.pushState({k: 'sentinel'}, '')")
    page.locator(".gp", has_text="Heute Show").click()
    page.locator("#showDlg").wait_for(state="visible")
    page.go_back()
    page.locator("#showDlg").wait_for(state="hidden")
    page.wait_for_timeout(300)
    assert page.evaluate("history.state && history.state.k") == "sentinel"


def test_dialog_close_button_does_not_double_pop_history(live_server, page, env):
    # Closing via the close button (not the back gesture) should still pop exactly the one
    # history entry the dialog itself pushed, leaving an underlying sentinel entry intact.
    page.set_viewport_size({"width": 390, "height": 844})
    open_guide(page, live_server, env)
    page.evaluate("history.pushState({k: 'sentinel'}, '')")
    page.locator(".gp", has_text="Heute Show").click()
    page.locator("#showDlg").wait_for(state="visible")
    page.click("#showDlgClose")
    page.locator("#showDlg").wait_for(state="hidden")
    page.wait_for_function("history.state && history.state.k === 'sentinel'")
    page.wait_for_timeout(300)
    assert page.evaluate("history.state && history.state.k") == "sentinel"


def test_dialog_close_does_not_orphan_history_entry_after_resize(live_server, page, env):
    # The close listener must key off history.state alone (did THIS dialog push the current
    # entry?), not re-check window.mq.matches -- otherwise resizing to desktop width while the
    # dialog is open would leave its pushed entry stuck as "current", costing the user one
    # Back press later even though nothing visible is still open.
    page.set_viewport_size({"width": 390, "height": 844})
    open_guide(page, live_server, env)
    page.evaluate("history.pushState({k: 'sentinel'}, '')")
    page.locator(".gp", has_text="Heute Show").click()
    page.locator("#showDlg").wait_for(state="visible")
    page.set_viewport_size({"width": 1920, "height": 1080})   # resize to desktop while still open
    page.click("#showDlgClose")
    page.locator("#showDlg").wait_for(state="hidden")
    page.wait_for_function("history.state && history.state.k === 'sentinel'", timeout=6000)
    assert page.evaluate("history.state && history.state.k") == "sentinel"


def test_record_button_prefills_dvr_tab_and_switches(live_server, page, env):
    page.set_viewport_size({"width": 1920, "height": 1080})
    open_guide(page, live_server, env)
    page.locator(".gp", has_text="Heute Show").click()
    page.click("#showDlgRecord")
    page.wait_for_function("document.querySelector('#tabDvr').classList.contains('on')")
    assert page.locator("#dvrChannel").input_value() == ZDF
    assert page.locator("#dvrTitle").input_value() == "Heute Show"
    assert page.locator("#dvrStart").input_value() != ""
    assert page.locator("#dvrStop").input_value() != ""


def test_creating_and_cancelling_a_recording_via_the_form(live_server, page, env):
    page.set_viewport_size({"width": 1920, "height": 1080})
    page.goto(live_server.url)
    wait_app_ready(page)
    if page.locator("#menuBtn").is_visible():
        page.click("#menuBtn")
    page.click("#tabDvr")
    page.click("button[data-dvrview='plan']")         # the form lives in the "plan" view of the recordings hub
    page.select_option("#dvrChannel", ZDF)
    page.fill("#dvrTitle", "Testaufnahme")
    page.fill("#dvrStart", "2096-01-01T10:00")
    page.fill("#dvrStop", "2096-01-01T11:00")
    page.click("#dvrForm button[type=submit]")
    row = page.locator("#dvrPlanList .dvrrow", has_text="Testaufnahme")     # (the hidden lists hold it too)
    row.wait_for()

    row.locator("[data-do=del]").click()
    page.locator("#dvrPlanList .dvrrow", has_text="Testaufnahme").wait_for(state="detached")


def test_dvr_settings_card_loads_and_saves(live_server, page, env):
    page.set_viewport_size({"width": 1920, "height": 1080})
    page.goto(live_server.url)
    wait_app_ready(page)
    if page.locator("#menuBtn").is_visible():
        page.click("#menuBtn")
    page.click("#tabSettings")
    page.click("button[data-sub='dvr']")
    page.fill("#dvrSetPadStart", "12")
    page.click("#dvrSettingsSave")
    page.wait_for_function("document.querySelector('#dvrSetPadStart').value === '12'")
    page.reload()
    wait_app_ready(page)
    if page.locator("#menuBtn").is_visible():
        page.click("#menuBtn")
    page.click("#tabSettings")
    page.click("button[data-sub='dvr']")
    page.wait_for_function("document.querySelector('#dvrSetPadStart').value === '12'")
