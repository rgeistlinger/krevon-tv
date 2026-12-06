"""First-Run Setup endpoints.

Backs the shared /static/setup.html wizard. Three routes:

  * GET  /system/setup/status   — wizard polls to check if setup is
                                  still needed (e.g. after submit
                                  the page can show "complete").
  * GET  /system/setup/token    — localhost-only. Returns the live
                                  setup token so the TV-side QML
                                  wizard can render it as a QR
                                  payload or 6-digit display.
  * POST /system/setup/save     — validates payload + token, writes
                                  confs/main_config.json with the
                                  setup_complete marker, then exits
                                  the process so systemd restarts
                                  cleanly into normal mode.

The save handler is intentionally strict: it refuses to overwrite a
config that ALREADY has setup_complete=true (preventing a hostile
LAN actor from re-pointing a configured player at their master).
To genuinely re-run the wizard an admin removes the marker by hand
or via a future "Reset Setup" admin endpoint.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import sys
import threading
import time
from typing import Optional

from fastapi import APIRouter, HTTPException, Request

from krevon import install_kind, setup_state

router = APIRouter(prefix="/system/setup", tags=["setup"])
_log = logging.getLogger("Krevon.setup_api")


# The setup token is six digits: without a limit, a device on the network
# could try them all. Five wrong tries from one address lock that address
# out for 15 minutes; thirty wrong tries from anywhere lock out every
# remote attempt for 15 minutes (an address can be changed). The wizard
# on this computer itself needs no token, so it is never locked out.
from krevon.server.api._rate_limit import AttemptLimiter, client_ip  # noqa: E402

_SETUP_TOKEN_LIMIT = AttemptLimiter(
    max_failures=5, window_seconds=900, lockout_seconds=900,
    name="wrong setup token",
)
_SETUP_TOKEN_LIMIT_ALL = AttemptLimiter(
    max_failures=30, window_seconds=900, lockout_seconds=900,
    name="wrong setup token",
)
_ALL_CALLERS = "*"


def _require_setup_token(request: Request) -> None:
    """403 unless the request carries the live setup token; 429 while
    locked out after too many wrong ones."""
    ip = client_ip(request)
    _SETUP_TOKEN_LIMIT_ALL.check(_ALL_CALLERS)
    _SETUP_TOKEN_LIMIT.check(ip)
    provided = request.headers.get("X-Krevon-Setup-Token")
    if not setup_state.verify_token(provided):
        _SETUP_TOKEN_LIMIT.record(ip, ok=False)
        _SETUP_TOKEN_LIMIT_ALL.record(_ALL_CALLERS, ok=False)
        raise HTTPException(status_code=403, detail="setup token missing or incorrect")
    _SETUP_TOKEN_LIMIT.record(ip, ok=True)


@router.get("/discover")
async def discover_masters(timeout: float = 2.5):
    """Bonjour browse for Krevon masters on the LAN.

    Runs a synchronous zeroconf ServiceBrowser for `timeout` seconds
    (default 2.5s — long enough to catch most LAN responses, short
    enough that the wizard's "Browse" click feels instant). Filters
    discovered services down to those whose TXT record advertises
    role=master AND setup_required=false (a player still in setup
    mode would advertise itself too — we don't want to point users
    at another unconfigured box).

    Returns: { "masters": [ {name, host, ip, port, url, role}, ... ] }
    Empty list if zeroconf isn't installed or nothing answered.

    The wizard surfaces this via the "Browse" button on the master-
    URL step. User picks one → URL field auto-fills, normal /system/
    health validation still runs on Next.
    """
    if not setup_state.is_setup_required():
        # Only the wizard uses this; afterwards it would show anyone the
        # library's folders or start a network search (review 2026-12-04).
        raise HTTPException(status_code=409, detail="setup already complete")
    from krevon import server_discovery
    if not server_discovery.available():
        return {"masters": [], "error": "zeroconf package not installed"}
    try:
        import asyncio
        # Synchronous zeroconf work (it listens for `timeout` seconds), in a
        # thread so it blocks neither uvicorn's event loop nor the bounded
        # sync-handler threadpool.
        found = await asyncio.to_thread(server_discovery.browse, timeout)
    except Exception as e:
        _log.warning("discover failed: %s", e)
        return {"masters": [], "error": str(e)}
    # Strict role=master filter: the user is picking the master here;
    # surfacing players/standalones risks misconfiguration. A master still
    # in setup mode is skipped too (nothing to point a TV at yet).
    discovered = [
        {k: s[k] for k in ("name", "host", "ip", "port", "url", "role")}
        for s in found
        if s["role"] == "master" and not s["setup_required"]
    ]
    return {"masters": discovered}


@router.get("/status")
def get_setup_status():
    """Wizard polls this on load to decide:
      - whether to run at all (`setup_required`)
      - which mode-select options to show (`supports_master` /
        `supports_player`)

    The Linux Docker entrypoint supports both roles (a krevon Linux
    box can be configured as a Krevon server OR as a player pointing
    at one). Mac SetupRoutes overrides this in its own /status so
    the Mac wizard hides the server option (Mac is player-only).
    """
    return {
        "setup_required": setup_state.is_setup_required(),
        "config_path": setup_state.CONFIG_PATH,
        # The Windows player is player-only; a Windows machine becomes a
        # server through the Krevon Server app (2026-11-30), which says so
        # with KREVON_INSTALL=windows-app.
        "supports_master": (sys.platform != "win32"
                            or install_kind.kind() == install_kind.WINDOWS_APP),
        # The Mac and Windows server apps are servers only: a computer
        # becomes a TV by installing the player app. Their wizard asked
        # "Server or Player?" all the same (2026-12-03, a fresh Windows
        # install asked a question that has only one answer there), so
        # it now goes straight to the server's steps.
        "supports_player": not install_kind.is_server_app(),
        # Set when main_config.json exists but can't be parsed: the
        # wizard shows it and refuses to save (it would overwrite the file).
        "config_error": setup_state.config_error(),
        # The master wizard creates the first admin account unless one
        # exists already (a re-run on a box that was set up before).
        "admin_exists": _admin_exists(),
        # KREVON_MEDIA_DIR is set inside the container by the
        # docker-compose bind mount. Wizard surfaces it as the root
        # of the library-roots scanner, so the user knows what tree
        # they're mapping. Empty string means it isn't mounted.
        "media_root": _media_root_path(),
        # What this server's clock says, for the wizard's Server Clock
        # step: schedules run on it, and a container without TZ is on
        # UTC.
        "server_clock": _server_clock(),
        # The port this server listens on now. The wizard starts its
        # HTTP-port field from it (release review 2026-11-28): the field
        # used to start at 7979 whatever the server was on, so finishing
        # setup on a server installed on another port moved it to 7979.
        "server_port": _configured_port(),
        # The port to start the wizard's field from for each role: the
        # configured one, or 7979 for a server and 7978 for a TV
        # (krevon/listen_port.py) when nothing is configured yet.
        "port_for": _port_for(),
        # docker, mac-app or windows-app: the apps' wizard browses for
        # each category's folder anywhere on the computer, and doesn't
        # talk about .env files or containers.
        "install": install_kind.kind(),
    }


def _port_for() -> dict:
    from krevon import listen_port
    try:
        with open(setup_state.CONFIG_PATH, "r", encoding="utf-8") as f:
            port = int(json.load(f).get("server_port"))
        if 1024 <= port <= 65535:
            return {"master": port, "player": port}
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return {"master": listen_port.DEFAULT, "player": listen_port.PLAYER_DEFAULT}


def _configured_port() -> int:
    """server_port from main_config.json; when there is no file, no such
    key, or the file can't be read, the port this server was started on
    (--port, which the Mac and Windows server apps pass; else 7979)."""
    from krevon import listen_port
    fallback = listen_port.port()
    try:
        with open(setup_state.CONFIG_PATH, "r", encoding="utf-8") as f:
            port = int(json.load(f).get("server_port"))
    except (OSError, ValueError, TypeError, AttributeError):
        return fallback
    return port if 1024 <= port <= 65535 else fallback


def _server_clock() -> dict:
    """The zone this process keeps time in. That is the TZ environment
    variable (docker-compose passes it from .env) or, without one, the
    host's own zone — not anything in main_config.json."""
    now = datetime.datetime.now().astimezone()
    offset = now.utcoffset() or datetime.timedelta(0)
    tz_env = (os.environ.get("TZ") or "").strip()
    from krevon.clock_zone import local_zone_name, unknown_zone
    unknown = unknown_zone(tz_env)
    out = {
        # A TZ with no zone file behind it runs on UTC; say UTC, not the
        # name that did not take.
        "zone": "UTC" if unknown else local_zone_name(now),
        "utc_offset_minutes": int(offset.total_seconds() // 60),
    }
    if unknown:
        out["unknown_zone"] = unknown
    return out


def _media_root_path() -> str:
    """Resolve the directory the library_roots scanner walks. Inside
    a Docker container this is `/app/media` (the bind-mount target);
    on a non-Docker run it falls back to the env override or the
    default."""
    from krevon.media_path import media_dir
    return media_dir()


@router.get("/scan_media_root")
def scan_media_root():
    """Return the immediate subdirectories of KREVON_MEDIA_DIR.

    Used by the master-mode library_roots mapper step: the user
    picks which discovered subfolder maps to each known category
    (shows / movies / commercials / bumps / music / music videos /
    games / adult).

    Read-only and unauthenticated by design — the wizard needs it
    BEFORE the operator picks an admin PIN. Listing folder names
    on a fresh install with no media is harmless; if the operator
    has secrets in a folder under KREVON_MEDIA_DIR they shouldn't
    be there in the first place.

    Returns:
      {
        "root":    "/app/media",
        "exists":  true,
        "subdirs": [
          {
            "name":  "tvshows",
            "path":  "/app/media/tvshows",
            "files": 1834,           # recursive file count (best-effort, capped)
            "files_capped": false,   # true if count hit the per-subdir cap
          },
          ...
        ]
      }

    `subdirs` is sorted alphabetically. Missing root → exists=false
    + empty list (the wizard surfaces a friendly "not mounted"
    message). Permission errors → exists=true + empty subdirs +
    a warning is logged.

    File counts are RECURSIVE (walks the tree under each subdir), but
    capped per subdir at FILE_COUNT_CAP entries to keep response time
    predictable on large trees. When the cap is hit the response sets
    `files_capped: true` so the UI can render it as `(2000+ files)`
    instead of the false-precise `(2000 files)`. Hidden files + dirs
    are skipped. Symlink loops are bounded by the cap.
    """
    if not setup_state.is_setup_required():
        # Only the wizard uses this; afterwards it would show anyone the
        # library's folders or start a network search (review 2026-12-04).
        raise HTTPException(status_code=409, detail="setup already complete")
    root = _media_root_path()
    out = {"root": root, "exists": False, "subdirs": []}
    # Counting a big folder on a network share took longer than the
    # wizard waits, and the wizard then said the media wasn't there
    # (2026-11-30, a Synology share from Windows): each folder gets a
    # share of a few seconds; one that runs out is "N+ files".
    deadline = time.monotonic() + _SCAN_SECONDS
    try:
        if not os.path.isdir(root):
            return out
        out["exists"] = True
        with os.scandir(root) as it:
            entries = []
            for entry in it:
                try:
                    if entry.is_dir(follow_symlinks=True) and not _is_metadata_name(entry.name):
                        files, capped = _count_files_under(entry.path, deadline)
                        entries.append({
                            "name": entry.name,
                            "path": os.path.join(root, entry.name),
                            "files": files,
                            "files_capped": capped,
                        })
                except OSError:
                    continue
        entries.sort(key=lambda e: e["name"].lower())
        out["subdirs"] = entries
    except PermissionError as e:
        _log.warning("scan_media_root permission denied for %s: %s", root, e)
    except OSError as e:
        _log.warning("scan_media_root failed for %s: %s", root, e)
    return out


# Cap chosen empirically: high enough that any real-world media folder
# returns a meaningful count, low enough that a wizard scan over a 30+
# subdir media root finishes under ~2s on NAS-backed storage. Values
# above the cap render in the UI as "N+" rather than the literal count.
_SCAN_FILE_COUNT_CAP = 5000


# Media-file extensions counted by the wizard preview. Sourced from
# library_scanner so the wizard count matches what the actual scan
# will index — without this filter, poster sidecars (`Movie (2010).jpg`),
# subtitle tracks (`.srt`, `.vtt`), and other non-media files inflate
# the preview number and confuse the operator at first-boot.
# (Backlog/portal_api.md item #4.)
#
# Imported lazily inside _count_files_under so a broken/partial
# library_scanner import path (rare, but the wizard runs before most
# of the app is verified) doesn't kill the wizard preview entirely —
# we fall back to counting everything in that case, which is the
# pre-fix behavior.
_MEDIA_EXT_CACHE: Optional[frozenset] = None


def _media_extensions() -> frozenset:
    """Return the union of video + audio + ROM extensions that the
    library scanner will actually index. Computed once + cached."""
    global _MEDIA_EXT_CACHE
    if _MEDIA_EXT_CACHE is not None:
        return _MEDIA_EXT_CACHE
    try:
        from krevon.library_scanner import (
            _VIDEO_EXTENSIONS, _AUDIO_EXTENSIONS, _ROM_EXTENSIONS,
        )
        _MEDIA_EXT_CACHE = frozenset(
            _VIDEO_EXTENSIONS | _AUDIO_EXTENSIONS | _ROM_EXTENSIONS
        )
    except Exception as e:
        _log.warning(
            "media-extension import failed (preview will count "
            "every file as before): %s", e,
        )
        _MEDIA_EXT_CACHE = frozenset()
    return _MEDIA_EXT_CACHE


_SCAN_SECONDS = 4.0


def _count_files_under(path: str, deadline: Optional[float] = None) -> tuple[int, bool]:
    """Recursively count regular MEDIA files under `path`. Returns
    (count, capped). Bails out the moment the count reaches
    _SCAN_FILE_COUNT_CAP.

    Only files whose extension is in `_media_extensions()` are
    counted — poster sidecars (.jpg/.png), subtitle tracks (.srt/.vtt),
    and metadata files (.nfo) are skipped so the wizard's preview
    matches what the actual library scanner will index. If the
    extension set fails to load, falls back to counting all files
    (pre-fix behavior).

    Skips:
      * Non-media extensions (when the extension set loaded).
      * Hidden files / dirs (leading dot) — `.DS_Store`, `.Trashes`, etc.
      * Synology metadata dirs — `@eaDir` (Plex/DSM thumbnail cache),
        `#recycle` (DSM trash), `#snapshot` (Btrfs snapshots). These
        accumulate auto-generated content (one thumbnail per video)
        that would inflate the wizard's preview count without
        corresponding to anything the actual library scanner indexes.
        Seen 2026-05-01 on prod cutover: a 263-video
        Commercials folder previewed as 497 because Plex had warmed
        the @eaDir cache with 234 thumbnails.
      * Common cross-platform junk — `Thumbs.db`, `desktop.ini`,
        macOS resource forks, etc. Same reason: noise that doesn't
        translate to indexable media.

    Symlink loops are bounded by the cap, not by an explicit cycle
    check (the cap converges fast on real media trees and the extra
    bookkeeping costs more than it saves).
    """
    count = 0
    cap = _SCAN_FILE_COUNT_CAP
    stack = [path]
    media_exts = _media_extensions()
    # Empty set means import failed → no filter (count everything,
    # pre-fix behavior). A non-empty set is the real filter.
    apply_ext_filter = bool(media_exts)
    while stack:
        if deadline is not None and time.monotonic() > deadline:
            return count, True
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for entry in it:
                    name = entry.name
                    if _is_metadata_name(name):
                        continue
                    try:
                        if entry.is_file(follow_symlinks=True):
                            if apply_ext_filter:
                                ext = os.path.splitext(name)[1].lower()
                                if ext not in media_exts:
                                    continue
                            count += 1
                            if count >= cap:
                                return cap, True
                        elif entry.is_dir(follow_symlinks=True):
                            stack.append(entry.path)
                    except OSError:
                        continue
        except (PermissionError, OSError):
            continue
    return count, False


# Names ignored when counting / discovering subdirs. Compared with
# `name in _METADATA_NAMES` plus a leading-dot test below. Update
# carefully — anything added here also disappears from
# scan_media_root's discovered subdirs (correct: an operator should
# never be picking @eaDir as their TV Shows folder).
_METADATA_NAMES = frozenset({
    "@eaDir",          # Synology DSM / Plex thumbnail cache
    "#recycle",        # Synology DSM recycle bin
    "#snapshot",       # Synology Btrfs snapshots
    "@SynoResource",   # Synology resource fork
    "Thumbs.db",       # Windows thumbnail cache (file, not dir)
    "desktop.ini",     # Windows folder metadata (file)
    "Desktop.ini",
    "$RECYCLE.BIN",    # Windows recycle bin
    "System Volume Information",  # Windows
    ".DS_Store",       # macOS Finder metadata (also matches via dot)
})


def _is_metadata_name(name: str) -> bool:
    if name.startswith("."):
        return True
    return name in _METADATA_NAMES


@router.get("/token")
def get_setup_token(request: Request):
    """Return the live setup token. Localhost-only so a remote
    attacker can't simply ask for it — they'd need to be physically
    at the box (or have shell access, in which case they can just
    read the journal)."""
    # "On this machine" means a direct loopback request — a tunnel or
    # proxy running here also connects from loopback (request_trust).
    from krevon import request_trust
    if not request_trust.is_loopback_request(request):
        raise HTTPException(status_code=403, detail="localhost only")
    if not setup_state.is_setup_required():
        raise HTTPException(status_code=409, detail="setup already complete")
    return {"token": setup_state.current_token()}


@router.post("/save")
async def save_setup(request: Request):
    """Validate the wizard payload + write `main_config.json` + restart.

    Branches on `payload.mode`:
      - "player" → existing flow: writes `role: "player"` with
        `master_url` pointing at the user's Krevon server. Restart
        path uses the QML-poll marker (see `_player_restart`).
      - "master" → headless server flow: writes `role: "master"` +
        `library_roots` from the operator's category mappings.
        Restart path is an exit (process_exit.exit_now) so docker-compose's
        `restart: unless-stopped` picks it up.

    Legacy callers without an explicit `mode` field default to
    "player" so older Mac/Linux player builds still work.

    Token gate + setup_complete idempotency apply to BOTH branches.
    """
    if not setup_state.is_setup_required():
        raise HTTPException(status_code=409, detail="setup already complete")
    broken = setup_state.config_error()
    if broken:
        raise HTTPException(status_code=409, detail=(
            f"{broken}. Fix the file (or move it away to start over) and "
            "restart — setup will not overwrite it."))

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="payload must be a JSON object")

    mode = (payload.get("mode") or ("master" if install_kind.is_server_app() else "player")).strip().lower()
    if mode == "player" and install_kind.is_server_app():
        raise HTTPException(status_code=400, detail="Krevon Server sets this computer up as a server. "
                            "To make it a TV, install Krevon Player.")

    # Setup-time auth, mode-dependent:
    #
    # Player mode keeps the token gate — the on-TV QML wizard displays
    # the token on the screen the operator is sitting in front of, so
    # demanding it from any non-localhost client is sensible (defends
    # against a hostile LAN actor race-claiming a freshly-set-up
    # player). Localhost is exempt because the SwiftUI / QML wizards
    # post from the local box.
    #
    # Master mode has no display to surface a token on (headless
    # docker container). Instead we trust LAN-local clients (RFC1918
    # ranges + localhost) and refuse anything else. The window for a
    # race attack is the time between `docker compose up` and the
    # operator finishing the wizard — short, requires already being
    # on the LAN, and only happens once per fresh install. Public-
    # internet sources are still rejected so a misconfigured port-
    # forward can't accidentally expose the wizard.
    #
    # "Local" and "LAN" mean the device connected DIRECTLY. Anything a
    # tunnel or reverse proxy relayed is neither, even though it reaches
    # us from loopback (release review 2026-11-28: a remote visitor
    # through a same-host tunnel could finish a fresh master's setup).
    from krevon import request_trust
    is_localhost = request_trust.is_loopback_request(request)
    if mode == "player":
        if not is_localhost:
            _require_setup_token(request)
    elif mode == "master":
        if not request_trust.is_lan_request(request):
            raise HTTPException(
                status_code=403,
                detail="Setup is only accepted from LAN-local clients while the server is unconfigured.",
            )
        # The Mac and Windows server apps run on someone's desktop or
        # laptop, maybe on a network they don't control, and open the
        # wizard on this computer (localhost). From another device the
        # setup token is needed, as on a TV (release review 2026-12-04:
        # any device on the network could create the admin account).
        if install_kind.is_server_app() and not is_localhost:
            _require_setup_token(request)
    else:
        raise HTTPException(status_code=400, detail=f"unknown mode {mode!r}; expected 'master' or 'player'")

    if mode == "master":
        return _save_master(payload)
    return _save_player(payload)


# ---------------------------------------------------------------------
# Player-mode save (existing flow)
# ---------------------------------------------------------------------

def _save_player(payload: dict) -> dict:
    """Write a player-shape main_config.json + schedule a Qt-aware
    restart via the marker-poll trick."""
    master_url = (payload.get("masterURL") or "").strip().rstrip("/")
    if not master_url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="masterURL must be http:// or https://")

    bonjour_name = (payload.get("bonjourName") or "").strip()
    if not bonjour_name or len(bonjour_name) > 63:
        raise HTTPException(status_code=400, detail="bonjourName required, max 63 chars")

    server_port = _validate_port(payload.get("serverPort"))

    # No kiosk_mode: the wizard used to ask "Kiosk mode + autostart"
    # and store it, but nothing on the Linux player ever read it. A
    # payload that still sends kioskMode is accepted and ignored.
    new_keys = {
        "role": "player",
        "master_url": master_url,
        "bonjour_name": bonjour_name,
        "bonjour_enabled": bool(payload.get("bonjourEnabled", True)),
        "server_port": server_port,
        setup_state.MARKER_KEY: True,
    }
    _write_main_config(new_keys)
    _player_restart()
    return {"ok": True, "restart": True, "role": "player", "config_path": setup_state.CONFIG_PATH}


