"""
PPV Credit System — weekly movie rental budget for PPV playback.

Each week (ISO week starting Monday) the user gets an allowance of
credits. Starting a PPV movie costs 1 credit, unless the user has
already rented it this week (a re-watch is free). Credits do not roll
over; each Monday the counter resets to the config-driven allowance.

A 10-minute grace period (configurable) auto-refunds the credit if the
user bails before that threshold. An admin can grant bonus credits via
a PIN-gated web portal action.

All state lives in two SQLite tables in the existing runtime DB:
  - ppv_purchases: one row per purchase attempt
  - ppv_bonuses:   admin-granted extras per week

The module is pure data access + week math; the HTTP layer in
krevon/server/api/ppv.py wraps these calls.
"""

from __future__ import annotations

import datetime
import logging
import sqlite3
import threading
from typing import Optional, List, Dict, Any

import requests

from krevon.db_util import connect_db
from krevon.station_manager import StationManager

_log = logging.getLogger("Krevon.ppv_credits")

# Defaults — the actual values come from main_config.json via
# StationManager().server_conf. These are fallbacks for brand-new
# installs that haven't set the keys yet.
DEFAULT_CREDITS_PER_WEEK = 5
DEFAULT_GRACE_SECONDS = 600  # 10 minutes
# A rental started late Sunday is still "rented" for this long after the
# Monday reset — re-tuning to it at 00:05 doesn't charge a second credit.
RENTAL_CARRYOVER = datetime.timedelta(hours=6)
# When this process started: an "open" rental marker left by an earlier
# run means the player died mid-movie (see note_playback_started).
_PROCESS_STARTED = datetime.datetime.now()
_pending_lock = threading.Lock()

# Module-level requests.Session — keeps a connection pool alive
# across calls so player→master forwards don't pay TCP/TLS handshake
# cost on every read. Hot paths like is_rented and rented_filenames
# can fire several times per page render. Session is thread-safe for
# basic GET/POST usage in requests >=2.18.
_session = requests.Session()

# Module-level table-init flag. PPVCreditIO() used to call _init_tables
# on every instantiation (which the API layer does per-request), running
# five CREATE TABLE IF NOT EXISTS + CREATE INDEX IF NOT EXISTS round
# trips and briefly acquiring the DB lock each time. Lifting this to a
# module-level guard means we run it at most once per process per
# db_path, with thread-safe init via the lock below.
_tables_initialized: set = set()
_init_lock = threading.Lock()


class InsufficientCredits(Exception):
    """Raised by try_purchase when the user is out of credits for the week."""


class MasterUnreachable(Exception):
    """Raised when a player→master forward fails for network reasons.

    Distinct from InsufficientCredits so the HTTP layer can return a
    503 (service unavailable) instead of a 402 (payment required) —
    a network blip should not look like an out-of-credits message to
    the user. Callers that want graceful degradation can catch this
    explicitly and fall back to local data.
    """


