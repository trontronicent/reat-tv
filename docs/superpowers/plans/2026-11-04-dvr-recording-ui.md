# DVR Recording — UI Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the UI half of DVR recording on top of the already-implemented backend (see
`docs/superpowers/plans/2026-11-04-dvr-recording-backend.md`): a new "Aufnahmen" tab with a planning
form and a status list, a "Aufnehmen" button in the guide's show-details dialog that pre-fills that
form, and a new Settings card for storage path and default padding. Full design in
`docs/superpowers/specs/2026-11-04-dvr-recording-ui-design.md`.

**Architecture:** This project has no JS unit-test framework — UI behavior is verified end-to-end with
Playwright (`tests/test_guide_ui.py`), exactly as the prior guide-details/quick-switch project did (see
`TASK13-HANDOFF.md`). This plan follows the same pattern: markup/CSS/JS land together per task, and the
very last tasks add the Playwright coverage that exercises all of it together. One new tiny backend
endpoint (`GET/POST /api/dvr/settings`) is needed purely to serve the new Settings card — the DVR
engine itself (Plan A) only had these as raw `Store` settings with no HTTP access.

**Tech Stack:** Plain JS (no framework, no build step) in `app/static/{app,settings}.js`, server-rendered
`index.html`, hand-rolled i18n dictionaries, `pytest` + `playwright.sync_api` for UI tests.

---

### Task 1: `GET/POST /api/dvr/settings`

**Files:**
- Modify: `app/schemas.py`
- Modify: `app/routes/dvr.py`
- Test: `tests/test_dvr_api.py`

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_dvr_api.py`:

```python
def test_dvr_settings_get_default_and_post_updates(env):
    r = env.client.get("/api/dvr/settings")
    assert r.status_code == 200
    body = r.json()
    assert body["pad_start_min"] == 0 and body["pad_end_min"] == 0
    assert body["dvr_dir"]   # non-empty default path

    r2 = env.client.post("/api/dvr/settings", json={"pad_start_min": 7, "pad_end_min": 3})
    assert r2.json() == {"dvr_dir": body["dvr_dir"], "pad_start_min": 7, "pad_end_min": 3}
    assert env.client.get("/api/dvr/settings").json()["pad_start_min"] == 7