# ---------------------------------------------------------------------
# Master-mode save (new in 2026-05-01 wizard)
# ---------------------------------------------------------------------

# Closed list of library-root categories the wizard maps: one per row
# of KNOWN_CATEGORIES in static/setup.js. `other` is the Music Videos
# row — it was missing here, so the wizard showed the row, listed the
# folder on its Review step and then dropped it on save. A test keeps
# the two lists the same (tests/test_setup_wizard.py).
_KNOWN_LIBRARY_CATEGORIES = (
    "shows", "movies", "commercials", "bumps", "music", "other",
    "games", "adult",
)


def _save_master(payload: dict) -> dict:
    """Write a master-shape main_config.json + schedule a Docker-aware
    exit (compose restarts the container).

    Required payload fields:
      - bonjourName (string, ≤63 chars)
      - libraryRoots (object, {category: absolute_path}) — only keys
        from _KNOWN_LIBRARY_CATEGORIES are accepted; others ignored
        with a warning. Empty values mean "skip / add later".

    Optional:
      - serverPort (int, default 7979)
      - bonjourEnabled (bool, default true)

    Only keys something reads are written. The wizard used to store
    time_zone (nothing read it — the server's zone is the TZ
    environment variable) and a time_format nobody had been asked
    about; a payload that still carries timeZone / timeFormat is
    accepted and ignored.
    """
    bonjour_name = (payload.get("bonjourName") or "").strip()
    if not bonjour_name or len(bonjour_name) > 63:
        raise HTTPException(status_code=400, detail="bonjourName required, max 63 chars")

    server_port = _validate_port(payload.get("serverPort"))

    # library_roots — only honor keys from the closed list. Drop
    # unknown ones so a malformed wizard payload can't pollute the
    # config.
    raw_roots = payload.get("libraryRoots")
    if raw_roots is not None and not isinstance(raw_roots, dict):
        raise HTTPException(status_code=400, detail="libraryRoots must be an object")
    library_roots: dict = {}
    if isinstance(raw_roots, dict):
        for cat, path in raw_roots.items():
            if cat not in _KNOWN_LIBRARY_CATEGORIES:
                _log.warning("setup/save: ignoring unknown library category %r", cat)
                continue
            if not isinstance(path, str) or not path.strip():
                continue
            library_roots[cat] = path.strip()

    # The first admin account is created HERE, by the wizard — not by
    # whoever opens the sign-in page first once the server restarts
    # (release review 2026-11-28). Validated now, created just before
    # the config is written so a bad name / password aborts the save.
    admin_username = (payload.get("adminUsername") or "").strip()
    admin_password = payload.get("adminPassword") or ""
    need_admin = not _admin_exists()
    if need_admin:
        if not admin_username or not isinstance(admin_password, str):
            raise HTTPException(status_code=400, detail="An admin username and password are required.")
        if len(admin_password) < 8:
            raise HTTPException(status_code=400, detail="The admin password must be at least 8 characters.")

    new_keys = {
        "role": "master",
        "bonjour_name": bonjour_name,
        "bonjour_enabled": bool(payload.get("bonjourEnabled", True)),
        "server_port": server_port,
        setup_state.MARKER_KEY: True,
    }
    if library_roots:
        new_keys["library_roots"] = library_roots

    # No games folder: Game Rentals starts switched off, so a new server
    # doesn't show a Games channel and ten empty NES/SNES rental slots
    # (first-time setup review, 2026-12-05). Adding a Games folder later
    # and switching it on under Server -> Features brings them back.
    # The folders in effect: the wizard's, else the ones an unfinished
    # config already has (the save keeps those) (review 2026-12-05).
    prior = {}
    try:
        with open(setup_state.CONFIG_PATH, "r", encoding="utf-8-sig") as f:
            prior = json.load(f)
    except (OSError, ValueError):
        pass
    prior = prior if isinstance(prior, dict) else {}
    prior_roots = prior.get("library_roots") if isinstance(prior.get("library_roots"), dict) else {}
    effective_roots = library_roots or prior_roots
    if not effective_roots.get("games"):
        features = dict(prior["features"]) if isinstance(prior.get("features"), dict) else {}
        features.setdefault("games", False)
        new_keys["features"] = features

    # Adult PIN, optional. Only persisted if the operator actually
    # entered one AND mapped a library_roots.adult path — without the
    # path the gated-channels enumerator never finds anything to gate,
    # so the PIN by itself is meaningless.
    adult_pin = (payload.get("adultPin") or "").strip()
    if adult_pin:
        if not library_roots.get("adult"):
            _log.info("setup/save: adultPin supplied but no adult library_root mapped — dropping PIN")
        elif not (adult_pin.isdigit() and len(adult_pin) == 4):
            raise HTTPException(status_code=400, detail="adultPin must be exactly 4 digits.")
        else:
            new_keys["adult_pin"] = adult_pin

    if need_admin:
        from krevon import auth as kauth
        try:
            kauth.create_user(admin_username, admin_password, role="admin",
                              capabilities=[])
        except ValueError as e:
            raise HTTPException(status_code=400, detail=f"Admin account: {e}")

    # A small server (a NAS, few cores, little memory, no hardware
    # encoder) starts with its heavy background work limited — here,
    # once, and only for settings the file does not have yet
    # (krevon/host_profile.py). An upgrade never comes through here.
    new_keys.update(_light_profile_keys(new_keys))

    _write_main_config(new_keys)

    # Optional API key persistence. Doing this AFTER main_config write
    # so a failure here doesn't roll back the wizard's main result.
    # secrets_store handles the atomic 0600 write into runtime/
    # secrets.json. Quietly ignored if the operator skipped the step.
    tmdb_key = (payload.get("tmdbKey") or "").strip()
    if tmdb_key:
        try:
            _persist_tmdb_key(tmdb_key)
        except Exception as e:  # noqa: BLE001
            _log.warning("setup/save: TMDB key persist failed (non-fatal): %s", e)

    igdb_id = (payload.get("igdbClientId") or "").strip()
    igdb_secret = (payload.get("igdbClientSecret") or "").strip()
    if igdb_id and igdb_secret:
        try:
            _persist_igdb_credentials(igdb_id, igdb_secret)
        except Exception as e:  # noqa: BLE001
            _log.warning("setup/save: IGDB credentials persist failed (non-fatal): %s", e)

    _docker_restart()
    return {"ok": True, "restart": True, "role": "master", "config_path": setup_state.CONFIG_PATH}


