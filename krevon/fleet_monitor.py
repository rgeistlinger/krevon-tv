"""Background poller that builds + caches a snapshot of the fleet.

Runs on master/standalone. Every ``poll_interval_seconds`` it:

1. Collects the union of player IPs from
   ``player_registry.known_player_ips()`` (passive — anyone who's
   recently synced) and ``fleet_targets.load()`` (operator-curated
   list of "always show me these boxes").

2. For each unique IP, sweeps ports 7979-4250 in parallel via a
   ThreadPoolExecutor looking for a responding ``/system/sync-status``
   endpoint. The first port that returns 200 is the player's
   listening port.

3. For each found player, gathers ``/player/status`` and
   ``/system/health`` to compose a per-box snapshot.

4. Replaces the cached snapshot dict atomically.

The fleet API endpoint reads from this cache — avoids fanning out
to every player on each browser refresh, and keeps response time
predictable (master responds from local memory).

Cross-platform
--------------
Linux player (Python) and Mac player (Swift / Vapor) both expose
the same HTTP surfaces. The poller doesn't know or care which is
which — same JSON shapes either way. Future boxes that implement
the same contract are auto-discovered.

Why a thread pool, not asyncio
------------------------------
The agents in this codebase are all thread-based (BackupAutoAgent,
ScheduleExtenderAgent). Mixing in asyncio would mean either an
event loop in a thread (awkward to coordinate with the rest) or
converting all agents. ThreadPoolExecutor with 12 workers handles
20+ players in parallel under a second of wall-clock — plenty
fast for a 15-second poll interval.
"""

from __future__ import annotations

import datetime
import logging
import os
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional

import requests

from krevon import fleet_targets, player_registry

_log = logging.getLogger("Krevon.fleet_monitor")

# How long master gives a player to respond. Players on the LAN
# should answer in <100ms; 3s gives generous margin for a busy box
# (e.g. mid-rebuild) while still keeping a full poll cycle short.
DEFAULT_HTTP_TIMEOUT = 3.0

# Ports a player's API server might listen on. 7979 (every TV set up
# before 2026-11-30) is checked first, then 7978 (a TV set up since: the
# players' own default, so a server and a player can share a computer),
# so the typical
# fleet polls in one round-trip per box. Legacy / sibling ports
# (4242-4248) cover boxes still on pre-rebrand defaults or hand-
# picked alternates from earlier setups. Add new defaults here as
# we ship them.
#
# Was previously `tuple(range(7979, 4251))` — which produces an
# EMPTY tuple because Python range() returns no elements when
# start > stop without a negative step. fleet_monitor silently
# never found any player and every box was rendered as DOWN with
# "no Krevon player responded on ports 7979-4250" regardless of
# whether the player was actually up. Fixed 2026-05-01.
CANDIDATE_PORTS = (7979, 7978, 4242, 4243, 4246, 4248)

# A tracked player whose last successful poll was longer than this
# ago is rendered as "down" instead of showing stale-but-positive
# data. 3× the poll interval is plenty.
STALENESS_SECONDS = 60


