"""Operator → player command queue.

Inverse of the legacy push pattern. The original `POST /system/clients
/sync/{ip}` model worked by master making an outbound HTTP call to the
player's `:7979/system/sync-from-master`. That depends on master being
able to reach the player inbound — which breaks the moment a player
sits behind NAT (laptop at the office, road-warrior install, anyone
who pulled the home master's HTTPS URL into their main_config.json
and walked out the door).

This module flips the direction:

  1. Operator clicks "Sync Now" on a Connected Client card. Master
     enqueues a command record keyed by the client's hostname:
       { id, target_host, command, params, status: pending, queued_at }
  2. Player polls master periodically:
       GET /player/cmd/poll?host=<my_hostname>
     returning any pending commands targeted at that host. Master
     marks them `claimed` so a second poll doesn't duplicate.
  3. Player executes the command locally — for `sync_from_master`,
     this is the same code path the old curl-from-master flow
     triggered, but invoked locally.
  4. Player POSTs the result:
       POST /player/cmd/<id>/result  body={result, error}
     Master records the outcome and marks the command `done`/`error`.
  5. UI polls /system/clients (which includes the recent command
     history per host) so the operator sees ✓ / ✗ feedback.

Same shape as GitHub Actions runners, JetBrains Toolbox agents, any
modern "agent" architecture. Works from anywhere the operator can
reach master, regardless of where the player physically lives —
which is the entire point of running master behind a public HTTPS
tunnel in the first place.

Storage: in-memory, hostname-keyed. Pending commands expire after
COMMAND_PENDING_TTL_S; done/error commands ride out the longer
HISTORY_TTL_S so the UI can show "Last sync: ✓ 2 min ago" without
poking a separate endpoint. Per-process — a master restart wipes
queued commands (acceptable: pending commands are operator-triggered
and obviously re-issuable).

Future extensibility: every new operator verb is a new `command`
value here + a matching handler in the player. Sync today; restart,
tune, log-tail, refresh-metadata as follow-ups.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple


# A pending command that the player hasn't picked up after this many
# seconds is considered abandoned — operator probably realized they
# clicked the wrong row, or the player is offline. Drops out of the
# queue so we don't hand it to the player on a much-later reconnect.
COMMAND_PENDING_TTL_S = 300  # 5 min

# After completion, keep the result in memory long enough that the
# UI's polling loop can pick it up at least once and display ✓/✗.
HISTORY_TTL_S = 600  # 10 min

# Cap so a misbehaving operator (or a bug) can't blow up master's
# memory by enqueuing thousands of commands.
MAX_QUEUE_SIZE = 200


_log = logging.getLogger("Krevon.player_command_queue")

_LOCK = threading.Lock()
_QUEUE: Dict[str, Dict[str, Any]] = {}  # keyed by command id

# Players seen polling, host -> last poll time: who to tell when the
# schedule changes under them (request_fleet_sync).
_SEEN: Dict[str, float] = {}
SEEN_TTL_S = 600
# host -> (paired device id, last poll): the paired TV that polls for a
# host owns that host's commands. Another device (or an unpaired caller)
# asking for the same host gets nothing while the owner is still paired
# and polling — a caller can't claim another TV's commands by naming its
# hostname.
_HOST_DEVICE: Dict[str, Tuple[str, float]] = {}
#: A regen of several stations is one burst of generate_range calls —
#: wait this long after the LAST one, then sync every player once.
FLEET_SYNC_DEBOUNCE_S = 20.0
_fleet_timer: Optional[threading.Timer] = None
#: Generations running right now. One station's pass can take minutes —
#: longer than the debounce — so "20 s after the last one ENDED" fired a
#: full sync per player after EVERY station of a multi-station regen,
#: each one copying a schedule the next station was about to change
#: (review 2026-10-03). The timer waits while any are still running.
_generating = 0


def generation_started() -> None:
    global _generating
    with _LOCK:
        _generating += 1


def generation_finished() -> None:
    global _generating
    with _LOCK:
        _generating = max(0, _generating - 1)


def enqueue(
    *,
    target_host: str,
    command: str,
    params: Optional[Dict[str, Any]] = None,
    actor: Optional[str] = None,
) -> Dict[str, Any]:
    """Operator action — queue a command for a specific player.

    `target_host` is matched against the `host` query param the
    player sends on its poll. Hostname-keyed (not IP-keyed) so the
    target survives the player roaming networks.

    `command` is a short verb (e.g. "sync_from_master"). The player
    decides how to execute; this module doesn't know or care about
    the semantics beyond enqueue / claim / result.

    `actor` is a free-form label for audit ("admin via portal",
    "iOS remote", etc.) — surfaced in the command record for the
    UI to render "Sync queued by <actor>".

    Returns the full command record.
    """
    if not target_host or not command:
        raise ValueError("target_host and command are required")
    now = time.time()
    record: Dict[str, Any] = {
        "id": uuid.uuid4().hex,
        "target_host": target_host,
        "command": command,
        "params": dict(params or {}),
        "actor": actor or "operator",
        "status": "pending",
        "queued_at_ts": now,
        "claimed_at_ts": None,
        "finished_at_ts": None,
        "result": None,
        "error": None,
    }
    with _LOCK:
        _prune_locked(now)
        _QUEUE[record["id"]] = record
    return dict(record)


def _device_still_paired(device_id: str) -> bool:
    """True while `device_id` is a paired TV (a revoked or re-paired TV's
    old id gives up its hosts at once). Unknown → True (keep the owner)."""
    try:
        from krevon import player_pairing
        return any(p.get("id") == device_id
                   for p in player_pairing.list_players())
    except Exception:  # noqa: BLE001
        return True


def _host_owner(host: str, now: float) -> Optional[str]:
    """The paired device that owns `host`'s commands now, or None.
    Caller holds _LOCK."""
    owner = _HOST_DEVICE.get(host)
    if owner is None:
        return None
    if now - owner[1] > SEEN_TTL_S:
        _HOST_DEVICE.pop(host, None)
        return None
    return owner[0]


def poll(host: str, device_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Player action — fetch and atomically claim any pending
    commands for the given host. Returns claimed commands; the
    player executes them and reports back via `complete()`.

    `device_id` is the paired TV making the call (None for an unpaired
    caller, allowed only while pairing isn't enforced). The first paired
    TV to poll for a host owns it; while it stays paired and keeps
    polling, nobody else can claim that host's commands. Each claimed
    command remembers who claimed it, and only that caller can report
    its result.

    Idempotent against the wire: a player that polls twice in
    quick succession sees the first batch claimed by itself; the
    second poll returns an empty list rather than re-issuing.
    """
    if not host:
        return []
    now = time.time()
    with _LOCK:
        owner = _host_owner(host, now)
    if owner is not None and owner != device_id:
        if device_id is None or _device_still_paired(owner):
            return []
    out: List[Dict[str, Any]] = []
    with _LOCK:
        _prune_locked(now)
        if device_id:
            _HOST_DEVICE[host] = (device_id, now)
        _SEEN[host] = now
        for rec in _QUEUE.values():
            if rec.get("target_host") == host and rec.get("status") == "pending":
                rec["status"] = "claimed"
                rec["claimed_at_ts"] = now
                rec["claimed_by"] = device_id
                out.append(dict(rec))
    return out


