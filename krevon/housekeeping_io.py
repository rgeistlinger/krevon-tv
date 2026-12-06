"""Housekeeping tasks — persistent state.

In-app scheduled-task framework. `housekeeping_tasks` table stores
per-task config + last-run state. The agent (housekeeping_agent.py)
ticks periodically and dispatches due tasks to registered handlers
(housekeeping_registry.py).

Schedule kinds:
  * `daily_at` — schedule_value = "HH:MM" in master's local timezone.
    Fires at the first tick on or after that wall-clock time each day.
  * `interval_seconds` — schedule_value = "<int seconds>". Fires
    every N seconds since `last_run_at` (or first agent tick if
    last_run_at is NULL).

Storage in the shared krevon_fluid.db so the agent's last_run_at
survives restarts and is operator-visible alongside the rest of the
admin data.

Spec: backlog/orphan_sequence_cleanup.md (the trigger consumer that
motivated this), MEMORY.md "In-app scheduled-tasks framework" note
filed 2026-05-11.
"""

from __future__ import annotations

import datetime
import logging
from typing import Optional

from krevon.db_util import connect_db
from krevon.station_manager import StationManager

_l = logging.getLogger("Krevon.housekeeping_io")

SCHEDULE_KINDS = ("daily_at", "interval_seconds")


def _db_path(db_path: Optional[str] = None) -> str:
    if db_path is not None:
        return db_path
    return StationManager().server_conf["db_path"]


def init_schema(*, db_path: Optional[str] = None) -> None:
    """Create the housekeeping_tasks table if it doesn't exist.
    Idempotent — safe to call on every boot."""
    p = _db_path(db_path)
    with connect_db(p) as conn:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS housekeeping_tasks (
                task_name TEXT PRIMARY KEY,
                enabled INTEGER NOT NULL DEFAULT 1,
                schedule_kind TEXT NOT NULL,
                schedule_value TEXT NOT NULL,
                last_run_at TEXT,
                last_run_status TEXT,
                last_run_log TEXT,
                last_run_duration_ms INTEGER,
                next_run_at TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.commit()


def upsert_task(
    task_name: str,
    schedule_kind: str,
    schedule_value: str,
    *,
    enabled: bool = True,
    db_path: Optional[str] = None,
) -> None:
    """Register or update a task definition. If the row already exists,
    `enabled` / `schedule_kind` / `schedule_value` are NOT overwritten —
    the operator may have tuned them via UI / SQL, and we don't want
    boot-time defaults to clobber that. To force-update, use
    update_schedule() / set_enabled() explicitly.
    """
    if schedule_kind not in SCHEDULE_KINDS:
        raise ValueError(
            f"schedule_kind must be one of {SCHEDULE_KINDS}, got {schedule_kind!r}")
    p = _db_path(db_path)
    with connect_db(p) as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT 1 FROM housekeeping_tasks WHERE task_name = ?",
            (task_name,),
        )
        if cur.fetchone() is None:
            # SAFETY: stamp next_run_at on initial insert so the FIRST
            # run happens at the natural schedule time, not immediately
            # when the agent's first tick sees NULL.
            #
            # Without this stamp, a fresh prod deploy that registers a
            # mutating task (e.g. orphan_sequence_sweep with
            # dry_run=false) would auto-fire on boot — which violates
            # the prod-mutation rule (2026-05-11): the operator
            # owns first-time-firing of destructive housekeeping. The
            # stamp gives an explicit "wait for the natural fire time
            # before doing anything." For daily_at "03:00" that's at
            # most 24h out — operator has time to inspect via
            # GET /housekeeping/tasks before any work happens.
            #
            # Operators who DO want immediate-fire-on-new-task
            # behavior (e.g. a manual "run now" trigger) should call
            # set_enabled or a future run-now endpoint rather than
            # rely on NULL → due.
            now = datetime.datetime.now()
            try:
                next_run = compute_next_run_at(
                    schedule_kind, schedule_value, ran_at=now,
                )
                next_iso = next_run.isoformat(timespec="seconds")
            except Exception:
                next_iso = None
            cur.execute(
                "INSERT INTO housekeeping_tasks "
                "(task_name, enabled, schedule_kind, schedule_value, "
                " next_run_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (task_name, 1 if enabled else 0,
                 schedule_kind, schedule_value, next_iso),
            )
            conn.commit()
            _l.info(
                "housekeeping_tasks: registered %s (%s %s, enabled=%s, "
                "first fire at %s)",
                task_name, schedule_kind, schedule_value, enabled,
                next_iso or "(immediate — could not compute next_run_at)",
            )


def list_tasks(*, db_path: Optional[str] = None) -> list[dict]:
    """All task rows, sorted by task_name."""
    p = _db_path(db_path)
    with connect_db(p) as conn:
        conn.row_factory = _row_to_dict
        cur = conn.cursor()
        cur.execute(
            "SELECT * FROM housekeeping_tasks ORDER BY task_name"
        )
        return list(cur.fetchall())


