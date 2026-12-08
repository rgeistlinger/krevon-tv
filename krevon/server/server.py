import os
import sys
import asyncio
import logging
import socket
import time
import uvicorn
from contextlib import asynccontextmanager
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, Response

# The folder the server was started in, and the one above it, stay
# importable for code that imports by top-level name: the player's
# launchers do not always start it from the repository folder.
for _start_folder in (os.getcwd(), os.path.dirname(os.getcwd())):
    sys.path.append(_start_folder)

from krevon.station_manager import StationManager
from krevon.auth import require_player_or_admin
from .api import routers

# On a TV the API runs in a child process of the player. The player
# says "shutdown" on this queue when it quits; the app then ends its
# own process (see _exit_on_shutdown_message). None on the master.
_shutdown_inbox = None

# Absolute path to the bundled static UI assets dir. Resolved from
# this module's __file__ rather than cwd because the Flatpak / snap
# launchers cd to the user's writable data dir before exec'ing the
# player — a cwd-relative `krevon/server/static` would 404 every
# UI asset there. Dev workflow (running from repo root) hits the
# same path via __file__ resolution. Single source of truth used
# by every `/static/*` handler + the StaticFiles mount below.
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")


def _get_primary_lan_ip():
    """Best-effort detection of the host's primary LAN IP address.

    Opens a UDP socket to a public address - no packet is actually sent,
    but the OS picks the interface it WOULD use, which is almost always
    the primary LAN address. Falls back to 127.0.0.1 if everything fails.
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    except Exception:
        ip = "127.0.0.1"
    finally:
        try:
            s.close()
        except Exception:
            pass
    return ip


class _LocalNetworkRefusal(logging.Filter):
    """On the Mac, zeroconf's sends fail with "No route to host" until the
    owner allows Krevon Server on the local network (macOS asks the first
    time). That is one thing for the owner to do, not a warning a minute:
    said once, at info, with where to do it (2026-11-30)."""

    def __init__(self):
        super().__init__()
        self.said = False

    def filter(self, record):
        exc = record.exc_info[1] if record.exc_info else None
        text = record.getMessage()
        if "No route to host" not in text and getattr(exc, "errno", None) != 65:
            return True
        if not self.said:
            self.said = True
            logging.getLogger("Krevon.bonjour").info(
                "macOS hasn't let Krevon Server use the local network yet "
                "(System Settings → Privacy & Security → Local Network): TVs "
                "find it by Bonjour once it does")
        return False


_local_network_refusal = _LocalNetworkRefusal()


def _quiet_local_network_refusals():
    # zeroconf's own warning, and asyncio's when a send fails under it.
    for name in ("zeroconf", "asyncio"):
        lg = logging.getLogger(name)
        if _local_network_refusal not in lg.filters:
            lg.addFilter(_local_network_refusal)


async def _start_bonjour_advertisement():
    """Register this Krevon as a discoverable service on the LAN via mDNS.

    Returns (AsyncZeroconf, ServiceInfo) on success, or (None, None) if
    Bonjour is disabled, the zeroconf package is missing, or registration
    fails. Must be awaited from inside an asyncio event loop - it is
    called from FastAPI's lifespan coroutine.

    The advertisement is entirely best-effort - it never blocks or fails
    startup. Clients (e.g. the native iOS remote app) browse for the
    service type '_krevon._tcp.local.' to find Krevon
    instances on the LAN without the user having to type an IP.

    Optional config keys in main_config.json:
        bonjour_enabled : bool   (default true)
        bonjour_name    : str    (default: host's network_name hint or hostname)
    """
    log = logging.getLogger("Krevon.bonjour")
    try:
        conf = StationManager().server_conf
    except Exception as e:
        log.warning("Skipping Bonjour: StationManager unavailable (%s)", e)
        return None, None

    if not conf.get("bonjour_enabled", True):
        log.info("Bonjour advertisement disabled via bonjour_enabled=false")
        return None, None

    try:
        from zeroconf import ServiceInfo, IPVersion
        from zeroconf.asyncio import AsyncZeroconf
    except ImportError:
        log.warning(
            "Skipping Bonjour: 'zeroconf' package not installed. "
            "Run 'pip install zeroconf' or re-run install.sh to enable."
        )
        return None, None

    try:
        from krevon import listen_port
        port = listen_port.port(conf)
        hostname = socket.gethostname().split(".")[0]
        friendly = str(conf.get("bonjour_name") or hostname)
        # Service instance name must be unique on the LAN within its service
        # type. Using the friendly name makes the advertisement self-describing
        # for clients showing a picker.
        service_type = "_krevon._tcp.local."
        instance_name = f"{friendly}.{service_type}"
        ip = _get_primary_lan_ip()

        # Count stations with schedules so clients can show a hint about
        # what's on this box without calling the full /summary endpoint.
        try:
            station_count = len(StationManager().stations or [])
        except Exception:
            station_count = 0

        # Setup-mode advertisement: tells discovering clients (Studio,
        # iOS Remote, etc) that this box needs first-run config and
        # where to point the user. Phase 7 of First-Run Wizard project,
        # 2026-04-28. Studio's discovery list can render a "needs
        # setup" badge instead of trying to talk to a config-less API.
        try:
            from krevon import setup_state as _ss
            setup_required = _ss.is_setup_required()
        except Exception:
            setup_required = False

        # Role from main_config (master/player/standalone). Lets the
        # setup-wizard discover endpoint filter to actual masters and
        # skip other players advertising themselves on the LAN. Older
        # masters that don't advertise it are still findable thanks to
        # a fallback that accepts empty role.
        role = (conf.get("role") or "standalone").strip().lower()

        properties = {
            b"version": b"1.0",   # record format — clients match on it
            b"krevon": _krevon_version.encode("utf-8"),   # product release
            b"name": friendly.encode("utf-8"),
            b"stations": str(station_count).encode("utf-8"),
            b"api": b"/",  # root of the REST API (same host:port)
            b"role": role.encode("utf-8"),
            b"setup_required": (b"true" if setup_required else b"false"),
        }
        if setup_required:
            properties[b"setup_url"] = f"http://{ip}:{port}/static/setup.html".encode("utf-8")

        info = ServiceInfo(
            type_=service_type,
            name=instance_name,
            addresses=[socket.inet_aton(ip)],
            port=port,
            properties=properties,
            server=f"{hostname}.local.",
        )
        # Use AsyncZeroconf because this function runs inside FastAPI's
        # lifespan coroutine, i.e. inside an already-running asyncio
        # event loop. The sync Zeroconf API schedules work onto its
        # own background loop and waits on it from the calling thread;
        # modern zeroconf detects a running asyncio loop in the caller
        # and refuses to do that blocking wait, which manifests as an
        # EventLoopBlocked at the full 10 s timeout on every call. The
        # async API runs directly on our own loop and avoids the whole
        # cross-loop dance.
        #
        # IPv4-only skips the slow IPv6 interface enumeration at
        # startup; we advertise on the LAN IPv4 address returned by
        # _get_primary_lan_ip so an IPv6 record wouldn't have added
        # anything anyway.
        #
        # The Mac and Windows server apps advertise on that address only:
        # on all interfaces zeroconf also sent on Tailscale's, which
        # carries no multicast, and logged "No route to host" for it
        # (2026-11-30, the first native Mac start). The Docker image
        # keeps every interface, as it always has.
        from krevon import install_kind
        if install_kind.kind() == install_kind.MAC_APP:
            _quiet_local_network_refusals()
        if install_kind.is_server_app() and ip != "127.0.0.1":
            aiozc = AsyncZeroconf(interfaces=[ip], ip_version=IPVersion.V4Only)
        else:
            aiozc = AsyncZeroconf(ip_version=IPVersion.V4Only)
        await aiozc.async_register_service(info)

        log.info(
            f"Bonjour: advertising '{friendly}' at {ip}:{port} "
            f"as {service_type}"
        )
        return aiozc, info
    except Exception as e:
        # Include the exception type and full traceback. Some zeroconf
        # / socket errors raise with an empty str(e), which previously
        # produced a log line ending in a bare colon and gave no hint
        # at the actual cause.
        log.warning(
            f"Bonjour advertisement failed (non-fatal): "
            f"{type(e).__name__}: {e!r}",
            exc_info=True,
        )
        return None, None


# The advertisement in use and the address it went out on.
_bonjour = {"aiozc": None, "info": None, "ip": None}


def _saved_bonjour_name():
    """The player name as saved now (the player's Settings writes
    main_config.json from its own process; this process read it at
    start). None when it can't be read."""
    import json
    try:
        path = StationManager().station_io.main_config_path
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return (data.get("bonjour_name") or "").strip() if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


async def _follow_network_once() -> bool:
    """One check of the computer's address and of the player's name;
    advertise again on a new one (a rename in Settings shows on the
    remotes within the check, not at the next start: 2026-12-07).
    True when it advertised again."""
    conf = StationManager().server_conf
    if not conf.get("bonjour_enabled", True):
        return False
    renamed = False
    saved = await asyncio.to_thread(_saved_bonjour_name)
    if saved is not None and saved != (conf.get("bonjour_name") or "").strip():
        conf["bonjour_name"] = saved or None
        renamed = _bonjour["aiozc"] is not None
    ip = await asyncio.to_thread(_get_primary_lan_ip)
    if ip == "127.0.0.1" or (ip == _bonjour["ip"] and not renamed):
        return False
    old = _bonjour["ip"]
    await _stop_bonjour_advertisement(_bonjour["aiozc"], _bonjour["info"])
    _bonjour.update(aiozc=None, info=None, ip=None)
    aiozc, info = await _start_bonjour_advertisement()
    _bonjour.update(aiozc=aiozc, info=info, ip=ip if aiozc else None)
    if aiozc and renamed:
        logging.getLogger("Krevon.bonjour").info(
            "Bonjour: now advertised as %r", conf.get("bonjour_name"))
    elif aiozc and old:
        logging.getLogger("Krevon.bonjour").info(
            "Bonjour: the network changed (%s -> %s)", old, ip)
    return aiozc is not None


async def _follow_network_changes(every: float = 30.0) -> None:
    """Advertise again when the computer's address changes: a Mac or
    Windows server on a laptop moves between networks, and its
    advertisement stayed on the old address — zeroconf logged "Can't
    assign requested address" and the TVs lost it (2026-12-02, a Mac
    moved from one network to another). With no network it waits."""
    try:
        import zeroconf  # noqa: F401
    except ImportError:
        return
    while True:
        await asyncio.sleep(every)
        try:
            await _follow_network_once()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logging.getLogger("Krevon.bonjour").info(
                "Bonjour: following a network change failed: %s", e)


async def _stop_bonjour_advertisement(aiozc, info):
    """Unregister a Bonjour service and close its AsyncZeroconf handle.

    Both operations are awaited on the same event loop the advertisement
    was registered on, which is the only safe way to shut down an
    AsyncZeroconf instance without tripping the 'blocking i/o in async
    context' warning."""
    if aiozc is None:
        return
    log = logging.getLogger("Krevon.bonjour")
    try:
        if info is not None:
            await aiozc.async_unregister_service(info)
    except Exception as e:
        log.debug("Bonjour unregister failed (ignored): %s", e)
    try:
        await aiozc.async_close()
    except Exception as e:
        log.debug("Bonjour close failed (ignored): %s", e)


async def _repair_stored_text() -> None:
    try:
        from krevon.server.api.watch_progress import _is_player
        if _is_player():
            return
        from krevon.station_manager import StationManager
        from krevon.text_repair import repair_stored_overviews
        db_path = StationManager().server_conf.get("db_path")
        if db_path:
            await asyncio.to_thread(repair_stored_overviews, db_path)
            from krevon.library_io import repair_catalog_paths, repair_episode_still_links
            await asyncio.to_thread(repair_catalog_paths, db_path)
            await asyncio.to_thread(repair_episode_still_links, db_path)
            from krevon.catalog_prune import prune_gone
            await asyncio.to_thread(prune_gone, db_path)
    except Exception as e:  # noqa: BLE001 — best effort; the text stays as it was
        logging.getLogger("Krevon.server").info("stored text repair skipped: %s", e)


async def _prewarm_weather() -> None:
    """Warm the Channel 2 weather snapshot cache in the background at
    server startup.

    The cold snapshot build is a ~10s upstream round-trip (Open-Meteo
    current+forecast, NWS alerts, regional cities + the cities dataset
    load). Built lazily on the first /weather/snapshot, it left the
    weather channel blank on a FRESH launch until that build finished —
    and because nobody waits ~10s on a blank channel, a quick tune-away
    tore down the only in-flight request, so the data only appeared on
    the *second* visit (cross-platform: Linux/Mac/Windows). Warming it
    here runs the build to completion independent of any client, so the
    first tune-in is served from cache. Best-effort: on failure the
    endpoint just falls back to the lazy build (behavior unchanged)."""
    # On a player, /weather/snapshot forwards to the MASTER (single source of
    # truth), so a local snapshot cache is never read — skip the prewarm to
    # avoid a pointless open-meteo round-trip on every player boot. The master
    # (where _is_player() is false) still prewarms its authoritative cache.
    try:
        from krevon.server.api.watch_progress import _is_player
        if _is_player():
            return
    except Exception:  # noqa: BLE001
        pass
    # Nothing goes out to the internet before the owner has set this box
    # up, or for a location nobody chose (release review 2026-11-28: every
    # start, the very first included, asked Open-Meteo and the US weather
    # service about the built-in default location). Without the prewarm
    # the snapshot is built the first time something asks for it.
    try:
        from krevon import setup_state
        from krevon.weather.snapshot import location_is_configured
        if setup_state.is_setup_required():
            return
        if not location_is_configured():
            logging.getLogger("Krevon.server").info(
                "weather snapshot not prewarmed: no location set yet "
                "(Server → Features → Weather)")
            return
    except Exception:  # noqa: BLE001 — can't tell: don't call out
        return
    try:
        from krevon.weather.snapshot import get_snapshot
        await get_snapshot()
        logging.getLogger("Krevon.server").info(
            "weather snapshot prewarmed (channel 2 ready)",
        )
    except Exception as e:  # noqa: BLE001
        logging.getLogger("Krevon.server").warning(
            "weather snapshot prewarm failed (non-fatal): %s", e,
        )


async def _exit_on_shutdown_message(inbox):
    """Wait for the player's "shutdown" and end this process at once.

    The wait happens in a worker thread, a few seconds at a time, so the
    event loop is never blocked or kept busy. A queue that misbehaves
    (the player died mid-message) is retried a second later; any other
    message is ignored."""
    from queue import Empty
    while True:
        try:
            message = await asyncio.to_thread(inbox.get, True, 5)
        except Empty:
            continue
        except Exception:
            await asyncio.sleep(1)
            continue
        if message == "shutdown":
            os._exit(0)


@asynccontextmanager
async def _lifespan(app):
    if _shutdown_inbox is not None:
        asyncio.create_task(_exit_on_shutdown_message(_shutdown_inbox))

    # Start Bonjour advertisement (best-effort, never fails startup).
    # Uses the AsyncZeroconf API because we're already inside uvicorn's
    # asyncio loop; the sync API trips zeroconf's "blocking i/o in
    # async context" guard and times out every call.
    aiozc, info = await _start_bonjour_advertisement()
    _bonjour.update(aiozc=aiozc, info=info,
                    ip=_get_primary_lan_ip() if aiozc else None)
    follow = asyncio.create_task(_follow_network_changes())

    # Watch for a database that stays locked, and say who holds it.
    try:
        from krevon import db_lock_watch
        db_lock_watch.start()
    except Exception as e:  # noqa: BLE001
        logging.getLogger("Krevon.server").warning(
            "database lock watch startup failed (non-fatal): %s", e,
        )

    # Start the transcode-jobs worker (master/standalone only — idempotent
    # no-op on player roles). Daemon thread; survives lifespan exit.
    try:
        from krevon.transcode_worker import start_worker as _tx_start
        _tx_start()
    except Exception as e:  # noqa: BLE001
        logging.getLogger("Krevon.server").warning(
            "transcode worker startup failed (non-fatal): %s", e,
        )

    # Start the Commercial Vault ingest worker (master/standalone only;
    # daemon thread; idempotent). Downloads era-tagged commercials from
    # the configured sources when an ingest job is enqueued.
    try:
        from krevon.commercial_ingest import start_worker as _cv_start
        _cv_start()
    except Exception as e:  # noqa: BLE001
        logging.getLogger("Krevon.server").warning(
            "commercial ingest worker startup failed (non-fatal): %s", e,
        )

    # Warm the weather snapshot cache in the background so Channel 2
    # renders instantly on first tune-in instead of stalling on a ~10s
    # cold upstream build (see _prewarm_weather). Background task so it
    # never delays server startup.
    asyncio.create_task(_prewarm_weather())

    # Episode text stored before TMDB's garbled characters were repaired on
    # the way in (krevon/text_repair.py): fixed once, on the master; the
    # TVs get the rows with their next sync. A second start finds nothing.
    asyncio.create_task(_repair_stored_text())

    try:
        yield
    finally:
        follow.cancel()
        await _stop_bonjour_advertisement(_bonjour["aiozc"], _bonjour["info"])

# Create FastAPI app
from krevon import __version__ as _krevon_version  # noqa: E402
# The interactive API pages (/docs, /redoc) are OFF unless asked for:
# FastAPI's built-in pages load their scripts, styles and fonts from
# public CDNs and answer without sign-in, and this server's promise is
# that its pages load nothing from other sites (release review
# 2026-11-28). A developer turns them on with KREVON_API_DOCS=1;
# /openapi.json (the machine-readable description) stays available.
_api_docs_on = os.environ.get("KREVON_API_DOCS", "").strip().lower() in ("1", "true", "yes", "on")
fapi = FastAPI(title="Krevon API", version=_krevon_version, lifespan=_lifespan,
               docs_url="/docs" if _api_docs_on else None,
               redoc_url="/redoc" if _api_docs_on else None)

# API version gating. Every request (except the exempt static / version
# routes listed in api_version._exempt_paths) is validated against the
# X-Krevon-API-Version header so old clients get a clear 426 instead of
# a mysterious 500 when the server's response shape changes. A missing
# header is treated as legacy v1 during the grace period so existing
# iOS app builds keep working without any app-side change. See
# krevon/server/api_version.py for the full contract.
from krevon.server.api_version import APIVersionMiddleware  # noqa: E402
fapi.add_middleware(APIVersionMiddleware)

# CORS — which web pages may call this API from a browser. Only Krevon's
# own: the page's own server (same origin needs no CORS at all), pages on
# this machine or the home network (the TVs' webviews run at localhost —
# e.g. /static/games_tv_browse.html on the Mac player at localhost:4248 —
# and a TV's own portal lives at its LAN address, and both fetch the
# master directly), and names this install trusts. It used to be "*":
# any website open in a household browser could read the API and send the
# TVs commands (release review 2026-11-28). See krevon/request_trust.py.
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402


class _KrevonCORS(CORSMiddleware):
    def is_allowed_origin(self, origin: str) -> bool:
        from krevon import request_trust
        if request_trust.origin_is_allowed(origin):
            return True
        if request_trust.report_only():
            request_trust.report("page origin", origin)
            return True
        return False


fapi.add_middleware(
    _KrevonCORS,
    allow_origins=[],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Exception-logging middleware. FastAPI's default behavior on an
# unhandled exception is to log the traceback (good) but not the
# request URL or method (bad — makes it impossible to tell which
# endpoint actually broke from a multi-endpoint app). This middleware
# wraps every request, logs the URL + method when an exception
# propagates from the handler, and re-raises so FastAPI's default
# 500 handling still produces the response.
#
# Particularly useful for chasing FastAPI's jsonable_encoder errors
# (which appear deep in the encoder stack with no caller context).
# Setup-mode gate. When confs/main_config.json is missing or lacks the
# `setup_complete: true` marker, the player boots in setup mode: the
# only routes the API serves are the wizard page (/static/setup.html
# + setup.js + portal CSS), the setup endpoints (/system/setup/*),
# /system/health (so the wizard can probe master URLs), and a couple
# of /favicon-style essentials. Everything else returns 503 with
# {setup_required: true, setup_url: "/static/setup.html"} so a stale
# client tab finds out quickly. Strict-on-marker per decision 5.
_SETUP_ALLOW_PREFIXES = (
    "/system/setup",
    "/system/health",
    "/system/ping",
    "/static/setup.html",
    "/static/setup.js",
    # setup.html loads this too (the per-category rows of its scan
    # progress). It was not listed, so the wizard got a 503 for it and
    # showed the scan without them.
    "/static/progress_panel.js",
    "/static/themes/",
    # The portal stylesheet's font (release review 2026-11-28: the wizard
    # got a 503 for InterVariable.woff2 and fell back to a system font).
    "/static/fonts/",
    "/favicon.ico",
)


@fapi.middleware("http")
async def player_presence_observer(request, call_next):
    """Record every inbound request from a Krevon player so the
    Clients page can show clients that connect over the WAN tunnel
    (or any other path) without the operator having to add them to
    `runtime/fleet_targets.json` manually.

    Identifies a player request by `User-Agent`. The real client IP
    is taken from `CF-Connecting-IP` first (CF Tunnel sets it),
    falling back to `X-Forwarded-For` then `request.client.host`.
    Optional `X-Krevon-Player-Host` header carries a stable label
    (bonjour name / system hostname) so the Clients UI can show
    "living-room-mbp" instead of an IP. See krevon/player_presence.py.
    """
    ua = request.headers.get("user-agent", "") or ""
    # `Krevon-Player/1.0` (Linux Qt urllib) +
    # `KrevonPlayer/1.0.9 (...)` (Mac URLSession default).
    if "Krevon-Player" in ua or "KrevonPlayer" in ua:
        try:
            from krevon import player_presence
            # CF Tunnel forwards the real IP in CF-Connecting-IP.
            # X-Forwarded-For covers other reverse-proxy setups.
            # Fallback to the immediate peer for LAN clients.
            ip = (
                request.headers.get("cf-connecting-ip")
                or (request.headers.get("x-forwarded-for", "").split(",")[0].strip() or None)
                or (request.client.host if request.client else None)
            )
            hostname = request.headers.get("x-krevon-player-host")
            player_presence.record(
                ip=ip,
                user_agent=ua,
                hostname=hostname,
                path=request.url.path,
            )
        except Exception:
            # Never let presence-tracking break the request path.
            pass
    return await call_next(request)


@fapi.middleware("http")
async def setup_mode_gate(request, call_next):
    from krevon import setup_state
    if setup_state.is_setup_required():
        path = request.url.path
        # GET / redirects browsers straight to the wizard so the user
        # doesn't see a 503 when they just type the host into a tab.
        # Preserve the query string — the boot-time banner hands the
        # operator a URL like `/?token=NNNNNN`, and we need that
        # token to survive the redirect into the wizard page so the
        # frontend can pre-fill it.
        if path == "/" and request.method == "GET":
            from fastapi.responses import RedirectResponse
            qs = request.url.query
            target = "/static/setup.html" + (f"?{qs}" if qs else "")
            return RedirectResponse(url=target, status_code=307)
        if not any(path == p or path.startswith(p) for p in _SETUP_ALLOW_PREFIXES):
            from fastapi.responses import JSONResponse
            return JSONResponse(
                status_code=503,
                content={
                    "setup_required": True,
                    "setup_url": "/static/setup.html",
                    # Before setup this box is neither a server nor a
                    # player yet (it used to say "Player", on a server too).
                    "detail": "Krevon needs first-run setup. Visit /static/setup.html.",
                },
            )
    return await call_next(request)


# Auth gate. Browsers loading any /static/*.html page without a valid
# session cookie are redirected to /static/login.html?next=<original>.
# JSON / API requests are NOT redirected — the per-route dependencies
# (require_login, require_capability, require_admin) raise 401/403,
# which the frontend turns into a re-login prompt or hides the UI.
#
# Allow-list below covers paths that have to work pre-login:
#   - /auth/*               login, setup, capabilities probe
#   - /static/login.html    the page itself
#   - /static/setup.html    first-run wizard (no users yet either)
#   - shared portal assets so the login page actually renders
#   - /favicon.ico
#   - on-TV WKWebView pages (guide_channel.html, ppv station web_url
#     pages, the games browse page, etc) — these load INSIDE the
#     player and are trusted by virtue of being in the player's own
#     web view. They identify themselves with the X-Krevon-Player
#     header injected by every player; master honors that header
#     instead of requiring a session cookie.
_AUTH_ALWAYS_ALLOW_PREFIXES = (
    "/auth/",
    "/static/login.html",
    "/static/setup.html",
    "/static/setup.js",
    "/static/themes/",
    "/static/common.css",
    "/static/common.js",
    "/static/krevon_client.js",
    "/static/auth.js",
    "/favicon.ico",
)
# HTML pages that are loaded INSIDE the on-TV player view — must
# work without a session because the player itself is the trusted
# caller. Each page is responsible for never exposing portal-wide
# admin actions; they're channel-scoped.
_AUTH_PLAYER_VIEW_HTML = (
    "/static/studio_tv.html",   # Studio ch99 — PIN-gated inside the page
    "/static/guide_channel.html",
    "/static/games_tv_browse.html",
    "/static/ppv/",
    "/static/weather/",
    "/static/music/",
)
# Admin-only HTML pages that should NEVER be reachable from a
# player box (whose own auth_gate is bypassed for normal pages).
# Hardened 2026-05-03 after a code-review pass flagged that the
# bypass was making the entire admin HTML surface discoverable
# anonymously on LAN via a player's portal proxy.
_PLAYER_ADMIN_HIDE_PATHS = {
    "/static/users.html",
    "/static/api_keys.html",
    "/static/adult.html",
    "/static/features.html",
    "/static/backups.html",
    "/static/clients.html",
    "/static/livetv_settings.html",
    "/static/auto_extend.html",
    "/static/programming.html",
    "/static/sequences.html",
    "/static/genres.html",
    "/static/library.html",
    "/static/stations.html",
    "/static/schedule.html",
}
_PLAYER_ADMIN_HIDE_PREFIXES = (
    "/auth/users",   # the CRUD endpoints; harmless on player but no reason to expose
)
_PLAYER_HEADER = "x-krevon-player"


def _addon_page_file(url_path: str):
    """The file an installed add-on serves at this /static/ path, or
    None. Krevon's own files are looked up first, so this only answers
    for paths nothing in the static tree has."""
    try:
        from krevon import addons
        return addons.registry().page_file(url_path)
    except Exception:  # noqa: BLE001
        return None


def _addon_page_is_on_tv(url_path: str) -> bool:
    """True for an add-on's channel page — shown inside a TV, so it
    loads without a sign-in like the pages listed above."""
    try:
        from krevon import addons
        return addons.registry().is_on_tv_page(url_path)
    except Exception:  # noqa: BLE001
        return False


def _run_addon_start_steps(conf) -> None:
    """Server start: make sure the stations of installed add-ons exist.
    A failing one is logged and skipped inside."""
    try:
        from krevon import addons
        addons.registry().provision_stations(conf)
    except Exception as e:  # noqa: BLE001
        logging.getLogger("Krevon.api_boot").warning(
            "add-on stations could not be set up (continuing without them): %s", e,
        )


def _looks_like_browser_html(request) -> bool:
    """True when the request is a top-level HTML navigation, NOT an
    XHR/fetch call. Used to decide redirect-vs-401."""
    path = request.url.path
    if not path.endswith(".html") and path != "/":
        return False
    accept = (request.headers.get("accept") or "").lower()
    # Fetch/XHR usually sends `accept: */*` or application/json.
    return "text/html" in accept


@fapi.middleware("http")
async def auth_gate(request, call_next):
    """Phase-1 auth gate: gates ONLY portal HTML page loads.

    Master + standalone enforce login. PLAYER boxes deliberately
    SKIP the gate — they're read-mostly portals (Channel Visibility
    is the one mutating page and it's gated server-side via
    require_admin), LAN-trusted, and we don't want a per-box login
    on every TV in the house. Master remains the single point of
    identity + capability assignment.

    APIs remain unauthenticated in this phase so that existing M2M
    callers (Mac/Linux player → master sync, iOS Remote, on-TV
    WKWebView pages) keep working without any client-side change.
    Phase 2 will lock down APIs via per-route `require_capability`
    dependencies once the player-side API-key header is wired.

    The on-TV WKWebView HTML pages (guide_channel.html, ppv pages,
    games browse) are explicitly allowed without a session because
    they're loaded inside a player's own browser, where the player
    is the trusted caller — there's no human credential to ask for
    on the TV. They're listed in _AUTH_PLAYER_VIEW_HTML below.
    """
    path = request.url.path
    method = request.method

    # Never gate setup-mode traffic — the setup-mode middleware above
    # already handles "no main_config yet" before we get here.
    try:
        from krevon import setup_state
        if setup_state.is_setup_required():
            return await call_next(request)
    except Exception:  # noqa: BLE001
        return await call_next(request)

    # Player-role bypass — but ONLY skip the gate for non-admin
    # surfaces. Admin HTML pages on a player would otherwise load
    # anonymously (master never set our cookie), exposing the admin
    # surface bytes-for-bytes to anyone on the LAN. List the admin-
    # only HTML paths and 404 them on a player; let everything else
    # through (player portals are read-mostly and LAN-trusted).
    try:
        from krevon.station_manager import StationManager
        role = (StationManager().server_conf.get("role") or "").lower()
        if role == "player":
            # Hard-block admin HTML pages on players — they're meant
            # for master only. Players that proxy them from master
            # would normally show login.html; here we 404 directly
            # so the bare HTML structure isn't discoverable either.
            if path in _PLAYER_ADMIN_HIDE_PATHS or any(
                path.startswith(p) for p in _PLAYER_ADMIN_HIDE_PREFIXES
            ):
                from fastapi.responses import JSONResponse
                return JSONResponse(
                    status_code=404,
                    content={"detail": "not available on player boxes"},
                )
            return await call_next(request)
    except Exception:  # noqa: BLE001
        pass

    # Only gate browser HTML page loads. Everything else (API calls,
    # static asset GETs for CSS/JS/images) flows through unchanged.
    if not _looks_like_browser_html(request) or method != "GET":
        return await call_next(request)

    # Always-allow paths (login page, setup wizard, themes, common assets).
    if any(path == p or path.startswith(p) for p in _AUTH_ALWAYS_ALLOW_PREFIXES):
        return await call_next(request)

    # On-TV WKWebView HTML pages — trusted by virtue of being loaded
    # inside the player's own browser. The portal sidebar never
    # links to these so an admin browsing the master would be in
    # the gated path below.
    if any(path.startswith(p) for p in _AUTH_PLAYER_VIEW_HTML) \
            or _addon_page_is_on_tv(path):
        return await call_next(request)

    # Logged-in browser → through.
    from krevon import auth as kauth
    user = kauth.current_user_from_request(request)
    if user is not None:
        return await call_next(request)

    # Not logged in → bounce to login page with return URL.
    from fastapi.responses import RedirectResponse
    from urllib.parse import quote
    next_url = path
    if request.url.query:
        next_url = f"{path}?{request.url.query}"
    target = "/static/login.html?next=" + quote(next_url, safe="")
    return RedirectResponse(url=target, status_code=307)


# Paths that must answer even at an address this install doesn't know
# yet: signing in is HOW an address becomes known, a TV asking to pair has
# no credential yet, and health carries nothing private. (Mac updates
# left this list on 2026-11-28: they need a paired TV's token, and a
# token proves itself at any address.)
_UNTRUSTED_HOST_ALLOW_PREFIXES = _AUTH_ALWAYS_ALLOW_PREFIXES + (
    "/system/health",
    "/system/ping",
    "/system/pairing/",
    "/static/vendor/pure-min.css",   # the sign-in page's own assets
    "/static/fonts/",
)
_SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
_host_refusals_logged: dict = {}


def _request_proves_itself(request) -> bool:
    """A caller that holds a credential a hostile web page can't have: a
    portal session, a paired TV's token, or the media secret."""
    from krevon import auth as kauth
    try:
        if kauth.current_user_from_request(request) is not None:
            return True
        if kauth._request_has_media_secret(request):
            return True
        from krevon import player_pairing
        return player_pairing.player_from_request(request) is not None
    except Exception:  # noqa: BLE001
        return False


@fapi.middleware("http")
async def request_guard(request, call_next):
    """Two browser-borne attacks, stopped before any route runs.

    Cross-site request forgery: a web page the user happens to have open
    makes their browser send US a command. Browsers label such requests
    with the sending page's Origin; state-changing requests from a page
    that isn't one of ours are refused.

    DNS rebinding: a hostile site points its own name at this server so
    the browser treats our API as "its" site. Such requests arrive
    addressed to a name we don't answer to; they are refused unless the
    caller proves itself (which also teaches us the name).
    """
    from krevon import request_trust
    from fastapi.responses import JSONResponse
    path = request.url.path
    host = request_trust.request_host(request)

    if host and not request_trust.host_is_trusted(host):
        if _request_proves_itself(request):
            request_trust.learn_host(host)
        elif request_trust.report_only():
            request_trust.report("host name", host, path)
        elif not any(path == p or path.startswith(p)
                     for p in _UNTRUSTED_HOST_ALLOW_PREFIXES):
            now = time.time()
            if now - _host_refusals_logged.get(host, 0) > 3600:
                if len(_host_refusals_logged) > 200:
                    _host_refusals_logged.clear()
                _host_refusals_logged[host] = now
                logging.getLogger("Krevon.request_guard").info(
                    "refused a request addressed to unknown host '%s' "
                    "(sign in at that address, or add it to trusted_hosts "
                    "in main_config.json)", host)
            if _looks_like_browser_html(request) and request.method == "GET":
                from fastapi.responses import RedirectResponse
                return RedirectResponse(url="/static/login.html", status_code=307)
            return JSONResponse(status_code=421, content={
                "detail": "This server doesn't recognise the address "
                          f"'{host}'. Sign in at /static/login.html on this "
                          "address to trust it, or add it to trusted_hosts "
                          "in main_config.json.",
                "untrusted_host": host,
            })

    # A TV's commands also answer to GET (/player/channels/<n> tunes it),
    # so any web page could fire them with an <img> pointed at the TV
    # (release review 2026-12-04). Browsers say where a request comes
    # from; a cross-site GET there is refused unless it comes from one of
    # our own origins. Apps and the TVs' own clients send no such header.
    if (request.method in _SAFE_METHODS and path.startswith("/player/")
            and request.headers.get("sec-fetch-site") == "cross-site"):
        origin = request.headers.get("origin")
        if not (origin and request_trust.origin_is_allowed(
                origin, request.headers.get("host", ""))):
            if request_trust.report_only():
                request_trust.report("cross-site TV command from", origin or "a web page", path)
            else:
                return JSONResponse(status_code=403, content={
                    "detail": "Cross-site request refused.",
                })

    if request.method not in _SAFE_METHODS:
        origin = request.headers.get("origin")
        if origin is not None and not request_trust.origin_is_allowed(
                origin, request.headers.get("host", "")):
            if request_trust.report_only():
                request_trust.report("cross-site request from", origin, path)
            else:
                return JSONResponse(status_code=403, content={
                    "detail": "Cross-site request refused.",
                })
    return await call_next(request)


@fapi.middleware("http")
async def log_exception_with_url(request, call_next):
    try:
        return await call_next(request)
    except Exception as exc:
        # exc_info=True records the full traceback. The URL+method
        # are added as a prefix so a grep for the URL turns up both
        # this line AND the traceback that follows in journalctl.
        logging.getLogger("Krevon.unhandled").error(
            "Unhandled exception in %s %s -> %s: %s",
            request.method,
            request.url.path,
            type(exc).__name__,
            exc,
            exc_info=True,
        )
        raise

# Cache-Control for static assets. FastAPI's StaticFiles sets a
# good ETag + Last-Modified but no Cache-Control, so browsers fall
# back to heuristic caching — for a file last modified N days ago
# they cache locally for ~10% of N with NO revalidation, meaning
# a freshly-deployed CSS/JS change is invisible until the user does
# a hard reload. That bit after every portal deploy.
#
# no-cache here doesn't mean "don't cache" — it means "cache is
# fine but revalidate with the server on every request." The ETag
# we already emit means those revalidations 304 when nothing
# changed (cheap: no body bytes fly), and 200 with fresh bytes
# when something did. Net effect: instant updates on deploy,
# no bandwidth hit day-to-day.
# Asset extensions whose content genuinely never changes for a given
# filename — fonts (their internal version is the filename) and the
# self-hosted GeoJSON map / cities data (Natural Earth is versioned;
# we'd ship a new filename to update). These get long-max-age +
# immutable so every player reload doesn't refetch ~10 MB of static
# data. Everything else stays no-store per the WKWebView incident.
_IMMUTABLE_STATIC_EXTS = (
    ".woff2", ".woff", ".ttf", ".otf",
    ".geojson",
)
# Explicit MIME overrides — some container Python builds ship a
# mimetypes DB missing woff2 (returns text/plain), and geojson isn't
# in any stdlib version. Set the right header ourselves.
_STATIC_MIME_OVERRIDES = {
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".geojson": "application/geo+json",
}


@fapi.middleware("http")
async def no_cache_for_static(request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/static/") or path == "/favicon.ico":
        # Pull the extension once so the MIME override + cache-control
        # branches share the same lookup.
        dot = path.rfind(".")
        ext = path[dot:].lower() if dot != -1 else ""

        if ext in _STATIC_MIME_OVERRIDES:
            response.headers["Content-Type"] = _STATIC_MIME_OVERRIDES[ext]

        if ext in _IMMUTABLE_STATIC_EXTS:
            # 1 year + immutable — browsers won't even revalidate. To
            # ship an update, rename the file (we don't, but the cost
            # of being wrong is one stale font reload).
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            # Strip the no-cache belt-and-suspenders since we WANT
            # caching here. Starlette's MutableHeaders supports
            # `__delitem__` but not `.pop()`.
            if "Pragma" in response.headers:
                del response.headers["Pragma"]
            if "Expires" in response.headers:
                del response.headers["Expires"]
        else:
            # `no-store` forbids caching ENTIRELY (vs `no-cache` which
            # caches but always revalidates). WKWebView in KrevonPlayer
            # was found to ignore the no-cache + revalidate combo and
            # serve stale HTML across page navigations on 2026-04-25 —
            # debug pill commit 65c136b shipped to master but the Mac
            # player's webview kept rendering the previous version.
            # `no-store` is the bigger hammer that all browsers respect.
            # Pragma + Expires are belt-and-suspenders for legacy proxies.
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
    return response


async def _serve_html_or_proxy(local_filename: str, master_path: str, request: Request):
    """Serve a top-level HTML page.

    On master/standalone: returns the local file from STATIC_DIR.
    On player: fetches from master so player boxes never serve a stale
    copy of `/`, `/remote`, `/livetv` etc. (Same divergence problem the
    /static/* proxy already solves for CSS/JS — the dashboard HTML
    itself was the last unproxied surface, so a player with an old
    deployed index.html would render an obsolete dashboard pointing at
    endpoints that have since been removed.)

    Falls back to the local copy when master is unreachable so the
    portal stays usable through a LAN blip.
    """
    import os as _os
    local_path = _os.path.join(STATIC_DIR, local_filename)

    try:
        from krevon.station_manager import StationManager
        conf = StationManager().server_conf
    except Exception:
        conf = {}

    is_player = conf.get("role") == "player"
    master_url = conf.get("master_url") if is_player else None

    if is_player and master_url:
        master_url = str(master_url).rstrip("/")
        target = f"{master_url}{master_path}"
        if request.url.query:
            target = f"{target}?{request.url.query}"
        import asyncio as _asyncio
        sess = _get_static_proxy_session()
        try:
            r = await _asyncio.to_thread(sess.get, target, timeout=10)
        except _StaticProxyRequestException as e:
            if _os.path.isfile(local_path):
                return FileResponse(local_path)
            raise HTTPException(
                status_code=504,
                detail=f"Master at {master_url} unreachable and no local copy: {e}",
            )
        ct = r.headers.get("Content-Type", "text/html; charset=utf-8")
        return Response(content=r.content, status_code=r.status_code, media_type=ct)

    return FileResponse(local_path)


@fapi.get("/")
async def root(request: Request):
    return await _serve_html_or_proxy("index.html", "/", request)

@fapi.get("/remote")
async def remote(request: Request):
    return await _serve_html_or_proxy("remote.html", "/remote", request)

@fapi.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return FileResponse(os.path.join(STATIC_DIR, "favicon.ico"))


# /static/* proxy: when this box is a player, fetch the bytes from
# master instead of serving the local copy. Means portal changes
# (HTML / JS / CSS / sidebar / etc.) deploy by updating master only —
# every player picks them up on next request, no per-box git pull
# needed. Falls back to local file if master is unreachable so the
# portal stays usable when the LAN dies.
#
# Registered as a route (not a mount) so it intercepts BEFORE the
# StaticFiles mount that the start fns add at boot. Same trick the
# music_art / system_art routes use to layer on top of the mounts.
#
# Master + standalone: short-circuits to local file (== same behavior
# as the StaticFiles mount, just with explicit path resolution).
_static_proxy_session = None
_static_proxy_session_lock = None


def _get_static_proxy_session():
    """Module-level requests.Session reused across all static_proxy
    calls so TCP connections to master are kept alive instead of
    a fresh handshake per asset."""
    global _static_proxy_session, _static_proxy_session_lock
    if _static_proxy_session is not None:
        return _static_proxy_session
    if _static_proxy_session_lock is None:
        import threading
        _static_proxy_session_lock = threading.Lock()
    with _static_proxy_session_lock:
        if _static_proxy_session is None:
            import requests as _requests
            from requests.adapters import HTTPAdapter as _HTTPAdapter
            _static_proxy_session = _requests.Session()
            # A show page asks for 20+ assets at once (each in its own
            # to_thread worker, up to 32); the default pool keeps 10 and
            # logged a "Connection pool is full, discarding connection"
            # WARNING for every extra one (a Linux player, 2026-11-23).
            _adapter = _HTTPAdapter(pool_connections=4, pool_maxsize=32)
            _static_proxy_session.mount("http://", _adapter)
            _static_proxy_session.mount("https://", _adapter)
    return _static_proxy_session


# Pull the exception type up to module level so the import lives once
# instead of inside every static_proxy call.
import requests as _StaticProxyRequests
_StaticProxyRequestException = _StaticProxyRequests.RequestException


@fapi.get("/static/{path:path}", include_in_schema=False)
async def static_proxy(path: str, request: Request):
    import os as _os
    # Canonicalize and require the resolved path to live UNDER
    # STATIC_DIR. Without this, `/static/../../etc/passwd` and
    # similar would happily walk out of the static tree. We don't
    # WAN-expose master, but the cost of the check is one realpath
    # call and it removes a footgun if anyone ever does.
    static_root = _os.path.realpath(STATIC_DIR)
    local = _os.path.realpath(_os.path.join(static_root, path))
    if local != static_root and not local.startswith(static_root + _os.sep):
        raise HTTPException(status_code=404, detail="not found")

    # Resolve role lazily — StationManager init can be heavy, but at
    # this point in process lifetime it's already loaded once at
    # startup so this is a cached read.
    try:
        from krevon.station_manager import StationManager
        conf = StationManager().server_conf
    except Exception:
        conf = {}

    is_player = conf.get("role") == "player"
    master_url = conf.get("master_url") if is_player else None

    if is_player and master_url:
        master_url = str(master_url).rstrip("/")
        target = f"{master_url}/static/{path}"
        if request.url.query:
            target = f"{target}?{request.url.query}"
        import asyncio as _asyncio
        # Reuse a module-level requests.Session so we don't burn a
        # TCP handshake per asset (a portal page with 20 assets used
        # to do 20 handshakes). Session is thread-safe; one per
        # process is plenty.
        sess = _get_static_proxy_session()
        try:
            r = await _asyncio.to_thread(
                sess.get, target, timeout=10,
            )
        except _StaticProxyRequestException as e:
            # Master unreachable — fall back to local copy if we still
            # have one. Beats 5xx-ing the whole portal when the LAN
            # blips. The local copy may be stale (which is exactly the
            # problem this proxy was built to fix) but it's better
            # than nothing.
            if _os.path.isfile(local):
                return FileResponse(local)
            addon_file = _addon_page_file(f"/static/{path}")
            if addon_file:
                return FileResponse(addon_file)
            raise HTTPException(
                status_code=504,
                detail=f"Master at {master_url} unreachable and no local copy: {e}",
            )
        ct = r.headers.get("Content-Type", "application/octet-stream")
        return Response(content=r.content, status_code=r.status_code, media_type=ct)

    # Master or standalone — serve directly from disk (same as the
    # StaticFiles mount would have done; explicit so this route
    # can pre-empt the mount).
    if not _os.path.isfile(local):
        # Honor StaticFiles "html=true" behavior for directories: if
        # path is a dir, serve its index.html.
        index_candidate = _os.path.join(local, "index.html")
        if _os.path.isdir(local) and _os.path.isfile(index_candidate):
            return FileResponse(index_candidate)
        # A page an installed add-on serves (krevon/addons.py).
        addon_file = _addon_page_file(f"/static/{path}")
        if addon_file:
            return FileResponse(addon_file)
        raise HTTPException(status_code=404, detail=f"/static/{path} not found")
    return FileResponse(local)

@fapi.get("/livetv")
async def livetv(request: Request):
    """Live TV picker page.

    Served locally on every box (master/standalone AND player). The
    page itself is identical; what differs is where the in-page JS
    sends its /livetv/* and HLS requests:

      - master/standalone: relative URLs land on this box, where the
        broadcaster routes live.
      - player: page-side JS detects role=player from /stations/
        server-info and rewrites every /livetv/* + HLS URL to an
        ABSOLUTE master URL, so the browser fetches HLS manifests
        and .ts segments directly from master. No proxy bandwidth
        tax, and the player URL stays in the address bar (so users
        don't accidentally end up in the master's admin portal).

    Was redirecting players to master's /livetv URL until 2026-05-01;
    the cross-portal jump was reported as disorienting and
    blocked the eventual master-portal lockdown. Player keeps its
    own portal context now; only the streaming bytes travel from
    master.
    """
    return await _serve_html_or_proxy("livetv.html", "/livetv", request)


# Music album art. Master owns the real files under runtime/music_art/;
# players have the library DB (synced from master) but NOT those bytes.
# Serve local first, fall back to master-proxy on player boxes so the
# music browse pages work everywhere without needing a per-box sync of
# the art directory. Registered as a route (not a mount) so the player
# branch can run before StaticFiles tries to 404.
@fapi.get("/runtime/music_art/{filename}", include_in_schema=False)
async def music_art(filename: str, request: Request):
    # Block path-traversal attempts outright. filename is expected to
    # be a sha1-hash.<ext> so no slashes or dots-beyond-extension.
    if "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="Bad filename")
    local = os.path.join("runtime", "music_art", filename)
    if os.path.isfile(local):
        return _runtime_image_response(local, filename)
    # Fall through to master if this is a player box.
    from krevon.server.api._master_proxy import proxy_get_to_master_if_player
    proxied = await proxy_get_to_master_if_player(request)
    if proxied is not None:
        return proxied
    raise HTTPException(status_code=404,
                        detail=f"music_art/{filename} not found locally")


# Sparkle auto-update feed + files for the Mac player.
#
# A Mac reads <its server>/updates/appcast.xml and downloads the update
# from the same server; krevon/mac_update_relay.py decides what the feed
# offers: versions this server relayed from Krevon's release site
# (runtime/updates/relay/<version>/), or the files someone placed in
# runtime/updates/ by hand (the maintainer's release.sh deploys his own
# builds that way). Players host nothing here; a Mac asks its server.
#
# Everything under /updates/ is for the household's own Macs: a paired
# TV's token or an admin session (decision 2026-11-28; it used to answer
# anyone who guessed the URL). The Mac app sends its token on Sparkle's
# requests. An app from before that change sends none, so once the
# server requires paired TVs it sees no further updates and the next
# version is installed once by hand (docs/install-player.md).
# FileResponse answers Range requests, which Sparkle's downloads use.
@fapi.get("/updates/appcast.xml", include_in_schema=False,
          dependencies=[Depends(require_player_or_admin)])
async def mac_update_feed():
    from krevon import mac_update_relay
    body = await asyncio.to_thread(mac_update_relay.appcast_bytes)
    return Response(content=body, media_type="application/xml",
                    headers={"Cache-Control": "no-store"})


# The Intel Macs' feed (2026-12-02: the player ships as an Apple silicon
# and an Intel build; the Intel one reads this address). Before the
# generic /updates/{filename} below, so a relayed release has an Intel
# feed too; a hand-placed appcast-intel.xml is served as it is.
@fapi.get("/updates/appcast-intel.xml", include_in_schema=False,
          dependencies=[Depends(require_player_or_admin)])
async def mac_update_feed_intel():
    from krevon import mac_update_relay
    body = await asyncio.to_thread(mac_update_relay.appcast_bytes, "x86_64")
    return Response(content=body, media_type="application/xml",
                    headers={"Cache-Control": "no-store"})


@fapi.get("/updates/relay/{version}/{filename}", include_in_schema=False,
          dependencies=[Depends(require_player_or_admin)])
async def mac_update_relayed_file(version: str, filename: str):
    from krevon import mac_update_relay
    local = await asyncio.to_thread(mac_update_relay.relayed_file, version, filename)
    if local is None:
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(local, media_type="application/octet-stream",
                        filename=filename)


@fapi.post("/system/windows-update/now", include_in_schema=False)
async def windows_update_now(request: Request):
    """Settings → Software Update → Update now on a Windows TV (the GUI
    process asks its own server over localhost). Only from this machine."""
    host = (request.client.host if request.client else "") or ""
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(status_code=403, detail="only from this TV")
    try:
        from krevon.windows_update import UpdateAgent as WindowsUpdateAgent
    except ImportError:
        raise HTTPException(status_code=404, detail="no Windows updater here")
    agent = WindowsUpdateAgent._instance
    if agent is None:
        raise HTTPException(status_code=404, detail="no Windows updater here")
    ok, message = await asyncio.to_thread(agent.update_now)
    return {"ok": ok, "message": message}


# Windows player updates (2026-11-30): what this server offers its Windows
# TVs, as latest.json — {"manifest": "<json text>", "signature":
# "<base64>"}, the manifest signed with Krevon's release key
# (install/release-signing-key.pem) and naming the installer, its size and
# SHA-256 — plus that installer. krevon/windows_update_relay.py decides
# what it is: the Windows build this server release names, relayed from
# Krevon's release site, or the files someone placed in
# runtime/updates/windows/ by hand. A Windows TV checks the signature and
# the checksum before anything runs (krevon/windows_update.py). Paired TVs
# and admins only, as for the Mac.
@fapi.get("/updates/windows/latest.json", include_in_schema=False,
          dependencies=[Depends(require_player_or_admin)])
async def windows_update_latest():
    from krevon import windows_update_relay
    local = await asyncio.to_thread(windows_update_relay.offer_path)
    if local is None:
        raise HTTPException(status_code=404, detail="no Windows update offered")
    return FileResponse(local, media_type="application/json",
                        headers={"Cache-Control": "no-store"})


@fapi.get("/updates/windows/{filename}", include_in_schema=False,
          dependencies=[Depends(require_player_or_admin)])
async def windows_update_file(filename: str):
    from krevon import windows_update_relay
    if ("/" in filename or "\\" in filename or ".." in filename
            or filename.startswith(".") or not filename.endswith(".exe")):
        raise HTTPException(status_code=400, detail="Bad filename")
    local = await asyncio.to_thread(windows_update_relay.installer_path, filename)
    if local is None:
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(local, media_type="application/octet-stream",
                        filename=filename)


@fapi.get("/updates/{filename}", include_in_schema=False,
          dependencies=[Depends(require_player_or_admin)])
async def mac_update_placed_file(filename: str):
    if ("/" in filename or "\\" in filename or ".." in filename
            or filename.startswith(".")):
        raise HTTPException(status_code=400, detail="Bad filename")
    local = os.path.join("runtime", "updates", filename)
    if not os.path.isfile(local):
        raise HTTPException(status_code=404,
                            detail=f"updates/{filename} not found")
    if filename.endswith((".pkg", ".zip")):
        return FileResponse(local, media_type="application/octet-stream",
                            filename=filename)
    return FileResponse(local)


# Channel logos for the on-screen info banner. Operator uploads via
# /system/channel_logos/upload land in master's runtime/channel_
# logos/; players don't have a copy, so the same local-first /
# master-proxy fallback we use for music_art lets the player render
# the banner image without each player needing its own copy.
# Long-cache headers for runtime image assets. The dashboard renders
# 20+ channel logos at ~250KB each; without browser caching, every
# page load re-fetches the lot. Logos rarely change (uploads happen
# weekly at most). 1 day cache + ETag/If-None-Match short-circuits
# repeat fetches even across reloads. Operators editing a logo see
# the new version on the next reload because the browser still
# revalidates the ETag — but it's a 304 instead of a 200+payload.
_RUNTIME_IMAGE_CACHE_HEADERS = {
    "Cache-Control": "public, max-age=86400, stale-while-revalidate=604800",
}


def _runtime_image_response(local_path: str, filename: str) -> FileResponse:
    """FileResponse with image-aware media type + browser cache hints.
    Routes that serve runtime images (channel_logos, system_art,
    music_art, etc.) use this so we get correct Content-Type AND
    real caching instead of FastAPI's default text/plain + no
    Cache-Control."""
    media = "application/octet-stream"
    lower = filename.lower()
    if   lower.endswith(".webp"): media = "image/webp"
    elif lower.endswith(".png"):  media = "image/png"
    elif lower.endswith(".jpg") or lower.endswith(".jpeg"): media = "image/jpeg"
    elif lower.endswith(".svg"):  media = "image/svg+xml"
    elif lower.endswith(".gif"):  media = "image/gif"
    return FileResponse(
        local_path,
        media_type=media,
        headers=_RUNTIME_IMAGE_CACHE_HEADERS,
    )


@fapi.get("/runtime/channel_logos/{filename}", include_in_schema=False)
async def channel_logo(filename: str, request: Request):
    if "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="Bad filename")
    local = os.path.join("runtime", "channel_logos", filename)
    if os.path.isfile(local):
        return _runtime_image_response(local, filename)
    from krevon.server.api._master_proxy import proxy_get_to_master_if_player
    proxied = await proxy_get_to_master_if_player(request)
    if proxied is not None:
        return proxied
    raise HTTPException(status_code=404,
                        detail=f"channel_logos/{filename} not found locally")


# The built-in channels' logos (krevon/system_logos.py): shipped with the
# code, so every box has them; the master fallback covers a player whose
# copy is older than its server's.
@fapi.get("/runtime/system_logos/{filename}", include_in_schema=False)
async def system_logo(filename: str, request: Request):
    if "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="Bad filename")
    local = os.path.join("runtime", "system_logos", filename)
    if os.path.isfile(local):
        return _runtime_image_response(local, filename)
    from krevon.server.api._master_proxy import proxy_get_to_master_if_player
    proxied = await proxy_get_to_master_if_player(request)
    if proxied is not None:
        return proxied
    raise HTTPException(status_code=404,
                        detail=f"system_logos/{filename} not found locally")


# Game-system banner art. Master owns the real files under
# runtime/system_art/; players have the library DB (which carries
# the image_url string) but NOT those bytes. Same local-first /
# master-proxy fallback as music_art so the games landing page +
# per-system detail page render cover art on player boxes too.
@fapi.get("/runtime/system_art/{filename}", include_in_schema=False)
async def system_art(filename: str, request: Request):
    if "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="Bad filename")
    local = os.path.join("runtime", "system_art", filename)
    if os.path.isfile(local):
        return _runtime_image_response(local, filename)
    from krevon.server.api._master_proxy import proxy_get_to_master_if_player
    proxied = await proxy_get_to_master_if_player(request)
    if proxied is not None:
        return proxied
    raise HTTPException(status_code=404,
                        detail=f"system_art/{filename} not found locally")


# Every API area (stations, schedules, player, …) is its own module in
# krevon/server/api; the package lists them in the order they are added.
for _api_area in routers:
    fapi.include_router(_api_area)


class _HideStatusPolls(logging.Filter):
    """Players and portal pages ask /player/status every second or two;
    a line per ask in the access log would drown everything else."""

    def filter(self, record):
        return "/player/status" not in record.getMessage()


def hide_status_polls_from_access_log():
    """Keep /player/status requests out of uvicorn's access log. Safe
    to call more than once."""
    access_log = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _HideStatusPolls) for f in access_log.filters):
        access_log.addFilter(_HideStatusPolls())


def _port_taken(host: str, port: int) -> str:
    """'' when host:port can be bound now, else what the OS said."""
    import socket
    host = host or "0.0.0.0"
    # The family the bind will use: a host NAME resolves like Uvicorn
    # resolves it (one with only an IPv6 address was tried as IPv4 and
    # reported taken, review 2026-12-05).
    try:
        info = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM,
                                  flags=socket.AI_PASSIVE)[0]
        family, address = info[0], info[4]
    except OSError:
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        address = (host, port)
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        if sys.platform == "win32":
            # Windows: an exclusive bind, so a port another program holds
            # is refused (SO_REUSEADDR there would let both bind).
            sock.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_EXCLUSIVEADDRUSE", -5), 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(address)
        return ""
    except OSError as e:
        return str(e)
    finally:
        sock.close()