def _light_profile_keys(new_keys: dict) -> dict:
    """The light profile's settings for this new master, {} when the
    host is not small. Judged against the file as it is plus what the
    wizard is about to write, so nothing either holds is replaced.
    Never fails the save: a problem here costs only the light
    defaults."""
    try:
        from krevon import host_profile
        existing: dict = {}
        if os.path.isfile(setup_state.CONFIG_PATH):
            try:
                with open(setup_state.CONFIG_PATH, "r", encoding="utf-8") as f:
                    existing = json.load(f)
            except (OSError, ValueError):
                existing = {}
        merged = dict(existing) if isinstance(existing, dict) else {}
        merged.update(new_keys)
        keys = host_profile.light_setup_keys(merged, host_profile.current())
        if keys:
            _log.info("setup/save: light profile (%s) — set %s",
                      ", ".join(keys["profile"]["reasons"]),
                      ", ".join(keys["profile"]["settings"]))
        return keys
    except Exception as e:  # noqa: BLE001
        _log.warning("setup/save: light profile not applied: %s", e)
        return {}


def _persist_tmdb_key(key: str) -> None:
    """Write a TMDB API key through secrets_store. Mirrors the
    validation in /system/secrets/tmdb (alnum + . _ -, ≤256). Raises
    HTTPException on bad input so the wizard can surface the message."""
    import re as _re
    if len(key) > 256 or not _re.match(r'^[A-Za-z0-9._-]+$', key):
        raise HTTPException(status_code=400, detail="tmdbKey must be alphanumeric (with . _ -), max 256 chars.")
    from krevon import secrets_store
    secrets_store.set_tmdb_key(key)


