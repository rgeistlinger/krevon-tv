# Changelog

This file records what changes in Krevon from one release to the next.

Entries start with the first public release, 1.0.0. The history before
that is not replayed here. The 1.0.0 section below describes what Krevon is
at that release.

The running server reports its version and build at `GET /version`.

## 1.0.2 — 2026-12-08

Stations without commercials, folders of shows, the Krevon keyboard on
every TV, and fixes, with Mac player 1.2.3 and a new Windows player build.
Servers offer the new player builds to their TVs once they run 1.0.2.
The database's format changes (schema version 6): going back to 1.0.1
with `./krevon-server rollback` puts back the database from just before
the update.

- **"Just this once" on a back-to-back station** swaps one episode of a
  run: the change starts right after the episode on at its time, and the
  rest of the day follows on (it was never seen off the half hour). The
  warning when saving one says so instead of "will not air". "Why is this
  on?" names a folder's order; the station guide (docs/first-channel.md,
  "Stations without commercials") and the config reference describe the
  Commercials setting, folders and "at" / "around".
- **Guides for back-to-back stations.** Several episodes of one show in a
  row are one cell with the show's name (the info banner still names the
  episode on now); a cell that doesn't start on the half hour shows its
  start time ("7:23 Columbo"); a sliver of a show ending a few minutes
  into the window has no title, just its edge. On the TVs' Guide, the
  portal's guide and the Apple TV / iPhone Guide. /summary carries each
  station's Commercials setting.
- **A folder of shows.** A rule's source can now be several hand-picked
  shows instead of one show or a tag pool, played one of three ways:
  rotate (the next episode of each show in turn, each keeping its place),
  one show at a time (each in order to its last episode, then the next),
  or shuffle (any episode of any show). Each show's place moves as its
  episodes air, like an in-order show's. Add one from the portal's Lineup
  ("Folder of shows") or Studio's show wall.
- **Back-to-back stations: a scheduled show can start "around" its time.**
  Set to "around 8:00", it starts at the first break between episodes
  after 8:00 (say 8:03), so the episode before it plays to its end and
  the run carries on after it. "At 8:00" still starts on the minute, the
  episode before stopping early. The choice is on the portal's Lineup
  ("Starts") and in Studio, only for back-to-back stations. Database
  schema version 6 (the rule's new timing field).
- **Stations without commercials play each episode straight through.**
  The time an episode leaves before the next show used to be cut into
  breaks of the 12-second Coming Up card, repeated over and over. Now
  the episode plays uninterrupted, then a few bumps (up to the station's
  break length, each once), then the Station ID for the rest, and the
  Coming Up card last, right before the next show. Back-to-back stations
  end a run the same way.
- **The catalog no longer keeps rows for files that are gone.** A station
  built from its own folders added and refreshed rows on each rebuild
  but never removed the ones whose file was deleted, quarantined or
  renamed, so they piled up (and a schedule could pick one). Each
  rebuild now removes them, and the server clears the old ones at its
  start, in small batches. A drive that isn't mounted is never taken for
  missing files: its rows stay, and a station that looks mostly missing
  is left alone and logged. Only database rows are removed, never media.
- **Bumps and other short clips convert even though they are always on the
  air.** A conversion waited until no block on the air played the file;
  a bump is in nearly every block, so it never converted. A clip of five
  minutes or less now swaps at once: the schedules play the new file and
  the original stays where it was for a day (a TV playing it still finds
  it), then goes to the quarantine as any swapped original does.
- **Coming Up cards have no music, and the other screens' background**
  (Station ID, Stand by: navy with a blue and a violet glow); the layout is
  as it was. The cards rendered before (the guide's jazz bed, the old
  background) are removed once at the server's next start and come back
  new within the Coming Up agent's window.
- **Typing from the phone.** While a TV shows a search or asks for a name,
  the phone remote page shows a box: what is typed there appears on the TV
  as it is typed (a name has Done). The TV says so in its /player/status
  (`typing`) and takes the words at POST /player/text. docs/remote.md.
- **One keyboard on every TV.** The web screens (TV Shows, PPV, Music,
  Studio on a Linux, Windows or Mac TV) type on the Krevon keyboard, as the
  Apple TV does: one row of keys across the top (letters, then 123, space,
  delete; capitals and Done for names), the words above it, the matches
  below as you type (▼ into them, ▲ back to the keys). It replaces their
  four different on-screen keyboards (static/krevon_keyboard.js). A web
  screen's keyboard tells its TV it is open (POST /player/typing) and takes
  the phone's words (GET /player/typing/inbox; krevon/typing_relay.py), so
  typing from the phone works on every TV. A keyboard plugged into the TV
  types straight in; the remote's Play/Pause takes a letter off.
- **The players' own Settings type on it too** (the player name, the server
  address): the Linux and Windows player's Settings panel (Player.qml,
  settings_state.py) and the Mac player's, one row instead of the five-row
  grid, typed from the phone as well (the Settings keyboard reports itself
  to the player's /player/typing). The Qt screen checked off-screen with
  Qt (it compiles; the keyboard draws); not yet on a Linux TV.
- **One "Commercials" setting per station** replaces the commercial-free
  checkbox: Classic breaks (the default, as today), No commercials on the
  grid (what commercial-free was; existing commercial-free stations show
  as this, unchanged), and No commercials back to back (below). The
  station editor, Studio's Settings and New station, and the API (`commercials` on the station
  config; `commercial_free` is kept in step for everything that reads it).
