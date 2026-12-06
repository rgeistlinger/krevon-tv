"""Daemon-thread agent that auto-extends station schedules on master.

The problem
-----------
Standard stations have a finite schedule baked into ``liquid_blocks``.
When playback reaches the end of the last block, the station goes
silent until a human regenerates. The 2026-04-20 incident: user
generated "a week" Sunday but a date-handling bug only produced 1
day of blocks; 13 hours later both bedroom + Mac mini went black.

An earlier schedule agent was meant to do this auto-extension, but
only an old player's main loop ever ticked it, so it never ran on the
headless master (it was removed 2026-11-28). This agent does the job.

Design
------
- Daemon thread, sleep-loop modeled on ``BackupAutoAgent``.
- Reads config from ``runtime/auto_extend_config.json`` on every
  tick so portal-side toggle/threshold changes take effect within
  one tick.
- For each standard station, asks ``LiquidManager.get_extents`` for
  the schedule's end time. If end < now + threshold, extends by
  the configured amount via ``LiquidSchedule.add_amount``.
- Calls ``LiquidManager.reload_schedules`` after extensions so the
  in-memory schedule cache reflects the new blocks.
- Records last-tick state so the portal status page can show what
  the agent did most recently and what it would do next.

Safety
------
- Skipped entirely when ``enabled=false``. Agent still ticks (so a
  later enable=true takes effect within one tick) but takes no
  action.
- Skipped on stations without ``_has_schedule=True`` (web channels,
  Guide — these don't carry a finite schedule).
- Per-station extension is wrapped in try/except so one bad station
  doesn't poison the rest.
- Extension calls ``backup_manager.create_backup`` first so any
  user surprise has a one-click rollback. Same pattern as
  build.py:_auto_snapshot.
"""

from __future__ import annotations

import datetime
import logging
from krevon.agent_supervisor import supervised
import threading
import time
from typing import Any, Dict, List, Optional

from krevon import auto_extend_config, backup_manager

_log = logging.getLogger("Krevon.schedule_extender")


def _schedule_end_in_db(station_name: str) -> Optional[datetime.datetime]:
    """Where the station's schedule ends right now, read from the
    database (None when it has no blocks or the read fails)."""
    try:
        from krevon.db_util import connect_db
        from krevon.liquid_io import LiquidIO
        with connect_db(LiquidIO().db_path) as conn:
            row = conn.execute(
                "SELECT MAX(end_time) FROM liquid_blocks WHERE station = ?",
                (station_name,)).fetchone()
        if not row or not row[0]:
            return None
        v = row[0]
        return v if isinstance(v, datetime.datetime) \
            else datetime.datetime.fromisoformat(str(v))
    except Exception:  # noqa: BLE001
        return None