def _persist_igdb_credentials(client_id: str, client_secret: str) -> None:
    """Write IGDB Twitch credentials through secrets_store. Mirrors
    /system/secrets/igdb validation."""
    import re as _re
    for label, val in (("igdbClientId", client_id), ("igdbClientSecret", client_secret)):
        if len(val) > 256 or not _re.match(r'^[A-Za-z0-9._-]+$', val):
            raise HTTPException(status_code=400, detail=f"{label} must be alphanumeric (with . _ -), max 256 chars.")
    from krevon import secrets_store
    secrets_store.set_igdb_credentials(client_id, client_secret)


# ---------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------

def _admin_exists() -> bool:
    try:
        from krevon import auth as kauth
        return bool(kauth.has_any_admin())
    except Exception:  # noqa: BLE001
        return False


def _validate_port(raw) -> int:
    try:
        port = int(raw) if raw is not None else 7979
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="serverPort must be an integer")
    if not (1024 <= port <= 65535):
        raise HTTPException(status_code=400, detail="serverPort must be 1024-65535")
    return port


def _write_main_config(new_keys: dict) -> None:
    """Read the existing config (preserving any custom keys an admin
    may have added by hand), overlay the wizard fields, atomic-write
    back. Both player + master flows funnel through here."""
    existing: dict = {}
    if os.path.isfile(setup_state.CONFIG_PATH):
        # Never treat a file we can't parse as empty — that is how a
        # typo used to cost the whole configuration. save_setup refuses
        # earlier; this is the last line of defence.
        try:
            with open(setup_state.CONFIG_PATH, "r", encoding="utf-8") as f:
                existing = json.load(f)
        except (OSError, ValueError) as e:
            raise HTTPException(status_code=409, detail=(
                f"{setup_state.CONFIG_PATH} exists but can't be read ({e}); "
                "setup will not overwrite it."))
        if not isinstance(existing, dict):
            raise HTTPException(status_code=409, detail=(
                f"{setup_state.CONFIG_PATH} must contain a JSON object; "
                "setup will not overwrite it."))
        # Keep the previous file: the wizard only overlays its own keys,
        # but a copy costs nothing and makes any save undoable.
        try:
            import shutil
            shutil.copy2(setup_state.CONFIG_PATH,
                         setup_state.CONFIG_PATH + ".before-setup")
        except OSError as e:
            _log.info("could not keep a copy of the previous config: %s", e)

    new_config = dict(existing)
    new_config.update(new_keys)

    os.makedirs(os.path.dirname(setup_state.CONFIG_PATH) or ".", exist_ok=True)
    tmp_path = setup_state.CONFIG_PATH + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(new_config, f, indent=2, sort_keys=True)
        os.replace(tmp_path, setup_state.CONFIG_PATH)
    except OSError as e:
        _log.exception("failed to write %s: %s", setup_state.CONFIG_PATH, e)
        raise HTTPException(status_code=500, detail=f"failed to write config: {e}")
    _log.info("setup complete — config written to %s", setup_state.CONFIG_PATH)


