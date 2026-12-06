"""Inbound player-presence tracker.

Every Krevon player (Mac, Linux) keeps hitting master endpoints —
status polls, now-showing pulls, media streams. They identify
themselves via a Krevon-prefixed `User-Agent` and (optionally) an
`X-Krevon-Player-Host` header.

Operators today have to manually add a player's IP to
`runtime/fleet_targets.json` so the outbound fleet monitor polls it.
That doesn't work for players behind NAT (e.g. a laptop on a
coffee-shop Wi-Fi tunneling back to home master via the public CF
endpoint) because master can't reach them
inbound.

This module flips the direction: master OBSERVES every inbound
request from a player and records (ip, hostname, last_seen, last_path,
ua). The Clients page surfaces these alongside the operator-curated
poll targets so any player that's actually talking to master shows
up, no manual config needed.

Tradeoff: master sees only what the player CALLS, not the player's
true health. A player whose Wi-Fi died ten minutes ago appears
"recently seen" until its last_seen ages past the retention window
(default 10 min). For full health, the outbound monitor (which
needs an IP master can reach) is still the canonical source — this
table is the "who's connecting?" view.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Dict, List, Optional


# Drop entries we haven't seen for this long. Most player polls run
# at 30s-or-faster cadence, so anything missing for 10 min is almost
# certainly disconnected (sleeping laptop, network outage, app
# killed, etc.). Bump if you want a longer "still recently seen"
# window for occasional polls.
RETENTION_SECONDS = 600

# Hard cap so a misbehaving caller can't blow up master's memory by
# rotating IPs. 50 entries is well past the size of any home fleet.
MAX_ENTRIES = 50


_LOCK = threading.Lock()
_SEEN: Dict[str, Dict[str, Any]] = {}


def _key(ip: Optional[str], hostname: Optional[str]) -> Optional[str]:
    """Stable identifier for a player. Prefer hostname (survives IP
    changes — a laptop bouncing between Wi-Fi and tethered cell is
    still 'the same laptop'). Fall back to IP when no hostname
    header is sent (older clients before X-Krevon-Player-Host wired
    up)."""
    if hostname:
        return f"host:{hostname}"
    if ip:
        return f"ip:{ip}"
    return None


def record(
    *,
    ip: Optional[str],
    user_agent: Optional[str],
    hostname: Optional[str],
    path: Optional[str],
) -> None:
    """Mark a player as currently active. Called from the FastAPI
    presence middleware on every inbound Krevon-player request.

    Cheap (one dict update + occasional prune) — safe to call on the
    hot path."""
    k = _key(ip, hostname)
    if not k:
        return
    now = time.time()
    with _LOCK:
        entry = _SEEN.get(k, {})
        entry["ip"] = ip
        entry["user_agent"] = user_agent
        entry["hostname"] = hostname
        entry["last_path"] = path
        entry["last_seen_ts"] = now
        if "first_seen_ts" not in entry:
            entry["first_seen_ts"] = now
        _SEEN[k] = entry
        _prune_locked(now)


def snapshot() -> List[Dict[str, Any]]:
    """Current list of recently-seen players. Each entry:
        {ip, hostname, user_agent, last_path, last_seen_ts,
         first_seen_ts}

    Caller is responsible for sorting / labeling. Ages are wall-clock
    seconds — clients computing 'X seconds ago' do it on their end so
    the snapshot stays cacheable."""
    with _LOCK:
        return [dict(v) for v in _SEEN.values()]


def _prune_locked(now: float) -> None:
    """Drop stale entries + enforce size cap. Caller already holds
    _LOCK."""
    cutoff = now - RETENTION_SECONDS
    stale = [k for k, v in _SEEN.items() if v.get("last_seen_ts", 0) < cutoff]
    for k in stale:
        _SEEN.pop(k, None)
    if len(_SEEN) > MAX_ENTRIES:
        # Keep the most-recently-seen MAX_ENTRIES.
        ordered = sorted(
            _SEEN.items(),
            key=lambda kv: kv[1].get("last_seen_ts", 0),
        )
        for k, _ in ordered[: len(_SEEN) - MAX_ENTRIES]:
            _SEEN.pop(k, None)
