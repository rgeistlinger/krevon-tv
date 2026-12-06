"""Commercial Vault — data access layer.

Two tables, both created idempotently in ``__init__`` (same pattern as
``transcode_io.TranscodeIO``):

``commercial_meta`` — one row per commercial file, keyed by its absolute
  ``realpath`` (matches ``library_entries.realpath``). Carries the
  **decade** (the era-match key), how we learned it, and provenance
  (which source it came from). A commercial with no row, or a NULL
  ``decade``, is treated as "any era" by the scheduler.

``ingest_jobs`` — one row per requested sourcing job (mirrors
  ``transcode_jobs``' queued→running→done state machine). The ingest
  worker (Step 3) claims queued jobs, runs the matching source adapter
  (archive.org / youtube / split), and lands deduped, decade-tagged
  commercials in the commercials library root.

Decade is stored as a 4-digit decade int (1980, 1990, …). See
``commercial_era`` for how it's derived.
"""

from __future__ import annotations

import datetime
import logging
import threading
from typing import Any, Dict, List, Optional

from krevon.db_util import connect_db
from krevon.station_manager import StationManager
from krevon import commercial_era

_log = logging.getLogger("Krevon.commercial_io")

DEFAULT_DB_PATH = "runtime/krevon_fluid.db"

# Ingest job lifecycle — mirrors transcode_jobs.
VALID_JOB_STATES = ("queued", "running", "done", "failed", "cancelled")
# Source adapters the ingest worker knows how to run.
VALID_SOURCE_TYPES = ("archive", "youtube", "split")
# How a commercial's decade was determined (provenance of the era guess).
VALID_DECADE_SRC = ("year", "decade", "explicit", "manual", "unknown")

# Guards the "claim next queued ingest job" read+update window. The
# ingest worker is single-threaded, so contention is effectively nil;
# the lock just protects against a worker thread restarting mid-claim.
_claim_lock = threading.Lock()


def _now() -> str:
    """Local-time ISO timestamp (the server's own time zone). These
    are operator-facing job timestamps, not broadcast-timing values, so
    local time reads correctly in the portal without conversion."""
    return datetime.datetime.now().isoformat(timespec="seconds")


def _resolve_db_path(db_path: Optional[str]) -> str:
    """Same resolution transcode_io uses: master/standalone always use
    the canonical runtime DB; otherwise honor an explicit override."""
    if db_path is not None:
        return db_path
    try:
        conf = StationManager().server_conf or {}
        path = conf.get("master_db_path") or DEFAULT_DB_PATH
        if conf.get("role") in ("master", "standalone"):
            return DEFAULT_DB_PATH
        return path
    except Exception:
        return DEFAULT_DB_PATH


