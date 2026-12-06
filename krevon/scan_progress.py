"""Library-scan progress publisher.

Single-process, thread-safe singleton that LibraryScanner publishes
incremental progress to during a scan. Consumed by:

  * GET /library/rebuild/status — poll endpoint for the wizard's
    post-submit "indexing your library…" screen and the library
    admin page's Rebuild button.

Design choices:

  * In-memory only. A `docker compose down` ends the scan anyway, so
    persistence has no value here. The agent that runs hourly auto-
    scans publishes to the same singleton, so the admin page sees
    background ticks too.

  * Counter granularity is per-category. The scanner publishes
    `category_started(name)` once when it picks up a root, then
    `file_indexed(name)` per file. The status response exposes a
    flat dict so the UI can render `shows: 412 | movies: 88` etc.
    in stable order without cross-referencing.

  * No "total expected" precomputed. Walking the tree twice (once to
    count, once to scan) doubles I/O on NAS-backed storage for no
    real gain — file counts are surfaced live as they grow, and the
    final summary lands on `done` state. The wizard's library_roots
    mapper already showed the operator a (N files) preview per
    subdir, so they have a rough expectation going in.

  * Single active scan at a time. The agent's tick + a manual rebuild
    can't overlap because LibraryIO writes are serialized at the
    SQLite level, so allowing two concurrent scans wouldn't help; the
    publisher silently coalesces — second start replaces the first
    state, last writer wins. start_scan() returns False if a scan is
    already in progress, letting the caller decide whether to skip.
"""

from __future__ import annotations

import datetime
import threading
from typing import Any, Dict, List, Optional


class ScanProgress:
    """Thread-safe progress state for the active or last library scan."""

    # Throttle file-level publishes to avoid lock contention on hot
    # scanner loops. Every Nth file we update the live counter; on
    # category boundaries we always flush. Scanner is bounded by I/O,
    # not by progress publishes — this is just defensive.
    _PUBLISH_EVERY_N_FILES = 1

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: Dict[str, Any] = {
            "state": "idle",                # idle | running | done | error
            "started_at": None,             # ISO8601
            "finished_at": None,
            "current_category": None,
            "categories_total": [],         # ordered list of categories this scan will visit
            "categories_done": [],          # categories completed
            "files_per_category": {},       # {cat: int}
            "total_files": 0,
            "last_file": None,              # last path indexed (for ticker UX)
            "last_event_at": None,
            "summary": None,                # final scan summary dict on done
            "error": None,                  # repr(exc) on error
            "trigger": None,                # 'manual' | 'agent' | 'wizard'
        }

    # ------------------------------------------------------------------
    # Producer API (LibraryScanner calls these)
    # ------------------------------------------------------------------

    def start_scan(self, *, categories: List[str], trigger: str) -> bool:
        """Mark the start of a scan. Returns False if a scan is already
        running (caller should skip rather than corrupt the state)."""
        now = _now_iso()
        with self._lock:
            if self._state["state"] == "running":
                return False
            self._state.update({
                "state": "running",
                "started_at": now,
                "finished_at": None,
                "current_category": None,
                "categories_total": list(categories),
                "categories_done": [],
                "files_per_category": {c: 0 for c in categories},
                "total_files": 0,
                "last_file": None,
                "last_event_at": now,
                "summary": None,
                "error": None,
                "trigger": trigger,
            })
        return True

    def category_started(self, category: str) -> None:
        with self._lock:
            self._state["current_category"] = category
            # Insert the category in case it wasn't pre-declared (e.g.
            # scanner discovered an extra root after start_scan).
            self._state["files_per_category"].setdefault(category, 0)
            if category not in self._state["categories_total"]:
                self._state["categories_total"].append(category)
            self._state["last_event_at"] = _now_iso()

    def file_indexed(self, category: str, file_path: str) -> None:
        with self._lock:
            counts = self._state["files_per_category"]
            counts[category] = counts.get(category, 0) + 1
            self._state["total_files"] += 1
            self._state["last_file"] = file_path
            self._state["last_event_at"] = _now_iso()

    def category_finished(self, category: str) -> None:
        with self._lock:
            if category not in self._state["categories_done"]:
                self._state["categories_done"].append(category)
            self._state["last_event_at"] = _now_iso()

    def finish_scan(self, *, summary: Optional[Dict[str, Any]] = None,
                    error: Optional[str] = None) -> None:
        now = _now_iso()
        with self._lock:
            self._state["state"] = "error" if error else "done"
            self._state["finished_at"] = now
            self._state["last_event_at"] = now
            self._state["current_category"] = None
            self._state["summary"] = summary
            self._state["error"] = error

    # ------------------------------------------------------------------
    # Consumer API (status endpoint reads this)
    # ------------------------------------------------------------------

    def snapshot(self) -> Dict[str, Any]:
        """Return a deep-ish copy safe to JSON-serialize."""
        with self._lock:
            s = dict(self._state)
            s["categories_total"] = list(s["categories_total"])
            s["categories_done"] = list(s["categories_done"])
            s["files_per_category"] = dict(s["files_per_category"])
            return s


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


# Module-level singleton. Same pattern as the other agents.
_singleton: Optional[ScanProgress] = None
_singleton_lock = threading.Lock()


def get() -> ScanProgress:
    global _singleton
    if _singleton is None:
        with _singleton_lock:
            if _singleton is None:
                _singleton = ScanProgress()
    return _singleton
