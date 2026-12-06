"""Library-enrichment progress publisher.

Single-process, thread-safe singleton that `library_enrich.enrich_library`
publishes incremental progress to during a run. Consumed by:

  * GET /library/enrich/status — poll endpoint for the wizard's
    post-submit screen and the library admin page's "Enrich
    Metadata" action.

Mirrors `scan_progress.py`'s shape (singleton + lock + snapshot
API) but adapted for enrichment's counters: per-row examined/
enriched/unchanged/errors instead of per-category file counts.

Design choices:
  * In-memory only. Same rationale as scan_progress.
  * Single active job at a time. `start()` returns False if a job
    is already running — caller (the endpoint) decides whether to
    skip or 409.
  * Per-row tick at fine granularity. TMDB enrichment is naturally
    rate-limited (~4 req/s) so publish overhead is irrelevant
    compared to network latency.

Spec: backlog/scan_enrichment.md Layer 2.
"""

from __future__ import annotations

import datetime
import threading
from typing import Any, Dict, List, Optional


class EnrichProgress:
    """Thread-safe progress state for the active or last library
    enrichment run."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: Dict[str, Any] = {
            "state": "idle",            # idle | running | done | error
            "started_at": None,         # ISO8601
            "finished_at": None,
            # Input parameters (echoed back so the UI can label the run).
            "category": None,
            "derived_tag": None,
            "limit": None,
            # Counters.
            "total_examined": 0,        # known at start = rows.length
            "processed": 0,             # increments per row
            "enriched": 0,
            "unchanged": 0,
            "errors": 0,
            "current_entry": None,      # last row's display title for ticker
            "last_event_at": None,
            # Final summary dict (matches library_enrich.enrich_library
            # return shape). Populated on `finish_run`.
            "summary": None,
            "error": None,              # repr(exc) on error
            "trigger": None,            # 'manual' | 'agent' | 'wizard'
        }

    # ------------------------------------------------------------------
    # Producer API (library_enrich calls these)
    # ------------------------------------------------------------------

    def start_run(
        self,
        *,
        total: int,
        category: Optional[str] = None,
        derived_tag: Optional[str] = None,
        limit: Optional[int] = None,
        trigger: str = "manual",
    ) -> bool:
        """Mark the start of an enrichment run. Returns False if a run
        is already in progress (caller should skip rather than corrupt
        the state)."""
        now = _now_iso()
        with self._lock:
            if self._state["state"] == "running":
                return False
            self._state.update({
                "state": "running",
                "started_at": now,
                "finished_at": None,
                "category": category,
                "derived_tag": derived_tag,
                "limit": limit,
                "total_examined": int(total),
                "processed": 0,
                "enriched": 0,
                "unchanged": 0,
                "errors": 0,
                "current_entry": None,
                "last_event_at": now,
                "summary": None,
                "error": None,
                "trigger": trigger,
            })
        return True

    def row_processed(
        self,
        *,
        entry_title: Optional[str] = None,
        outcome: str = "unchanged",
    ) -> None:
        """One row's enrichment done. `outcome` ∈
        {'enriched', 'unchanged', 'error'} keeps the per-category
        counters in sync."""
        with self._lock:
            self._state["processed"] += 1
            if entry_title:
                self._state["current_entry"] = entry_title
            if outcome == "enriched":
                self._state["enriched"] += 1
            elif outcome == "error":
                self._state["errors"] += 1
            else:
                self._state["unchanged"] += 1
            self._state["last_event_at"] = _now_iso()

    def finish_run(
        self,
        *,
        summary: Optional[Dict[str, Any]] = None,
        error: Optional[str] = None,
    ) -> None:
        now = _now_iso()
        with self._lock:
            self._state["state"] = "error" if error else "done"
            self._state["finished_at"] = now
            self._state["last_event_at"] = now
            self._state["summary"] = summary
            self._state["error"] = error

    # ------------------------------------------------------------------
    # Consumer API (status endpoint reads this)
    # ------------------------------------------------------------------

    def snapshot(self) -> Dict[str, Any]:
        """Return a JSON-serializable copy of the current state."""
        with self._lock:
            return dict(self._state)


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


# Module-level singleton. Same pattern as scan_progress.
_singleton: Optional[EnrichProgress] = None
_singleton_lock = threading.Lock()


def get() -> EnrichProgress:
    global _singleton
    if _singleton is None:
        with _singleton_lock:
            if _singleton is None:
                _singleton = EnrichProgress()
    return _singleton
