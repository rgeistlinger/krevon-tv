"""Chapter-derivation progress publisher.

Mirror of ``scan_progress`` for the chapter-detection background
worker. Single thread-safe singleton holding the state of the
currently-running (or last-run) derivation pass.

Consumed by:

  * GET /library/chapters/detect/status — poll endpoint for the
    library admin page's "Detecting chapters…" progress widget.

Design choices match scan_progress:

  * In-memory only. A container restart cancels the pass anyway;
    persistence has no value.
  * Single active pass at a time. If a manual /detect call comes in
    while the auto-on-scan worker is grinding, the second start
    silently coalesces — first writer wins to avoid corrupting state.
    The caller checks ``start_pass`` return value and decides whether
    to skip.
  * No pre-counted total. We learn the total by enumerating the
    candidate file list at start time, then publish per-file ticks.
"""

from __future__ import annotations

import datetime
import threading
from typing import Any, Dict, List, Optional


class ChapterProgress:
    """Thread-safe progress state for the active or last detection pass."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: Dict[str, Any] = {
            "state": "idle",                # idle | running | done | error
            "started_at": None,             # ISO8601
            "finished_at": None,
            "trigger": None,                # 'auto' | 'manual' | 'manual_force'
            "total_files": 0,               # planned at start_pass()
            "processed": 0,
            "with_chapters": 0,             # files where we found something
            "empty": 0,                     # ran but found nothing
            "errors": 0,
            "current_file": None,
            "last_file": None,
            "last_event_at": None,
            "summary": None,
            "error": None,
            "cancel_requested": False,      # operator-initiated cancel flag
            "cancelled": False,             # set in finish state when honored
        }

    # ------------------------------------------------------------------
    # Producer API
    # ------------------------------------------------------------------

    def start_pass(self, *, total_files: int, trigger: str) -> bool:
        """Mark the start of a derivation pass. Returns False if a pass
        is already running (caller should skip)."""
        now = _now_iso()
        with self._lock:
            if self._state["state"] == "running":
                return False
            self._state.update({
                "state": "running",
                "started_at": now,
                "finished_at": None,
                "trigger": trigger,
                "total_files": int(total_files),
                "processed": 0,
                "with_chapters": 0,
                "empty": 0,
                "errors": 0,
                "current_file": None,
                "last_file": None,
                "last_event_at": now,
                "summary": None,
                "error": None,
                "cancel_requested": False,
                "cancelled": False,
            })
        return True

    def set_total_files(self, total: int) -> None:
        """Update the total-files count for the active pass. Used by
        the worker to overwrite the placeholder 0 set when the pass
        was started from the API handler before candidate enumeration
        had run."""
        with self._lock:
            if self._state["state"] == "running":
                self._state["total_files"] = int(total)
                self._state["last_event_at"] = _now_iso()

    def request_cancel(self) -> bool:
        """Operator-initiated cancel. Sets the cancel flag and lets the
        worker exit cleanly between files. Returns True if a cancel
        was meaningful (a pass was actively running), False otherwise.
        """
        with self._lock:
            if self._state["state"] != "running":
                return False
            self._state["cancel_requested"] = True
            self._state["last_event_at"] = _now_iso()
            return True

    def is_cancel_requested(self) -> bool:
        """Worker-side check, called between files."""
        with self._lock:
            return bool(self._state.get("cancel_requested"))

    def file_started(self, path: str) -> None:
        with self._lock:
            self._state["current_file"] = path
            self._state["last_event_at"] = _now_iso()

    def file_finished(self, path: str, *, found: bool) -> None:
        with self._lock:
            self._state["processed"] += 1
            if found:
                self._state["with_chapters"] += 1
            else:
                self._state["empty"] += 1
            self._state["last_file"] = path
            self._state["current_file"] = None
            self._state["last_event_at"] = _now_iso()

    def file_errored(self, path: str, err: str) -> None:
        with self._lock:
            self._state["processed"] += 1
            self._state["errors"] += 1
            self._state["last_file"] = path
            self._state["current_file"] = None
            self._state["last_event_at"] = _now_iso()
            # Don't overwrite a fatal pass-level error with per-file errors
            if not self._state["error"]:
                self._state["error"] = "{}: {}".format(path, err)

    def finish_pass(
        self, *, summary: Optional[Dict[str, Any]] = None,
        error: Optional[str] = None,
    ) -> None:
        now = _now_iso()
        with self._lock:
            self._state["state"] = "error" if error else "done"
            self._state["finished_at"] = now
            self._state["last_event_at"] = now
            self._state["current_file"] = None
            # Promote the cancel-requested flag into a sticky "cancelled"
            # so the UI can render "Cancelled at file N" on the final
            # snapshot. Clear cancel_requested either way so a future
            # pass starts clean.
            if self._state.get("cancel_requested"):
                self._state["cancelled"] = True
            self._state["cancel_requested"] = False
            if summary is not None:
                self._state["summary"] = summary
            if error is not None:
                self._state["error"] = error

    # ------------------------------------------------------------------
    # Consumer API
    # ------------------------------------------------------------------

    def snapshot(self) -> Dict[str, Any]:
        """Return a JSON-safe copy of the current state."""
        with self._lock:
            return dict(self._state)


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


# Module-level singleton, same pattern as scan_progress.
_singleton: Optional[ChapterProgress] = None
_singleton_lock = threading.Lock()


def get() -> ChapterProgress:
    global _singleton
    if _singleton is None:
        with _singleton_lock:
            if _singleton is None:
                _singleton = ChapterProgress()
    return _singleton