def sync_fleet_now(actor: str = "schedule change") -> List[str]:
    """Queue `sync_from_master` for every player seen polling lately
    that doesn't already have one waiting. Returns the hosts queued.

    The master's shared database snapshot is expired first, so the TVs
    copy the schedule as it is now (db_delta.SnapshotCache.expire)."""
    try:
        from krevon import db_delta
        db_delta.snapshots.expire()
    except Exception as e:  # noqa: BLE001
        _log.info("snapshot expiry skipped: %s", e)
    now = time.time()
    with _LOCK:
        for h in [h for h, t in _SEEN.items() if now - t > SEEN_TTL_S]:
            del _SEEN[h]
        waiting = {r["target_host"] for r in _QUEUE.values()
                   if r.get("command") == "sync_from_master"
                   and r.get("status") == "pending"}
        hosts = [h for h in _SEEN if h not in waiting]
    for h in hosts:
        enqueue(target_host=h, command="sync_from_master", actor=actor)
    return hosts


def request_fleet_sync(actor: str = "schedule change",
                       delay: Optional[float] = None) -> None:
    """The schedule changed for what's airing soon: have every player
    pull it now rather than at its hourly sync — a player kept playing
    (and had queued ahead) the plan the regen just replaced
    (backlog/regen_while_airing_race.md). Debounced: one sync after the
    last call of a burst."""
    global _fleet_timer
    wait = FLEET_SYNC_DEBOUNCE_S if delay is None else delay

    def _fire():
        with _LOCK:
            busy = _generating > 0
        if busy:
            request_fleet_sync(actor, delay)     # look again after the wait
            return
        try:
            hosts = sync_fleet_now(actor)
            if hosts:
                _log.info("fleet sync after a schedule change: %s",
                          ", ".join(sorted(hosts)))
        except Exception as e:  # noqa: BLE001
            _log.info("fleet sync skipped: %s", e)

    with _LOCK:
        if _fleet_timer is not None:
            _fleet_timer.cancel()
        _fleet_timer = threading.Timer(wait, _fire)
        _fleet_timer.daemon = True
        _fleet_timer.start()