def _player_restart() -> None:
    """Schedule a Linux Qt player restart by writing the marker file
    the parent's QTimer poll watches. SIGTERM doesn't fire reliably
    while Qt's C++ event loop is busy — see commit history for the
    full rationale."""
    parent_pid = os.getppid()

    def _do():
        time.sleep(0.5)
        marker_path = setup_state.RESTART_MARKER_PATH
        try:
            os.makedirs(os.path.dirname(marker_path) or ".", exist_ok=True)
            with open(marker_path, "w") as f:
                f.write("1")
            _log.info(
                "setup-mode restart: marker written, player pid=%s "
                "will pick it up via QTimer poll within 1s",
                parent_pid,
            )
        except OSError as e:
            _log.warning("failed to write setup-restart marker: %s — falling back to API exit", e)
            from krevon import process_exit
            process_exit.exit_now(0)

    threading.Thread(target=_do, daemon=True).start()


def _docker_restart() -> None:
    """Schedule an exit for a restart. The master container's PID 1 IS
    the uvicorn process running this code, so it just exits (process_exit:
    helpers stopped and atexit work done first) —
    docker-compose's `restart: unless-stopped` brings the container
    back up, which boots into normal (configured) mode because
    setup_complete=true is now in main_config.json. The Mac and Windows
    server apps start it again when it exits with
    install_kind.RESTART_EXIT_CODE. Done in a delayed thread so the HTTP
    response goes out cleanly first."""

    def _do():
        time.sleep(0.5)
        _log.info("setup-mode restart: exiting; %s",
                  install_kind.restarted_by())
        from krevon import process_exit
        process_exit.exit_now(install_kind.restart_exit_code())

    threading.Thread(target=_do, daemon=True).start()


