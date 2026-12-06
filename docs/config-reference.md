# Configuration reference

Krevon keeps its settings in JSON files in the `confs/` folder:

- `confs/main_config.json`: settings for this install (master or player).
- One file per station, for example `confs/my_station.json`.

Most settings have a page in the portal. Edit the files by hand only for keys
that have no page. After a hand edit, restart the master
(`docker compose restart`) or the player (`systemctl --user restart krevon`),
unless the key's description says the change is picked up live.

This page is generated from the code:

- `main_config.json` keys come from the `MainConfig` class in
  `krevon/main_config_schema.py`.
- Station keys come from `krevon/station_config_schema.json`.

Contents:

- [How `main_config.json` is read](#how-main_configjson-is-read)
- [`main_config.json` keys](#main_configjson-keys)
- [Retired keys](#retired-keys)
- [Settings stored elsewhere](#settings-stored-elsewhere)
- [Station config keys](#station-config-keys)

## How `main_config.json` is read

- Every key is optional. A missing key takes its default. An empty file is a
  valid configuration.
- An unknown key does not stop the server. It is ignored, and a warning is
  logged for it at every start. Keys that start with `_` are ignored silently,
  so you can use them as comments. So are the [retired keys](#retired-keys).
- Every key the code reads is declared in `MainConfig` and listed here. A
  test fails when code reads one that is not.
- A value of the wrong type is an error. The process logs which key is wrong
  (`main_config.json validation failed`) and exits.
- If the file is not valid JSON, the server starts in setup mode. The setup
  wizard then says what is wrong and refuses to save over the file. See
  [troubleshooting.md](troubleshooting.md).
- For the API keys, the order of precedence is: environment variable, then
  `runtime/secrets.json`, then `main_config.json`.
- Each box has its own `main_config.json`. A player does not copy the
  master's file.

"Type" below uses JSON terms. "Object" is a JSON object (`{...}`).

## `main_config.json` keys

### Role and identity

| Key | Type | Default | Meaning |
|---|---|---|---|
| `role` | string | `"standalone"` | What this box is: `"master"` (owns the library and schedules), `"player"` (a TV that syncs from a master) or `"standalone"` (one box that does both). The setup wizard sets it. |
| `master_url` | string or null | `null` | On a player: the master's address, for example `http://192.168.1.50:7979`. Must start with `http://` or `https://`. Required when `role` is `"player"`. |
| `bonjour_name` | string or null | `null` | Display name of this box. Used for mDNS advertising and shown when a TV asks to pair. If unset, the host name is used. |
| `bonjour_enabled` | boolean | `true` | Advertise this box on the LAN with mDNS (service `_krevon._tcp`). |
| `setup_complete` | boolean | `false` | Marker written by the setup wizard. While it is `false` the box starts in setup mode. A config that already has `role` or `master_url` gets the marker added automatically. |

### Network and server

| Key | Type | Default | Meaning |
|---|---|---|---|
| `server_host` | string | `"0.0.0.0"` | Address the HTTP server binds to. |
| `server_port` | integer | `7979` | Port the HTTP server listens on. A TV's setup wizard starts it at 7978, so a server and a TV can share one computer; a Linux TV set up before December 2026 may have 7979. The wizard accepts 1024 to 65535. The container's health check asks this port. |
| `trusted_hosts` | list of strings | `[]` | Extra host names this install answers to, such as a tunnel or reverse-proxy name (`"tv.example.com"`). Requests addressed to any other non-local name are refused. Signing in at a name, or a paired TV using it, adds it automatically. |
| `require_paired_players` | boolean | `true` | Master: TVs must be paired before they may download the database, the configs or the media-library key. Leave on. Off exists for upgrading a running household: turn it off, pair every TV, turn it back on. |
| `request_guard_report_only` | boolean | `false` | Upgrade aid. When `true`, the page-origin and host-name checks log what they would refuse instead of refusing it. |

### Time

The server's time zone is not a key in this file. It is the `TZ` environment
variable (see [install-master.md](install-master.md)); on a player it is the
box's own time zone.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `time_format` | string | `"24h"` | Not read by any code in this repository (the guide window that used it is gone). Old configs that carry it — `"12h"`, `"24h"` or a `strftime` pattern — still load. |
| `date_time_format` | string | `""` | Timestamp format. Empty means: the `KREVON_TS` environment variable if set, otherwise `%Y-%m-%dT%H:%M:%S`. No other code in this repository reads it. |
| `day_parts` | object or null | `null` | Named parts of the day. Each entry is `"name": {"start_hour": 0-23, "end_hour": 0-23}`. A range whose end is lower than its start wraps through midnight. Default when unset: `morning` 6–10, `daytime` 10–18, `prime` 18–23, `late` 23–2, `overnight` 2–6. |

### Paths and storage

| Key | Type | Default | Meaning |
|---|---|---|---|
| `db_path` | string | `"runtime/krevon_fluid.db"` | The SQLite database file. |
| `channel_socket` | string | `"runtime/channel.socket"` | File the player reads channel-change commands from. |
| `status_socket` | string | `"runtime/play_status.socket"` | File the player writes its playback status to. |
| `standby_image` | string | `"runtime/standby.png"` | Default image shown while a channel is loading. A station can set its own. |
| `library_roots` | object | see below | Maps a content category to the folder to scan. See [Library](#library). |

### Library

| Key | Type | Default | Meaning |
|---|---|---|---|
| `library_roots` | object | `{"shows": "/app/media/shows", "movies": "/app/media/movies", "commercials": "/app/media/commercials", "bumps": "/app/media/bumps", "music": "/app/media/music", "games": "/app/media/games"}` | Category to folder. Paths are as the server sees them (inside the container). Known categories: `shows`, `movies`, `specials`, `commercials`, `bumps`, `music`, `games`, `adult`, `other`. Edited on **Library Admin → Library**. |
| `library` | object | `{}` | Library scanner settings written by the portal. Today: `partial_hash_enabled` (boolean), a small content fingerprint used to tell renamed files apart. |
| `library_rescan_interval_seconds` | integer | `3600` | How often the background task rescans the library roots. |
| `library_live_tmdb_enabled` | boolean | `true` | Let the scanner look up movies on TMDB during a scan when they have no `.nfo` file and no cached result. Needs a TMDB key. `false`: only cached results are used. |
| `library_live_tmdb_budget_per_scan` | integer | `25` | Most TMDB lookups in one scan. The rest wait for the next scan. |
| `library_live_tmdb_first_scan_budget` | integer | `5000` | The same budget for the first scan of a new install. |
| `normalize_titles` | boolean | `true` | Clean up titles derived from file names. |
| `title_patterns` | list of objects | `[]` | Custom rules for deriving a title from a file name. Each entry: `{"pattern": "<regular expression>", "group": <capture group number>, "description": "<optional note>"}`. An entry with an invalid expression is skipped with a warning. |
| `tmdb_api_key` | string | `""` | TMDB API key. The key saved on the **API Keys** page (in `runtime/secrets.json`) takes precedence, and the page asks you to remove this one. |
| `tmdb_enabled` | boolean | `true` | `false`: skip TMDB enrichment of shows and episodes even when a key is set. |
| `tvdb_api_key` | string | `""` | TheTVDB API key, used to match episode titles. Like `tmdb_api_key`, the key saved on the **API Keys** page takes precedence. |
| `imvdb_api_key` | string | `""` | IMVDb app key for music-video details. Empty: details come from MusicBrainz only, without a director. Normally saved on the **API Keys** page. |
| `discogs_token` | string | `""` | Discogs personal access token, the first source for album and label on music videos. Empty: MusicBrainz only. Normally saved on the **API Keys** page. |
| `subtitles` | object or null | `null` | Subtitle download from OpenSubtitles. Shape: `{"enabled": false, "languages": ["en"], "opensubtitles_username": ""}`. Edited on the **API Keys** page. The OpenSubtitles password, and an API key of your own if you entered one (Krevon brings its own, so none is needed), are not here: they are in `runtime/secrets.json`. If an older file still has `opensubtitles_api_key` or `opensubtitles_password` in this block, the server moves them to the secrets file the first time it reads them. |
| `incoming` | object or null | `null` | Settings for the incoming queue: a folder (default `/app/media/incoming`) whose new files are identified and filed into the library. Keys include `enabled` (default `true`), `root`, `interval_seconds` (300), `startup_delay_seconds` (120) and `auto_file` (default `true`). |
| `library_health` | object or null | `null` | The nightly library check. Shape: `{"enabled": true, "hour": 4}`. |
| `genre_backfill` | object | `{}` | The task that fills in genres from TMDB. Shape: `{"enabled": true, "interval_seconds": 300, "per_tick_cap": 20, "startup_delay_seconds": 30}`. |
| `content_verify` | object or null | `null` | The task that checks episode numbering against transcripts. Shape: `{"enabled": true, "batch_episodes": 500, "interval_seconds": 900, "startup_delay_seconds": 600, "overnight_only": false}`. For `overnight_only` see [Overnight only](#overnight-only). |
| `tmdb_image_cache` | object or null | `null` | The task that copies TMDB images to the master. Shape: `{"interval_seconds": 300, "per_tick_image_cap": 50, "startup_delay_seconds": 30}`. |
| `tmdb_refresh` | object or null | `null` | The task that fetches details and artwork from TMDB again before they are six months old, which is as long as TMDB's terms allow them to be kept. Shape: `{"enabled": true, "max_age_days": 150, "requests_per_run": 20, "requests_per_hour": 200}`. `max_age_days` above 170 is treated as 170. It runs after each pass of `tmdb_image_cache`, only with a TMDB key and while the master is not busy. |
| `music_video_enrich` | object or null | `null` | The task that looks up music-video details. Shape: `{"enabled": true, "interval_seconds": 120, "per_tick_cap": 8, "max_attempts": 4, "backoff_hours": 12, "startup_delay_seconds": 45}`. |

### Scheduling

| Key | Type | Default | Meaning |
|---|---|---|---|
| `fallback_tag_id` | string or null | `null` | ID of the tag whose content fills slots that would otherwise be off the air with nothing authored. A station can override it. Unset (and no station fallback): a gap of up to an hour gets a station break, commercials and the station's bumps; a longer gap shows the off-air screen. Edited on **Server → Features**, section **Scheduling**. |
| `schedule_agent` | object or null | `null` | No longer used; accepted so older configs still load. The Auto-Extend page keeps schedules filled; its settings are in `runtime/auto_extend_config.json`. |
| `liquid_retention_days` | integer | `45` | Nightly clean-up: schedule blocks that have aired, and scheduling decision records, older than this many days are deleted. `0` or negative turns the pruning off. |
| `airtime_credit_interval_seconds` | integer | `60` | How often the task runs that records what actually aired and advances each show's "next episode" position. |
| `housekeeping_interval_seconds` | integer | `60` | How often the scheduled-tasks runner looks for due tasks. |
| `coming_up_bumper` | object | `{}` | Settings block for the task that renders "Coming Up Next" cards. Its shape is owned by that task. |
| `screens` | object | `{}` | The task that renders each channel's own screens into `runtime/screens/` for the TVs: the Station ID (shown instead of the black filler when a slot runs short), Goodnight and Off-air (when the channel is back and what is on first) and Stand-by. Shape: `{"enabled": true, "interval_seconds": 120, "per_tick_cap": 1, "startup_delay_seconds": 90}`. At most `per_tick_cap` clips a pass, never while the master is busy. `"enabled": false` stops new renders; the TVs keep playing what is already there, else the station's own file, else the shipped default. |

### Features

| Key | Type | Default | Meaning |
|---|---|---|---|
| `features` | object of booleans | see below | House-wide feature switches. Edited on **Server → Features**. A switched-off feature hides its channel from the guide. The channel number stays reserved. An installed [add-on](add-ons.md) can add a switch of its own. A key that neither Krevon nor an installed add-on knows is ignored and left in the file as written; the log names it once, at INFO. |

Keys inside `features`:

| Key | Default | Meaning |
|---|---|---|
| `ppv` | `true` | Pay-per-view (channel 3). |
| `games` | `true` | Game rentals (channel 4 and the rental slots). |
| `music` | `true` | Music (channel 6) and all stations of type `music`. |
| `tvshows` | `true` | TV Shows on demand (channel 5). |
| `loudness` | `true` | Loudness leveling on TVs and browser streams. Hides no channel. |
| `commercial_era_match` | `true` | House-wide default for era-matched commercials. A station can override it. Affects schedules generated from then on. |
| `legacy_grid` | `true` | Show the legacy grid editor tab on the Schedule pages. |
| `studio` | `true` | Studio, the on-TV station manager (channel 99). |

### Pay-per-view and game rentals

| Key | Type | Default | Meaning |
|---|---|---|---|
| `ppv_credits_per_week` | integer | `5` | Weekly PPV credit allowance. |
| `ppv_refund_grace_seconds` | integer | `600` | A rental stopped within this many seconds is refunded. |
| `ppv_credits_enabled` | boolean | `true` | `false`: PPV movies play without using credits. Existing rental records are kept. |
| `ppv_stream` | object or null | `null` | Settings for PPV playback in a browser. Keys: `enabled` (`true`), `subtitle_burn_in` (`false`), `video_height` (720), `video_fps` (30), `video_bitrate_kbps` (3000), `audio_bitrate_kbps` (128), `x264_preset` (`"veryfast"`), `hls_segment_seconds` (6), `max_concurrent` (4), `idle_timeout_seconds` (300). Edited on **Stream Settings**. |
| `game_weekly_allowance` | integer | `10` | Weekly game-rental credit allowance. A separate pool from PPV. |
| `game_refund_grace_seconds` | integer | `600` | A game rental stopped within this many seconds is refunded. |
| `game_credits_enabled` | boolean | `true` | `false`: games play without using credits. |
| `games_rentals` | object | `{"browse_channel": 4, "slot_channel_base": 401, "max_slots_per_system": 5, "systems": ["nes", "snes"]}` | The game rental channels. `browse_channel`: the Games channel. `slot_channel_base`: first channel of the slot pool. `max_slots_per_system`: slots created per console. `systems`: consoles to create slots for. Total slots = number of systems × slots per system; the last slot must stay below channel 999. Setting the key to `null` restores the default. It cannot be used to turn rentals off: use `features.games`. |

### Adult channels

| Key | Type | Default | Meaning |
|---|---|---|---|
| `adult_pin` | string | `""` | The 4-digit adult PIN as written by the setup wizard. It is copied into `runtime/secrets.json` the first time the adult pages are used. Empty: the feature is off until a PIN is set. |
| `adult_show_in_main_admin` | boolean | `false` | Show adult stations on the normal Stations page and in the channel guide. Off: they appear only on the PIN-gated Adult page. Tuning to their number works either way. |

### Live TV in a browser

These apply on the master. Most are edited on **Stream Settings**.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `livetv_enabled` | boolean | `true` | Allow browsers to watch channels as HLS streams. |
| `livetv_video_width` | integer | `1280` | Output width in pixels. |
| `livetv_video_height` | integer | `720` | Output height in pixels. |
| `livetv_video_fps` | integer | `24` | Output frame rate. Use 30 for content made at 29.97 frames per second. |
| `livetv_video_bitrate_kbps` | integer | `2000` | Video bitrate. |
| `livetv_audio_bitrate_kbps` | integer | `96` | Audio bitrate. |
| `livetv_x264_preset` | string | `"ultrafast"` | x264 speed preset. Faster presets use less CPU and compress less well. |
| `livetv_idle_timeout_seconds` | integer | `60` | The encoder stops this long after the last viewer leaves. |
| `livetv_max_concurrent_channels` | integer | `2` | Most channels encoded at once. One more is refused with "Too many active streams". |
| `livetv_multi_aspect_default` | boolean | `false` | Encode a 16:9 and a 4:3 version side by side for stations that have no setting of their own. About twice the CPU per channel. |
| `livetv_default_aspect` | string | `"16_9"` | Frame shape a station is encoded at when it has no `livetv_aspect` of its own: `"16_9"` or `"4_3"`. No page; set it in the file. |
| `livetv_subtitle_burn_in` | boolean | `false` | Draw the first subtitle track into the picture for all viewers. |
| `livetv_loudness_target_lufs` | integer | `-24` | Loudness target for loudness leveling, in LUFS. Used for TVs and browser streams. The on/off switch is `features.loudness`. |

### Local LLM and background analysis

Each block is read by its task on every pass, so a change is picked up
without a restart. On the **Features** page, section **Background work**
switches `enabled` inside `subtitle_ocr` and `overnight_only` inside
`media_segments`, `content_verify` and `chapter_detection`; section
**Local LLM** switches `enabled` inside `transcripts` and `break_judge`.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `transcripts` | object or null | `null` | Speech-to-text transcripts. Shape: `{"enabled": true, "batch_episodes": 12, "interval_seconds": 30, "startup_delay_seconds": 300, "model": "large-v3-turbo"}`. On unless `enabled` is `false`, but the task only does anything in an image built with `KREVON_TRANSCRIPTS=cpu` or `gpu`. In a default build the packages are missing and the task idles. |
| `break_judge` | object or null | `null` | LLM judging of commercial-break positions. Shape: `{"enabled": true, "batch_episodes": 8, "interval_seconds": 20, "startup_delay_seconds": 420, "model": "qwen2.5:14b-instruct-q4_K_M", "endpoint": "http://127.0.0.1:11434"}`. Idles when the endpoint does not answer. |
| `subtitle_translate` | object or null | `null` | English subtitles for foreign-language episodes, translated by the same LLM. Keys: `enabled` (`true`), `batch_files`, `interval_seconds` (20), `startup_delay_seconds` (300), `model`, `endpoint`. Model and endpoint default to the break judge's defaults. |
| `media_segments` | object or null | `null` | The task that finds intros and credits. Shape: `{"enabled": true, "interval_seconds": 90, "startup_delay_seconds": 120, "overnight_only": false}`. |
| `chapter_detection` | object or null | `null` | Detection of commercial-break points in the files a library scan added. Shape: `{"overnight_only": false}`. With `overnight_only` the scans outside the night window start nothing, and a scan inside it takes every file of the last seven days that has no chapters yet; the pass stops when the window closes. The environment variable `KREVON_CHAPTER_AUTO_DETECT=0` turns the automatic pass off altogether. |
| `subtitle_ocr` | object or null | `null` | Text recognition of image-based subtitle tracks. Shape: `{"enabled": true, "interval_seconds": 600, "per_tick_files_cap": 3, "languages": ["eng"], "startup_delay_seconds": 60}`. |

#### Overnight only

`media_segments`, `content_verify` and `chapter_detection` take
`"overnight_only": true`. The task then works only between 01:00 and
07:00, server time (the `TZ` of the container). `"overnight_hours": [start,
end]` sets other hours, 0–23, the end not included; an end below the start
wraps through midnight (`[22, 6]` is 22:00 to 06:00).

### Host profile

| Key | Type | Default | Meaning |
|---|---|---|---|
| `profile` | object or null | `null` | Written once, by the setup wizard, when a new master runs on a small server: a NAS (`KREVON_HOST` in `.env`), or a machine with 4 cores or fewer or less than 8 GB of RAM, in each case without a hardware video encoder. Shape: `{"name": "light", "reasons": ["no hardware encoder", "4 cores"], "settings": [...], "applied": "2026-11-28"}`. `settings` lists what the wizard set: `livetv_max_concurrent_channels` 1, `livetv_video_width` 960, `livetv_video_height` 540, `subtitle_ocr.enabled` false, `media_segments.overnight_only`, `content_verify.overnight_only` and `chapter_detection.overnight_only` true, `transcripts.enabled` false — each only where the file did not have it already. A setting switched on **Server > Features** leaves the list. A record, not a switch: changing it changes nothing else. See [install-master.md](install-master.md#synology-style-nas). |

### Backups

| Key | Type | Default | Meaning |
|---|---|---|---|
| `backup_auto_hour` | integer | `3` | Hour of the day (0–23, server time) for the daily database snapshot. A negative value turns daily snapshots off. |
| `backup_retention_count` | integer | `5` | How many unpinned snapshots of each kind to keep. In this release the value is applied when you create a snapshot on the Backups page. Automatic snapshots clean up to 5. |

### Weather

| Key | Type | Default | Meaning |
|---|---|---|---|
| `weather` | object or null | `null` | Weather channel settings: `latitude`, `longitude`, `label` (place name), `units` (`"imperial"` or `"metric"`; leave out for automatic by country) and `country_code`. Without the block the channel uses 39.7684, -86.1581, "Indianapolis, Indiana". Edited on **Server → Features**. |
| `weather_alert_enabled` | boolean | `true` | Per box: show the severe-weather alert popup on this TV. Set `false` on one player to silence it there. |

### Mac player updates

| Key | Type | Default | Meaning |
|---|---|---|---|
| `mac_updates` | object | `{}` | What this server offers its Mac players at `/updates/appcast.xml`. Shape: `{"source": "auto", "relay": true}`. `source` `"relay"`: the server downloads the Mac build its own release names (`krevon/client_builds.json`; never a newer one) from the release location (`RELEASE_URL` in `install/release-source.conf`, https://downloads.krevon.tv, the same address the server's own releases come from; emptied, nothing is downloaded), once a day at most and on **Check now**, and offers it after checking its manifest against the server release and each file's size and SHA-256 against the manifest. It keeps that build and one other in `runtime/updates/relay/`. `"local"`: the server offers the `appcast.xml` and files someone placed in `runtime/updates/` by hand, and downloads nothing. `"auto"`: `local` when such an `appcast.xml` exists, `relay` otherwise. `relay: false` stops all downloading; what is already held is still offered. The switch is on **Server → Features**. Only paired Macs and admins can read the feed and download the files. See [install-player.md](install-player.md#updating-a-mac-player). |
| `windows_updates` | object | `{}` | The same for Windows TVs, at `/updates/windows/latest.json`. Shape: `{"source": "auto", "relay": true}`. `"relay"`: the server downloads the Windows build its own release names (`krevon/client_builds.json`) into `runtime/updates/windows/relay/<number>/`, after checking that its `latest.json` is signed with Krevon's release key and carries exactly the manifest the release names, and that the installer has that manifest's size and SHA-256. `"local"`: the `latest.json` and installer someone placed in `runtime/updates/windows/` by hand. `"auto"`: `local` when such a `latest.json` exists, `relay` otherwise. `relay: false` stops all downloading. The switch is on **Server → Features**, with the Mac one. |

### Player

These matter on a player box.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `recall_last_channel` | boolean | `true` | Start on the channel that was on when the player last ran. `false`: start on the first channel. |
| `player_hwdec` | string | `"no"` (Windows: `"auto-safe"`) | Hardware video decoding in the player. On Windows, when the file has no `player_hwdec`, the GPU decodes (`"auto-safe"`: NVIDIA and AMD cards were tried, a third of the CPU of software); `"no"` turns it off. On Linux: `"no"` is software decoding. `"direct"` decodes on the GPU and keeps the picture there (Qt on EGL, the web channels on ANGLE; the log says `hardware decoding: direct`); tried on Intel graphics only, and a start after one that stopped early falls back to software by itself. `"auto-safe"` (or another value of mpv's `hwdec` option) is passed to mpv as it is; on Linux it decodes on the GPU and copies each frame back, which saves little. |
| `player_auto_update` | boolean | `true` | A Linux TV updates itself to its server's version at night (03:00–05:00, the TV's clock). `false` leaves updates to **Update now** in the TV's Settings → Software Update. |
| `server_update_notices` | boolean | `true` | When the server this TV plays from has a newer Krevon available, the TV shows a notice when its Guide or Settings opens, until someone dismisses it with OK or Back (once per version). `false` turns the notices off on this TV. The switch is in the TV's Settings → Software Update. |
| `sync_auto_interval_seconds` | number | `3600.0` | How often a player syncs from the master. `0` turns automatic sync off. Values below 60 are raised to 60. |
| `sync_min_interval_seconds` | number | `10.0` | Shortest allowed gap between two syncs. Protects the player's database while it is in use. |
| `master_db_path` | string | `"/mnt/krevon/runtime/krevon_fluid.db"` | Local path to the master's database file, for a player that has the master's `runtime` folder mounted. |
| `cached_media_secret` | string | `""` | The media-library key the player fetched from the master, kept so the player can still play if the master is down at start. Managed by the player. Never put a real key in a file you share. |
| `start_mpv` | boolean | `true` | Declared in the schema. Not read by any code in this repository. |
| `video_seek_timeout` | integer | `10` | Declared in the schema. Not read by any code in this repository. |

## Retired keys

Older versions wrote these keys. Nothing reads them. A file that still has
one loads without a warning; you can delete the key.

| Key | What it was |
|---|---|
| `time_zone` | The time zone picked in the setup wizard. It never took effect: the server's zone is the `TZ` environment variable. The wizard now shows the server's clock instead of asking. |
| `kiosk_mode` | The player wizard's "Kiosk mode + autostart" switch. The Linux player never acted on it. See [install-player.md](install-player.md#autostart) for starting the player at boot. |

## Settings stored elsewhere

| File | What it holds |
|---|---|
| `runtime/secrets.json` | API keys saved in the portal (including the OpenSubtitles API key and password), PINs, the media-library key |
| `runtime/auto_extend_config.json` | Auto-Extend: `enabled` (`true`), `trigger_within_days` (7, range 1–90), `extend_by` (`"week"`; `"day"`, `"week"` or `"month"`), `check_interval_minutes` (60, range 5–1440) |
| `runtime/users.json` | Portal accounts |
| `runtime/paired_players.json` | Approved TVs (master) |
| `runtime/trusted_hosts.json` | Host names learned automatically |
| `runtime/player_settings.json` | Per-TV settings on a player, including `disabled_channels`, the list of channel numbers hidden on that TV |
| `runtime/master_pairing.json` | A player's pairing token |
| `runtime/cf_access.json` | Optional Cloudflare Access service token on a player |
| `runtime/last_version.json` | The version number that last ran. When it differs at start, the master takes a `preUpgrade` database snapshot. |
| `confs/main_config.json.before-setup` | Copy of the previous `main_config.json`, kept each time the setup wizard saves over an existing file |
| `confs/guide.json` | Look of the Guide (colours, text sizes) |

Environment variables and the build options `KREVON_TRANSCRIPTS` and
`KREVON_BUILD` are listed in [install-master.md](install-master.md).

## Station config keys

A station file has one top-level key, `station_conf`, holding the keys below.
`network_name` and `channel_number` are required. Use the station form in the
portal where you can. It writes the same file.

```json
{
  "station_conf": {
    "network_name": "KREV",
    "channel_number": 10,
    "network_type": "standard"
  }
}
```

### Identity and guide

| Key | Type | Meaning |
|---|---|---|
| `network_name` | string | Required. Short name shown on the channel banner. Renaming it also renames the station's config file. |
| `channel_number` | integer | Required. The number viewers tune to. Must be unique across all stations. |
| `network_type` | string | Kind of channel: `standard`, `web`, `guide`, `loop`, `playlist`, `streaming`, `music` or `emulator`. Default `standard`. `guide` and `emulator` stations are created by Krevon only. |
| `hidden` | boolean | Hidden channels still tune by number but are left out of the guide and of channel up/down. |
| `guide_description` | string | Text shown on the guide row for channels without scheduled blocks (web, loop, streaming, guide). |
| `channel_logo` | string | Path to the channel's logo image, shown on the channel-info banner. Relative to the master's folder, for example `runtime/channel_logos/mylogo.png`. Optional. |
| `info_banner_title` | string | Fallback title for the channel-info banner when no programme information is available. Defaults to `network_name`. |
| `info_banner_subtitle` | string | Fallback second line for the channel-info banner. |

### Content sources

| Key | Type | Meaning |
|---|---|---|
| `content_dir` | string | Folder the channel plays from. Used by `loop` and `music` stations. Standard stations get content through tags and the library roots instead. |
| `uses_library` | boolean | `true`: the station takes its content from the library (library roots and tags) instead of scanning its own `content_dir`. Set by the Standard template. |
| `library_filter` | object or null | PPV stations. Which library entries the channel lists, as `{"category": "movies", "tag": "..."}`. Unset: every movie in the library. `null`: list the files in `content_dir` instead. |
| `loop_shuffle` | boolean | Loop stations. `true`: shuffle the files each time the channel is tuned. `false` (default): play in alphabetical order by title. |
| `playlist_dir` | string | Playlist stations. Path relative to a media root, for example `shows/My Mix Folder`. The folder and all its subfolders are used. Must be inside one of your library roots. |
| `playlist_bumps_enabled` | boolean | Playlist stations. Insert bumps between videos. Default `false`. Needs `bump_dir` and `playlist_bump_cadence_minutes`. |
| `playlist_bump_cadence_minutes` | integer | Playlist stations. Minimum minutes between bumps. Bumps only go between videos. `0` turns bumps off for this station. |
| `bump_dir` | string | Folder of bump videos in the bumps library, for example `AfterHours` (`bumps/AfterHours` and the folder's full path work too). Standard stations play only this folder's bumps. Unset: the folder named after the station, else every bump. Playlist stations need it when bumps are on. |
| `commercial_dir` | string | Folder of commercial videos, relative to the commercials library root, for example `commercials/80s`. |
| `commercial_pools` | list of strings | Top-level folders under the commercials root this station may use. Empty: every pool. Files directly in the commercials root are available too, unless the next key says otherwise. |
| `commercial_pools_exclude_default` | boolean | `true`: leave out the commercials that sit directly in the commercials root. Only meaningful when `commercial_pools` names at least one pool. Default `false`. |
| `media_filter` | string | `video`, `audio` or `mixed`. Default `video`. |
| `fallback_tag_id` | string or null | This station's fallback tag, overriding the global one. Unset: the global one. If neither is set, a gap of up to an hour gets a station break (commercials and bumps; commercial-free stations excepted) and a longer one the off-air screen. |
| `fallback_tag` | string | Legacy fallback tag by name. Prefer `fallback_tag_id`. Kept for old configs. |

### Scheduling and commercial breaks

| Key | Type | Meaning |
|---|---|---|
| `schedule_increment` | integer | Slot grid spacing in minutes. Typical: 30 or 60. |
| `schedule_offset` | integer | Minutes past the hour where the slot grid starts. Default 0. |
| `scheduler_version` | string | Which schedule generator builds the station: `v2` (lineup rules; set by the Standard template) or `v1` (the original grid). Leave it as created. |
| `break_strategy` | string | Where commercial breaks go within a block. `standard`: between segments at natural cut points. `end`: only after the programme. `center`: only mid-programme. |
| `break_duration` | integer | Target seconds per commercial break. The actual length ends on the next clip boundary. |
| `break_mode` | string | Break quality mode. `scheduled` (default): always fill the planned breaks. `natural`: a mid-show break only where a break point is proven; otherwise the commercials air after the show. `end`: commercials at the end, no mid-show breaks. Takes effect at the next schedule rebuild. |
| `natural_breaks_min_confidence` | number | 0 to 1. How confident the detector must be for a scene cut to count in `natural` mode. Default 0.7. |
| `coming_up_bumper` | boolean | Play a generated "Coming Up Next" card at the end of each programme. Default `false`. Takes effect at the next schedule rebuild. |
| `mid_show_promo` | boolean | Also open the last break inside each show with the same card. Needs `coming_up_bumper`. Default `false`. |
| `squeeze_credits` | boolean | Shrink the end credits into a box and show what is next around them. Default `false`. |
| `overrun_bleed` | boolean | An episode a few minutes longer than its slot keeps running; the next show starts late and catches up out of its commercials. Default `true`. `false`: the long episode takes the next slot too. |
| `music_video_info` | boolean | Show the music-video info strap (song, artist, album, label, director) on items classified as music videos. Default `false`. |
| `commercial_free` | boolean | `true`: no commercials on this channel. |
| `commercial_era_match` | boolean | Match commercials to the era of the show. On by default. `false` opts this station out. Affects schedules generated from then on. |
| `commercial_era_tolerance` | integer | How many decades of slack when era-matching. `0` (default): the same decade, widening by one decade if that pool is thin. |
| `commercial_era_strict` | boolean | `true`: never fall back to ads from another era; show a station ident or "be right back" instead. Default `false`. |
| `day_templates` | object | Named day schedules that the day keys can refer to. Each template maps hour slots to slot settings (see [Slot settings](#slot-settings)). |
| `monday` … `sunday` | string or object | Seven keys, one per day. Either the name of a day template, or an object that maps hour slots to slot settings. |
| `slot_overrides` | object | Named sets of slot settings that a slot can refer to with `overrides`. |
| `tag_overrides` | object | Slot settings applied whenever content from a given tag is chosen. Keyed by tag. |

### Off-air and filler media

| Key | Type | Meaning |
|---|---|---|
| `standby_image` | string | Image shown while the channel is loading. Default `runtime/standby.png`. Left at the default, the channel shows its own generated Stand-by ("Tuning <channel>") once the master has made it. |
| `be_right_back_media` | string | Filler shown when the planned content is shorter than its slot. Default `runtime/brb.png`, a black frame, which the TVs replace with the channel's Station ID (logo, name and number) once the master has made it. A filler of your own plays as it is. |
| `sign_off_video` | string | Played once when the channel goes off the air, before the off-air loop. Default `runtime/signoff.mp4`. Left at the default, the channel shows its own generated Goodnight ("That's all for tonight", when it is back and what is on first). |
| `off_air_video` | string | Looped while the channel is off the air. Default `runtime/off_air_pattern.mp4`. Left at the default, the channel shows its own generated Off-air screen ("<channel> returns at <time>"). |

### Picture

| Key | Type | Meaning |
|---|---|---|
| `video_keepaspect` | boolean | `true`: keep the original aspect ratio, with bars if needed. `false`: stretch to fill. |
| `panscan` | number | Zoom and crop, 0 to 1. `1.0` fills the screen by cropping the edges. `0` (default) keeps the full frame. |
| `video_scramble_fx` | string | Optional scrambled-picture effect, the look of a cable channel you do not subscribe to. One of `horizontal_line`, `diagonal_lines`, `static_overlay`, `pixel_block`, `color_inversion`, `severe_noise`, `wavy`, `random_block`, `chunky_scramble`, `spicy`. |
| `livetv_multi_aspect` | boolean or null | Browser streams. `true`: always encode a 16:9 and a 4:3 version of this station side by side. `false`: never. Unset: follow `livetv_multi_aspect_default` in `main_config.json`. |
| `livetv_aspect` | string | Browser streams. Frame shape this station is encoded at: `16_9` or `4_3`. Unset: `livetv_default_aspect` in `main_config.json`. No form field; set it in the file. |

### Web and guide stations

| Key | Type | Meaning |
|---|---|---|
| `web_url` | string | The page a `web` station loads. A path on the Krevon server (for example `/static/weather/`) or a full URL. |
| `web_app` | string | Marks a web station that is one of Krevon's own on-TV apps. `music` is Music (channel 6): the player keeps audio playing under the page and the remote's playback buttons drive it. Set by Krevon; leave it unset on your own web stations. |
| `web_inject_js` | string | JavaScript the player runs in the page after it loads, for example to press a play button. |
| `web_inject_delay` | integer | Milliseconds to wait after page load before running `web_inject_js`. Default 3000. |
| `web_inject_poll` | integer | Milliseconds between repeat runs of `web_inject_js` while the channel stays tuned. Default 30000. No form field; set it in the file. |
| `fullscreen` | boolean | Web stations open without browser controls. Default `true`. |
| `width` | integer | Render width in pixels for web stations and the guide. Unset: the display's size. |
| `height` | integer | Render height in pixels. Unset: the display's size. |
| `messages` | list of strings | Guide stations. Lines of text shown in the top half when nothing is on, in rotation. |
| `images` | list of strings | Guide stations. Your own pictures, shown in rotation with `messages` when nothing is on, for example `runtime/guide_images/beach.png`. None ship; empty, the guide shows the Krevon card with your messages. |
| `play_sound` | boolean | Guide stations. `true`: play `sound_to_play` in the background. |
| `sound_to_play` | string or list of strings | Guide stations. One sound file, or several to shuffle. |
| `scroll_speed` | number | How fast the guide scrolls. Higher is faster. |
| `auto_scale` | boolean | Guide stations. Work out the UI scale from the screen width, against a 1920-pixel baseline. |
| `ui_scale` | number | Guide stations. Manual UI scale, used when `auto_scale` is off. `1.0` is the 1080p baseline. |
| `schedule_font_size` | number | Guide stations. Base text size for show titles in the grid, in points. |
| `network_font_size` | number | Guide stations. Text size for the channel column. Unset: follows `schedule_font_size`. |
| `top_section_ratio` | number | Guide stations. Share of the screen height given to the top section, 0 to 1. Set to 0.5 on the built-in guide. No form field. |

### Streaming stations

| Key | Type | Meaning |
|---|---|---|
| `streams` | list of objects | The streams a `streaming` station plays. Each entry needs `url` (a URL) and `duration` (integer, seconds). `title` is an optional note shown only in the station editor. |

### Emulator stations

Emulator stations are created by the game-rental feature. You do not normally
edit these.

| Key | Type | Meaning |
|---|---|---|
| `emulator_system` | string | Console family: `nes`, `snes`, `genesis`, `n64` or `ps1`. Sets defaults for the core and ROM folder. The schema notes that only NES is fully supported and the others are placeholders. |
| `emulator_core` | string | Name of the libretro core, for example `nestopia_libretro`. |
| `emulator_rom_dir` | string | Folder with ROM files, usually under the games library root, for example `games/nes`. |
| `emulator_rom` | string | Optional single ROM to start directly. Relative to `emulator_rom_dir` unless absolute. |
| `emulator_persist_state` | boolean | `true`: save the game state when tuning away and restore it when tuning back. Default `false`. Battery saves inside the game are kept either way. |

### Files Krevon writes

Leave these unset unless you need a custom location.

| Key | Type | Meaning |
|---|---|---|
| `runtime_dir` | string | Folder for this station's runtime files. Default `runtime/<station>`. |
| `catalog_path` | string | Path of the station's cached catalog file. Generated automatically. |
| `schedule_path` | string | Path of the station's cached schedule file. Generated automatically. |

### Slot settings

A slot is one cell of a day: an hour key such as `"20"` under a day key. The
same settings object is used in `day_templates`, `slot_overrides` and
`tag_overrides`.

| Key | Type | Meaning |
|---|---|---|
| `tags` | string or list of strings | The tag, or tags, this slot draws content from. |
| `random_tags` | boolean | Pick among several tags at random. |
| `event` | string | Special marker. `signoff`: play the sign-off video, then loop the off-air video. `offair`: dark, with no sign-off video. `continued`: this cell is part of the previous cell's longer block. |
| `overrides` | string | Name of an entry in `slot_overrides` to apply. |
| `sequence` | string | Name of a sequence. Content in a sequence plays in order, and the position is remembered. |
| `sequence_start` | number | Where in the sequence to start, from 0.0 to 1.0. |
| `sequence_end` | number | Where in the sequence to end, from 0.0 to 1.0. |
| `marathon` | object | Chance of a marathon. `chance`: probability from 0.0 to 1.0. `count`: number of episodes, at least 1. Both are required. |
| `schedule_increment` | integer | Slot spacing in minutes for this slot. |
| `break_strategy` | string | `standard`, `end` or `center`, for this slot. |
| `start_bump` | string | Path of a bump video to play at the start. |
| `end_bump` | string | Path of a bump video to play at the end. |
| `bump_dir` | string | Bump folder for this slot. |
| `commercial_dir` | string | Commercial folder for this slot. |
| `commercial_pools` | list of strings | Commercial pools for this slot. Empty or missing: all pools. |
| `video_scramble_fx` | string or `false` | A scramble effect for this slot (same values as above), or `false` to turn scrambling off. |

### Keys that are not listed

Every key the station form, the station templates and the built-in channels
write is in the schema and listed above; a test fails when one of them gains
a key the schema lacks. The schema does not forbid other keys: a key of your
own in a station file is kept and ignored.
