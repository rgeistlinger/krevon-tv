# Privacy

Krevon runs on your own hardware. Your media, your library index, your watch
history and your accounts stay on your machines. This page lists every
connection the software can make to the outside, what is sent, and how to
stop it.

## No telemetry

Krevon has no telemetry, no analytics and no crash reporting. Nothing about
you, your library or your use of Krevon is sent to the Krevon maintainers.
Krevon does look for updates by itself, in two places. Each asks for files
and sends nothing else:

- **The master**, once a day at most, asks Krevon's release site whether a
  newer Krevon exists (it tells you in the portal and on the TVs; it never
  updates itself), and downloads new Mac and Windows player builds so that
  your Macs and Windows TVs can update from the master. Macs and Windows TVs
  only ever ask the master. Krevon's release site is
  https://downloads.krevon.tv (`install/release-source.conf`); empty that
  setting and none of this happens. See the master's table below.
- **A Linux TV** looks at the git repository it was installed from: once a
  few minutes after the player starts, and once a night between 3 and 5 AM
  by the TV's clock. When its master runs a newer version, the TV updates
  itself that night with `install/update.sh`, which also downloads Python
  packages from the Python Package Index. **Update automatically at night**
  under **Settings → Software Update** on the TV (or `"player_auto_update":
  false` in `main_config.json`) stops the update; the look at the repository
  still happens. See the Linux player's table below.

The weather services (Open-Meteo and the US National Weather Service) are
also on by default: the master asks them from the first paired TV (every TV
checks for severe-weather alerts) or the first visit to the Weather channel.

