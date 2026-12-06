"""Commercial Pool Calendar — date-bound rules that inject extra
commercial pools into every commercial-airing station.

Use case: Christmas spots Dec 15 → Jan 5, July 4 fireworks promos,
"Super Bowl 2026" one-off range. Without per-station editing.

Storage: `commercial_pool_rules` table in the same SQLite DB as
library_entries. Idempotent CREATE TABLE on first construction;
new installs and existing installs both come up clean.

Behavior is **additive only** (locked decision in the kickoff doc):
when a rule is active, its pools are unioned with whatever the
station's `commercial_pools` selection already includes. There is
no replace mode.

Schema
------

  commercial_pool_rules
      id            INTEGER PK
      name          TEXT NOT NULL                        "Christmas"
      mode          TEXT NOT NULL                        'annual' | 'date_range'
      start_month   INTEGER     (annual mode only)       1..12
      start_day     INTEGER     (annual mode only)       1..31
      end_month     INTEGER     (annual mode only)
      end_day       INTEGER     (annual mode only)
      start_date    TEXT        (date_range mode only)   YYYY-MM-DD
      end_date      TEXT        (date_range mode only)
      pools         TEXT NOT NULL                        JSON array of pool names
      enabled       INTEGER NOT NULL DEFAULT 1
      notes         TEXT
      created_at    TIMESTAMP
      updated_at    TIMESTAMP

Annual year-wrap math
---------------------

(Dec 28 → Jan 3) is a perfectly valid annual window. is_active_at()
handles this by checking month/day tuples directly: if start_md ≤
end_md the window doesn't wrap (May → Aug), so when_md must fall
between them inclusively. If start_md > end_md the window wraps
midnight (Dec → Jan), so when_md is in the window iff it's ≥
start_md OR ≤ end_md.

Feb 29 endpoints are accepted; in non-leap years they're treated
as Feb 28 by the (month, day) compare (Feb 29 won't match Feb 28
exactly but Feb 28's tuple ≤ (2, 29), so coverage is correct on
the boundary day).
"""

from __future__ import annotations

import datetime
import json
import logging
import sqlite3
from typing import Any, Dict, List, Optional, Set

from krevon.db_util import connect_db
from krevon.station_manager import StationManager


_log = logging.getLogger("Krevon.pool_calendar_io")


VALID_MODES = ("annual", "date_range")
VALID_POOL_TYPES = ("commercial", "bump")
VALID_BEHAVIORS = ("add", "replace")
# Share of a break's ads a commercial rule's pools take while its window is
# open (percent). A rule with no share of its own gets this. Before
# 2026-11-14 the pools were only added to the pile, so their share was
# whatever their size was against everything else — Thanksgiving's 316 ads
# came out ~20–28 %, which felt too light on air.
DEFAULT_HOLIDAY_SHARE = 50


class PoolCalendarValidationError(ValueError):
    """Raised by validate() with a human-readable message that the
    API layer surfaces verbatim as HTTP 400."""


# ----------------------------------------------------------------------
# Validation
# ----------------------------------------------------------------------


def _require_int(name: str, value: Any, *, lo: int, hi: int) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        raise PoolCalendarValidationError(f"{name!r} must be an integer")
    if not (lo <= v <= hi):
        raise PoolCalendarValidationError(f"{name!r} must be in {lo}..{hi}")
    return v


