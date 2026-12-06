"""Who is this request really from?

One place for the network-level trust questions the API asks, so every
route answers them the same way (release review 2026-11-28):

  * Did the request come straight from a device, or through a tunnel /
    reverse proxy? A proxy on this machine (cloudflared, nginx, tailscale
    serve) connects from loopback, so "the peer is 127.0.0.1" alone says
    nothing about who is on the other end.
  * Is it the TV's own webview? That used to be "loopback + a browser
    name anyone can send"; it is now a per-boot token only this box's
    player process knows.
  * Is the page that sent it one of Krevon's own (CORS / cross-site
    request forgery), and is the address it was sent to one this
    install answers to (DNS rebinding)?
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import secrets
import threading
from typing import Optional, Set
from urllib.parse import urlparse

_log = logging.getLogger("Krevon.request_trust")

# ---------------------------------------------------------------------------
# Direct vs forwarded
# ---------------------------------------------------------------------------

# Headers a tunnel or reverse proxy adds. A request carrying any of them
# did not originate on this machine, whatever the socket peer says.
FORWARD_HEADERS = (
    "cf-connecting-ip", "cf-ray", "x-forwarded-for", "x-forwarded-host",
    "x-real-ip", "forwarded", "true-client-ip",
)

_CGNAT = ipaddress.ip_network("100.64.0.0/10")   # Tailscale addresses


def was_forwarded(request) -> bool:
    """True when a proxy / tunnel relayed this request."""
    try:
        h = request.headers
        return any((h.get(name) or "").strip() for name in FORWARD_HEADERS)
    except Exception:  # noqa: BLE001
        return True   # can't tell → don't extend local trust


def peer_host(request) -> str:
    try:
        return (request.client.host if request.client else "") or ""
    except Exception:  # noqa: BLE001
        return ""


def _as_ip(host: str):
    try:
        return ipaddress.ip_address((host or "").strip().strip("[]"))
    except ValueError:
        return None


def _is_private_ip(ip) -> bool:
    return bool(ip.is_private or ip.is_loopback or ip.is_link_local
                or (ip.version == 4 and ip in _CGNAT))


def is_loopback_request(request) -> bool:
    """The request was made ON this machine, not relayed to it."""
    ip = _as_ip(peer_host(request))
    return bool(ip and ip.is_loopback) and not was_forwarded(request)


def is_lan_request(request) -> bool:
    """A device on the home network (or this machine) connected directly."""
    ip = _as_ip(peer_host(request))
    return bool(ip and _is_private_ip(ip)) and not was_forwarded(request)


# ---------------------------------------------------------------------------
# The TV's own webview
# ---------------------------------------------------------------------------
# The on-TV pages (TV Shows, Studio …) run in the player's webview and call
# the player's local server with no login. The player process makes a random
# token at start, hands it to its API server through the environment, and
# puts it in the webview's User-Agent. A request is the local webview only
# if it is a direct loopback request carrying that token. A headless master
# has no webview and no token, so nothing there ever gets this trust.

WEBVIEW_TOKEN_ENV = "KREVON_WEBVIEW_TOKEN"
_WEBVIEW_UA_PREFIX = "Krevon-WebRender/1.0"


def new_webview_token() -> str:
    """Make this boot's token and publish it to child processes. Call once
    in the player process, BEFORE the API server process is spawned."""
    token = secrets.token_urlsafe(18)
    os.environ[WEBVIEW_TOKEN_ENV] = token
    return token


def webview_token() -> Optional[str]:
    return (os.environ.get(WEBVIEW_TOKEN_ENV) or "").strip() or None


def webview_user_agent() -> str:
    """The User-Agent the player's webview (and its own loopback calls)
    send. Keeps the 'Krevon-WebRender/1.0' prefix external pages sniff."""
    token = webview_token()
    return f"{_WEBVIEW_UA_PREFIX} kw={token}" if token else _WEBVIEW_UA_PREFIX


def is_local_webview(request) -> bool:
    token = webview_token()
    if not token or not is_loopback_request(request):
        return False
    try:
        ua = request.headers.get("user-agent", "") or ""
    except Exception:  # noqa: BLE001
        return False
    marker = f"kw={token}"
    # Constant-time on the token part; the UA has a fixed shape.
    tail = ua.rsplit(" ", 1)[-1] if " " in ua else ""
    return ua.startswith(_WEBVIEW_UA_PREFIX) and secrets.compare_digest(tail, marker)


# ---------------------------------------------------------------------------
# Trusted host names and page origins
# ---------------------------------------------------------------------------
# A browser will send requests here from any web page the user visits. Two
# defences: (1) only pages served from an address this install answers to
# may call the API or send it commands; (2) requests addressed to a name
# this install doesn't know are refused, which is what stops a hostile
# site re-pointing its own name at the server (DNS rebinding).
#
# Known without configuration: IP addresses, localhost, single-word names
# and the usual home-network suffixes. Anything else (a tunnel or proxy
# name like tv.example.com) is trusted once an admin has signed in at it or
# a paired TV has used it, or when listed in main_config "trusted_hosts".

# Not ".ts.net": that is also where Tailscale Funnel publishes public web
# sites, which anyone can get (release review 2026-12-04). A tailnet's own
# names are learned when an admin signs in at them; its 100.x addresses and
# MagicDNS short names are trusted as addresses and single-word names.
_LOCAL_SUFFIXES = (".local", ".lan", ".home", ".internal", ".home.arpa",
                   ".localdomain")
LEARNED_PATH = os.path.join("runtime", "trusted_hosts.json")

_lock = threading.Lock()
_learned: Optional[Set[str]] = None
_configured: Set[str] = set()
_configured_at: float = -1.0


def _norm_host(value: str) -> str:
    """'Example.com:7979' / '[::1]:7979' → bare lower-case host."""
    v = (value or "").strip().lower()
    if not v:
        return ""
    if v.startswith("["):                       # [v6]:port
        return v[1:v.find("]")] if "]" in v else v.strip("[]")
    if v.count(":") == 1:                       # host:port
        v = v.split(":", 1)[0]
    return v.rstrip(".")


def _load_learned() -> Set[str]:
    global _learned
    if _learned is None:
        try:
            with open(LEARNED_PATH, encoding="utf-8") as f:
                data = json.load(f)
            _learned = {_norm_host(h) for h in (data.get("hosts") or []) if h}
        except FileNotFoundError:
            _learned = set()
        except Exception as e:  # noqa: BLE001
            _log.info("trusted hosts file unreadable (%s) — starting empty", e)
            _learned = set()
    return _learned


def _configured_hosts() -> Set[str]:
    """main_config "trusted_hosts", re-read when the config changes."""
    global _configured, _configured_at
    try:
        from krevon.station_manager import StationManager
        conf = StationManager().server_conf or {}
        raw = conf.get("trusted_hosts") or []
        key = hash(tuple(raw)) if isinstance(raw, list) else 0.0
        if key != _configured_at:
            _configured = {_norm_host(str(h)) for h in raw if h} \
                if isinstance(raw, list) else set()
            _configured_at = key
    except Exception:  # noqa: BLE001
        pass
    return _configured


def host_is_local(hostname: str) -> bool:
    """Names that can only be this network: an IP address, localhost, a
    single-word name, or a home-network suffix."""
    h = _norm_host(hostname)
    if not h:
        return False
    if _as_ip(h) is not None or h == "localhost" or "." not in h:
        return True
    return h.endswith(_LOCAL_SUFFIXES)


def host_is_trusted(hostname: str) -> bool:
    h = _norm_host(hostname)
    if not h:
        return False
    if host_is_local(h):
        return True
    with _lock:
        return h in _configured_hosts() or h in _load_learned()


def learn_host(hostname: str) -> None:
    """Remember a name an authenticated caller used to reach us."""
    h = _norm_host(hostname)
    if not h or host_is_local(h):
        return
    with _lock:
        learned = _load_learned()
        if h in learned or h in _configured_hosts():
            return
        learned.add(h)
        try:
            os.makedirs(os.path.dirname(LEARNED_PATH) or ".", exist_ok=True)
            tmp = LEARNED_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                json.dump({"hosts": sorted(learned)}, f, indent=2)
            os.replace(tmp, LEARNED_PATH)
        except OSError as e:
            _log.info("could not save trusted host %s: %s", h, e)
    _log.info("trusted host learned: %s", h)


def request_host(request) -> str:
    try:
        return _norm_host(request.headers.get("host", ""))
    except Exception:  # noqa: BLE001
        return ""


def origin_is_allowed(origin: str, host_header: str = "") -> bool:
    """May a page served from `origin` call this API?

    Yes for the page's own server (same origin), for pages on this
    machine or the home network (the TVs' webviews run at localhost, a
    TV's own portal at its LAN address), and for trusted names. A LAN
    page must be at a PRIVATE address — a public IP is just a website."""
    o = (origin or "").strip()
    if not o or o == "null":
        return False
    try:
        parsed = urlparse(o)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    h = _norm_host(parsed.netloc.rsplit("@", 1)[-1])
    if not h:
        return False
    if host_header and h == _norm_host(host_header):
        return True
    ip = _as_ip(h)
    if ip is not None:
        return _is_private_ip(ip)
    return host_is_trusted(h)


# ---------------------------------------------------------------------------
# Report-only mode (for upgrading a household that is already running)
# ---------------------------------------------------------------------------
# main_config "request_guard_report_only": true makes the page-origin and
# host-name checks LOG what they would refuse instead of refusing it. Run
# an upgraded server that way for a day, read the log, add anything
# legitimate to trusted_hosts, then switch it off. New installs enforce.

_reported: dict = {}


def report_only() -> bool:
    try:
        from krevon.station_manager import StationManager
        return (StationManager().server_conf or {}).get(
            "request_guard_report_only") is True
    except Exception:  # noqa: BLE001
        return False


def report(kind: str, value: str, path: str = "") -> None:
    """Log one would-be refusal, at most once an hour per (kind, value)."""
    import time
    key = (kind, value)
    now = time.time()
    if now - _reported.get(key, 0) < 3600:
        return
    if len(_reported) > 500:
        _reported.clear()
    _reported[key] = now
    _log.info("request guard (report only): would refuse %s '%s'%s",
              kind, value, f" on {path}" if path else "")


def _reset_for_tests() -> None:
    global _learned, _configured, _configured_at
    with _lock:
        _learned = None
        _configured = set()
        _configured_at = -1.0
