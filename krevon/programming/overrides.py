"""Validation + surgical-regeneration helpers for slot overrides.

Lives outside ProgrammingIO because:
  - validation reaches into station/tag existence checks that
    aren't pure DB reads (cleaner to keep IO layer DB-only)
  - surgical regen reaches into LiquidSchedule which would create
    an import cycle if pulled into programming_io

Surgical regeneration policy
----------------------------
When an override is created / updated / deleted, any schedule
already generated for the affected station + window may not
reflect the new state. To keep the Programming overlay's promise
("you change an override, the schedule reflects it"), the API
layer calls regenerate_window() after each write.

What we regenerate:
  - For create/update: the affected station's schedule covering
    the override's first applicable airing through (one_window
    + safety buffer)
  - For delete: same window the deleted override would have
    applied to, so the catalog scheduler can re-fill it
  - We never regenerate ANYTHING in the past — only future
    blocks. Lead-time validation upstream guarantees the
    override's first airing is at least 10 min out.

Catalog content's per-tag rotation isn't touched by regen
because the air-time refactor (P1-P3) ensures counts only
increment when blocks actually air. Regenerating future blocks
is consequence-free.
"""

from __future__ import annotations

import datetime
import logging
from typing import Any, Dict, List, Optional, Tuple

_log = logging.getLogger("Krevon.programming.overrides")

# v1 minimum lead time per the kickoff. Configurable later if
# someone needs sub-10-min reaction (and accepts the propagation
# risk).
DEFAULT_LEAD_TIME_MINUTES = 10

VALID_DAYS = {
    "monday", "tuesday", "wednesday", "thursday",
    "friday", "saturday", "sunday",
}

VALID_SOURCE_TYPES_V1 = {"tag_pool", "show", "specific_item"}
# "show" added 2026-09-26 (Studio "just this once"): rule-compiled
# overrides have carried source_type='show' since Lineup Phase 1 and
# the generator plays them without a rule row (shuffle pick from the
# show's episodes), so hand-made show overrides just unlock a path
# that already works.
# v2 will add: "specific_item" (premieres)
# v3 will add: "playlist" (movie marathons)


class ValidationError(Exception):
    """Raised by validate() with a human-readable message that the
    API layer surfaces to the caller as HTTP 400."""