def complete(
    cmd_id: str,
    *,
    result: Optional[Dict[str, Any]] = None,
    error: Optional[str] = None,
    device_id: Optional[str] = None,
    host: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Player action — report execution outcome. Updates the
    record's status to `done` (no error) or `error`. Returns the
    updated record or None if the id is unknown / already pruned, the
    command isn't waiting on a result, or the caller isn't the one that
    claimed it: the paired device that claimed it (`device_id`), or —
    for a command an unpaired TV claimed — a caller naming the same host.
    """
    if not cmd_id:
        return None
    now = time.time()
    with _LOCK:
        rec = _QUEUE.get(cmd_id)
        if rec is None or rec.get("status") != "claimed":
            return None
        claimed_by = rec.get("claimed_by")
        if claimed_by:
            if device_id != claimed_by:
                return None
        elif host != rec.get("target_host"):
            return None
        rec["status"] = "error" if error else "done"
        rec["finished_at_ts"] = now
        rec["result"] = result
        rec["error"] = error
        return dict(rec)


def history_for_host(host: str, limit: int = 5) -> List[Dict[str, Any]]:
    """UI surface — recent commands for a specific host. Most-recent
    first. Includes pending / claimed / done / error so the UI can
    render a small per-card status timeline."""
    if not host:
        return []
    now = time.time()
    with _LOCK:
        _prune_locked(now)
        items = [
            dict(r) for r in _QUEUE.values()
            if r.get("target_host") == host
        ]
    items.sort(key=lambda r: r.get("queued_at_ts", 0), reverse=True)
    return items[:limit]


def get(cmd_id: str) -> Optional[Dict[str, Any]]:
    """Single command lookup — for the operator UI polling on a
    specific in-flight command by id."""
    with _LOCK:
        rec = _QUEUE.get(cmd_id)
        return dict(rec) if rec else None


def _prune_locked(now: float) -> None:
    """Drop stale entries. Caller holds _LOCK."""
    pending_cutoff = now - COMMAND_PENDING_TTL_S
    history_cutoff = now - HISTORY_TTL_S
    stale_ids: List[str] = []
    for cid, rec in _QUEUE.items():
        status = rec.get("status")
        if status == "pending":
            if rec.get("queued_at_ts", 0) < pending_cutoff:
                stale_ids.append(cid)
        elif status in ("done", "error"):
            if rec.get("finished_at_ts", 0) < history_cutoff:
                stale_ids.append(cid)
        elif status == "claimed":
            # Claimed but never completed — give the player twice
            # the pending TTL to report back, then drop. Covers
            # players that died mid-execution.
            if rec.get("claimed_at_ts", 0) < pending_cutoff - COMMAND_PENDING_TTL_S:
                stale_ids.append(cid)
    for cid in stale_ids:
        _QUEUE.pop(cid, None)
    if len(_QUEUE) > MAX_QUEUE_SIZE:
        # Keep newest MAX_QUEUE_SIZE.
        ordered = sorted(
            _QUEUE.items(),
            key=lambda kv: kv[1].get("queued_at_ts", 0),
        )
        for cid, _ in ordered[: len(_QUEUE) - MAX_QUEUE_SIZE]:
            _QUEUE.pop(cid, None)