The server's script, `./krevon-server`, contacts one place, and only when you
run `install`, `update` or `verify`: the release location. That is the
download site in `install/release-source.conf` (https://downloads.krevon.tv)
or the folder or address you give with `--from`. It asks for the release's files
and sends nothing else; from a folder on a disk it uses no network at all.
The script never updates anything by itself (the master's daily look at
the release site is described above). If you build from source instead
(`--build`), Docker and git do the downloading: the base image from Docker
Hub, packages from Debian and the Python Package Index, and the code from
your git remote.

How this was checked: the Python code, JavaScript, HTML, QML and shell scripts
in `krevon/`, `krevon_player_qt.py`, `headless_server.py`, `install/`,
`install.sh` and `linux/` were searched for

```
telemetry, analytics, sentry, posthog, mixpanel, gtag(, google-analytics,
googletagmanager, segment.io, amplitude, datadog, bugsnag, rollbar,
crashlytics, "phone home", "usage stat", "update check", "check for update"
```

The matches were the update checks described above and in the tables below
(`krevon/mac_update_relay.py`, `krevon/windows_update_relay.py`,
`krevon/player_channel.py`, `krevon/server_update_check.py` and
`krevon/player_update.py`), and unrelated text:

- the CSS word `scrollbar`;
- a comment in `krevon/server/api/version.py` saying that clients may use the
  version number for update checks. The server itself makes no such request;
- a comment in `krevon/server/static/remote.html` about the "iPhone home
  screen";
- the word `telemetry` inside the Monaco editor, the third-party code editor
  that Krevon ships for the station page
  (`krevon/server/static/vendor/monaco-editor/`). Monaco has an internal
  logging interface of that name. In the build shipped here its one
  implementation is an empty function, so it records nothing and sends
  nothing.

In addition, every host name that appears in a URL in the code and in the
portal's pages was listed and traced to the feature that uses it. The tables
below are the result.

One package in the image's pinned package list, `opentelemetry-api`, has
"telemetry" in its name. It is an interface library that `fastapi` asks
for. Krevon does not configure it and no exporter is installed, so it
sends nothing.

## What stays inside your network

These are connections between your own machines:

- **Player to master.** Pairing, sync of the database and station configs,
  video streams, credit checks.
- **Master to players.** The master polls the players it knows, to show their
  status on the Clients page.
- **mDNS.** The master and the players announce themselves on the LAN as
  `_krevon._tcp`. Turn it off with `bonjour_enabled: false`.
- **Master to Ollama.** Only if you run a local LLM. By default the address is
  `127.0.0.1`, the same machine. If you point it at another machine,
  transcript excerpts are sent there. Break judging adds the show and
  episode title from the library; subtitle translation adds the show's
  title and description from the library and names heard in the dialogue.
  With a TMDB key in use, those titles and descriptions are TMDB's.

To work out its own LAN address (for the setup screen and for mDNS), the
software opens a UDP socket toward `8.8.8.8`. No packet is sent. The socket is
only used to read which local address the system would use.

## Connections made by the master

"Default" says whether the connection happens on a new install with no keys
entered.

| Service (host) | When | What is sent | Default | How to turn it off |
|---|---|---|---|---|
| **TMDB** (`api.themoviedb.org`) | During library scans and enrichment, when you look something up in the portal, and when stored details are fetched again before they are six months old (TMDB's limit; 150 days by default) | Your API key; show and movie titles and years taken from your file and folder names; TMDB IDs and season and episode numbers | Off. Needs a key. | Do not set a key, or remove it under **Server → API Keys**. `library_live_tmdb_enabled: false` stops lookups during scans only. `"tmdb_refresh": {"enabled": false}` stops the repeat fetch only. |
| **TMDB images** (`image.tmdb.org`) | A background task copies episode stills and show posters to the master, and fetches those copies again before they are six months old | The image paths | Off. Needs a key. | As above |
| **TVmaze** (`api.tvmaze.com`) | Daily genre classification; checking episode numbering against transcripts; matching episode files by title when you use that tool | Show names; TVDB or IMDb IDs of shows | **On.** No key. | Set `"genre_backfill": {"enabled": false}` and `"content_verify": {"enabled": false}` in `main_config.json`, and do not use the title-matching tool |
| **TheTVDB** (`api4.thetvdb.com`) | Matching episodes by title; filling in missing descriptions | Your API key; show names | Off. Needs a key. | Remove the key |
| **Wikidata** (`query.wikidata.org`) | Daily genre classification | TMDB IDs of your shows | **On**, for shows that have a TMDB ID | Set `"genre_backfill": {"enabled": false}` in `main_config.json` |
| **IGDB** (`id.twitch.tv`, `api.igdb.com`) | Looking up games for the Games pages | Your Twitch client ID and secret; game names taken from ROM file names | Off. Needs credentials. | Remove the credentials |
| **MusicBrainz** (`musicbrainz.org`) | After a library scan, for artists in your music library; for music videos | Artist names, album names, song titles | **On**, if you have music in the library | Not switchable on its own in this release. Without a music root there is nothing to look up. |
| **Cover Art Archive** (`coverartarchive.org`, falling back to `archive.org`) | When an album has no cover art | MusicBrainz release IDs | **On**, as above | As above |
| **IMVDb** (`imvdb.com`) | Music-video details, on stations with the info strap switched on | Your app key; artist and song names | Off. Needs a key and the station switch. | Remove the key |
| **Discogs** (`api.discogs.com`) | Same | Your token; artist and song names | Off. Needs a token and the station switch. | Remove the token |
| **OpenSubtitles** (`api.opensubtitles.com`, or the address their login returns) | Fetching subtitles for videos that have none | Your username and password, and Krevon's API key or your own; for each video: a hash made from the file's size and its first and last 64 KiB, TMDB IDs, season and episode numbers, or the title as a search text | Off | Leave it disabled under **Server → API Keys** |
| **Open-Meteo** (`api.open-meteo.com`) | When a weather snapshot is needed: when a TV or a browser shows the weather channel, and when a paired TV checks for severe-weather alerts (every TV does, by default). Also when the master starts, once you have saved a location. A snapshot is reused for 5 minutes. | The configured latitude and longitude, and units | **On**, from the first paired TV or the first visit to the weather channel. Until you save a location under **Server → Features**, a built-in one (Indianapolis) is used. Nothing is requested while the setup wizard is waiting, and nothing at start before a location is saved. | Not switchable on its own in this release |
| **Open-Meteo geocoding** (`geocoding-api.open-meteo.com`) | When an admin searches for a city on the Features page | The text typed | Only on use | Enter coordinates by hand instead |
| **US National Weather Service** (`api.weather.gov`) | With each weather snapshot | The configured latitude and longitude, rounded to 4 decimals | **On**, whenever Open-Meteo is asked (see the row above). Returns nothing outside the United States. | Not switchable on its own in this release. `weather_alert_enabled: false` only hides the popup on a TV. |
| **Hugging Face** (`huggingface.co`) | The first time a transcription model is needed | The model's repository name (listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)). The speech models are downloaded to `runtime/whisper-models/`. No audio or text is uploaded: transcription runs locally. | Off. A default build has no transcription packages. In an image built with `KREVON_TRANSCRIPTS=cpu` or `gpu` it is **on**. | Build without transcripts (the default), or switch transcripts off under **Server → Features** before the first run |
| **archive.org** | When an admin searches for or imports commercials in the Commercial Vault | The search text; identifiers and file names of the items you import. Krevon calls archive.org's public web API directly. | Only on use | Do not use the import |
| **Any video site, through yt-dlp** | When an admin imports commercials from a video or playlist URL | Whatever that site receives from a download client: the URL and your IP address | Only on use | Do not use the import |
| **Stream URLs you configure** | When a `streaming` station plays, or a `web` station loads a page | Whatever that site receives from a viewer | Only if you create such a station | Do not create one |
| **Krevon's release site** (https://downloads.krevon.tv, the address in `install/release-source.conf`) | Once a day at most, starting ten minutes after the master starts, and when an admin presses **Check now** under **Server → Features → Player updates**: the master asks whether a newer Krevon exists (`<site>/latest/manifest.json`, to tell you; nothing is installed), reads Krevon's signed list of newer player fixes (`<site>/players/channel.json`), and downloads the Mac and Windows player builds it offers its players (`<site>/mac/…`, `<site>/windows/…`) when it does not hold them yet. Never before setup is finished. Not while the master offers update files placed in `runtime/updates/` by hand. | Requests for those files, with a `User-Agent` naming Krevon and its version, and your IP address as the site sees it. Nothing about your library, your TVs or your use. | **On** (nothing is contacted if the address in `install/release-source.conf` is emptied) | Switch **Download this version's player updates** (and **Newer player fixes**) off on **Server → Features**, or set `"relay": false` in `"mac_updates"` and `"windows_updates"` in `main_config.json`. The check for a newer Krevon is not switchable on its own in this release. |

Requests to MusicBrainz, the Cover Art Archive, Open-Meteo, the National
Weather Service, Wikidata, IMVDb and Discogs carry a `User-Agent` header that
names Krevon and a project URL.

## Connections made by a Linux player

| Service (host) | When | What is sent | Default | How to turn it off |
|---|---|---|---|---|
| **Your master** | Always | See above | On | It is the point of the player |
| **libretro buildbot** (`buildbot.libretro.com`) | When you install an emulator core from the on-TV settings menu | The name of the core | Only on use | Do not install cores this way |
| **Sites loaded by web channels** | When the TV is tuned to a web channel | See the next section | Depends on the channel | |
| **Your git remote** (the repository the TV was installed from) | A few minutes after the player starts, and once a night between 3 and 5 AM: `git fetch` to see whether the master's version is there. Also when you run `install.sh` or `install/update.sh`, or press **Update now** in **Settings → Software Update** | What `git` sends when it downloads code | **On** | Not switchable on its own in this release. Turning off **Update automatically at night** stops the update but not the look. |
| **Your git remote and the Python Package Index** | When the TV updates itself at night (when its master runs a newer version), and when you run `install.sh` or `install/update.sh` | What `git` and `pip` send when they download code and packages | **On**, through the nightly update | Switch **Update automatically at night** off under **Settings → Software Update**, or set `"player_auto_update": false` in `main_config.json` |

Building the master's image likewise downloads the base image, Debian
packages and Python packages. That happens on the machine where you run the
build, when you run it.

The Mac player (in `mac/`) asks only its master for updates
(`/updates/appcast.xml`, with its pairing token), and the Windows player
only its master too (`/updates/windows/latest.json`). Neither contacts the
release site.

## Connections made by the browser or the TV's web view

The portal's pages and the on-TV pages are served by the master, and so is
everything they are built from: stylesheets, scripts, fonts, icons, the JSON
editor on the station page, the video player library and the weather map
outlines. Nothing is loaded from a CDN: before each release, every page is checked
for files loaded from another site.

Two kinds of live data cannot be shipped with Krevon. Pages fetch them
straight from the service. The request comes from the device showing the
page: your phone or computer, or the player box. That server sees the
device's IP address and normal browser headers. It does not receive your
library.

| Host | Loaded by | What | How to avoid it |
|---|---|---|---|
| `api.rainviewer.com` and the image host it names | The weather page (`/static/weather/`) | The list of radar frames, then radar map tiles for the area around your location | Do not tune to the weather channel |
| `image.tmdb.org` | Guide, show, movie and lineup pages | Movie posters and backdrops, season posters, and episode stills and show posters that have not been copied to the master yet | The master copies episode stills and show posters locally in the background. After that those are served from the master. The other images are loaded from TMDB each time. |

Links you click in the portal, for example to themoviedb.org, open that site
in your browser like any other link.

### What is kept from TMDB, and for how long

Titles, descriptions, air dates and genres from TMDB are stored in the
master's database, which the TVs copy. TMDB's answers are also saved in
`runtime/tmdb_cache/` and `runtime/.tmdb_cache/`, and episode stills and show
posters are copied to `runtime/episode_stills/` and `runtime/show_posters/`.
All of that stays on the master.

TMDB's terms allow an application to keep this for six months. While a TMDB
key is set, the master fetches it again once it is 150 days old, a few
requests at a time, and replaces what changed. If the key is removed, or TMDB
cannot be reached, nothing is refreshed and nothing is deleted: what was
fetched stays until you remove it with **Remove TMDB details** under
**Server → API Keys**. That button removes TMDB's details and artwork. It
does not touch media files, anything you typed or uploaded, or schedules.

## What Krevon stores

All of this is on the master's disk, under `runtime/` and `confs/`:

- The library index: titles, file paths, metadata, artwork.
- Schedules and what aired.
- Watch progress for on-demand playback, and PPV and game-rental history.
- Portal accounts: user names and salted password hashes. Sign-in sessions.
- Paired TVs: name, type, when paired, when last seen and last address.
- Transcripts of your media, if transcription is on.
- API keys, PINs and the OpenSubtitles API key and password, in
  `runtime/secrets.json`. They are not encrypted. The OpenSubtitles user name
  is in `confs/main_config.json`.
- Logs, which include client addresses and requested paths.

Nothing in this list is sent anywhere by Krevon. See
[SECURITY.md](SECURITY.md) for who on your network can read what.

## Remote access

If you put Krevon behind a tunnel or a reverse proxy, that service sees your
traffic. That is your choice of provider and is not part of Krevon. See
[SECURITY.md](SECURITY.md).