class ScheduleExtenderAgent:
    """Single-instance auto-extender. Idempotent start/stop."""

    def __init__(self):
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        # Stations whose last extension attempt failed.
        self._failed_last: set = set()
        # State for /status endpoint. All access under _state_lock.
        self._state_lock = threading.Lock()
        self._state: Dict[str, Any] = {
            "running": False,
            "last_tick_at": None,
            "last_action_at": None,
            "last_actions": [],   # list of {station, extended_to, status}
            "next_check_at": None,
            "current_config": None,
        }

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=supervised(self._run, "schedule_extender_agent", self),
            name="krevon-schedule-extender",
            daemon=True,
        )
        with self._state_lock:
            self._state["running"] = True
        self._thread.start()
        _log.info("Schedule extender agent started")

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        with self._state_lock:
            self._state["running"] = False

    def status(self) -> Dict[str, Any]:
        """Snapshot of current state for the portal status endpoint."""
        with self._state_lock:
            return dict(self._state)

    # ------------------------------------------------------------------
    # Tick loop
    # ------------------------------------------------------------------

    def _run(self) -> None:
        # First tick fires immediately — this gives the portal a
        # populated state object to display before the user even
        # opens the page.
        while not self._stop_event.is_set():
            cfg = auto_extend_config.load()
            interval_seconds = max(5, int(cfg["check_interval_minutes"])) * 60
            try:
                self._tick(cfg)
            except Exception as e:
                # Never let one bad tick kill the agent.
                _log.exception("Schedule extender tick failed: %s", e)

            # Pre-compute next-check-at so the status endpoint can show
            # it. Use wall-clock here (informational), even though the
            # actual timing is monotonic via stop_event.wait.
            with self._state_lock:
                self._state["next_check_at"] = (
                    datetime.datetime.now() + datetime.timedelta(seconds=interval_seconds)
                ).isoformat(timespec="seconds")

            if self._stop_event.wait(interval_seconds):
                return

    def _tick(self, cfg: Dict[str, Any]) -> None:
        now = datetime.datetime.now()
        with self._state_lock:
            self._state["last_tick_at"] = now.isoformat(timespec="seconds")
            self._state["current_config"] = dict(cfg)

        if not cfg["enabled"]:
            # Disabled — don't even enumerate stations. The next config
            # change picks up on the following tick.
            return

        # Imports inline to avoid module-load circulars (LiquidManager
        # transitively imports a lot of master-side code).
        from krevon.liquid_manager import LiquidManager
        from krevon import scheduler as _scheduler
        from krevon.station_manager import StationManager

        try:
            stations = StationManager().stations
        except Exception as e:
            _log.warning("Could not enumerate stations: %s", e)
            return

        threshold = now + datetime.timedelta(days=int(cfg["trigger_within_days"]))
        extend_by = cfg["extend_by"]
        liquid = LiquidManager()
        actions: List[Dict[str, Any]] = []

        for station in stations:
            if not station.get("_has_schedule"):
                continue
            name = station["network_name"]
            try:
                start_end = liquid.get_extents(name)
                # get_extents returns (start, end) — end may be None
                # if the station has no scheduled blocks yet.
                end = start_end[1] if start_end else None
            except Exception as e:
                _log.warning("get_extents(%s) failed: %s", name, e)
                continue

            if end is not None and end >= threshold:
                # Plenty of runway. Skip silently.
                continue

            # Snapshot before we touch the DB — same pattern as the
            # explicit /build/schedule endpoints. Safety net for the
            # rare case auto-extension produces unwanted output.
            # Not on a retry of an attempt that just failed: nothing was
            # written, and a backup per tick pushed every other
            # station's snapshot out of the five kept (review 2026-10-03).
            try:
                if name not in self._failed_last:
                    backup_manager.create_backup(
                        label=f"preAutoExtend_{name}",
                        is_auto=True,
                    )
            except FileNotFoundError:
                pass  # fresh install, no DB yet — nothing to back up
            except Exception as e:
                _log.warning("Pre-autoextend backup for %s failed (continuing): %s", name, e)

            # Extend.
            try:
                result = _scheduler.add_amount(station, extend_by)
                # The new end comes from the DATABASE. The manager's
                # get_extents() is an in-memory copy that is only
                # reloaded after this loop, so it still shows the old
                # end — comparing against it reported "nothing was
                # added" for an extension that had just worked (MTV,
                # 2026-10-04) and logged every success as "end -> the
                # same end".
                new_end = _schedule_end_in_db(name)
                # The generator can REFUSE without raising (a tag with no
                # length set, a broken continuation chain): that was
                # recorded as "ok … extended to <the same end>" every
                # tick while the station ran off the end of its schedule.
                if isinstance(result, dict) and result.get("ok") is False:
                    raise RuntimeError(
                        result.get("rationale") or "the generator refused")
                if end is not None and new_end is not None and new_end <= end:
                    raise RuntimeError("nothing was added to the schedule")
                self._failed_last.discard(name)
                action = {
                    "station": name,
                    "previous_end": end.isoformat(timespec="seconds") if end else None,
                    "extended_to": new_end.isoformat(timespec="seconds") if new_end else None,
                    "extend_by": extend_by,
                    "status": "ok",
                    "at": datetime.datetime.now().isoformat(timespec="seconds"),
                }
                _log.info(
                    "Auto-extended %s by %s: %s -> %s",
                    name, extend_by,
                    action["previous_end"], action["extended_to"],
                )
            except Exception as e:
                if name in self._failed_last:
                    # Same failure as last tick: say it once loudly, then
                    # quietly until it changes.
                    _log.info("Auto-extension for %s still failing: %s",
                              name, e)
                else:
                    _log.exception("Auto-extension for %s failed: %s", name, e)
                self._failed_last.add(name)
                action = {
                    "station": name,
                    "previous_end": end.isoformat(timespec="seconds") if end else None,
                    "extended_to": None,
                    "extend_by": extend_by,
                    "status": "error",
                    "error": str(e),
                    "at": datetime.datetime.now().isoformat(timespec="seconds"),
                }
            actions.append(action)

        if actions:
            try:
                liquid.reload_schedules()
            except Exception as e:
                _log.warning("reload_schedules after auto-extend failed: %s", e)

            with self._state_lock:
                self._state["last_action_at"] = datetime.datetime.now().isoformat(timespec="seconds")
                # Keep the most recent ~50 actions for the portal log.
                self._state["last_actions"] = (actions + self._state["last_actions"])[:50]


# Module-level singleton so the API endpoints can read agent status
# without threading a reference through every layer. Set at start()
# from headless_server.py / krevon_player.py.
_singleton: Optional[ScheduleExtenderAgent] = None


def start_singleton() -> ScheduleExtenderAgent:
    """Idempotent: returns the running singleton, starting it if needed."""
    global _singleton
    if _singleton is None:
        _singleton = ScheduleExtenderAgent()
        _singleton.start()
    elif _singleton._thread is None or not _singleton._thread.is_alive():
        _singleton.start()
    return _singleton


def get_singleton() -> Optional[ScheduleExtenderAgent]:
    """Returns the running singleton or None if start_singleton was
    never called. The status API uses this to surface 'not running'
    to the portal cleanly."""
    return _singleton
