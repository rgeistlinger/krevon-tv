"""Housekeeping agent — heartbeat thread that fires due tasks.

Pattern mirrors `airtime_credit_agent` / `schedule_extender_agent`:
single-instance daemon thread, idempotent start/stop, ticks every
N seconds (default 60), survives exceptions in handler dispatch.

On each tick:
  1. `housekeeping_io.find_due_tasks(now)` — enabled rows whose
     `next_run_at` is in the past or NULL.
  2. For each due task: look up the registered handler.
     - If no handler registered: log + skip (don't update DB —
       the row stays "due" so a future deploy can pick it up).
     - If handler present: run synchronously, time it, capture
       status + log.
  3. `record_run()` writes outcome + recomputes `next_run_at` from
     the task's schedule.

Singleton via `start_singleton()` like sibling agents. The bootstrap
in `headless_server.py` calls this once per master boot.
"""

from __future__ import annotations

import datetime
import json
import logging
from krevon.agent_supervisor import supervised
import threading
import time
from typing import Any, Dict, Optional

from krevon import housekeeping_io, housekeeping_registry

_log = logging.getLogger("Krevon.housekeeping_agent")


class HousekeepingAgent:
    """Single-instance housekeeping task dispatcher."""

    DEFAULT_INTERVAL_SECONDS = 60

    def __init__(self, interval_seconds: Optional[int] = None):
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._interval_seconds = interval_seconds or self._resolve_interval()
        self._state_lock = threading.Lock()
        self._state: Dict[str, Any] = {
            "running": False,
            "last_tick_at": None,
            "last_fire_at": None,
            "lifetime_fire_count": 0,
            "last_error": None,
            "interval_seconds": self._interval_seconds,
        }

    @staticmethod
    def _resolve_interval() -> int:
        try:
            from krevon.station_manager import StationManager
            conf = StationManager().server_conf or {}
            return int(conf.get(
                "housekeeping_interval_seconds",
                HousekeepingAgent.DEFAULT_INTERVAL_SECONDS,
            ))
        except Exception:
            return HousekeepingAgent.DEFAULT_INTERVAL_SECONDS

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=supervised(self._run, "housekeeping_agent", self),
            name="krevon-housekeeping",
            daemon=True,
        )
        with self._state_lock:
            self._state["running"] = True
        self._thread.start()
        _log.info(
            "Housekeeping agent started (tick every %ds)",
            self._interval_seconds,
        )

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        with self._state_lock:
            self._state["running"] = False

    def status(self) -> Dict[str, Any]:
        with self._state_lock:
            return dict(self._state)

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._tick()
            except Exception as e:  # noqa: BLE001
                # Never let one bad tick kill the agent.
                _log.exception("Housekeeping tick failed: %s", e)
                with self._state_lock:
                    self._state["last_error"] = repr(e)
            if self._stop_event.wait(self._interval_seconds):
                return

    def _tick(self, *, now: Optional[datetime.datetime] = None) -> None:
        now = now or datetime.datetime.now()
        with self._state_lock:
            self._state["last_tick_at"] = now.isoformat(timespec="seconds")
            self._state["last_error"] = None

        due = housekeeping_io.find_due_tasks(now=now)
        if not due:
            return

        for task in due:
            self._fire(task, now=now)

    def _fire(self, task: dict, *, now: datetime.datetime) -> None:
        """Run one task, time it, record outcome."""
        name = task["task_name"]
        handler = housekeeping_registry.get_handler(name)
        if handler is None:
            # Unknown task — no handler registered. Don't update DB;
            # next deploy may register it. Log once per tick at debug
            # level to keep the noise down on tasks that legitimately
            # haven't been ported across a code change.
            _log.debug(
                "housekeeping: no handler for %s — skipping (row stays due)",
                name,
            )
            return

        t0 = time.monotonic()
        status: str
        log_payload: str
        try:
            result = handler() or {}
            status = "ok"
            try:
                log_payload = json.dumps(result, default=str)
            except Exception:
                log_payload = repr(result)
        except Exception as e:  # noqa: BLE001
            _log.exception("Housekeeping task %s failed: %s", name, e)
            status = "error"
            log_payload = repr(e)

        duration_ms = int((time.monotonic() - t0) * 1000)

        try:
            next_run_at = housekeeping_io.compute_next_run_at(
                task["schedule_kind"], task["schedule_value"],
                ran_at=now,
            )
        except Exception as e:  # noqa: BLE001
            _log.warning(
                "Could not compute next_run_at for %s "
                "(schedule_kind=%s value=%s): %s",
                name, task["schedule_kind"], task["schedule_value"], e,
            )
            next_run_at = None

        try:
            housekeeping_io.record_run(
                name,
                status=status,
                log=log_payload,
                duration_ms=duration_ms,
                ran_at=now,
                next_run_at=next_run_at,
            )
        except Exception as e:  # noqa: BLE001
            _log.exception("Housekeeping record_run failed for %s: %s", name, e)

        with self._state_lock:
            self._state["last_fire_at"] = now.isoformat(timespec="seconds")
            self._state["lifetime_fire_count"] += 1

        _log.info(
            "housekeeping: fired %s status=%s duration_ms=%d next=%s",
            name, status, duration_ms,
            next_run_at.isoformat(timespec="seconds") if next_run_at else "?",
        )


# ----------------------------------------------------------------------
# Module-level singleton
# ----------------------------------------------------------------------

_singleton: Optional[HousekeepingAgent] = None
_singleton_lock = threading.Lock()


def start_singleton() -> HousekeepingAgent:
    global _singleton
    with _singleton_lock:
        if _singleton is None:
            _singleton = HousekeepingAgent()
            _singleton.start()
        elif _singleton._thread is None or not _singleton._thread.is_alive():
            _singleton.start()
    return _singleton


def get_singleton() -> Optional[HousekeepingAgent]:
    return _singleton
