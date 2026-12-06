"""Player-side auto-sync agent.

Background daemon thread that periodically pulls fresh data from the
master via the same sync sequence as POST /system/sync-from-master.
This is the Linux/standalone equivalent of the Mac player's SyncTimer
(see krevon-player/KrevonPlayer/SyncTimer.swift) — it gives every
player box "set and forget" sync without relying on cron.

Lifecycle: started from server.run_with_shutdown_queue() AFTER
fapi.state.player_command_queue is wired up. Only starts on boxes
where role == "player" AND master_url is configured. Idempotent.

Cadence:
  - First sync fires `startup_delay` seconds after launch (default 30s)
    so the API has time to bind and StationManager is fully populated.
  - Subsequent syncs every `sync_auto_interval_seconds` (default 3600s,
    same as bedroom's cron + Mac's SyncTimer). Set to 0 in
    main_config.json to disable auto-sync entirely (e.g. if the user
    prefers to keep their existing cron entry).

Concurrency: respects the same `_sync_in_progress_lock` and
`_last_sync_completed_at` rate-limit timestamp the HTTP endpoint
uses, so manual syncs from the web portal and auto-syncs cooperate
correctly. If a manual sync is in flight when the agent ticks, the
agent skips this round (the manual one already pulled fresh data).

Failure handling: each tick logs success/failure but never raises out
of the thread. A failed sync just means we keep using the last-known
data until the next tick.
"""

from __future__ import annotations

import logging
from krevon.agent_supervisor import supervised
import threading
import time
from typing import Optional


_log = logging.getLogger("Krevon.sync_agent")


class _RequestShim:
    """Minimal duck-type for the FastAPI Request _do_sync_from_master expects.

    The endpoint reads `request.app.state.player_command_queue` to push
    a reload_data signal to the player loop after a successful swap.
    Building a shim here avoids needing to refactor the existing
    function signature — same code path as the HTTP endpoint, just
    fed an in-process pseudo-request.
    """

    def __init__(self, app):
        self.app = app


