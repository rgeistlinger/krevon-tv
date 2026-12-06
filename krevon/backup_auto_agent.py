"""Daily auto-snapshot agent.

Runs in the background on master and standalone boxes. Once per day
(at a configurable hour, default 03:00 local) it takes a full DB
snapshot labeled ``daily-auto`` so a known-good restore point always
exists from the prior day, regardless of whether the user did
anything that triggered the existing pre-rebuild auto-snapshot.

Why this exists
---------------
The 2026-04-17 night incident: a Mac-contaminated build poisoned
master's schedule. The only available backup was the pre-rebuild
snapshot from BEFORE the bad commit landed, which itself contained
no rollback path. With a daily-auto snapshot in the rotation, the
prior morning's backup would have been a clean restore point.

The agent does two things on each tick that fires:

1. ``backup_manager.create_backup(label="daily-auto", is_auto=True)``
   — same machinery as manual + pre-rebuild snapshots, just with a
   different label so the UI can show them separately.

2. Lets the existing prune machinery handle retention. Daily-autos
   share the global retention budget with all other backups; a
   user with a heavy rebuild cadence may want to bump
   ``backup_retention_count`` in main_config.json so dailies don't
   get crowded out. Future enhancement: per-label budgets.

Threading model
---------------
Single daemon thread, sleep-loop. Wakes every minute, checks if the
configured hour has passed since the last snapshot. We sleep small
intervals rather than ``sleep(86400)`` so a master container restart
shortly before the daily hour still catches up — at next minute
boundary we'll see "more than a day since last" and snapshot.

Crash recovery: the last-snapshot timestamp lives only in memory. A
container restart resets it; the next tick will see "no last
snapshot, take one now if we're past the configured hour today."
That can result in two snapshots on the day of a restart (the
yesterday-style backup taken pre-restart + the post-restart one),
which is fine — both are useful.
"""

from __future__ import annotations

import datetime
import logging
from krevon.agent_supervisor import supervised
import threading
import time

from krevon import backup_manager

_log = logging.getLogger("Krevon.backup_auto")

# Wake-up interval. Short enough that "configured hour passed" is
# detected within a minute, long enough that the loop doesn't burn CPU.
_TICK_SECONDS = 60
_FAILURE_BACKOFF_S = 15 * 60


class BackupAutoAgent:
    """Background thread that takes one ``daily-auto`` backup per day.

    Args:
        hour: Hour of day (0-23) to take the snapshot. Default 03:00.
            Picked because most household activity is asleep then.
        retention_count: Passed through to ``backup_manager.create_backup``.
            Defaults to backup_manager's global default.
    """

    def __init__(self, hour: int = 3, retention_count: int | None = None):
        if not (0 <= hour <= 23):
            raise ValueError(f"hour must be 0-23, got {hour}")
        self._hour = hour
        self._retention_count = (
            retention_count
            if retention_count is not None
            else backup_manager.DEFAULT_RETENTION_COUNT
        )
        self._last_snapshot_date: datetime.date | None = None
        self._retry_after = 0.0     # monotonic; set after a failed tick
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Spawn the daemon thread. Idempotent — second call is a no-op."""
        if self._thread is not None and self._thread.is_alive():
            return

        # Seed last_snapshot_date from disk so a container restart
        # later in the day doesn't take a duplicate "daily" snapshot.
        # Without this, every restart after 03:00 produces a fresh
        # daily-auto and a single bumpy day of restarts could fill
        # the retention budget with same-day backups.
        self._last_snapshot_date = self._most_recent_daily_auto_date()
        if self._last_snapshot_date is not None:
            _log.info(
                "Found existing daily-auto from %s — won't double-snap today",
                self._last_snapshot_date.isoformat(),
            )

        self._stop_event.clear()
        self._thread = threading.Thread(
            target=supervised(self._run, "backup_auto_agent", self),
            name="krevon-backup-auto",
            daemon=True,
        )
        self._thread.start()
        _log.info(
            "Daily auto-backup agent started (hour=%d, retention=%d)",
            self._hour,
            self._retention_count,
        )

    @staticmethod
    def _most_recent_daily_auto_date() -> datetime.date | None:
        """Return the date of the newest daily-auto backup on disk.

        Walks the backup directory looking for files whose label is
        ``daily-auto`` (per the sidecar metadata). Returns the date
        portion of the most recent one, or None if no daily-autos
        exist yet. Used at startup to avoid taking a duplicate when
        the container restarts later the same day.
        """
        try:
            entries = backup_manager.list_backups()
        except Exception as e:
            _log.warning("Could not list backups for seeding: %s", e)
            return None
        for entry in entries:  # newest first
            if entry.label != "daily-auto":
                continue
            try:
                ts = datetime.datetime.fromisoformat(entry.timestamp)
                return ts.date()
            except (ValueError, TypeError):
                continue
        return None

    def stop(self) -> None:
        """Signal the thread to exit and wait briefly for it. Safe to call
        even if start() was never called."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                if time.monotonic() >= self._retry_after:
                    self._maybe_snapshot()
            except Exception as e:
                # Never let one failure kill the agent — log, then try
                # again in a while (not every tick: a full disk produced
                # a traceback a minute). Common failure modes: DB locked
                # during a rebuild, disk full, etc.
                _log.exception("BackupAutoAgent tick failed (next try in "
                               "%d min): %s", _FAILURE_BACKOFF_S // 60, e)
                self._retry_after = time.monotonic() + _FAILURE_BACKOFF_S
            # wait() returns True if stop_event was set during the wait
            # (clean shutdown path), False on timeout (normal tick).
            if self._stop_event.wait(_TICK_SECONDS):
                return

    def _maybe_snapshot(self) -> None:
        now = datetime.datetime.now()
        today = now.date()

        # Already snapshotted today? Nothing to do until tomorrow.
        if self._last_snapshot_date == today:
            return

        # Have we passed the configured hour today? If not, wait —
        # this avoids snapshotting the moment the agent starts at 9am
        # for the day's 3am slot (which is essentially "yesterday's
        # snapshot taken late" — acceptable but not preferred).
        if now.hour < self._hour:
            return

        # Conditions met: take it.
        try:
            entry = backup_manager.create_backup(
                label="daily-auto",
                is_auto=True,
                retention_count=self._retention_count,
            )
            self._last_snapshot_date = today
            _log.info("Daily auto-backup taken: %s", entry.filename)
        except FileNotFoundError:
            # No DB exists yet — common on fresh install before any
            # catalog rebuild. Don't pollute the log every minute.
            # Mark today as "done" so we don't retry every tick; we'll
            # try again tomorrow.
            self._last_snapshot_date = today
            _log.info("Daily auto-backup skipped: no live DB yet")
