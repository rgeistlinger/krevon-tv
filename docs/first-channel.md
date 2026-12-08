# Your first channel

This page takes you from an installed server to a channel that plays on a
TV. It also describes the channels Krevon creates for you. You need a
running server (the Mac or Windows app,
[install-server-app.md](install-server-app.md), or Docker,
[install-master.md](install-master.md)) and, to watch on a TV, a paired
player ([install-player.md](install-player.md),
[install-windows-player.md](install-windows-player.md)).

All steps are in the server's portal, `http://<server-address>:7979/`,
signed in as an administrator. To find the address, see
[Finding the server's address](install-player.md#finding-the-servers-address).

On a new server the portal's home page shows a **Getting started** card with
four steps: check your library, create a channel, build its schedule, connect
a TV. This page covers the first three in more detail. The card disappears
once you have a station of your own.

Contents:

- [Words used here](#words-used-here)
- [Library folder layout](#library-folder-layout)
- [Add or change library folders](#add-or-change-library-folders)
- [Create a station from a template](#create-a-station-from-a-template)
- [Build a schedule](#build-a-schedule)
- [Keep schedules filled](#keep-schedules-filled)
- [Commercials and bumps](#commercials-and-bumps)
- [Built-in channels](#built-in-channels)
- [Music](#music)
- [Watching in a browser](#watching-in-a-browser)

## Words used here

- **Station**: one channel. Each station has a channel number and a type.
- **Library root**: a folder that Krevon scans for one kind of content, such
  as shows or commercials.
- **Tag**: a named group of content. Every show folder becomes a tag
  automatically.
- **Bump**: a short clip, such as a station ident, played between programmes.
- **Schedule**: the list of what a station plays and when. It is generated
  ahead of time and stored in the database.

## Library folder layout

Krevon scans each library root for media files. It does not move or rename
your files during a scan. The folder names are yours to choose. You tell
Krevon which folder holds what.

A layout that works:

```
/path/to/media/
  shows/
    Show Name/
      Season 01/
        Show Name S01E01 Episode Title.mkv
        Show Name S01E02 Episode Title.mkv
    Another Show/
      Another Show 2x05.mp4
  movies/
    Movie Title (1985).mkv
    Another Movie (1992)/
      Another Movie (1992).mp4
  commercials/
    80s/
      some-ad.mp4
    90s/
      another-ad.mp4
  bumps/
    MyStation/
      ident-1.mp4
  music/
    Artist/
      Album/
        01 Track.mp3
  games/
    nes/
      Game.nes
    snes/
      Game.sfc
```

What the scanner expects in each kind of root:

| Root | Rules |
|---|---|
| **shows** | One folder per show, directly inside the root. The folder name becomes the show's tag. Subfolders (seasons) are fine. Episodes play in file-name order, so name them so they sort (`S01E02`, `1x02` or `Season 1 Episode 2` all work). Season and episode numbers, titles and artwork are filled in when a TMDB key is set (see [optional-services.md](optional-services.md)); without one the episodes still play in order, the show is named after its folder, and season and episode numbers come from the file names (`S01E02`). A file named only `S01E02 ...` takes the show name from its folder. |
| **movies** | Files directly in the root or in subfolders. Titles come from an `.nfo` file if present, then from TMDB if a key is set, then from the cleaned-up file name. |
| **commercials** | Each top-level subfolder is a **pool**. A station can be limited to some pools. Files directly in the root are available to every station. |
| **bumps** | Group bumps in subfolders. A station names the subfolder it uses. |
| **music** | Audio files. Artist, album and track title are read from the files' tags. |
| **games** | One subfolder per console, named after the system: `nes`, `snes` and so on. ROM files go inside. |
| **adult** | Optional. Channels that play from here are locked behind a PIN. |
| **other** | Optional catch-all, used for music videos and for loop stations. |

File types the scanner picks up:

- Video: `.mp4 .m4v .mkv .mov .avi .webm .wmv .flv .3gp .mpg .mpeg .ts`
- Audio: `.mp3 .m4a .wav .flac .ogg .aac`
- Game ROMs: common console formats and `.zip`

Skipped: system folders such as `@eaDir`, `@Recycle`, `.Trash`,
`lost+found` and `$RECYCLE.BIN`, at any depth.

A file that is still being copied is skipped until it stops growing, then
picked up by a later scan.

## Add or change library folders

The setup wizard mapped your folders. To change them, or to add one you
skipped:

1. Open **Library Admin** in the sidebar. The first tab is **Library**.
2. Scroll to **Library Roots**. Each row is a category and a path.
3. Edit a path, or click **+ Add category**. Use **Browse** to pick a folder
   the server can see.
4. Click **Save**.

On a Docker server, paths are paths **inside the container**. Your media
folder is `/app/media` there. A shows folder is `/app/media/shows`, not the
path on the host. On the Mac and Windows server apps, paths are the folders'
own paths on that computer.

Music videos: the category is named `other`. The setup wizard's **Music
Videos** row sets it. To add it later, add a category named `other` that
points at your music-video folder. The page shows it as **Music Videos**.

### Scan

A background task rescans every root once an hour. It picks up new files and
removes entries for deleted files. To scan now:

1. On the **Library** tab, under **Library Overview**, tick the categories to
   scan, or leave all unticked for everything.
2. Click **Update Library**. This is fast: it only reads new and changed
   files.

**Rebuild Library** re-reads every file. Use it after you edit `.nfo` or
poster files, or when something looks wrong.

Without a TMDB key, titles come from file names and there is no artwork. See
[optional-services.md](optional-services.md).

## Create a station from a template

1. Open **Stations** in the sidebar.
2. Click **+ New Station**.
3. Pick a template:

   | Template | What you get |
   |---|---|
   | **Standard** | A scheduled TV channel with time slots, commercials and bumps |
   | **Loop** | One folder played continuously. No schedule. Tuning back restarts it. |
   | **Playlist** | A shuffle of one folder on a real time-anchored schedule. Tuning back resumes in the right place. Optional bumps. |
   | **Music** | Random rotation from a music folder with a now-playing display |
   | **Web Page** | A web page shown as a channel |
   | **Streaming** | External stream URLs |

   For a first channel, pick **Standard**.
4. Fill in the form:
   - **Network name**: a short name shown on the channel banner, such as
     `KREV`.
   - **Channel number**: must be unique. Some numbers are reserved. See
     [Built-in channels](#built-in-channels).
   - Under **Scheduling**: the break length in seconds (120 in the template),
     where breaks go, and the **Commercials** setting (see
     [Stations without commercials](#stations-without-commercials)).
   - Leave the rest at the defaults for now.
5. Click **Save**.

The new station has no programming yet. Until you add some, it is off the
air.

Station settings are stored as one JSON file per station in `confs/`. Every
key is listed in [config-reference.md](config-reference.md).

## Build a schedule

Programming is done with **Lineup** rules. A rule says: this show, on these
days, at this time, in this order.

1. Open **Schedule** in the sidebar. The first tab is **Lineup**.
2. Pick your station in the **Station** box.
3. Click **＋ Program a show**.
4. Choose what airs: a **TV show** from your library, a **Tag pool** (any
   tag, for mixed content), or a **Folder of shows** (several shows you pick;
   click a show to add it or take it out).
5. Choose when: the days, the start time and the slot length.
6. Choose the order: **In order** or **Shuffle** for a show. For a folder:
   **Rotate** (the next episode of each show in turn, each show keeping its
   place), **One show at a time** (each show in order to its last episode,
   then the next) or **Shuffle** (any episode of any show).
7. Click **Add to lineup**. Repeat for more shows.
8. Click **Rebuild schedule**.

Rules only go on air after a rebuild. The page shows a warning while the
schedule is behind your rules. A rebuild generates the station's schedule from
now to about 30 days ahead. **Rebuild all stations** does every station, one
after another.

Useful to know:

- **Preview next 7 days** shows what a rebuild would produce, without
  changing anything on air.
- Pausing a rule keeps its episode position. Changing its days or time does
  not reset the position either. Only **Start over** does.
- Hours with no rule are filled from the station's fallback content if you
  set one. Set a house-wide fallback under **Server**, tab **Features**,
  section **Scheduling**. Pick a tag with a mix of short and long items.
  Without a fallback, a gap of up to an hour gets a station break
  (commercials and the station's bumps), and a longer gap shows the off-air
  screen. A commercial-free station shows the off-air screen.
- When an episode runs long into the next rule's time, that rule's block
  does not air that day; its time is filled the same way.
- Sign-off hours, when the station goes dark on purpose, are set on the same
  Lineup page.
- One-off changes are on the **Overrides** tab. The **Grid (legacy)** tab is
  the older weekly grid editor.

After the rebuild, tune a TV to the channel number. Players pick up new
schedules at their next sync (hourly, or click **Sync** on the player's
portal).

## Keep schedules filled

A schedule is finite. When playback reaches its end, the channel goes off the
air until the schedule is extended.

**Auto-Extend** does this. It is on by default.

To change it or turn it off:

1. Open **Schedule**, tab **Auto-Extend**.
2. Change the settings. The defaults in the code are:

   | Setting | Default | Meaning |
   |---|---|---|
   | Enabled | on | Master switch |
   | Extend when within | 7 days | Extend a station when its schedule ends sooner than this |
   | Extend by | 1 week | How much to add each time (day, week or month) |
   | Check every | 60 minutes | How often the task looks |

3. Save. The change takes effect at the task's next check.

A database snapshot is taken before each extension. The settings are stored
in `runtime/auto_extend_config.json`. A server that already has that file
keeps the setting saved in it.

If you turn Auto-Extend off, rebuild or extend by hand before the schedule
runs out. `install/health-check.sh` on a player warns when a station has less
than two days left.

## Commercials and bumps

**Commercial breaks.** A standard station that is not commercial-free takes
its ads from the commercials library root.

- Break positions inside an episode come from chapter marks in the file where
  present, and from automatic detection otherwise.
- The station's **Break length** is a target. A break ends on a clip
  boundary.
- **Commercial pools**: tick the top-level folders this station may use.
  Leave all unticked to use every pool.
- **Era matching** is on by default. A show from 1985 prefers ads tagged
  1980s. Ads get their decade in the Commercial Vault (below). If a decade has
  too few ads, the picker widens to nearby decades and then to any ad. Turn it
  off house-wide under **Server**, tab **Features**.
- When the content planned for a slot comes up short, the station shows its
  "Be Right Back" media for the rest of the slot.

**The Commercial Vault** is at **Library Admin**, tab **Commercials**. There
you can:

- see how many ads each decade has,
- tag ads as seasonal, so they only play during their holiday's dates,
- split a long recording into single ads, and review the pieces before they
  join the library,
- import ads from an archive.org item, or from a video or playlist URL
  through yt-dlp.

Content note: importing downloads third-party material. You are responsible
for having the right to download and use it, and for following the source
site's terms.

### Stations without commercials

The station form's **Commercials** setting (also in Studio, under the
station's settings) has three choices:

- **Classic breaks** (the default): ad breaks, shows on the half hour.
- **No commercials, on the grid**: shows still start on :00 and :30, and each
  episode plays straight through. The time left in the slot is a few bumps
  (up to the station's break length), then the Station ID, then the Coming
  Up card just before the next show.
- **No commercials, back to back**: episodes of a **Fill a stretch of the
  day** rule play one after another, off the half hour, with only the Coming
  Up card between them (6:00, 6:23, 6:47 …). An episode that can't finish
  before the next fixed show doesn't start; that time gets bumps, the Station
  ID and the Coming Up card. Every day starts fresh at midnight.

On a back-to-back station, a scheduled show (an appointment slot) can start:

- **At the time**: exactly on time. The episodes before it stop early.
- **Around the time**: at the first break between episodes after that time
  (say 8:03), so the episode before it plays to its end. The run carries on
  after it.

The Guide shows several episodes of one show in a row as one cell, and a show
that doesn't start on the half hour with its start time ("7:23 Columbo").
**Just this once** in Studio swaps one episode of a run; the rest of the day
follows on after it.

**Bumps.** Put bump clips in a subfolder of your bumps root. On standard
stations, breaks are filled with commercials and bumps. A commercial-free
station still plays bumps. A playlist station can insert bumps on a timer
(`playlist_bumps_enabled` and `playlist_bump_cadence_minutes`).

Which bumps a standard station plays:

1. The folder set as **Bump folder** in the station form (section **Content
   source**), for example `AfterHours`.
2. If that is empty, the folder named exactly like the station, for example
   `bumps/KREV` for a station named `KREV`.
3. If there is no such folder, every bump, except those in folders named
   after other stations.

Several stations can share one bump folder.

**Coming Up Next.** A station can show a generated "Coming Up Next" card at
the end of each programme. Turn it on in the station form under
**Scheduling**. It takes effect at the next rebuild.

**Loudness.** Loudness leveling is on by default. It pulls loud ads toward
programme level at playback time.

## Built-in channels

The master creates these stations itself, each with its Krevon logo (you can
upload your own on the station's page). Their channel numbers are reserved:
you cannot give them to your own stations, and you cannot renumber them. You
can edit their display names and guide descriptions.

| Channel | Station | Notes |
|---|---|---|
| 1 | **Guide** | The Guide |
| 2 | **Weather** | Weather for one location |
| 3 | **PPV** | Pay-per-view movies |
| 4 | **Games** | Game rental browser |
| 5 | **TV Shows** | On-demand show library |
| 6 | **Music** | On-demand music library: artists, albums, playlists |
| 99 | **Studio** | On-TV station manager, behind a PIN |
| 401–410 | Game rental slots | Five NES and five SNES slots by default |

Most of these can be switched off under **Server**, tab **Features**. A
switched-off channel is hidden from the guide. Its number stays reserved.

### The guide (channel 1)

The guide shows what is on now and next on every visible channel. It uses the
schedules, so a station with no schedule shows its guide description instead.

- A channel marked **Hide from channel guide** does not appear, but still
  tunes by number.
- The portal has its own guide page: **Guide** in the sidebar. From there the
  master can also make a printable PDF guide.

### Weather (channel 2)

Current conditions, forecast and a radar map for one location. A new install
shows Indianapolis, Indiana until you change it.

1. Open **Server**, tab **Features**.
2. In the **Weather** section, search for your city, or enter a latitude and
   longitude.
3. Pick units, or leave them on automatic.
4. Save.

Forecast data needs no key. Severe-weather alerts work for locations in the
United States only. See [PRIVACY.md](../PRIVACY.md) for what is sent where.

### PPV (channel 3)

PPV lists the movies in your movies root. A viewer "rents" a movie with
credits.

- Each week starts with an allowance of 5 credits. A movie costs 1 credit.
  Watching it again in the same week is free. The allowance resets on Monday
  at midnight and does not roll over. Change it under **Server**, tab
  **Features**, section **Credits**.
- A rental that is stopped within the first 10 minutes is refunded.
- Movie titles, descriptions and posters are edited under **Movies** in the
  sidebar. An admin PIN, set there, is needed to grant bonus credits.
- Credits can be switched off on that page. Then every movie plays without a
  rental.

### Games (channel 4)

The Games channel lists the ROMs in your games root, by console. Renting a
game opens it on one of the slot channels.

- You supply the ROMs. Krevon ships none, and no console BIOS files.
- The player needs an emulator core for each console. Install cores on the
  TV: open the on-TV settings menu, section **Emulator Cores**. The player
  downloads the core from the libretro project.
- The weekly allowance is 10 game rentals, separate from PPV credits.
- NES and SNES are provisioned by default. Other consoles are added with the
  `games_rentals` key in `main_config.json`.

### TV Shows (channel 5)

An on-demand hub on the TV for the shows in your library. Browse, resume
where you left off, and let the next episode start by itself. It needs no
schedule. The same library is under **TV Shows** in the portal.

### Music (channel 6)

An on-demand hub on the TV for the music in your library. Browse by artist,
album or playlist and play what you pick; the remote's play/pause and
forward/back buttons control playback. It needs no schedule and plays from
your **music** library root. Until that root has music in it, the channel
says so and tells you where to add a folder. The **Music Channels** switch
under **Server**, tab **Features**, hides it together with your own music
stations.

### Studio (channel 99)

**Studio** lets you manage stations and lineups from the couch. It asks you
to set a 4-digit PIN the first time you open it on a TV.

## Music

Music on channel 6 plays your music on demand (see
[Built-in channels](#built-in-channels)). To make a music channel of your
own that plays by itself:

1. **Stations**, **+ New Station**, template **Music**.
2. A new Music channel plays your whole music folder (the **music** row of
   Library Roots). To play only part of it, a genre or one artist, open
   **Content source** and pick a subfolder for **Content directory** with
   **Browse**.
3. Pick a free channel number. Channel 6 belongs to Music.
4. Save.

A music station plays a random rotation and shows the artist, album, track
and cover art. Cover art comes from the files' embedded images. If a file has
none, the master looks the album up on MusicBrainz and the Cover Art Archive.

Music videos are video files. Put them in a folder mapped as the `other`
category and play them with a loop or playlist station. The station form has
a **Music video info strap** switch that shows artist and song details on
screen.

## Watching in a browser

**Watch Live TV** in the sidebar plays any channel in a browser on your home
network. The master encodes the stream when the first viewer tunes in, and
stops shortly after the last one leaves. By default it encodes at most two
channels at once. Tune the quality under **Stream Settings**.