# ---------------------------------------------------------------------------
# Choosing a folder anywhere on the computer (the Mac and Windows server
# apps). In Docker the media is wherever the compose file mounted it, so
# the wizard offers that folder's subfolders; on a Mac or a PC it can be
# on any disk, a mapped drive or a network share (2026-11-30: the
# wizard used to offer only one folder's subfolders). Setup has
# no sign-in yet, so this answers only on the computer itself, only while
# setup is open, and only lists folder names.
# ---------------------------------------------------------------------------

def _places() -> list:
    """Where browsing starts: home, the media folder, every drive (Windows,
    mapped network drives included) or every volume (the Mac)."""
    out = []

    def add(name, path):
        if path and os.path.isdir(path) and all(p["path"] != path for p in out):
            out.append({"name": name, "path": path})

    add("Home", os.path.expanduser("~"))
    from krevon.media_path import media_dir
    add("Media folder", media_dir())
    if sys.platform == "win32":
        try:
            drives = os.listdrives()
        except AttributeError:          # Python before 3.12
            import string
            drives = [f"{c}:\\" for c in string.ascii_uppercase if os.path.exists(f"{c}:\\")]
        for d in drives:
            add(d.rstrip("\\"), d)
    elif sys.platform == "darwin":
        try:
            for v in sorted(os.listdir("/Volumes")):
                add(v, os.path.join("/Volumes", v))
        except OSError:
            pass
    return out


