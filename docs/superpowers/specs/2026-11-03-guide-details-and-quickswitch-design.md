# TV guide details dialog + cast/local quick-switch — design

## Problem

1. Clicking a show in the TV guide forces the player panel open (mobile) or
   scrolls to it (desktop), even though the user often just wants to peek at
   a show's description. Whatever is currently playing or casting keeps
   running underneath, but surfacing the player panel for a details lookup
   is jarring and makes the guide feel less usable.
2. There's no quick way to flip the channel currently being watched/cast
   without opening the full channel list or guide. The one related
   mechanism that exists — `zap()`, which drives the desktop player's
   prev/next buttons — only continues *local* browser playback when
   switching; it ignores Google Cast state entirely, so using prev/next
   while casting silently stops advancing the cast.

## Goals

- Viewing a show's details never opens/surfaces the video player and never
  disturbs whatever is currently playing locally or being cast.
- A quick-switch control lets the user flip the currently playing/cast
  channel from the mobile mini-bar (visible on any tab), without needing
  the full guide or list.
- Fix `zap()` so it works correctly whether the current channel is playing
  locally, being cast, or both — this also fixes the existing desktop
  prev/next buttons, which share the same function.

## Non-goals

- No "favorites only" or alternate ordering for quick-switch; it follows
  whatever list/filter (`view_()`) is already active.
- No catch-up/start-over playback from the details dialog — only Watch/Cast
  of the live channel.
- No new backend *tables* or endpoints beyond the one small parameter
  addition described in "Data source" below — everything else reuses
  existing EPG APIs as-is.

## 1. Show-details dialog

A new dedicated `<dialog id="showDlg">` in `index.html`, separate from the
existing generic `#dlg` (which only supports a plain-text title/message and
a single input — not rich content). `showDlg` shows:

- Programme title
- Channel name
- Time range (start–stop)
- Category badge, if present
- Description text (scrollable if long)
- Two action buttons: **Watch here** and **Cast**, plus a close control
  (×, Esc, backdrop click)

**Data source:** `GET /api/epg/channel/{id}` (`EpgDb.channel_programmes` in
`app/epgdb.py`), already used for the existing now/next `#epgcard` panel —
but its window today is hardcoded to `[now, now + hours*3600)`, which can
never return a *past* programme. The guide grid lets users scroll
backward (`guideStart()` starts 30 min before now; `#gPrev` steps a
further 3h back each click), so clicking an already-finished show would
always return a blank description. Small backend change: give the route
an optional `from`/`to` pair that overrides the `now`-based default when
present:

```python
@router.get("/api/epg/channel/{cid}")
def epg_channel(cid: str, hours: int = 12, from_: int | None = Query(None, alias="from"), to: int | None = None):
    c.channel_or_404(cid)
    now = epg.now()
    lo = from_ if from_ is not None else now
    hi = to if to is not None else lo + max(1, min(48, hours)) * 3600
    return {"programmes": epg.db.channel_programmes(cid, lo, hi)}
```

`renderGuide()` is changed to emit `data-start`/`data-stop` on each `.gp`
block (today it carries only `data-id` and a `title` tooltip — no
timestamps). The dialog then calls `/api/epg/channel/{id}?from=<start-1>&to=<stop+1>`
using those exact values, so it reliably finds the clicked programme
whether it's in the past, present, or future, without scanning a 12h
window client-side. If the lookup is slow or fails, the dialog still opens
immediately using the title already known from the lightweight guide
payload, with description left blank — it never blocks on the network
call.

**Click handling change:**

- `app/static/app.js`: the `#guide` click listener currently calls
  `select(c)` + scrolls to `#right` for *any* `[data-id]` click. This
  changes so a click that lands on a `.gp` programme block (and not on the
  channel name/logo or an explicit `[data-act="watch"|"cast"]` icon) opens
  `showDlg` instead of calling `select()`/scrolling. Channel-name and
  watch/cast-icon clicks keep today's behavior unchanged.
