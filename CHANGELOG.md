# Changelog

This file records what changes in Krevon from one release to the next.

Entries start with the first public release, 1.0.0. The history before
that is not replayed here. The 1.0.0 section below describes what Krevon is
at that release.

The running server reports its version and build at `GET /version`.

## 1.0.0 — 2026-12-05

What Krevon is at first public release, by area:

- **Installing and updating the server.** One script, `./krevon-server`, for
  the server's whole life. `install` checks the machine, asks for the media
  folder, data folder, port, time zone and which user to run as, writes
  `.env`, gets the server, starts it, waits until it is healthy and prints
  the address to open. `update` takes a database snapshot, keeps the running
  image, gets the new version ready while the old one keeps running,
  restarts, and waits for the new build to report healthy; if it does not,
  the previous image, the previous files and (when the new version changed
  its format) the database from before the update are put back by
  themselves. `status`, `doctor` (a check-up with a fix for every finding),
  `logs`, `start`, `stop`, `restart`, `backup`, `rollback` and `uninstall`
  complete it. See `docs/install-master.md`.
- **Releases.** The server is distributed as a release folder: a manifest
  with checksums, a ready-built image, a small installer kit and a source
  bundle. `./krevon-server install --from <folder or https address>` installs
  from it without building anything and without contacting Docker Hub or any
  package site, also from a disk with no network at all. Files are checked
  against the manifest before use, and the manifest's signature is checked
  against Krevon's release key. Building from source (`--build`) remains.
  Releases are published at https://downloads.krevon.tv (the download page
  is https://krevon.tv/download/); `tools/release-server.sh` makes the
  release folder (`docs/releasing.md`), and `SOURCE.md` says where a
  build's source is offered. A release carries an image for 64-bit
  Intel/AMD and one for 64-bit ARM (such as a Raspberry Pi 5); the script
  takes the one for its machine.
- **Starter pack.** An optional download from the project's site: a small
  zip of the author's own channel logos (SciFi, Sitcom TV, Crime TV, Toon
  TV, Fright TV, Random TV, Med TV, Drama TV) to use on your own channels
  as you wish. It is a plain zip you unpack: it is not part of the server,
  no server fetches or reads it, and it makes no channels.
  `tools/build-starter-pack.py` makes it from `starter-pack/`;
  `tools/release-server.sh` puts it into the release folder with its
  checksum.