class CommercialIO:
    """Thin DAL over ``commercial_meta`` + ``ingest_jobs``."""

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = _resolve_db_path(db_path)
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        with connect_db(self.db_path) as cx:
            cx.execute("""
                CREATE TABLE IF NOT EXISTS commercial_meta (
                    realpath     TEXT PRIMARY KEY,
                    decade       INTEGER,
                    decade_src   TEXT,
                    source       TEXT,
                    source_ref   TEXT,
                    content_hash TEXT,
                    updated_at   TEXT NOT NULL
                )
            """)
            cx.execute("""
                CREATE INDEX IF NOT EXISTS idx_commercial_meta_decade
                    ON commercial_meta(decade)
            """)
            # Migration for installs created before content_hash existed.
            # MUST run before the content_hash index below — on an older
            # table the column doesn't exist yet and the index DDL would
            # throw, breaking CommercialIO construction entirely.
            cur = cx.execute("PRAGMA table_info(commercial_meta)")
            cols = {row[1] for row in cur.fetchall()}
            if "content_hash" not in cols:
                cx.execute("ALTER TABLE commercial_meta ADD COLUMN content_hash TEXT")
            # Soft-retire: excluded from NEW plan generation (catalog skips
            # it) but left on disk so existing baked plans keep playing it,
            # until a reference-check confirms nothing points at it.
            if "retired" not in cols:
                cx.execute("ALTER TABLE commercial_meta ADD COLUMN retired INTEGER NOT NULL DEFAULT 0")
            # Occasion = seasonal POOL name (christmas, halloween, …) or NULL
            # for a year-round ad. Feeds the Pool Calendar.
            if "occasion" not in cols:
                cx.execute("ALTER TABLE commercial_meta ADD COLUMN occasion TEXT")
            cx.execute("""
                CREATE INDEX IF NOT EXISTS idx_commercial_meta_chash
                    ON commercial_meta(content_hash) WHERE content_hash IS NOT NULL
            """)
            cx.execute("""
                CREATE TABLE IF NOT EXISTS ingest_jobs (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_type   TEXT NOT NULL,
                    source_ref    TEXT NOT NULL,
                    decade_hint   INTEGER,
                    state         TEXT NOT NULL DEFAULT 'queued',
                    progress_pct  REAL NOT NULL DEFAULT 0,
                    found_count   INTEGER NOT NULL DEFAULT 0,
                    added_count   INTEGER NOT NULL DEFAULT 0,
                    dup_count     INTEGER NOT NULL DEFAULT 0,
                    enqueued_at   TEXT NOT NULL,
                    started_at    TEXT,
                    finished_at   TEXT,
                    error         TEXT,
                    requested_by  TEXT
                )
            """)
            cx.execute("""
                CREATE INDEX IF NOT EXISTS idx_ingest_jobs_state
                    ON ingest_jobs(state, id)
            """)
            # Explicit cut points for a 'split' job (JSON list of seconds):
            # ads cut hard together have no fade/silence for the splitter
            # to find — the commercial health check knows where the next
            # one starts (2026-10-10).
            jcols = {r[1] for r in cx.execute("PRAGMA table_info(ingest_jobs)")}
            if "split_points" not in jcols:
                cx.execute("ALTER TABLE ingest_jobs ADD COLUMN split_points TEXT")
            cx.commit()

    # ------------------------------------------------------------------
    # commercial_meta
    # ------------------------------------------------------------------

    def upsert_meta(
        self,
        realpath: str,
        decade: Optional[int],
        decade_src: str,
        *,
        source: Optional[str] = None,
        source_ref: Optional[str] = None,
        content_hash: Optional[str] = None,
        occasion: Optional[str] = None,
    ) -> None:
        """Insert or update a commercial's era row. ``decade`` may be
        None (unknown → any-era wildcard). COALESCE keeps an existing
        source/ref/hash/occasion when the caller doesn't supply one (e.g. a
        filename re-tag shouldn't wipe ingest provenance or a manual
        occasion)."""
        with connect_db(self.db_path) as cx:
            cx.execute(
                """INSERT INTO commercial_meta
                       (realpath, decade, decade_src, source, source_ref,
                        content_hash, occasion, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(realpath) DO UPDATE SET
                       decade=excluded.decade,
                       decade_src=excluded.decade_src,
                       source=COALESCE(excluded.source, commercial_meta.source),
                       source_ref=COALESCE(excluded.source_ref, commercial_meta.source_ref),
                       content_hash=COALESCE(excluded.content_hash, commercial_meta.content_hash),
                       occasion=COALESCE(excluded.occasion, commercial_meta.occasion),
                       updated_at=excluded.updated_at""",
                (realpath, decade, decade_src, source, source_ref, content_hash,
                 occasion, _now()),
            )
            cx.commit()

    def content_hash_exists(self, content_hash: str) -> bool:
        """Dedup check — has any commercial already landed with this
        content fingerprint? Used by the ingest landing pipeline to
        skip cross-source duplicates."""
        if not content_hash:
            return False
        with connect_db(self.db_path) as cx:
            cur = cx.execute(
                "SELECT 1 FROM commercial_meta WHERE content_hash=? LIMIT 1",
                (content_hash,))
            return cur.fetchone() is not None

    def landing_dir(self) -> Optional[str]:
        """Resolve the directory new commercials should land in: the
        common parent of the existing commercial library_entries (robust
        against config/realpath case drift like commercials vs
        Commercials). Falls back to the configured commercials root."""
        import os
        # Prefer the configured commercials root — authoritative.
        try:
            roots = (StationManager().server_conf or {}).get("library_roots") or {}
            cfg_root = roots.get("commercials")
        except Exception:
            cfg_root = None
        if cfg_root and os.path.isdir(cfg_root):
            return cfg_root
        # Else derive from a ROOT-LEVEL commercial (derived_tag IS NULL) so
        # dirname() is the commercials root, NOT a subfolder pool like
        # /Commercials/80s/ (which would mis-route new ingests' derived_tag).
        with connect_db(self.db_path) as cx:
            cur = cx.execute(
                "SELECT realpath FROM library_entries "
                "WHERE category='commercials' AND derived_tag IS NULL "
                "AND realpath IS NOT NULL LIMIT 1")
            row = cur.fetchone()
        if row and row[0]:
            return os.path.dirname(row[0])
        return cfg_root  # last resort (may be None)

    def set_decade_manual(self, realpath: str, decade: Optional[int]) -> None:
        """Operator override from the portal. Marks decade_src='manual'
        so a later automatic re-scan won't clobber a human decision."""
        self.upsert_meta(realpath, decade, "manual")

    # ------------------------------------------------------------------
    # Occasion (seasonal pool) tagging
    # ------------------------------------------------------------------

    def set_occasion(self, realpath: str, occasion: Optional[str]) -> None:
        """Set (or clear, with None) a commercial's occasion/pool. Direct
        UPDATE so None genuinely clears it (upsert_meta's COALESCE can't)."""
        with connect_db(self.db_path) as cx:
            cx.execute(
                "INSERT INTO commercial_meta (realpath, decade, decade_src, updated_at) "
                "VALUES (?, NULL, 'manual', ?) ON CONFLICT(realpath) DO NOTHING",
                (realpath, _now()))
            cx.execute(
                "UPDATE commercial_meta SET occasion=?, updated_at=? WHERE realpath=?",
                (occasion or None, _now(), realpath))
            cx.commit()

    def decade_map(self) -> Dict[str, int]:
        """{realpath: decade} for every commercial that HAS a decade tagged —
        loaded once per catalog build for era-matched insertion. Realpaths with
        NULL decade are omitted (the picker treats them as 'any era' wildcards)."""
        with connect_db(self.db_path) as cx:
            cur = cx.execute(
                "SELECT realpath, decade FROM commercial_meta WHERE decade IS NOT NULL")
            return {r[0]: int(r[1]) for r in cur.fetchall()
                    if r[0] is not None and r[1] is not None}

    def occasion_map(self) -> Dict[str, str]:
        """{realpath: occasion} for every occasion-tagged commercial —
        loaded once per catalog build to route them into seasonal pools
        (and out of the year-round default)."""
        with connect_db(self.db_path) as cx:
            cur = cx.execute(
                "SELECT realpath, occasion FROM commercial_meta WHERE occasion IS NOT NULL")
            return {r[0]: r[1] for r in cur.fetchall()}

    def occasion_counts(self) -> Dict[str, int]:
        """Per-occasion counts across the real pool (for bucket health)."""
        with connect_db(self.db_path) as cx:
            cur = cx.execute(
                "SELECT cm.occasion, COUNT(*) FROM library_entries le "
                "JOIN commercial_meta cm ON cm.realpath=le.realpath "
                "WHERE le.category='commercials' AND cm.occasion IS NOT NULL "
                "GROUP BY cm.occasion")
            return {r[0]: r[1] for r in cur.fetchall()}

    def occasion_decade_counts(self) -> Dict[str, Dict[str, int]]:
        """Per-occasion counts BROKEN DOWN by decade (for the dashboard's
        seasonal era-spread). Returns {occasion: {decade_str: n}} where the
        decade key is ``unknown`` for untagged-era ads — e.g.
        {"christmas": {"1980s": 101, "unknown": 1}}. Same pool/filter as
        ``occasion_counts`` so the per-occasion sub-counts sum to its total."""
        with connect_db(self.db_path) as cx:
            cur = cx.execute(
                "SELECT cm.occasion, cm.decade, COUNT(*) FROM library_entries le "
                "JOIN commercial_meta cm ON cm.realpath=le.realpath "
                "WHERE le.category='commercials' AND cm.occasion IS NOT NULL "
                "GROUP BY cm.occasion, cm.decade")
            out: Dict[str, Dict[str, int]] = {}
            for occ, decade, n in cur.fetchall():
                key = "unknown" if decade is None else str(int(decade))
                out.setdefault(occ, {})[key] = n
        return out

    # ------------------------------------------------------------------
    # Soft-retire lifecycle
    # ------------------------------------------------------------------

    def set_retired(self, realpath: str, retired: bool = True) -> None:
        """Mark a commercial retired (excluded from NEW plan generation).
        Upserts a row if none exists yet (a comp may have no meta row)."""
        with connect_db(self.db_path) as cx:
            cx.execute(
                """INSERT INTO commercial_meta (realpath, decade, decade_src, retired, updated_at)
                   VALUES (?, NULL, 'manual', ?, ?)
                   ON CONFLICT(realpath) DO UPDATE SET retired=excluded.retired, updated_at=excluded.updated_at""",
                (realpath, 1 if retired else 0, _now()))
            cx.commit()

    def retired_realpaths(self) -> set:
        """Set of retired commercial realpaths — loaded once per catalog
        build to skip them during plan generation."""
        with connect_db(self.db_path) as cx:
            cur = cx.execute("SELECT realpath FROM commercial_meta WHERE retired=1")
            return {r[0] for r in cur.fetchall()}

    def plan_reference_count(self, realpath: str) -> int:
        """How many scheduled blocks still reference this file in their
        baked plan_json. Match on basename (robust to path-format drift in
        the stored plan; biased toward 'still referenced' = safe, since we
        only delete at zero). Returns -1 if liquid_blocks doesn't exist."""
        import os
        base = os.path.basename(realpath or "")
        if not base:
            return 0
        with connect_db(self.db_path) as cx:
            try:
                cur = cx.execute(
                    "SELECT COUNT(*) FROM liquid_blocks WHERE plan_json LIKE ?",
                    (f"%{base}%",))
                return int(cur.fetchone()[0])
            except Exception:
                return -1

    def list_retired(self) -> List[Dict[str, Any]]:
        with connect_db(self.db_path) as cx:
            cur = cx.execute(
                "SELECT realpath, decade FROM commercial_meta WHERE retired=1")
            return [{"realpath": r[0], "decade": r[1]} for r in cur.fetchall()]

    def delete_meta(self, realpath: str) -> None:
        with connect_db(self.db_path) as cx:
            cx.execute("DELETE FROM commercial_meta WHERE realpath=?", (realpath,))
            cx.commit()

    def delete_library_entry(self, realpath: str) -> None:
        """Remove a culled commercial's library_entries row so it's out of
        the rotation pool immediately (called after the file is quarantined
        — the row would otherwise dangle at a missing path)."""
        with connect_db(self.db_path) as cx:
            cx.execute(
                "DELETE FROM library_entries WHERE category='commercials' AND realpath=?",
                (realpath,))
            cx.commit()

    def get_meta(self, realpath: str) -> Optional[Dict[str, Any]]:
        with connect_db(self.db_path) as cx:
            cur = cx.execute(
                "SELECT realpath, decade, decade_src, source, source_ref, updated_at "
                "FROM commercial_meta WHERE realpath=?", (realpath,))
            row = cur.fetchone()
        if not row:
            return None
        return {
            "realpath": row[0], "decade": row[1], "decade_src": row[2],
            "source": row[3], "source_ref": row[4], "updated_at": row[5],
        }

    def is_commercial_realpath(self, realpath: str) -> bool:
        """True if this path is a real commercial library entry — gate for
        serving/culling so an arbitrary file can't be reached."""
        with connect_db(self.db_path) as cx:
            cur = cx.execute(
                "SELECT 1 FROM library_entries WHERE category='commercials' AND realpath=? LIMIT 1",
                (realpath,))
            return cur.fetchone() is not None

    def list_commercials(self, *, decade=None, occasion=None, limit: int = 60,
                         offset: int = 0, q: Optional[str] = None) -> Dict[str, Any]:
        """Browse the commercial pool. ``occasion`` (a pool name) filters to
        that seasonal pool. Otherwise ``decade`` = a 4-digit decade int, the
        string 'unknown' (no decade), or None (all). ``q`` searches what the
        ad SAYS (its transcript) and its filename — most of the vault is
        named after the reel it came from (2026-10-10: there was no easy
        way to tell which clips held the ads to remove). LEFT JOIN so
        untagged commercials still
        appear. Returns {items, total}; each item carries ``said``, the
        start of its dialogue."""
        where = "le.category='commercials'"
        params: List[Any] = []
        said = _said_texts(self.db_path)
        named = _ad_names(self.db_path)
        if q and q.strip():
            needle = " ".join(q.lower().split())
            hits = [rp for rp in set(said) | set(named)
                    if needle in (said.get(rp) or "").lower()
                    or needle in (named.get(rp) or "").lower()]
            where += (" AND (lower(le.realpath) LIKE ? OR le.realpath IN (%s))"
                      % ",".join("?" * len(hits)) if hits
                      else " AND lower(le.realpath) LIKE ?")
            params.append("%" + needle + "%")
            params.extend(hits)
        if occasion:
            where += " AND cm.occasion = ?"
            params.append(occasion)
        elif decade == "unknown":
            where += " AND cm.decade IS NULL"
        elif decade is not None:
            where += " AND cm.decade = ?"
            params.append(int(decade))
        with connect_db(self.db_path) as cx:
            cur = cx.execute(
                f"SELECT COUNT(*) FROM library_entries le "
                f"LEFT JOIN commercial_meta cm ON cm.realpath=le.realpath WHERE {where}",
                params)
            total = int(cur.fetchone()[0])
            cur = cx.execute(
                f"""SELECT le.realpath, cm.decade, cm.source, COALESCE(cm.retired,0), cm.occasion
                    FROM library_entries le
                    LEFT JOIN commercial_meta cm ON cm.realpath=le.realpath
                    WHERE {where}
                    ORDER BY le.realpath LIMIT ? OFFSET ?""",
                (*params, int(limit), int(offset)))
            import os
            items = [{
                "realpath": r[0], "name": os.path.basename(r[0]),
                "decade": r[1], "source": r[2], "retired": bool(r[3]),
                "occasion": r[4],
                "said": (said.get(r[0]) or "")[:160],
                "ad_name": named.get(r[0]),
            } for r in cur.fetchall()]
        return {"items": items, "total": total}

    def decade_counts(self) -> Dict[str, int]:
        """Bucket-health: YEAR-ROUND commercials per decade. Counts the real
        pool (library_entries category='commercials') but EXCLUDES occasion-
        tagged (seasonal) ads — those are December-only etc. and are counted
        separately by ``occasion_counts``, so the decade buckets reflect what
        actually airs year-round. Untagged ads fold into ``unknown``; stale
        meta orphans are excluded. decade-sum + occasion-sum = the Browse
        total. Keys are strings so ``unknown`` coexists with numeric decades."""
        with connect_db(self.db_path) as cx:
            cur = cx.execute(
                "SELECT cm.decade, COUNT(*) "
                "FROM library_entries le "
                "LEFT JOIN commercial_meta cm ON cm.realpath = le.realpath "
                "WHERE le.category='commercials' AND cm.occasion IS NULL "
                "GROUP BY cm.decade")
            out: Dict[str, int] = {}
            for decade, n in cur.fetchall():
                out["unknown" if decade is None else str(int(decade))] = n
        return out

    # ------------------------------------------------------------------
    # Backfill — tag the existing commercial library from filenames
    # ------------------------------------------------------------------

    def backfill_from_library(self, *, overwrite_manual: bool = False) -> Dict[str, Any]:
        """Walk every ``category='commercials'`` row in library_entries,
        parse a decade from the filename, and upsert commercial_meta.

        Skips rows already tagged ``decade_src='manual'`` unless
        ``overwrite_manual`` — a human override should survive a re-run.
        Returns a summary suitable for logging / the API response.
        """
        # Existing manual overrides we must not stomp.
        manual: set = set()
        already_occ: set = set()
        with connect_db(self.db_path) as cx:
            cur = cx.execute(
                "SELECT realpath FROM commercial_meta WHERE decade_src='manual'")
            manual = {r[0] for r in cur.fetchall()}
            # Already-tagged occasions — don't re-detect/clobber them.
            cur = cx.execute(
                "SELECT realpath FROM commercial_meta WHERE occasion IS NOT NULL")
            already_occ = {r[0] for r in cur.fetchall()}
            cur = cx.execute(
                "SELECT realpath FROM library_entries WHERE category='commercials'")
            realpaths = [r[0] for r in cur.fetchall()]

        summary = {
            "total": len(realpaths), "tagged_year": 0, "tagged_decade": 0,
            "unknown": 0, "skipped_manual": 0, "by_decade": {}, "tagged_occasion": 0,
        }
        # One idle connection held across the loop. upsert_meta() opens,
        # writes and closes its own connection per commercial; whenever
        # that is the only connection open, the close makes SQLite fold
        # the write-ahead log into the database and sync it (~50 ms a row
        # on the master's disks - minutes for a few thousand ads). The
        # read connection above used to linger and hide this; it closes
        # with its block now (see db_util).
        keep_open = connect_db(self.db_path)
        for rp in realpaths:
            if rp in manual and not overwrite_manual:
                summary["skipped_manual"] += 1
                continue
            decade, how = commercial_era.decade_from_name(rp)
            # Auto-detect occasion ONLY for not-yet-tagged ones (COALESCE in
            # upsert keeps an existing/manual occasion when we pass None).
            occ = None
            if rp not in already_occ:
                occ = commercial_era.occasion_from_name(rp)
                if occ:
                    summary["tagged_occasion"] += 1
            # source=None → COALESCE preserves real provenance (archive/
            # youtube/split); a re-tag must not relabel a pulled ad "local".
            self.upsert_meta(rp, decade, how or "unknown", source=None, occasion=occ)
            if how == "year":
                summary["tagged_year"] += 1
            elif how == "decade":
                summary["tagged_decade"] += 1
            else:
                summary["unknown"] += 1
            if decade is not None:
                key = str(decade)
                summary["by_decade"][key] = summary["by_decade"].get(key, 0) + 1
        keep_open.close()
        # Prune stale meta orphans — rows whose file is no longer a library
        # commercial (e.g. removed outside the vault). Keeps commercial_meta
        # in sync with the real pool so the counts stay honest.
        with connect_db(self.db_path) as cx:
            cur = cx.execute(
                "DELETE FROM commercial_meta WHERE realpath NOT IN "
                "(SELECT realpath FROM library_entries WHERE category='commercials')")
            summary["pruned_orphans"] = cur.rowcount or 0
            cx.commit()
        _log.info("commercial backfill: %s", summary)
        return summary

    # ------------------------------------------------------------------
    # ingest_jobs (used by the Step 3 worker; minimal surface for now)
    # ------------------------------------------------------------------

    def enqueue_ingest(
        self,
        source_type: str,
        source_ref: str,
        *,
        decade_hint: Optional[int] = None,
        requested_by: Optional[str] = None,
        split_points: Optional[List[float]] = None,
    ) -> int:
        if source_type not in VALID_SOURCE_TYPES:
            raise ValueError(f"invalid source_type: {source_type!r}")
        import json as _json
        with connect_db(self.db_path) as cx:
            cur = cx.execute(
                """INSERT INTO ingest_jobs
                       (source_type, source_ref, decade_hint, state, enqueued_at,
                        requested_by, split_points)
                   VALUES (?, ?, ?, 'queued', ?, ?, ?)""",
                (source_type, source_ref, decade_hint, _now(), requested_by,
                 _json.dumps(split_points) if split_points else None))
            cx.commit()
            return int(cur.lastrowid)

    def list_jobs(self, *, limit: int = 50) -> List[Dict[str, Any]]:
        with connect_db(self.db_path) as cx:
            cur = cx.execute(
                """SELECT id, source_type, source_ref, decade_hint, state,
                          progress_pct, found_count, added_count, dup_count,
                          enqueued_at, started_at, finished_at, error
                   FROM ingest_jobs ORDER BY id DESC LIMIT ?""", (int(limit),))
            cols = [c[0] for c in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]

    def delete_job(self, job_id: int) -> None:
        """Remove an ingest job row (history cleanup). Staging cleanup is
        the caller's job (discard_staged)."""
        with connect_db(self.db_path) as cx:
            cx.execute("DELETE FROM ingest_jobs WHERE id=?", (int(job_id),))
            cx.commit()

    def get_job(self, job_id: int) -> Optional[Dict[str, Any]]:
        with connect_db(self.db_path) as cx:
            cur = cx.execute("SELECT * FROM ingest_jobs WHERE id=?", (int(job_id),))
            row = cur.fetchone()
            if not row:
                return None
            cols = [c[0] for c in cur.description]
            return dict(zip(cols, row))

    def reset_stale_running(self) -> int:
        """On worker startup, fail any job stuck in 'running' from a
        prior process (a download can't survive a master restart). Returns
        how many were reset. Mirrors TranscodeIO.reset_stale_running."""
        with connect_db(self.db_path) as cx:
            cur = cx.execute(
                "UPDATE ingest_jobs SET state='failed', finished_at=?, "
                "error=COALESCE(error,'interrupted by master restart') "
                "WHERE state='running'", (_now(),))
            cx.commit()
            return cur.rowcount or 0

    def claim_next_ingest_job(self) -> Optional[Dict[str, Any]]:
        """Atomically pop the oldest queued job → 'running'. Returns the
        claimed job dict, or None if the queue is empty."""
        with _claim_lock:
            with connect_db(self.db_path) as cx:
                cur = cx.execute(
                    "SELECT id FROM ingest_jobs WHERE state='queued' ORDER BY id LIMIT 1")
                row = cur.fetchone()
                if not row:
                    return None
                job_id = int(row[0])
                cx.execute(
                    "UPDATE ingest_jobs SET state='running', started_at=? WHERE id=?",
                    (_now(), job_id))
                cx.commit()
        return self.get_job(job_id)

    def update_job(self, job_id: int, **fields: Any) -> None:
        """Patch progress/count columns on a running job."""
        allowed = {"progress_pct", "found_count", "added_count", "dup_count", "error"}
        sets = {k: v for k, v in fields.items() if k in allowed}
        if not sets:
            return
        cols = ", ".join(f"{k}=?" for k in sets)
        with connect_db(self.db_path) as cx:
            cx.execute(f"UPDATE ingest_jobs SET {cols} WHERE id=?",
                       (*sets.values(), int(job_id)))
            cx.commit()

    def finish_job(self, job_id: int, state: str, *, error: Optional[str] = None) -> None:
        """Terminal transition: done / failed / cancelled."""
        if state not in VALID_JOB_STATES:
            raise ValueError(f"invalid state: {state!r}")
        with connect_db(self.db_path) as cx:
            cx.execute(
                "UPDATE ingest_jobs SET state=?, finished_at=?, "
                "error=COALESCE(?, error), progress_pct=100 WHERE id=?",
                (state, _now(), error, int(job_id)))
            cx.commit()


