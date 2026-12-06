"""In-memory registry of players that have recently synced from this master.

Why this exists
---------------
Master needs to know which players exist so it can ping them after a
restore (or any other "your local DB is now stale" event). Today
players are anonymous from master's perspective — they hit
``/system/db/dump`` and ``/system/confs/*`` to pull data, and that's
the entire conversation. There's no "register me as a player" call,
no central list, no heartbeat.

Adding a real player table to the DB would be the wrong leverage —
players are ephemeral (boxes power-cycle, IPs change, the master
container redeploys), and persisting them would mean dealing with
stale rows, garbage-collection cron, and the question of "what does
'forget this player' mean." All for a feature that just needs to
know *who's been calling lately*.

Instead: passive in-memory tracking. Every time a request hits a
sync-related endpoint we record (client_ip → last_seen). On master
restore (and other events that need it) we walk the dict, drop
anyone older than the staleness threshold, and ping the rest.

Why IP and not a player identifier
----------------------------------
Players don't currently send any identifier with their sync requests
— it'd be a player-side change to add one. IP is what's available
today. False positives (a non-Krevon caller scraping the endpoint) are
benign: the post-restore ping will 404 against a non-Krevon box and
get logged + ignored.

To get friendlier identification (bonjour_name, role) we issue a
follow-up GET to ``http://<ip>:<port>/system/sync-status`` at ping
time. That endpoint exists on every Krevon box and returns role +
master_url so master can confirm "yes this IP is one of my players"
before bothering to issue the sync ping.

Process scope
-------------
Module-level dict. Single-process per master container. Restart of
the container clears the registry — players will repopulate on
their next hourly cron sync. Acceptable: restore right after a
master restart will simply not auto-ping anyone, and the UI will
say so. The 1-hour cron resync is the worst-case fallback.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Dict, List

_log = logging.getLogger("Krevon.player_registry")

# Map: client_ip -> last_seen (monotonic seconds since process start).
# We use monotonic so wall-clock drift / NTP jumps don't make a
# recently-seen player look stale.
_seen: Dict[str, float] = {}
_lock = threading.Lock()

# How long after a player's last sync request we still consider them
# "known". An hour fits the default sync cron cadence; if a player
# hasn't checked in for over an hour, either it's powered off or the
# sync cron is broken — either way, attempting to ping it from a
# restore is pointless and would just add latency to the restore call.
DEFAULT_STALENESS_SECONDS = 3600


def record_seen(client_ip: str) -> None:
    """Mark ``client_ip`` as having just hit a sync endpoint.

    Call from the request handler of any endpoint a sync would touch.
    Idempotent and very cheap (single dict write under a lock); safe
    to call from hot paths.

    Skips Docker bridge IPs (172.16-31.x.x) and localhost. When master
    runs in Docker with the default bridge network, all inbound
    connections appear from the bridge gateway IP (typically
    172.18.0.1) rather than the real client. Recording those would
    pollute the registry with a single useless "player" that's
    actually the Docker gateway. Operators on Docker deployments
    should use the persistent fleet_targets list instead — passive
    tracking only works when master can see real client IPs (i.e.
    standalone, non-Docker, or Docker with --network host).
    """
    if not client_ip:
        return
    if _is_docker_or_loopback(client_ip):
        return
    with _lock:
        _seen[client_ip] = time.monotonic()


def _is_docker_or_loopback(ip: str) -> bool:
    """True for IPs we know aren't real players.

    Specifically:
    - 127.0.0.0/8       loopback
    - 172.16.0.0/12     Docker bridge default range
    - "unknown"         placeholder used elsewhere when the request
                        has no .client attached
    """
    if ip == "unknown":
        return True
    if ip.startswith("127."):
        return True
    if ip.startswith("172."):
        # 172.16.0.0/12 → second octet 16-31 inclusive
        try:
            second = int(ip.split(".", 2)[1])
            if 16 <= second <= 31:
                return True
        except (ValueError, IndexError):
            pass
    return False


def known_player_ips(staleness_seconds: int = DEFAULT_STALENESS_SECONDS) -> List[str]:
    """Snapshot of player IPs seen within the staleness window.

    Returns a fresh list (safe to iterate without the lock). Older
    entries are pruned from the registry as a side effect — that
    keeps the dict bounded over long uptimes without needing a
    separate sweeper thread.
    """
    cutoff = time.monotonic() - staleness_seconds
    fresh: List[str] = []
    with _lock:
        # Snapshot keys first because we mutate the dict during iter.
        for ip in list(_seen.keys()):
            if _seen[ip] >= cutoff:
                fresh.append(ip)
            else:
                del _seen[ip]
    return fresh


def snapshot() -> Dict[str, float]:
    """Whole registry as ``{ip: monotonic_last_seen}`` for diagnostics.

    Returns a copy so the caller can iterate freely. Includes stale
    entries (they're pruned only by ``known_player_ips``); that lets
    a /system/health endpoint show "last seen 4 hours ago" instead of
    silently hiding the player entirely.
    """
    with _lock:
        return dict(_seen)


def reset() -> None:
    """Drop all entries. Intended for tests; not used in production."""
    with _lock:
        _seen.clear()