def get_task(
    task_name: str, *, db_path: Optional[str] = None,
) -> Optional[dict]:
    p = _db_path(db_path)
    with connect_db(p) as conn:
        conn.row_factory = _row_to_dict
        cur = conn.cursor()
        cur.execute(
            "SELECT * FROM housekeeping_tasks WHERE task_name = ?",
            (task_name,),
        )
        return cur.fetchone()


def find_due_tasks(
    *,
    now: Optional[datetime.datetime] = None,
    db_path: Optional[str] = None,
) -> list[dict]:
    """Return enabled tasks whose `next_run_at` is in the past (or NULL,
    meaning "never run yet — fire on first eligible tick").
    """
    p = _db_path(db_path)
    if now is None:
        now = datetime.datetime.now()
    now_iso = now.isoformat(timespec="seconds")
    with connect_db(p) as conn:
        conn.row_factory = _row_to_dict
        cur = conn.cursor()
        cur.execute(
            "SELECT * FROM housekeeping_tasks "
            "WHERE enabled = 1 "
            "  AND (next_run_at IS NULL OR next_run_at <= ?) "
            "ORDER BY COALESCE(next_run_at, '0000') ASC",
            (now_iso,),
        )
        return list(cur.fetchall())


def record_run(
    task_name: str,
    *,
    status: str,
    log: Optional[str] = None,
    duration_ms: Optional[int] = None,
    ran_at: Optional[datetime.datetime] = None,
    next_run_at: Optional[datetime.datetime] = None,
    db_path: Optional[str] = None,
) -> None:
    """Record one run's outcome + compute the next firing time.
    Status: 'ok' | 'error' | 'skipped'. `log` is a short human-
    readable summary (truncated at 2000 chars on write)."""
    p = _db_path(db_path)
    ran_at = ran_at or datetime.datetime.now()
    log_trim = (log or "")[:2000]
    next_iso = next_run_at.isoformat(timespec="seconds") if next_run_at else None
    with connect_db(p) as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE housekeeping_tasks "
            "SET last_run_at = ?, last_run_status = ?, last_run_log = ?, "
            "    last_run_duration_ms = ?, next_run_at = ? "
            "WHERE task_name = ?",
            (
                ran_at.isoformat(timespec="seconds"),
                status, log_trim, duration_ms, next_iso, task_name,
            ),
        )
        conn.commit()


def set_enabled(
    task_name: str, enabled: bool, *, db_path: Optional[str] = None,
) -> bool:
    p = _db_path(db_path)
    with connect_db(p) as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE housekeeping_tasks SET enabled = ? WHERE task_name = ?",
            (1 if enabled else 0, task_name),
        )
        affected = cur.rowcount
        conn.commit()
    return affected > 0


def update_schedule(
    task_name: str, schedule_kind: str, schedule_value: str,
    *, db_path: Optional[str] = None,
) -> bool:
    if schedule_kind not in SCHEDULE_KINDS:
        raise ValueError(
            f"schedule_kind must be one of {SCHEDULE_KINDS}, got {schedule_kind!r}")
    p = _db_path(db_path)
    with connect_db(p) as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE housekeeping_tasks "
            "SET schedule_kind = ?, schedule_value = ?, "
            "    next_run_at = NULL "  # force recompute on next tick
            "WHERE task_name = ?",
            (schedule_kind, schedule_value, task_name),
        )
        affected = cur.rowcount
        conn.commit()
    return affected > 0


def compute_next_run_at(
    schedule_kind: str,
    schedule_value: str,
    *,
    ran_at: Optional[datetime.datetime] = None,
    now: Optional[datetime.datetime] = None,
) -> datetime.datetime:
    """Given a task's schedule + the moment it ran, return the next
    firing time. Pure function — easy to unit-test."""
    ran_at = ran_at or datetime.datetime.now()
    now = now or ran_at

    if schedule_kind == "interval_seconds":
        try:
            secs = int(schedule_value)
        except Exception as e:
            raise ValueError(
                f"interval_seconds schedule_value must be int, got {schedule_value!r}"
            ) from e
        return ran_at + datetime.timedelta(seconds=secs)

    if schedule_kind == "daily_at":
        # Parse "HH:MM" — fire at that local wall-clock time on the
        # next calendar day after `ran_at`. If `ran_at` is before
        # today's target, fire today; otherwise tomorrow.
        try:
            h_str, m_str = schedule_value.split(":")
            target_h, target_m = int(h_str), int(m_str)
        except Exception as e:
            raise ValueError(
                f"daily_at schedule_value must be HH:MM, got {schedule_value!r}"
            ) from e
        today_target = ran_at.replace(
            hour=target_h, minute=target_m, second=0, microsecond=0,
        )
        if today_target > ran_at:
            return today_target
        return today_target + datetime.timedelta(days=1)

    raise ValueError(f"unknown schedule_kind {schedule_kind!r}")


def _row_to_dict(cursor, row) -> dict:
    return {col[0]: row[i] for i, col in enumerate(cursor.description)}