def validate(payload: Dict[str, Any], *, is_update: bool = False,
             existing: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Validate a slot-override payload (from API request body).

    Returns the cleaned/normalized payload — strings stripped, ints
    coerced, defaults filled in. Raises ValidationError on bad data
    with a message the API layer surfaces verbatim.

    is_update=True relaxes the "required fields" check — only
    the fields present in payload need to validate. existing is
    the current row (used to merge for cross-field validation
    like active_from <= active_to).
    """
    cleaned: Dict[str, Any] = {}
    src = dict(payload)  # copy so we can pop / normalize

    # Required-on-create fields
    if not is_update:
        required = ("station_name", "start_time", "duration_minutes",
                    "source_type", "source_ref")
        for f in required:
            if f not in src or src[f] in (None, ""):
                raise ValidationError(f"'{f}' is required.")

    def _str(field):
        if field in src:
            v = src[field]
            if v is None:
                cleaned[field] = None
                return
            if not isinstance(v, str):
                raise ValidationError(f"'{field}' must be a string.")
            cleaned[field] = v.strip() or None

    def _int(field, *, min_=None, max_=None):
        if field in src:
            v = src[field]
            if v is None:
                cleaned[field] = None
                return
            try:
                v = int(v)
            except (TypeError, ValueError):
                raise ValidationError(f"'{field}' must be an integer.")
            if min_ is not None and v < min_:
                raise ValidationError(f"'{field}' must be >= {min_}.")
            if max_ is not None and v > max_:
                raise ValidationError(f"'{field}' must be <= {max_}.")
            cleaned[field] = v

    def _bool(field):
        if field in src:
            v = src[field]
            if isinstance(v, bool):
                cleaned[field] = v
            elif isinstance(v, int):
                cleaned[field] = bool(v)
            elif isinstance(v, str):
                cleaned[field] = v.strip().lower() in ("true", "1", "yes", "on")
            else:
                raise ValidationError(f"'{field}' must be boolean.")

    # --- field-by-field
    _str("station_name")
    _str("day_of_week")
    _str("start_time")
    _int("duration_minutes", min_=1, max_=24 * 60)
    _str("active_from")
    _str("active_to")
    _str("source_type")
    _str("source_ref")
    _str("label")
    _str("banner_image_path")
    _str("intro_clip_path")
    _int("min_days_between_repeats", min_=0, max_=365)
    _bool("enabled")
    _bool("annual")

    # --- domain checks
    if "day_of_week" in cleaned and cleaned["day_of_week"] is not None:
        if cleaned["day_of_week"].lower() not in VALID_DAYS:
            raise ValidationError(
                f"'day_of_week' must be one of {sorted(VALID_DAYS)} or null "
                f"(got {cleaned['day_of_week']!r})"
            )
        cleaned["day_of_week"] = cleaned["day_of_week"].lower()

    if "start_time" in cleaned and cleaned["start_time"] is not None:
        try:
            datetime.datetime.strptime(cleaned["start_time"], "%H:%M")
        except ValueError:
            raise ValidationError(
                f"'start_time' must be HH:MM 24-hour (got {cleaned['start_time']!r})"
            )

    if "active_from" in cleaned and cleaned["active_from"] is not None:
        try:
            datetime.date.fromisoformat(cleaned["active_from"])
        except ValueError:
            raise ValidationError("'active_from' must be ISO date YYYY-MM-DD.")
    if "active_to" in cleaned and cleaned["active_to"] is not None:
        try:
            datetime.date.fromisoformat(cleaned["active_to"])
        except ValueError:
            raise ValidationError("'active_to' must be ISO date YYYY-MM-DD.")
    # Cross-field: active_from <= active_to.
    # Skipped for annual rows since the year part is ignored — the
    # range Dec 15 → Jan 5 is meaningful (year-wrap) but would fail
    # a literal string compare (2026-01-05 < 2026-12-15).
    af = cleaned.get("active_from", existing.get("active_from") if existing else None)
    at = cleaned.get("active_to", existing.get("active_to") if existing else None)
    is_annual = bool(cleaned.get("annual", existing.get("annual") if existing else False))
    if af and at and not is_annual and af > at:
        raise ValidationError("'active_from' must be <= 'active_to'.")

    if "source_type" in cleaned and cleaned["source_type"] is not None:
        if cleaned["source_type"] not in VALID_SOURCE_TYPES_V1:
            raise ValidationError(
                f"'source_type' must be one of {sorted(VALID_SOURCE_TYPES_V1)} "
                f"(v1; v2 adds 'specific_item', v3 adds 'playlist')"
            )

    return cleaned


def validate_referenced_entities(payload: Dict[str, Any], existing: Optional[Dict[str, Any]] = None) -> None:
    """Check that referenced station + tag exist in the DB. Done as a
    separate step after validate() because it requires DB lookups."""
    from krevon.programming_io import ProgrammingIO
    from krevon.station_manager import StationManager

    station = payload.get("station_name") or (existing or {}).get("station_name")
    if station:
        stations = StationManager().stations
        names = [s["network_name"] for s in stations]
        if station not in names:
            raise ValidationError(
                f"Station '{station}' does not exist (known: {names})"
            )

    src_type = payload.get("source_type") or (existing or {}).get("source_type")
    src_ref = payload.get("source_ref") or (existing or {}).get("source_ref")
    if src_type == "specific_item" and src_ref:
        # src_ref is a library_entries id — one exact piece of content
        # (a movie, usually). "Movie night is THIS movie."
        from krevon.db_util import connect_db as _cdb2
        try:
            item_id = int(src_ref)
        except (TypeError, ValueError):
            raise ValidationError("'source_ref' must be a library entry "
                                  "id for specific_item overrides.")
        with _cdb2(StationManager().server_conf["db_path"]) as conn:
            cur = conn.cursor()
            cur.execute("SELECT 1 FROM library_entries WHERE id = ? "
                        "AND realpath IS NOT NULL LIMIT 1", (item_id,))
            found = cur.fetchone() is not None
            cur.close()
        if not found:
            raise ValidationError(
                f"Library item {src_ref!r} not found (or has no file).")
    if src_type == "show" and src_ref:
        # src_ref is the show's derived_tag in the library.
        from krevon.db_util import connect_db as _cdb
        with _cdb(StationManager().server_conf["db_path"]) as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT 1 FROM library_entries "
                " WHERE category = 'shows' AND derived_tag = ? LIMIT 1",
                (src_ref,),
            )
            found = cur.fetchone() is not None
            cur.close()
        if not found:
            raise ValidationError(
                f"Show {src_ref!r} not found in the library."
            )
    if src_type == "tag_pool" and src_ref:
        # Phase 3.5 (2026-05-10): src_ref may now be a global_tags
        # UUID, not just a legacy tag NAME. Accept either form. If it
        # looks like a UUID, validate against global_tags; otherwise
        # fall back to the legacy `tags` table check.
        #
        # Legacy-fallback existence probe (2026-05-13, code review
        # P1 #8): when Phase 3c eventually drops the legacy `tags`
        # table, `ProgrammingIO.get_tag()` will raise
        # `OperationalError: no such table: tags`. Probe first so
        # the operator sees a clean ValidationError instead of a
        # 500. Names that don't resolve via the legacy table OR via
        # global_tags-by-name are rejected the same way they were
        # pre-Phase-3.5.
        from krevon.tag_resolver import is_uuid, to_uuid
        if is_uuid(src_ref):
            from krevon.tags_io import TagsIO
            if TagsIO().get_tag(src_ref, include_rules=False) is None:
                raise ValidationError(
                    f"Global tag UUID {src_ref!r} does not exist in "
                    f"global_tags."
                )
        else:
            from krevon.db_util import connect_db as _connect_db
            import sqlite3 as _sqlite3
            io = ProgrammingIO()
            legacy_exists = True
            try:
                with _connect_db(io.db_path) as conn:
                    cur = conn.cursor()
                    cur.execute(
                        "SELECT name FROM sqlite_master "
                        " WHERE type='table' AND name='tags'"
                    )
                    legacy_exists = cur.fetchone() is not None
                    cur.close()
            except _sqlite3.Error:
                legacy_exists = False
            if legacy_exists and io.get_tag(src_ref) is not None:
                pass  # legacy match — accept
            else:
                # Legacy table missing OR no row matches. Try the
                # global_tags name-resolver as a defensive backstop —
                # operator may have typed a name post-migration.
                if to_uuid(src_ref) is None:
                    raise ValidationError(
                        f"Tag '{src_ref}' does not exist."
                    )


def validate_lead_time(payload: Dict[str, Any], existing: Optional[Dict[str, Any]] = None,
                       lead_minutes: int = DEFAULT_LEAD_TIME_MINUTES) -> None:
    """Enforce minimum lead time between now and the override's first
    applicable airing. Only meaningful for one-shot overrides
    (active_from == active_to == specific date) — recurring slots
    have indefinite future applicability so the lead time check on
    the FIRST airing isn't useful.

    For one-shot: the airing is at active_from + start_time. Reject
    if that's less than lead_minutes from now.
    """
    af = payload.get("active_from") or (existing or {}).get("active_from")
    at = payload.get("active_to") or (existing or {}).get("active_to")
    st = payload.get("start_time") or (existing or {}).get("start_time")
    if not (af and at and st):
        return  # not a one-shot, nothing to check
    if af != at:
        return  # multi-day window, not strictly one-shot
    try:
        airing_dt = datetime.datetime.strptime(f"{af} {st}", "%Y-%m-%d %H:%M")
    except ValueError:
        return  # validate() will catch the format error separately
    now = datetime.datetime.now()
    earliest = now + datetime.timedelta(minutes=lead_minutes)
    if airing_dt < earliest:
        raise ValidationError(
            f"Overrides require at least {lead_minutes} minutes lead time so the "
            f"schedule can propagate to players. Earliest available slot is "
            f"{earliest.strftime('%Y-%m-%d %H:%M')}."
        )


# ----------------------------------------------------------------------
# Surgical regeneration
# ----------------------------------------------------------------------


def _next_annual_window(now: datetime.datetime, af_iso: str, at_iso: str
                       ) -> tuple[datetime.datetime, datetime.datetime]:
    """For an annual (year-agnostic) override range expressed as ISO
    dates whose YEAR PART IS IGNORED, return the next occurrence's
    (start_datetime, end_datetime) at-or-after `now`.

    Handles year-wrap (e.g. Dec 15 → Jan 5). Feb 29 in either endpoint
    is clamped to Feb 28 in non-leap years.

    Raises ValueError if either endpoint is not a parseable date.
    """
    af_date = datetime.date.fromisoformat(af_iso)
    at_date = datetime.date.fromisoformat(at_iso)
    today = now.date()

    def _md_to_date(year: int, src: datetime.date) -> datetime.date:
        # Clamp Feb 29 → Feb 28 in non-leap years.
        m, d = src.month, src.day
        if m == 2 and d == 29:
            try:
                return datetime.date(year, 2, 29)
            except ValueError:
                return datetime.date(year, 2, 28)
        return datetime.date(year, m, d)

    def _window_for_anchor(anchor_year: int) -> tuple[datetime.date, datetime.date]:
        # Build (from_date, to_date) for an annual instance whose
        # `from` falls in `anchor_year`. If the range wraps (af.MMDD >
        # at.MMDD), `to` belongs to anchor_year + 1.
        from_d = _md_to_date(anchor_year, af_date)
        if (af_date.month, af_date.day) <= (at_date.month, at_date.day):
            to_d = _md_to_date(anchor_year, at_date)
        else:
            to_d = _md_to_date(anchor_year + 1, at_date)
        return from_d, to_d

    wraps = (af_date.month, af_date.day) > (at_date.month, at_date.day)
    # For wrapping ranges (Dec 15 → Jan 5), today may be inside a window
    # whose `from` belongs to LAST year. Check that first.
    if wraps:
        prev_from, prev_to = _window_for_anchor(today.year - 1)
        if prev_from <= today <= prev_to:
            return (
                datetime.datetime.combine(today, datetime.time.min),
                datetime.datetime.combine(prev_to, datetime.time.min),
            )

    # Start with this year's window. If today is already past its `to`,
    # the next occurrence is next year's. If today is INSIDE this year's
    # window, regen from today through `to`. Otherwise (today is before
    # `from`), regen from `from` through `to`.
    this_from, this_to = _window_for_anchor(today.year)
    if today > this_to:
        next_from, next_to = _window_for_anchor(today.year + 1)
        start = next_from
        end = next_to
    elif this_from <= today <= this_to:
        start = today
        end = this_to
    else:
        start = this_from
        end = this_to

    return (
        datetime.datetime.combine(start, datetime.time.min),
        datetime.datetime.combine(end, datetime.time.min),
    )


def regenerate_window_for_override(override: Dict[str, Any],
                                   horizon_days: int = 30) -> Dict[str, Any]:
    """One generation per station at a time: the window and the
    schedule tail are read under the station's lock, so an extender
    pass can't land between the read and the regen (wide review
    2026-10-01, S10)."""
    from krevon import scheduler as _scheduler
    with _scheduler.station_lock(override["station_name"]):
        return _regenerate_window_for_override(override, horizon_days)


def _regenerate_window_for_override(override: Dict[str, Any],
                                    horizon_days: int = 30) -> Dict[str, Any]:
    """Regenerate the affected portion of the schedule after an
    override has been written.

    Recurring overrides: regenerate from now to now + horizon_days
    Strategy: simple — clear & rebuild the future portion of the
    affected station's schedule. Cheap because LiquidSchedule.
    generate_range with replace_existing=True does exactly this,
    and the air-time refactor means count-side effects are nil.

    One-shot overrides: regenerate the one specific day window.

    Returns a summary dict the API layer can surface to the caller:
      { "station": str, "blocks_replaced": int, "window_start": iso,
        "window_end": iso, "reason": str }
    """
    from krevon.station_manager import StationManager
    from krevon import scheduler as _scheduler

    station = override["station_name"]
    sm = StationManager()
    station_conf = next(
        (s for s in sm.stations if s["network_name"] == station), None
    )
    if station_conf is None:
        _log.warning("regenerate: station %s not found, skipping", station)
        return {"station": station, "blocks_replaced": 0, "skipped": True,
                "reason": "station_not_found"}

    now = datetime.datetime.now()
    af = override.get("active_from")
    at = override.get("active_to")
    is_oneshot = (af and at and af == at)

    # Snap window_start DOWN to a grid boundary based on the station's
    # schedule_increment. Without this, regen starts at whatever wall-
    # clock instant the override-write API call landed at (e.g.
    # 10:03:37) and the resulting block chain carries that phase
    # offset forever. Subsequent overrides set on grid times (e.g.
    # 11:00) wouldn't naturally land on a current_mark — fixing this
    # at the source keeps schedules grid-aligned. The override hook
    # in liquid_schedule still has a tolerance window as a defensive
    # fallback if the chain ever drifts off-grid for any other reason.
    increment_min = int(station_conf.get("schedule_increment") or 30)

    def _snap_down(dt: datetime.datetime, minutes: int) -> datetime.datetime:
        """Return dt with seconds/microseconds zeroed and minute floored
        to the previous multiple of `minutes` past the hour."""
        snapped_min = (dt.minute // minutes) * minutes
        return dt.replace(minute=snapped_min, second=0, microsecond=0)

    # Distinguish four cases:
    #   - one-shot: af==at, regen that single day
    #   - bounded recurring (range mode): af!=at and both set, regen
    #     extends to cover the END of the range so the user sees
    #     "X blocks in window" right away even when the range starts
    #     beyond the default horizon (limited series weeks/months out)
    #   - annual: year-agnostic MM-DD range, regen the NEXT calendar
    #     occurrence of (af.MMDD → at.MMDD)
    #   - unbounded recurring: no af/at, regen the next horizon_days
    is_annual_row = bool(override.get("annual"))
    is_range = (af and at and af != at and not is_annual_row)
    if is_oneshot:
        try:
            day = datetime.date.fromisoformat(af)
        except ValueError:
            _log.warning("regenerate: bad active_from=%r on override %s",
                         af, override.get("id"))
            return {"station": station, "blocks_replaced": 0, "skipped": True,
                    "reason": "bad_active_from"}
        raw_start = max(
            now,
            datetime.datetime.combine(day, datetime.time.min),
        )
        window_start = _snap_down(raw_start, increment_min)
        window_end = datetime.datetime.combine(
            day + datetime.timedelta(days=1), datetime.time.min,
        )
        # A late change that runs past midnight (a 23:00 movie): the
        # window covers its whole run, rounded up to the grid, so the
        # next day's blocks it overlaps are rebuilt around it instead
        # of left in place on top of it (review 2026-10-03 P6).
        try:
            _st = datetime.datetime.strptime(
                str(override.get("start_time") or ""), "%H:%M").time()
            _end = datetime.datetime.combine(day, _st) + datetime.timedelta(
                minutes=int(override.get("duration_minutes") or 0))
            _up = _snap_down(_end, increment_min)
            if _up < _end:
                _up += datetime.timedelta(minutes=increment_min)
            window_end = max(window_end, _up)
        except (TypeError, ValueError):
            pass
        reason = f"one-shot override on {af}"
    elif is_annual_row:
        # Compute the NEXT calendar window (af.MMDD → at.MMDD) starting
        # at-or-after today. Year-wrap handled by the inner helper.
        try:
            from_dt, to_dt = _next_annual_window(now, af, at)
        except ValueError:
            _log.warning("regenerate: bad annual af=%r at=%r on override %s",
                         af, at, override.get("id"))
            return {"station": station, "blocks_replaced": 0, "skipped": True,
                    "reason": "bad_annual_range"}
        window_start = _snap_down(from_dt, increment_min)
        window_end = to_dt + datetime.timedelta(days=1)
        # Same +365 cap as range mode (annual ranges are at most a year long).
        max_end = now + datetime.timedelta(days=370)
        if window_end > max_end:
            window_end = max_end
        reason = (
            f"annual override ({af[5:10] if len(af) >= 10 else af} → "
            f"{at[5:10] if len(at) >= 10 else at}; next occurrence "
            f"{from_dt.date().isoformat()} → {to_dt.date().isoformat()})"
        )
    elif is_range:
        try:
            from_day = datetime.date.fromisoformat(af)
            to_day   = datetime.date.fromisoformat(at)
        except ValueError:
            _log.warning("regenerate: bad active_from/to on override %s", override.get("id"))
            return {"station": station, "blocks_replaced": 0, "skipped": True,
                    "reason": "bad_active_range"}
        # Start = max(now, active_from). End = day AFTER active_to so
        # we include the last day's airings. Capped at a sane upper
        # bound (1 year) to protect against absurdly long ranges.
        raw_start = max(now, datetime.datetime.combine(from_day, datetime.time.min))
        window_start = _snap_down(raw_start, increment_min)
        end_day = to_day + datetime.timedelta(days=1)
        # Clamp the end to <= now + 365 days so a typo'd
        # active_to=2099-12-31 doesn't trigger a year-long regen.
        max_end = now + datetime.timedelta(days=365)
        window_end = min(
            datetime.datetime.combine(end_day, datetime.time.min),
            max_end,
        )
        reason = f"range override ({af} → {at})"
    else:
        # Recurring (or no active range) — refresh from now forward.
        # Cap regen at horizon_days so we don't accidentally rebuild
        # months of schedule when only the next few weeks need it.
        window_start = _snap_down(now, increment_min)
        window_end = now + datetime.timedelta(days=horizon_days)
        reason = f"recurring override (horizon {horizon_days}d)"

    # Sequence-shift contract (2026-05-03): when an override
    # displaces a sequence-tagged block, the remaining future blocks
    # in that sequence must shift forward so episodes aren't skipped.
    # Stretch window_end out to cover the station's existing schedule
    # tail so the replace_existing=True regen rebuilds the entire
    # already-allocated future, not just the override's local window.
    # With the airtime-gated current_index advance also in place, the
    # generator's in-memory sequence cursor seeds from "next-to-air"
    # and refills slots correctly — including pushing the displaced
    # episode into the next available slot.
    #
    # Cap at now+365d as a safety against absurd schedule tails.
    #
    # OPTIMIZATION (2026-05-12): only do the tail extension when the
    # override window actually overlaps a sequence-tagged block. If
    # the window contains only tag-fills (or no blocks at all), there
    # are no sequence cursors to repair — extending to the schedule
    # tail just rebuilds months of identical content for no behavioral
    # gain, dragging the API call from <1s to 5-15s. The check is a
    # single indexed query.
    from krevon.liquid_io import LiquidIO as _LiquidIO
    from krevon.db_util import connect_db as _connect_db
    try:
        with _connect_db(_LiquidIO().db_path) as _conn:
            _cur = _conn.cursor()
            _cur.execute(
                "SELECT 1 FROM liquid_blocks "
                "WHERE station = ? AND start_time >= ? AND start_time < ? "
                "AND sequence_key IS NOT NULL LIMIT 1",
                (station, window_start, window_end),
            )
            _has_seq_in_window = _cur.fetchone() is not None
            _cur.close()
    except Exception as _ex:  # noqa: BLE001
        # On any DB hiccup default to the SAFE behavior (extend), so a
        # transient sqlite issue can't silently strand a sequence
        # displacement.
        _log.debug(
            "Sequence-in-window probe failed (assuming yes for safety): %s",
            _ex,
        )
        _has_seq_in_window = True

    if _has_seq_in_window:
        try:
            with _connect_db(_LiquidIO().db_path) as _conn:
                _cur = _conn.cursor()
                _cur.execute(
                    "SELECT MAX(end_time) FROM liquid_blocks WHERE station = ?",
                    (station,),
                )
                _row = _cur.fetchone()
                _cur.close()
            _max_end_str = _row[0] if _row else None
            if _max_end_str:
                try:
                    # SQLite returns datetime strings; parse with fromisoformat
                    if isinstance(_max_end_str, str):
                        _station_max_end = datetime.datetime.fromisoformat(_max_end_str)
                    else:
                        _station_max_end = _max_end_str
                    _ceiling = now + datetime.timedelta(days=365)
                    _shift_end = min(_station_max_end, _ceiling)
                    if _shift_end > window_end:
                        window_end = _shift_end
                        reason = f"{reason}; extended to schedule tail {window_end.isoformat(timespec='minutes')} (sequences in window)"
                except Exception as _ex:  # noqa: BLE001
                    _log.debug(
                        "Could not parse schedule tail end_time=%r: %s "
                        "(falling back to default window_end)",
                        _max_end_str, _ex,
                    )
        except Exception as _ex:  # noqa: BLE001
            _log.debug(
                "Schedule tail lookup failed (falling back to default "
                "window_end): %s", _ex,
            )
    else:
        reason = f"{reason}; no sequences in window — skipped tail extension"

    _scheduler.generate_range(
        station_conf, window_start, window_end, replace_existing=True,
    )
    # Refresh LiquidManager's in-memory schedule cache for this
    # station. LiquidManager is a Borg singleton that loads all
    # station schedules once at __init__; without an explicit refresh
    # here, get_play_point keeps walking the PRE-override block list
    # and the on-TV guide / now-showing panel display the displaced
    # underlying content (e.g. the Cheers ep that the Coco override
    # is replacing) instead of the override itself. The grid is
    # unaffected because it queries the DB directly. Surfaced via
    # operator-visible bug 2026-05-09.
    try:
        from krevon.liquid_manager import LiquidManager
        from krevon.liquid_api import LiquidAPI
        liquid = LiquidManager()
        liquid.schedules[station] = LiquidAPI.get_blocks(station_conf)
    except Exception as _ex:
        _log.warning(
            "regenerate: failed to refresh LiquidManager cache for %s "
            "(non-fatal, next process restart will pick up the new "
            "blocks): %s", station, _ex,
        )
    # Count ONLY blocks in the regenerated window (sched._blocks holds
    # every block for the station, not just the regen window — using
    # its length here was reporting "1481 blocks for one day" which
    # was confusing). Direct DB query against the station's window
    # gives the accurate count.
    from krevon.liquid_io import LiquidIO
    from krevon.db_util import connect_db
    with connect_db(LiquidIO().db_path) as connection:
        cursor = connection.cursor()
        cursor.execute(
            "SELECT COUNT(*) FROM liquid_blocks WHERE station = ? "
            "AND start_time >= ? AND start_time < ?",
            (station, window_start, window_end),
        )
        n = cursor.fetchone()[0]
        cursor.close()
    _log.info(
        "regenerated %s for [%s, %s) — %s, %d block(s) in window",
        station,
        window_start.isoformat(timespec="minutes"),
        window_end.isoformat(timespec="minutes"),
        reason, n,
    )
    return {
        "station": station,
        "blocks_in_window": n,
        "window_start": window_start.isoformat(timespec="minutes"),
        "window_end": window_end.isoformat(timespec="minutes"),
        "reason": reason,
    }
