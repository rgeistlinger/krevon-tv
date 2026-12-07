# Krevon

Krevon is a self-hosted "your own cable TV" system. A **master** server scans
your own media folder and schedules it into channels, with commercial breaks,
bumps (short station idents between programmes) and an on-screen guide. A
**player** app on each TV tunes those channels like a cable box: you flip
channels and something is already on. The master is a Python/FastAPI server
that runs in Docker, or as an app on a Mac or a Windows PC. This repository
contains the master and the Linux and Windows players; the Mac player and the
Mac server app are in its `mac/` folder.

## What you need

Required:

- **A computer for the master**, one of:
  - **a Mac or a Windows PC** with the Krevon Server app (macOS 15 or later,
    with downloads for Apple silicon and Intel; 64-bit Windows 10 or 11).
    See [docs/install-server-app.md](docs/install-server-app.md).
  - **a Docker host**: a Linux machine or NAS with a 64-bit processor,
    Intel/AMD (x86_64) or ARM (aarch64, such as a Raspberry Pi 5), and
    Docker and Docker Compose.
    One script, `./krevon-server`, installs, updates and checks it. The
    container uses host networking, which works on Linux only. The default
    browser-streaming settings are tuned for a 4-core, roughly 2 GHz CPU with
    no GPU.
- **A media folder** the Docker host can read: your shows, movies, and
  optionally commercials, bumps, music and game ROMs.