class SyncAgent:
    """Daemon thread that auto-syncs player → master on a schedule."""

    _instance: Optional["SyncAgent"] = None
    _instance_lock = threading.Lock()

    def __init__(self, app, interval_seconds: float, startup_delay_seconds: float):
        self._app = app
        self._interval = max(60.0, float(interval_seconds))
        self._startup_delay = max(0.0, float(startup_delay_seconds))
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @classmethod
    def start_singleton(cls, app, interval_seconds: float, startup_delay_seconds: float = 30.0):
        """Start the singleton sync agent. No-op if one is already running.

        Returns the running instance, or None if startup was skipped
        (interval <= 0 disables, or another instance is already up).
        """
        if interval_seconds <= 0:
            _log.info(
                "Auto-sync disabled (sync_auto_interval_seconds=%s); "
                "manual /system/sync-from-master + cron still work.",
                interval_seconds,
            )
            return None
        with cls._instance_lock:
            if cls._instance is not None and cls._instance._thread and cls._instance._thread.is_alive():
                _log.debug("SyncAgent already running — start_singleton no-op")
                return cls._instance
            inst = cls(app, interval_seconds, startup_delay_seconds)
            inst._start()
            cls._instance = inst
            return inst

    def _start(self):
        self._thread = threading.Thread(
            target=supervised(self._run, "sync_agent", self),
            name="Krevon-SyncAgent",
            daemon=True,
        )
        self._thread.start()
        _log.info(
            "SyncAgent started — first sync in %ds, then every %ds",
            int(self._startup_delay), int(self._interval),
        )

    def stop(self):
        self._stop_event.set()

    # A TV that has never finished a sync has none of the server's channels:
    # it starts its first sync almost at once and tries again every minute
    # until one finishes, instead of waiting for the hourly interval — a
    # first sync cut short (the app closed half way) used to leave a new TV
    # without channels for an hour (2026-11-29).
    FIRST_SYNC_DELAY = 5.0
    FIRST_SYNC_RETRY = 60.0

    def _never_synced(self) -> bool:
        try:
            from krevon import sync_progress
            from krevon.station_manager import StationManager
            return not sync_progress.has_synced(
                StationManager().server_conf.get("db_path"))
        except Exception:  # noqa: BLE001
            return False

    def _run(self):
        # Initial delay so the API server has time to bind and the
        # player has time to load its station list. Sleeping in small
        # chunks so a stop() during boot drains promptly.
        first = self._never_synced()
        delay = min(self._startup_delay, self.FIRST_SYNC_DELAY) if first else self._startup_delay
        if self._wait_or_stop(delay):
            return
        self._tick(reason="startup")
        while not self._stop_event.is_set():
            wait = self.FIRST_SYNC_RETRY if self._never_synced() else self._interval
            if self._wait_or_stop(wait):
                return
            self._tick(reason="interval")

    def _wait_or_stop(self, seconds: float) -> bool:
        """Sleep for `seconds` or until stop_event fires. Returns True if stopping."""
        # threading.Event.wait returns True if event was set, False on timeout
        return self._stop_event.wait(timeout=seconds)

    def _tick(self, reason: str):
        # Import inside the tick so a circular import or late-loaded
        # dependency doesn't kill the whole thread at construction.
        try:
            from krevon.server.api.system_health import (
                _do_sync_from_master,
                _sync_in_progress_lock,
                _last_sync_completed_at,  # noqa: F401 — read indirectly via module attr below
                _last_sync_lock,
            )
            from krevon.server.api import system_health as sh_mod
        except Exception as e:
            _log.warning("SyncAgent tick(%s): could not import sync internals: %s", reason, e)
            return

        # If a manual sync is in flight, skip this round entirely. The
        # manual one is pulling fresh data already; doubling up just
        # invites contention. Non-blocking acquire mirrors the HTTP
        # endpoint's behavior on conflict.
        if not _sync_in_progress_lock.acquire(blocking=False):
            _log.info(
                "SyncAgent tick(%s): another sync is in progress; skipping.",
                reason,
            )
            return
        try:
            # Queued PPV / game refunds go up BEFORE the sync replaces
            # this box's database (they used to wait for the next movie
            # to end — wide review 2026-10-01, S9).
            try:
                from krevon.ppv_credit_io import GameCreditIO, PPVCreditIO
                for io in (PPVCreditIO(), GameCreditIO()):
                    io.flush_pending_finalizes()
            except Exception as e:  # noqa: BLE001
                _log.info("SyncAgent: refund queue flush failed: %s", e)
            shim = _RequestShim(self._app)
            started = time.monotonic()
            try:
                result = _do_sync_from_master(shim)
            except Exception as e:
                _log.warning(
                    "SyncAgent tick(%s) failed with exception: %s",
                    reason, e, exc_info=True,
                )
                return

            elapsed_ms = int((time.monotonic() - started) * 1000)
            ok = bool(isinstance(result, dict) and result.get("ok"))
            if ok:
                # Stamp the rate-limit timestamp so a manual sync
                # immediately after the agent ticks gets a clean
                # 429 instead of two back-to-back swaps.
                with _last_sync_lock:
                    sh_mod._last_sync_completed_at = time.monotonic()
                _log.info(
                    "SyncAgent tick(%s) ok in %dms (DB=%s bytes, reloaded=%s)",
                    reason,
                    elapsed_ms,
                    (result.get("db_bytes") if isinstance(result, dict) else "?"),
                    (result.get("reloaded") if isinstance(result, dict) else "?"),
                )
            elif isinstance(result, dict) and result.get("stage") == "pairing":
                # Waiting for an admin to approve this TV: expected.
                _log.info("SyncAgent tick(%s): not paired with the server "
                          "yet — nothing synced", reason)
            else:
                _log.warning(
                    "SyncAgent tick(%s) failed in %dms: stage=%s error=%s",
                    reason,
                    elapsed_ms,
                    (result.get("stage") if isinstance(result, dict) else "?"),
                    (result.get("error") if isinstance(result, dict) else result),
                )
        finally:
            _sync_in_progress_lock.release()
