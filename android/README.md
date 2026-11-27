# Reat TV for Android TV / Google TV (and phones)

This is a native player for Reat TV. It does **not** cast. It fetches the streams from the Reat TV server and plays them itself with Media3/ExoPlayer.

## How the app finds the server
The server has no mDNS or SSDP. It does answer the HDHomeRun path `/discover.json` with
`FriendlyName: "Reat TV"` and `DeviceAuth: "reattv"`, so the app probes that path on port 8200, in this order:
1. the last server that worked,
2. the default gateway (on the PC's hotspot, that is the PC itself),
3. `192.168.137.1`,
4. a parallel scan of the device's own /24 subnet.

If none of these answers, the app asks for the IP address and port. You can open the same dialog any time with **Server** or the Menu key.

## Endpoints
| What | Endpoint |
|---|---|
| Discovery | `GET /discover.json` |
| Channels (favorites by `fav_pos`) | `GET /api/channels` |
| Now & next for all channels | `GET /api/epg/now` (refreshed every 60 s) |
| Guide of one channel | `GET /api/epg/channel/{id}?hours=12` |
| TV guide grid (60 channels and 24 h per call) | `GET /api/epg/guide?ids=…&from=…&to=…` |
| Programme details (description, category) | `GET /api/epg/channel/{id}?from=…&to=…` |
| Playback | `GET /stream/{id}.m3u8?t=box` |
| Recordings | `GET /api/dvr/recordings` |
| Schedule a recording from the guide | `POST /api/dvr/recordings` |
| Play a finished recording (MP4, range requests) | `GET /recordings/{id}.mp4` |

The `t=box` parameter gives this device the box's quality and format. With the fMP4 profile, that is a master playlist with separate audio and video tracks. The first request can take a while, because the server holds it until 3 segments exist. For that reason the player's read timeout is 45 s.

## PC screen
The **PC screen** tab shows the PC's desktop and the sound it plays (`GET /screen.ts`, an endless MPEG-TS stream, about 1 s behind). It is meant for people watching along, not for gaming.
- **Opt-in:** the server runs in Windows session 0, where neither the desktop nor the audio is visible. A helper in the user's session (`screen-helper.ps1`, `app/screenhelper.py`, `127.0.0.1:8202`) does the capture, and the server relays it. Without the helper the app shows "not shared" and checks again every 10 s.
- **Capture:** ddagrab plus WASAPI loopback of the default output device, padded with silence while nothing plays. Scaled to 1080p60 and encoded with x264, leaving the GPU to games (`REATTV_SCREEN_ENCODER=nvenc` switches to NVENC). One viewer at a time; ffmpeg ends when the viewer leaves.
- **Player:** buffer 1–3 s, start after 0.5 s. Above 1.6 s buffered it plays at 1.06× until it is back under 0.9 s, so Wi-Fi hiccups don't add up to a growing delay.
- **Up/Down** make the picture smaller or larger (80–100 %, default 95 %, remembered) against the TV's overscan.

## When the server restarts
The app keeps trying for 5 minutes (after 2, 3, 5, 5 s, then every 10 s) instead of giving up:
- **Live:** it starts the channel again from `/stream/{id}.m3u8`. Re-preparing is not enough, because the media playlists of the old session answer 404 after a restart. After the 5 minutes, OK tries again.
- **Recordings:** it prepares again at the same position.
- **Channel list:** if the last server is not found or the channels fail to load, it searches and loads again before it shows the server dialog.

The server must not take the box over when it starts. Its Cast status check therefore asks for the media status only when the running app supports it, so pychromecast no longer launches the Default Media Receiver over the app.

Those 3 segments (6 s) are already there when playback starts, so the player buffers 4.5 s before it starts instead of ExoPlayer's 2.5 s. That costs only the download time, and an encoder that is still slower than real time right after a cold start no longer runs the buffer dry.

## Controls
- **Channel list:** the D-pad moves the focus. The focused channel's guide appears on the right (on a phone, long-press a channel to see it). **OK** plays the channel.
- **Guide** (tab *Programm*): a grid of the open list (favorites or all channels), like the web UI's guide.
  - **Left/Right** go to the previous or next programme, **Up/Down** to the programme on the next channel at the same time.
  - **Rewind/Fast-forward** move 3 hours, **CH+/CH−** a page, **Menu** or **0** jumps back to now.
  - **OK** opens the details with **Watch** and **Record** (the server adds its padding).
  - On a phone, drag to scroll and tap a programme.
- **Recordings** (tab *Aufnahmen*): running and finished recordings, plus scheduled and failed ones with their state. Finished ones play as MP4: **Left/Right** seek 10 s (held: 30 s), **Rewind/Fast-forward** 1 min, **OK** pauses. Playback resumes where you left off. Deleting stays in the web app.
- **Player:**
  - **Up/Down** switch to the channel above or below in the list.
  - **CH+/CH−** switch to the next or previous channel number.
  - Quick presses are combined into a single switch.
  - **OK** (or Left/Right) shows the info bar.
  - **Back** returns to the list.
  - On a phone, tap to show the info bar and swipe up or down to switch channels.

## Diagnostics
The player logs under the tag `ReatTV`:
- `PLAY`, `FIRST_FRAME` and `READY` mark the start of playback.
- `STALL`, `STALL_END`, `DISCONTINUITY` (with the reason, where SEEK means a seek), `JUMP`, `DROPPED` and `LOAD_ERROR` report problems.
- A `TICK` line every second shows the playback position, how far it advanced against the wall clock, the buffer and the frames.
- A `SUMMARY` line is written for each channel.

```
adb logcat -s ReatTV
```

## Build & install
Builds use the JDK that ships with Android Studio. The SDK path goes in `local.properties` (`sdk.dir=C:/Users/<you>/AppData/Local/Android/Sdk`).

```
$env:JAVA_HOME = "C:\Program Files\Android\Android Studio\jbr"
.\gradlew.bat assembleDebug
adb -s <box-ip>:<port> install -r app\build\outputs\apk\debug\app-debug.apk
```
