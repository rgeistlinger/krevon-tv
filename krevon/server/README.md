# The Krevon server

This folder is Krevon's HTTP server: the web portal, the pages the TVs show,
and the API behind both. The master runs it (`headless_server.py`), and every
Linux player runs the same code on its own port for the remote control and
the on-TV pages. The default port is 7979 (`server_port` in
`confs/main_config.json`).

This page is a map, not a reference. The reference is generated from the
code: see [The API reference](#the-api-reference).

## How it is organised

| Path | What it is |
|---|---|
| `server.py` | The FastAPI application (`fapi`), its middleware, and the few routes that serve pages and files: `/`, `/remote`, `/livetv`, `/static/…`, `/updates/…` and the image folders under `/runtime/…`. |
| `api/` | One module per subject, each with its own router. `api/__init__.py` collects them and `server.py` registers them all. |
| `api_version.py` | The `X-Krevon-API-Version` check, and the version numbers that `GET /version` reports. |
| `static/` | The portal's pages, the on-TV pages, and the stylesheets, scripts and fonts they use. Nothing is loaded from another site. |

The routes are grouped by the first part of the path:

| Paths | Subject | Module in `api/` |
|---|---|---|
| `/library/…` | The media library: shows, movies, music and games, their artwork and lookups; playback and watch progress for the on-demand pages | `library.py`, `library_retire.py`, `web_playback.py` |
| `/system/…` | Health, logs, backups, API keys, features, paired TVs, database sync for the players, adult-content and channel settings | `system_health.py`, `logs.py`, `backups.py`, `secrets.py`, `credentials.py`, `features.py`, `clients.py`, `pairing.py`, `setup.py`, `adult.py`, `auto_extend.py`, `channel_logos.py`, `livetv_admin.py`, `ppv_admin.py`, `credits_admin.py`, `now_showing.py`, `weather.py` |
| `/player/…` | What a TV is doing, and commands for it: channel, volume, playback | `player.py` |
| `/stations/…`, `/schedules/…`, `/summary/…`, `/catalogs/…`, `/build/…`, `/v2/…` | Stations, their schedules and their content | `stations.py`, `schedules.py`, `summary.py`, `catalogs.py`, `build.py`, `scheduler_v2.py` |
| `/programming/…`, `/sequences/…`, `/pool-calendar/…`, `/tags/…` | Planning what airs when | `programming.py`, `sequences.py`, `pool_calendar.py`, `tags.py`, `tag_metadata.py` |
| `/admin/…` | Commercials and transcoding | `commercials.py`, `transcode.py` |
| `/incoming/…`, `/housekeeping/…`, `/library-health/…` | New files waiting to be filed, clean-up, and the library's health checks | `incoming.py`, `housekeeping.py`, `library_health.py` |
| `/ppv/…`, `/games/…`, `/studio/…` | The PPV channel, game rentals and the Studio channel | `ppv.py`, `game_rentals.py`, `studio.py` |
| `/media/…`, `/livetv/…` | Video files for the players, and channels streamed to a browser | `media.py`, `livetv.py` |
| `/watch-progress/…`, `/export/…`, `/weather/…` | Resume positions, the printable guide, the weather channel's data | `watch_progress.py`, `exports.py`, `weather.py` |
| `/auth/…` | Sign-in, sign-out, users and their capabilities | `auth.py` |
| `/version` | Product version, API version and build | `version.py` |

A player answers the same routes from its synced copy of the master's
database. Routes that change the household's data refuse to run on a player
(`api/role_guard.py`) and point the caller at the master.

## The API reference

The server builds its own reference from the code.

- `/openapi.json` is the machine-readable description of every route. It is
  always available and needs no sign-in. It describes the routes; it does not
  let a caller past a route's own checks.
- `/docs` (an interactive page, Swagger UI) and `/redoc` (the same list as a
  document) are **off by default**. They are FastAPI's stock pages, and the
  browser that opens them fetches their script, stylesheet and fonts from
  other sites (`cdn.jsdelivr.net`, `fastapi.tiangolo.com`,
  `fonts.googleapis.com`) — which Krevon's own pages never do. To turn them on
  while developing, start the server with `KREVON_API_DOCS=1` in its
  environment. A request sent from `/docs` is refused exactly as it would be
  from anywhere else.

## Who may call what

There is no single API key. Each route states what it needs, and the checks
live in `krevon/auth.py`:

- **A signed-in user.** `POST /auth/login` with a user name and password sets
  the session cookie `krevon_session`. Routes that change stations,
  schedules, the library, users or keys ask for a signed-in user with the
  matching capability, or for an admin. Without one they answer 401 or 403.
- **A paired TV.** A player that an admin approved on the **Clients** page
  holds a long random token and sends it in the `X-Krevon-Player-Token`
  header. That token, or an admin session, is what the master asks for before
  it hands out the schedule database, the station configs and the
  media-library key (`/system/pairing/…` is how a TV gets paired).
- **The media-library key.** Video files under `/media/…` are served to
  callers that send the key in the `X-Krevon-Media-Auth` header.
- **Nobody in particular.** Reading what is on, and controlling a TV (channel,
  volume, the web remote), need no sign-in on the home network, like a
  physical remote.

Two checks run before any route. A request addressed to a host name the
server does not know is refused with 421, and a state-changing request sent
by a web page that is not one of Krevon's own is refused with 403. A client
may send `X-Krevon-API-Version`; the server answers 426 if the two cannot
work together. `GET /version` is exempt and tells a client what the server
speaks.

[SECURITY.md](../../SECURITY.md) says what is protected and what is assumed.

## Further reading

The guides are in the repository's `docs/` folder:

- `docs/install-master.md` and `docs/install-player.md`: installing the two
  halves.
- `docs/first-channel.md`: from an empty install to something on air.
- `docs/config-reference.md`: every key in `main_config.json` and in a
  station file.
- `docs/optional-services.md`: API keys, local LLM, GPU, remote access.
- `docs/troubleshooting.md`.

[PRIVACY.md](../../PRIVACY.md) lists every connection the server makes to the
outside. [THIRD_PARTY_NOTICES.md](../../THIRD_PARTY_NOTICES.md) lists the
software and data it builds on.