def run_with_shutdown_queue(shutdown_queue, command_queue,
                            input_cmd_queue=None):
    """Entry point for the API server subprocess. The optional
    ``input_cmd_queue`` is a multiprocessing.Queue used to forward
    LibretroInputProvider commands (set_calibration / save_mapping
    / consume_capture / preferred_port / delete_mapping) to the
    player process — which owns the only SDL instance for the
    controllers + the live state file at ``/tmp/krevon-input-state.json``
    that this process reads for GET endpoints. Older callers that
    don't pass it just lose calibration UI; everything else works.
    """
    global _shutdown_inbox
    hide_status_polls_from_access_log()
    _shutdown_inbox = shutdown_queue
    # The routes find the player's queues on the app's state.
    fapi.state.player_command_queue = command_queue
    fapi.state.input_cmd_queue = input_cmd_queue

    # The portal's files come from STATIC_DIR (found from this file, not
    # the working folder, so snap / Flatpak launchers work too); the
    # static_proxy route above answers /static/* first and uses the same
    # folder. Guide videos are served straight from runtime/.
    guide_videos = os.path.join("runtime", "guide_videos")
    os.makedirs(guide_videos, exist_ok=True)
    fapi.mount("/static", StaticFiles(directory=STATIC_DIR, html="true"), name="static")
    fapi.mount("/guide_videos", StaticFiles(directory=guide_videos), name="guide_videos")
    # runtime/music_art/ served by the @fapi.get("/runtime/music_art/
    # {filename}") handler above — local first, master-proxy fallback
    # for player boxes. Just make sure the dir exists so a standalone
    # scanner doesn't fail on first write.
    os.makedirs("runtime/music_art", exist_ok=True)
    # runtime/system_art/ — admin-uploaded banner images for game
    # systems (NES.jpg, snes.png, …). Served by the @fapi.get
    # handler below using the same local-first / master-proxy pattern
    # so players can render the banners without a per-box copy.
    os.makedirs("runtime/system_art", exist_ok=True)
    conf = StationManager().server_conf
    # Is the port free? Checked before anything starts: a player whose
    # port another program holds used to start its pairing and sync
    # workers, fail to bind a moment later with the error lost (a Windows
    # player has no console), and sit there unpaired and unreachable
    # (2026-12-05: a player set to 7979 on a PC that also runs the
    # Krevon Server app).
    taken = _port_taken(conf.get("server_host") or "0.0.0.0", int(conf["server_port"]))
    if taken:
        logging.getLogger("Krevon.api_boot").error(
            "port %s is in use by another program (%s), so this %s cannot "
            "start its server: the remote, pairing and updates will not work. "
            "Close that program, or set server_port in confs/main_config.json "
            "to a free port%s, then start Krevon again.",
            conf["server_port"], taken, conf.get("role") or "server",
            " (a TV normally uses 7978)" if conf.get("role") == "player" else "")
        return

    # Game Rentals pool (M-GR-1) — idempotently create the browse
    # channel + per-system rental slot stations from the operator's
    # main_config.games_rentals block. No-op if the block is absent
    # (rentals stay disabled). Master-only; players never auto-create
    # stations. Existing files are preserved on subsequent boots.
    try:
        if conf.get("role") in ("master", "standalone"):
            from krevon import game_rentals_pool
            # Use server_conf (schema-validated, defaults applied) NOT
            # raw main_config.json. As of 2026-05-01 games_rentals has
            # a non-null default at the schema level (always-on game
            # rentals — channel 4 + NES 401-405 + SNES 406-410), so
            # passing raw JSON would silently skip the default and
            # leave a fresh install without a Games channel.
            game_rentals_pool.ensure_slot_stations(conf)
    except Exception as e:
        logging.getLogger("Krevon.api_boot").warning(
            "game_rentals pool ensure failed (continuing without rentals): %s", e,
        )

    # Guide bootstrap — guarantee a Guide station at channel 1.
    # Hardwired channel: users never create or delete it. Idempotent;
    # no-op if the Guide is already at ch 1. Master-only.
    try:
        if conf.get("role") in ("master", "standalone"):
            from krevon import guide_bootstrap
            guide_bootstrap.ensure_guide_station()
    except Exception as e:
        logging.getLogger("Krevon.api_boot").warning(
            "guide bootstrap failed (continuing without auto-created Guide): %s", e,
        )

    # PPV bootstrap — guarantee a PPV station at channel 3. Same
    # hardwired-reserved-channel pattern as Guide (ch 1) and Games
    # browse (ch 4). Master-only; idempotent.
    try:
        if conf.get("role") in ("master", "standalone"):
            from krevon import ppv_bootstrap
            ppv_bootstrap.ensure_ppv_station()
    except Exception as e:
        logging.getLogger("Krevon.api_boot").warning(
            "ppv bootstrap failed (continuing without auto-created PPV): %s", e,
        )

    # TV Shows bootstrap — guarantee a TV Shows station at channel 6.
    try:
        if conf.get("role") in ("master", "standalone"):
            from krevon import tvshows_bootstrap
            tvshows_bootstrap.ensure_tvshows_station()
    except Exception as e:
        logging.getLogger("Krevon.api_boot").warning(
            "tvshows bootstrap failed (continuing without auto-created TV Shows): %s", e,
        )

    # Weather bootstrap — guarantee a Weather station at channel 2.
    try:
        if conf.get("role") in ("master", "standalone"):
            from krevon import weather_bootstrap
            weather_bootstrap.ensure_weather_station()
    except Exception as e:
        logging.getLogger("Krevon.api_boot").warning(
            "weather bootstrap failed (continuing without auto-created Weather): %s", e,
        )

    # Krevon Music bootstrap — guarantee the music hub at channel 97.
    try:
        if conf.get("role") in ("master", "standalone"):
            from krevon import music_bootstrap
            music_bootstrap.ensure_music_station()
    except Exception as e:
        logging.getLogger("Krevon.api_boot").warning(
            "music bootstrap failed (continuing without auto-created Krevon Music): %s", e,
        )

    # The built-in channels' logos, for those that never had one.
    try:
        if conf.get("role") in ("master", "standalone"):
            from krevon import system_logos
            system_logos.give_missing()
    except Exception as e:
        logging.getLogger("Krevon.api_boot").info(
            "built-in channel logos skipped: %s", e,
        )

    # Settings Krevon no longer has (aspect, panscan, scrambling) out of
    # the station files, once.
    try:
        if conf.get("role") in ("master", "standalone"):
            from krevon import retired_settings
            retired_settings.strip()
    except Exception as e:
        logging.getLogger("Krevon.api_boot").info(
            "retired settings tidy skipped: %s", e,
        )

    # Coming Up cards are silent now: the ones rendered with music go,
    # once, and come back silent.
    try:
        if conf.get("role") in ("master", "standalone"):
            from krevon import coming_up_bumper
            coming_up_bumper.purge_cards_with_music_once()
    except Exception as e:
        logging.getLogger("Krevon.api_boot").info(
            "Coming Up cards tidy skipped: %s", e,
        )

    # Installed add-ons: make sure their stations exist.
    _run_addon_start_steps(conf)

    # Player-side auto-sync agent. Mirrors the Mac player's SyncTimer:
    # one immediate sync after a startup delay, then every
    # sync_auto_interval_seconds (default 3600). Only spins up on
    # role=player + master_url present + interval > 0. Lives in this
    # API process so it can reuse _do_sync_from_master directly and
    # share the per-process sync lock + rate-limit timestamp with
    # manual /system/sync-from-master callers. See krevon/sync_agent.py.
    # Pairing agent — keeps this TV paired with its master (asks to pair,
    # waits for approval, stores the token) and syncs the moment it is
    # approved. See krevon/master_pairing.py.
    def _sync_after_pairing():
        try:
            from krevon.server.api.system_health import (
                _do_sync_from_master, _sync_in_progress_lock)
            from krevon.sync_agent import _RequestShim
            from krevon import media_secret_refresh
            from krevon.station_manager import StationManager
            # Into the LIVE config the sync reads (2026-11-28: refreshing
            # only this function's copy left the first sync after pairing
            # without the library key, so its user-list step got a 401).
            live = StationManager().server_conf
            media_secret_refresh.refresh_into_server_conf(live)
            if live.get("cached_media_secret"):
                conf["cached_media_secret"] = live["cached_media_secret"]
            if _sync_in_progress_lock.acquire(blocking=False):
                try:
                    _do_sync_from_master(_RequestShim(fapi))
                finally:
                    _sync_in_progress_lock.release()
        except Exception as e:  # noqa: BLE001
            logging.getLogger("Krevon.api_boot").info(
                "sync after pairing did not run: %s", e)

    try:
        from krevon import master_pairing
        master_pairing.start_agent(conf, on_paired=_sync_after_pairing)
    except Exception as e:  # noqa: BLE001
        logging.getLogger("Krevon.api_boot").warning(
            "pairing agent startup failed: %s", e)

    try:
        if conf.get("role") == "player" and conf.get("master_url"):
            from krevon.sync_agent import SyncAgent
            interval = float(conf.get("sync_auto_interval_seconds", 3600.0))
            SyncAgent.start_singleton(fapi, interval_seconds=interval)
        else:
            logging.getLogger("Krevon.api_boot").debug(
                "SyncAgent not started (role=%s master_url=%s)",
                conf.get("role"), conf.get("master_url"),
            )
    except Exception as e:
        logging.getLogger("Krevon.api_boot").warning(
            "SyncAgent startup failed (continuing without auto-sync): %s", e,
        )

    # A Linux TV updates itself to its server's version at night
    # (krevon/player_update.py). Not on the master, Mac or Windows.
    try:
        from krevon.player_update import UpdateAgent
        UpdateAgent.start_singleton(conf)
    except Exception as e:  # noqa: BLE001
        logging.getLogger("Krevon.api_boot").info("update agent not started: %s", e)
    # The Windows player updates from its server through the updater the
    # installer set up (krevon/windows_update.py). To install, the player
    # is asked to close with the same command the remote's Stop sends.
    if sys.platform == "win32":
        try:
            from krevon.windows_update import UpdateAgent as WindowsUpdateAgent
            WindowsUpdateAgent.start_singleton(
                conf, lambda: fapi.state.player_command_queue.put({"command": "exit"}))
        except Exception as e:  # noqa: BLE001
            logging.getLogger("Krevon.api_boot").info("Windows update agent not started: %s", e)

    # A paired remote with no bridge listening is dead on arrival —
    # say so in the log once at boot (krevon/remote_bridge_check.py).
    try:
        if conf.get("role") == "player":
            from krevon import remote_bridge_check
            remote_bridge_check.check_later()
    except Exception:  # noqa: BLE001 — a nudge, never a boot failure
        pass

    # Master → player command poller. Sibling to SyncAgent — lives
    # in the API process so it can dispatch commands like
    # `sync_from_master` against the same in-process API surface
    # (_do_sync_from_master + per-process sync lock). Only spins up
    # on role=player + master_url present. See
    # krevon/master_command_poller.py for the architecture.
    try:
        if conf.get("role") == "player" and conf.get("master_url"):
            from krevon.master_command_poller import MasterCommandPoller
            _krevon_cmd_poller = MasterCommandPoller(
                master_url=conf["master_url"],
                app=fapi,
            )
            _krevon_cmd_poller.start()
            # Hold a reference on the app so a future graceful
            # shutdown can call .stop() if we add one.
            fapi.state.master_command_poller = _krevon_cmd_poller
    except Exception as e:
        logging.getLogger("Krevon.api_boot").warning(
            "MasterCommandPoller startup failed (continuing without "
            "remote-command support): %s", e,
        )

    # Serve until the process ends: the player's "shutdown" message, or
    # the player's own exit taking this child process with it.
    host, port = conf["server_host"], conf["server_port"]
    uvicorn.run(fapi, host=host, port=port)