# What each commercial says, from its transcript (one line).
# Cached per transcript file (path → (mtime, text)) so a search re-reads
# only what changed — ~1,300 small files.
_SAID_CACHE: Dict[str, Any] = {}


def _said_texts(db_path: str) -> Dict[str, str]:
    import json as _json
    import os as _os
    out: Dict[str, str] = {}
    try:
        with connect_db(db_path) as cx:
            rows = cx.execute(
                "SELECT t.path, t.json_path FROM transcripts_index t JOIN "
                "library_entries le ON le.realpath = t.path WHERE "
                "le.category = 'commercials' AND t.status = 'ok' AND "
                "t.json_path IS NOT NULL").fetchall()
    except Exception:  # noqa: BLE001 — no transcripts table yet
        return out
    for rp, jp in rows:
        try:
            mt = _os.path.getmtime(jp)
        except OSError:
            continue
        hit = _SAID_CACHE.get(jp)
        if hit is None or hit[0] != mt:
            try:
                with open(jp) as fh:
                    d = _json.load(fh)
                segs = d.get("segments", []) if isinstance(d, dict) else d
                text = " ".join(" ".join(str(s.get("text", "")).split())
                                for s in segs).strip()
            except (OSError, ValueError):
                continue
            hit = (mt, text)
            _SAID_CACHE[jp] = hit
        out[rp] = hit[1]
    return out


def _ad_names(db_path: str) -> Dict[str, str]:
    """What each commercial is (commercial_names: brand — product, read
    from its transcript), for the page and the search."""
    try:
        with connect_db(db_path) as cx:
            return {rp: n for rp, n in cx.execute(
                "SELECT realpath, name FROM commercial_names "
                "WHERE name IS NOT NULL")}
    except Exception:  # noqa: BLE001 — table not there yet
        return {}