def validate(payload: Dict[str, Any], *, is_update: bool = False,
             existing: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Validate + normalize a rule payload from the API.

    Returns the cleaned dict ready to insert/update. Raises
    PoolCalendarValidationError on bad data with the message used
    verbatim as the HTTP 400 detail.
    """
    cleaned: Dict[str, Any] = {}
    src = dict(payload)

    # name (required on create; optional on update)
    name = src.get("name")
    if name is None and not is_update:
        raise PoolCalendarValidationError("'name' is required")
    if name is not None:
        if not isinstance(name, str) or not name.strip():
            raise PoolCalendarValidationError("'name' must be a non-empty string")
        if len(name) > 100:
            raise PoolCalendarValidationError("'name' must be ≤ 100 characters")
        cleaned["name"] = name.strip()

    # mode (required on create; optional on update — but if changing
    # mode the appropriate fields must be supplied too)
    mode = src.get("mode")
    if mode is None and not is_update:
        raise PoolCalendarValidationError("'mode' is required ('annual' or 'date_range')")
    if mode is not None:
        if mode not in VALID_MODES:
            raise PoolCalendarValidationError(
                f"'mode' must be one of {VALID_MODES}, got {mode!r}"
            )
        cleaned["mode"] = mode

    # Resolve effective mode (use payload OR fall back to existing)
    effective_mode = cleaned.get("mode") or (existing.get("mode") if existing else None)

    # Annual fields
    if effective_mode == "annual":
        for fld, lo, hi in (
            ("start_month", 1, 12), ("start_day", 1, 31),
            ("end_month", 1, 12), ("end_day", 1, 31),
        ):
            if fld in src:
                cleaned[fld] = _require_int(fld, src[fld], lo=lo, hi=hi)
            elif not is_update or "mode" in cleaned:
                # Switching to annual or creating — require all four
                raise PoolCalendarValidationError(f"{fld!r} is required for mode='annual'")
        # Sanity: day-of-month within the month (loose check — Feb 31 etc.)
        # Use a non-leap year to be strict; Feb 29 explicitly allowed below.
        for prefix in ("start", "end"):
            m = cleaned.get(f"{prefix}_month") or (existing.get(f"{prefix}_month") if existing else None)
            d = cleaned.get(f"{prefix}_day") or (existing.get(f"{prefix}_day") if existing else None)
            if m is not None and d is not None:
                if m == 2 and d == 29:
                    continue  # Allowed; clamped to Feb 28 in non-leap years at runtime
                try:
                    datetime.date(2027, m, d)  # 2027 is non-leap
                except ValueError:
                    raise PoolCalendarValidationError(
                        f"{prefix}_month/day pair {m:02d}-{d:02d} is not a real date"
                    )
        cleaned["start_date"] = None
        cleaned["end_date"] = None

    # Date range fields
    elif effective_mode == "date_range":
        for fld in ("start_date", "end_date"):
            if fld in src:
                v = src[fld]
                if not isinstance(v, str):
                    raise PoolCalendarValidationError(f"{fld!r} must be a YYYY-MM-DD string")
                try:
                    datetime.date.fromisoformat(v)
                except ValueError:
                    raise PoolCalendarValidationError(f"{fld!r} is not a valid YYYY-MM-DD date")
                cleaned[fld] = v
            elif not is_update or "mode" in cleaned:
                raise PoolCalendarValidationError(
                    f"{fld!r} is required for mode='date_range' (YYYY-MM-DD)"
                )
        sd = cleaned.get("start_date") or (existing.get("start_date") if existing else None)
        ed = cleaned.get("end_date") or (existing.get("end_date") if existing else None)
        if sd and ed and sd > ed:
            raise PoolCalendarValidationError("'start_date' must be ≤ 'end_date'")
        # NULL out the annual fields when in date_range mode
        for fld in ("start_month", "start_day", "end_month", "end_day"):
            cleaned[fld] = None

    # pool_type (defaults to 'commercial' on create for back-compat)
    if "pool_type" in src:
        pt = src["pool_type"]
        if pt not in VALID_POOL_TYPES:
            raise PoolCalendarValidationError(
                f"'pool_type' must be one of {VALID_POOL_TYPES}, got {pt!r}"
            )
        cleaned["pool_type"] = pt
    elif not is_update:
        cleaned["pool_type"] = "commercial"

    effective_pool_type = (cleaned.get("pool_type")
                           or (existing.get("pool_type") if existing else "commercial"))

    # behavior — only meaningful for bump rules (commercial v1 is
    # always additive). Default 'add' on create.
    if "behavior" in src:
        bh = src["behavior"]
        if bh not in VALID_BEHAVIORS:
            raise PoolCalendarValidationError(
                f"'behavior' must be one of {VALID_BEHAVIORS}, got {bh!r}"
            )
        cleaned["behavior"] = bh
    elif not is_update:
        cleaned["behavior"] = "add"

    # Type-specific payloads:
    #   commercial → 'pools' (array of pool names)
    #   bump       → 'bump_theme' (single subfolder name)
    if effective_pool_type == "commercial":
        if "pools" in src:
            pools = src["pools"]
            if not isinstance(pools, list) or not all(isinstance(p, str) for p in pools):
                raise PoolCalendarValidationError("'pools' must be an array of strings")
            seen: set = set()
            clean_pools: List[str] = []
            for p in pools:
                p = p.strip()
                if p and p not in seen:
                    seen.add(p)
                    clean_pools.append(p)
            if not clean_pools:
                raise PoolCalendarValidationError("'pools' must contain at least one pool name")
            cleaned["pools"] = clean_pools
        elif not is_update or "pool_type" in cleaned:
            raise PoolCalendarValidationError("'pools' is required for commercial rules")
        # Commercial rules don't carry a bump_theme
        cleaned["bump_theme"] = None

    elif effective_pool_type == "bump":
        if "bump_theme" in src:
            bt = src["bump_theme"]
            if not isinstance(bt, str) or not bt.strip():
                raise PoolCalendarValidationError("'bump_theme' must be a non-empty string")
            bt = bt.strip()
            # Folder-name sanity: no path separators or leading dots
            if "/" in bt or "\\" in bt or bt.startswith("."):
                raise PoolCalendarValidationError(
                    "'bump_theme' must be a single folder name (no slashes, no leading dot)"
                )
            cleaned["bump_theme"] = bt
        elif not is_update or "pool_type" in cleaned:
            raise PoolCalendarValidationError(
                "'bump_theme' is required for bump rules (the subfolder name to look "
                "for inside each station's bump folder)"
            )
        # Bump rules use a synthetic single-element pools array so
        # downstream code that reads `pools` keeps working — the
        # bump_theme also serves as the pools[0] value for display.
        if "bump_theme" in cleaned:
            cleaned["pools"] = [cleaned["bump_theme"]]
        elif not is_update:
            cleaned["pools"] = [src.get("bump_theme", "")]

    # share (optional; percent of ads during the window; null = default)
    if "share" in src:
        sh = src["share"]
        if sh is None or sh == "":
            cleaned["share"] = None
        else:
            cleaned["share"] = _require_int("share", sh, lo=0, hi=100)

    # enabled (default true on create)
    if "enabled" in src:
        cleaned["enabled"] = 1 if src["enabled"] else 0
    elif not is_update:
        cleaned["enabled"] = 1

    # notes (optional)
    if "notes" in src:
        notes = src["notes"]
        if notes is None or notes == "":
            cleaned["notes"] = None
        elif not isinstance(notes, str):
            raise PoolCalendarValidationError("'notes' must be a string or null")
        else:
            cleaned["notes"] = notes

    return cleaned


# ----------------------------------------------------------------------
# Active-window logic
# ----------------------------------------------------------------------


def is_active_at(rule: Dict[str, Any], when: datetime.datetime) -> bool:
    """Return True iff `rule`'s window includes `when`.

    Handles both modes + annual year-wrap. Disabled rules are
    treated as never-active by callers (this function ignores
    `enabled` so it can be used for previews; the picker should
    pre-filter to enabled rules).
    """
    mode = rule.get("mode")
    if mode == "date_range":
        sd = rule.get("start_date")
        ed = rule.get("end_date")
        if not (sd and ed):
            return False
        when_d = when.date().isoformat()
        return sd <= when_d <= ed
    if mode == "annual":
        sm, sday = rule.get("start_month"), rule.get("start_day")
        em, eday = rule.get("end_month"), rule.get("end_day")
        if None in (sm, sday, em, eday):
            return False
        start_md = (sm, sday)
        end_md = (em, eday)
        when_md = (when.month, when.day)
        if start_md <= end_md:
            return start_md <= when_md <= end_md
        # Wraps midnight (e.g. (12,15) → (1,5))
        return when_md >= start_md or when_md <= end_md
    return False


# ----------------------------------------------------------------------
# IO class
# ----------------------------------------------------------------------


class PoolCalendarIO:
    """DB I/O for commercial_pool_rules.

    One connection per call. Idempotent table init on first construction
    per process (cached so we don't pay the CREATE TABLE round-trip on
    every instantiation).
    """

    _init_done_for_paths: set = set()

    def __init__(self):
        self.db_path = StationManager().server_conf["db_path"]
        if self.db_path not in PoolCalendarIO._init_done_for_paths:
            self._init_tables()
            PoolCalendarIO._init_done_for_paths.add(self.db_path)

    # ------------------------------------------------------------------

    def _init_tables(self) -> None:
        with connect_db(self.db_path) as conn:
            cur = conn.cursor()
            cur.execute("""
                CREATE TABLE IF NOT EXISTS commercial_pool_rules (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    name        TEXT NOT NULL,
                    mode        TEXT NOT NULL,
                    start_month INTEGER,
                    start_day   INTEGER,
                    end_month   INTEGER,
                    end_day     INTEGER,
                    start_date  TEXT,
                    end_date    TEXT,
                    pools       TEXT NOT NULL,
                    enabled     INTEGER NOT NULL DEFAULT 1,
                    notes       TEXT,
                    created_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_cpr_enabled "
                        "ON commercial_pool_rules(enabled)")
            # Bump-rule extensions (2026-04-23):
            #   pool_type   - 'commercial' (default, existing rows
            #                 backfill) or 'bump'
            #   bump_theme  - second-level subfolder name to look for
            #                 inside each station's bump folder
            #                 (bumps/{StationName}/{theme}/). Required
            #                 for bump rules; NULL for commercial.
            #   behavior    - 'add' (additive, mix in alongside the
            #                 station's regular bumps) or 'replace'
            #                 (during the window, ONLY use themed
            #                 bumps). Defaults to 'add'. Currently
            #                 user-facing only for bump rules; commercial
            #                 rules are always additive per the v1
            #                 product decision.
            cur.execute("PRAGMA table_info(commercial_pool_rules)")
            existing_cols = {row[1] for row in cur.fetchall()}
            if "pool_type" not in existing_cols:
                cur.execute(
                    "ALTER TABLE commercial_pool_rules "
                    "ADD COLUMN pool_type TEXT NOT NULL DEFAULT 'commercial'"
                )
                cur.execute("CREATE INDEX IF NOT EXISTS idx_cpr_pool_type "
                            "ON commercial_pool_rules(pool_type)")
            if "bump_theme" not in existing_cols:
                cur.execute(
                    "ALTER TABLE commercial_pool_rules ADD COLUMN bump_theme TEXT"
                )
            if "behavior" not in existing_cols:
                cur.execute(
                    "ALTER TABLE commercial_pool_rules "
                    "ADD COLUMN behavior TEXT NOT NULL DEFAULT 'add'"
                )
            # share (2026-11-14): percent of a break's ads this commercial
            # rule's pools take while active; NULL = DEFAULT_HOLIDAY_SHARE.
            if "share" not in existing_cols:
                cur.execute(
                    "ALTER TABLE commercial_pool_rules ADD COLUMN share INTEGER"
                )
            cur.close()
            conn.commit()

    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        # pools stored as JSON; expose as list
        try:
            d["pools"] = json.loads(d.get("pools") or "[]")
        except (TypeError, ValueError):
            d["pools"] = []
        d["enabled"] = bool(d.get("enabled"))
        return d

    def list_rules(self, *, enabled_only: bool = False) -> List[Dict[str, Any]]:
        with connect_db(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()
            sql = "SELECT * FROM commercial_pool_rules"
            params: List[Any] = []
            if enabled_only:
                sql += " WHERE enabled = 1"
            sql += " ORDER BY name COLLATE NOCASE"
            cur.execute(sql, params)
            rows = cur.fetchall()
            cur.close()
            return [self._row_to_dict(r) for r in rows]

    def get_rule(self, rule_id: int) -> Optional[Dict[str, Any]]:
        with connect_db(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()
            cur.execute("SELECT * FROM commercial_pool_rules WHERE id = ?", (rule_id,))
            row = cur.fetchone()
            cur.close()
            return self._row_to_dict(row) if row else None

    def create_rule(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        cleaned = validate(payload, is_update=False)
        pools_json = json.dumps(cleaned["pools"])
        with connect_db(self.db_path) as conn:
            cur = conn.cursor()
            cur.execute(
                """INSERT INTO commercial_pool_rules
                   (name, mode, start_month, start_day, end_month, end_day,
                    start_date, end_date, pools, enabled, notes,
                    pool_type, bump_theme, behavior, share)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    cleaned["name"], cleaned["mode"],
                    cleaned.get("start_month"), cleaned.get("start_day"),
                    cleaned.get("end_month"), cleaned.get("end_day"),
                    cleaned.get("start_date"), cleaned.get("end_date"),
                    pools_json, cleaned.get("enabled", 1),
                    cleaned.get("notes"),
                    cleaned.get("pool_type", "commercial"),
                    cleaned.get("bump_theme"),
                    cleaned.get("behavior", "add"),
                    cleaned.get("share"),
                ),
            )
            new_id = cur.lastrowid
            cur.close()
            conn.commit()
        return self.get_rule(new_id)  # type: ignore[return-value]

    def update_rule(self, rule_id: int, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        existing = self.get_rule(rule_id)
        if not existing:
            return None
        cleaned = validate(payload, is_update=True, existing=existing)
        if not cleaned:
            return existing  # nothing to do
        # Build dynamic UPDATE
        sets: List[str] = []
        params: List[Any] = []
        for col in ("name", "mode", "start_month", "start_day",
                    "end_month", "end_day", "start_date", "end_date",
                    "enabled", "notes",
                    "pool_type", "bump_theme", "behavior", "share"):
            if col in cleaned:
                sets.append(f"{col} = ?")
                params.append(cleaned[col])
        if "pools" in cleaned:
            sets.append("pools = ?")
            params.append(json.dumps(cleaned["pools"]))
        sets.append("updated_at = CURRENT_TIMESTAMP")
        params.append(rule_id)
        with connect_db(self.db_path) as conn:
            cur = conn.cursor()
            cur.execute(
                f"UPDATE commercial_pool_rules SET {', '.join(sets)} WHERE id = ?",
                params,
            )
            cur.close()
            conn.commit()
        return self.get_rule(rule_id)

    def delete_rule(self, rule_id: int) -> bool:
        with connect_db(self.db_path) as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM commercial_pool_rules WHERE id = ?", (rule_id,))
            deleted = cur.rowcount
            cur.close()
            conn.commit()
            return deleted > 0

    # ------------------------------------------------------------------
    # Active-window queries used by the picker
    # ------------------------------------------------------------------

    def active_rules_at(self, when: datetime.datetime,
                        pool_type: Optional[str] = None) -> List[Dict[str, Any]]:
        """Enabled rules whose window contains `when`. Order: name asc.
        Optional `pool_type` filter ('commercial' | 'bump')."""
        rules = [r for r in self.list_rules(enabled_only=True)
                 if is_active_at(r, when)]
        if pool_type is not None:
            rules = [r for r in rules
                     if (r.get("pool_type") or "commercial") == pool_type]
        return rules

    def pools_for(self, when: datetime.datetime) -> Set[str]:
        """Union of commercial pool names contributed by all active
        commercial rules at `when`. Empty set if none active. Picker
        calls this per commercial-break slot."""
        out: Set[str] = set()
        for r in self.active_rules_at(when, pool_type="commercial"):
            for p in r.get("pools") or []:
                out.add(p)
        return out

    def commercial_share_for(self, when: datetime.datetime) -> Optional[int]:
        """Percent of a break's ads the active commercial rules' pools
        should take at `when` (the largest share among them), or None when
        no commercial rule is active."""
        shares = [r.get("share") if r.get("share") is not None
                  else DEFAULT_HOLIDAY_SHARE
                  for r in self.active_rules_at(when, pool_type="commercial")
                  if r.get("pools")]
        return max(shares) if shares else None

    def bump_themes_for(self, when: datetime.datetime
                       ) -> List[Dict[str, Any]]:
        """Active bump rules at `when`, returned as a list of:
            {"theme": str, "behavior": "add"|"replace", "rule_name": str}

        Picker iterates these per find_bump call to assemble the
        per-station bump candidate set. If any rule's behavior is
        'replace', the picker uses ONLY themed clips for that station
        (across all replace rules' themes, unioned). Otherwise add
        rules' themes are mixed in alongside the station's regular
        bumps.
        """
        out: List[Dict[str, Any]] = []
        for r in self.active_rules_at(when, pool_type="bump"):
            theme = r.get("bump_theme")
            if not theme:
                continue
            out.append({
                "theme": theme,
                "behavior": r.get("behavior") or "add",
                "rule_name": r.get("name") or "",
            })
        return out