- **Genres on a new server.** Shows are sorted into genres within minutes of
  being scanned and matched, instead of at the next daily run (a new
  server's first daily run had already gone by with an empty library). A
  genre picked by hand for a show that has no TMDB match now stays: it used
  to be saved and then taken out again, so on a server without a TMDB key no
  show could be filed in a genre at all.
- **Server settings in `.env`.** `KREVON_UID` and `KREVON_GID` now set the
  user the server runs as directly (no override file needed; unset is root,
  as before). New optional settings name the Compose project, container and
  image for a second server on one host, and select bridge networking.
- **Setup wizard.** The HTTP-port field starts from the port the server is
  on, instead of always 7979.
- **Krevon's own on-TV screens.** The master renders, for each channel, a Station ID (its logo, name and number), a Goodnight ("That's all for tonight", when the channel is back and what is on first), an Off-air loop that keeps moving so nothing burns into a screen, and a Stand-by picture, into `runtime/screens/`; the TVs sync them like the other runtime files. The few seconds at the end of a slot whose programmes run short show the channel's Station ID — swapped in at play time, so existing schedules get it too — and a black frame (`runtime/brb.png`) where there is none yet. The shipped generic `signoff.mp4`, `off_air_pattern.mp4` and `standby.png` have the same look. A channel that names its own file for any of these keeps it.
- **Sync downloads only what changed.** A TV compares its database with the server's snapshot page by page and fetches the pages that differ; the result is checksum-verified and falls back to a full download. On a ~700 MB database an hourly sync went from the whole file to a few MB.
- **Mac player updates come from your own server.** The master fetches new Mac player versions from Krevon's release site at most once a day (or on **Check now** under **Server → Features**), checks each file against the release's checksums before offering it, keeps the current and the previous version, and builds the update feed its Macs read; a Mac never contacts the internet for updates. The feed and the files are given only to paired Macs and admins. A master with hand-placed update files in `runtime/updates/` keeps offering exactly those (`mac_updates.source`). Switch the download off with `mac_updates.relay` or on the Features page.
- **Light defaults for a NAS or small machine.** A new master on a NAS (the installer tells it, with `KREVON_HOST=synology` on a Synology), or on a machine with 4 cores or fewer or less than 8 GB of RAM, without a hardware video encoder, starts with Live TV in a browser at 1 channel and 960x540, subtitle OCR and transcripts off, and intro/credits detection, the episode check and chapter detection overnight only (01:00–07:00). Only at first setup, only for settings not already there, never on upgrade; `main_config.json` records it under `profile`. **Server → Features**, section **Background work**, says on each limited card why, switches it back, and shows the cores, RAM, encoder, NAS and network the server found (also in `GET /system/features`, `host`). See `docs/install-master.md`, "Synology-style NAS".
- **Master.** A headless FastAPI server that runs in Docker with host
  networking. A first-run setup wizard creates the admin account and maps the
  media folders. A new server's dashboard shows a "Getting started" card.
- **Linux player.** A Qt 6 player for X11 desktops: libmpv video, web
  channels, on-screen overlays and an on-TV settings menu. First-run setup by
  QR code. Pinned installs, a systemd user service, and `install/update.sh`
  for updates. The service restarts a player that hangs (frozen picture), not
  only one that crashes: the player reports to systemd every 10 seconds and
  is restarted on the same channel after 90 seconds of silence. The settings
  for this are a drop-in beside `krevon.service`, which an update never
  changes. Supported systems are listed in `docs/install-player.md`.
- **Server apps for a Mac or a Windows PC.** The same server without Docker:
  a menu-bar app on macOS 15 or later (separate downloads for Apple silicon
  and Intel, each an installer package) and a tray app on 64-bit Windows 10
  or 11. Each carries its own Python, FFmpeg and tools, the printed Guide's
  text layout, picture subtitles and speech-to-text, and is set up from its
  menu. The server stops with the app that started it. An update is the
  next version installed over the old one; settings and library stay.
- **Mac player.** A native player for macOS 15 or later, Apple silicon and
  Intel, with its own setup wizard and remote-control support. It updates
  from its own server to the build that server's release names.
- **Windows player.** The Qt player packaged for 64-bit Windows 10 or 11
  with an installer: full screen like a TV, with a Window and a Quit button
  when the mouse moves, F11 and Alt+F4. A remote that types keys works while
  Krevon is in front. It updates itself from its own server, installing only
  an installer signed with Krevon's release key.
- **Security model.** A TV must be paired, with a 4-digit code approved by an
  admin, before it may sync or stream. Requests addressed to an unknown host
  name and cross-site requests are refused. Requests through a tunnel or proxy
  count as remote. The first admin is created in the wizard, or with a
  one-time claim code from the server log. See `SECURITY.md`.
- **Accounts.** Portal users have a role and per-capability permissions.
  Passwords need at least 8 characters.
- **Secrets.** API keys, PINs and the OpenSubtitles API key and password are
  kept in `runtime/secrets.json`, not in the config file.
- **Library.** A scanner with hourly rescans, rename detection, an incoming
  queue, a nightly health check and file conversion. Metadata from TMDB,
  TVDB, TVmaze, IGDB, MusicBrainz, Discogs and IMVDb, depending on the keys
  you set.
- **TMDB's terms.** The About page shows TMDB's logo beside the notice
  their terms ask for. Details and artwork from TMDB are fetched again
  before they are six months old (after 150 days, at most 200 requests an
  hour), and **Remove TMDB details** on the API Keys page removes them.
- **Stations.** Standard (scheduled), loop, playlist, music, web and
  streaming station types, created from templates. Built-in channels: Guide
  (1), Weather (2), PPV (3), Games (4), TV Shows (5), Krevon Music (97) and
  Studio (99).
- **Scheduling.** Lineup rules with remembered episode positions, one-off
  overrides, sign-off hours, fallback content and a 7-day preview. Schedules
  are extended automatically (on by default). A legacy grid editor remains
  available.
- **Commercials and bumps.** Break points from chapter marks or automatic
  detection. Commercial pools per station, era matching, holiday date
  windows, import from archive.org and through yt-dlp, and splitting of long
  recordings. "Coming Up Next" cards and credit squeeze.
- **On-demand and rentals.** A TV Shows hub with resume and autoplay.
  Pay-per-view movies and game rentals, each with a weekly credit allowance.
  Emulation through libretro cores that the user installs.
- **Watching in a browser.** Any channel as an on-demand HLS stream, with
  CPU (libx264) or NVIDIA (NVENC) encoding.
- **Add-ons.** A channel can live outside the source tree: a small Python
  package in the `addons/` folder gets a page, a station on a channel number
  kept for it, a switch on the Features page and, on a Linux player, a helper
  that runs while the channel is tuned. None ship with Krevon. See
  `docs/add-ons.md`.
- **Subtitles and audio.** Subtitle download from OpenSubtitles, text
  recognition of image-based subtitle tracks, and house-wide loudness
  leveling at playback time.
- **Optional local LLM.** Speech-to-text transcripts with faster-whisper,
  installed only when the image is built with `KREVON_TRANSCRIPTS=cpu` or
  `gpu` (default `off`). A local LLM through Ollama for judging
  commercial-break positions, translating subtitles and naming commercials.
  For translation the model is told the show's title and description from
  the library and the names heard most often in its own dialogue, so names
  stay names and are spelled the same in every line. Break judging tells it
  the show and episode title.
  If one of these jobs has work waiting and finishes none of it for twelve
  hours, the log gets a warning and the Features page says so.
- **Backups.** Daily and pre-change database snapshots, a `preUpgrade`
  snapshot at the first start of a new version, and restore confirmed by
  password.
- **Safer upgrades and downgrades.** The database records the schema version
  of the Krevon that last used it. Schema changes are made at start, right
  after the `preUpgrade` snapshot. An older Krevon does not open a newer
  database: the portal shows "Krevon has not started" with the reason and
  the way back, and nothing is changed. The Backups page does not restore a
  snapshot made by a newer version. A TV that is behind the server keeps
  working and says so in its log.
- **Operations.** A Clients page for player health, log viewing in the
  portal, feature switches, and a product version and build at
  `GET /version`.
- **No CDN.** Every page comes from the master with all its scripts, fonts
  and icons: the JSON editor on the station page and the icon font of the
  on-TV TV Shows pages are shipped with Krevon. The only outside hosts a page
  contacts are the radar and poster services listed in `PRIVACY.md`.
- **Safer setup.** Setup refuses to run over a `main_config.json` it cannot
  parse, and keeps a `.before-setup` copy when it saves over an existing
  file.
- **Documentation.** Install guides for the master, the server apps, and the
  Linux and Windows players, a first-channel guide, a configuration
  reference, troubleshooting, and privacy, security and third-party notices.

Not included at first public release:

- Any media, game ROMs or console BIOS files.