def test_dvr_settings_post_partial_body_only_changes_given_fields(env):
    env.client.post("/api/dvr/settings", json={"pad_start_min": 5, "pad_end_min": 5})
    env.client.post("/api/dvr/settings", json={"pad_start_min": 9})
    r = env.client.get("/api/dvr/settings").json()
    assert r["pad_start_min"] == 9 and r["pad_end_min"] == 5
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `venv\Scripts\python.exe -m pytest tests/test_dvr_api.py -v -k settings`
Expected: FAIL with 404 (route doesn't exist yet)

- [ ] **Step 3: Add `DvrSettingsBody` schema**

In `app/schemas.py`, add after `RecordingBody`:

```python
class DvrSettingsBody(BaseModel):
    dvr_dir: str | None = None
    pad_start_min: int | None = None
    pad_end_min: int | None = None
```

- [ ] **Step 4: Implement the routes**

In `app/routes/dvr.py`, replace the import line:

```python
from app.schemas import RecordingBody
```

with:

```python
from app.schemas import DvrSettingsBody, RecordingBody
```

Then, right after `create_recording` and before `delete_recording` — i.e. find this exact text:

```python
        store.add_recording(rec)
        return rec

    @router.delete("/api/dvr/recordings/{rec_id}")
```

and insert the two new routes between `return rec` and `@router.delete(...)`:

```python
        store.add_recording(rec)
        return rec

    @router.get("/api/dvr/settings")
    def get_dvr_settings():
        return {"dvr_dir": store.get_setting("dvr_dir") or str(c.dvr.recordings_dir()),
                "pad_start_min": store.get_setting("dvr_pad_start_min", 0),
                "pad_end_min": store.get_setting("dvr_pad_end_min", 0)}

    @router.post("/api/dvr/settings")
    def set_dvr_settings(body: DvrSettingsBody):
        if body.dvr_dir is not None:
            store.set_setting("dvr_dir", body.dvr_dir)
        if body.pad_start_min is not None:
            store.set_setting("dvr_pad_start_min", body.pad_start_min)
        if body.pad_end_min is not None:
            store.set_setting("dvr_pad_end_min", body.pad_end_min)
        return get_dvr_settings()
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `venv\Scripts\python.exe -m pytest tests/test_dvr_api.py -v`
Expected: 8 passed

- [ ] **Step 6: Commit**

```bash
git add app/schemas.py app/routes/dvr.py tests/test_dvr_api.py
git commit -m "dvr: add GET/POST /api/dvr/settings for the UI's settings card"
```

---

### Task 2: Markup — new tab, DVR panel, settings card, guide-dialog button, i18n keys

**Files:**
- Modify: `app/static/index.html`
- Modify: `app/static/i18n.de.js`
- Modify: `app/static/i18n.en.js`
- Test: `tests/test_i18n.py` (no new test code — the existing completeness tests must pass)

- [ ] **Step 1: Add the new top-level tab button**

In `app/static/index.html`, the tab bar currently ends with (exact text, inside
`<div class="tabs" role="tablist">`):

```html
      <button id="tabSettings" class="tab tab-icon" role="tab" aria-selected="false" aria-label="Einstellungen" title="Einstellungen" data-i18n-attr="aria-label:tab.settings;title:tab.settings"><svg class="ti" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h10M18 7h2M4 17h2M10 17h10"/><circle cx="16" cy="7" r="2"/><circle cx="8" cy="17" r="2"/></svg><span class="tglyph" aria-hidden="true">⚙</span><span class="tlabel only-m" data-i18n="tab.settings">Einstellungen</span></button>
    </div>
```

Insert a new tab button between the `tabSettings` button and the closing `</div>`:

```html
      <button id="tabSettings" class="tab tab-icon" role="tab" aria-selected="false" aria-label="Einstellungen" title="Einstellungen" data-i18n-attr="aria-label:tab.settings;title:tab.settings"><svg class="ti" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h10M18 7h2M4 17h2M10 17h10"/><circle cx="16" cy="7" r="2"/><circle cx="8" cy="17" r="2"/></svg><span class="tglyph" aria-hidden="true">⚙</span><span class="tlabel only-m" data-i18n="tab.settings">Einstellungen</span></button>
      <button id="tabDvr" class="tab" role="tab" aria-selected="false"><svg class="ti" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="3.4" fill="currentColor" stroke="none"/></svg><span class="tlabel" data-i18n="tab.dvr">Aufnahmen</span></button>
    </div>
```

- [ ] **Step 2: Add the DVR panel (planning form + list)**

The `#left` panel currently ends with (exact text):

```html
      <div id="setmsg"></div>
    </div>
  </section>

  <section id="right" class="panel">
```

Insert the new `#dvr` div as a sibling of `#list`/`#guide`/`#help`/`#settings`, right after the
`</div>` that closes `#settings` and before `</section>`:

```html
      <div id="setmsg"></div>
    </div>
    <div id="dvr">
      <section class="hcard">
        <h3 data-i18n="dvr.plan.title">Aufnahme planen</h3>
        <form id="dvrForm" class="dvrform">
          <label><span data-i18n="dvr.plan.channel">Sender</span> <select id="dvrChannel" required></select></label>
          <label><span data-i18n="dvr.plan.titleLabel">Titel</span> <input id="dvrTitle" type="text" required></label>
          <label><span data-i18n="dvr.plan.start">Start</span> <input id="dvrStart" type="datetime-local" required></label>
          <label><span data-i18n="dvr.plan.stop">Ende</span> <input id="dvrStop" type="datetime-local" required></label>
          <label><span data-i18n="dvr.plan.padStart">Vorlauf (Min.)</span> <input id="dvrPadStart" type="number" min="0" step="1"></label>
          <label><span data-i18n="dvr.plan.padEnd">Nachlauf (Min.)</span> <input id="dvrPadEnd" type="number" min="0" step="1"></label>
          <button type="submit" class="primary" data-i18n="dvr.plan.submit">Planen</button>
        </form>
      </section>
      <section class="hcard">
        <h3 data-i18n="dvr.list.title">Aufnahmen</h3>
        <div id="dvrList"></div>
      </section>
      <div id="dvrmsg"></div>
    </div>
  </section>

  <section id="right" class="panel">
```

- [ ] **Step 3: Add the Settings sub-tab button and the DVR settings card**

The settings sub-tab row currently reads (exact text):

```html
    <div class="subtabs" role="tablist" data-for="settings"><button type="button" class="subtab" role="tab" data-sub="dash" data-i18n="ss.dash"></button><button type="button" class="subtab" role="tab" data-sub="play" data-i18n="ss.play"></button><button type="button" class="subtab" role="tab" data-sub="src" data-i18n="ss.src"></button><button type="button" class="subtab" role="tab" data-sub="net" data-i18n="ss.net"></button><button type="button" class="subtab" role="tab" data-sub="sys" data-i18n="ss.sys"></button></div>
```

Add a sixth sub-tab button before the closing `</div>`:

```html
    <div class="subtabs" role="tablist" data-for="settings"><button type="button" class="subtab" role="tab" data-sub="dash" data-i18n="ss.dash"></button><button type="button" class="subtab" role="tab" data-sub="play" data-i18n="ss.play"></button><button type="button" class="subtab" role="tab" data-sub="src" data-i18n="ss.src"></button><button type="button" class="subtab" role="tab" data-sub="net" data-i18n="ss.net"></button><button type="button" class="subtab" role="tab" data-sub="sys" data-i18n="ss.sys"></button><button type="button" class="subtab" role="tab" data-sub="dvr" data-i18n="ss.dvr"></button></div>
```

Then, still inside `#settings`, just before the closing `<div id="setmsg"></div>` (exact text to
anchor on):

```html
        <pre id="logText" hidden></pre>
      </section>

      <div id="setmsg"></div>
```

Insert the new card between the `</section>` and `<div id="setmsg">`:

```html
        <pre id="logText" hidden></pre>
      </section>

      <section data-sub="dvr" class="hcard">
        <h3 data-i18n="dvr.settings.title">DVR</h3>
        <label><span data-i18n="dvr.settings.dir">Speicherpfad</span> <input id="dvrDir" type="text"></label>
        <label><span data-i18n="dvr.settings.padStart">Standard-Vorlauf (Min.)</span> <input id="dvrSetPadStart" type="number" min="0" step="1"></label>
        <label><span data-i18n="dvr.settings.padEnd">Standard-Nachlauf (Min.)</span> <input id="dvrSetPadEnd" type="number" min="0" step="1"></label>
        <button id="dvrSettingsSave" class="ghost" data-i18n="dvr.settings.save">Speichern</button>
      </section>

      <div id="setmsg"></div>
```

- [ ] **Step 4: Add the "Aufnehmen" button to the show-details dialog**

The dialog's button row currently reads (exact text):

```html
    <div class="dlgbtns">
      <button id="showDlgWatch" class="ghost" type="button"></button>
      <button id="showDlgCast" class="primary" type="button"></button>
    </div>
```

Add a third button:

```html
    <div class="dlgbtns">
      <button id="showDlgWatch" class="ghost" type="button"></button>
      <button id="showDlgCast" class="primary" type="button"></button>
      <button id="showDlgRecord" class="ghost" type="button"></button>
    </div>
```

- [ ] **Step 5: Add every new i18n key, in both languages**

In `app/static/i18n.de.js`, add (anywhere, grouped together for readability — e.g. right after the
existing `'srv.dvrNotFound'` entry added in the backend plan):

```javascript
  'tab.dvr': 'Aufnahmen',
  'ss.dvr': 'DVR',
  'sd.record': 'Aufnehmen',
  'dvr.plan.title': 'Aufnahme planen',
  'dvr.plan.channel': 'Sender',
  'dvr.plan.titleLabel': 'Titel',
  'dvr.plan.start': 'Start',
  'dvr.plan.stop': 'Ende',
  'dvr.plan.padStart': 'Vorlauf (Min.)',
  'dvr.plan.padEnd': 'Nachlauf (Min.)',
  'dvr.plan.submit': 'Planen',
  'dvr.plan.saved': 'Aufnahme geplant.',
  'dvr.list.title': 'Aufnahmen',
  'dvr.list.empty': 'Keine Aufnahmen.',
  'dvr.group.active': 'Läuft',
  'dvr.group.scheduled': 'Geplant',
  'dvr.group.done': 'Fertig',
  'dvr.group.failed': 'Fehlgeschlagen',
  'dvr.status.scheduled': 'geplant',
  'dvr.status.warming': 'bereitet vor',
  'dvr.status.recording': 'läuft',
  'dvr.status.remuxing': 'wird fertiggestellt',
  'dvr.status.completed': 'fertig',
  'dvr.status.failed': 'fehlgeschlagen',
  'dvr.cancel': 'Abbrechen',
  'dvr.delete': 'Löschen',
  'dvr.play': 'Abspielen',
  'dvr.settings.title': 'DVR',
  'dvr.settings.dir': 'Speicherpfad',
  'dvr.settings.padStart': 'Standard-Vorlauf (Min.)',
  'dvr.settings.padEnd': 'Standard-Nachlauf (Min.)',
  'dvr.settings.save': 'Speichern',
  'dvr.settings.saved': 'Gespeichert.',
```

In `app/static/i18n.en.js`, add the same keys with English values:

```javascript
  'tab.dvr': 'Recordings',
  'ss.dvr': 'DVR',
  'sd.record': 'Record',
  'dvr.plan.title': 'Plan a recording',
  'dvr.plan.channel': 'Channel',
  'dvr.plan.titleLabel': 'Title',
  'dvr.plan.start': 'Start',
  'dvr.plan.stop': 'End',
  'dvr.plan.padStart': 'Lead time (min)',
  'dvr.plan.padEnd': 'Trail time (min)',
  'dvr.plan.submit': 'Schedule',
  'dvr.plan.saved': 'Recording scheduled.',
  'dvr.list.title': 'Recordings',
  'dvr.list.empty': 'No recordings.',
  'dvr.group.active': 'In progress',
  'dvr.group.scheduled': 'Scheduled',
  'dvr.group.done': 'Done',
  'dvr.group.failed': 'Failed',
  'dvr.status.scheduled': 'scheduled',
  'dvr.status.warming': 'preparing',
  'dvr.status.recording': 'recording',
  'dvr.status.remuxing': 'finishing up',
  'dvr.status.completed': 'done',
  'dvr.status.failed': 'failed',
  'dvr.cancel': 'Cancel',
  'dvr.delete': 'Delete',
  'dvr.play': 'Play',
  'dvr.settings.title': 'DVR',
  'dvr.settings.dir': 'Storage path',
  'dvr.settings.padStart': 'Default lead time (min)',
  'dvr.settings.padEnd': 'Default trail time (min)',
  'dvr.settings.save': 'Save',
  'dvr.settings.saved': 'Saved.',
```

Both insertions go before the closing `};` of each file's dictionary object.

- [ ] **Step 6: Run the i18n completeness tests**

Run: `venv\Scripts\python.exe -m pytest tests/test_i18n.py -v`
Expected: `test_both_languages_have_the_same_keys` passes (same key sets); `test_every_key_used_in_page_and_script_exists`
FAILS at this point for any key not yet referenced from JS (only `app.js`/`settings.js`/`boot.js` and
`index.html`'s `data-i18n*` attributes count as "used" — the status/group/button-text keys referenced
only from JS strings like `t('dvr.status.' + r.status)` won't exist until Task 4). This is expected and
resolved once Task 4 lands; don't try to make it pass in isolation here.

- [ ] **Step 7: Commit**

```bash
git add app/static/index.html app/static/i18n.de.js app/static/i18n.en.js
git commit -m "dvr: markup for the Aufnahmen tab, settings card, guide-dialog button, and i18n keys"
```

---

### Task 3: Styling

**Files:**
- Modify: `app/static/style.css`

- [ ] **Step 1: Extend the per-mode visibility rules**

In `app/static/style.css`, find (exact text):

```css
main.guide-mode .filters, main.guide-mode #hint, main.guide-mode #list,
main.help-mode .filters, main.help-mode #hint, main.help-mode #list,
main.settings-mode .filters, main.settings-mode #hint, main.settings-mode #list { display: none; }
main.guide-mode, main.help-mode, main.settings-mode { grid-template-columns: minmax(0, 1fr); grid-auto-rows: min-content; overflow-y: auto; align-content: start; }
```

Replace with:

```css
main.guide-mode .filters, main.guide-mode #hint, main.guide-mode #list,
main.help-mode .filters, main.help-mode #hint, main.help-mode #list,
main.settings-mode .filters, main.settings-mode #hint, main.settings-mode #list,
main.dvr-mode .filters, main.dvr-mode #hint, main.dvr-mode #list { display: none; }
main.guide-mode, main.help-mode, main.settings-mode, main.dvr-mode { grid-template-columns: minmax(0, 1fr); grid-auto-rows: min-content; overflow-y: auto; align-content: start; }
```

- [ ] **Step 2: Extend the width/right-panel rules**

Find (exact text):

```css
#help, #settings { width: 100%; max-width: 980px; }
#help { display: none; flex-direction: column; gap: 12px; min-height: 0; }
main.help-mode #help { display: flex; }
main.help-mode #right, main.settings-mode #right { display: none; }
```

Replace with:

```css
#help, #settings, #dvr { width: 100%; max-width: 980px; }
#help { display: none; flex-direction: column; gap: 12px; min-height: 0; }
main.help-mode #help { display: flex; }
main.help-mode #right, main.settings-mode #right, main.dvr-mode #right { display: none; }
```

- [ ] **Step 3: Add the `#dvr` panel rules and form/list styling**

Find (exact text):

```css
#settings { display: none; flex-direction: column; gap: 12px; min-height: 0; }
main.settings-mode #settings { display: flex; }
```

Replace with:

```css
#settings { display: none; flex-direction: column; gap: 12px; min-height: 0; }
main.settings-mode #settings { display: flex; }
#dvr { display: none; flex-direction: column; gap: 12px; min-height: 0; }
main.dvr-mode #dvr { display: flex; }
.dvrform { display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 8px 12px; align-items: end; }
.dvrform label { display: flex; flex-direction: column; gap: 2px; font-size: 13px; }
.dvrrow { display: flex; justify-content: space-between; align-items: center; gap: 8px; padding: 6px 0; border-bottom: 1px solid var(--line); }
.dvrname small { display: block; color: var(--mute); }
.dvrbtns { display: flex; gap: 6px; flex-shrink: 0; }
```

- [ ] **Step 4: Extend the mobile media-query rules**

Find (exact text, inside the mobile `@media` block):

```css
  main, main.guide-mode, main.help-mode, main.settings-mode { display: block; padding: 0 max(0px, env(safe-area-inset-right, 0px)) calc(var(--mini-h) + var(--safe-b)) max(0px, env(safe-area-inset-left, 0px)); overflow: visible; }
  body[data-view="player"] #left { display: none; }
  body:not([data-view="player"]) #right { display: none; }
  main.guide-mode #left, main.help-mode #left, main.settings-mode #left { padding: 10px 10px 0; }
  main.help-mode #help, main.settings-mode #settings { padding-bottom: 20px; }
```

Replace with:

```css
  main, main.guide-mode, main.help-mode, main.settings-mode, main.dvr-mode { display: block; padding: 0 max(0px, env(safe-area-inset-right, 0px)) calc(var(--mini-h) + var(--safe-b)) max(0px, env(safe-area-inset-left, 0px)); overflow: visible; }
  body[data-view="player"] #left { display: none; }
  body:not([data-view="player"]) #right { display: none; }
  main.guide-mode #left, main.help-mode #left, main.settings-mode #left, main.dvr-mode #left { padding: 10px 10px 0; }
  main.help-mode #help, main.settings-mode #settings, main.dvr-mode #dvr { padding-bottom: 20px; }
```

- [ ] **Step 5: Sanity check — app still serves and no dash characters were introduced**

Run: `venv\Scripts\python.exe -m pytest tests/test_i18n.py -v -k dashes`
Expected: passed (the new CSS text contains no em/en dashes)

- [ ] **Step 6: Commit**

```bash
git add app/static/style.css
git commit -m "dvr: styling for the Aufnahmen tab, form, list, and settings card"
```

---

### Task 4: `app.js` — tab wiring, guide-dialog hook, list/form behavior

**Files:**
- Modify: `app/static/app.js`

- [ ] **Step 1: Extend `setTab` and its tab-click wiring**

Find (exact text):

```javascript
function setTab(t) {
  tab = t;
  $('#setmsg').textContent = '';
  if (t !== 'help' && t !== 'settings') remember('tab', t); // Hilfe und Einstellungen werden nicht gemerkt: nach dem Neuladen wieder die Senderliste
  for (const [key, id] of [['all', '#tabAll'], ['fav', '#tabFav'], ['guide', '#tabGuide'], ['help', '#tabHelp'], ['settings', '#tabSettings']]) {
    $(id).classList.toggle('on', t === key);
    $(id).setAttribute('aria-selected', String(t === key));
  }
  $('main').classList.toggle('guide-mode', t === 'guide');
  $('main').classList.toggle('help-mode', t === 'help');
  $('main').classList.toggle('settings-mode', t === 'settings');
  if (window.dashTick) dashTick();
  if (t === 'guide') { gFrom = guideStart(); loadGuide(); } else if (t === 'help') loadHelp(); else if (t !== 'settings') applyFilters(false);
}
```

Replace with:

```javascript
function setTab(t) {
  tab = t;
  $('#setmsg').textContent = '';
  if (t !== 'help' && t !== 'settings' && t !== 'dvr') remember('tab', t); // Hilfe, Einstellungen, Aufnahmen werden nicht gemerkt: nach dem Neuladen wieder die Senderliste
  for (const [key, id] of [['all', '#tabAll'], ['fav', '#tabFav'], ['guide', '#tabGuide'], ['help', '#tabHelp'], ['settings', '#tabSettings'], ['dvr', '#tabDvr']]) {
    $(id).classList.toggle('on', t === key);
    $(id).setAttribute('aria-selected', String(t === key));
  }
  $('main').classList.toggle('guide-mode', t === 'guide');
  $('main').classList.toggle('help-mode', t === 'help');
  $('main').classList.toggle('settings-mode', t === 'settings');
  $('main').classList.toggle('dvr-mode', t === 'dvr');
  if (window.dashTick) dashTick();
  if (t === 'guide') { gFrom = guideStart(); loadGuide(); } else if (t === 'help') loadHelp(); else if (t !== 'settings' && t !== 'dvr') applyFilters(false);
}
```

- [ ] **Step 2: Update `say()` so Aufnahmen-tab messages are visible there too**

Find (exact text):

```javascript
function say(text, isErr) {
  const here = tab === 'settings' ? ['#msg', '#setmsg'] : ['#msg'];   // Hinweise zum Sender gehören zum Player, nicht in die Einstellungen
```

Replace with:

```javascript
function say(text, isErr) {
  const here = tab === 'settings' ? ['#msg', '#setmsg'] : tab === 'dvr' ? ['#msg', '#dvrmsg'] : ['#msg'];   // Hinweise zum Sender gehören zum Player, nicht in die Einstellungen/Aufnahmen
```

- [ ] **Step 3: Add the `#tabDvr` click handler and extend `#tabSettings`'s**

Find (exact text):

```javascript
$('#tabSettings').onclick = () => { setTab('settings'); loadNetworks(); loadPlexAddr(); loadBoxCard(); loadLogging(); loadLists(); };
```

Replace with:

```javascript
$('#tabSettings').onclick = () => { setTab('settings'); loadNetworks(); loadPlexAddr(); loadBoxCard(); loadLogging(); loadLists(); loadDvrSettings(); };
$('#tabDvr').onclick = () => { setTab('dvr'); loadDvrSettings(); loadRecordings(); };
```

- [ ] **Step 4: Fill the channel dropdown whenever the channel list loads**

Find (exact text, inside `loadAll()`):

```javascript
  fill('#country', state.countries.map((c) => ({ v: c, t: countryName(c) })).sort((a, b) => a.t.localeCompare(b.t, LANG)));
  fill('#group', state.groups.map((g) => ({ v: g, t: g })));
```

Replace with:

```javascript
  fill('#country', state.countries.map((c) => ({ v: c, t: countryName(c) })).sort((a, b) => a.t.localeCompare(b.t, LANG)));
  fill('#group', state.groups.map((g) => ({ v: g, t: g })));
  fillChannelOptions();
```

- [ ] **Step 5: Extend `showProgramme` to remember the programme's start/stop/title, and show the Record button**

Find (exact text):

```javascript
  $('#showDlgWatch').textContent = t('row.watch');
  $('#showDlgCast').textContent = t('row.cast');
  $('#showDlgCast').disabled = !castUsable();
  $('#showDlg').dataset.id = c.id;   // read by the dialog's Watch/Cast buttons
```

Replace with:

```javascript
  $('#showDlgWatch').textContent = t('row.watch');
  $('#showDlgCast').textContent = t('row.cast');
  $('#showDlgCast').disabled = !castUsable();
  $('#showDlgRecord').textContent = t('sd.record');
  $('#showDlg').dataset.id = c.id;   // read by the dialog's Watch/Cast/Record buttons
  $('#showDlg').dataset.title = p.title;
  $('#showDlg').dataset.start = p.start;
  $('#showDlg').dataset.stop = p.stop;
```

- [ ] **Step 6: Add the Record button's click handler, next to the dialog's other button handlers**

Find (exact text):

```javascript
$('#showDlgCast').addEventListener('click', async () => {
  const c = byId.get($('#showDlg').dataset.id);
  if (!c) return;
  $('#showDlg').close();
  try { await select(c); await castHere(); } catch (err) { say(err.message, true); }
});
```

Add immediately after it:

```javascript
$('#showDlgRecord').addEventListener('click', () => {
  const d = $('#showDlg').dataset;
  $('#showDlg').close();
  prefillDvrForm({ channelId: d.id, title: d.title, start: Number(d.start), stop: Number(d.stop) });
});
```

- [ ] **Step 7: Append the new DVR section at the end of `app.js`**

The file currently ends with (exact text):

```javascript
$('#lang').addEventListener('change', (e) => setLang(e.target.value, true));
window.addEventListener('resize', () => { const old = ROW; readRow(); if (old !== ROW) renderList(); });
```

Append after it:

```javascript

/* ---------- DVR: Aufnahmen-Tab (Planen + Liste) ---------- */
function fillChannelOptions() {
  const sel = $('#dvrChannel');
  const cur = sel.value;
  sel.innerHTML = [...channels].sort((a, b) => a.name.localeCompare(b.name, LANG))
    .map((c) => `<option value="${esc(c.id)}">${esc(c.name)}</option>`).join('');
  if (cur) sel.value = cur;
}

function toLocalInput(sec) {
  const d = new Date(sec * 1000);
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function prefillDvrForm({ channelId, title, start, stop }) {
  setTab('dvr');
  loadDvrSettings();
  loadRecordings();
  $('#dvrChannel').value = channelId;
  $('#dvrTitle').value = title;
  $('#dvrStart').value = toLocalInput(start);
  $('#dvrStop').value = toLocalInput(stop);
}

const DVR_GROUPS = [
  { key: 'active', statuses: ['warming', 'recording', 'remuxing'] },
  { key: 'scheduled', statuses: ['scheduled'] },
  { key: 'done', statuses: ['completed'] },
  { key: 'failed', statuses: ['failed'] },
];
let recordings = [];
async function loadRecordings() {
  try { recordings = await api('/api/dvr/recordings'); } catch (_) { recordings = []; }
  renderRecordings();
}
function fmtDateTime(s) { return new Date(s * 1000).toLocaleString(locale(), { dateStyle: 'short', timeStyle: 'short' }); }
function renderRecordings() {
  const box = $('#dvrList');
  const groups = DVR_GROUPS.map(({ key, statuses }) => {
    const rows = recordings.filter((r) => statuses.includes(r.status));
    if (!rows.length) return '';
    const items = rows.map((r) => {
      const chan = byId.get(r.channel_id);
      const cancelable = r.status !== 'completed' && r.status !== 'failed';
      return `<div class="dvrrow" data-id="${esc(r.id)}"><div class="dvrname"><b>${esc(chan ? chan.name : r.channel_name || r.channel_id)}</b> ${esc(r.title)}` +
        `<small>${fmtDateTime(r.start_ts)} – ${fmtDateTime(r.stop_ts)} · ${esc(t('dvr.status.' + r.status))}</small></div><div class="dvrbtns">` +
        (r.status === 'completed' ? `<a class="ghost small" href="/recordings/${esc(r.id)}.mp4" target="_blank">${esc(t('dvr.play'))}</a>` : '') +
        `<button class="ghost small" data-do="del" type="button">${esc(cancelable ? t('dvr.cancel') : t('dvr.delete'))}</button>` +
        '</div></div>';
    }).join('');
    return `<h4>${esc(t('dvr.group.' + key))}</h4>${items}`;
  }).join('');
  box.innerHTML = groups || `<p class="hnote">${esc(t('dvr.list.empty'))}</p>`;
}
$('#dvrList').addEventListener('click', async (e) => {
  const btn = e.target.closest('[data-do]');
  if (!btn) return;
  const id = btn.closest('.dvrrow').dataset.id;
  try { await api(`/api/dvr/recordings/${id}`, undefined, 'DELETE'); } catch (err) { say(err.message, true); }
  await loadRecordings();
});
$('#dvrForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  try {
    const start = Math.round(new Date($('#dvrStart').value).getTime() / 1000);
    const stop = Math.round(new Date($('#dvrStop').value).getTime() / 1000);
    await api('/api/dvr/recordings', {
      channel_id: $('#dvrChannel').value, title: $('#dvrTitle').value, start, stop,
      pad_start_min: $('#dvrPadStart').value === '' ? null : Number($('#dvrPadStart').value),
      pad_end_min: $('#dvrPadEnd').value === '' ? null : Number($('#dvrPadEnd').value),
    });
    $('#dvrForm').reset();
    say(t('dvr.plan.saved'));
    await loadRecordings();
  } catch (err) { say(err.message, true); }
});
$('#dvrSettingsSave').onclick = async () => {
  try {
    dvrSettings = await api('/api/dvr/settings', {
      dvr_dir: $('#dvrDir').value,
      pad_start_min: $('#dvrSetPadStart').value === '' ? null : Number($('#dvrSetPadStart').value),
      pad_end_min: $('#dvrSetPadEnd').value === '' ? null : Number($('#dvrSetPadEnd').value),
    });
    renderDvrSettings();
    say(t('dvr.settings.saved'));
  } catch (e) { say(e.message, true); }
};
```

- [ ] **Step 8: Commit**

```bash
git add app/static/app.js
git commit -m "dvr: wire up the Aufnahmen tab, guide-dialog Record button, and settings save"
```

---

### Task 5: `settings.js` — load/render the DVR settings card

**Files:**
- Modify: `app/static/settings.js`

- [ ] **Step 1: Append the loader/renderer**

The file currently ends with (exact text):

```javascript
    }
  } catch (err) { say(err.message, true); }
  await loadLists();
});
```

Append after it:

```javascript

/* ---------- Einstellungen: DVR ---------- */
let dvrSettings = null;
async function loadDvrSettings() {
  try { dvrSettings = await api('/api/dvr/settings'); } catch (_) { dvrSettings = null; }
  renderDvrSettings();
}
function renderDvrSettings() {
  if (!dvrSettings) return;
  $('#dvrDir').value = dvrSettings.dvr_dir;
  $('#dvrSetPadStart').value = dvrSettings.pad_start_min;
  $('#dvrSetPadEnd').value = dvrSettings.pad_end_min;
  $('#dvrPadStart').placeholder = String(dvrSettings.pad_start_min);
  $('#dvrPadEnd').placeholder = String(dvrSettings.pad_end_min);
}
```

- [ ] **Step 2: Run the i18n tests again — they must fully pass now**

Run: `venv\Scripts\python.exe -m pytest tests/test_i18n.py -v`
Expected: all passed — every `dvr.*`/`tab.dvr`/`ss.dvr`/`sd.record` key is now referenced from either
`index.html`'s `data-i18n*` attributes or a `t('...')` call in `app.js`/`settings.js`.

- [ ] **Step 3: Commit**

```bash
git add app/static/settings.js
git commit -m "dvr: load/render the DVR settings card"
```

---

### Task 6: Playwright UI coverage

**Files:**
- Modify: `tests/test_guide_ui.py`

- [ ] **Step 1: Write the new tests**

Append to `tests/test_guide_ui.py`:

```python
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
    page.select_option("#dvrChannel", ZDF)
    page.fill("#dvrTitle", "Testaufnahme")
    page.fill("#dvrStart", "2096-01-01T10:00")
    page.fill("#dvrStop", "2096-01-01T11:00")
    page.click("#dvrForm button[type=submit]")
    row = page.locator(".dvrrow", has_text="Testaufnahme")
    row.wait_for()

    row.locator("[data-do]").click()
    page.locator(".dvrrow", has_text="Testaufnahme").wait_for(state="detached")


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
```

- [ ] **Step 2: Run the new tests**

Run: `venv\Scripts\python.exe -m pytest tests/test_guide_ui.py -v -k "record_button or creating_and_cancelling or dvr_settings_card"`
Expected: 3 passed. If `test_record_button_prefills_dvr_tab_and_switches` fails because `#showDlg`
closes before the tab switch is observed, add a short `page.wait_for_timeout(50)` after the click
rather than asserting mid-transition — but try without it first, since `setTab`/`prefillDvrForm` run
synchronously in the click handler.

- [ ] **Step 3: Commit**

```bash
git add tests/test_guide_ui.py
git commit -m "dvr: Playwright coverage for the Aufnahmen tab and guide-dialog Record button"
```

---

### Task 7: Full suite and wrap-up

**Files:** none (verification only)

- [ ] **Step 1: Run the entire test suite**

Run: `venv\Scripts\python.exe -m pytest -q`
Expected: all passed

- [ ] **Step 2: Update `ideas.md`**

In `ideas.md`, replace the "DVR / recording — backend done, UI pending" entry with:

```markdown
## DVR / recording — done
Backend (`docs/superpowers/specs/2026-11-04-dvr-recording-design.md`) and UI
(`docs/superpowers/specs/2026-11-04-dvr-recording-ui-design.md`) are both implemented. Possible
later follow-ups, not currently planned: retention/auto-cleanup, resuming a recording across an app
restart, live-updating the recordings list instead of reload-on-tab-switch.
```

- [ ] **Step 3: Commit**

```bash
git add ideas.md
git commit -m "dvr: note UI completion in ideas.md"
```