@router.get("/browse")
def browse_folders(request: Request, path: str = ""):
    """The folders in `path` (or where to start, without one), for the
    wizard's Browse… button. On the server's own computer only."""
    from krevon import request_trust
    if not install_kind.is_server_app():
        raise HTTPException(status_code=404, detail="not on this server")
    if not request_trust.is_loopback_request(request):
        raise HTTPException(status_code=403, detail=(
            "Browse works on the computer the server runs on"))
    if not setup_state.is_setup_required():
        raise HTTPException(status_code=409, detail="setup already complete")
    if not path:
        return {"path": "", "parent": None, "folders": _places()}
    path = os.path.normpath(os.path.expanduser(path))
    if not os.path.isabs(path) or not os.path.isdir(path):
        raise HTTPException(status_code=404, detail=f"No folder at {path}")
    folders = []
    try:
        with os.scandir(path) as it:
            for e in it:
                try:
                    if e.is_dir(follow_symlinks=True) and not _is_metadata_name(e.name):
                        folders.append({"name": e.name, "path": e.path})
                except OSError:
                    continue
    except OSError as e:
        raise HTTPException(status_code=403, detail=f"Can't open {path}: {e.strerror or e}")
    folders.sort(key=lambda f: f["name"].lower())
    parent = os.path.dirname(path)
    return {"path": path, "parent": parent if parent != path else "", "folders": folders}
