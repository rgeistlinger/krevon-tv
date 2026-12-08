# Optional services

Krevon schedules and plays your media with nothing but the master and a
player. Everything on this page is optional. Each piece needs something
extra: an API key, an outside service, or hardware.

For what each outside service receives, see [PRIVACY.md](../PRIVACY.md).

Portal paths below are in the master's portal. **Server** is in the sidebar.
Its tabs are **Health**, **Users**, **Features**, **API Keys**, **Backups**
and **Logs**.

## Summary

| Feature | What it needs | Without it | Where to configure |
|---|---|---|---|
| Posters, episode titles, descriptions, genres | A free **TMDB** API key | Titles come from file names. No artwork or descriptions. | Setup wizard, or **Server → API Keys** |
| Better episode matching by title | A **TVDB** API key | Matching uses TMDB and TVmaze only | **Server → API Keys** |
| Game cover art and details | **IGDB** credentials (a Twitch developer app's Client ID and Client Secret) | Games are listed by file name, without art | Setup wizard, or **Server → API Keys** |
| Album and label on the music-video info strap | A **Discogs** personal access token | Album and label come from MusicBrainz only | **Server → API Keys** |
| Director and year on the music-video info strap | An **IMVDb** app key | No director. Other details from MusicBrainz. | **Server → API Keys** |
| Subtitle download | An **OpenSubtitles** account: user name and password (a free account works). Krevon brings its own API key. | No downloads. Off by default. | **Server → API Keys** |
| Speech-to-text transcripts | Docker: an image built with `KREVON_TRANSCRIPTS=gpu` (or `cpu`), an **NVIDIA GPU** strongly recommended. The Mac and Windows server apps: built in. | No transcripts, and none of the LLM features below | **Server → Features**, section **Local LLM** (Docker: `KREVON_TRANSCRIPTS` in `.env` first) |
| Commercial-break judging, subtitle translation, naming commercials | **Ollama** with a language model, on this computer or another one, plus transcripts | The tasks wait. Breaks are placed without the model's opinion. | **Server → Features**, section **Local LLM** |
| Hardware video encoding (**NVENC**) | An NVIDIA GPU passed into the container | Video is encoded on the CPU with libx264 | The NVIDIA GPU block in the Compose override file |
| Access from outside your home | A VPN, or a tunnel or reverse proxy with its own login | Krevon is reachable on your home network only | [SECURITY.md](../SECURITY.md); `trusted_hosts` |
| Weather data | Internet access. No key. | The weather channel has nothing to show | **Server → Features**, section **Weather** |
| Emulator cores for game rentals | Internet access on the player, once per core | Games cannot start | On-TV settings menu, **Emulator Cores** |
| Remote control | A SofaBaton U2 or a FLIRC USB receiver | Use the web remote | [install-player.md](install-player.md) |

Several data sources need no key and are used automatically: TVmaze,
MusicBrainz, the Cover Art Archive, Wikidata, Open-Meteo, the US National
Weather Service and RainViewer. They are listed in
[PRIVACY.md](../PRIVACY.md).

## API keys

All keys are entered on **Server → API Keys**. The page never shows a saved
key in full.

- TMDB, TVDB, IMVDb, Discogs and IGDB credentials, and the OpenSubtitles
  password (and API key, if you entered your own), are stored in
  `runtime/secrets.json`, readable only by the server's account.
- The OpenSubtitles user name, the on/off switch and the language list are
  stored in `confs/main_config.json` under `subtitles`.
- An environment variable overrides the saved key for TMDB
  (`KREVON_TMDB_API_KEY`), TVDB (`KREVON_TVDB_API_KEY`), IMVDb
  (`KREVON_IMVDB_API_KEY`) and Discogs (`KREVON_DISCOGS_TOKEN`).

### TMDB

The Movie Database supplies show, movie and episode metadata and images.

1. Create a free account at themoviedb.org and request an API key.
2. Paste the **API Key** (the short one, sometimes labelled "v3 auth"). Krevon
   sends it as the `api_key` request parameter.
3. Metadata fills in over the following library scans. To start one now,
   click **Update Library** under **Library Admin**.

With a key, the library scanner looks up movies during each scan, up to a
budget per scan (`library_live_tmdb_budget_per_scan`, default 25). A
background task copies TMDB images to the master so that the guide and show
pages keep working without internet.

**What you agree to.** The key is yours, and using it means you accept
TMDB's [API Terms of Use](https://www.themoviedb.org/api-terms-of-use).
The points that matter here:

- The free API is for non-commercial use. In TMDB's words, the licence
  "does not permit any commercial use"; that needs a written agreement with
  TMDB. Charging for access to a Krevon that shows TMDB content is their
  first example of a commercial use.
- An application must show TMDB's logo and the notice that it "uses TMDB and
  the TMDB APIs but is not endorsed, certified, or otherwise approved by
  TMDB". Krevon does, on the **About** page.
- What was fetched may be kept for six months at most. While a key is set,
  the master fetches stored details and artwork again once they are 150 days
  old: at most 20 requests every five minutes and 200 an hour, only while the
  master is not busy. A large library that is new to this takes a few days
  to go through. `tmdb_refresh` in the
  [configuration reference](config-reference.md) changes the numbers.
- TMDB's terms say its content may not be used "in connection with,
  including for training," a machine-learning application. Krevon
  trains nothing on it. Two optional Local LLM features show TMDB text to
  your own local language model while they work: break judging tells it
  the show and episode title, and subtitle translation tells it the show's
  title and description. TMDB staff have said on TMDB's support forum that
  the wording is aimed at training, and that using a language model is no
  issue as long as TMDB is credited
  ([thread](https://www.themoviedb.org/talk/6aae9df18873121c28afbba4),
  19 September 2026). Krevon credits TMDB on the About page. The written
  terms themselves have not been reworded, so if you would rather keep
  TMDB text away from the model, switch those features off: break judging
  with the **Language model (Ollama)** card under **Server → Features**,
  section **Local LLM**, subtitle translation with
  `"subtitle_translate": {"enabled": false}`. The check of episode
  numbering compares TMDB's episode names with transcripts as plain text;
  no model reads them.

**If you remove the key**, lookups stop and so does the refresh. What was
already fetched stays in your library, and after six months it is older than
TMDB's terms allow. To remove it, use **Remove TMDB details** on
**Server → API Keys**. It removes episode titles, descriptions, air dates,
posters and stills that came from TMDB. It keeps your media files, anything
you typed or uploaded yourself, the show a folder was matched to, and all
schedules. Four things it cannot reach: rows you edited by hand; `.nfo`
files and posters saved next to your media; stills copied before this
version, which Krevon cannot tell from your own uploads until the refresh
has checked them once; and a show's or movie's title, description or genres
where the saved TMDB answer to compare them with is gone. With a key still
set, Krevon fetches the details again on later scans.

### TVDB

A second source for matching episode files to episodes by title. Useful when
your files are named after TVDB's episode order. Used by the "match episodes
by title" tools on the show management pages.

### IGDB

IGDB is operated by Twitch. Register an application in the Twitch developer
console (any redirect URL works) and copy its Client ID and a Client Secret.
Enter both or neither.

### Discogs and IMVDb

Both feed the music-video info strap: the on-screen caption with artist, song,
album, label, year and director. The strap is a per-station switch (**Music
video info strap** in the station form). MusicBrainz, which needs no key, is
the fallback for both.

### OpenSubtitles

Downloads a subtitle file for a movie or episode that has none: no subtitle
file next to it and no text subtitle track inside it. The subtitle is saved
next to the video. Sign in with your own OpenSubtitles account: a free
account works, and its plan sets the daily download limit. Krevon brings its
own API key, so you need no key of your own; if you have one, you may enter
it instead. Choose the languages on the same page.

OpenSubtitles' terms let Krevon keep a downloaded subtitle next to your video
for good. Subtitles are written by OpenSubtitles' users; the service does
not license them to anyone, so they are for your own household's viewing.

Two subtitle features need no account: text recognition of image-based
subtitle tracks (PGS, as found on Blu-ray rips) with Tesseract, which runs on
the master by itself, and subtitles made from transcripts, which need a
transcripts build (below).

## Local LLM

Krevon can use two kinds of model, both running on your own computers.
Nothing is sent to an online service. Both are optional: scheduling, commercial
breaks, and intro, recap and credits detection work without them.

- **Whisper** listens to your library and writes down what is said: a
  transcript of each episode, movie and commercial.
- **A language model**, run by a free program called Ollama, reads those
  transcripts.

Every LLM feature needs the transcripts first:

| Feature | Needs | What it does |
|---|---|---|
| Episode check | Whisper | Compares what is said in an episode with TMDB's episode descriptions, and fixes episode titles and numbers it is sure of. |
| Subtitles from speech | Whisper | Makes a subtitle file from the transcript for a file that has no subtitles and none could be downloaded. |
| Recap detection from dialogue | Whisper | Finds "previously on" recaps by what is said, where sound matching alone missed them. |
| Commercial-break judging | Whisper and the language model | Reads the dialogue around each possible break and says whether it is an act break, a scene change or the middle of a scene. The scheduler avoids cuts in the middle of a scene. |
| Subtitle translation | Whisper and the language model | Writes English subtitles for episodes that are not in English. |
| Naming commercials | Whisper and the language model | Names the advertiser and product of each commercial, and spots clips that hold several ads. |

### Set it up on the Mac and Windows server apps

**1. Whisper is built in.** It is on unless you switch it off, and it starts
about five minutes after the server.

- The speech model (about 1.6 GB) is downloaded from Hugging Face the first
  time and kept in the server's data folder.
- It runs on the computer's processor. That is slow: a large library takes
  days, working through it in the background, and the computer stays busy
  meanwhile. A Mac with Apple silicon is the quickest of the two.
- To pause it, switch **Whisper Transcription** off under **Server →
  Features**, section **Local LLM**. Switch it back on later; it carries on
  where it stopped.

**2. Install Ollama** for the language model. It can run on the server's
computer or on another computer on your network that has more memory or a
better graphics card.

1. Download Ollama from [ollama.com](https://ollama.com) and install it. On a
   Mac it is an app; on Windows, an installer. It starts by itself.
2. Get the model. Open Terminal (Mac) or PowerShell (Windows) and run:

   ```sh
   ollama pull qwen2.5:14b-instruct-q4_K_M
   ```

   This downloads about 9 GB. The model needs about 12 GB of free memory to
   run, so use a computer with 16 GB or more. On a computer with 8 GB, use
   `qwen2.5:7b-instruct` instead (about 5 GB; its judgments are less
   reliable).
3. In Krevon, open **Server → Features**, section **Local LLM**:
   - If Ollama is on the server's own computer and you pulled the model
     above, leave both boxes empty: those are the defaults.
   - Otherwise enter the **Ollama address**, `http://<that computer's
     address>:11434`, and the **Model** you pulled.
   - Click **Test**. It says whether Ollama answers and whether the model is
     there. Then click **Save**.

**Ollama on another computer.** Ollama only accepts connections from its own
computer until you tell it otherwise:

- **Mac:** in Terminal run `launchctl setenv OLLAMA_HOST 0.0.0.0`, then quit
  Ollama from the menu bar and open it again.
- **Windows:** open **Settings → System → About → Advanced system settings →
  Environment Variables**, add a user variable `OLLAMA_HOST` with the value
  `0.0.0.0`, then quit Ollama from the taskbar and start it again.

Allow it through that computer's firewall if it asks.

### Set it up on a Docker server

**Whisper.** Transcription is **not installed** in the image by default. The
packages are large (several GB with the NVIDIA libraries), so they are left
out unless you ask for them when you build it. Without them the transcription
task idles and everything else works.

To install it, set the build option in `.env` and build the image from
source. A release's ready-built image is made without transcription, so this
needs Krevon's source (see
[install-master.md](install-master.md#install-by-building-from-source)):

| `.env` setting | What is installed | When to use it |
|---|---|---|
| `KREVON_TRANSCRIPTS=off` | Nothing (default) | No transcripts |
| `KREVON_TRANSCRIPTS=gpu` | faster-whisper and the NVIDIA libraries it uses | The master has an NVIDIA GPU |
| `KREVON_TRANSCRIPTS=cpu` | faster-whisper only | No GPU, and you accept that it is very slow |

```sh
./krevon-server install --build      # or: docker compose up -d --build
```

For `gpu` you also need the NVIDIA GPU block in the override file. See
[install-master.md](install-master.md#optional-nvidia-gpu). The task tries
the GPU first and falls back to the processor if the GPU cannot be used.

**The language model.** Install and start Ollama on the Docker host or on
another machine, pull the model there (`ollama pull
qwen2.5:14b-instruct-q4_K_M`), then set the address and model under **Server
→ Features**, section **Local LLM**, as above. Because the container uses host
networking, `http://127.0.0.1:11434` (the default) reaches an Ollama running
on the Docker host. The environment variables `KREVON_OLLAMA_URL` and
`KREVON_BREAK_JUDGE_MODEL` change the defaults.

### Details

- Whisper's model is `large-v3-turbo`. Shows that turn out not to be in
  English use `large-v3`. Transcripts are stored in `runtime/transcripts/`
  in the server's data folder.
- A switch under **Local LLM** takes effect within about 30 seconds; no
  restart is needed. The section also shows how many files are transcribed
  and waiting, and whether Ollama answers.
- The language model is told the show and episode title from the library
  (TMDB's when a TMDB key is in use) along with the transcript. For subtitle
  translation it is also told the show's description and the names said most
  often in the show, so names are spelled the same in every line. Naming
  commercials gets the commercial's transcript and nothing else. What TMDB's
  terms say about titles and descriptions reaching a model is under
  [TMDB](#tmdb) above.
- When transcription and the language model share one NVIDIA graphics card,
  Krevon takes turns between them and video encoding rather than running them
  at the same time.
- **If a job stands still.** The master checks every ten minutes how much each
  job has waiting and whether anything was finished. Work waiting with nothing
  finished for twelve hours is written to the log as a warning (repeated once
  a day while it lasts) and shown in red under **Local LLM**, with what holds
  the graphics card if that is known. A job you switched off, one with no
  speech model or no language model to use, and break judging while
  transcription still has work are not counted: those are waiting for a
  reason you already know.
- Settings are stored in `main_config.json` under `transcripts` and
  `break_judge`. See [config-reference.md](config-reference.md).

## NVENC

See [install-master.md](install-master.md#optional-nvidia-gpu). In short:
activate the NVIDIA GPU block in `docker-compose.override.yml`. It passes the
GPU into the container and sets `KREVON_VIDEO_ENCODER=h264_nvenc`. NVENC is
used for browser streams and for file conversion. If the encoder is not
available, Krevon uses libx264. The **Convert** tool preselects the GPU
encoder only when the server reports a working one.

On a **player**, hardware video *decoding* is a separate setting:
`player_hwdec` in that player's `main_config.json`. When the file has no
`player_hwdec`, a Windows TV decodes on the GPU (`auto-safe`) and a Linux TV
in software (`no`). `auto-safe` lets mpv use the GPU where it can; `no` turns
it off. See [config-reference.md](config-reference.md#player).

## Remote access

Krevon is built for a home network. Do not forward its port on your router.
[SECURITY.md](../SECURITY.md) explains the options: a mesh VPN, or a tunnel
or reverse proxy that requires its own login.

On the Krevon side:

- **Host names.** Krevon refuses requests addressed to a host name it does
  not know. IP addresses, single-word names and home-network names such as
  `something.local` work without setup. A tunnel or proxy name such as
  `tv.example.com` becomes trusted when an admin signs in at that address,
  when a paired TV uses it, or when you list it under `trusted_hosts` in
  `main_config.json`.
- **Proxied requests count as remote.** Anything that arrives through a proxy
  or tunnel never gets the "this is my home network" shortcuts. The setup
  wizard, for example, cannot be completed through a tunnel.
- **A player behind Cloudflare Access.** If a player reaches the master
  through a Cloudflare tunnel protected by a Cloudflare Access service-token
  policy, put the token in `runtime/cf_access.json` on that player:

  ```json
  {"client_id": "<service token id>", "client_secret": "<service token secret>"}
  ```

  The player then adds the two Cloudflare Access headers to every request to
  the master. Without the file, nothing is added.
- **HTTPS.** A sign-in that arrives over HTTPS gets a cookie that is only
  sent over HTTPS.
- **MP4 files start slowly away from home.** A TV or phone has to download an
  MP4's whole index before the first frame, and in many MP4s it is large (up
  to about 20 MB for an hour of video). On the home network that takes a
  moment; on a phone or a slow connection it can take half a minute. MKV
  files start quickly anywhere. See
  [A show or movie is slow to start away from home](troubleshooting.md#a-show-or-movie-is-slow-to-start-away-from-home).

## Weather

The weather channel needs internet access and no account.

| Data | Source | Fetched by |
|---|---|---|
| Forecast and current conditions | Open-Meteo | The master |
| City search on the Features page | Open-Meteo geocoding | The master |
| Severe-weather alerts (United States only) | US National Weather Service | The master |
| Radar images | RainViewer | The TV or browser showing the page |
| Map outlines and city names | Natural Earth, bundled with Krevon | Nothing is fetched |

Set the location under **Server → Features**, section **Weather**. Until you
do, the channel shows a built-in location (Indianapolis), and the master does
not fetch weather when it starts: the first visit to the channel then waits
a few seconds for the data.

A severe-weather alert for your location pops up on every TV, on any
channel. To switch that off on one TV, set `weather_alert_enabled` to `false`
in that player's `main_config.json`.