class PPVCreditIO:
    """Credit ledger state + business logic for one pool.

    Two pools share this class via the `ledger` parameter:
      - ledger='ppv'  → ppv_purchases / ppv_bonuses / ppv_pending_finalizes
      - ledger='game' → game_purchases / game_bonuses / game_pending_finalizes

    Class name kept as PPVCreditIO for back-compat (PPVCreditIO()
    defaults to ppv pool); use GameCreditIO subclass below for the
    games pool. Design decision 2026-04-25: PPV and Game credits are
    different products and must NOT share a balance.

    Forward path keys off ledger so each pool routes to its own
    /ppv/credits/* or /games/credits/* endpoint family.
    """

    def __init__(self, ledger: str = "ppv"):
        self.ledger = ledger
        self.db_path = StationManager().server_conf.get("db_path", "runtime/krevon_fluid.db")
        # Per-ledger init guard.
        init_key = f"{self.db_path}::{self.ledger}"
        if init_key not in _tables_initialized:
            with _init_lock:
                if init_key not in _tables_initialized:
                    self._init_tables()
                    _tables_initialized.add(init_key)

    # ---- Per-ledger naming helpers ----
    @property
    def t_purchases(self) -> str:        return f"{self.ledger}_purchases"
    @property
    def t_bonuses(self) -> str:          return f"{self.ledger}_bonuses"
    @property
    def t_pending(self) -> str:          return f"{self.ledger}_pending_finalizes"
    @property
    def cfg_weekly_allowance(self) -> str:
        # Back-compat: PPV pool's original config key is
        # 'ppv_credits_per_week' (not 'ppv_weekly_allowance').
        # Game pool uses the new uniform 'game_weekly_allowance' name.
        return "ppv_credits_per_week" if self.ledger == "ppv" else f"{self.ledger}_weekly_allowance"
    @property
    def cfg_refund_grace(self) -> str:        return f"{self.ledger}_refund_grace_seconds"
    @property
    def cfg_credits_enabled(self) -> str:     return f"{self.ledger}_credits_enabled"
    @property
    def api_prefix(self) -> str:
        # PPV → /ppv/credits/*, games → /games/credits/*.
        return "ppv" if self.ledger == "ppv" else "games"
    @property
    def _default_base_allowance(self) -> int:
        # Per-ledger fallback when *_weekly_allowance config key isn't
        # set. Games default 10/week (vs PPV's 5) per the 2026-04-25
        # decision — games are cheaper per-experience.
        return 10 if self.ledger == "game" else DEFAULT_CREDITS_PER_WEEK

    # ------------------------------------------------------------------
    # Master forwarding helpers
    # ------------------------------------------------------------------
    # In a multi-box setup, player boxes have role="player" and a
    # master_url pointing at the headless master. Write operations
    # (try_purchase, finalize_watch, grant_bonus) MUST go to the
    # master so credit state stays consistent across all TVs in the
    # household. Reads (week_status, is_rented, etc.) hit the local
    # synced DB copy — slightly stale is fine.

    def _master_url(self) -> Optional[str]:
        """Return master URL if this box should forward writes, else None."""
        conf = StationManager().server_conf
        if conf.get("role") == "player":
            url = conf.get("master_url")
            if url:
                return url.rstrip("/")
        return None

    def _forward_post(self, path: str, payload: dict) -> dict:
        """POST to master and return the JSON body.

        Raises:
            MasterUnreachable: network/socket error; master is down or
                a network blip prevented the request from completing.
                Callers should treat this as "try again later" rather
                than a credit decision.
            InsufficientCredits: master returned HTTP 402 with a
                detail message — user is genuinely out of credits.
            RuntimeError: master returned a non-2xx, non-402 status —
                an unexpected server-side error.
        """
        master_url = self._master_url()
        if not master_url:
            raise RuntimeError("forward attempted but no master_url configured")
        try:
            r = _session.post(
                f"{master_url}{path}",
                json=payload,
                timeout=5,
            )
        except requests.exceptions.RequestException as e:
            raise MasterUnreachable(f"Server unreachable: {e}")
        if r.status_code == 402:
            try:
                detail = r.json().get("detail", "Out of credits")
            except Exception:
                detail = "Out of credits"
            raise InsufficientCredits(detail)
        if not r.ok:
            raise RuntimeError(f"Server returned HTTP {r.status_code}: {r.text[:200]}")
        try:
            return r.json()
        except Exception:
            return {}

    def _forward_get(self, path: str, params: Optional[dict] = None) -> dict:
        """GET from master and return the JSON body.

        Used by read paths (week_status, history, rented set).

        Raises:
            MasterUnreachable: network/socket error.
            RuntimeError: master returned non-2xx.
        """
        master_url = self._master_url()
        if not master_url:
            raise RuntimeError("forward attempted but no master_url configured")
        try:
            r = _session.get(f"{master_url}{path}", params=params or {}, timeout=5)
        except requests.exceptions.RequestException as e:
            raise MasterUnreachable(f"Server unreachable: {e}")
        if not r.ok:
            raise RuntimeError(f"Server returned HTTP {r.status_code}: {r.text[:200]}")
        try:
            return r.json()
        except Exception:
            return {}

    # ------------------------------------------------------------------
    # Schema
    # ------------------------------------------------------------------

    def _init_tables(self) -> None:
        with connect_db(self.db_path) as connection:
            cur = connection.cursor()
            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS {self.t_purchases} (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    filename        TEXT NOT NULL,
                    purchased_at    TIMESTAMP NOT NULL,
                    refunded_at     TIMESTAMP,
                    watched_seconds REAL,
                    week_key        TEXT NOT NULL,
                    refund_reason   TEXT
                )
            """)
            cur.execute(f"CREATE INDEX IF NOT EXISTS idx_{self.t_purchases}_week ON {self.t_purchases}(week_key)")
            cur.execute(f"CREATE INDEX IF NOT EXISTS idx_{self.t_purchases}_file ON {self.t_purchases}(filename)")
            # Per-purchase recorded cost. Captured at purchase time so a
            # later price change on the library row doesn't change what
            # a refund returns. Default 1 = "was 1 credit" for any row
            # written before variable pricing landed; the weekly used
            # query below sums this column instead of counting rows.
            cur.execute(f"PRAGMA table_info({self.t_purchases})")
            pur_cols = {r[1] for r in cur.fetchall()}
            if "credits_cost" not in pur_cols:
                cur.execute(f"ALTER TABLE {self.t_purchases} ADD COLUMN credits_cost INTEGER DEFAULT 1")
            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS {self.t_bonuses} (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    week_key    TEXT NOT NULL,
                    amount      INTEGER NOT NULL,
                    granted_at  TIMESTAMP NOT NULL,
                    note        TEXT
                )
            """)
            cur.execute(f"CREATE INDEX IF NOT EXISTS idx_{self.t_bonuses}_week ON {self.t_bonuses}(week_key)")
            # Legacy pending-finalize table — unused since 2026-10-01: a
            # player's hourly sync replaces its whole database, so rows
            # queued here vanished. The queue is a runtime JSON file now
            # (see _pending_path); the table stays so old DBs open as-is.
            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS {self.t_pending} (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    filename        TEXT NOT NULL,
                    watched_seconds REAL NOT NULL,
                    queued_at       TIMESTAMP NOT NULL,
                    last_attempt_at TIMESTAMP,
                    attempts        INTEGER NOT NULL DEFAULT 0,
                    last_error      TEXT
                )
            """)
            cur.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{self.t_pending}_queued ON {self.t_pending}(queued_at)"
            )
            connection.commit()
            cur.close()

    # ------------------------------------------------------------------
    # Pending-finalize queue (player boxes only)
    # ------------------------------------------------------------------

    # The player's queue lives in runtime/<ledger>_pending_finalizes.json,
    # NOT in the database: every hourly sync swaps the master's database
    # in whole, so a queued refund in the old pending table was wiped
    # within the hour (wide review 2026-10-01, S9). Each entry carries
    # when the watch ENDED — the master decides the refund from that,
    # not from when the queue finally drained.

    @property
    def _pending_path(self) -> str:
        return f"runtime/{self.ledger}_pending_finalizes.json"

    def _load_pending(self) -> list:
        import json as _json
        try:
            with open(self._pending_path) as fh:
                rows = _json.load(fh)
            return rows if isinstance(rows, list) else []
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as e:
            _log.warning("%s pending-finalize queue unreadable (%s) — "
                         "starting a new one", self.ledger.upper(), e)
            return []

    def _save_pending(self, rows: list) -> None:
        import json as _json
        import os as _os
        import tempfile as _tf
        d = _os.path.dirname(self._pending_path) or "."
        _os.makedirs(d, exist_ok=True)
        fd, tmp = _tf.mkstemp(dir=d, prefix=".pending-", suffix=".tmp")
        try:
            with _os.fdopen(fd, "w", newline="\n") as fh:
                _json.dump(rows, fh, indent=1)
                fh.flush()
                _os.fsync(fh.fileno())
            _os.chmod(tmp, 0o644)
            _os.replace(tmp, self._pending_path)
        except BaseException:
            try:
                _os.unlink(tmp)
            except OSError:
                pass
            raise

    def note_playback_started(self, filename: str) -> None:
        """Player only: a rental started playing. If the player dies
        before finalize_watch, the next run settles it (refunded when
        the box was back within the grace period — the most it can
        have played). Without this a crash mid-rental kept the credit."""
        if not self._master_url():
            return
        now = datetime.datetime.now().isoformat(timespec="seconds")
        with _pending_lock:
            rows = [r for r in self._load_pending()
                    if not (r.get("open") and r.get("filename") == filename)]
            rows.append({"filename": filename, "open": True,
                         "started_at": now,
                         "process_started": _PROCESS_STARTED.isoformat(
                             timespec="seconds")})
            self._save_pending(rows)

    def _queue_pending_finalize(self, filename: str, watched_seconds: float,
                                ended_at: Optional[str] = None,
                                purchase_id: Optional[int] = None,
                                replace_open: bool = False) -> None:
        """Persist a finalize for the master (sent by the next flush).
        `replace_open`: the rental's open marker is swapped for it in
        the same write."""
        ended_at = ended_at or datetime.datetime.now().isoformat(
            timespec="seconds")
        try:
            with _pending_lock:
                rows = self._load_pending()
                if replace_open:
                    rows = [r for r in rows if not (
                        r.get("open") and r.get("filename") == filename)]
                rows.append({"filename": filename,
                             "watched_seconds": float(watched_seconds),
                             "ended_at": ended_at, "attempts": 0,
                             "purchase_id": purchase_id})
                self._save_pending(rows)
        except Exception as e:
            # The credit was already debited on master at try_purchase
            # time; the user will need an admin bonus to make up for it.
            _log.error(
                f"Failed to queue pending {self.ledger.upper()} finalize for %s (%.1fs watched): %s",
                filename, watched_seconds, e,
            )

    def flush_pending_finalizes(self, max_attempts: int = 10) -> Dict[str, int]:
        """Drain the pending-finalize queue to master (player only).
        Called before each sync and before every new finalize. An open
        rental marker from an EARLIER run is a player that died
        mid-movie: it is settled as watched up to this run's start.
        Returns ``{queued, sent, remaining, failed}``."""
        summary = {"queued": 0, "sent": 0, "remaining": 0, "failed": 0}
        if not self._master_url():
            return summary
        mine = _PROCESS_STARTED.isoformat(timespec="seconds")
        with _pending_lock:
            rows = self._load_pending()
            todo = []
            for r in rows:
                if r.get("open"):
                    if r.get("process_started") == mine:
                        continue          # still playing in this run
                    try:
                        started = datetime.datetime.fromisoformat(
                            r["started_at"])
                    except (KeyError, TypeError, ValueError):
                        r["drop"] = True
                        continue
                    r.update(open=False, ended_at=mine, attempts=0,
                             watched_seconds=max(0.0, (
                                 _PROCESS_STARTED - started).total_seconds()))
                    _log.info("%s rental of %s was cut off by a restart — "
                              "settling it", self.ledger.upper(), r["filename"])
                if int(r.get("attempts") or 0) < max_attempts:
                    todo.append(r)
            summary["queued"] = len(todo)
            for r in todo:
                payload = {"filename": r["filename"],
                           "watched_seconds": float(r.get("watched_seconds") or 0),
                           "ended_at": r.get("ended_at"),
                           "purchase_id": r.get("purchase_id")}
                try:
                    self._forward_post(
                        f"/{self.api_prefix}/credits/finalize-watch", payload)
                    r["drop"] = True
                    summary["sent"] += 1
                except MasterUnreachable as e:
                    r["attempts"] = int(r.get("attempts") or 0) + 1
                    r["last_error"] = str(e)[:300]
                    summary["failed"] += 1
                    break       # master still down — no point hammering
                except Exception as e:  # noqa: BLE001
                    r["attempts"] = int(r.get("attempts") or 0) + 1
                    r["last_error"] = str(e)[:300]
                    summary["failed"] += 1
                    _log.info(f"{self.ledger.upper()} pending-finalize for %s "
                              "failed (attempt %d): %s",
                              r["filename"], r["attempts"], e)
            keep = [r for r in rows if not r.get("drop")]
            if keep != rows or todo:
                self._save_pending(keep)
        summary["remaining"] = summary["queued"] - summary["sent"]
        if summary["sent"]:
            _log.info(
                f"{self.ledger.upper()} pending-finalize flush: sent=%d failed=%d remaining=%d",
                summary["sent"], summary["failed"], summary["remaining"],
            )
        return summary

    # ------------------------------------------------------------------
    # Week math
    # ------------------------------------------------------------------

    @staticmethod
    def week_key_for(dt: datetime.datetime) -> str:
        """ISO week identifier like '2026-W16'. ISO weeks start on Monday."""
        iso = dt.isocalendar()
        return f"{iso[0]:04d}-W{iso[1]:02d}"

    def current_week_key(self) -> str:
        return self.week_key_for(datetime.datetime.now())

    @staticmethod
    def _carryover_since() -> str:
        return (datetime.datetime.now() - RENTAL_CARRYOVER).isoformat(
            timespec="seconds")

    @staticmethod
    def week_ends_at(week_key: str) -> datetime.datetime:
        """Next Monday 00:00 after the week this key represents."""
        year, week = week_key.split("-W")
        year_i = int(year)
        week_i = int(week)
        # Mondays 00:00 of the following week:
        # isoweekday 1 is Monday. Build the date, then add 7 days.
        monday = datetime.date.fromisocalendar(year_i, week_i, 1)
        next_monday = monday + datetime.timedelta(days=7)
        return datetime.datetime(
            next_monday.year, next_monday.month, next_monday.day, 0, 0, 0
        )

    def _config(self) -> Dict[str, Any]:
        conf = StationManager().server_conf
        return {
            "credits_per_week": int(conf.get(self.cfg_weekly_allowance, self._default_base_allowance)),
            "grace_seconds": int(conf.get(self.cfg_refund_grace, DEFAULT_GRACE_SECONDS)),
            "enabled": bool(conf.get(self.cfg_credits_enabled, True)),
        }

    # ------------------------------------------------------------------
    # Read queries
    # ------------------------------------------------------------------

    def _used_this_week(self, cur: sqlite3.Cursor, week_key: str) -> int:
        """Sum of credits_cost for all non-refunded purchases in the
        given week. Used instead of DISTINCT-filename COUNT because
        premium movies can cost more than 1 credit — the weekly budget
        is "N credits", not "N films." The re-watch fast path still
        prevents duplicate rows per (filename, week) so this sum
        matches what was actually debited."""
        cur.execute(
            f"""
            SELECT COALESCE(SUM(credits_cost), 0) FROM {self.t_purchases}
            WHERE week_key = ? AND refunded_at IS NULL
            """,
            (week_key,),
        )
        row = cur.fetchone()
        return int(row[0]) if row else 0

    def _lookup_movie_price(self, cur: sqlite3.Cursor, filename: str) -> int:
        """Resolve how many credits a movie costs by peeking at its
        library_entries row. Authoritative on master. Defaults to 1
        when the movie isn't in the library (e.g. legacy content_dir
        disk-scan flow) OR has no explicit price override.

        Basename match: ppv_purchases stores only the basename (which
        is what the player has), while library_entries stores the
        full realpath — LIKE with a trailing-component anchor is the
        simplest exact match without a new index.
        """
        try:
            cur.execute(
                """
                SELECT COALESCE(ppv_price, 1)
                  FROM library_entries
                 WHERE category = 'movies'
                   AND realpath LIKE ?
                 LIMIT 1
                """,
                (f"%/{filename}",),
            )
            row = cur.fetchone()
            if row:
                price = int(row[0])
                return max(1, price)  # hard floor of 1 so free rentals don't accidentally creep in
        except Exception as e:  # noqa: BLE001
            _log.warning("price lookup for %s failed; defaulting to 1: %s", filename, e)
        return 1

    def _bonus_total(self, cur: sqlite3.Cursor, week_key: str) -> int:
        cur.execute(
            f"SELECT COALESCE(SUM(amount), 0) FROM {self.t_bonuses} WHERE week_key = ?",
            (week_key,),
        )
        row = cur.fetchone()
        return int(row[0]) if row else 0

    def week_status(self) -> Dict[str, Any]:
        # On a player box, the local DB has no purchase rows (all writes
        # forward to master), so reading it would always say "5/5 left".
        # Hit master so a Linux player shows the same number every other
        # box does. Strip pin_configured if master included it — that's
        # only meaningful when callers are the HTTP layer.
        if self._master_url():
            try:
                resp = self._forward_get(f"/{self.api_prefix}/credits/status")
                # The HTTP wrapper adds 'pin_configured'; the model
                # form returned by week_status() does not. Drop it so
                # downstream callers get a stable shape regardless of
                # whether they hit a player or a standalone box.
                resp.pop("pin_configured", None)
                return resp
            except Exception as e:
                _log.warning(
                    "PPV week_status forward to master failed (%s); "
                    "falling back to local DB", e,
                )
                # fall through to local read

        cfg = self._config()
        week_key = self.current_week_key()
        with connect_db(self.db_path) as connection:
            cur = connection.cursor()
            used = self._used_this_week(cur, week_key)
            bonus = self._bonus_total(cur, week_key)
            cur.close()
        base = cfg["credits_per_week"]
        total = max(0, base + bonus)
        remaining = max(0, total - used)
        return {
            "remaining": remaining,
            "used": used,
            "total_allowance": total,
            "base_allowance": base,
            "bonus_total": bonus,
            "week_key": week_key,
            "week_ends_at": self.week_ends_at(week_key).isoformat(),
            "grace_seconds": cfg["grace_seconds"],
            "enabled": cfg["enabled"],
        }

    def is_rented(self, filename: str) -> bool:
        """True if this filename was purchased (and not refunded) in the
        current week — i.e. re-watching is free.

        On a player box, asks master via the rented-set endpoint so the
        free-replay shortcut works for movies bought from any box.
        """
        if self._master_url():
            try:
                rented = self.rented_filenames_this_week()
                return filename in rented
            except Exception as e:
                _log.warning(
                    "PPV is_rented forward failed (%s); "
                    "falling back to local DB", e,
                )
                # fall through

        week_key = self.current_week_key()
        with connect_db(self.db_path) as connection:
            cur = connection.cursor()
            cur.execute(
                f"""
                SELECT 1 FROM {self.t_purchases}
                WHERE filename = ? AND refunded_at IS NULL
                  AND (week_key = ? OR purchased_at >= ?)
                LIMIT 1
                """,
                (filename, week_key, self._carryover_since()),
            )
            found = cur.fetchone() is not None
            cur.close()
        return found

    def refundable_purchases(self) -> List[Dict[str, Any]]:
        """Active (non-refunded) purchases this week with their
        purchased_at timestamps and remaining refund grace. The portal's
        PPV view uses this to show a countdown "Refund (M:SS)" affordance
        in place of the Rent button while a fresh purchase is still
        cancellable. Master is authoritative; players forward to it.
        """
        if self._master_url():
            try:
                resp = self._forward_get(f"/{self.api_prefix}/credits/rented")
                return resp.get("purchases") or []
            except Exception as e:
                _log.warning(
                    f"{self.ledger.upper()} refundable_purchases forward failed (%s); "
                    "falling back to local DB", e,
                )
                # fall through

        week_key = self.current_week_key()
        cfg = self._config()
        grace = int(cfg["grace_seconds"])
        now = datetime.datetime.now()
        out: List[Dict[str, Any]] = []
        with connect_db(self.db_path) as connection:
            cur = connection.cursor()
            cur.execute(
                f"""
                SELECT filename, purchased_at FROM {self.t_purchases}
                WHERE week_key = ? AND refunded_at IS NULL
                ORDER BY purchased_at DESC
                """,
                (week_key,),
            )
            rows = cur.fetchall()
            cur.close()
        for filename, purchased_at in rows:
            seconds_left = 0
            try:
                pt = datetime.datetime.fromisoformat(purchased_at)
                age = (now - pt).total_seconds()
                seconds_left = max(0, int(grace - age))
            except Exception:
                pass
            out.append({
                "filename": filename,
                "purchased_at": purchased_at,
                "refund_seconds_left": seconds_left,
            })
        return out

    def rented_filenames_this_week(self) -> set:
        """Set of filenames the user has actively purchased this week.
        Used to annotate the per-channel movie listing.

        On a player box, asks master so the "Rented" badge appears on
        movies bought from any TV in the household.
        """
        if self._master_url():
            try:
                resp = self._forward_get(f"/{self.api_prefix}/credits/rented")
                names = resp.get("filenames") or []
                return set(names)
            except Exception as e:
                _log.warning(
                    "PPV rented_filenames_this_week forward failed (%s); "
                    "falling back to local DB", e,
                )
                # fall through

        week_key = self.current_week_key()
        with connect_db(self.db_path) as connection:
            cur = connection.cursor()
            cur.execute(
                f"""
                SELECT DISTINCT filename FROM {self.t_purchases}
                WHERE refunded_at IS NULL
                  AND (week_key = ? OR purchased_at >= ?)
                """,
                (week_key, self._carryover_since()),
            )
            names = {row[0] for row in cur.fetchall()}
            cur.close()
        return names

    def history(self, limit: int = 100) -> List[Dict[str, Any]]:
        """Recent purchases and bonuses, merged and sorted newest first.

        On a player box, fetches from master so all rentals across all
        TVs show up in the History tab regardless of which box you
        opened the portal on.
        """
        if self._master_url():
            try:
                resp = self._forward_get(f"/{self.api_prefix}/credits/history", {"limit": limit})
                # Master returns {"entries": [...]} — unwrap to a plain list
                # to match the standalone return shape.
                return resp.get("entries", [])
            except Exception as e:
                _log.warning(
                    f"{self.ledger.upper()} history forward failed (%s); "
                    "falling back to local DB", e,
                )
                # fall through

        with connect_db(self.db_path) as connection:
            cur = connection.cursor()
            cur.execute(
                f"""
                SELECT id, filename, purchased_at, refunded_at, watched_seconds,
                       week_key, refund_reason
                FROM {self.t_purchases}
                ORDER BY purchased_at DESC
                LIMIT ?
                """,
                (limit,),
            )
            purchases = [
                {
                    "type": "purchase",
                    "id": row[0],
                    "filename": row[1],
                    "timestamp": row[2],
                    "refunded_at": row[3],
                    "watched_seconds": row[4],
                    "week_key": row[5],
                    "refund_reason": row[6],
                    "status": "refunded" if row[3] else "kept",
                }
                for row in cur.fetchall()
            ]
            cur.execute(
                f"""
                SELECT id, week_key, amount, granted_at, note
                FROM {self.t_bonuses}
                ORDER BY granted_at DESC
                LIMIT ?
                """,
                (limit,),
            )
            bonuses = [
                {
                    "type": "bonus",
                    "id": row[0],
                    "week_key": row[1],
                    "amount": row[2],
                    "timestamp": row[3],
                    "note": row[4],
                    "status": "bonus",
                }
                for row in cur.fetchall()
            ]
            cur.close()
        merged = purchases + bonuses
        merged.sort(key=lambda e: e.get("timestamp") or "", reverse=True)
        return merged[:limit]

    def library_has(self, filename: str) -> bool:
        """True when `filename` is the bare file name of an item in this
        pool's part of the library: a movie for PPV, a game for game
        rentals (a game without a file is keyed game_entry_<id>). The
        credit routes check this before charging, so a ledger row is
        never made for a name that is not in the library. Answered from
        this box's database; a name with a folder in it is never one."""
        if not isinstance(filename, str) or not filename.strip():
            return False
        if "/" in filename or "\\" in filename or filename in (".", ".."):
            return False
        category = "games" if self.ledger == "game" else "movies"
        try:
            with connect_db(self.db_path) as connection:
                entry_id = filename[len("game_entry_"):]
                if (self.ledger == "game" and filename.startswith("game_entry_")
                        and entry_id.isdigit()):
                    row = connection.execute(
                        "SELECT 1 FROM library_entries WHERE id = ? AND category = ?",
                        (int(entry_id), category)).fetchone()
                    return row is not None
                pattern = "%" + (filename.replace("!", "!!").replace("%", "!%")
                                 .replace("_", "!_"))
                rows = connection.execute(
                    "SELECT realpath FROM library_entries "
                    "WHERE category = ? AND realpath LIKE ? ESCAPE '!'",
                    (category, pattern)).fetchall()
        except sqlite3.Error as e:
            _log.info("library check for %s not possible: %s", filename, e)
            return False
        for (realpath,) in rows:
            name = str(realpath or "").replace("\\", "/").rsplit("/", 1)[-1]
            if name == filename:
                return True
        return False

    # ------------------------------------------------------------------
    # Write operations
    # ------------------------------------------------------------------

    def try_purchase(self, filename: str) -> Dict[str, Any]:
        """Attempt to buy a movie. If already rented this week, return a
        free-replay marker (no credit charged). If credits remain, charge
        one and record the purchase. Otherwise raise InsufficientCredits.

        On a player box (role=player + master_url set), forwards the
        write to the master so credit state stays consistent across
        every TV in the household.
        """
        if self._master_url():
            out = self._forward_post(
                f"/{self.api_prefix}/credits/try-purchase", {"filename": filename})
            if isinstance(out, dict) and out.get("credited"):
                # Charged: refund-trackable from this moment, before any
                # playback setup that could fail or crash (review).
                try:
                    self.note_playback_started(filename)
                except Exception as e:  # noqa: BLE001
                    _log.info("rental marker not written for %s: %s",
                              filename, e)
            return out

        week_key = self.current_week_key()
        cfg = self._config()
        # Credit system disabled — always allow playback without
        # touching the ledger. No 402, no debit, no purchase row. The
        # finalize/refund path also no-ops (see finalize_watch).
        if not cfg["enabled"]:
            return {"ok": True, "credited": False, "reason": "credits_disabled"}
        now = datetime.datetime.now().isoformat(timespec="seconds")

        with connect_db(self.db_path) as connection:
            cur = connection.cursor()
            # Take the write lock BEFORE the first read: lookup, balance
            # check and insert are one transaction, so two TVs renting at
            # the same moment cannot both spend the last credit or both
            # buy the same film. The second waits (busy timeout), then
            # sees the first one's row.
            cur.execute("BEGIN IMMEDIATE")
            # Re-watch fast path
            cur.execute(
                f"""
                SELECT id FROM {self.t_purchases}
                WHERE filename = ? AND refunded_at IS NULL
                  AND (week_key = ? OR purchased_at >= ?)
                ORDER BY purchased_at DESC LIMIT 1
                """,
                (filename, week_key, self._carryover_since()),
            )
            existing = cur.fetchone()
            if existing:
                cur.close()
                connection.rollback()
                return {
                    "ok": True,
                    "credited": False,
                    "purchase_id": existing[0],
                    "reason": "already_rented_this_week",
                }

            # Fresh purchase — check allowance. Price comes from the
            # library's ppv_price column; admin-adjustable per movie.
            # Checking allowance with the actual cost (not a blanket 1)
            # so a 2-credit premium title correctly refuses when the
            # user only has 1 credit left this week.
            cost = self._lookup_movie_price(cur, filename)
            used = self._used_this_week(cur, week_key)
            bonus = self._bonus_total(cur, week_key)
            total = cfg["credits_per_week"] + bonus
            if used + cost > total:
                cur.close()
                connection.rollback()
                raise InsufficientCredits(
                    f"Movie costs {cost} credit(s) but only {max(0, total - used)} "
                    f"remain this week ({used}/{total} used)"
                )

            cur.execute(
                f"""
                INSERT INTO {self.t_purchases} (filename, purchased_at, week_key, credits_cost)
                VALUES (?, ?, ?, ?)
                """,
                (filename, now, week_key, cost),
            )
            purchase_id = cur.lastrowid
            connection.commit()
            cur.close()

        _log.info(
            "PPV purchase recorded: %s (week %s, id=%s, cost=%s)",
            filename, week_key, purchase_id, cost,
        )
        return {"ok": True, "credited": True, "purchase_id": purchase_id, "credits_cost": cost}

    def finalize_watch(self, filename: str, watched_seconds: float,
                       ended_at: Optional[str] = None,
                       purchase_id: Optional[int] = None) -> Dict[str, Any]:
        """Called when play_and_wait returns for a PPV file. Records how
        long the movie played and, if under the grace threshold AND the
        purchase itself was made recently, refunds the credit. This
        prevents a loophole where a free rewatch of an old rental gets
        refunded just because the user exited quickly.

        On a player box, forwards to the master so the refund decision
        is made on the authoritative DB. If master is unreachable, the
        finalize is queued in ppv_pending_finalizes and replayed on
        the next successful forward (also see flush_pending_finalizes).
        """
        if self._master_url():
            ended_at = ended_at or datetime.datetime.now().isoformat(
                timespec="seconds")
            # Durable first: the open-rental marker BECOMES the queued
            # finalize in one write, before any network call — power
            # lost mid-send can't drop the refund (review). The
            # flush then sends the backlog oldest-first, this one last.
            self._queue_pending_finalize(filename, watched_seconds, ended_at,
                                         purchase_id=purchase_id,
                                         replace_open=True)
            sent = self.flush_pending_finalizes()
            done = sent["remaining"] == 0 and not sent["failed"]
            return {"ok": True, "queued": not done, "refunded": None,
                    "reason": "sent" if done else "queued_for_retry"}
        week_key = self.current_week_key()
        cfg = self._config()
        # Credit system disabled — nothing to refund. Mirror
        # try_purchase so both halves of the debit/refund pair are
        # no-ops in the same state.
        if not cfg["enabled"]:
            return {"ok": True, "refunded": False, "reason": "credits_disabled"}
        now_dt = datetime.datetime.now()
        now = now_dt.isoformat(timespec="seconds")
        refunded = False

        with connect_db(self.db_path) as connection:
            cur = connection.cursor()
            # The rental this watch belongs to — by id when the caller
            # has it, else the latest open purchase of the file in ANY
            # week: a Sunday 23:55 rental abandoned at 00:02, or a
            # finalize queued through a Monday reset, used to find
            # nothing under the new week's key (wide review S9).
            if purchase_id is not None:
                cur.execute(
                    f"SELECT id, purchased_at FROM {self.t_purchases} "
                    f"WHERE id = ? AND filename = ? AND refunded_at IS NULL",
                    (int(purchase_id), filename))
            else:
                # Never a purchase made AFTER the watch ended: a finalize
                # queued Sunday and replayed after a Monday re-rental of
                # the same film would refund the new one (review).
                cur.execute(
                    f"""
                    SELECT id, purchased_at FROM {self.t_purchases}
                    WHERE filename = ? AND refunded_at IS NULL
                      AND (? IS NULL OR purchased_at <= ?)
                    ORDER BY purchased_at DESC LIMIT 1
                    """,
                    (filename, ended_at, ended_at),
                )
            row = cur.fetchone()
            if not row:
                cur.close()
                return {"ok": True, "refunded": False, "reason": "no_open_purchase"}
            purchase_id = row[0]
            purchased_at = row[1]

            # Only refund if:
            # 1. The user watched less than the grace period, AND
            # 2. The watch ENDED within the grace period of the purchase
            #    (not an old rental being re-watched). Judged at the
            #    watch's end — a finalize queued through an outage
            #    replays hours later and used to be measured at replay
            #    time, so it never refunded.
            purchase_age = 0.0
            try:
                pt = datetime.datetime.fromisoformat(purchased_at)
                ref = now_dt
                if ended_at:
                    try:
                        ref = min(now_dt, max(
                            pt, datetime.datetime.fromisoformat(ended_at)))
                    except (TypeError, ValueError):
                        ref = now_dt
                purchase_age = (ref - pt).total_seconds()
            except Exception:
                purchase_age = cfg["grace_seconds"] + 1  # unknown → don't refund

            eligible_for_refund = (
                watched_seconds < cfg["grace_seconds"]
                and purchase_age < cfg["grace_seconds"]
            )

            if eligible_for_refund:
                cur.execute(
                    f"""
                    UPDATE {self.t_purchases}
                    SET refunded_at = ?, watched_seconds = ?, refund_reason = 'grace_period'
                    WHERE id = ?
                    """,
                    (now, watched_seconds, purchase_id),
                )
                refunded = True
            else:
                cur.execute(
                    f"UPDATE {self.t_purchases} SET watched_seconds = ? WHERE id = ?",
                    (watched_seconds, purchase_id),
                )
            connection.commit()
            cur.close()

        _log.info(
            f"{self.ledger.upper()} finalize_watch: %s played %.1fs%s",
            filename, watched_seconds, " (refunded)" if refunded else "",
        )
        return {
            "ok": True,
            "refunded": refunded,
            "purchase_id": purchase_id,
            "watched_seconds": watched_seconds,
        }

    def admin_refund(self, filename: str) -> Dict[str, Any]:
        """Admin-triggered refund for ANY active rental of `filename`
        in the current week. Unlike finalize_watch's grace-period
        refund, this bypasses all timing rules — the admin decided to
        refund, so we credit back whatever was charged. Reason stamped
        as 'admin_manual' in refund_reason for history-page clarity.

        No-op (returns ok=False with reason) if the file isn't
        currently rented or has already been refunded — idempotent so
        an accidental double-click from the UI doesn't error.

        Forwarded to master on a player box (same pattern as the other
        mutating credit calls)."""
        if self._master_url():
            try:
                return self._forward_post(f"/{self.api_prefix}/credits/admin-refund", {"filename": filename})
            except Exception as e:
                raise MasterUnreachable(
                    f"admin_refund({filename!r}) could not reach master: {e}"
                )

        week_key = self.current_week_key()
        now = datetime.datetime.now().isoformat(timespec="seconds")
        with connect_db(self.db_path) as connection:
            cur = connection.cursor()
            cur.execute(
                f"""
                SELECT id, credits_cost FROM {self.t_purchases}
                WHERE filename = ? AND week_key = ? AND refunded_at IS NULL
                ORDER BY purchased_at DESC LIMIT 1
                """,
                (filename, week_key),
            )
            row = cur.fetchone()
            if row is None:
                cur.close()
                return {
                    "ok": False,
                    "refunded": False,
                    "reason": "not_rented_this_week",
                }
            purchase_id, credits_cost = row[0], int(row[1] or 1)
            cur.execute(
                f"""
                UPDATE {self.t_purchases}
                   SET refunded_at = ?, refund_reason = 'admin_manual'
                 WHERE id = ?
                """,
                (now, purchase_id),
            )
            connection.commit()
            cur.close()

        _log.info(
            "PPV admin_refund: %s (week %s, id=%s, credited back %d)",
            filename, week_key, purchase_id, credits_cost,
        )
        return {
            "ok": True,
            "refunded": True,
            "purchase_id": purchase_id,
            "credits_cost": credits_cost,
            "reason": "admin_manual",
        }

    def grant_bonus(self, amount: int, note: Optional[str] = None) -> Dict[str, Any]:
        """Add (or subtract, if negative) bonus credits for the current
        week. Returns fresh week status."""
        if not isinstance(amount, int) or amount == 0:
            raise ValueError("bonus amount must be a non-zero integer")
        week_key = self.current_week_key()
        now = datetime.datetime.now().isoformat(timespec="seconds")
        with connect_db(self.db_path) as connection:
            cur = connection.cursor()
            cur.execute(
                f"""
                INSERT INTO {self.t_bonuses} (week_key, amount, granted_at, note)
                VALUES (?, ?, ?, ?)
                """,
                (week_key, amount, now, note or ""),
            )
            connection.commit()
            cur.close()
        _log.info(f"{self.ledger.upper()} bonus granted: %+d (week %s, note=%r)", amount, week_key, note)
        return self.week_status()


class GameCreditIO(PPVCreditIO):
    """Game Rentals credit pool — separate ledger from PPV.

    Tables: game_purchases / game_bonuses / game_pending_finalizes.
    Default weekly allowance: 10 (vs PPV's 5). Same forwarding +
    grace-period semantics as PPV. Forwards player→master writes to
    /games/credits/* (mirrored from /ppv/credits/*).

    Decision 2026-04-25 evening — game rentals were initially
    charged out of the PPV pool, which conflated two separate
    products. Game Rentals now has its own ledger.
    """
    def __init__(self):
        super().__init__(ledger="game")