class FleetMonitor:
    """Singleton background poller. Idempotent start/stop."""

    def __init__(self, poll_interval_seconds: int = 15):
        self._poll_interval = max(5, poll_interval_seconds)
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        # Snapshot dict, keyed by IP. Read by the API endpoint
        # without holding a lock — Python dict reads are atomic
        # under the GIL and we only ever REPLACE the dict (atomic
        # rebind) rather than mutate-in-place.
        self._snapshot: Dict[str, Dict[str, Any]] = {}
        self._last_poll_at: Optional[str] = None
        self._meta_lock = threading.Lock()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="krevon-fleet-monitor",
            daemon=True,
        )
        self._thread.start()
        _log.info("Fleet monitor started (poll_interval=%ds)", self._poll_interval)

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    # ------------------------------------------------------------------
    # Public read API
    # ------------------------------------------------------------------

    def snapshot(self) -> Dict[str, Any]:
        """Return the cached fleet snapshot in a shape suitable for the
        portal page. Replaces stale entries with "down" status."""
        now = time.monotonic()
        # Local rebind so we have a stable view even if the poll thread
        # rebinds self._snapshot mid-iteration.
        snap = self._snapshot
        out: List[Dict[str, Any]] = []
        for ip, entry in snap.items():
            entry = dict(entry)  # shallow copy so we can mutate health
            last_ok = entry.get("_last_success_monotonic")
            if last_ok is None or now - last_ok > STALENESS_SECONDS:
                entry["health"] = "down"
                entry["health_reason"] = entry.get("error") or "no recent successful poll"
            entry.pop("_last_success_monotonic", None)
            out.append(entry)
        # Sort: healthy first (visually quieter top of page), then by name/ip.
        health_rank = {"green": 0, "yellow": 1, "down": 2, "error": 3}
        out.sort(key=lambda e: (health_rank.get(e.get("health"), 9), e.get("name") or e["ip"]))
        with self._meta_lock:
            last_poll = self._last_poll_at
        return {
            "players": out,
            "last_poll_at": last_poll,
            "poll_interval_seconds": self._poll_interval,
        }

    def force_poll(self) -> None:
        """Trigger an immediate poll. Useful after the operator just
        added/removed a target via the API."""
        try:
            self._poll_once()
        except Exception as e:
            _log.exception("Forced poll failed: %s", e)

    # ------------------------------------------------------------------
    # Polling
    # ------------------------------------------------------------------

    def _run(self) -> None:
        # First poll immediately so the page has data the moment
        # the operator opens it.
        while not self._stop_event.is_set():
            try:
                self._poll_once()
            except Exception as e:
                _log.exception("Fleet poll failed: %s", e)
            if self._stop_event.wait(self._poll_interval):
                return

    def _poll_once(self) -> None:
        # Build the merged target set: passive + persistent.
        passive_ips = set(player_registry.known_player_ips())
        # Persistent target list now carries operator metadata (name,
        # platform, notes) — keep the whole entry so we can surface it
        # in the snapshot. Passive-only IPs (boxes that synced but
        # aren't curated) just inherit empty defaults.
        persistent = {t["ip"]: t for t in fleet_targets.load()}

        all_ips = passive_ips | set(persistent.keys())

        # Master's own DB mtime — used to compute drift per player so
        # the page can show "5 min behind master".
        master_db_mtime = self._master_db_mtime()

        # Carry forward existing entries (so we keep a player's last-known
        # state if this poll happens to fail to reach them). Entries for
        # IPs that have left the target set entirely will be dropped.
        previous = self._snapshot
        new_snapshot: Dict[str, Dict[str, Any]] = {}
        for ip in all_ips:
            prev = previous.get(ip, {})
            persistent_entry = persistent.get(ip) or {}
            new_snapshot[ip] = {
                "ip": ip,
                "name": persistent_entry.get("name") or prev.get("name") or "",
                "platform": persistent_entry.get("platform") or prev.get("platform") or "",
                "notes": persistent_entry.get("notes") or prev.get("notes") or "",
                "port": prev.get("port"),
                "role": prev.get("role"),
                "currently_playing": prev.get("currently_playing"),
                "last_synced": prev.get("last_synced"),
                "drift_seconds": None,
                "disk_percent_used": prev.get("disk_percent_used"),
                "uptime_seconds": prev.get("uptime_seconds"),
                "version": prev.get("version"),
                "health": "down",
                "health_reason": "polling…",
                "error": None,
                "_last_success_monotonic": prev.get("_last_success_monotonic"),
            }

        if not all_ips:
            # No targets to poll — record the empty snapshot and return.
            self._snapshot = new_snapshot
            with self._meta_lock:
                self._last_poll_at = datetime.datetime.now().isoformat(timespec="seconds")
            return

        # Parallel fan-out. 12 workers handles a reasonable household
        # fleet without thread-spawn overhead becoming noticeable.
        with ThreadPoolExecutor(max_workers=12, thread_name_prefix="krevon-fleet-poll") as ex:
            futures = {
                ex.submit(self._poll_one, ip, master_db_mtime): ip
                for ip in all_ips
            }
            for fut in as_completed(futures):
                ip = futures[fut]
                try:
                    result = fut.result()
                except Exception as e:
                    _log.warning("Poll thread for %s raised: %s", ip, e)
                    continue
                if result is not None:
                    # Preserve the operator-supplied name + metadata even
                    # if the player itself doesn't return them. Operator
                    # metadata always wins over anything the player
                    # reports — it's the source of truth.
                    if not result.get("name") and new_snapshot[ip].get("name"):
                        result["name"] = new_snapshot[ip]["name"]
                    result["platform"] = new_snapshot[ip].get("platform") or result.get("platform") or ""
                    result["notes"] = new_snapshot[ip].get("notes") or ""
                    new_snapshot[ip] = result

        self._snapshot = new_snapshot
        with self._meta_lock:
            self._last_poll_at = datetime.datetime.now().isoformat(timespec="seconds")

    def _poll_one(self, ip: str, master_db_mtime: Optional[float]) -> Optional[Dict[str, Any]]:
        """Find a player on ``ip`` and gather its status. Returns a
        snapshot dict on success, or a dict with health=down on
        failure. Never raises."""
        port, sync_status = self._find_player(ip)
        if port is None:
            return {
                "ip": ip,
                "name": "",
                "port": None,
                "role": None,
                "currently_playing": None,
                "last_synced": None,
                "drift_seconds": None,
                "disk_percent_used": None,
                "uptime_seconds": None,
                "version": None,
                "health": "down",
                "health_reason": "no Krevon player responded on ports 7979-4250",
                "error": None,
                "_last_success_monotonic": None,
            }

        base = f"http://{ip}:{port}"

        # Currently playing (player_status). Failure here is
        # non-fatal — a player that's between channels still
        # counts as "up", just shows nothing playing.
        playing = None
        try:
            r = requests.get(f"{base}/player/status", timeout=DEFAULT_HTTP_TIMEOUT)
            if r.ok:
                playing = r.json()
        except requests.RequestException as e:
            _log.debug("/player/status @%s: %s", ip, e)
        playing = _readable_playing(playing)

        # Health (disk, uptime). Same — non-fatal.
        disk_pct = None
        uptime_s = None
        version = None
        try:
            r = requests.get(f"{base}/system/health", timeout=DEFAULT_HTTP_TIMEOUT)
            if r.ok:
                h = r.json()
                disk = h.get("disk") or {}
                disk_pct = disk.get("percent_used")
                # uptime is reported as {"seconds": N, ...} on Linux,
                # may be a flat int on Mac. Handle both.
                up = h.get("uptime")
                if isinstance(up, dict):
                    uptime_s = up.get("seconds")
                elif isinstance(up, (int, float)):
                    uptime_s = up
                else:
                    uptime_s = h.get("uptime_seconds")
                version = h.get("version") or (h.get("server", {}) or {}).get("version")
        except requests.RequestException as e:
            _log.debug("/system/health @%s: %s", ip, e)

        # Drift relative to master DB.
        drift = None
        local_mtime = sync_status.get("local_db_mtime")
        if isinstance(local_mtime, (int, float)) and master_db_mtime is not None:
            drift = round(master_db_mtime - local_mtime)

        role = sync_status.get("role")

        # Compose currently-playing as a short string for the table.
        playing_str = self._format_playing(playing)

        # Health rollup.
        health, reason = self._rollup_health(role, drift, playing_str, disk_pct)

        return {
            "ip": ip,
            "name": "",   # caller fills from operator-supplied name if any
            "port": port,
            "role": role or "unknown",
            # What the box says it is (the Apple TV reports "tvos"); the
            # operator's tag on the Clients page still wins (poll()).
            "platform": (sync_status.get("platform")
                         if sync_status.get("platform") in fleet_targets.PLATFORMS else ""),
            "currently_playing": playing_str,
            "currently_playing_raw": playing,
            "last_synced": sync_status.get("local_db_iso"),
            "drift_seconds": drift,
            "disk_percent_used": disk_pct,
            "uptime_seconds": uptime_s,
            "version": version,
            "health": health,
            "health_reason": reason,
            "error": None,
            "_last_success_monotonic": time.monotonic(),
        }

    def _find_player(self, ip: str):
        """Sweep candidate ports for the Krevon box on ``ip``.

        Returns (port, sync_status_dict) on success, (None, {}) if
        no port responded with a recognizable Krevon sync-status.
        """
        for port in CANDIDATE_PORTS:
            url = f"http://{ip}:{port}/system/sync-status"
            try:
                r = requests.get(url, timeout=DEFAULT_HTTP_TIMEOUT)
            except requests.RequestException:
                continue
            if not r.ok:
                continue
            try:
                body = r.json()
            except ValueError:
                continue
            # Loose duck-typing — if the response has a "role" field
            # it's plausibly an Krevon box. (master, standalone, player
            # all return role here.)
            if isinstance(body, dict) and "role" in body:
                return port, body
        return None, {}

    @staticmethod
    def _format_playing(status: Optional[Dict[str, Any]]) -> Optional[str]:
        """Turn /player/status JSON into a short human label."""
        if not isinstance(status, dict):
            return None
        ch = status.get("channel_number")
        net = status.get("network_name")
        title = status.get("show_title") or status.get("title") or status.get("episode_title")
        if not status.get("show_title") and status.get("content_type") in (
                "commercial", "bump", "filler", "clip"):
            title = None       # a break's file is never what's on
        if status.get("status") == "stopped":
            return None
        parts = []
        if ch is not None:
            parts.append(f"Ch {ch}")
        if net:
            parts.append(net)
        if title and title not in parts:
            parts.append(f"— {title}")
        return " ".join(parts) if parts else None

    @staticmethod
    def _rollup_health(role, drift, playing_str, disk_pct):
        """Combine signals into a single color band + reason string.

        Master/standalone are healthy if they're responding; players
        get the additional drift + playing checks.
        """
        if role == "master":
            return "green", "responding"
        if drift is not None and drift > 7200:
            return "yellow", f"DB sync is {drift // 60} min behind master"
        if disk_pct is not None and disk_pct >= 95:
            return "yellow", f"disk {disk_pct:.0f}% full"
        if playing_str is None and role == "player":
            return "yellow", "no content currently playing"
        return "green", "ok"

    @staticmethod
    def _master_db_mtime() -> Optional[float]:
        """Best-effort mtime of master's live DB for drift comparison."""
        try:
            from krevon import backup_manager
            return _file_mtime(backup_manager.DEFAULT_DB_PATH)
        except Exception:
            return None


