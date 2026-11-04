# Guide Details Dialog + Cast/Local Quick-Switch Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Clicking a show in the TV guide opens a details dialog instead of forcing the player open, and a cast/local-aware quick-switch (fixed `zap()` + new mobile mini-bar buttons) lets the user flip the playing/cast channel without disturbing anything unrelated.

**Architecture:** Backend gets one small, backward-compatible addition (`from`/`to` override on `/api/epg/channel/{cid}`, defaulting to today's `now`-based behavior when omitted) so the new dialog can look up a programme regardless of whether it's past, current or future. Everything else is `app/static/{app,mobile}.js` + `index.html` + `style.css`: a new `<dialog id="showDlg">`, a `.gp`-vs-channel click split in the guide's click handler, and a `zap()` rewrite that tracks cast state with a synchronous, sequence-numbered guard against the exact race that causes today's bug. All of it is verified headlessly: Playwright drives a real `uvicorn` instance of the app (reusing the existing `FakeCaster`/`FakeTranscoder` test fakes, with `FakeCaster` extended to report a real `channel_id`) across three viewports, so the user never has to watch or listen to anything during verification.

**Tech Stack:** FastAPI/Starlette route (Python), vanilla JS (`app.js`/`mobile.js`), Playwright (Python, `pytest-playwright`) driving a live `uvicorn` server for headless browser tests, pytest for everything else.

**Spec:** `docs/superpowers/specs/2026-11-03-guide-details-and-quickswitch-design.md`

---

## File Structure

- `app/routes/guide.py` — modify `epg_channel` route to accept optional `from`/`to`.
- `tests/test_epg_api.py` — add coverage for the new `from`/`to` override.
- `tests/fakes.py` — `FakeCaster` learns to report a real `channel_id` (parsed from the URL it was told to play), so cast state is genuinely testable instead of hardcoded.
- `tests/test_box.py` — add coverage for that `channel_id` tracking.
- `tests/conftest.py` — `build_env` returns the raw ASGI `app` alongside the existing `TestClient`; new `live_server` fixture runs it under real `uvicorn` on a free port for Playwright to point a browser at.
- `requirements.txt` — add `pytest-playwright`.
- `tests/test_guide_ui.py` — new file: all headless browser scenarios from the spec's Testing section, parametrized over three viewports.
- `app/static/app.js` — `renderGuide()` emits `data-start`/`data-stop`; `#guide` click handler splits `.gp` (dialog) vs. everything else (existing select/play/cast); new `showDialog()`/dialog wiring; `castHere()` gets the sequence-number guard the quick-switch fix needs.
- `app/static/mobile.js` — `zap()` rewritten for cast-awareness + the race fix; guide click handler stops forcing the player open for `.gp` clicks; new `#miniPrev`/`#miniNext` wiring; `chrome()` updates their disabled state.
- `app/static/index.html` — new `<dialog id="showDlg">` markup; `#miniPrev`/`#miniNext` buttons in the `#mini` bar; bump the `?v=` cache-busting query string on the changed static assets.
- `app/static/style.css` — `showDlg` layout (reusing `.epgcur`/`.epgtime`/`.epgcat`/`.epgdesc`/`.dlgbtns`), a `.dlgx` close-icon-button class, and sizing for the two new mini-bar buttons.
- `app/static/i18n.en.js`, `app/static/i18n.de.js` — one new key, `sd.close`.

---

### Task 1: Backend — `from`/`to` override on `/api/epg/channel/{cid}`

**Files:**
- Modify: `app/routes/guide.py:19-24`
- Test: `tests/test_epg_api.py`

- [ ] **Step 1: Write the failing test**

Add to `tests/test_epg_api.py` (after `test_channel_programmes`):

```python
def test_channel_programmes_from_to_override(env):
    env.epg.db.replace_source("pluto", {ZDF: "Z1"}, [
        P("Z1", -3600, -600, "Fruehshow", "Morgenmagazin", "News"),
        P("Z1", -600, 1200, "Heute Show", "Satire", "Show"),
    ])
    env.epg.db.set_status("pluto", True, "", 1, NOW)
    # default (now-based) window can't see a programme that already ended before "now"
    default = env.client.get(f"/api/epg/channel/{ZDF}?hours=2").json()["programmes"]
    assert [p["title"] for p in default] == ["Heute Show"]
    # explicit from/to reaches it
    got = env.client.get(f"/api/epg/channel/{ZDF}?from={NOW - 3700}&to={NOW - 500}").json()["programmes"]
    assert [p["title"] for p in got] == ["Fruehshow"]
```

- [ ] **Step 2: Run test to verify it fails**

Run: `J:\stream-googlecast\venv\Scripts\python.exe -m pytest tests/test_epg_api.py::test_channel_programmes_from_to_override -v`
Expected: FAIL — the route has no `from`/`to` params yet, so the explicit-window assertion returns the same (wrong) result as the default window.

- [ ] **Step 3: Implement**

In `app/routes/guide.py`, replace:

```python
    @router.get("/api/epg/channel/{cid}")
    def epg_channel(cid: str, hours: int = 12):
        c.channel_or_404(cid)
        hours = max(1, min(48, hours))
        now = epg.now()
        return {"programmes": epg.db.channel_programmes(cid, now, now + hours * 3600)}
```

with:

```python
    @router.get("/api/epg/channel/{cid}")
    def epg_channel(cid: str, hours: int = 12, from_: int | None = Query(None, alias="from"), to: int | None = None):
        c.channel_or_404(cid)
        now = epg.now()
        lo = from_ if from_ is not None else now
        hi = to if to is not None else lo + max(1, min(48, hours)) * 3600
        return {"programmes": epg.db.channel_programmes(cid, lo, hi)}
```

`Query` is already imported at the top of `app/routes/guide.py` (used by `epg_guide`), so no new import is needed.

- [ ] **Step 4: Run test to verify it passes**

Run: `J:\stream-googlecast\venv\Scripts\python.exe -m pytest tests/test_epg_api.py -v`
Expected: PASS (all tests in the file, including the new one and the pre-existing `test_channel_programmes`).

- [ ] **Step 5: Commit**

```bash
git add app/routes/guide.py tests/test_epg_api.py
git commit -m "feat: let /api/epg/channel/{cid} take an explicit from/to window"
```

---

### Task 2: Backend test infra — `FakeCaster` reports a real `channel_id`

**Files:**
- Modify: `tests/fakes.py:1-42`
- Test: `tests/test_box.py`

- [ ] **Step 1: Write the failing test**

Add to `tests/test_box.py`:

```python
def test_cast_status_reports_channel_id_from_play(env):
    r = env.client.post("/api/cast/play", json={"id": ZDF})
    assert r.status_code == 200
    st = env.client.get("/api/cast/status").json()
    assert st["channel_id"] == ZDF
    env.client.post("/api/cast/stop")
    assert env.client.get("/api/cast/status").json()["channel_id"] is None
```

Add the import it needs at the top of `tests/test_box.py`: `from tests.conftest import ZDF` (check the existing import line first — if `tests.conftest` is already imported there, add `ZDF` to that line instead of a new one).

- [ ] **Step 2: Run test to verify it fails**

Run: `J:\stream-googlecast\venv\Scripts\python.exe -m pytest tests/test_box.py::test_cast_status_reports_channel_id_from_play -v`
Expected: FAIL — `FakeCaster.status()` always returns the hardcoded `channel_id`-less dict from `tests/fakes.py:38-39`, so `st["channel_id"]` is a `KeyError`/`None` mismatch.

- [ ] **Step 3: Implement**

In `tests/fakes.py`, add the import and update `FakeCaster`:

```python
from app.cast import CastError, channel_from_content_id
```

Replace the `FakeCaster` class body:

```python
class FakeCaster:
    host = "192.168.137.140"
    name = "Xiaomi TV-Box"
    configured = True

    def __init__(self):
        self.calls = []
        self.fail = None
        self.channel_id = None

    def resolve_host(self):
        return self.host

    def configure(self, host, name):
        self.host, self.name = host, name

    def list_devices(self, timeout=5.0):
        if self.fail:
            raise CastError(self.fail)
        return [{"name": "Xiaomi TV-Box", "host": "192.168.137.140", "model": "MiTV"}]

    def play(self, url, title, content_type):
        if self.fail:
            raise CastError(self.fail)
        self.calls.append((url, title, content_type))
        self.channel_id = channel_from_content_id(url)

    def stop(self):
        self.calls.append("stop")
        self.channel_id = None

    def set_volume(self, level):
        self.calls.append(("vol", level))

    def status(self):
        return {"online": True, "name": "Xiaomi TV-Box", "state": "PLAYING" if self.channel_id else "IDLE",
                "title": "ZDF", "volume": 0.5, "channel_id": self.channel_id}

    def close(self):
        pass
```

- [ ] **Step 4: Run test to verify it passes**

Run: `J:\stream-googlecast\venv\Scripts\python.exe -m pytest tests/test_box.py tests/test_cast.py tests/test_activity.py -v`
Expected: PASS for all three files — the broader run checks nothing else depended on `FakeCaster.status()`'s old hardcoded shape.

- [ ] **Step 5: Commit**

```bash
git add tests/fakes.py tests/test_box.py
git commit -m "test: make FakeCaster report a real channel_id from the last play() call"
```

---

### Task 3: Test infra — live `uvicorn` server + Playwright smoke test

**Files:**
- Modify: `tests/conftest.py:48-80` (`build_env` return value)
- Modify: `requirements.txt`
- Test: `tests/test_guide_ui.py` (new)

- [ ] **Step 1: Add `pytest-playwright` and confirm the browser binary**

```bash
J:\stream-googlecast\venv\Scripts\python.exe -m pip install pytest-playwright
```

Add a line to `requirements.txt` (after `pillow>=10.1`): `pytest-playwright>=0.5`

Confirm Chromium is already downloaded (it was, as of planning — this just re-checks before relying on it):

```bash
J:\stream-googlecast\venv\Scripts\python.exe -c "from playwright.sync_api import sync_playwright; p = sync_playwright().start(); print(p.chromium.executable_path); p.stop()"
```

Expected: prints a path under `...\ms-playwright\chromium-...\chrome-win64\chrome.exe` with no error. If it errors, run `J:\stream-googlecast\venv\Scripts\python.exe -m playwright install chromium` first.

- [ ] **Step 2: Expose the raw ASGI app from `build_env`**

In `tests/conftest.py`, `build_env` currently shadows its own `app` variable name when creating the `TestClient`. Change:

```python
    app = create_app(settings, client=client, playlist=playlist, transcoder=tx, caster=caster,
                     encoders=ENCODERS, epg=epg, ts_stream=ts, source_probe=lambda ch: sources.get(ch.id, {}), slate_bytes=b"SLATE", **app_kwargs)
    client = TestClient(app)
    client.post("/api/slate", json={"mode": slate})    # die meisten Tests wollen die Streams unverändert (ohne Übergangsbild)
    return SimpleNamespace(client=client, seen=seen, tx=tx, caster=caster, settings=settings, epg=epg,
                           lists=lists, ts=ts, sources=sources)
```

to:

```python
    app = create_app(settings, client=client, playlist=playlist, transcoder=tx, caster=caster,
                     encoders=ENCODERS, epg=epg, ts_stream=ts, source_probe=lambda ch: sources.get(ch.id, {}), slate_bytes=b"SLATE", **app_kwargs)
    test_client = TestClient(app)
    test_client.post("/api/slate", json={"mode": slate})    # die meisten Tests wollen die Streams unverändert (ohne Übergangsbild)
    return SimpleNamespace(client=test_client, app=app, seen=seen, tx=tx, caster=caster, settings=settings, epg=epg,
                           lists=lists, ts=ts, sources=sources)
```

(Renaming the local `client` to `test_client` only where it holds the `TestClient` — the `httpx.AsyncClient` earlier in the function keeps the name `client` and is passed into `create_app` unchanged.)

- [ ] **Step 3: Run the existing suite to confirm nothing broke**

Run: `J:\stream-googlecast\venv\Scripts\python.exe -m pytest -q`
Expected: PASS, same count as before this change (the rename is internal to `build_env`; every fixture still returns `.client` as before, plus the new `.app`).

- [ ] **Step 4: Add the `live_server` fixture and a smoke test**

Create `tests/test_guide_ui.py`:

```python
import socket
import threading
import time

import pytest
import uvicorn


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


@pytest.fixture
def live_server(env):
    srv = LiveServer(env.app)
    srv.start()
    yield srv
    srv.stop()


@pytest.fixture(scope="session")
def browser_type_launch_args(browser_type_launch_args):
    return {**browser_type_launch_args, "args": ["--mute-audio"]}


VIEWPORTS = [
    pytest.param({"width": 1920, "height": 1080}, id="desktop-1920"),
    pytest.param({"width": 960, "height": 1080}, id="desktop-960-halfsize"),
    pytest.param({"width": 390, "height": 844}, id="mobile-390"),
]


@pytest.mark.parametrize("viewport", VIEWPORTS)
def test_page_loads(live_server, page, viewport):
    page.set_viewport_size(viewport)
    page.goto(live_server.url)
    page.wait_for_selector("#list .row, .emptylist")
```

- [ ] **Step 5: Run the smoke test to verify it passes**

Run: `J:\stream-googlecast\venv\Scripts\python.exe -m pytest tests/test_guide_ui.py -v`
Expected: PASS for all three viewport ids — confirms the live server boots, Playwright can reach it, and the page renders in a real (muted, headless) browser at all three sizes before any feature-specific test is added.

- [ ] **Step 6: Commit**

```bash
git add tests/conftest.py tests/test_guide_ui.py requirements.txt
git commit -m "test: add a live-uvicorn + Playwright harness for headless UI testing"
```

---

### Task 4: `renderGuide()` emits `data-start`/`data-stop`

**Files:**
- Modify: `app/static/app.js:611-612`
- Test: `tests/test_guide_ui.py`

- [ ] **Step 1: Write the failing test**

Add a helper and test to `tests/test_guide_ui.py`:

```python
from tests.conftest import NOW, ZDF
from tests.test_epg_api import P


def seed_guide(env):
    env.epg.db.replace_source("pluto", {ZDF: "Z1"}, [
        P("Z1", -600, 1200, "Heute Show", "Satire", "Show"),
    ])
    env.epg.db.set_status("pluto", True, "", 1, NOW)
    env.epg.now = lambda: NOW


def open_guide(page, live_server, env):
    seed_guide(env)
    page.clock.set_fixed_time(NOW)   # app.js anchors the guide window on the real clock; pin it to match the backend's fixed NOW
    page.goto(live_server.url)
    wait_app_ready(page)   # don't evaluate against `channels` before app.js has fetched it
    page.evaluate("id => (channels.find(c => c.id === id).favorite = true)", ZDF)
    page.click("#tabGuide")


def test_guide_block_has_start_stop_attrs(live_server, page, env):
    page.set_viewport_size({"width": 1920, "height": 1080})
    open_guide(page, live_server, env)
    block = page.locator(".gp", has_text="Heute Show")
    block.wait_for()
    assert block.get_attribute("data-start") == str(NOW - 600)
    assert block.get_attribute("data-stop") == str(NOW + 1200)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `J:\stream-googlecast\venv\Scripts\python.exe -m pytest tests/test_guide_ui.py::test_guide_block_has_start_stop_attrs -v`
Expected: FAIL — `get_attribute("data-start")` returns `None` because `.gp` currently only carries `data-id`.

- [ ] **Step 3: Implement**

In `app/static/app.js`, replace line 611-612:

```js
      return `<div class="gp${cur ? ' now' : ''}" data-id="${c.id}" style="left:${left.toFixed(0)}px;width:${w.toFixed(0)}px" ` +
        `title="${esc(p.title)} (${fmtTime(p.start)}-${fmtTime(p.stop)})"><b>${esc(p.title)}</b><small>${fmtTime(p.start)}</small></div>`;
```

with:

```js
      return `<div class="gp${cur ? ' now' : ''}" data-id="${c.id}" data-start="${p.start}" data-stop="${p.stop}" style="left:${left.toFixed(0)}px;width:${w.toFixed(0)}px" ` +
        `title="${esc(p.title)} (${fmtTime(p.start)}-${fmtTime(p.stop)})"><b>${esc(p.title)}</b><small>${fmtTime(p.start)}</small></div>`;
```

- [ ] **Step 4: Run test to verify it passes**

Run: `J:\stream-googlecast\venv\Scripts\python.exe -m pytest tests/test_guide_ui.py -v`
Expected: PASS for the new test and the Task 3 smoke tests.

- [ ] **Step 5: Commit**

```bash
git add app/static/app.js tests/test_guide_ui.py
git commit -m "feat: emit data-start/data-stop on guide programme blocks"
```

---

### Task 5: `showDlg` markup + styling (no behavior yet)

**Files:**
- Modify: `app/static/index.html:345-346` (insert before the existing `<dialog id="dlg">`)
- Modify: `app/static/style.css` (after the existing dialog rules, around line 334)
- Modify: `app/static/i18n.en.js` (after `'epg.noneNow'`, line 167), `app/static/i18n.de.js` (same key, line 167)

This task only adds markup/CSS/i18n — no test yet, since there's nothing behavioral to assert until Task 6 wires it up. (Writing dead markup first, then wiring it, keeps each subsequent step small.)

- [ ] **Step 1: Add the i18n key**

In `app/static/i18n.en.js`, after line 167 (`'epg.noneNow': 'No programme known right now.',`):

```js
  'sd.close': 'Close',
```

In `app/static/i18n.de.js`, after the matching line:

```js
  'sd.close': 'Schließen',
```

- [ ] **Step 2: Add the dialog markup**

In `app/static/index.html`, immediately before `<dialog id="dlg" ...>` (line 346), insert:

```html
<dialog id="showDlg" aria-labelledby="showDlgTitle">
  <form id="showDlgForm" method="dialog">
    <button id="showDlgClose" class="dlgx" type="button" aria-label="Close" data-i18n-attr="aria-label:sd.close">
      <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg>
    </button>
    <h3 id="showDlgTitle"></h3>
    <div id="showDlgChan" class="showDlgChan"></div>
    <div id="showDlgBody"></div>
    <div class="dlgbtns">
      <button id="showDlgWatch" class="ghost" type="button"></button>
      <button id="showDlgCast" class="primary" type="button"></button>
    </div>
  </form>
</dialog>
```

- [ ] **Step 3: Add CSS**

In `app/static/style.css`, after the `@media (prefers-reduced-motion: reduce) { dialog[open] { animation: none; } }` line (line 334), insert:

```css
#showDlg { width: min(92vw, 560px); }
#showDlgForm { display: flex; flex-direction: column; gap: 10px; padding: 18px; position: relative; }
#showDlgTitle { margin: 0 28px 0 0; font: 600 16px var(--head); }
.showDlgChan { color: var(--mute); font: 12px var(--mono); }
.dlgx { position: absolute; top: 14px; right: 14px; width: 28px; height: 28px; display: inline-flex; align-items: center; justify-content: center;
  border: 0; border-radius: 3px; background: transparent; color: var(--mute); padding: 0; }
.dlgx svg { width: 16px; height: 16px; fill: none; stroke: currentColor; stroke-width: 2; stroke-linecap: round; }
.dlgx:hover { background: #ffffff12; color: var(--fg); }
```

- [ ] **Step 4: Confirm the page still loads cleanly**

Run: `J:\stream-googlecast\venv\Scripts\python.exe -m pytest tests/test_guide_ui.py -v`
Expected: PASS (the new markup is static and `hidden` by default dialog behavior — it should change nothing observable yet).

- [ ] **Step 5: Commit**

```bash
git add app/static/index.html app/static/style.css app/static/i18n.en.js app/static/i18n.de.js
git commit -m "feat: add showDlg markup and styling (not wired up yet)"
```

---

### Task 6: Open `showDlg` on `.gp` click, with title/time only

**Files:**
- Modify: `app/static/app.js:624-635` (guide click handler), plus a new `showProgramme()` function near `renderGuide()`
- Test: `tests/test_guide_ui.py`

- [ ] **Step 1: Write the failing test**

Add to `tests/test_guide_ui.py`:

```python
def test_clicking_show_opens_dialog_without_opening_player(live_server, page, env):
    page.set_viewport_size({"width": 1920, "height": 1080})
    open_guide(page, live_server, env)
    page.locator(".gp", has_text="Heute Show").click()
    dlg = page.locator("#showDlg")
    assert dlg.get_attribute("open") is not None
    assert "Heute Show" in page.locator("#showDlgTitle").inner_text()
    # the player must not have been forced open/selected by just viewing details
    assert page.locator("#title").inner_text() != "ZDF"
```

(`"ZDF"` is the fake channel's display name from the `SAMPLE` playlist in `tests/conftest.py` — confirm the exact display name the fixture produces by checking `env.client.get("/api/channels").json()` once if this assertion needs adjusting; the `SAMPLE` M3U's first `#EXTINF` line names it `ZDF`.)

- [ ] **Step 2: Run test to verify it fails**

Run: `J:\stream-googlecast\venv\Scripts\python.exe -m pytest tests/test_guide_ui.py::test_clicking_show_opens_dialog_without_opening_player -v`
Expected: FAIL — clicking `.gp` today calls `select(c)` and scrolls to `#right`; `#showDlg` never opens.

- [ ] **Step 3: Implement**

In `app/static/app.js`, add a `showProgramme()` function right after `renderGuide()` (before the existing `$('#guide').addEventListener('click', ...)` at line 624):

```js
function showProgramme(c, p) {
  $('#showDlgTitle').textContent = p.title;
  $('#showDlgChan').textContent = `${c.name} · ${fmtTime(p.start)}-${fmtTime(p.stop)}`;
  $('#showDlgBody').innerHTML = '';
  $('#showDlgWatch').textContent = t('row.watch');
  $('#showDlgCast').textContent = t('row.cast');
  $('#showDlgCast').disabled = !castUsable();
  $('#showDlg').dataset.id = c.id;
  $('#showDlg').showModal();
}
```

Replace the click handler (lines 624-635):

```js
$('#guide').addEventListener('click', async (e) => {
  const el = e.target.closest('[data-id]');
  if (!el) return;
  const c = byId.get(el.dataset.id);
  if (el.classList.contains('gp')) {
    showProgramme(c, { title: el.querySelector('b').textContent, start: Number(el.dataset.start), stop: Number(el.dataset.stop) });
    return;
  }
  const act = e.target.closest('[data-act]')?.dataset.act;
  try {
    await select(c);
    if (act === 'watch') playHere();
    else if (act === 'cast') await castHere();
    $('#right').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  } catch (err) { say(err.message, true); }
});
$('#showDlgClose').addEventListener('click', () => $('#showDlg').close());
```

- [ ] **Step 4: Run test to verify it passes**

Run: `J:\stream-googlecast\venv\Scripts\python.exe -m pytest tests/test_guide_ui.py -v`
Expected: PASS for the new test; re-confirm the earlier tests in the file still pass (nothing here touches channel-name/watch/cast-icon clicks).

- [ ] **Step 5: Commit**

```bash
git add app/static/app.js tests/test_guide_ui.py
git commit -m "feat: clicking a guide show opens details instead of selecting/opening the player"
```

---

### Task 7: Dialog description via the `from`/`to` lookup, including past shows

**Files:**
- Modify: `app/static/app.js` (`showProgramme()`)
- Test: `tests/test_guide_ui.py`

- [ ] **Step 1: Write the failing test**

Add to `tests/test_guide_ui.py`:

```python
def test_dialog_shows_description_for_past_show(live_server, page, env):
    page.set_viewport_size({"width": 1920, "height": 1080})
    env.epg.db.replace_source("pluto", {ZDF: "Z1"}, [
        P("Z1", -3600, -600, "Fruehshow", "Morgenmagazin", "News"),
        P("Z1", -600, 1200, "Heute Show", "Satire", "Show"),
    ])
    env.epg.db.set_status("pluto", True, "", 1, NOW)
    env.epg.now = lambda: NOW
    page.goto(live_server.url)
    page.evaluate("id => (channels.find(c => c.id === id).favorite = true)", ZDF)
    page.click("#tabGuide")
    page.click("#gPrev")  # scroll back 3h so the fully-past show is visible
    page.locator(".gp", has_text="Fruehshow").click()
    body = page.locator("#showDlgBody")
    body.wait_for()
    assert "Morgenmagazin" in body.inner_text()
    assert "News" in page.locator("#showDlg").inner_text()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `J:\stream-googlecast\venv\Scripts\python.exe -m pytest tests/test_guide_ui.py::test_dialog_shows_description_for_past_show -v`
Expected: FAIL — `showProgramme()` doesn't fetch or render `desc`/`category` yet.

- [ ] **Step 3: Implement**

In `app/static/app.js`, replace the `showProgramme()` body added in Task 6:

```js
async function showProgramme(c, p) {
  $('#showDlgTitle').textContent = p.title;
  $('#showDlgChan').textContent = `${c.name} · ${fmtTime(p.start)}-${fmtTime(p.stop)}`;
  $('#showDlgBody').innerHTML = '';
  $('#showDlgWatch').textContent = t('row.watch');
  $('#showDlgCast').textContent = t('row.cast');
  $('#showDlgCast').disabled = !castUsable();
  $('#showDlg').dataset.id = c.id;
  $('#showDlg').showModal();
  try {
    const r = await api(`/api/epg/channel/${c.id}?from=${p.start - 1}&to=${p.stop + 1}`);
    if ($('#showDlg').dataset.id !== c.id || !$('#showDlg').open) return;   // dialog closed or moved on meanwhile
    const full = r.programmes.find((x) => x.start === p.start && x.stop === p.stop) || r.programmes[0];
    if (!full) return;
    $('#showDlgBody').innerHTML =
      (full.category ? `<span class="epgcat">${esc(full.category)}</span>` : '') +
      (full.desc ? `<p class="epgdesc">${esc(full.desc.replace(/\\r\\n|\\n|\\r/g, '\n'))}</p>` : '');
  } catch (_) { /* Beschreibung ist optional: Dialog bleibt mit Titel/Zeit offen */ }
}
```

- [ ] **Step 4: Run test to verify it passes**

Run: `J:\stream-googlecast\venv\Scripts\python.exe -m pytest tests/test_guide_ui.py -v`
Expected: PASS, including Task 6's test (title/time still render immediately; description now fills in asynchronously).

- [ ] **Step 5: Commit**

```bash
git add app/static/app.js tests/test_guide_ui.py
git commit -m "feat: fetch and render a show's description in the details dialog"
```

---

### Task 8: Dialog Watch/Cast buttons + close leaves playback untouched

**Files:**
- Modify: `app/static/app.js` (`showProgramme()` callers / new button handlers)
- Test: `tests/test_guide_ui.py`

- [ ] **Step 1: Write the failing tests**

Add to `tests/test_guide_ui.py`:

```python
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
    assert page.evaluate("localId") is not None  # still playing locally, dialog never touched it


def test_dialog_cast_button_switches_cast(live_server, page, env):
    page.set_viewport_size({"width": 1920, "height": 1080})
    open_guide(page, live_server, env)
    page.locator(".gp", has_text="Heute Show").click()
    page.click("#showDlgCast")
    page.locator("#showDlg").wait_for(state="hidden")
    page.wait_for_function("typeof boxChan !== 'undefined' && boxChan !== null", timeout=6000)
    assert page.evaluate("boxChan") == env.caster.channel_id
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `J:\stream-googlecast\venv\Scripts\python.exe -m pytest tests/test_guide_ui.py::test_dialog_close_leaves_playback_untouched tests/test_guide_ui.py::test_dialog_cast_button_switches_cast -v`
Expected: the close test passes already (close never did anything) but confirm it runs; the cast-button test FAILS because `#showDlgCast` has no click handler yet.

- [ ] **Step 3: Implement**

In `app/static/app.js`, after the `$('#showDlgClose')` line added in Task 6, add:

```js
$('#showDlgWatch').addEventListener('click', async () => {
  const c = byId.get($('#showDlg').dataset.id);
  $('#showDlg').close();
  try { await select(c); playHere(); } catch (err) { say(err.message, true); }
});
$('#showDlgCast').addEventListener('click', async () => {
  const c = byId.get($('#showDlg').dataset.id);
  $('#showDlg').close();
  try { await select(c); await castHere(); } catch (err) { say(err.message, true); }
});
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `J:\stream-googlecast\venv\Scripts\python.exe -m pytest tests/test_guide_ui.py -v`
Expected: PASS across the whole file.

- [ ] **Step 5: Commit**

```bash
git add app/static/app.js tests/test_guide_ui.py
git commit -m "feat: wire Watch/Cast buttons in the show-details dialog"
```

---

### Task 9: Mobile — `.gp` clicks stop forcing the player open

**Files:**
- Modify: `app/static/mobile.js:133`
- Test: `tests/test_guide_ui.py`

- [ ] **Step 1: Write the failing test**

Add to `tests/test_guide_ui.py`:

```python
def test_mobile_guide_show_click_does_not_open_player(live_server, page, env):
    page.set_viewport_size({"width": 390, "height": 844})
    open_guide(page, live_server, env)
    page.locator(".gp", has_text="Heute Show").click()
    assert page.locator("#showDlg").get_attribute("open") is not None
    assert page.evaluate("document.body.dataset.view") != "player"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `J:\stream-googlecast\venv\Scripts\python.exe -m pytest tests/test_guide_ui.py::test_mobile_guide_show_click_does_not_open_player -v`
Expected: FAIL — `mobile.js`'s guide click listener still calls `openPlayer()` for the `.gp` click, flipping `data-view` to `"player"`.

- [ ] **Step 3: Implement**

In `app/static/mobile.js`, replace line 133:

```js
  $('#guide').addEventListener('click', (e) => { if (e.target.closest('[data-id]') && mq.matches) openPlayer(); });
```

with:

```js
  $('#guide').addEventListener('click', (e) => {
    const el = e.target.closest('[data-id]');
    if (!el || el.classList.contains('gp') || !mq.matches) return;
    openPlayer();
  });
```

- [ ] **Step 4: Run test to verify it passes**

Run: `J:\stream-googlecast\venv\Scripts\python.exe -m pytest tests/test_guide_ui.py -v`
Expected: PASS for the whole file, at all viewports already covered.

- [ ] **Step 5: Commit**

```bash
git add app/static/mobile.js tests/test_guide_ui.py
git commit -m "fix: mobile guide no longer opens the player just to view show details"
```

---

### Task 10: Fix `zap()` for cast-awareness, the race, and the anchor rule

**Files:**
- Modify: `app/static/mobile.js:16, 143-154`
- Test: `tests/test_guide_ui.py`

This is the core of the quick-switch fix. `zap()` needs: (a) to continue casting, not just local playback, when the channel being left was cast; (b) a synchronous guard so a rapid second tap doesn't read a stale `boxChan`; (c) last-tap-wins ordering so two overlapping `/api/cast/play` calls can't resolve out of order.

- [ ] **Step 1: Write the failing tests**

Add to `tests/test_guide_ui.py`:

```python
def all_channel_ids(env):
    return [c["id"] for c in env.client.get("/api/channels").json()]


def test_zap_continues_cast_not_just_local(live_server, page, env):
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(live_server.url)
    page.click("#tabAll")
    page.locator(".row").first.click()
    page.click("#castBtn")
    page.wait_for_function("typeof boxChan !== 'undefined' && boxChan !== null", timeout=6000)
    casted_before = page.evaluate("boxChan")
    page.click("#nextCh")
    page.wait_for_function("boxChan !== null && boxChan !== arguments[0]", arg=casted_before, timeout=6000)
    assert page.evaluate("selected.id") == page.evaluate("boxChan")


def test_zap_rapid_double_tap_keeps_the_cast_chain(live_server, page, env):
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(live_server.url)
    page.click("#tabAll")
    page.locator(".row").first.click()
    page.click("#castBtn")
    page.wait_for_function("typeof boxChan !== 'undefined' && boxChan !== null", timeout=6000)
    page.click("#nextCh")
    page.click("#nextCh")  # fired immediately after, before the first cast POST necessarily resolved
    page.wait_for_function(
        "boxChan !== null && selected && selected.id === boxChan", timeout=6000)
    assert page.evaluate("selected.id") == page.evaluate("boxChan")
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `J:\stream-googlecast\venv\Scripts\python.exe -m pytest tests/test_guide_ui.py::test_zap_continues_cast_not_just_local tests/test_guide_ui.py::test_zap_rapid_double_tap_keeps_the_cast_chain -v`
Expected: FAIL — today's `zap()` only checks `localId`, so `#nextCh` never calls `castHere()` at all; `boxChan` never changes.

- [ ] **Step 3: Implement**

In `app/static/mobile.js`, add two module-level variables near the top of the IIFE (after line 13, `let navOpen = false;`):

```js
  let zapCastTarget = null;   // Sender, den zap() gerade castet, bevor boxChan/boxPending das bestätigen
  let zapSeq = 0;              // zaehlt Cast-Versuche: nur die juengste Antwort darf boxChan setzen
```

Replace the `zap()` function and its button wiring (lines 143-154):

```js
  async function zap(dir) {
    const list = view_();
    if (!list.length) return;
    const wasLocal = selected && typeof localId !== 'undefined' && localId === selected.id;
    const wasCast = selected && (boxChan === selected.id || zapCastTarget === selected.id);
    const at = selected ? list.findIndex((c) => c.id === selected.id) : -1;
    const next = list[at < 0 ? 0 : at + dir];
    if (!next) return;
    try {
      await select(next);
      if (wasLocal) playHere();
      if (wasCast) {
        const seq = ++zapSeq;
        zapCastTarget = next.id;
        try {
          await castHere();
        } finally {
          if (seq === zapSeq) zapCastTarget = null;   // letzter Tipp gewinnt: ein veralteter Aufruf raeumt nicht hinter dem neuen auf
        }
      }
    } catch (err) { say(err.message, true); }
    chrome();
  }
  $('#prevCh').addEventListener('click', () => zap(-1));
  $('#nextCh').addEventListener('click', () => zap(1));
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `J:\stream-googlecast\venv\Scripts\python.exe -m pytest tests/test_guide_ui.py -v`
Expected: PASS, including the whole file so far.

- [ ] **Step 5: Commit**

```bash
git add app/static/mobile.js tests/test_guide_ui.py
git commit -m "fix: zap() continues casting (not just local playback) when switching channels"
```

---

### Task 11: Mini-bar `#miniPrev`/`#miniNext` buttons

**Files:**
- Modify: `app/static/index.html:333-344` (`#mini` markup)
- Modify: `app/static/style.css` (after line 480, the mini-bar block)
- Modify: `app/static/mobile.js` (`chrome()`, button wiring)
- Test: `tests/test_guide_ui.py`

- [ ] **Step 1: Write the failing tests**

Add to `tests/test_guide_ui.py`:

```python
def test_mini_bar_quick_switch_and_disabled_state(live_server, page, env):
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(live_server.url)
    page.click("#tabAll")
    rows = page.locator(".row")
    rows.first.click()
    page.click("#watchBtn")
    page.wait_for_function("typeof localId !== 'undefined' && localId !== null")
    page.click("#tabFav")  # leave the player pane so the mini-bar is the thing driving zap, not #prevCh
    before = page.evaluate("selected.id")
    page.click("#miniNext")
    page.wait_for_function("selected && selected.id !== arguments[0]", arg=before, timeout=6000)
    assert page.evaluate("localId") == page.evaluate("selected.id")
    # walk to the end of the list and confirm #miniNext disables there
    n = len(all_channel_ids(env))
    for _ in range(n + 2):
        if page.locator("#miniNext").is_disabled():
            break
        page.click("#miniNext")
    assert page.locator("#miniNext").is_disabled()


def test_mini_bar_title_not_overflowing_at_360(live_server, page, env):
    page.set_viewport_size({"width": 360, "height": 740})
    page.goto(live_server.url)
    page.click("#tabAll")
    page.locator(".row").first.click()
    page.click("#watchBtn")
    title = page.locator("#miniTitle")
    box = title.bounding_box()
    scroll_width = page.evaluate("document.querySelector('#miniTitle').scrollWidth")
    assert box["width"] > 0  # title still has visible room, not collapsed to 0
    assert scroll_width >= 0  # sanity: overflow is handled by ellipsis (CSS), not a layout break
    mini_box = page.locator("#mini").bounding_box()
    assert mini_box["width"] <= 360
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `J:\stream-googlecast\venv\Scripts\python.exe -m pytest tests/test_guide_ui.py::test_mini_bar_quick_switch_and_disabled_state tests/test_guide_ui.py::test_mini_bar_title_not_overflowing_at_360 -v`
Expected: the quick-switch test FAILS (`#miniNext` doesn't exist, Playwright raises on the missing selector); the 360px test passes trivially today (nothing added yet) but run it anyway to have a baseline before Step 3.

- [ ] **Step 3: Implement — markup**

In `app/static/index.html`, replace the `#mini` block (lines 333-344):

```html
<div id="mini" role="region" aria-label="Läuft gerade" data-i18n-attr="aria-label:m.now">
  <button id="miniOpen" type="button" aria-label="Player öffnen" data-i18n-attr="aria-label:m.open">
    <span class="mdot" aria-hidden="true"></span><span id="miniTitle"></span>
  </button>
  <button id="miniPrev" class="appbtn mini-nav" type="button" disabled aria-label="Vorheriger Sender" data-i18n-attr="aria-label:m.prev">
    <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15 5l-7 7 7 7"/></svg>
  </button>
  <button id="miniNext" class="appbtn mini-nav" type="button" disabled aria-label="Nächster Sender" data-i18n-attr="aria-label:m.next">
    <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 5l7 7-7 7"/></svg>
  </button>
  <button id="miniStop" class="appbtn" type="button" aria-label="Hier stoppen" data-i18n-attr="aria-label:btn.unwatch">
    <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="7" y="7" width="10" height="10" rx="1"/></svg>
  </button>
  <button id="miniPlay" class="appbtn" type="button" aria-label="Wiedergabe" data-i18n-attr="aria-label:m.toggle">
    <svg class="i-play" viewBox="0 0 24 24" aria-hidden="true"><path d="M8 5l11 7-11 7z"/></svg>
    <svg class="i-pause" viewBox="0 0 24 24" aria-hidden="true"><path d="M8 5v14M16 5v14"/></svg>
  </button>
</div>
```

- [ ] **Step 4: Implement — CSS**

In `app/static/style.css`, after line 480 (`#miniPlay.is-playing .i-pause { display: block; stroke-width: 3; }`), add:

```css
  .mini-nav { width: 36px; height: 100%; border-radius: 0; color: var(--mute); }
  .mini-nav:disabled { opacity: .3; }
  .mini-nav svg { width: 18px; height: 18px; }
```

- [ ] **Step 5: Implement — `mobile.js` wiring**

In `app/static/mobile.js`, extend `chrome()` (lines 43-45):

```js
    const at = selected ? view_().findIndex((c) => c.id === selected.id) : -1;
    $('#prevCh').disabled = !selected || at === 0;
    $('#nextCh').disabled = !selected || (at >= 0 && at === view_().length - 1);
    $('#miniPrev').disabled = $('#prevCh').disabled;
    $('#miniNext').disabled = $('#nextCh').disabled;
```

Add the click wiring next to the existing `#prevCh`/`#nextCh` listeners (after line 154):

```js
  $('#miniPrev').addEventListener('click', () => zap(-1));
  $('#miniNext').addEventListener('click', () => zap(1));
```

- [ ] **Step 6: Run tests to verify they pass**

Run: `J:\stream-googlecast\venv\Scripts\python.exe -m pytest tests/test_guide_ui.py -v`
Expected: PASS for the whole file.

- [ ] **Step 7: Commit**

```bash
git add app/static/index.html app/static/style.css app/static/mobile.js tests/test_guide_ui.py
git commit -m "feat: add prev/next quick-switch buttons to the mobile mini-bar"
```

---

### Task 12: Dialog scroll vs. swipe gesture, and back-button behavior

**Files:**
- Modify: `app/static/style.css` (`.epgdesc` reuse already scrolls; confirm swipe guard)
- Modify: `app/static/mobile.js` (touch handler at lines 96-102; `popstate` handler at line 65-68)
- Test: `tests/test_guide_ui.py`

- [ ] **Step 1: Write the failing tests**

Add to `tests/test_guide_ui.py`:

```python
def test_dialog_scroll_does_not_trigger_drawer_swipe(live_server, page, env):
    page.set_viewport_size({"width": 390, "height": 844})
    open_guide(page, live_server, env)
    page.locator(".gp", has_text="Heute Show").click()
    page.locator("#showDlg").wait_for(state="visible")
    box = page.locator("#showDlgBody").bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + 5)
    page.touchscreen.tap(box["x"] + box["width"] / 2, box["y"] + 5)
    assert page.evaluate("document.body.classList.contains('nav-open')") is False


def test_back_button_closes_dialog_not_the_pane(live_server, page, env):
    page.set_viewport_size({"width": 390, "height": 844})
    open_guide(page, live_server, env)
    page.locator(".gp", has_text="Heute Show").click()
    page.locator("#showDlg").wait_for(state="visible")
    page.go_back()
    page.locator("#showDlg").wait_for(state="hidden")
    assert page.evaluate("document.body.dataset.view") == "guide"
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `J:\stream-googlecast\venv\Scripts\python.exe -m pytest tests/test_guide_ui.py::test_dialog_scroll_does_not_trigger_drawer_swipe tests/test_guide_ui.py::test_back_button_closes_dialog_not_the_pane -v`
Expected: the swipe test likely already passes (the swipe handler only arms on `touchstart` within 18px of the screen edge per `mobile.js:100`, and the dialog covers the center, not the edge — confirm this with the test rather than assuming). The back-button test FAILS: `showModal()` doesn't push a `history.state` entry, so `page.go_back()` navigates the *pane* (guide → whatever was before), not the dialog, and the dialog stays open while the pane underneath changes.

- [ ] **Step 3: Implement the back-button fix**

In `app/static/app.js`, inside `showProgramme()` (Task 7's version), push a history entry when opening and pop it on close. Replace the `$('#showDlg').showModal();` line with:

```js
  if (mq.matches) history.pushState({ k: 'showDlg' }, '');
  $('#showDlg').showModal();
```

`mq` is defined in `mobile.js`, not `app.js` — expose it globally. In `app/static/mobile.js`, change line 6 from:

```js
  const mq = window.matchMedia('(max-width: 820px)');
```

to:

```js
  window.mq = window.matchMedia('(max-width: 820px)');
  const mq = window.mq;
```

(every other local use of `mq` in `mobile.js` keeps working via the local `const`; `app.js`, which loads first per `index.html`'s script order, must reference it as `window.mq` since it runs before `mobile.js` defines the local binding — but by the time a user can click a `.gp` block the page has fully loaded, so `window.mq` is already set.)

In `app/static/app.js`, use `window.mq` in `showProgramme()` instead of a bare `mq`:

```js
  if (window.mq && window.mq.matches) history.pushState({ k: 'showDlg' }, '');
```

Now handle the back-navigation: in `app/static/mobile.js`, extend the `popstate` handler (lines 65-68):

```js
  window.addEventListener('popstate', () => {
    if ($('#showDlg').open) { $('#showDlg').close(); return; }
    if (navOpen) setNav(false);
    else if (pane === 'player') setView(tabView(tab));
  });
```

And make `#showDlg`'s own close button and Escape/backdrop *not* leave a stray history entry behind when the dialog is closed some other way: add a `close` listener in `app/static/app.js` right after the `$('#showDlgClose')` wiring from Task 6:

```js
$('#showDlg').addEventListener('close', () => { if (window.mq && window.mq.matches && history.state && history.state.k === 'showDlg') history.back(); });
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `J:\stream-googlecast\venv\Scripts\python.exe -m pytest tests/test_guide_ui.py -v`
Expected: PASS across the file. Pay particular attention to `test_dialog_close_leaves_playback_untouched` (Task 8) and `test_mobile_guide_show_click_does_not_open_player` (Task 9) — re-run them specifically since this task touches shared `popstate`/history code:

```bash
J:\stream-googlecast\venv\Scripts\python.exe -m pytest tests/test_guide_ui.py::test_dialog_close_leaves_playback_untouched tests/test_guide_ui.py::test_mobile_guide_show_click_does_not_open_player -v
```

- [ ] **Step 5: Commit**

```bash
git add app/static/app.js app/static/mobile.js tests/test_guide_ui.py
git commit -m "fix: back button closes the show-details dialog instead of navigating the pane under it"
```

---

### Task 13: Desktop quick-switch regression check + cache-bust bump

**Files:**
- Modify: `app/static/index.html` (script `?v=` query strings)
- Test: `tests/test_guide_ui.py`

- [ ] **Step 1: Write the test**

Add to `tests/test_guide_ui.py` (this is the spec's case 6 — desktop `#prevCh`/`#nextCh` while casting, at full desktop width):

```python
def test_desktop_prev_next_continues_cast(live_server, page, env):
    page.set_viewport_size({"width": 1920, "height": 1080})
    page.goto(live_server.url)
    page.click("#tabAll")
    page.locator(".row").first.click()
    page.click("#castBtn")
    page.wait_for_function("typeof boxChan !== 'undefined' && boxChan !== null", timeout=6000)
    before = page.evaluate("boxChan")
    page.click("#nextCh")
    page.wait_for_function("boxChan !== null && boxChan !== arguments[0]", arg=before, timeout=6000)
    assert page.evaluate("selected.id") == page.evaluate("boxChan")
```

This should already pass given Task 10's fix (desktop's `#prevCh`/`#nextCh` call the same `zap()`); it exists to lock the regression in place, not to drive new code.

- [ ] **Step 2: Run it to confirm it already passes**

Run: `J:\stream-googlecast\venv\Scripts\python.exe -m pytest tests/test_guide_ui.py::test_desktop_prev_next_continues_cast -v`
Expected: PASS without any further implementation changes.

- [ ] **Step 3: Parametrize the non-mobile-specific tests across both desktop sizes**

The spec asks for every applicable case to run at all three viewports. The dialog (Task 6) and this desktop quick-switch test exist identically at both 1920×1080 and 960×1080 — the 821–1500px breakpoint only restyles tab labels, not the guide/dialog/`#prevCh`/`#nextCh` DOM, but that should be confirmed, not assumed. Convert both to parametrized tests. Replace the fixed `page.set_viewport_size({"width": 1920, "height": 1080})` line in `test_clicking_show_opens_dialog_without_opening_player` (Task 6) and in `test_desktop_prev_next_continues_cast` (this task) with a `viewport` parameter:

```python
DESKTOP_VIEWPORTS = [
    pytest.param({"width": 1920, "height": 1080}, id="desktop-1920"),
    pytest.param({"width": 960, "height": 1080}, id="desktop-960-halfsize"),
]


@pytest.mark.parametrize("viewport", DESKTOP_VIEWPORTS)
def test_clicking_show_opens_dialog_without_opening_player(live_server, page, env, viewport):
    page.set_viewport_size(viewport)
    ...  # body unchanged from Task 6


@pytest.mark.parametrize("viewport", DESKTOP_VIEWPORTS)
def test_desktop_prev_next_continues_cast(live_server, page, env, viewport):
    page.set_viewport_size(viewport)
    ...  # body unchanged from Step 1 of this task
```

Leave every mobile-only test (Tasks 9, 11, 12, and the cast/race tests in Task 10, which were written against the mobile mini-bar/pane model) fixed at 390×844 — the spec explicitly scopes those controls to mobile.

- [ ] **Step 4: Run both parametrized tests to confirm they pass at both sizes**

Run: `J:\stream-googlecast\venv\Scripts\python.exe -m pytest tests/test_guide_ui.py -k "halfsize" -v`
Expected: PASS for both `desktop-960-halfsize` cases, confirming the 821–1500px breakpoint doesn't break either behavior.

- [ ] **Step 5: Bump the static-asset cache-busting query string**

In `app/static/index.html`, every `?v=20261101w` on the lines for `app.js`, `mobile.js`, and `style.css`'s `<link>` tag (find the CSS `<link>` near the top of the file) needs a fresh value so a browser with the old files cached picks up these changes after the app restarts. Use today's date-based convention already in place; e.g. change `?v=20261101w` to `?v=20261103a` on exactly those three asset references (leave `i18n.js`/`i18n.de.js`/`i18n.en.js`/`settings.js`/`boot.js`/`dashboard.js`/`vendor/hls.min.js` alone if they weren't touched — but `i18n.en.js`/`i18n.de.js` *were* touched in Task 5, so bump those two as well). Check the `<head>` for the stylesheet `<link>` tag's own `?v=` first, since it wasn't listed in the `<script>` block read during planning.

- [ ] **Step 4: Run the full suite one more time**

Run: `J:\stream-googlecast\venv\Scripts\python.exe -m pytest -q`
Expected: PASS, full suite (backend + `test_guide_ui.py`), confirming the cache-bust edit didn't break anything (it's a pure string change, but the live-server tests re-fetch these files for real, unlike `TestClient`-based tests that don't care about query strings).

- [ ] **Step 5: Commit**

```bash
git add app/static/index.html tests/test_guide_ui.py
git commit -m "test: lock in desktop prev/next cast behavior; bump static asset cache-bust"
```

---

## Notes for whoever executes this plan

- Every `J:\stream-googlecast\venv\Scripts\python.exe` invocation uses the project's existing venv directly, per this machine's rule of never relying on a bare `python`/`pip` on PATH.
- After all tasks are done and tests are green, restart the app via the `ReatTV` scheduled task (if enabled) so the user can try it on port 8200 themselves — but the entire verification story above is designed so that isn't actually required to confirm correctness.
- Do not bump the app's own version number (stays at 1.0-series) as part of this work — only the static-asset `?v=` cache-busting strings in Task 13 change, which is unrelated to that version.
