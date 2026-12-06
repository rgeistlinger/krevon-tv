"""Override-regen progress publisher.

Single-process, thread-safe singleton that override create/patch/
delete endpoints publish to when run in opt-in async mode
(`?async=true`). Consumed by:

  * GET /overrides/regen-status — poll endpoint for clients that
    fired an async regen and want to wait for completion.

Mirrors `scan_progress.py` / `enrich_progress.py` shape (singleton
+ lock + snapshot API) but adapted for the override-regen flow:

  * One task at a time. Single-active-job semantics so a
    rapid-fire batch of override edits queues sequentially
    rather than tripping over each other.
  * Task IDs (uuid). Multiple callers can each fire async,
    receive their own task_id, and poll the status endpoint for
    "my" task by id. The agent keeps the LAST N (default 10)
    completed tasks in memory so polls right after completion
    still find them.
  * Snapshot returns the LATEST run + the per-task history dict
    so a client that lost track of its task_id can still inspect
    most-recent state.

Spec: backlog/override_regen_async.md Layer 2.
"""

from __future__ import annotations

import datetime
import logging
import threading
import uuid
from typing import Any, Callable, Dict, List, Optional

_log = logging.getLogger("Krevon.regen_progress")


_HISTORY_MAX = 10


class RegenProgress:
    """Thread-safe singleton for async override-regen tracking."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._latest: Optional[str] = None     # last task_id (any state)
        self._tasks: Dict[str, Dict[str, Any]] = {}
        # Work that arrived while a station's regen was running: it runs
        # in that task's thread before the task reports done, so a
        # change saved mid-Rebuild is laid in and its caller (polling
        # the same task) isn't told "updated" first (review 2026-10-03
        # P5 — a deduped change used to be dropped).
        self._followups: Dict[str, List[Callable[[], Any]]] = {}

    def add_followup(self, task_id: str, fn: Callable[[], Any]) -> bool:
        """Queue `fn` to run after `task_id`'s regen, before it is
        marked done. False when that task is no longer running (the
        caller then starts its own)."""
        with self._lock:
            t = self._tasks.get(task_id)
            if not t or t.get("state") != "running":
                return False
            self._followups.setdefault(task_id, []).append(fn)
            return True

    def start_run(
        self,
        *,
        override_id: Optional[int] = None,
        station: Optional[str] = None,
        action: str = "create",           # 'create' | 'patch' | 'delete'
        trigger: str = "manual",
    ) -> str:
        """Allocate a new task entry, record start state. Returns the
        task_id the caller embeds in its endpoint response."""
        task_id = str(uuid.uuid4())
        now = _now_iso()
        with self._lock:
            # Evict oldest completed tasks beyond the cap.
            done = [tid for tid, t in self._tasks.items()
                    if t.get("state") in ("done", "error")
                    and tid != task_id]
            if len(done) >= _HISTORY_MAX:
                # Drop the oldest first.
                done.sort(key=lambda tid: self._tasks[tid].get(
                    "finished_at") or "")
                for tid in done[:len(done) - _HISTORY_MAX + 1]:
                    self._tasks.pop(tid, None)
            self._tasks[task_id] = {
                "task_id": task_id,
                "state": "running",
                "override_id": override_id,
                "station": station,
                "action": action,
                "trigger": trigger,
                "started_at": now,
                "finished_at": None,
                "last_event_at": now,
                "result": None,
                "error": None,
            }
            self._latest = task_id
        return task_id

    def finish_run(
        self,
        task_id: str,
        *,
        result: Optional[Dict[str, Any]] = None,
        error: Optional[str] = None,
    ) -> None:
        # Queued follow-ups run first, outside the lock (each is a
        # regen); more may arrive meanwhile — loop until none are left,
        # then mark done in the same locked step that sees the queue
        # empty, so nothing can slip in between.
        failures: List[str] = []
        while True:
            with self._lock:
                fns = self._followups.pop(task_id, None)
                if not fns:
                    self._finish_locked(task_id, result, error, failures)
                    return
            for fn in fns:
                try:
                    fn()
                except Exception as e:  # noqa: BLE001
                    _log.exception("regen follow-up failed: %s", e)
                    failures.append(repr(e))

    def _finish_locked(self, task_id: str,
                       result: Optional[Dict[str, Any]],
                       error: Optional[str], failures: List[str]) -> None:
        now = _now_iso()
        if failures and not error:
            error = "follow-up regen failed: " + "; ".join(failures)
        t = self._tasks.get(task_id)
        if t is None:
            # Unknown task_id (likely evicted from history).
            # Re-create a minimal record so the result isn't lost.
            t = {
                "task_id": task_id,
                "state": "running",
                "override_id": None,
                "station": None,
                "action": "?",
                "trigger": "?",
                "started_at": now,
                "finished_at": None,
                "last_event_at": now,
                "result": None,
                "error": None,
            }
            self._tasks[task_id] = t
        t["state"] = "error" if error else "done"
        t["finished_at"] = now
        t["last_event_at"] = now
        t["result"] = result
        t["error"] = error

    def get(self, task_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            t = self._tasks.get(task_id)
            return dict(t) if t else None

    def find_running_for_station(self, station: Optional[str]) -> Optional[str]:
        """Return the task_id of an in-flight regen for `station`, or
        None. Used by the override CRUD path to dedup back-to-back
        edits against the same station — V2's writer-lock serializes
        regens anyway, so a second one would just sit waiting, then
        risk `database is locked` (mirrors the build.py dedup
        added in 3440e5c).
        """
        if not station:
            return None
        with self._lock:
            for tid, t in self._tasks.items():
                if t.get("state") == "running" and t.get("station") == station:
                    return tid
        return None

    def snapshot(self) -> Dict[str, Any]:
        """Return latest task_id + dict of all tracked task snapshots."""
        with self._lock:
            return {
                "latest": self._latest,
                "tasks": {tid: dict(t) for tid, t in self._tasks.items()},
            }


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


_singleton: Optional[RegenProgress] = None
_singleton_lock = threading.Lock()


def get() -> RegenProgress:
    global _singleton
    if _singleton is None:
        with _singleton_lock:
            if _singleton is None:
                _singleton = RegenProgress()
    return _singleton