- **No commercials, back to back: the schedule.** On such a station a fill
  stretch plays its episodes one after another with only the Coming Up
  card between them (6:00, 6:22, 6:45 …). An episode that can't finish
  before the stretch ends, the next show that keeps its time (a slot, a
  one-time change, off-air hours) or midnight doesn't start — nothing is
  cut off; the rest is the Coming Up card and bumpers (on the last
  episode when it's under ten minutes, as a Station Break when longer).
  Every day starts fresh at midnight. In-order shows keep their place.
  Rebuilds on these stations re-plan whole days, after the block on the
  air, and pick a stretch up where that block ends. The schedule checks
  no longer report their blocks as off the grid.
- **A deleted station's Coming Up cards go with it.** Deleting a station
  clears its rendered cards and their folder at once; the Coming Up agent
  also clears the folder of any station that no longer exists (deleted
  before this, or renamed), where future cards used to sit until they
  aged out. Anything in such a folder that isn't a card is left alone.
- **Removed: "Keep aspect ratio", "Panscan" and the scrambling effect** (the
  station editor's "Display & video effects", the adult-channel form, and a
  schedule slot's scramble). Leftovers from the project Krevon grew out of;
  the server takes them out of station files once at its next start, and
  the Mac and Apple TV apps no longer apply a scramble filter.
- **A TV's portal opens already signed in from the server's Clients page.**
  The address link and Controllers ask the server for a one-time pass
  (POST /auth/handoff: random, a minute long, single use, for the
  signed-in user) and open the TV with it; the TV checks it with the
  server over its paired connection (POST /auth/handoff/redeem: paired
  TVs or the player secret only) and signs that same user in locally.
  Linux TVs here; the Mac and Apple TV apps in their next builds. A TV
  without it, or a pass that doesn't hold, shows the usual sign-in.
- **A Delete button for uploaded channel logos** in the portal's station
  editor (beside Upload). It puts the logo in the station's field away —
  into runtime/channel_logos/.Trash, not erased — and clears the field;
  Save keeps the change. It's refused while another station still uses
  that logo (the message names it), and built-in logos aren't touched.
- **An episode's picture follows its file.** Renaming or converting an
  episode left its picture (the still in TV Shows, the Guide and the info
  banner) filed under the old name: it still showed, but replacing or
  removing it acted on nothing. The picture now moves with the file (moved,
  not copied, so nothing is left behind), and pictures left behind by
  earlier renames are put right once when the server starts.
- **A renamed or converted file's catalog entries name it as the library
  does.** Moving a file carried its place on disk but left the per-station
  catalog naming the old file (an MP4 converted to MKV, an episode renamed).
  Nothing played from that name, but lookups that fall back to the catalog
  missed, and a station that already listed the new name kept both rows.
  Moves now carry it and leave no duplicate, and the server sets the old
  rows right once when it starts, in small steps that never hold up the
  rest of the server.
- **A conversion waits while its file is on the air.** With Replace
  original on, a file that a channel was playing at that moment failed at
  the swap and left its finished copy beside the original. Such a job now
  waits until that program ends and then runs, and a copy overtaken by a
  program starting is deleted, so nothing is left behind. Jobs that failed
  this way are cleaned up and queued again when the server starts. "On the
  air" also means on the air now: the check compared times in a different
  format from the schedule's, so a file anywhere in the day's schedule
  counted as playing all day. A file whose new name is already taken (an
  MP4 beside an MKV of the same name, usually a duplicate) is reported
  without being copied, and a copy whose swap failed is removed. A server
  restart in the middle of a swap is finished or undone when the server
  starts again (the original set aside, or the half-made file removed),
  so it leaves no stray file either.
- **Convert can copy instead of re-encode.** Library → Convert has a video
  choice **Copy**: the same picture, sound and subtitles in a new container,
  nothing re-encoded, as fast as the disks allow. With Replace original the
  chapter and break points now follow a copied file too (a re-encode still
  re-derives them). The use is MP4 to MKV: an MP4 makes a player download
  its whole index (up to about 20 MB) before the first frame, slow on a phone
  or away from home; an MKV's index is a few kilobytes. The guides say so
  (troubleshooting: "A show or movie is slow to start away from home").
- **The Mac player reaches a server over Tailscale.** macOS refused plain
  http to anything but the local network, and a Tailscale address (100.x)
  is not local, so a Mac player pointed at a server's Tailscale address
  could not pair or sync. Linux and Windows players were not affected.
- **Skip intro is just the words.** The button reads "Skip intro" (or "Skip
  recap") on every player, without the icon and the "OK" beside it; OK
  skips, as in other apps.
- **This Player shows the player's address.** Settings → This Player has an
  Address line on every player (Linux, Windows, Mac, Apple TV, iPhone): the
  local network address, and the Tailscale one when Tailscale is connected.
- **A renamed player shows its new name on the network within half a
  minute.** Settings → This Player → Player name was saved but announced
  only from the next start on Linux and Windows (and the Apple TV); the
  player now announces the new name straight away.
- **Music plays on every TV from a Mac or Windows server.** The music
  pages gave the TVs each song's place on the server's own disk
  ("/Users/…/Music/…", "C:\…"), which no TV can stream from, so Music
  played nothing there (a server on Linux or Docker was fine). The server
  now sends the library form too ("media/Music/…") and the music page plays
  that.
- **The Clients page knows an iPhone.** An iPhone that pairs as a TV is
  tagged iPhone in the recently seen cards, the pairing requests, the paired
  list and the platform choice for a client. The pairing lists show
  "Apple TV", "Mac" and so on instead of the raw "tvos" or "mac".
- **Garbled characters in episode descriptions are fixed.** Some of TMDB's
  own episode overviews carry text that was saved with the wrong character
  set somewhere along the way ("involved â€“ who is" for an en dash,
  "fiancÃ©e" for "fiancée"), and the Guide and the TVs showed it as it came.
  Every TMDB answer is now repaired as it arrives, and the master repairs
  what it stored before, once, at start; the TVs get the fixed text with
  their next sync. Text that only has accented letters is left alone.

## 1.0.1 — 2026-12-06

Fixes and small additions, with Mac player 1.2.2 and a new Windows player
build. Servers offer the new player builds to their TVs once they run 1.0.1.

- **No old "KREVON / Off the air" card anywhere.** Live TV in a browser (and
  any TV that plays a channel through it) showed an old generic card with the
  Krevon name when a channel was off the air. It now plays the channel's own
  Off-air screen, and the shipped generic `off_air_pattern.mp4`, `standby.png`
  and `signoff.mp4` are drawn in the current design, without the Krevon mark.
- **Stop does nothing on a live channel.** Stop is for on-demand playback (an
  episode, a rented movie); on a live channel it used to halt the picture.
  The server's player route and the Mac player now ignore it there.
- **The Guide's "now showing" never shows a hidden channel.** The grid always
  left hidden channels out, but the rotating card above it could show what
  was on one (and on any channel marked adult).
- **Guide page fixes.** Show titles in the top card stay on one line and
  shrink to fit again (only the first card after tuning in was fitted; the
  rest wrapped). The time slots move on at :00 and :30 with the clock instead
  of up to a minute later. A movie's year reads `"1994"`, not `— "1994"`.
- **Weather channel fixes.** The radar plays the past two hours (it showed
  only the last three pictures, about 20 minutes), timed so the whole loop
  fits the radar's 12-second turn, with each picture loaded before it shows
  and cross-faded into the next (no blank map, no flashing). "Tonight" uses
  the night's own low and conditions, worked out from the hourly forecast
  (it showed today's daytime weather and the calendar day's low): the
  snapshot carries a new `tonight` field. Nearby cities' wind is in the
  server's unit (it always said mph). Forecast temperatures have degree signs.
- **The Windows player shows its build number** (as the Mac player does) in
  its settings, on the server's Clients page and in `/version`, instead of a
  commit hash from the tree it was built in.
- **The Weather channel no longer goes blank when the weather service
  hiccups.** One failed fetch from Open-Meteo replaced the forecast with an
  empty one on every TV for five minutes (seen on two TVs at
  once). Now the last good forecast stays up (for up to six hours,
  `provider.stale` in the snapshot), with any new severe-weather alerts, and
  the server tries again after 30 seconds.
- **Movie posters and backgrounds are kept on the server.** TV show posters
  and episode stills were already copied from TMDB; movie artwork was not,
  so the PPV channel fetched every poster from the internet (slow, and blank
  without internet). The master now copies each movie poster and background
  once (`runtime/tmdb_images/`), fetches them again before TMDB's six months,
  and gives TVs its own copy (`/library/tmdb-image/…`) in the PPV catalog and
  "now showing". Clear TMDB data removes them with the rest.
- **PPV: the slideshow comes back, and a rental you backed out of is
  forgotten.** One press stopped the movie slideshow for the rest of the
  visit; now it goes on again after a minute without a press (not while the
  rent card is open, and not after P stopped it on purpose). For six hours
  after a rental the channel reopens on that movie; a rental backed out of
  early (its credit refunded) no longer counts, so the channel starts as
  usual.
- **PPV search.** Play/Pause (a keyboard's P) opens it from any genre; the
  "▶❚❚ Search" label beside the credits says so (a click opens it too), and
  ▲▼ keep stepping through the genres both ways. The search: an on-screen
  keyboard the remote's arrows type on (a keyboard types straight in) and
  the movies whose titles match as you type (every word, at the start of a
  word; case, accents and punctuation ignored). Picking one makes the
  matches the list ◀▶ steps through, with the words in the rail (▲ or ▼ from
  there is All Genres); Back leaves the list as it was. Play/Pause no longer
  stops the slideshow (it comes back by itself). The Linux and Mac players
  now hand Play/Pause to the page when nothing is playing (they kept it), so
  the Sofabaton's Play button works there. TV Shows' page opens its search
  on Play/Pause too (its pill shows ▶❚❚).
- **Clients page: Windows and Apple TV platforms.** The persistent client
  list only offered Mac and Linux. It now has Windows and Apple TV too, with
  their own colours on the client cards, and the "recently seen" cards tell
  them apart: the Linux and Windows TVs now say their system in their
  User-Agent (they didn't), and the Apple TV says tvOS (it said macOS). A
  box that reports its platform in its sync status (the Apple TV does) is
  tagged without the operator doing it; the operator's tag still wins.
- **A TV's own portal shows only what that TV has.** Watch Live TV (the
  server's broadcaster) is no longer on players' portals. Controllers and
  the Home page's game rentals row follow the games switch, so a TV without
  games (the Apple TV) shows neither. A player can now list channels it
  doesn't carry at all (`unavailable_channels` from
  `/player/disabled-channels`; the Apple TV: Games): the portal's
  Guide leaves them out along with the TV's hidden channels, and Channel
  Visibility doesn't list them. Portal assets are now `portal81`.
- **Mac player: "NO SUBTITLES" when a show has none.** The subtitles
  button said "CC OFF" on a file with no subtitles at all.
- **Mac player: a clear message when its port is taken.** With another
  program on the same port (Krevon Server on the same Mac, for one), the
  player used to report that its server was running and load its web
  channels (PPV, TV Shows, Games) from that other program, so PPV said "No
  channel specified" and TV Shows asked for a sign-in. It now checks the port
  first and says on screen that it can't start and why.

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