def _tvshow_entry(entry_uuid: str) -> Optional[Dict[str, Any]]:
    """The library row for an on-demand TV Shows episode (master DB)."""
    try:
        import sqlite3
        from krevon import db_util
        from krevon.library_io import LibraryIO
        with db_util.connect_db(LibraryIO().db_path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT show_title, season_number, episode_number,"
                "       episode_title, episode_still_path, title"
                "  FROM library_entries WHERE uuid = ? LIMIT 1",
                (entry_uuid,)).fetchone()
        return dict(row) if row else None
    except Exception as e:  # noqa: BLE001 — a missing row just stays raw
        _log.debug("tvshow entry %s: %s", entry_uuid, e)
        return None


def _readable_playing(status: Any) -> Any:
    """Make a player's /player/status presentable (2026-11-24:
    the portal's Now Playing card read "Law%20%26%20Order_%20Special%20V…").
    An on-demand TV Shows episode only carries its stream URL's file name
    and the library uuid: fill in show / SxxEyy / episode title / still
    from the library. Any other file-name title is URL-decoded and loses
    its extension."""
    if not isinstance(status, dict):
        return status
    out = dict(status)
    title = out.get("title")
    if isinstance(title, str) and title:
        name = urllib.parse.unquote(title)
        stem, ext = os.path.splitext(name)
        if ext.lower() in _MEDIA_EXTS:
            name = stem
        out["title"] = name
    if out.get("content_type") == "tvshow" and out.get("entry_uuid"):
        row = _tvshow_entry(str(out["entry_uuid"]))
        if row:
            show = row.get("show_title") or row.get("title")
            for k, v in (("show_title", show),
                         ("season_number", row.get("season_number")),
                         ("episode_number", row.get("episode_number")),
                         ("episode_title", row.get("episode_title")),
                         ("episode_still_path", row.get("episode_still_path"))):
                if v not in (None, "") and not out.get(k):
                    out[k] = v
            if show:
                out["title"] = show
    return out


_MEDIA_EXTS = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".webm", ".ts",
               ".mpg", ".mpeg", ".wmv", ".flv", ".mp3", ".m4a", ".flac"}


def _file_mtime(path: str) -> Optional[float]:
    import os
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


# Module-level singleton.
_singleton: Optional[FleetMonitor] = None


def start_singleton(poll_interval_seconds: int = 15) -> FleetMonitor:
    global _singleton
    if _singleton is None:
        _singleton = FleetMonitor(poll_interval_seconds=poll_interval_seconds)
        _singleton.start()
    return _singleton


def get_singleton() -> Optional[FleetMonitor]:
    return _singleton