- **A TV box per screen**, one of:
  - **a Linux PC** running a Debian, Ubuntu or Linux Mint desktop in an X11
    session. The install scripts use `apt`. The player is tested on Linux
    Mint (Cinnamon, X11) on Intel mini PCs. Distributions without `apt` are
    not supported. See
    [Supported systems](docs/install-player.md#supported-systems).
  - **a Raspberry Pi 5** with Raspberry Pi OS "trixie" (64-bit) or newer:
    works, but not yet tested on a real board.
  - **a Mac** with macOS 15 or later (Apple silicon or Intel).
  - **a Windows PC** with 64-bit Windows 10 or 11. See
    [docs/install-windows-player.md](docs/install-windows-player.md).
- **A home network** that both can reach. Krevon is built for a trusted home
  LAN. Read [SECURITY.md](SECURITY.md) before you make it reachable from
  outside.

Optional. Krevon runs without any of these:

- An **NVIDIA GPU** in the master for hardware video encoding (NVENC) and fast
  speech-to-text transcripts. Transcripts are a build option and are left out
  of the image by default.
- A **TMDB API key** for posters, episode titles and descriptions. Other keys
  (TVDB, IGDB, Discogs, IMVDb, OpenSubtitles) add more metadata.
- A **local LLM served by Ollama** for judging commercial-break positions and
  translating subtitles.
- A **supported remote control** for the Linux player (SofaBaton U2 or a FLIRC
  USB receiver).

[docs/optional-services.md](docs/optional-services.md) lists each optional
piece, what it needs and what happens without it.

## Architecture

```
                         your home network (LAN)

  +--------------------------------------------+
  |  MASTER  (Docker container, host network)  |
  |                                            |      web browser
  |  web portal + HTTP API        port 7979  <------- admin portal, guide,
  |  scheduler and background agents           |      Watch Live TV (HLS)
  |  library scanner                           |
  |  media streaming  (/media/stream)          |
  |                                            |
  |  confs/     settings and station configs   |
  |  runtime/   database, secrets, backups     |
  |  media      your library (bind mount)      |
  +--------------------------------------------+
        |  ^                          |
        |  |  pairing, hourly sync    |  optional outbound requests:
  mDNS  |  |  (database + configs),   |  metadata, weather, subtitles
  advert|  |  video streams,          v  (see PRIVACY.md)
  _krevon._tcp  credit ledger      internet
        v  |
  +----------------------+     +----------------------+
  |  PLAYER  (Linux, Qt) |     |  PLAYER  (Mac)       |
  |  one per TV          |     |  in mac/             |
  |  mpv video, web      |     +----------------------+
  |  channels, emulator  |
  |  own HTTP API  7978 <------- remote-control bridge, web remote
  +----------------------+
```

- The master owns everything: the library index, schedules, station configs,
  user accounts and the pay-per-view credit ledger.
- A player holds a synced read-only copy of the database and configs. It
  streams video from the master over HTTP. It must be **paired** (approved by
  an admin) before the master gives it anything.
- Players find the master with mDNS (also called Bonjour): the master
  advertises the service `_krevon._tcp` on the LAN. You can also type the
  master's URL by hand.
- Each player runs its own small HTTP API, on port 7978 by default. The
  remote-control bridge and the web remote talk to that API.

## Quick start

On a Mac or a Windows PC, install the Krevon Server app, open it, and choose
**Set Up Krevon…** from its icon: [docs/install-server-app.md](docs/install-server-app.md).

```sh
# Or the master on a Linux machine or NAS with Docker. Unpack the installer kit
# of a release (docs/install-master.md says where releases are), then:
cd krevon
./krevon-server install         # checks the machine, asks for your media folder,
                                # loads the release's image, starts it, waits until
                                # it answers, and prints the address to open
# Open that address. The wizard creates your admin account and maps your media folders.

# No release at hand? Build the image from source instead (downloads from
# Docker Hub, Debian and the Python package index):
#   git clone https://github.com/rgeistlinger/krevon-tv krevon && cd krevon && ./krevon-server install --build

# Later:  ./krevon-server status | update | doctor | backup

# On each Linux TV box (Debian / Ubuntu / Mint, Raspberry Pi OS), the release
# that matches your server:
git clone --branch v1.0.1 https://github.com/rgeistlinger/krevon-tv ~/Krevon && cd ~/Krevon
sudo bash install/system-deps.sh && bash install.sh   # answer yes to "set this box up as a TV"
# The TV shows a QR code: finish setup on your phone. Then in the server's
# portal, Server → Health: approve the 4-digit code the TV shows.
```

Full instructions: [docs/install-server-app.md](docs/install-server-app.md)
(Mac, Windows) or [docs/install-master.md](docs/install-master.md) (Docker), then
[docs/install-player.md](docs/install-player.md) (Linux) or
[docs/install-windows-player.md](docs/install-windows-player.md) (Windows), then
[docs/first-channel.md](docs/first-channel.md).

## Features

- **Scheduled channels.** Standard stations play your shows on a time grid,
  with commercial breaks and bumps. Tune away and back and the programme has
  moved on, like broadcast TV.
- **Lineup rules.** Recurring programming as plain rules: this show, these
  days, this time, in order. Each rule remembers which episode is next.
- **Other station types.** Loop (a folder on repeat), playlist (time-anchored
  shuffle), music, web page, and external stream URLs.
- **Starter pack (optional download).** A small zip of ready-made channel
  logos from the project's site, to use on your own channels if you like.
- **On-screen guide** on channel 1, plus a guide page in the portal and a
  printable PDF guide.
- **Weather** on channel 2: current conditions, forecast and radar for
  the location you set.
- **Pay-per-view** on channel 3: your movie library, rented with a weekly
  credit allowance.
- **Game rentals** on channel 4: your own ROMs, played through libretro
  emulator cores on the TV.
- **TV Shows on demand** on channel 5: browse the library, resume where you
  left off, autoplay the next episode.
- **Watch Live TV in a browser.** The master encodes any channel to HLS (a
  browser video-streaming format) on demand.
- **Library scanner.** Rescans your folders on a timer, picks up new files and
  removes deleted ones. Fetches metadata and artwork when keys are set.
- **Commercials.** Era matching (a 1985 show gets 1980s ads), holiday date
  windows, pools per station, and tools to import and split recordings.
- **Subtitles.** Optional download from OpenSubtitles, text recognition of
  image-based subtitle tracks, and translation with a local LLM.
- **Loudness leveling.** Pulls loud commercials toward programme level at
  playback time. Source files are not changed.
- **Accounts and pairing.** Portal users with per-capability permissions. TVs
  are approved with a 4-digit code.
- **Housekeeping.** Schedules are extended automatically before they run
  out. The database is backed up daily, and before the first start of a new
  version.
- **PIN-gated channels** for an adult library folder, and an on-TV station
  manager (Studio, channel 99) behind its own PIN.
- **Optional local LLM.** Speech-to-text transcripts (a build option) and LLM
  judging of commercial-break positions. Both run on your own hardware.

## Documentation

| Document | What it covers |
|---|---|
| [docs/install-server-app.md](docs/install-server-app.md) | Installing the Krevon Server app on a Mac or a Windows PC: setup, everyday use, updating, where data lives |
| [docs/install-master.md](docs/install-master.md) | Installing on Docker with `./krevon-server` (from a release, offline, or built from source), updates and going back, `.env`, setup wizard, GPU, backups |
| [docs/install-player.md](docs/install-player.md) | Linux player install, first-run setup, pairing |
| [docs/remote.md](docs/remote.md) | The remote: SofaBaton U2, FLIRC, keyboard, phone, every button |
| [docs/install-windows-player.md](docs/install-windows-player.md) | Windows player install, first-run setup, pairing, full screen and quitting, updates |
| [docs/first-channel.md](docs/first-channel.md) | Folder layout, library, first station, schedules, built-in channels |
| [docs/optional-services.md](docs/optional-services.md) | API keys, local LLM, GPU, remote access |
| [docs/add-ons.md](docs/add-ons.md) | Writing a channel that lives outside the source tree |
| [docs/config-reference.md](docs/config-reference.md) | Every key in `main_config.json` and the station config files |
| [docs/troubleshooting.md](docs/troubleshooting.md) | Symptom, likely cause, fix |
| [SECURITY.md](SECURITY.md) | What is protected, what is assumed, remote access, reporting |
| [PRIVACY.md](PRIVACY.md) | Every outbound connection Krevon can make |
| [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) | Third-party components and their licences |
| [SOURCE.md](SOURCE.md) | Where the source of everything in a built image is offered |
| [docs/releasing.md](docs/releasing.md) | For maintainers: cutting and publishing a server release |
| [CHANGELOG.md](CHANGELOG.md) | Release notes |

## Bring your own media

Krevon ships no shows, movies, music, commercials, game ROMs or console BIOS
files. It plays what you put in your media folder. Use only media you obtained
lawfully and have the right to use.

The commercial import tool can download from archive.org and, through yt-dlp,
from video sites. You are responsible for having the right to download and use
anything you pull, and for following each site's terms.

## Free, and staying free

Krevon is free to download and use: the server, the players and anything
added later. There is no paid version and nothing in Krevon asks for money.
If you would like to support the project, donations toward its running costs
(such as hosting the downloads) are welcome.

### Optional online services

Krevon works with no online services at all. A few are optional extras, and
they are used only if you turn them on:

- **TMDB** (posters, episode titles and descriptions) and **IGDB** (game
  artwork and details) need an account of your own with each service: you
  create the key, you agree to their terms, and Krevon uses your key. Krevon
  ships no keys.
- **Open-Meteo** (forecasts) and **RainViewer** (radar) need no account. Your
  own server, or the TV page, asks them directly.

All four offer their free service for personal, non-commercial use. What each
one receives is listed in [PRIVACY.md](PRIVACY.md), and their terms and the
credits they ask for in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Licence and credits

Krevon is licensed under the Mozilla Public License 2.0. The full text is in
[LICENSE](LICENSE).

Krevon started out as a fork of FieldStation42 by Shane Mason. It has since
been rewritten as its own project, but it would not exist without his. Thank
you, Shane — see [NOTICE](NOTICE).

Krevon uses third-party software and data sources. They are listed, with
their licences, in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). Some are
copyleft (GPL, LGPL). Read that file before you redistribute a built image.
