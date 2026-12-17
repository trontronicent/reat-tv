<div align="center">

<img src="docs/logo.svg" alt="Reat TV logo" width="96">

# Reat TV

**Your self-hosted IPTV hub for Windows.**<br>
Browse M3U channel lists, watch in the browser, cast to your TV, and use it all as a live TV tuner in Plex.

![Version](https://img.shields.io/badge/version-2.2-2dd4bf?style=flat-square)
![Platform](https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-0078d4?style=flat-square)
![Python](https://img.shields.io/badge/python-3.10%2B-3776ab?style=flat-square&logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?style=flat-square&logo=fastapi&logoColor=white)
![ffmpeg](https://img.shields.io/badge/ffmpeg-007808?style=flat-square&logo=ffmpeg&logoColor=white)
[![License](https://img.shields.io/badge/license-MIT%20with%20attribution-ff2d55?style=flat-square)](LICENSE)

[Features](#features) · [Quick start](#quick-start) · [Plex](#plex-live-tv) · [Own list](#your-own-channel-list) · [Guide plugins](#guide-plugins) · [Link plugins](#link-plugins) · [Configuration](#configuration) · [How it works](#how-it-works) · [Development](#development)

<img src="docs/screenshot.png" alt="The Reat TV channel list" width="860">

![Reat TV Digital Video Recorder](docs/screenshot_dvr.png)

</div>

## Features

| | |
| --- | --- |
| 📺 **Watch anywhere** | Play channels in any browser on your network, with a dedicated phone layout. |
| 📡 **Cast to your TV** | Send streams to any Google Cast device (MPEG-TS and fMP4 profiles, Xiaomi auto-detection, 6s live-edge offset + 3-segment prebuffer, shared Browser/Box jobs). |
| 📱 **Android TV app** | Native Reat TV player for Android TV, Google TV and phones (Media3/ExoPlayer, see [`android/`](android/README.md)). It plays the stream itself instead of casting, which avoids the Xiaomi box's Cast encoder and buffering problems. With a TV guide grid, recording from the guide and playback of recordings. |
| 🖥️ **PC screen for viewers** | The app shows the PC's desktop and sound on the TV, about 1 s behind, for people watching along. Opt-in: only while `screen-helper.ps1` runs and a device is watching. 1080p60, x264 on the CPU so games keep the GPU. |
| 🎬 **Plex Live TV** | Reat TV appears as a network tuner. Your favorites become Plex channels with a guide. |
| 🗓️ **Program guide** | EPG data from Pluto TV, epgshare01 and your own JSON or Python plugins, refreshed daily. |
| 📼 **DVR & media library** | Record shows, movies, and one-off broadcasts; watch while recording; automatic commercial detection (comskip) with skip-ad button; poster grids for Shows & Movies with TVmaze, TMDB, and TheTVDB metadata lookup and manual editor. |
| 🩺 **Stream tests** | Quick list checks, a 1-minute stability test, automatic live stability grading (`★ Top`, `Stable`, `Unstable`, `Unusable`), and custom filters. |
| 📋 **Saved lists** | Every playlist URL is kept, so you can reload, refresh or test it with one click. |
| 🖼️ **Seamless transition picture** | A logo bridges slow sources and stalls instead of a frozen player or an error. |
| ✨ **Upscaling** | Lanczos on the GPU, or optional Real-ESRGAN for standard definition channels. |
| 📊 **Dashboard** | Live streams, bandwidth, charts and devices, with fixed memory limits. |
| 🛡️ **Survives restarts** | A small gateway keeps Plex sessions alive while the app restarts. |
| 🌍 **English and German** | The interface follows your browser language. Logs are always in English. |

## Quick start

**You need**

- Windows 10 or 11
- Python 3.10 or newer: `winget install Python.Python.3.12`
- ffmpeg: `winget install Gyan.FFmpeg`

**Install and run**

```powershell
git clone https://github.com/trontronicent/reat-tv.git
cd reat-tv
powershell -ExecutionPolicy Bypass -File setup.ps1
powershell -ExecutionPolicy Bypass -File start.ps1
```

Then open <http://localhost:8200>. If something is missing, a notice appears above the channel list.

**Reach it from your phone and TV**

Run this once as administrator. The firewall rule only allows local subnets.

```powershell
powershell -ExecutionPolicy Bypass -File setup-firewall.ps1
```

Then open `http://<pc-address>:8200` on your device. The **Help** tab lists every address the app can be reached at, with the Plex details ready to copy.

> [!NOTE]
> Without ffmpeg, streams can only be passed through: no re-encoding, no transition picture, no Plex. A dedicated GPU is optional. Re-encoding works with NVIDIA, Intel QuickSync, AMD AMF or the CPU, and the interface only offers what works on your PC.

> [!WARNING]
> There is no login. Reat TV is built for your home network, so do not expose it to the internet. You can block access per network adapter under **Settings, Network**.

## Plex Live TV

Reat TV acts as a virtual network tuner using the HDHomeRun protocol. Your favorites appear in Plex with fixed channel numbers and the suffix `[Reat TV]`.

1. In Plex Web, open **Live TV & DVR** and choose **Set up Plex DVR**.
2. Select the device **Reat TV**, or enter `127.0.0.1:8200`.
3. Choose **XMLTV** as the guide and enter `http://127.0.0.1:8200/plex/xmltv.xml`.

<details>
<summary><b>Guide details and channel logos</b></summary>

<br>

- Plex guide data and XMLTV cannot be mixed within one tuner.
- Plex clients load guide links themselves, so the address must not be `127.0.0.1`. Choose the right one under **Address for Plex** in the settings, then refresh the guide in Plex.
- Clients such as Android TV only load logos over HTTPS. The guide therefore uses each channel's public HTTPS logo by default. You can switch to Reat TV's own badged logos in the settings.
- Wikimedia asks programs for contact details. Set `IPTV_LOGO_CONTACT`, otherwise affected channels get a tile with their name.

</details>

## Your own channel list

Create a text file in UTF-8 and enter its full path, for example `C:\TV\my-list.m3u`, in **Settings, Sources**, where you would otherwise enter a playlist URL. It is saved like any other list, and **Refresh** reads your changes. Files can only be loaded on the PC running Reat TV, not from other devices.

```text
#EXTM3U
#EXTINF:-1 tvg-id="srf1.ch" tvg-logo="https://example.com/srf1.png" group-title="Switzerland",SRF 1
https://example.com/srf1/index.m3u8

#EXTINF:-1 group-title="Other",My channel
#EXTVLCOPT:http-user-agent=Mozilla/5.0
#EXTVLCOPT:http-referrer=https://example.com/
https://example.com/stream.m3u8
```

Each channel is an `#EXTINF` line with its name after the last comma, followed by the stream address. All attributes are optional: `tvg-id` sets the country and the guide match, `tvg-logo` the logo, `group-title` the category. The `#EXTVLCOPT` lines are for sources that require them.

## Guide plugins

Every guide source is a plugin: Pluto TV and epgshare01 are built in, your own live in `data/plugins`. Under **Settings, Sources, Guide data** you switch them on and sort them. See [docs/plugins](docs/plugins) for working examples.

Sources run from top to bottom, and each one only gets the channels for which the sources above have less than 12 hours of programmes. The source with the most programmes keeps a channel if none reaches 12 hours. If a plugin fails, its old data stays while it still lasts, and the next source continues.

**JSON plugin:** for any source that already offers XMLTV.

```json
{ "name": "My TV", "url": "https://example.com/tv.xml.gz", "match": "auto" }
```

`match` is `auto` (first `tvg-id`, then name), `tvg-id` or `name`.

**Python plugin:** for everything else. Set `NAME` and write `fetch(ctx)`.

```python
NAME = "My TV"

def fetch(ctx):
    data = ctx.get_json("https://api.example.com/tv")
    for show in data["shows"]:
        yield ctx.programme(channel=show["channel"], title=show["title"], start=show["from"], stop=show["to"])
```

| `ctx` | Purpose |
| --- | --- |
| `ctx.channels` | The channels still without data, with `id`, `name`, `tvg_id`, `url`, `country`, `group` |
| `ctx.start`, `ctx.stop` | The time window in seconds since 1970 |
| `ctx.get_text(url, headers)`, `ctx.get_json(url, headers)` | Fetch a page |
| `ctx.log.debug/info/warning/error("text %s", arg)` | Write to the Reat TV log as `[plugin-file-name] text` at that level (a plain `print` shows up at debug level) |
| `ctx.programme(channel, title, start, stop, desc, category)` | One programme. `channel` is our id, the `tvg-id` or the name. Times are seconds, ISO text or `datetime`. `stop` is optional |

A plugin runs in its own process and is stopped after 2 minutes or 80 MB of output, so it cannot block the app. Files starting with `_` are ignored.

> [!WARNING]
> A Python plugin runs with your full user rights. New plugins start switched off, and only this PC can switch one on. Only use plugins you trust.

## Link plugins

Some sources you are allowed to use hand out stream addresses that expire. A plugin can renew them in your local list. Add two attributes to the channel:

```text
#EXTINF:-1 rktv-plugin="my_source" rktv-origin="https://api.example.com/channels/1",My channel
https://cdn.example.com/stream.m3u8
```

`rktv-plugin` is the name of a Python file in `data/plugins`, `rktv-origin` is passed to it as `ctx.channel.origin`. Switch the plugin on under **Settings, Sources, Guide data**, then write `stream_url(ctx)`:

```python
def stream_url(ctx):
    data = ctx.get_json(ctx.channel.origin)
    return {"url": data["stream_url"], "expires": data["expires_at"]}
```

Return an address, or a dict with `url` and `expires` in seconds since 1970. With `expires`, Reat TV renews 5 minutes before the end and restarts a running browser or TV box stream with the new address. Without it, the address is checked every 30 minutes and a running stream keeps going until its next start. Plex streams keep their address until they are started again.

Only the address line in your file changes, and the channel keeps its favorites and Plex number. Only local lists are updated. Only use this for sources you are allowed to access. A failing plugin keeps the old address and tries again later, see `reat-tv.log`. A channel gets a new internal id once when you add these attributes, so favorite it again.

## Configuration

Most options are in the **Settings** tab. To set environment variables permanently, put them in `start.local.ps1`, which `start.ps1` loads and git ignores.

| Variable | Purpose |
| --- | --- |
| `IPTV_PORT` | Public port, default `8200` |
| `IPTV_APP_PORT` | Internal app port behind the gateway, default `8201` |
| `IPTV_PLAYLIST_URL` | Default M3U playlist, the iptv-org list unless changed |
| `IPTV_DATA_DIR` | Where cache, favorites and logs are stored, default `data/` |
| `IPTV_FFMPEG` | Path to ffmpeg |
| `IPTV_CAST_HOST`, `IPTV_CAST_NAME` | Fixed Cast device |
| `IPTV_LOGO_CONTACT` | Contact details for Wikimedia logo requests |
| `IPTV_SR_PYTHON`, `IPTV_SR_MODEL` | Python environment and model for Real-ESRGAN |
| `IPTV_LOG_LEVEL`, `IPTV_LOG_MAX_MB`, `IPTV_LOG_FILES` | Log level and rolling file limits |

<details>
<summary><b>Picture quality</b></summary>

<br>

Choose a level and a target resolution (1080p, 1440p, 4K) for each of browser, TV box and Plex. Reat TV only upscales when a channel is smaller than the target. Otherwise the stream passes through unchanged.

The **High quality** level uses Real-ESRGAN (realesr-general-x4v3) and needs a Python environment with PyTorch plus the model file. A self-test runs at startup, and the level can only be selected once it passes. It is meant for standard definition at 25 frames per second, serves up to two streams at once for browser and TV box, and falls back to Lanczos on errors.

</details>

<details>
<summary><b>Transition picture</b></summary>

<br>

| Mode | What happens |
| --- | --- |
| **Light** (default) | Box and browser get a relay playlist that starts with the logo, then switches to prefetched segments. Plex gets an 8 second buffer instead. |
| **Always** | Every stream runs through a real-time pipeline with a constant format, so switches are seamless, including in Plex. Channels are re-encoded automatically. |

Channels the pipeline cannot handle, such as those above 1080p, fall back to Light.

</details>

<details>
<summary><b>Logs</b></summary>

<br>

Rolling files in `data/logs/`, readable directly in the settings on this PC:

| File | Content |
| --- | --- |
| `reat-tv.log` | Everything from the selected level |
| `errors.log` | Warnings and errors only |
| `gateway.log` | The gateway |

Levels are errors only, normal and debug. Query strings in URLs are masked. ffmpeg output is kept in `data/tx/<job>/ffmpeg.log` and `data/pipe-plex.log`.

</details>

<details>
<summary><b>Windows autostart</b></summary>

<br>

The switch in the settings creates a scheduled task `ReatTV` that starts at logon, needs no admin rights, and is only toggled afterwards. All child processes end with Reat TV, even after a hard kill.

</details>

## How it works

```mermaid
flowchart LR
    src[("IPTV sources<br>HLS, DASH, TS")]
    subgraph pc["Your Windows PC"]
        gw["Gateway<br>port 8200"]
        app["Reat TV app<br>port 8201"]
        ff["ffmpeg and mixer"]
    end
    br["Browser"]
    cast["Chromecast / Android TV"]
    plex["Plex"]

    src --> ff --> app
    src --> app
    app --> gw
    gw --> br
    gw --> cast
    gw --> plex
```

The **gateway** is a small separate process that holds the public port while the app runs behind it on `127.0.0.1`. When the app restarts, Plex gets the logo until the app is back and keeps its session. Without it, Plex gives up after about 10 seconds and its retry can no longer work, because the session is gone.

The **pipeline** decodes a stream, then the **mixer** outputs picture and sound in real time and shows the logo whenever the source falls behind. Audio stays tied to the frame position, so there is no drift. A stalled decoder restarts on its own while the encoder and the Plex stream keep running.

<details>
<summary><b>Project structure</b></summary>

<br>

| Path | Purpose |
| --- | --- |
| `app/main.py`, `app/core.py` | Assemble the app and wire up all services |
| `app/routes/` | HTTP API by topic: `library`, `streams`, `tuner`, `box`, `checks`, `status`, `preferences`, `guide` |
| `app/channels.py`, `planning.py`, `activity.py`, `relays.py`, `tasks.py` | Channel data, stream planning, activity, relay playlists, background work |
| `app/transcode.py`, `pipe.py`, `mixer.py`, `relay.py`, `plex.py`, `cast.py`, `epg.py`, `stats.py`, `store.py`, `playlist.py` | Domain modules |
| `app/gateway.py`, `mixer.py`, `logsetup.py` | Standalone, without third-party dependencies |
| `app/static/` | Web interface: `app.js`, `settings.js`, `boot.js`, `dashboard.js`, `mobile.js` |

</details>

## Development

```powershell
venv\Scripts\python.exe -m pytest -q
ruff check app config.py
```

Lint rules are in `pyproject.toml`.

To restart only the app, end the process on port 8201 and run `start.ps1` or the `ReatTV` task again. The gateway stays up. To stop everything, also end the process on port 8200.

## License

Free to use, including commercially. This is the MIT license with an attribution requirement, see [LICENSE](LICENSE). If you publish a modified version, replace the "made with" credit with your own and add this line to the app footer and your README:

```text
based on Reat TV by Reat Kay (https://github.com/trontronicent/reat-tv)
```

Libraries, ffmpeg, hls.js and the Real-ESRGAN model keep their own licenses, see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

Reat TV ships no channels. It only plays streams from lists you load, and the rights to streams, logos and guide data stay with their owners.

<div align="center">

<sub>made with ♥ by <b>rkayswiss / Reat Kay</b></sub>

</div>
