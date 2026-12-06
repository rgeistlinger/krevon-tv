"""Transcode jobs — data access layer.

One row per requested conversion in ``transcode_jobs``. Lifecycle:

  queued    ← inserted on POST /admin/transcode/jobs
  running   ← worker pops a queued job, starts ffmpeg
  done      ← ffmpeg exited 0, output file verified by stat
  failed    ← ffmpeg exited non-zero (error captured in ``error``)
  cancelled ← operator cancelled via DELETE before/while running

The worker (`krevon/transcode_worker.py`) runs jobs serially — one
ffmpeg at a time — to avoid CPU thrash on the Synology. Progress is
written into ``progress_pct`` as ffmpeg emits `-progress pipe:1`
lines, so the admin UI can show a live bar by polling.

Output paths land in the source file's parent dir as
``<basename>.converted.<ext>`` (sibling). Phase 0 never overwrites
the source — that's Phase 1's "swap in & quarantine" workflow.
"""

from __future__ import annotations

import datetime
import logging
import os
import sqlite3
import threading
from typing import Any, Dict, List, Optional


def _converted_output_path(src_path: str, target_format: str) -> str:
    """Mirror of transcode_worker._output_path_for (kept here to
    avoid a circular import). `<src-base>.converted.<fmt>`."""
    base = os.path.splitext(src_path or "")[0]
    return f"{base}.converted.{target_format or 'mkv'}"

from krevon.db_util import connect_db
from krevon.station_manager import StationManager

_log = logging.getLogger("Krevon.transcode_io")

DEFAULT_DB_PATH = "runtime/krevon_fluid.db"

# Module-level lock for the "pop next queued job" path. Worker is
# single-threaded so contention is sub-microsecond, but the lock
# protects the read+update window against the (unlikely) case of
# the worker thread restarting while a job state transition is mid-
# flight.
_pop_lock = threading.Lock()


VALID_FORMATS = ("mkv", "mp4")
VALID_STATES = ("queued", "running", "done", "failed", "cancelled")


