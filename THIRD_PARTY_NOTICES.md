# Third-party notices

Reat TV itself is under the [LICENSE](LICENSE) in this folder. The components below belong to
their authors and stay under their own licenses. Checked on 2026-11-01 against the installed
package metadata and the upstream repositories.

## Shipped in this repository

| Component | Where | License | Copyright |
|---|---|---|---|
| [hls.js](https://github.com/video-dev/hls.js) 1.5.17 (`dist/hls.min.js`, unchanged) | `app/static/vendor/hls.min.js` | Apache-2.0, notice in [`app/static/vendor/hls.js.LICENSE`](app/static/vendor/hls.js.LICENSE), full text <https://www.apache.org/licenses/LICENSE-2.0> | (c) 2017 Dailymotion |
| Network architecture `SRVGGNetCompact` (re-implemented, no code copied; the model file is **not** included) | `app/srworker.py` | Real-ESRGAN: BSD-3-Clause | (c) 2021, Xintao Wang |

hls.js's distributed bundle also contains small MIT-licensed libraries (eventemitter3, url-toolkit,
promise-polyfill; see its package definition). The Apache-2.0 license of hls.js requires that this
notice and the license reference stay with any redistribution of the file.

## Installed with `pip install -r requirements.txt` (not copied into this repository)

Direct requirements:

| Package | License |
|---|---|
| fastapi | MIT |
| uvicorn | BSD-3-Clause |
| httpx | BSD-3-Clause |
| pychromecast | MIT |
| psutil | BSD-3-Clause |
| pillow | MIT-CMU (HPND style) |
| pytest (tests only) | MIT |

Notable dependencies of those:

| Package | License | Remark |
|---|---|---|
| zeroconf (via pychromecast) | LGPL-2.1-or-later | used as an unmodified, replaceable library installed by pip |
| certifi (via httpx, requests) | MPL-2.0 | unmodified |
| requests, opentelemetry-api (via pychromecast / zeroconf stack) | Apache-2.0 | unmodified |
| protobuf, casttube | BSD-3-Clause, MIT | via pychromecast |
| starlette, pydantic, anyio, h11, httpcore, idna, click, urllib3, charset-normalizer, ifaddr, colorama, typing-extensions, annotated-types, pluggy, iniconfig, packaging, Pygments | MIT, BSD-2/3-Clause, PSF-2.0 or Apache-2.0 / BSD-2-Clause | permissive, unmodified |

Because these are installed from PyPI and not redistributed here, their license texts come with
the packages. If you ship a bundle that contains them (for example a frozen executable or an
installer), you must include their license texts and the LGPL relinking possibility for zeroconf.

## External programs and models (not included, not required to run)

| Program | License | How Reat TV uses it |
|---|---|---|
| [ffmpeg](https://ffmpeg.org) | LGPL-2.1+ or GPL-2.0+/3.0 depending on the build (the Gyan "full" build is GPL-3.0) | started as a separate program; not bundled. If you redistribute ffmpeg yourself, you must follow its license |
| PyTorch (optional, "Hochwertig") | BSD-3-Clause | only in the user's own Python environment |
| Real-ESRGAN `realesr-general-x4v3.pth` (optional) | BSD-3-Clause (code); check the model page for the weights | downloaded by the user, path set via `IPTV_SR_MODEL` |

## Data fetched at run time (not part of this repository)

* Channel list: [iptv-org/iptv](https://github.com/iptv-org/iptv) (Unlicense). The streams behind the
  entries belong to their broadcasters; Reat TV only passes them on to the user's own devices.
* Programme data: `epgshare01.online` and Pluto TV; channel logos are loaded from the URLs in the
  list (often Wikimedia Commons, each with its own license). They are stored only in the local `data/`
  folder, which is not part of the repository.
* The REAT TV logo and the transition image are drawn by the program itself; system fonts
  (e.g. Bahnschrift, Cascadia Mono) are used from the user's Windows installation and not redistributed.

If you find an error or a missing credit here, please open an issue so it can be fixed.