- `app/static/mobile.js`: its guide click listener currently calls
  `openPlayer()` for any `[data-id]` click when `mq.matches`. It's updated
  to skip `openPlayer()` for `.gp` clicks (handled by the dialog) and still
  open the player for channel/watch/cast clicks.

**Dialog button behavior:**

- **Watch here** → `select(c)` then `playHere()`, dialog closes.
- **Cast** → `select(c)` then `castHere()`, dialog closes. Follows the same
  `castUsable()` gating already used elsewhere (disabled/hidden if casting
  isn't available).
- **Close** (any method) → no side effects. Because `select()` is never
  called just from opening the dialog, anything currently playing locally
  or being cast is left completely untouched.

## 2. Cast/local-aware quick-switch

**Fix `zap(dir)` in `app/static/mobile.js`:** today it only checks
`localId === selected.id` to decide whether to continue playback on the
next channel. It's extended to also check cast state before switching.
After `select(next)`:

- if the left channel was playing locally → call `playHere()` on the next
  channel (existing behavior).
- if the left channel was being cast → call `castHere()` on the next
  channel.
- if both — treat as both: call whichever applies (a channel can be local
  and cast simultaneously today — `localId` and `boxChan` are independent
  state — so this isn't new state, just wiring the existing dual case
  through).
- if neither, just `select()` without triggering playback (existing
  behavior for a selected-but-idle channel).

**Anchor:** zap always moves through `view_()` relative to `selected`, not
`boxChan` — matching the existing desktop `#prevCh`/`#nextCh` behavior,
which is already relative to `selected`. If the user is browsing the list
while a different channel plays/casts (`selected !== boxChan`), zap moves
the *selection* and only continues playback for whichever of local/cast
applied to the channel being left (per the rule above) — it does not
jump to wherever `boxChan` currently is first.

**Race condition:** `castHere()` only assigns `boxChan = id` *after* its
`await api('/api/cast/play', ...)` resolves (see `app.js` `castHere`).
Deciding "was casting" by reading `boxChan` at the top of `zap()` means a
second rapid tap, fired before that `await` resolves, reads the stale
(pre-switch) `boxChan` and silently drops the cast chain — reproducing the
exact bug being fixed. Fix: capture the cast target synchronously, before
any `await`, in a module-level variable (e.g. `let zapCastTarget = null`)
set the instant `zap()` decides to cast, and cleared when that `castHere()`
call settles (success or failure). `zap()`'s "was casting" check becomes
`boxChan === selected.id || zapCastTarget === selected.id`. To keep rapid
taps from firing overlapping `/api/cast/play` calls out of order, tag each
cast attempt with a monotonically increasing sequence number and only let
the response from the *latest* sequence update `boxChan`/`boxPending`
(last-tap-wins; earlier in-flight responses are discarded on arrival).

This single fix also corrects the existing desktop `#prevCh`/`#nextCh`
buttons in the player header, since they call the same `zap()`.

**New mini-bar buttons:** `#miniPrev`/`#miniNext` added to the `#mini` bar
markup in `index.html`, visible under the same condition the mini-bar
already uses (`body.has-sel:not([data-view="player"]) #mini`). Wired to
`zap(-1)`/`zap(1)` in `mobile.js`. Reuse existing i18n strings `m.prev`/
`m.next`. Disabled state at the ends of the channel list is computed the
same way `chrome()` already disables `#prevCh`/`#nextCh` — extend `chrome()`
to also update the mini-bar buttons' `.disabled` state each time it runs.

**Ordering:** quick-switch moves through whatever list `view_()` currently
returns (the same sorted/filtered list driving the guide and channel list) —
no separate ordering mode.

## Error handling

- Programme detail lookup failure/timeout: dialog still shows with the
  title it already has; description area stays empty rather than blocking.
- `castHere()`/`playHere()` failures from dialog buttons or quick-switch
  surface through the existing `say(err.message, true)` error-toast pattern
  already used elsewhere in `app.js`/`mobile.js` — no new error UI needed.
- Quick-switch at either end of the list: button is disabled, `zap()`
  returns early if there's no next/prev item (existing guard, unchanged).

## Testing

The user tests this themselves without watching or listening — everything
below runs headless. Playwright is already installed (Python package in
`venv`, used via `venv\Scripts\python.exe -m pytest` or the `playwright`
module directly) — no new install needed. New pytest file, e.g.
`tests/test_guide_ui.py`, launched with `--mute-audio` and a stubbed
stream URL (or route-blocked media requests) so no real ffmpeg transcode
or real playback ever starts.

**Viewports** (checked against `app/static/style.css`'s `@media` rules):

- **1920×1080** — desktop, above the `min-width: 821px and max-width: 1500px`
  tab-styling breakpoint.
- **960×1080** — "half-size desktop": falls *inside* that 821–1500px
  breakpoint, so this run is exercising that intermediate tab layout
  specifically, not just "desktop but narrower."
- **390×844** — mobile, inside the `max-width: 820px` breakpoint that
  activates `mobile.js`'s pane/drawer/mini-bar behavior.

**Mocking cast state:** both sides must be intercepted or `boxChan` never
updates and cast-related assertions pass/fail for the wrong reason:

- `POST /api/cast/play` — the request `castHere()` sends.
- `GET /api/cast/status` — polled every 4s by `pollBox()`; this is what
  normally confirms `boxChan`/clears `boxPending` after a real box
  responds. The test fixture returns a canned "now playing `<id>`" body
  immediately so `boxChan` reflects the switch without waiting on a real
  box or the 4s/25s timers.

**Cases, run at all three viewports where applicable (dialog/mini-bar
cases skip the viewport where that control doesn't exist, e.g. mini-bar
is mobile-only):**

1. Mock an active cast; click a different show's `.gp` block in the guide
   → `showDlg` opens with that programme's details; mocked cast state is
   unchanged; closing the dialog (×, Esc, and backdrop click, as separate
   checks) leaves the mocked cast state unchanged.
2. Click **Cast** in the dialog → the `/api/cast/play` mock receives the
   new channel id and `boxChan` updates; click **Watch here** on another
   show → local `<video>`/HLS source changes without touching an
   unrelated mocked cast.
3. Click a *past* `.gp` block (scroll the guide back via `#gPrev` first) →
   dialog shows a non-empty description, verifying the `from`/`to`-based
   lookup against the actual clicked block's timestamps.
4. Mock local playback, use the mobile mini-bar prev/next from a non-guide
   tab → local source advances through `view_()`'s order.
5. Mock an active cast, use mini-bar prev/next → the cast-mock receives
   calls for the next channel; fire two taps back-to-back (before
   resolving the first mocked response) to assert the sequence-number
   last-tap-wins fix actually holds and the chain doesn't drop.
6. Same as 5 but via desktop `#prevCh`/`#nextCh` at 1920×1080.
7. At the first/last channel in the current list, assert quick-switch
   controls are disabled in the corresponding direction (`#prevCh`/
   `#nextCh` and, at mobile viewport, the mini-bar equivalents).
8. At 390×844, open the dialog and perform a scroll gesture inside its
   description text — assert it scrolls the dialog's own content and does
   not trigger `mobile.js`'s pane-swipe/drawer gesture handling.
9. At 390×844, open the dialog from the guide, then call `history.back()`
   — assert it closes the dialog and leaves the guide pane open, rather
   than leaving the dialog open while the pane navigates away.
10. At 390×844, assert the mini-bar's title text is not visually crushed
    /overflowing once the two new prev/next buttons are added (e.g. check
    computed width/overflow of `#miniTitle`, not a screenshot diff).
