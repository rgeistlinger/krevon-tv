# Third-party notices

Krevon itself is licensed under the Mozilla Public License 2.0 (see
[LICENSE](LICENSE)).

Krevon uses other people's software, fonts and data. This file lists every
third-party component that is shipped in this repository or installed by the
documented install paths, with its licence.

How to read this file:

- Licences are given as SPDX identifiers where one exists.
- The entries were checked on 2026-11-28 against these sources:
  - **Python packages in the master's image:** the metadata and licence
    files of each pinned version as installed in a built image (a `gpu`
    build, which contains every pinned package).
  - **Python packages on the player:** the metadata the Python Package Index
    publishes for each pinned version.
  - **Debian packages:** the package's `copyright` file, in the image
    (Debian 13) or in the Debian and Ubuntu archives.
  - **Vendored files, fonts, emulator cores and models:** the licence file in
    the upstream repository, and what the file itself says.
  - **Services:** the terms pages each service publishes.
- Every pinned package has a row in the tables below, no row names a
  package or version that is no longer pinned, and every file named here
  exists. This is checked before each release.
- Check again when you change a pin. This prints what an image really
  contains:

  ```sh
  docker compose exec krevon-master python3 -c "import importlib.metadata as m; [print(d.metadata['Name'], d.version, d.metadata.get('License-Expression') or d.metadata.get('License')) for d in m.distributions()]"
  ```

- A built image contains `LICENSE`, `NOTICE` and this file.
- This file is information, not legal advice.

## Still to confirm

These points could not be settled from a primary source. Each is open until
someone with the missing knowledge closes it.

| What | Why it is open |
|---|---|
| Nothing at present | All the services' terms below have been read. |

Contents:

- [Copyleft components and what they mean for redistribution](#copyleft-components-and-what-they-mean-for-redistribution)
- [Proprietary and non-commercial components](#proprietary-and-non-commercial-components)
- [Files shipped in this repository](#files-shipped-in-this-repository)
- [The master's Docker image: system packages](#the-masters-docker-image-system-packages)
- [The master's Docker image: Python packages](#the-masters-docker-image-python-packages)
- [The Linux player: system packages](#the-linux-player-system-packages)
- [The Linux player: Python packages](#the-linux-player-python-packages)
- [The Mac and Windows server apps: extra Python packages](#the-mac-and-windows-server-apps-extra-python-packages)
- [The Windows server app: Pango for the printed Guide](#the-windows-server-app-pango-for-the-printed-guide)
- [Windows: FFmpeg and mpv](#windows-ffmpeg-and-mpv)
- [The Windows server app: Tesseract for picture subtitles](#the-windows-server-app-tesseract-for-picture-subtitles)
- [The Mac server app: Pango for the printed Guide](#the-mac-server-app-pango-for-the-printed-guide)
- [The Mac server app: Tesseract, OpenCV and Whisper](#the-mac-server-app-tesseract-opencv-and-whisper)
- [The Mac player](#the-mac-player)
- [Development only](#development-only)
- [Downloaded on demand by the user](#downloaded-on-demand-by-the-user)
- [Data sources](#data-sources)

## Copyleft components and what they mean for redistribution

"Copyleft" licences (GPL, LGPL) put conditions on anyone who passes the
software on. Outside the `mac/` folder, the files in **this repository** do
not include these components. They arrive when you build the Docker image or
run the player install scripts. The Mac player in `mac/` ships LGPL builds
of mpv and FFmpeg as libraries inside the app; see
[The Mac player](#the-mac-player).

That distinction matters:

- **If you only run Krevon at home**, including from an image you built
  yourself, these licences ask nothing of you. Running the software is not
  distribution.
- **If you give a built image to someone else**, for example by pushing it to
  a public registry or selling a pre-installed box, you are distributing every
  component in it. You must then meet each component's licence. In practice:
  include the licence texts, and provide (or offer in writing) the complete
  corresponding source code of the GPL and LGPL components, in the exact
  versions in your image. For Debian packages that is the Debian source
  package. For Python packages it is the source distribution of the pinned
  version. For the native libraries inside Python wheels it is the source of
  each library, in the version the wheel was built with: several wheels
  below carry GPL or LGPL libraries without their licence texts.
- **Krevon's own code stays MPL 2.0.** The MPL is file-level copyleft and is
  compatible with distributing alongside GPL software. But a combined image
  is not "all MPL": each part keeps its own licence.

No component in the lists below is under the AGPL. Commercials are fetched
from archive.org through its public web API, without a client library.

The copyleft components:

| Component | Licence | Where it comes from | How Krevon uses it | Notes for redistribution |
|---|---|---|---|---|
| `mutagen` (Python) | GPL-2.0-or-later | Both requirements files | Imported to read audio tags | GPL terms apply to an image or install that contains it. |
| `pysrt` (Python) | GPL-3.0. The package metadata says "GPLv3" and the package carries no licence text. | Dependency of `pgsrip` | Subtitle file handling during PGS text recognition | GPL-3.0 terms apply to an image that contains it. |
| `pyphen` (Python) | GPL-2.0-or-later OR LGPL-2.1-or-later OR MPL-1.1 | Dependency of `weasyprint` | Hyphenation for the PDF guide | You may choose the MPL or LGPL option. Its hyphenation dictionaries come from LibreOffice under GPL, LGPL or MPL. |
| `zeroconf` (Python) | LGPL-2.1-or-later | Both requirements files | mDNS advertising and discovery | LGPL: users must be able to replace the library. A normal pip install allows that. |
| `python-mpv` (Python) | GPL-2.0-or-later OR LGPL-2.1-or-later | `install/requirements.txt` | The player's binding to libmpv | The effective licence follows the libmpv build it loads. |
| `PySide6`, `shiboken6` (Python, includes Qt 6) | LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only (or a commercial Qt licence) | `install/requirements.txt` | The player's window, scene and web view | LGPL-3.0: ship the licence texts, do not prevent users from replacing the Qt libraries, and provide the Qt source or an offer for it. Qt WebEngine also carries Chromium's licences. |
| `mpv`, `libmpv2` (Debian or Ubuntu packages) | The source is GPL-2.0-or-later and LGPL-2.1-or-later. The packaged binaries are GPL-3.0-or-later: the copyright files of Debian 13 and Ubuntu 24.04 say so, because the binaries are linked with libsmbclient. | `Dockerfile`; `install/system-deps.sh` | Master: decodes channels for browser streaming. Player: video playback through libmpv, loaded into the player process. | The player process links libmpv at run time. A distributed player install that includes this libmpv is a GPL-3.0 combination. |
| `ffmpeg` (Debian package) | GPL-2.0-or-later. Debian builds FFmpeg with its GPL parts enabled; the libraries in the image report "GPL version 2 or later". | `Dockerfile` | Run as a separate program for probing, encoding and segmenting | Used as a separate executable, not linked. Its licence still applies to an image that contains it. It brings libx264 and libx265 (GPL-2.0-or-later) with it. |
| FFmpeg libraries, libx264 and libx265 inside `av` (PyAV wheel) | libx264 and libx265 are GPL-2.0-or-later. The FFmpeg libraries were built with `--enable-version3 --enable-libx264 --enable-libx265` and report "LGPL version 3 or later". | `install/requirements-transcripts.txt` | Audio decoding for `faster-whisper` | Only in an image built with `KREVON_TRANSCRIPTS=cpu` or `gpu`. Such an image contains GPL libraries. The wheel carries only PyAV's BSD-3-Clause text. |
| FFmpeg and Qt 5 libraries inside `opencv-python` (wheel) | FFmpeg: LGPL-2.1-or-later (built without its GPL parts; the libraries report "LGPL version 2.1 or later"). Qt 5.15: LGPL-3.0. | Dependency of `pgsrip` | Image handling during PGS text recognition | The texts are in the wheel, in `cv2/LICENSE-3RD-PARTY.txt`. The wheel also holds OpenSSL 1.1.1 and OpenBLAS. |
| GCC runtime libraries inside the `numpy`, `opencv-python` and `ctranslate2` wheels (libgfortran, libgomp, libquadmath) | GPL-3.0-or-later WITH GCC-exception-3.1; libquadmath: LGPL-2.1-or-later | Dependencies of `pgsrip` and `faster-whisper` | Loaded by those packages | The exception allows use by any program. Redistribution still needs the licence text. `ctranslate2`'s wheel has no licence file at all. |
| `mkvtoolnix` (Debian package) | GPL-2.0-or-later, as Debian's copyright file states it. It includes libebml and libmatroska (LGPL-2.1-or-later). | `Dockerfile` | `mkvextract` is run as a separate program | Applies to an image that contains it. |
| `libpango`, `libpangoft2` and their dependencies (Debian packages) | LGPL-2.0-or-later (cairo: LGPL-2.1 or MPL-1.1) | `Dockerfile` | Text layout for the PDF guide | LGPL. |
| `avahi-utils` (Debian or Ubuntu package) | LGPL-2.1-or-later | `install/system-deps.sh` | `avahi-browse` is run as a separate program | Applies to a distributed player install that includes it. |
| `build-essential` (gcc, make) | GPL-3.0-or-later and others | `install/system-deps.sh` | Build tools, used to compile the `evdev` extension | Tools only. Their licence does not extend to what they build. |

The base image, `python:3.12-slim`, is Debian with many more packages under
their own licences (GPL, LGPL, BSD and others). Their licence texts are in
the image under `/usr/share/doc/*/copyright`.

## Proprietary and non-commercial components

| Component | Licence | Where it comes from | Notes |
|---|---|---|---|
| `nvidia-cublas-cu12`, `nvidia-cudnn-cu12`, `nvidia-cuda-nvrtc-cu12` (Python wheels) | NVIDIA software licence agreements (the metadata says `LicenseRef-NVIDIA-Proprietary`). Not open source. The text is in each wheel, as `licenses/License.txt`. | `install/requirements-transcripts-gpu.txt`. `nvidia-cuda-nvrtc-cu12` arrives as a dependency of `nvidia-cublas-cu12`. | Present **only** in an image built with `KREVON_TRANSCRIPTS=gpu`. A default build (`off`) and a `cpu` build do not contain them. They are needed only for GPU transcription. NVIDIA's terms limit how you may redistribute them. If you publish an image, build it without `gpu`, or read those terms first. |
| PicoDrive emulator core | Its own licence. Not open source: copies "may not be sold", and may not be used in a commercial product or activity. | Not shipped. Downloaded by a player when you install the core from the on-TV menu. | See [Downloaded on demand by the user](#downloaded-on-demand-by-the-user). |
| FLIRC software (`flirc_util`) | Proprietary | Installed by the user from the vendor, only if they use a FLIRC receiver | Not shipped or installed by Krevon's scripts. |

Four services Krevon talks to allow free use for non-commercial or personal
purposes only: TMDB, IGDB, Open-Meteo and RainViewer. See
[Data sources](#data-sources). Krevon itself is free, with no paid version;
TMDB and IGDB are used only with the user's own account and key.

## Files shipped in this repository

### Vendored web assets

| Files | Component | Version | Licence | Licence text in the repository |
|---|---|---|---|---|
| `krevon/server/static/vendor/pure-min.css`, `grids-responsive-min.css` | Pure CSS, © 2013 Yahoo! Inc. | 3.0.0 | BSD-3-Clause | `krevon/server/static/vendor/pure.LICENSE.txt` |
| the same files | normalize.css, © Nicolas Gallagher and Jonathan Neal (included in Pure) | 8.0.1 | MIT | `krevon/server/static/vendor/normalize.LICENSE.txt` |
| `krevon/server/static/vendor/hls.min.js` | hls.js, © 2017 Dailymotion; parts © 2013–2015 Brightcove | 1.5.13 | Apache-2.0 | `krevon/server/static/vendor/hls.LICENSE.txt` (upstream's licence file: the copyright notices and the Apache-2.0 notice, with a link to the full text) |
| `krevon/server/static/weather/vendor/leaflet.js`, `leaflet.css`, `images/*` | Leaflet, © 2010–2023 Volodymyr Agafonkin, © 2010–2011 CloudMade | 1.9.4 | BSD-2-Clause | `krevon/server/static/weather/vendor/leaflet.LICENSE.txt` |
| `krevon/server/static/vendor/monaco-editor/` | Monaco Editor, © Microsoft Corporation. Used by the JSON editor on the station page. | 0.44.0 | MIT | `LICENSE` in that folder, and `ThirdPartyNotices.txt` for the code Monaco itself includes |
| `krevon/server/static/vendor/monaco-editor/vs/base/browser/ui/codicons/codicon/codicon.ttf` | Codicons icon font, © Microsoft Corporation, from Microsoft's vscode-codicons. Part of the Monaco package. | as shipped in Monaco 0.44.0 (the font says 1.10) | CC-BY-4.0 | `LICENSE` in the same folder |
| `krevon/server/static/vendor/tabler-icons/` | Tabler Icons web font, © 2020–2024 Paweł Kuna. Used by the on-TV TV Shows pages. | 3.7.0 | MIT | `LICENSE` in that folder |

The licence texts were taken from each project's own repository, at the tag
of the version shipped.

The Monaco and Tabler files come from the npm packages `monaco-editor@0.44.0`
and `@tabler/icons-webfont@3.7.0`, unchanged, and each was checked against
the checksum the npm registry publishes. Only part of each package is
shipped:

- Monaco: the `min/vs` loader, the editor core with its English text, the
  JSON language and the two web workers it needs, and the editor's icon font
  (`codicon.ttf`). The other languages and the translations are left out.
- Tabler Icons: the font file `tabler-icons.woff2`. The stylesheet next to
  it, `tabler-icons-subset.css`, is a cut-down copy of the package's
  stylesheet that names only the icons Krevon uses.

About the icon font: the vscode-codicons repository puts its icons under
CC-BY-4.0 and its code under MIT. The font is made from the icons. Monaco's
own `ThirdPartyNotices.txt` does not mention it; Visual Studio Code's notices
list it as "MIT and Creative Commons Attribution 4.0". CC-BY-4.0 asks for
credit and a pointer to the licence: this entry, the licence file next to the
font and the About page are that credit. The font is shipped unchanged. The
licence file ends with a credit of its own, for the Git logo by Jason Long
(CC-BY-3.0), which is one of the icons.

### Fonts

| File | Font | Licence | Licence text in the repository |
|---|---|---|---|
| `krevon/server/static/fonts/InterVariable.woff2` | Inter (variable), © 2016 The Inter Project Authors. The file names itself "Inter Variable", foundry RSMS. | OFL-1.1 | `krevon/server/static/fonts/Inter-LICENSE.txt` |
| `krevon/assets/fonts/Jost-variable.ttf` | Jost*, version 3.710, © 2020 The Jost Project Authors | OFL-1.1 | The font file carries the copyright line and the licence statement. `krevon/assets/fonts/FONTS_LICENSE.md` names the licence and links to the text. |
| `krevon/assets/fonts/JosefinSans-variable.ttf` | Josefin Sans, version 2.001, © 2010 The Josefin Sans Project Authors, with Reserved Font Name "Josefin Sans" | OFL-1.1 | As above |

OFL-1.1 is the SIL Open Font License 1.1.

The player and the image-drawing code also use DejaVu fonts when the
operating system provides them. They are not in this repository. In the
master's image they come from Debian's `fonts-dejavu-core` package (Bitstream
Vera licence; the DejaVu changes are in the public domain).

### Map data

| Files | Source | Licence |
|---|---|---|
| `krevon/server/static/weather/geo/countries.geojson`, `admin1.geojson`, `cities.geojson` | Natural Earth | Public domain |

### Images, audio and video

These files ship with Krevon. Each was made for Krevon, by its author or by
Krevon's own code, as its row says, and is part of Krevon: it may be passed
on with Krevon under the MPL-2.0, like the code. The last column is what the
file itself says.

Default content, copied into `runtime/` by `install.sh` and by the image's
start script:

| File | Size | Used for | What the file says |
|---|---|---|---|
| `runtime/standby.png` | 1.2 MB | Default stand-by image of a station ("Please stand by"), made for Krevon (2026-11-28) by `krevon/screens_render.py` with Pillow, the bundled Inter font (OFL-1.1, `krevon/server/static/fonts/Inter-LICENSE.txt`) and Krevon's own icon | PNG, 1920×1080. |
| `runtime/brb.png` | 5 KB | Default filler at the end of a slot: a plain black frame, made for Krevon (2026-11-28) | PNG, 1402×1122, all black. |
| `runtime/off_air_pattern.mp4` | 10.1 MB | Default off-air loop of a station ("Off the air"), made for Krevon (2026-11-28) by `krevon/screens_render.py` like the stand-by image, encoded with FFmpeg | 3:00, H.264 1920×1080, silent sound track. |
| `runtime/signoff.mp4` | 1.6 MB | Default sign-off of a station ("That's all for tonight"), made the same way | 0:20, H.264 1920×1080, silent sound track. |
| `runtime/guide_audio/jazz0.mp3` | 4.9 MB | Default music of the guide channel and of "coming up" bumpers, made for Krevon by its author (2026-11-28), cut to a seamless loop and turned down to −23 LUFS | 2:34, MP3 256 kb/s, no tags. |

Served by the master:

| File | Size | Used for | What the file says |
|---|---|---|---|
| `krevon/server/static/weather/weather_station_loop.mp3` | 7.6 MB | Music of the weather channel, made for Krevon by its author (2026-05-12) | 4:00, MP3, no tags. |
| `krevon/server/static/ppv/music/ppv_theme.mp3` | 5.2 MB | Music of the PPV channel (`ppv/music_playlist.json`), made for Krevon by its author (2026-11-28), cut to a seamless loop at −14 LUFS | 2:42, MP3 256 kb/s, no tags. |
| `krevon/server/static/krevon_logo.png` | 250 KB | Krevon's logo in the portal | PNG, 1010×310. No metadata. |
| `krevon/server/static/img/krevon_icon.png` | 220 KB | Krevon's icon on the Guide channel's card when nothing is on | PNG, 384×384, scaled from the Mac app's own icon. No metadata. |
| `krevon/server/static/img/remote-icon-180.png` | 53 KB | The phone remote's home-screen icon (iPhone) | PNG, 180×180: `img/krevon_icon.png` scaled down. |
| `krevon/server/static/img/remote-icon-192.png` | 60 KB | The phone remote's home-screen icon (Android) | PNG, 192×192: `img/krevon_icon.png` scaled down. |
| `krevon/server/static/krevon_icon.png` | 147 KB | Krevon's icon on the generated on-TV screens (Station ID, Off-air, Stand-by) | PNG, 320×320: Krevon's own app icon (the Mac player's), scaled down. |
| `krevon/server/static/favicon.ico` | 15 KB | Krevon's icon in the browser tab | Icon, 16, 32 and 48 pixels. |
| `krevon/server/static/vendor/tmdb/tmdb_logo_blue_short.svg` | 2 KB | TMDB's logo on the About page, beside the TMDB notice | Its origin is known: TMDB's "Alt short (blue)" logo from themoviedb.org/about/logos-attribution, unchanged (the checksum is in `krevon/server/static/vendor/tmdb/LICENSE`). It is TMDB's trademark, not open source. It is there because TMDB's API terms require the logo; it may be passed on only as part of that attribution. See [Data sources](#data-sources). |

Other files:

| File | Size | Used for | What the file says |
|---|---|---|---|
| `remotes/sofabaton-u2-mapping.svg` | 9 KB | Button diagram in the remote-control instructions | A drawing made of shapes and text. |

The five images under `krevon/server/static/weather/vendor/images/` are part
of Leaflet and are covered above.

### Credits for ideas

`krevon/chapter_detector.py` states that its algorithm was inspired by the
same author's chapter-marker-thingy project and that no code was taken from
it.

## The master's Docker image: system packages

Installed by the `Dockerfile` with `apt-get`, on top of the base image. The
licences are those in each package's Debian copyright file, read in an image
built from the pinned base.

| Package | Licence | Used for |
|---|---|---|
| `python:3.12-slim` base image (Debian 13, CPython 3.12) | PSF-2.0 for CPython; Debian packages under their own licences | Everything |
| `ffmpeg` | GPL-2.0-or-later (Debian's build) | Probing, encoding, HLS segments, break detection |
| `mpv`, `libmpv2` | GPL-3.0-or-later for the packaged binaries (source: GPL-2.0-or-later and LGPL-2.1-or-later) | Decoding and encoding channels for browser streaming |
| `libpango-1.0-0`, `libpangoft2-1.0-0` | LGPL-2.0-or-later | Text layout for the PDF guide (WeasyPrint) |
| `tesseract-ocr`, `tesseract-ocr-eng` | Apache-2.0 | Text recognition of image-based subtitles |
| `mkvtoolnix` | GPL-2.0-or-later | Extracting subtitle tracks from `.mkv` files |
| `libmagic1` (on Debian 13 the package is `libmagic1t64`) | BSD-2-Clause | File type detection |

These packages bring their own dependencies, among them libx264 and libx265
(GPL-2.0-or-later), SDL 2 (Zlib) and the DejaVu fonts.

## The master's Docker image: Python packages

Every package in `install/constraints-headless.txt`, which pins the image.
The constraints file only fixes versions. What is installed depends on the
build:

- Every build installs `install/requirements-headless.txt` and its
  dependencies.
- A build with `KREVON_TRANSCRIPTS=cpu` adds
  `install/requirements-transcripts.txt` (faster-whisper and PyAV).
- A build with `KREVON_TRANSCRIPTS=gpu` also adds
  `install/requirements-transcripts-gpu.txt` (the NVIDIA libraries).

The default is `off`. The "Installed in" column was worked out from the
dependencies each installed package declares, starting from the three
requirements files.

| Package | Version | Licence | Installed in | Notes |
|---|---|---|---|---|
| annotated-doc | 0.0.5 | MIT | every build |  |
| annotated-types | 0.8.0 | MIT | every build |  |
| anyio | 4.15.1 | MIT | every build |  |
| appdirs | 1.4.4 | MIT | every build |  |
| astral | 3.2 | Apache-2.0 | every build |  |
| attrs | 26.1.0 | MIT | every build |  |
| av | 18.1.0 | BSD-3-Clause | `cpu` or `gpu` build | PyAV. The wheel includes FFmpeg libraries, libx264 and libx265. See the copyleft section. |
| babelfish | 0.6.1 | BSD-3-Clause | every build |  |
| brotli | 1.2.0 | MIT | every build |  |
| certifi | 2026.7.22 | MPL-2.0 | every build |  |
| cffi | 2.1.1 | MIT-0 | every build |  |
| chardet | 7.6.0 | 0BSD | every build | Versions before 7 were LGPL. The pinned version is a rewrite under 0BSD. |
| charset-normalizer | 3.5.2 | MIT | every build |  |
| cleanit | 0.5.1 | Apache-2.0 | every build |  |
| click | 8.5.0 | BSD-3-Clause | every build |  |
| cssselect2 | 0.10.1 | BSD-3-Clause | every build |  |
| ctranslate2 | 4.8.2 | MIT | `cpu` or `gpu` build | The wheel includes the GCC OpenMP runtime, libgomp (GPL-3.0-or-later WITH GCC-exception-3.1). The wheel has no licence file. |
| fastapi | 0.142.2 | MIT | every build |  |
| faster-whisper | 1.2.1 | MIT | `cpu` or `gpu` build |  |
| filelock | 4.0.10 | MIT | `cpu` or `gpu` build |  |
| flatbuffers | 25.12.19 | Apache-2.0 | `cpu` or `gpu` build |  |
| fonttools | 4.66.1 | MIT | every build |  |
| fsspec | 2026.9.0 | BSD-3-Clause | `cpu` or `gpu` build |  |
| h11 | 0.16.0 | MIT | every build |  |
| hf-xet | 1.6.0 | Apache-2.0 | `cpu` or `gpu` build |  |
| httpcore | 1.0.9 | BSD-3-Clause | `cpu` or `gpu` build |  |
| httpx | 0.28.1 | BSD-3-Clause | `cpu` or `gpu` build |  |
| huggingface_hub | 1.33.0 | Apache-2.0 | `cpu` or `gpu` build |  |
| idna | 3.20 | BSD-3-Clause | every build |  |
| ifaddr | 0.2.0 | MIT | every build |  |
| jsonschema | 4.26.0 | MIT | every build |  |
| jsonschema-specifications | 2025.9.1 | MIT | every build |  |
| mutagen | 1.48.1 | GPL-2.0-or-later | every build | See the copyleft section. |
| numpy | 2.5.3 | BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 | every build | The wheel includes OpenBLAS (BSD-3-Clause), libgfortran (GPL-3.0-or-later WITH GCC-exception-3.1) and libquadmath (LGPL-2.1-or-later). Listed in its licence file. |
| nvidia-cublas-cu12 | 12.9.2.10 | NVIDIA proprietary licence | `gpu` build only | Not open source. See the proprietary section. |
| nvidia-cuda-nvrtc-cu12 | 12.9.86 | NVIDIA proprietary licence | `gpu` build only | Not open source. See the proprietary section. |
| nvidia-cudnn-cu12 | 9.27.0.42 | NVIDIA proprietary licence | `gpu` build only | Not open source. See the proprietary section. |
| onnxruntime | 1.30.0 | MIT | `cpu` or `gpu` build |  |
| opencv-python | 5.0.0.93 | Apache-2.0 | every build | OpenCV. The wheel includes FFmpeg (LGPL-2.1-or-later build) and Qt 5 (LGPL-3.0) libraries. See the copyleft section. |
| opentelemetry-api | 1.45.0 | Apache-2.0 | every build | Asked for by `fastapi`. Not configured; sends nothing. |
| packaging | 26.3 | Apache-2.0 OR BSD-2-Clause | every build |  |
| pgsrip | 0.2.1 | MIT | every build |  |
| pillow | 11.3.0 | MIT-CMU (HPND) | every build | The wheel includes image and font libraries under permissive licences (FreeType under the FreeType Licence). Listed in its licence file. |
| protobuf | 7.36.2 | BSD-3-Clause | `cpu` or `gpu` build |  |
| pycparser | 3.0 | BSD-3-Clause | every build |  |
| pydantic | 2.13.5 | MIT | every build |  |
| pydantic_core | 2.46.5 | MIT | every build |  |
| pydyf | 0.12.1 | BSD-3-Clause | every build |  |
| pypdf | 6.19.0 | BSD-3-Clause | every build |  |
| pyphen | 0.18.1 | GPL-2.0-or-later OR LGPL-2.1-or-later OR MPL-1.1 | every build | Tri-licensed. See the copyleft section. |
| pysrt | 1.1.2 | GPL-3.0 | every build | The metadata says "GPLv3". The package has no licence file. See the copyleft section. |
| pytesseract | 0.3.13 | Apache-2.0 | every build |  |
| python-multipart | 0.0.32 | Apache-2.0 | every build |  |
| PyYAML | 6.0.3 | MIT | every build |  |
| rebulk | 6.0.1 | MIT | every build |  |
| referencing | 0.37.0 | MIT | every build |  |
| requests | 2.34.2 | Apache-2.0 | every build |  |
| rpds-py | 2026.9.1 | MIT | every build |  |
| starlette | 1.7.0 | BSD-3-Clause | every build |  |
| tinycss2 | 1.5.1 | BSD-3-Clause | every build |  |
| tinyhtml5 | 2.1.0 | MIT | every build |  |
| tokenizers | 0.23.2 | Apache-2.0 | `cpu` or `gpu` build |  |
| tqdm | 4.70.1 | MPL-2.0 AND MIT | every build |  |
| trakit | 0.4.0 | MIT | every build |  |
| typing-inspection | 0.4.4 | MIT | every build |  |
| typing_extensions | 4.16.0 | PSF-2.0 | every build |  |
| urllib3 | 2.8.0 | MIT | every build |  |
| uvicorn | 0.54.0 | BSD-3-Clause | every build |  |
| weasyprint | 70.0 | BSD-3-Clause | every build |  |
| webencodings | 0.6.1 | BSD-3-Clause | every build |  |
| yt-dlp | 2026.8.19 | Unlicense | every build |  |
| zeroconf | 0.151.5 | LGPL-2.1-or-later | every build | See the copyleft section. |
| zopfli | 0.4.3 | Apache-2.0 | every build |  |

## The Linux player: system packages

Installed by `install/system-deps.sh` with `apt-get`.

| Package | Licence | Used for |
|---|---|---|
| `python3-venv`, `python3-dev` | PSF-2.0 | The virtual environment; headers to build `evdev` |
| `build-essential` | GPL-3.0-or-later and others | Compiling `evdev` |
| `libxcb-cursor0` | MIT (X11) | Needed by Qt's X11 platform plugin |
| `mpv` | GPL-3.0-or-later for the packaged binaries (Debian 13 and Ubuntu 24.04) | Brings libmpv, which the player loads for video |
| `avahi-utils` | LGPL-2.1-or-later | `avahi-browse`, used by the on-TV settings menu to find Krevon servers |

Also used on the player, but not named in the script: **SDL 2**
(`libSDL2-2.0.so.0`, Zlib licence). The player loads it at run time for
gamepads and emulator sound. It normally arrives as a dependency of the `mpv`
package. The same goes for **libmpv** itself and for the DejaVu fonts.

## The Linux player: Python packages

`install.sh` and `install/update.sh` install exactly the versions pinned in
`install/requirements.txt`. The table follows that file. The player's
packages are not in the master's image, so the licences are those the Python
Package Index publishes for each pinned version.

| Package | Version | Licence | Notes |
|---|---|---|---|
| annotated-doc | 0.0.5 | MIT |  |
| annotated-types | 0.8.0 | MIT |  |
| anyio | 4.15.1 | MIT |  |
| astral | 3.2 | Apache-2.0 |  |
| attrs | 26.1.0 | MIT |  |
| certifi | 2026.11.20 | MPL-2.0 |  |
| charset-normalizer | 3.5.3 | MIT |  |
| click | 8.5.0 | BSD-3-Clause |  |
| evdev | 1.9.3 | BSD-3-Clause | Source only. Compiled on the player. |
| exceptiongroup | 1.3.0 | MIT |  |
| fastapi | 0.142.2 | MIT |  |
| h11 | 0.16.0 | MIT |  |
| idna | 3.20 | BSD-3-Clause |  |
| ifaddr | 0.2.0 | MIT |  |
| jsonschema | 4.26.0 | MIT |  |
| jsonschema-specifications | 2025.9.1 | MIT |  |
| mutagen | 1.48.1 | GPL-2.0-or-later | See the copyleft section. |
| opentelemetry-api | 1.45.0 | Apache-2.0 | Asked for by `fastapi`. Not configured; sends nothing. |
| pillow | 11.3.0 | MIT-CMU (HPND) | The wheel includes image and font libraries under permissive licences (FreeType under the FreeType Licence). |
| pydantic | 2.13.5 | MIT |  |
| pydantic-core | 2.46.5 | MIT |  |
| pyside6 | 6.11.0 | LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only, or a commercial Qt licence | Qt for Python. See the copyleft section. |
| pyside6-addons | 6.11.0 | as PySide6 | Includes Qt WebEngine, which embeds Chromium (BSD-3-Clause and many other licences). |
| pyside6-essentials | 6.11.0 | as PySide6 |  |
| python-mpv | 1.0.8 | GPL-2.0-or-later OR LGPL-2.1-or-later | Binding for libmpv. See the copyleft section. |
| qrcode | 8.2 | BSD-3-Clause |  |
| referencing | 0.37.0 | MIT |  |
| requests | 2.34.2 | Apache-2.0 |  |
| rpds-py | 2026.9.1 | MIT | 0.30.0 on Python 3.10, which the newer release does not support. |
| shiboken6 | 6.11.0 | as PySide6 |  |
| sniffio | 1.3.1 | MIT OR Apache-2.0 |  |
| sqlean.py | 3.54.1.0 | Zlib | Has its own copy of SQLite (public domain) and the sqlean extensions (MIT) built in. Used only to write the changed pages of a sync. |
| starlette | 1.7.0 | BSD-3-Clause |  |
| typing-extensions | 4.16.0 | PSF-2.0 |  |
| typing-inspection | 0.4.4 | MIT |  |
| urllib3 | 2.8.0 | MIT |  |
| uvicorn | 0.54.0 | BSD-3-Clause |  |
| zeroconf | 0.151.5 | LGPL-2.1-or-later | See the copyleft section. |

Eight packages that these depend on are not listed in `requirements.txt`.
pip installs them too, at whatever version is current: `attrs`,
`charset-normalizer`, `ifaddr`, `jsonschema-specifications`, `referencing`,
`rpds-py` and `urllib3` (all MIT) and `certifi` (MPL-2.0).

## The Mac and Windows server apps: extra Python packages

From `install/requirements-native.txt`, installed by the server apps on
top of the Docker image's packages above.

| Package | Version | Licence | Notes |
|---|---|---|---|
| psutil | 7.2.2 | BSD-3-Clause |  |
| tzdata | 2026.6 | Apache-2.0 |  |
| tzlocal | 5.4.5 | MIT |  |

## The Windows server app: Pango for the printed Guide

WeasyPrint, which makes the printed Guide PDF, needs Pango and the
libraries Pango loads. The Windows server app carries their DLLs in its
`libs` folder, from MSYS2's ucrt64 packages (pinned with checksums in
`windows/server/versions.txt`), with each package's licence files in
`libs\licenses`. They are loaded into the server process at run time.
Only the DLLs WeasyPrint needs are included. The source code of each
package is on MSYS2's site, in the matching version.

| Package | Version | Licence | DLLs |
|---|---|---|---|
| pango | 1.58.2 | LGPL-2.1 | libpango-1.0-0, libpangoft2-1.0-0 |
| glib2 | 2.90.2 | LGPL-2.1-or-later | libglib-2.0-0, libgobject-2.0-0, libgio-2.0-0, libgmodule-2.0-0 |
| harfbuzz | 15.2.0 | MIT | libharfbuzz-0, libharfbuzz-subset-0 |
| fribidi | 1.0.18 | LGPL-2.1-or-later | libfribidi-0 |
| fontconfig | 2.18.4 | Fontconfig licence (MIT-style) | libfontconfig-1 |
| freetype | 2.15.0 | FTL or GPL-2.0-or-later | libfreetype-6 |
| libthai | 0.1.30 | LGPL-2.1-or-later | libthai-0 |
| libdatrie | 0.2.14 | LGPL-2.1-or-later | libdatrie-1 |
| gettext-runtime | 1.0 | LGPL-2.1-or-later (libintl) | libintl-8 |
| libiconv | 1.19.1 | LGPL-2.1-or-later | libiconv-2 |
| libffi | 3.8.2 | MIT | libffi-8 |
| pcre2 | 10.49 | BSD-3-Clause | libpcre2-8-0 |
| zlib | 1.4 | Zlib | zlib1, libz-1 |
| brotli | 1.2.1 | MIT | libbrotlidec, libbrotlicommon |
| bzip2 | 1.0.8 | bzip2 licence (BSD-style) | libbz2-1 |
| libpng | 1.6.59 | libpng licence | libpng16-16 |
| graphite2 | 1.3.15 | LGPL-2.1-or-later | libgraphite2 |
| expat | 2.11.0 | MIT | libexpat-1 |
| libgcc | 16.2.0 | GPL-3.0-or-later with the GCC Runtime Library Exception | libgcc_s_seh-1 |
| libstdc++ | 16.2.0 | GPL-3.0-or-later with the GCC Runtime Library Exception | libstdc++-6 |
| libwinpthread | 14.0.0 | MIT and BSD-3-Clause | libwinpthread-1 |

The LGPL libraries are loaded as separate DLLs and can be replaced with
other builds of the same version line. The GCC runtime libraries are
covered by the runtime exception, which lets them be used by software
under any licence.

## Windows: FFmpeg and mpv

The Windows server app carries `ffmpeg.exe`, `ffprobe.exe`, `mpv.exe` (for
the Live TV broadcast) and FFmpeg's DLLs in `tools`; the Windows player
carries `libmpv-2.dll` and the same FFmpeg DLLs. All of them are Krevon's
own builds (2026-12-03), made on Linux and pinned with checksums in
`windows/server/versions.txt`:

- FFmpeg 9.1 (n9.1-7-gb19b76de55), from BtbN's FFmpeg-Builds recipe at
  `autobuild-2026-11-30-12-45`, win64 gpl-shared, without the DVD
  libraries (`windows/server/ffmpeg-build.sh`). Configured with
  `--enable-gpl --enable-version3`, so the build is under the GPL-3.0; it
  includes x264, x265, Chromaprint, libass, libplacebo and the other
  libraries that recipe enables.
- mpv 0.42.0, built against that FFmpeg (`windows/server/mpv-build.sh`),
  with libass, libplacebo, shaderc, SPIRV-Cross, the Vulkan loader, lcms2,
  zimg, Rubber Band, SDL2 and libcurl from the same build linked in. Lua,
  JavaScript and DVD and CD reading are left out. Linked with the GPL-3.0
  FFmpeg, it is under the GPL-3.0 too.

Their licence texts ship beside them (`FFmpeg-LICENSE.txt`,
`mpv-LICENSE.txt`). The complete corresponding source, including every
library at its pinned commit and both build scripts, is
`Krevon-Server-<version>-windows-source.tar`
(`windows/server/collect-sources.sh`), published with each release; it
covers the Windows player's copies too.

## The Windows server app: Tesseract for picture subtitles

Reading picture subtitles (Blu-ray PGS tracks) into text needs Tesseract.
The Windows server app carries `tesseract.exe`, Tesseract's fast English
model (`eng.traineddata` from tesseract-ocr/tessdata_fast 4.1.0, Apache-2.0)
in `libs\tessdata`, and the DLLs `tesseract.exe` loads, in the same `libs`
folder as Pango's, from MSYS2's ucrt64 packages (pinned with checksums in
`windows/server/versions.txt`). The DLLs Pango's packages already bring
(the GCC runtime, libpng, zlib, bzip2, brotli, libiconv, libintl) are
shipped once. Each package's licence files are in `libs\licenses`; giflib,
lz4 and libidn2's packages carry none, so their upstream texts are kept in
`windows/server/licenses` and shipped there too. `tesseract.exe` runs as a
program of its own; nothing is linked into Krevon. The source code of each
package is on MSYS2's site, in the matching version.

| Package | Version | Licence | DLLs |
|---|---|---|---|
| tesseract-ocr | 5.5.5 | Apache-2.0 | tesseract.exe, libtesseract-5.5 |
| leptonica | 1.87.0 | BSD-2-Clause | libleptonica-6 |
| libtiff | 4.7.2 | MIT (libtiff licence) | libtiff-6 |
| jbigkit | 2.1 | GPL-2.0 | libjbig-0 |
| libjpeg-turbo | 3.2.1 | IJG / BSD-3-Clause / Zlib | libjpeg-8 |
| libwebp | 1.6.0 | BSD-3-Clause | libwebp-7, libwebpmux-3, libsharpyuv-0 |
| openjpeg2 | 2.5.4 | BSD-2-Clause | libopenjp2-7 |
| giflib | 6.1.3 | MIT | libgif-7 |
| lerc | 4.1.1 | Apache-2.0 | libLerc |
| libdeflate | 1.26 | MIT | libdeflate |
| xz | 5.8.4 | 0BSD (liblzma) | liblzma-5 |
| zstd | 1.6.0 | BSD-3-Clause or GPL-2.0-or-later | libzstd |
| libarchive | 3.8.11 | BSD-2-Clause | libarchive-13 |
| libb2 | 0.98.1 | CC0-1.0 | libb2-1 |
| lz4 | 1.11.1 | BSD-2-Clause (the library) | liblz4 |
| curl | 8.23.0 | curl licence (MIT-style) | libcurl-4 |
| openssl | 4.1.0 | Apache-2.0 | libcrypto-4-x64, libssl-4-x64 |
| libssh2 | 1.11.1 | BSD-3-Clause | libssh2-1 |
| nghttp2 | 1.71.0 | MIT | libnghttp2-14 |
| nghttp3 | 1.19.0 | MIT | libnghttp3-9 |
| ngtcp2 | 1.26.0 | MIT | libngtcp2-16, libngtcp2_crypto_ossl-0 |
| libidn2 | 2.3.8 | LGPL-3.0-or-later or GPL-2.0-or-later | libidn2-0 |
| libpsl | 0.21.5 | MIT | libpsl-5 |
| libunistring | 1.5 | LGPL-3.0-or-later or GPL-3.0-or-later | libunistring-5 |
| libgomp | 16.2.0 | GPL-3.0-or-later with the GCC Runtime Library Exception | libgomp-1 |

jbigkit's `libjbig` is GPL-2.0: libtiff loads it, as in the Docker image's
Debian packages. It is part of the separate `tesseract.exe` program, whose
source is available from MSYS2 as above; it does not make Krevon's own code
GPL. The LGPL libraries are separate DLLs and can be replaced with other
builds of the same version line.

The Python side is the Docker image's (pgsrip, pytesseract, babelfish,
cleanit, click, pysrt, trakit; see above), except that OpenCV is
`opencv-python-headless` 5.0.0.93 (Apache-2.0), the same OpenCV without its
windowing parts: its wheel includes FFmpeg built as LGPL-2.1-or-later, and
no Qt. pgsrip is installed without the `opencv-python` it names.

The Windows server app also makes Whisper transcripts, on the CPU, with
the Docker image's transcripts packages (faster-whisper 1.2.1, ctranslate2
4.8.2, onnxruntime 1.30.0, tokenizers, huggingface_hub, av 18.1.0; see the
image's Python packages above) and none of the NVIDIA libraries. The model
is not shipped: the server downloads it from Hugging Face into its data
folder the first time it transcribes (see "Downloaded on demand by the
user").

## The Mac server app: Pango for the printed Guide

The Mac server app carries the same libraries for WeasyPrint, built from
the upstream release tarballs (pinned with checksums in krevon-apple's
`Server/pango-versions.txt`, built by `Server/build-pango.sh`) for both
Apple silicon and Intel, in `Contents/Resources/tools/pango/lib`. They are
loaded into the server process at run time. libffi, expat, iconv and zlib
are macOS's own. Their source code is the upstream tarballs listed
there, unchanged.

| Package | Version | Licence | Libraries |
|---|---|---|---|
| pango | 1.58.2 | LGPL-2.1-or-later | libpango-1.0, libpangoft2-1.0 |
| glib | 2.90.2 | LGPL-2.1-or-later | libglib-2.0, libgobject-2.0, libgio-2.0, libgmodule-2.0 |
| harfbuzz | 15.2.0 | MIT | libharfbuzz, libharfbuzz-subset |
| fribidi | 1.0.18 | LGPL-2.1-or-later | libfribidi |
| fontconfig | 2.18.4 | Fontconfig licence (MIT-style) | libfontconfig |
| freetype | 2.15.0 | FTL or GPL-2.0-or-later | libfreetype |
| pcre2 | 10.49 | BSD-3-Clause | libpcre2-8 |
| proxy-libintl | 0.5 | LGPL-2.0-or-later | libintl (glib's stand-in for gettext) |

The LGPL libraries are loaded as separate libraries and can be replaced
with other builds of the same version line.

## The Mac server app: Tesseract, OpenCV and Whisper

The Mac server app comes in two builds, one for Apple silicon and one for
Intel Macs, each holding only that architecture's code, with the same
components.

For picture subtitles it carries Tesseract and what it needs, built from
upstream release archives (pinned with checksums in krevon-apple's
`Server/tesseract-versions.txt`, built by `Server/build-tesseract.sh`):
`tesseract` in `Contents/Resources/tools/bin`, its libraries in
`tools/lib`, and its English model in `tools/share/tessdata`. zlib is
macOS's own. Their source code is the archives listed there, unchanged.

| Package | Version | Licence | Files |
|---|---|---|---|
| tesseract | 5.5.5 | Apache-2.0 | tesseract, libtesseract |
| leptonica | 1.87.0 | BSD-2-Clause (Leptonica licence) | libleptonica |
| libpng | 1.6.59 | libpng licence (PNG Reference Library License v2) | libpng16 |
| tessdata_fast `eng.traineddata` | commit 87416418 | Apache-2.0 | the English model |

pgsrip reads the subtitle pictures with OpenCV 5.0.0 (Apache-2.0), the
version the Docker image's `opencv-python` is pinned to, built from the
release's source archive with only its core, imgproc and imgcodecs (PNG)
modules into one Python module, with OpenCV's own copy of libpng 1.6.57
inside (no FFmpeg, no codecs). pgsrip is installed without the
`opencv-python` it names. The other Python packages are the Docker image's
(pgsrip, pytesseract, babelfish, cleanit, click, pysrt, trakit; see above).

It also makes Whisper transcripts, on the CPU, with the Docker image's
transcripts packages (faster-whisper 1.2.1, ctranslate2 4.8.2, tokenizers,
huggingface_hub, onnxruntime, av 18.1.0; see above). The Intel build holds
onnxruntime at 1.23.2 (MIT): later releases have no Intel Mac wheel.
sympy and mpmath are left out (ONNX Runtime names them, but only its model
tools use them). On Intel, the ctranslate2 wheel includes Intel's OpenMP
runtime (`libiomp5`, under Intel's licence for redistribution) and Intel
oneDNN (Apache-2.0); on Apple silicon it uses macOS's Accelerate. The av
wheel's FFmpeg libraries include libx264 and libx265 (GPL-2.0-or-later),
as in the image (see the copyleft section). The model is not shipped: the
server downloads it from Hugging Face into its data folder the first time
it transcribes (see "Downloaded on demand by the user").

## The Mac player

The Mac player (`mac/`) bundles an LGPL-2.1-or-later build of mpv (libmpv)
and FFmpeg, with the libraries they need, as dynamic libraries inside the
app. Its own notice lists each one with its version, licence and source:
[`mac/Player/KrevonPlayer/Licenses/THIRD_PARTY_NOTICES.txt`](mac/Player/KrevonPlayer/Licenses/THIRD_PARTY_NOTICES.txt).
The licence texts are beside it in the same folder.

## Development only

From `install/requirements-dev.txt`. Not part of an install.

| Package | Version | Licence | Notes |
|---|---|---|---|
| colorama | 0.4.6 | BSD-3-Clause |  |
| httpcore | 1.0.9 | BSD-3-Clause |  |
| httpx | 0.28.1 | BSD-3-Clause |  |
| iniconfig | 2.1.0 | MIT |  |
| numpy | 2.2.6 | BSD-3-Clause | 2.5.3 on Python 3.12 and later, as in the server image |
| packaging | 25.0 | Apache-2.0 OR BSD-2-Clause |  |
| pluggy | 1.5.0 | MIT |  |
| pytest | 8.3.5 | MIT |  |

## Downloaded on demand by the user

Krevon does not ship these. It downloads them, or you install them, only when
you use the feature.

### Speech models

In an image built with transcripts, the first transcription downloads a
Whisper model from Hugging Face into `runtime/whisper-models/`. Krevon asks
`faster-whisper` for the model by its short name, and `faster-whisper` 1.2.1
turns that into a repository:

| Model | Repository on Hugging Face | Licence on the model card |
|---|---|---|
| `large-v3-turbo` (the default) | `mobiuslabsgmbh/faster-whisper-large-v3-turbo`, which Hugging Face now serves as `dropbox-dash/faster-whisper-large-v3-turbo` | MIT |
| `large-v3` (for foreign-language shows) | `Systran/faster-whisper-large-v3` | MIT |

Both are conversions of OpenAI's Whisper models to the CTranslate2 format.
`faster-whisper` itself ships one more model inside its wheel: the Silero
voice-activity detector (MIT).

### Emulator cores

Neither the repository nor the image contains an emulator core. A player
gets one in two ways: you install your distribution's package, or you choose
the core in the on-TV settings menu and the player downloads it from
`https://buildbot.libretro.com/nightly/linux/x86_64/latest/` into
`~/.config/retroarch/cores`. The Windows player downloads from
`https://buildbot.libretro.com/nightly/windows/x86_64/latest/`, and the Mac
player from `https://buildbot.libretro.com/nightly/apple/osx/arm64/latest/`
(Apple silicon) or `https://buildbot.libretro.com/nightly/apple/osx/x86_64/latest/`
(Intel). Either way the core is loaded into the player
process. The licences below are those of the licence file in each core's
repository under `github.com/libretro`.

| Core | System | Licence |
|---|---|---|
| Nestopia | NES | GPL-2.0 |
| bsnes-mercury (performance) | SNES | GPL-3.0 |
| PicoDrive | Genesis / Mega Drive | Its own licence, which allows non-commercial use only. Redistribution "may not be sold", and the core may not be used in a commercial product or activity. Changed versions must come with complete source. The libretro project files it under "MAME". It is not an open-source licence. |
| mGBA | Game Boy Advance | MPL-2.0 |
| Gambatte | Game Boy / Color | GPL-2.0 |
| Mupen64Plus-Next | Nintendo 64 | GPL-2.0. It bundles video plugins that carry their own notices. |
| PCSX ReARMed | PlayStation | GPL-2.0 |

If you sell or hand on a player with cores installed, you are distributing
them, and PicoDrive's terms do not allow that for money.

### Other

| Component | Licence | When |
|---|---|---|
| Ollama and the language model you choose | Ollama: MIT. Models: each has its own licence. | Installed and run by you |
| Game ROMs, console BIOS files, and all media | Yours to source lawfully | Never shipped |

## Data sources

Krevon fetches data from these services at run time. Each has terms of use
that apply to you as the operator. See [PRIVACY.md](PRIVACY.md) for when each
is contacted. "Credit" says where Krevon shows what the service asks for.

| Service | Terms to note | Credit |
|---|---|---|
| TMDB | Needs your own API key. TMDB's [API Terms of Use](https://www.themoviedb.org/api-terms-of-use) (as last updated on October 20, 2023) are an agreement between TMDB and the person whose key it is. The free licence "does not permit any commercial use"; anything commercial needs a written agreement with TMDB. Section 3 asks an application to mark its use with the TMDB logo, less prominent than its own marks, and to carry the notice "This product uses TMDB and the TMDB APIs but is not endorsed, certified, or otherwise approved by TMDB." Section 1.C says not to keep what was fetched for longer than 6 months, and not to use TMDB content "in connection with, including for training, a machine learning (ML) or artificial intelligence (AI) based Application"; what that covers is in the next column, under AI. If the licence ends, everything fetched must be deleted. | The About page carries the notice with TMDB's logo beside it, at text height; the API Keys page repeats the notice where the key is entered. The logo, `krevon/server/static/vendor/tmdb/tmdb_logo_blue_short.svg`, is TMDB's trademark: one of their approved files, unchanged, used only for this attribution. Six months: while a TMDB key is set, the master fetches stored details and artwork again once they are 150 days old (`tmdb_refresh` in the configuration), a few requests at a time. Without a key, or while TMDB cannot be reached, nothing is refreshed and nothing is removed: what was fetched stays until you remove it with **Remove TMDB details** on the API Keys page. Not covered by the refresh or by that button: rows you edited by hand, `.nfo` files and posters Krevon wrote next to your media, guides already exported, titles in schedules of past days (those are pruned after 45 days), and database backups you pinned. AI: nothing is trained, fine-tuned or evaluated on TMDB content. Two optional features, off until you set up a local language model, show it TMDB text while they work: commercial-break judging tells the model the show and episode title, and subtitle translation tells it the show's title and description. The model is your own, run through Ollama on a machine you choose, and it keeps nothing of what it is told. TMDB staff were asked on TMDB's own support forum whether passing API results to a language model at the time of use, with nothing trained, falls under section 1.C; the answer (Travis Bell, staff, 19 September 2026, [thread](https://www.themoviedb.org/talk/6aae9df18873121c28afbba4)) was that the wording is aimed at training, which is prohibited, and: "There is no issue if you are simply using an LLM." The reply also asks for TMDB to be attributed, which the About page does. That is a staff answer on the forum; the written terms have not been reworded. Anyone who would rather keep TMDB text away from the model can switch them off: break judging under **Server → Features**, subtitle translation with `"subtitle_translate": {"enabled": false}` in the configuration. The check of episode numbering compares TMDB's episode names with transcripts as plain text; no model reads them, and the speech model is given audio only. |
| TheTVDB | Needs your own key. People who see its metadata must see a credit with a link to thetvdb.com. | About page: "Metadata provided by TheTVDB", with the link and the request to contribute. |
| TVmaze | No key. Data under CC BY-SA 4.0: credit TVmaze as the source. | About page |
| Wikidata | No key. Data under CC0. | About page |
| MusicBrainz | No key. Core data (artists, releases, recordings, labels: what Krevon reads) under CC0. Its supplementary data is CC BY-NC-SA 3.0; Krevon does not request it. | About page |
| Cover Art Archive | No key. Images belong to their rights holders; the archive says to use them at your own risk. | About page |
| IGDB (Twitch) | Needs your own credentials. Free for non-commercial use under the Twitch Developer Service Agreement. | About page |
| IMVDb | Needs your own key. Credit is welcome, not required. The data may not be used to build another music-video database. | About page |
| Discogs | Needs your own token. API terms read 2026-12-02: their notice ("This application uses Discogs' API but is not affiliated with, sponsored or endorsed by Discogs...") is on the About page; Krevon takes only album and label names, which the terms say are CC0 data, and keeps a raw reply for six hours at most (`krevon/music_video_enricher.py`). The terms also ask for "Data provided by Discogs" next to data shown from it: the TV's music-video strap adds that line when its album or label came from Discogs (a TV cannot show the link the terms mention). | About page |
| OpenSubtitles | Needs your own OpenSubtitles account (a free one works). Terms of use for integrators read 2026-12-03 (last updated 13 October 2026): one API key per application, and an application must not make its users create one, so Krevon sends its own key (`APP_API_KEY` in `krevon/subtitle_fetch.py`; an owner may enter their own key instead) and each household signs in with its own account, whose quota the downloads count against; that is what a free key is for. On a free key the credit "Subtitles provided by OpenSubtitles.com", linked, must be shown where subtitles are searched or picked. Keeping a subtitle next to the user's own video is allowed with no time limit, and so is fetching automatically for one signed-in user's own library. Not allowed: serving one household's downloads to others, bulk downloading, and training a model on subtitles; Krevon does none of these. Machine translation of a downloaded subtitle for the user who downloaded it is allowed, if the translation is not served to anyone else; Krevon's translation runs on the owner's own model and stays on the owner's server. Access to the API is not a licence to the subtitles. Requests carry `User-Agent: Krevon v<version>`, as the API guide asks. | The credit, with its link, on the API Keys page, under **Fetch subtitles** in the library editor and in a show's **Media tools** menu; the About page lists the service. |
| Open-Meteo | No key. The free service is for non-commercial use, up to 10,000 requests a day. Data under CC BY 4.0: credit Open-Meteo with a link wherever the data is shown. | The weather channel shows "Data · Open-Meteo" on screen. The About page has the credit with the link. |
| US National Weather Service | No key. Open data, free for any use. Asks callers to identify themselves in the `User-Agent` header, which Krevon does. | About page |
| RainViewer | No key. For personal, educational and small community use; anything larger or commercial needs its agreement. Asks for a credit with a link to rainviewer.com. | The weather channel shows "Weather data by RainViewer" on screen, and the About page has the same credit with the link — the wording their API page asks for. |
| Natural Earth | Public domain. Bundled. | Weather channel and About page |
| Hugging Face | Hosts the speech models. Each model has its own licence: see above. | — |
| archive.org, and sites reached through yt-dlp | Each item and site has its own terms and rights. The Internet Archive's terms of use (read 2026-12-02) ask nothing of an application; they bind the person using the Archive: access for scholarship and research, use limited to non-infringing or fair use, and an item's declared licence where there is one. Krevon imports only items its owner names. | About page |
