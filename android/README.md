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
| Playback | `GET /stream/{id}.m3u8?t=box` |

The `t=box` parameter gives this device the box's quality and format. With the fMP4 profile, that is a master playlist with separate audio and video tracks. The first request can take a while, because the server holds it until 3 segments exist. For that reason the player's read timeout is 45 s.

## Controls
- **Channel list:** the D-pad moves the focus. The focused channel's guide appears on the right (on a phone, long-press a channel to see it). **OK** plays the channel.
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