class TranscodeIO:
    """Thin DAL over the ``transcode_jobs`` table. Schema is
    idempotently created in __init__."""

    def __init__(self, db_path: Optional[str] = None):
        if db_path is None:
            try:
                db_path = StationManager().server_conf.get("master_db_path") \
                          or DEFAULT_DB_PATH
            except Exception:
                db_path = DEFAULT_DB_PATH
            try:
                role = StationManager().server_conf.get("role")
            except Exception:
                role = None
            if role in ("master", "standalone"):
                db_path = DEFAULT_DB_PATH
        self.db_path = db_path
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        with connect_db(self.db_path) as cx:
            cx.execute("""
                CREATE TABLE IF NOT EXISTS transcode_jobs (
                    id                INTEGER PRIMARY KEY AUTOINCREMENT,
                    src_path          TEXT NOT NULL,
                    target_format     TEXT NOT NULL,
                    video_codec       TEXT NOT NULL DEFAULT 'libx264',
                    audio_codec       TEXT NOT NULL DEFAULT 'aac',
                    crf               INTEGER NOT NULL DEFAULT 20,
                    preset            TEXT NOT NULL DEFAULT 'medium',
                    threads           INTEGER NOT NULL DEFAULT 0,
                    nice_level        INTEGER NOT NULL DEFAULT 19,
                    swap_after_done   INTEGER NOT NULL DEFAULT 0,
                    output_path       TEXT,
                    state             TEXT NOT NULL DEFAULT 'queued',
                    progress_pct      REAL NOT NULL DEFAULT 0,
                    duration_s        REAL,
                    enqueued_at       TEXT NOT NULL,
                    started_at        TEXT,
                    finished_at       TEXT,
                    error             TEXT,
                    requested_by      TEXT
                )
            """)
            cx.execute("""
                CREATE INDEX IF NOT EXISTS idx_transcode_jobs_state
                    ON transcode_jobs(state, id)
            """)
            cx.execute("""
                CREATE INDEX IF NOT EXISTS idx_transcode_jobs_src
                    ON transcode_jobs(src_path)
            """)
            # Migration for installs that ran the original Phase 0 schema.
            cur = cx.execute("PRAGMA table_info(transcode_jobs)")
            cols = {row[1] for row in cur.fetchall()}
            for col, ddl in (
                ("threads",         "ALTER TABLE transcode_jobs ADD COLUMN threads INTEGER NOT NULL DEFAULT 0"),
                ("nice_level",      "ALTER TABLE transcode_jobs ADD COLUMN nice_level INTEGER NOT NULL DEFAULT 19"),
                ("swap_after_done", "ALTER TABLE transcode_jobs ADD COLUMN swap_after_done INTEGER NOT NULL DEFAULT 0"),
            ):
                if col not in cols:
                    cx.execute(ddl)
            cx.commit()

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------

    def enqueue(
        self,
        src_path: str,
        target_format: str,
        *,
        video_codec: str = "libx264",
        audio_codec: str = "aac",
        crf: int = 20,
        preset: str = "medium",
        threads: int = 0,
        nice_level: int = 19,
        swap_after_done: bool = False,
        requested_by: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Insert a new queued job. Returns the inserted row dict.

        ``threads=0`` means "let ffmpeg pick" (uses all cores). Set to
        a positive int (e.g. 4) to cap concurrency. ``nice_level``
        defaults to 19 (lowest priority — yields immediately to other
        work on the box). ``swap_after_done=True`` triggers the
        in-place library swap when the encode completes.
        """
        if target_format not in VALID_FORMATS:
            raise ValueError(f"invalid target_format: {target_format!r}")
        now = datetime.datetime.utcnow().isoformat(timespec="seconds")
        with connect_db(self.db_path) as cx:
            cur = cx.cursor()
            cur.execute(
                """INSERT INTO transcode_jobs
                   (src_path, target_format, video_codec, audio_codec, crf,
                    preset, threads, nice_level, swap_after_done, state,
                    enqueued_at, requested_by)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)""",
                (src_path, target_format, video_codec, audio_codec, int(crf),
                 preset, int(threads), int(nice_level),
                 1 if swap_after_done else 0, now, requested_by),
            )
            new_id = cur.lastrowid
            cx.commit()
        return self.get(new_id)  # type: ignore[return-value]

    def claim_next_queued(self) -> Optional[Dict[str, Any]]:
        """Atomically pop the oldest queued job → running. Returns the
        row dict or None if none queued. Worker uses this on each loop."""
        with _pop_lock:
            with connect_db(self.db_path) as cx:
                cx.row_factory = sqlite3.Row
                cur = cx.cursor()
                cur.execute(
                    "SELECT * FROM transcode_jobs "
                    "WHERE state = 'queued' "
                    "ORDER BY id ASC LIMIT 1"
                )
                row = cur.fetchone()
                if not row:
                    return None
                job_id = row["id"]
                now = datetime.datetime.utcnow().isoformat(timespec="seconds")
                cur.execute(
                    "UPDATE transcode_jobs SET state='running', started_at=? "
                    "WHERE id=? AND state='queued'",
                    (now, job_id),
                )
                if cur.rowcount == 0:
                    # Raced with a cancel — caller should call again.
                    return None
                cx.commit()
                # Re-read to reflect the state flip
                cur.execute("SELECT * FROM transcode_jobs WHERE id=?", (job_id,))
                fresh = cur.fetchone()
                return dict(fresh) if fresh else None

    def update_progress(
        self,
        job_id: int,
        progress_pct: float,
        *,
        duration_s: Optional[float] = None,
    ) -> None:
        with connect_db(self.db_path) as cx:
            cur = cx.cursor()
            if duration_s is not None:
                cur.execute(
                    "UPDATE transcode_jobs SET progress_pct=?, duration_s=? "
                    "WHERE id=?",
                    (float(progress_pct), float(duration_s), int(job_id)),
                )
            else:
                cur.execute(
                    "UPDATE transcode_jobs SET progress_pct=? WHERE id=?",
                    (float(progress_pct), int(job_id)),
                )
            cx.commit()

    def mark_done(self, job_id: int, output_path: str) -> None:
        now = datetime.datetime.utcnow().isoformat(timespec="seconds")
        with connect_db(self.db_path) as cx:
            cx.execute(
                "UPDATE transcode_jobs SET state='done', progress_pct=100, "
                "output_path=?, finished_at=? WHERE id=?",
                (output_path, now, int(job_id)),
            )
            cx.commit()

    def mark_failed(self, job_id: int, error: str) -> None:
        now = datetime.datetime.utcnow().isoformat(timespec="seconds")
        with connect_db(self.db_path) as cx:
            cx.execute(
                "UPDATE transcode_jobs SET state='failed', error=?, "
                "finished_at=? WHERE id=?",
                (error[:4000], now, int(job_id)),
            )
            cx.commit()

    def cancel(self, job_id: int) -> bool:
        """Mark a queued or running job as cancelled. Returns True if
        the state actually changed. The worker checks state before each
        ffmpeg invocation and (Phase 0) ignores already-running cancels —
        The worker polls ``get_state`` inside the ffmpeg progress loop
        and SIGTERMs the subprocess when it sees 'cancelled'.
        """
        now = datetime.datetime.utcnow().isoformat(timespec="seconds")
        with connect_db(self.db_path) as cx:
            cur = cx.cursor()
            cur.execute(
                "UPDATE transcode_jobs SET state='cancelled', finished_at=? "
                "WHERE id=? AND state IN ('queued','running')",
                (now, int(job_id)),
            )
            cx.commit()
            return cur.rowcount > 0

    def requeue(self, job_id: int) -> bool:
        """Reset a failed/cancelled job back to queued (operator retry).
        Clears error + output_path + progress."""
        with connect_db(self.db_path) as cx:
            cur = cx.cursor()
            cur.execute(
                "UPDATE transcode_jobs SET state='queued', progress_pct=0, "
                "error=NULL, output_path=NULL, started_at=NULL, finished_at=NULL "
                "WHERE id=? AND state IN ('failed','cancelled','done')",
                (int(job_id),),
            )
            cx.commit()
            return cur.rowcount > 0

    def reset_stale_running(self) -> int:
        """Called at worker startup: if any job is in 'running' state
        from a previous process (master restart / deploy
        mid-transcode), flip it back to queued so the worker picks it
        up cleanly. Returns the count of resets.

        CRITICAL: a SIGKILLed ffmpeg leaves a half-written
        `.converted.<fmt>` behind, and the worker's pre-flight guard
        refuses to overwrite an existing output — so without deleting
        that partial here, every deploy-interrupted job would requeue
        and then immediately fail 'output already exists' forever.
        Delete the partial before requeuing."""
        with connect_db(self.db_path) as cx:
            cx.row_factory = sqlite3.Row
            cur = cx.cursor()
            stale = [dict(r) for r in cur.execute(
                "SELECT id, src_path, target_format FROM transcode_jobs "
                "WHERE state='running'").fetchall()]
            for j in stale:
                partial = _converted_output_path(j["src_path"],
                                                 j["target_format"])
                try:
                    if os.path.exists(partial):
                        os.remove(partial)
                        _log.info("removed interrupted partial %s "
                                  "(job %s)", partial, j["id"])
                except OSError as e:
                    _log.warning("could not remove partial %s: %s",
                                 partial, e)
            cur.execute(
                "UPDATE transcode_jobs SET state='queued', progress_pct=0, "
                "started_at=NULL WHERE state='running'"
            )
            n = cur.rowcount
            cx.commit()
            if n:
                _log.info("reset %d stale 'running' job(s) at startup", n)
            return n

    def requeue_discarding_output(self, job_id: int) -> bool:
        """Operator 'Retry (discard partial)': delete the existing
        `.converted.<fmt>` (a partial left by a deploy-interrupted
        encode — the worker won't overwrite it, so a plain Retry just
        re-fails) then requeue. Distinct from requeue() because the
        SAME 'output already exists' error also happens for a GENUINE
        prior conversion the operator might want to keep — auto-
        deleting on every retry would be destructive, so this is an
        explicit, separate action."""
        job = self.get(job_id)
        if not job:
            return False
        out = _converted_output_path(job.get("src_path"),
                                     job.get("target_format"))
        try:
            if os.path.exists(out):
                os.remove(out)
                _log.info("discarded output %s before retry (job %s)",
                          out, job_id)
        except OSError as e:
            _log.warning("could not discard output %s: %s", out, e)
        return self.requeue(job_id)

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    def get_state(self, job_id: int) -> Optional[str]:
        """Fast single-column read of a job's state. Used by the worker
        to poll for in-flight cancels without pulling the full row."""
        with connect_db(self.db_path) as cx:
            cur = cx.cursor()
            cur.execute(
                "SELECT state FROM transcode_jobs WHERE id=?", (int(job_id),)
            )
            row = cur.fetchone()
            return row[0] if row else None

    def get(self, job_id: int) -> Optional[Dict[str, Any]]:
        with connect_db(self.db_path) as cx:
            cx.row_factory = sqlite3.Row
            cur = cx.cursor()
            cur.execute("SELECT * FROM transcode_jobs WHERE id=?", (int(job_id),))
            row = cur.fetchone()
            return dict(row) if row else None

    def list_jobs(
        self,
        *,
        states: Optional[List[str]] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        """List jobs newest-first. If ``states`` is given, restrict to
        those state values."""
        with connect_db(self.db_path) as cx:
            cx.row_factory = sqlite3.Row
            cur = cx.cursor()
            if states:
                placeholders = ",".join("?" for _ in states)
                cur.execute(
                    f"SELECT * FROM transcode_jobs WHERE state IN ({placeholders}) "
                    f"ORDER BY id DESC LIMIT ?",
                    (*states, int(limit)),
                )
            else:
                cur.execute(
                    "SELECT * FROM transcode_jobs ORDER BY id DESC LIMIT ?",
                    (int(limit),),
                )
            return [dict(r) for r in cur.fetchall()]

    def state_summary(self) -> Dict[str, int]:
        """Per-state counts, for the dashboard header."""
        with connect_db(self.db_path) as cx:
            cur = cx.cursor()
            cur.execute(
                "SELECT state, COUNT(*) FROM transcode_jobs GROUP BY state"
            )
            out = {s: 0 for s in VALID_STATES}
            for state, n in cur.fetchall():
                out[state] = int(n)
            return out

    # Only terminal states may be cleared — never queued/running
    # (deleting an in-flight job's row would orphan its ffmpeg).
    _CLEARABLE = ("done", "failed", "cancelled")

    def clear_jobs(self, states: List[str]) -> int:
        """Delete history rows in the given terminal states. Ignores
        anything not in _CLEARABLE so an accidental 'running' can't
        nuke a live job. Returns rows deleted."""
        wanted = [s for s in states if s in self._CLEARABLE]
        if not wanted:
            return 0
        qmarks = ",".join("?" * len(wanted))
        with connect_db(self.db_path) as cx:
            cur = cx.cursor()
            cur.execute(
                f"DELETE FROM transcode_jobs WHERE state IN ({qmarks})",
                wanted)
            n = cur.rowcount
            cx.commit()
            if n:
                _log.info("cleared %d transcode job(s) in states %s",
                          n, wanted)
            return n

    def active_for_src(self, src_path: str) -> Optional[Dict[str, Any]]:
        """If a job for this src is queued or running, return it.
        Lets the API reject duplicate enqueues."""
        with connect_db(self.db_path) as cx:
            cx.row_factory = sqlite3.Row
            cur = cx.cursor()
            cur.execute(
                "SELECT * FROM transcode_jobs WHERE src_path=? "
                "AND state IN ('queued','running') ORDER BY id DESC LIMIT 1",
                (src_path,),
            )
            row = cur.fetchone()
            return dict(row) if row else None
