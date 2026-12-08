"""HTTP API for the Programming overlay system.

Endpoints
---------
  Slot overrides
    GET    /programming/overrides                list (filterable)
    POST   /programming/overrides/preview        dry-run validate + warnings
    POST   /programming/overrides                create
    GET    /programming/overrides/{id}           get one
    PATCH  /programming/overrides/{id}           partial update
    DELETE /programming/overrides/{id}           delete

Tag-pool authoring (the legacy ``GET/POST/PATCH/PUT/DELETE
/programming/tags*`` and ``/programming/items/tags*`` endpoints)
was removed in Phase 3.5. Tag pools are now authored exclusively
via the global_tags subsystem (``/static/tags.html`` →
``/tags`` HTTP API). Override source_refs are global_tag UUIDs.

The legacy ``ProgrammingIO`` Python class still exists and is used
internally by:
  - ``krevon.programming.picker`` (legacy fallback when a
    source_ref is a name not a UUID — currently 0 such rows in
    production after Phase 3.5 rewrite)
  - ``krevon.programming.overrides.validate_referenced_entities``
    (same fallback path)
  - ``krevon.server.api.ppv`` (PPV listings cross-reference the
    legacy tag_assignments pool)

The legacy ``tags`` and ``tag_assignments`` tables are scheduled
for removal in Phase 3c along with the ProgrammingIO Python
methods that exclusively wrote to them.

All write endpoints require master role per the existing
role_guard.require_master() pattern.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from krevon.auth import require_admin
from krevon.programming_io import ProgrammingIO
from krevon.server.api.role_guard import require_master
from krevon.strftime_portable import strftime as _strftime

router = APIRouter(prefix="/programming", tags=["programming"])
_log = logging.getLogger("Krevon.programming_api")


# ----------------------------------------------------------------------
# Slot overrides
# ----------------------------------------------------------------------


_TIMING_FIELDS = {"start_time", "active_from", "active_to", "annual",
                  "day_of_week", "duration_minutes", "station_name"}


def _validate_and_translate(payload, *, is_update=False, existing=None):
    """Run validation passes, translate ValidationError → 400."""
    from krevon.programming.overrides import (
        validate, validate_referenced_entities, validate_lead_time,
        ValidationError,
    )
    try:
        cleaned = validate(payload, is_update=is_update, existing=existing)
        validate_referenced_entities(cleaned, existing=existing)
        # The lead-time rule is about WHEN a change airs. An edit that
        # moves nothing in time — switching it off at 7:55 for an 8:00
        # change, a new banner — was refused with "at least 10 minutes
        # lead time" while Delete went through (review 2026-10-03).
        if not is_update or _TIMING_FIELDS & set(cleaned):
            validate_lead_time(cleaned, existing=existing)
        return cleaned
    except ValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))


def _trigger_regen(override_dict):
    """Regenerate the affected schedule window after an override
    write. Errors get logged but don't fail the API call — the
    override is saved either way; user can manually regen if
    needed."""
    from krevon.programming.overrides import regenerate_window_for_override
    try:
        result = regenerate_window_for_override(override_dict)
    except Exception as e:
        _log.exception("Surgical regen failed: %s", e)
        return {"error": str(e)}
    # /summary cache invalidation so the admin portal's status
    # counts refresh immediately after an override-driven regen.
    # (Code review 2026-05-13 P1 #44.)
    try:
        from krevon.server.api.summary import invalidate_summary_cache
        invalidate_summary_cache()
    except Exception:
        pass
    return result


def _trigger_regen_async(
    override_dict: dict, *, action: str,
) -> tuple:
    """Start a daemon thread that runs `_trigger_regen` and publishes
    its outcome to the `regen_progress` singleton. Returns
    `(task_id, deduped: bool)` — when `deduped=True` the caller
    should surface "already-running" UX and skip kicking off a
    second worker. Caller embeds the task_id in its endpoint
    response; clients poll `/overrides/regen-status?task_id=<id>`
    to track completion.

    Per-station dedup (added 2026-05-13 per code review P0 #8):
    if a regen for the same station is already running, return its
    existing task_id with `deduped=True` instead of spawning a
    parallel worker. The V2 generator serializes all writes for a
    station behind a 30-60s writer lock, so a second concurrent
    regen would just queue up against the lock and risk
    `database is locked`. Build.py's `/build/schedule/generate`
    path already had this dedup (3440e5c); the override CRUD path
    didn't.

    Spec: backlog/override_regen_async.md Layer 2 (opt-in async via
    `?async=true` query param on the create/patch/delete endpoints).
    """
    import threading
    from krevon import regen_progress as _rp
    progress = _rp.get()

    station = override_dict.get("station_name")
    existing_tid = progress.find_running_for_station(station)
    # A regen already running for the station read its overrides when
    # it started — this change isn't in it. Queue this regen to run
    # right after it, inside the same task, so the caller polling that
    # task sees "done" only once the change is laid in (review
    # 2026-10-03 P5: it used to be dropped while the toast said
    # "Schedule updated").
    if existing_tid and progress.add_followup(
            existing_tid, lambda: _trigger_regen(override_dict)):
        return existing_tid, True

    task_id = progress.start_run(
        override_id=override_dict.get("id"),
        station=station,
        action=action,
    )

    def _worker():
        try:
            result = _trigger_regen(override_dict)
            progress.finish_run(task_id, result=result)
        except Exception as e:  # noqa: BLE001
            _log.exception("Async regen worker failed: %s", e)
            progress.finish_run(task_id, error=repr(e))

    t = threading.Thread(
        target=_worker, name=f"krevon-regen-{task_id[:8]}", daemon=True,
    )
    t.start()
    return task_id, False


def _detect_override_orphan_continued_cells(override_dict):
    """Grid cells left without their show by this override: authored
    `{"event": "continued"}` cells whose head the override replaces,
    and that no rule or other override airs in.

    The generator never leaves such cells blank: a cell a rule fills
    airs that rule, and an orphaned one airs the station's fallback
    pool (2026-10-03 — blocks no longer pad onward with commercials).
    So this is information, not a reason to refuse the save — the old
    "would leave blank space" block refused valid changes on every
    rules-built station.

    Returns list of {slot, minutes_padded, head_slot} dicts (one per
    orphaned cell; the key name is historical), or empty list.
    """
    import datetime as _dt
    from krevon.station_io import StationIO

    station = override_dict.get("station_name")
    af = override_dict.get("active_from")
    st = override_dict.get("start_time")
    dur = override_dict.get("duration_minutes")
    if not (station and af and st and dur):
        return []
    try:
        start_dt = _dt.datetime.fromisoformat(f"{af}T{st}:00")
        end_dt = start_dt + _dt.timedelta(minutes=int(dur))
    except Exception:
        return []
    try:
        ok, raw, err = StationIO().read_raw_station_config(station)
        if not ok or not raw:
            return []
        sc = raw.get("station_conf") or raw
        increment_min = int(sc.get("schedule_increment") or 30)
    except Exception as e:
        _log.warning("orphan-cell detection: station lookup failed: %s", e)
        return []
    cell_seconds = increment_min * 60
    DAYS = ["monday","tuesday","wednesday","thursday","friday","saturday","sunday"]

    def _cell_at(dt):
        day = DAYS[dt.weekday()]
        hr = dt.strftime("%H:%M")
        return (sc.get(day) or {}).get(hr)

    def _claimed(dt):
        """A rule or another override starts in this cell."""
        try:
            return bool(ProgrammingIO().find_overrides_starting_at(
                station, dt, tolerance_minutes=0))
        except Exception:  # noqa: BLE001 — can't tell: report the cell
            return False

    orphans = []
    cur = end_dt
    # Walk forward up to a generous safety bound (24h of cells)
    safety = (24 * 60) // increment_min
    while safety > 0:
        safety -= 1
        cell = _cell_at(cur)
        if not cell or cell.get("event") != "continued":
            break
        if _claimed(cur):
            break       # that cell airs its own rule: nothing padded
        # Walk backward to find the head (first non-continued cell)
        back = cur - _dt.timedelta(seconds=cell_seconds)
        head_dt = None
        back_safety = 12  # heads can't be more than 12 cells away in practice
        while back_safety > 0:
            back_safety -= 1
            back_cell = _cell_at(back)
            if back_cell is None:
                break
            if back_cell.get("event") != "continued":
                head_dt = back
                break
            back -= _dt.timedelta(seconds=cell_seconds)
        if head_dt is not None and start_dt <= head_dt < end_dt:
            orphans.append({
                "slot": cur.isoformat(timespec="minutes"),
                "minutes_padded": increment_min,
                "head_slot": head_dt.isoformat(timespec="minutes"),
            })
        cur += _dt.timedelta(seconds=cell_seconds)
    return orphans


def _check_override_shadowed(override_dict):
    """What happens when a one-time change starts INSIDE a block that
    is already scheduled across that time. Depends on what the block
    is (verified on a schedule copy, 2026-10-03):

      * day-part FILL programming gives way — it is shortened or
        swapped for something that fits, and the change airs (info);
      * an APPOINTMENT (a slot rule or another one-time change) keeps
        its slot — the earlier block wins and the change does not air
        (warning);
      * a block that is ON THE AIR right now is never cut into
        (warning).

    The old check said "will not air" for all three; 231 of the 240
    live rules are fills, so it was usually wrong.

    Returns a warning dict, or None.
    """
    import datetime as _dt

    from krevon.db_util import connect_db
    from krevon.liquid_io import LiquidIO

    station = override_dict.get("station_name")
    af = override_dict.get("active_from")  # 'YYYY-MM-DD'
    st = override_dict.get("start_time")   # 'HH:MM'
    if not (station and af and st):
        return None
    target = f"{af} {st}:00"
    kind = None
    try:
        with connect_db(LiquidIO().db_path) as conn:
            row = conn.execute(
                "SELECT id, start_time, end_time, title, override_id "
                "FROM liquid_blocks "
                "WHERE station = ? AND start_time < ? AND end_time > ? "
                "ORDER BY start_time DESC LIMIT 1",
                (station, target, target),
            ).fetchone()
            if row and row[4]:
                try:
                    k = conn.execute(
                        "SELECT r.kind FROM station_slot_overrides o "
                        "JOIN programming_rules r ON r.uuid = o.rule_uuid "
                        "WHERE o.id = ?", (row[4],)).fetchone()
                    kind = k[0] if k else None
                except Exception:  # noqa: BLE001 — tables absent: unknown
                    kind = None
            if row and row[4] and kind is None:
                # A rule saved since this block was laid recompiled its
                # override rows under new ids: ask which rule claims
                # the block's cell NOW (review 2026-10-03 P7 — the
                # preview called a fill an appointment until a Rebuild).
                kind = _rule_kind_at(conn, station, row[1])
    except Exception as e:
        _log.warning("override-shadow check failed (non-fatal): %s", e)
        return None
    if not row:
        return None
    bid, bst, bend, btitle, _oid = row
    t0, t1 = str(bst)[11:16], str(bend)[11:16]
    now = _dt.datetime.now().isoformat(sep=" ", timespec="seconds")
    base = {
        "shadowing_block": {
            "id": bid, "start_time": bst, "end_time": bend, "title": btitle,
        },
        "override_target": target,
    }
    back_to_back = False
    try:
        from krevon import commercials_mode as _cm
        from krevon.station_manager import StationManager
        back_to_back = _cm.is_back_to_back(StationManager().station_by_name(station) or {})
    except Exception:  # noqa: BLE001
        pass
    if back_to_back and not (str(bst) <= now < str(bend)) and kind == "fill":
        # A back-to-back run (2026-12-07): the episode on then plays to
        # its end and the change starts at the run's next break.
        return dict(base, type="after_the_episode_on", severity="info",
                    message=(f"'{btitle}' ({t0}–{t1}) plays to its end; this "
                             f"change starts right after it, and the rest of "
                             f"the day follows on."))
    if str(bst) <= now < str(bend):
        return dict(base, type="shadowed_by_airing_block", severity="warning",
                    message=(f"'{btitle}' ({t0}–{t1}) is on the air right "
                             f"now and is never cut into, so this change "
                             f"will not air. Start it at {t1} or later."))
    if kind == "fill":
        return dict(base, type="shortens_fill_block", severity="info",
                    message=(f"This change starts inside '{btitle}' "
                             f"({t0}–{t1}), which is background programming. "
                             f"That show will be shortened or swapped for "
                             f"something that fits, and this change airs at "
                             f"{st}."))
    return dict(base, type="shadowed_by_multi_cell_block", severity="warning",
                message=(f"This change starts inside '{btitle}' ({t0}–{t1}), "
                         f"which is already scheduled across that time. The "
                         f"earlier show keeps its slot, so this change will "
                         f"not air. Start it at {t0} instead, or at {t1} or "
                         f"later."))


def _rule_kind_at(conn, station: str, block_start) -> Optional[str]:
    """The kind ('slot' / 'fill') of the rule whose compiled override
    starts at `block_start` on `station` today, or None."""
    import datetime as _dt
    try:
        when = block_start if isinstance(block_start, _dt.datetime) \
            else _dt.datetime.fromisoformat(str(block_start))
    except (TypeError, ValueError):
        return None
    day = when.strftime("%A").lower()
    date = when.date().isoformat()
    try:
        k = conn.execute(
            "SELECT r.kind FROM station_slot_overrides o "
            "JOIN programming_rules r ON r.uuid = o.rule_uuid "
            "WHERE o.station_name = ? AND o.start_time = ? AND o.enabled "
            "AND (o.day_of_week = ? OR (o.day_of_week IS NULL "
            "AND o.active_from = ?)) "
            "AND (o.active_from IS NULL OR o.active_from <= ? OR o.annual) "
            "AND (o.active_to IS NULL OR o.active_to >= ? OR o.annual) "
            "ORDER BY CASE r.kind WHEN 'slot' THEN 0 ELSE 1 END LIMIT 1",
            (station, when.strftime("%H:%M"), day, date, date, date),
        ).fetchone()
    except Exception:  # noqa: BLE001 — tables absent: unknown
        return None
    return k[0] if k else None


@router.get("/overrides")
def list_overrides(station: str = None, enabled_only: bool = False,
                   include_rule_compiled: bool = False):
    """List slot overrides. Optional ?station=... filter and
    ?enabled_only=true to hide disabled rows.

    Rule-compiled rows (rule_uuid set) are HIDDEN by default
    (2026-09-25): they are machine-generated artifacts of
    Lineup rules — the rules ARE the schedule and live on the Lineup
    page. The Overrides tab is for hand-made, special-occasion
    placements only. ?include_rule_compiled=true exposes the
    compiled rows for debugging."""
    rows = ProgrammingIO().list_overrides(
        station_name=station, enabled_only=enabled_only,
    )
    if not include_rule_compiled:
        rows = [r for r in rows if not r.get("rule_uuid")]
    for r in rows:
        if not r.get("rule_uuid"):
            try:
                r["air_status"] = _override_air_status(r)
            except Exception as e:  # noqa: BLE001 — a status, never a failure
                _log.debug("air status for override %s: %s", r.get("id"), e)
    return rows


def _override_air_status(ov: dict) -> Optional[dict]:
    """Will this one-time change actually air? Read from the schedule
    itself (the block carrying its override_id), not assumed: the list
    used to show a check mark on a change an earlier appointment had
    displaced (audit 2026-10-03).

    {"state": "airs" | "aired" | "wont_air" | "missed" | "pending",
     "text": ...} — None for disabled, annual or recurring rows."""
    import datetime as _dt

    from krevon.db_util import connect_db
    from krevon.liquid_io import LiquidIO

    af, at = ov.get("active_from"), ov.get("active_to")
    if not ov.get("enabled") or ov.get("annual") or not af or af != at:
        return None
    try:
        start = _dt.datetime.fromisoformat(f"{af}T{ov['start_time']}:00")
    except (KeyError, TypeError, ValueError):
        return None
    day0 = f"{af} 00:00:00"
    day1 = (start.date() + _dt.timedelta(days=1)).isoformat() + " 00:00:00"
    with connect_db(LiquidIO().db_path) as conn:
        blk = conn.execute(
            "SELECT start_time, end_time FROM liquid_blocks "
            "WHERE override_id = ? AND start_time >= ? AND start_time < ? "
            "ORDER BY start_time LIMIT 1",
            (ov["id"], day0, day1)).fetchone()
        horizon = conn.execute(
            "SELECT MAX(end_time) FROM liquid_blocks WHERE station = ?",
            (ov["station_name"],)).fetchone()[0]
    past = start < _dt.datetime.now()
    if blk:
        span = f"{str(blk[0])[11:16]}–{str(blk[1])[11:16]}"
        return {"state": "aired" if past else "airs",
                "text": f"Aired {span}" if past else f"Airs {span}"}
    if past:
        return {"state": "missed", "text": "Did not air"}
    if not horizon or str(horizon) <= start.isoformat(sep=" "):
        return {"state": "pending",
                "text": "Not scheduled yet — the schedule doesn't reach "
                        "that date"}
    why = _check_override_shadowed(ov)
    if why and why.get("severity") == "warning":
        b = why["shadowing_block"]
        return {"state": "wont_air",
                "text": (f"Won't air — inside '{b['title']}' "
                         f"({str(b['start_time'])[11:16]}–"
                         f"{str(b['end_time'])[11:16]})")}
    return {"state": "wont_air",
            "text": "Won't air — not in the schedule for that time"}


def _override_wakes_station(ov: dict) -> Optional[str]:
    """Windows text when a manual override sits on AUTHORED sign-off
    hours. Manual placements always air (specificity + explicit
    consent, 2026-09-26) — this is the courtesy note, not a gate."""
    try:
        from datetime import date as _date

        from krevon.station_io import StationIO
        ok, raw, _err = StationIO().read_raw_station_config(
            ov.get("station_name") or "")
        if not ok or not raw:
            return None
        sc = raw.get("station_conf") or raw

        def _mins(t):
            h, m = str(t).split(":")[:2]
            return int(h) * 60 + int(m)

        if ov.get("day_of_week"):
            days = [ov["day_of_week"]]
        elif (ov.get("active_from") and ov.get("active_from") == ov.get("active_to")
                and not ov.get("annual")):
            days = [_VALID_DAYS[_date.fromisoformat(ov["active_from"]).weekday()]]
        else:
            days = list(_VALID_DAYS)
        rs = _mins(ov["start_time"])
        re_ = rs + int(ov.get("duration_minutes") or 30)
        day_hits = {}
        for day in days:
            cells = sc.get(day) or {}
            hit = sorted(_mins(t) for t, v in cells.items()
                         if isinstance(v, dict)
                         and v.get("event") in ("offair", "signoff")
                         and rs <= _mins(t) < re_)
            if hit:
                day_hits[day] = (hit[0], hit[-1] + 30)
        return _contest_windows_txt(day_hits) if day_hits else None
    except Exception:  # noqa: BLE001
        return None


_SINGLE_DATE_MSG = (
    "A one-time change is for a single date. For something that repeats "
    "or runs for a stretch of dates, create a rule on the Lineup page — "
    "it has Active dates (from / until) and an Every year option.")


def _require_single_date(row: dict) -> None:
    """A hand-made override is a ONE-TIME change: one date, not weekly,
    not a date range, not annual (2026-10-03: the others are blocked).
    The page has only offered a single date since Lineup rules arrived;
    the API still accepted the older repeating shapes, which the
    scheduler ranks against rules by save order — the accident the
    claim stack exists to prevent. Rule-compiled rows never come
    through here (programming_rules writes them directly)."""
    af, at = row.get("active_from"), row.get("active_to")
    if row.get("annual") or not af or not at or af != at:
        raise HTTPException(status_code=400, detail=_SINGLE_DATE_MSG)


def _build_warnings(override_dict):
    """Return list of warnings about a (potential or saved) override —
    used by both the preview endpoint (pre-save) and create/update
    endpoints (post-save) so the UI gets a consistent shape."""
    warnings = []
    # A change that is switched off airs nowhere: no notes about what it
    # would cover (the banner used to say a disabled change "airs at
    # 20:30").
    if override_dict.get("enabled") in (0, False):
        return warnings
    shadow = _check_override_shadowed(override_dict)
    if shadow:
        warnings.append(shadow)
    wake = _override_wakes_station(override_dict)
    if wake:
        warnings.append({
            "type": "wakes_station",
            "severity": "info",
            "message": (f"The station is normally off the air {wake} — "
                        f"this placement airs anyway, then the sign-off "
                        f"resumes."),
        })
    orphans = _detect_override_orphan_continued_cells(override_dict)
    if orphans:
        total_min = sum(o["minutes_padded"] for o in orphans)
        until = orphans[-1]["slot"][11:16]
        try:
            import datetime as _dt
            until = (_dt.datetime.fromisoformat(orphans[-1]["slot"])
                     + _dt.timedelta(minutes=orphans[-1]["minutes_padded"])
                     ).strftime("%H:%M")
        except Exception:  # noqa: BLE001
            pass
        warnings.append({
            "type": "continued_cells_to_fallback",
            "severity": "info",
            "message": (
                f"This change replaces the start of a longer show, and "
                f"nothing else is scheduled for the rest of that show's "
                f"time. Those {total_min} minutes, to {until}, will air "
                f"the station's fallback programming."
            ),
            "padded_cells": orphans,
        })
    return warnings


@router.post("/overrides/preview", dependencies=[Depends(require_admin)])
async def preview_override(request: Request):
    """Dry-run validation + warning surface for an override BEFORE
    committing it. Same payload shape as POST /overrides; returns
    ``{"warnings": [...]}`` without persisting anything or running
    a regen. Lets the UI show a confirmation modal when the override
    would create off-air gaps or be silently shadowed."""
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    cleaned = _validate_and_translate(body)
    _require_single_date(cleaned)
    return {"warnings": _build_warnings(cleaned)}


@router.post("/overrides", status_code=201, dependencies=[Depends(require_admin)])
async def create_override(request: Request):
    """Create a slot override.

    Body fields (required): station_name, start_time (HH:MM),
        duration_minutes, source_type, source_ref
    Optional: day_of_week, active_from, active_to, label,
        banner_image_path, intro_clip_path,
        min_days_between_repeats (default 7), enabled (default true),
        annual (default false — when true, the YEAR portion of
        active_from/active_to is ignored and the override fires every
        year between those MM-DD dates; supports year-wrapping ranges
        like Dec 15 → Jan 5)

    Triggers surgical regeneration of the affected schedule window
    after save.

    **Default (sync):** blocks until regen completes. Returns
    ``{"override": <row>, "regen": <summary>, "warnings": [...]}``.
    Layer 1 from 2026-05-03 wraps the regen in `asyncio.to_thread`
    so the asyncio event loop stays free for other requests during
    the 5-15s regen.

    **Opt-in async (`?async=true`):** kicks regen in a daemon
    thread, returns immediately with
    ``{"override": <row>, "regen": {"queued": true, "task_id": "<uuid>"},
       "warnings": [...]}``. Client polls
    `GET /overrides/regen-status?task_id=<id>` for the eventual
    result. Spec: backlog/override_regen_async.md Layer 2.
    """
    require_master()
    async_mode = request.query_params.get("async", "").lower() in ("1", "true", "yes")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    cleaned = _validate_and_translate(body)
    _require_single_date(cleaned)
    try:
        created = ProgrammingIO().create_override(**cleaned)
    except Exception as e:
        _log.exception("create_override failed: %s", e)
        raise HTTPException(status_code=500, detail="Save failed. See server logs for details.")
    if async_mode:
        task_id, deduped = _trigger_regen_async(created, action="create")
        return {
            "override": created,
            "regen": {
                "queued": True,
                "task_id": task_id,
                "deduped": deduped,
                "status_url": f"/overrides/regen-status?task_id={task_id}",
            },
            "warnings": _build_warnings(created),
        }
    # Default: synchronous, with Layer 1's to_thread to keep the
    # event loop free for other requests during the 5-15s regen.
    regen = await asyncio.to_thread(_trigger_regen, created)
    return {"override": created, "regen": regen, "warnings": _build_warnings(created)}


@router.get("/overrides/regen-status")
def regen_status(task_id: Optional[str] = None):
    """Poll the result of an async override-regen.

    Pass `?task_id=<id>` to get one task's state. Without `task_id`,
    returns the singleton's full snapshot (latest task_id + history
    of the last N tasks) for diagnostics.

    Open-read endpoint — no auth gate. Same poll discipline as
    `/library/rebuild/status` and `/library/enrich/status`.

    Per-task shape:
      {
        "task_id": str,
        "state": "running"|"done"|"error",
        "override_id": int|null,
        "station": str|null,
        "action": "create"|"patch"|"delete",
        "trigger": str,
        "started_at": iso, "finished_at": iso|null,
        "result": {...} | null,   # regen summary on done
        "error": str | null,
      }

    Spec: backlog/override_regen_async.md Layer 2.
    """
    from krevon import regen_progress as _rp
    progress = _rp.get()
    if task_id:
        t = progress.get(task_id)
        if t is None:
            raise HTTPException(
                status_code=404,
                detail=f"Unknown task_id {task_id}. May have been "
                       f"evicted from history (only the last ~10 are kept).",
            )
        return t
    return progress.snapshot()

@router.get("/overrides/{override_id}")
def get_override(override_id: int):
    o = ProgrammingIO().get_override(override_id)
    if o is None:
        raise HTTPException(status_code=404, detail=f"Override {override_id} not found.")
    return o


@router.patch("/overrides/{override_id}", dependencies=[Depends(require_admin)])
async def patch_override(override_id: int, request: Request):
    """Partial update — only fields present in the body change.
    Triggers regen of the affected window (current state, in case
    timing/range changed).

    Sync / async modes identical to `create_override` — pass
    `?async=true` to get the queued + task_id response.
    """
    require_master()
    async_mode = request.query_params.get("async", "").lower() in ("1", "true", "yes")
    existing = ProgrammingIO().get_override(override_id)
    if existing is None:
        raise HTTPException(status_code=404, detail=f"Override {override_id} not found.")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    cleaned = _validate_and_translate(body, is_update=True, existing=existing)
    # A hand-made row stays a single date through an edit. Rule-compiled
    # rows belong to their rule; switching a row on or off changes no
    # dates and is always allowed.
    if not existing.get("rule_uuid") and (
            {"active_from", "active_to", "annual", "day_of_week"} & set(cleaned)):
        _require_single_date({**existing, **cleaned})
    updated = ProgrammingIO().update_override(override_id, **cleaned)
    if updated is None:
        # Race: row deleted between the existence check and update
        raise HTTPException(status_code=404, detail=f"Override {override_id} not found.")
    if async_mode:
        task_id, deduped = _trigger_regen_async(updated, action="patch")
        return {
            "override": updated,
            "regen": {
                "queued": True,
                "task_id": task_id,
                "deduped": deduped,
                "status_url": f"/overrides/regen-status?task_id={task_id}",
            },
            "warnings": _build_warnings(updated),
        }
    regen = await asyncio.to_thread(_trigger_regen, updated)
    return {"override": updated, "regen": regen, "warnings": _build_warnings(updated)}


@router.delete("/overrides/{override_id}", status_code=200, dependencies=[Depends(require_admin)])
async def delete_override(override_id: int, request: Request):
    """Delete a slot override. Triggers regen of the window the
    override would have applied to so catalog scheduling refills it.

    Sync / async modes identical to `create_override` — pass
    `?async=true` to get the queued + task_id response.

    Handler is `async def` + `asyncio.to_thread` for the regen,
    matching create/patch. Originally `def` (relied on FastAPI's
    threadpool) — flipped 2026-05-13 per code review P0 #7 so the
    three CRUD endpoints have a consistent shape and so the event
    loop isn't a threadpool slot away from blocking.
    """
    require_master()
    async_mode = request.query_params.get("async", "").lower() in ("1", "true", "yes")
    existing = ProgrammingIO().get_override(override_id)
    if existing is None:
        raise HTTPException(status_code=404, detail=f"Override {override_id} not found.")
    deleted = ProgrammingIO().delete_override(override_id)
    if not deleted:
        # Race
        raise HTTPException(status_code=404, detail=f"Override {override_id} not found.")
    # Use the snapshot (pre-delete) to drive the regen so we can
    # find the right station + window even though the row is gone.
    if async_mode:
        task_id, deduped = _trigger_regen_async(existing, action="delete")
        return {
            "deleted": True,
            "regen": {
                "queued": True,
                "task_id": task_id,
                "deduped": deduped,
                "status_url": f"/overrides/regen-status?task_id={task_id}",
            },
        }
    regen = await asyncio.to_thread(_trigger_regen, existing)
    return {"deleted": True, "regen": regen}



# ======================================================================
# Programming RULES (Lineup) — the declarative layer above overrides.
# 2026-09-24, Phase 1 (backlog: programming_rules_and_studio.md).
# Rules compile into slot overrides + auto-managed sequences via
# krevon.programming_rules; the scheduler only ever sees the compiled
# artifacts. The existing grid/overrides surface is untouched.
# ======================================================================

_VALID_DAYS = ("monday", "tuesday", "wednesday", "thursday",
               "friday", "saturday", "sunday")


def _validate_rule_payload(payload: dict, *, is_update: bool = False,
                           existing: Optional[dict] = None) -> dict:
    """Field validation for rule create/patch. Returns the cleaned
    subset. Raises HTTPException(400) on bad input."""
    import re as _re
    cleaned: dict = {}

    def bad(msg):
        raise HTTPException(status_code=400, detail=msg)

    if "station_name" in payload or not is_update:
        station = (payload.get("station_name") or "").strip()
        if not station:
            bad("station_name is required")
        from krevon.station_manager import StationManager
        names = {s.get("network_name") for s in StationManager().stations}
        if station not in names:
            bad(f"Unknown station {station!r}")
        cleaned["station_name"] = station

    if "source_type" in payload or not is_update:
        stype = (payload.get("source_type") or "show").strip()
        if stype not in ("show", "tag_pool", "folder"):
            bad("source_type must be 'show', 'tag_pool' or 'folder'")
        cleaned["source_type"] = stype
    eff_type = cleaned.get("source_type") \
        or (existing or {}).get("source_type") or "show"

    if ("source_ref" in payload or not is_update) and eff_type == "folder":
        # A folder of shows (2026-12-07): the shows, in the owner's order
        # (a list, or the same as JSON text).
        import json as _json
        raw = payload.get("source_ref")
        if isinstance(raw, str):
            try:
                raw = _json.loads(raw)
            except ValueError:
                bad("a folder's source_ref is a list of shows")
        if not isinstance(raw, list):
            bad("a folder's source_ref is a list of shows")
        shows = []
        for sh in raw:
            sh = str(sh or "").strip()
            if sh and sh not in shows:
                shows.append(sh)
        if not shows:
            bad("a folder needs at least one show")
        from krevon.programming_rules import _show_episode_files
        for sh in shows:
            if not _show_episode_files(sh):
                bad(f"Show {sh!r} has no episodes in the library")
        cleaned["source_ref"] = _json.dumps(shows)
    elif "source_ref" in payload or not is_update:
        ref = (payload.get("source_ref") or "").strip()
        if not ref:
            bad("source_ref is required")
        if eff_type == "tag_pool":
            # Same existence check the grid editor's overrides use
            # (global_tags UUID or legacy tag name).
            from krevon.programming.overrides import (
                validate_referenced_entities, ValidationError)
            try:
                validate_referenced_entities(
                    {"source_type": "tag_pool", "source_ref": ref})
            except ValidationError as e:
                bad(str(e))
        else:
            from krevon.programming_rules import _show_episode_files
            if not _show_episode_files(ref):
                bad(f"Show {ref!r} has no episodes in the library")
        cleaned["source_ref"] = ref

    if "days" in payload or not is_update:
        days = payload.get("days") or []
        if isinstance(days, str):
            days = [d for d in days.split(",") if d]
        days = [str(d).strip().lower() for d in days]
        if any(d not in _VALID_DAYS for d in days):
            bad(f"days must be a subset of {list(_VALID_DAYS)}")
        # canonical order, deduped (may be EMPTY for one-shot rules —
        # cross-checked below)
        cleaned["days"] = [d for d in _VALID_DAYS if d in days]

    if "start_time" in payload or not is_update:
        st = (payload.get("start_time") or "").strip()
        if not _re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", st):
            bad("start_time must be HH:MM (24h)")
        cleaned["start_time"] = st

    if "duration_minutes" in payload or not is_update:
        try:
            dur = int(payload.get("duration_minutes"))
        except Exception:
            bad("duration_minutes must be an integer")
        if not (1 <= dur <= 24 * 60):
            bad("duration_minutes out of range")
        cleaned["duration_minutes"] = dur

    if "order_mode" in payload or not is_update:
        om = (payload.get("order_mode") or ("shuffle" if eff_type == "folder"
                                            else "sequential")).strip()
        if eff_type == "folder":
            from krevon.programming_rules import FOLDER_ORDERS
            if om not in FOLDER_ORDERS:
                bad("a folder's order_mode must be 'shuffle', 'rotate' or 'one_at_a_time'")
        elif om not in ("sequential", "shuffle"):
            bad("order_mode must be 'sequential' or 'shuffle'")
        cleaned["order_mode"] = om
    # Tag pools have no episode order — they're LRU-shuffled by the
    # picker. Coerce so a tag rule can never claim 'sequential'.
    if eff_type == "tag_pool":
        cleaned["order_mode"] = "shuffle"

    if "kind" in payload or not is_update:
        kind = (payload.get("kind") or "slot").strip()
        if kind not in ("slot", "fill"):
            bad("kind must be 'slot' (appointment) or 'fill' (day-part)")
        cleaned["kind"] = kind
    eff_kind = cleaned.get("kind") or (existing or {}).get("kind") or "slot"
    if eff_kind == "fill":
        if "end_time" in payload or not is_update:
            et = (payload.get("end_time") or "").strip()
            # 24:00 = runs until midnight (the end of the day, never
            # 00:00 — an overnight day-part is still two fills).
            if not _re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d|24:00", et):
                bad("fill rules need end_time as HH:MM (24h, or 24:00 "
                    "for midnight)")
            st_eff = cleaned.get("start_time") \
                or (existing or {}).get("start_time") or ""
            if st_eff and et <= st_eff:
                bad("end_time must be after start_time (an overnight "
                    "day-part is two fill rules)")
            cleaned["end_time"] = et
    else:
        cleaned["end_time"] = None
        # A slot crossing midnight is invisible to every save gate
        # (contests, off-air, conf-orphan checks all reason within one
        # day) — mirror the fill message and refuse it outright. The
        # check covers EVERY effective start: the default start_time
        # AND each per-day day_times entry (review 2026-09-27:
        # a 20:00 rule with day_times.saturday=23:00 slipped through).
        if "start_time" in payload or "duration_minutes" in payload \
                or "day_times" in payload or not is_update:
            st_eff = (cleaned.get("start_time")
                      or (existing or {}).get("start_time") or "")
            dur_eff = cleaned.get("duration_minutes",
                                  (existing or {}).get("duration_minutes"))
            # payload day_times hasn't been cleaned yet at this point
            # in the validator — read it raw when the patch carries it.
            dt_eff = (payload.get("day_times") if "day_times" in payload
                      else (existing or {}).get("day_times")) or {}
            if not isinstance(dt_eff, dict):
                dt_eff = {}
            starts = [st_eff] + [v for v in dt_eff.values() if v]
            if dur_eff:
                for st_c in starts:
                    if not st_c:
                        continue
                    try:
                        h, m = str(st_c).split(":")[:2]
                        if int(h) * 60 + int(m) + int(dur_eff) > 1440:
                            bad("a slot can't cross midnight (an "
                                "overnight run is two rules)")
                            break
                    except ValueError:
                        pass

    if "label" in payload:
        lbl = str(payload.get("label") or "").strip()
        if len(lbl) > 60:
            bad("label must be 60 characters or fewer")
        cleaned["label"] = lbl or None

    if "day_times" in payload:
        dt = payload.get("day_times")
        if dt in (None, {}, ""):
            cleaned["day_times"] = None
        else:
            if not isinstance(dt, dict):
                bad("day_times must be a {day: 'HH:MM'} object")
            out_dt = {}
            for d, t in dt.items():
                d = str(d).strip().lower()
                if d not in _VALID_DAYS:
                    bad(f"day_times: unknown day {d!r}")
                t = str(t or "").strip()
                if not _re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t):
                    bad(f"day_times[{d}] must be HH:MM (24h)")
                out_dt[d] = t
            cleaned["day_times"] = out_dt or None

    if "rerun_of" in payload:
        ro = str(payload.get("rerun_of") or "").strip() or None
        if ro:
            prim = ProgrammingIO().get_rule(ro)
            if prim is None:
                bad("rerun_of: no such rule")
            station_eff = cleaned.get("station_name") \
                or (existing or {}).get("station_name")
            if prim["station_name"] != station_eff:
                bad("rerun_of must reference a rule on the same station")
            if prim.get("source_type") == "tag_pool":
                bad("rerun_of must reference a show rule")
            if prim.get("order_mode") != "sequential":
                bad("rerun_of must reference an in-order rule (a shuffle "
                    "rule has no 'episode that just aired' to follow)")
            if prim.get("rerun_of"):
                bad("rerun_of can't chain onto another rerun")
            # a follower owns no cursor: force shuffle so compile
            # never creates a sequence, and mirror the primary's show
            cleaned["order_mode"] = "shuffle"
            cleaned.setdefault("source_type", "show")
            cleaned.setdefault("source_ref", prim["source_ref"])
            # rerun depth: last N episodes back-to-back in one block;
            # the slot's duration is derived, never hand-set
            try:
                rc = int(payload.get("rerun_count") or 1)
            except (TypeError, ValueError):
                rc = 1
            if not (1 <= rc <= 6):
                bad("rerun_count must be 1-6")
            cleaned["rerun_count"] = rc
            cleaned["duration_minutes"] = \
                int(prim["duration_minutes"]) * rc
            if (cleaned.get("kind") or (existing or {}).get("kind")
                    or "slot") == "fill":
                bad("a rerun is an appointment slot, not a fill")
        cleaned["rerun_of"] = ro

    if "anchor" in payload:
        an = (payload.get("anchor") or "continue").strip()
        if an not in ("continue", "from_start"):
            bad("anchor must be 'continue' or 'from_start'")
        cleaned["anchor"] = an

    if "enabled" in payload:
        cleaned["enabled"] = bool(payload.get("enabled"))

    if "airs_when_offair" in payload:
        cleaned["airs_when_offair"] = bool(payload.get("airs_when_offair"))

    # "at" / "around" (2026-12-07): how a slot rule keeps its time on a
    # back-to-back station; elsewhere every slot is "at".
    if "timing" in payload:
        tm = (payload.get("timing") or "at").strip().lower()
        if tm not in ("at", "around"):
            bad("timing must be 'at' or 'around'")
        if tm == "around" and (cleaned.get("kind") or (existing or {}).get("kind")
                               or "slot") != "slot":
            bad("only a scheduled show can start 'around' its time")
        cleaned["timing"] = tm

    _DATE_RE = r"\d{4}-\d{2}-\d{2}"
    for k in ("active_from", "active_to", "one_shot_date"):
        if k in payload:
            v = (payload.get(k) or "").strip() or None
            if v and not _re.fullmatch(_DATE_RE, v):
                bad(f"{k} must be YYYY-MM-DD")
            cleaned[k] = v

    if "annual" in payload:
        cleaned["annual"] = bool(payload.get("annual"))

    if "min_days_between_repeats" in payload:
        v = payload.get("min_days_between_repeats")
        if v in (None, ""):
            cleaned["min_days_between_repeats"] = None
        else:
            try:
                v = int(v)
            except Exception:
                bad("min_days_between_repeats must be an integer")
            if not (0 <= v <= 365):
                bad("min_days_between_repeats out of range")
            cleaned["min_days_between_repeats"] = v

    for k in ("banner_image_path", "intro_clip_path"):
        if k in payload:
            cleaned[k] = (payload.get(k) or "").strip() or None

    # Cross-field: weekly rules need days; one-shot rules need the date
    # (and their days are ignored). Annual needs a window.
    def _eff(key, default=None):
        if key in cleaned:
            return cleaned[key]
        return (existing or {}).get(key, default)
    one_shot = _eff("one_shot_date")
    days_eff = _eff("days") or []
    if one_shot:
        cleaned["days"] = []
        cleaned["annual"] = False
    elif not days_eff:
        bad("days must be non-empty (or set one_shot_date for a "
            "single-date rule)")
    # Per-day times: slot rules only (a fill has one span), never
    # one-shots (a single date has a single time), and every mapped
    # day must be one the rule actually airs on.
    dt_eff = _eff("day_times")
    if dt_eff:
        if _eff("kind", "slot") == "fill":
            bad("day_times only applies to slot rules — a day-part "
                "fill has one from/until span")
        if one_shot:
            bad("day_times doesn't apply to a one-shot rule")
        stray = [d for d in dt_eff if d not in days_eff]
        if stray:
            bad(f"day_times includes days the rule doesn't air on: "
                f"{', '.join(stray)}")
    if _eff("annual") and not (_eff("active_from") and _eff("active_to")):
        bad("annual rules need active_from and active_to (the yearly "
            "window, e.g. 12-01 → 12-25 as full dates of any year)")
    af, at = _eff("active_from"), _eff("active_to")
    if af and at and not _eff("annual") and at < af:
        bad("active_to is before active_from")
    return cleaned


def _rule_with_extras(rule: dict) -> dict:
    """Attach the Lineup UI's derived fields: show_title + next_up."""
    from krevon import programming_rules as pr
    out = dict(rule)
    try:
        if rule.get("source_type") == pr.FOLDER:
            shows = pr.folder_shows(rule)
            out["folder_shows"] = [{"ref": sh, "title": pr._show_label(sh)} for sh in shows]
            out["show_title"] = pr._folder_label(rule)
        else:
            out["show_title"] = (
                pr._tag_label(rule["source_ref"])
                if rule.get("source_type") == "tag_pool"
                else pr._show_label(rule["source_ref"])
            )
    except Exception:  # noqa: BLE001
        out["show_title"] = rule["source_ref"]
    try:
        out["next_up"] = pr.next_up_for_rule(rule)
    except Exception:  # noqa: BLE001
        out["next_up"] = None
    return out


def _mins_hhmm(t: str) -> int:
    h, m = str(t).split(":")
    return int(h) * 60 + int(m)


def _rule_span_mins(r: dict):
    """(start, end) minutes — a fill spans its whole range."""
    s = _mins_hhmm(r["start_time"])
    if r.get("kind") == "fill" and r.get("end_time"):
        return s, _mins_hhmm(r["end_time"])
    return s, s + int(r["duration_minutes"])


def _rule_span_for_day(r: dict, day: str):
    """Span for one specific day — per-day start times (day_times)
    override start_time for their day; fills keep one span."""
    if r.get("kind") == "fill" and r.get("end_time"):
        return _mins_hhmm(r["start_time"]), _mins_hhmm(r["end_time"])
    s_hhmm = ((r.get("day_times") or {}).get(day)) or r["start_time"]
    s = _mins_hhmm(s_hhmm)
    return s, s + int(r["duration_minutes"])


def _fmt12_mins(m: int) -> str:
    h, mm = divmod(m, 60)
    h12 = h % 12 or 12
    ap = "AM" if h < 12 else "PM"
    return f"{h12}:{mm:02d} {ap}" if mm else f"{h12} {ap}"


def _contest_windows_txt(day_hits: dict) -> str:
    """'Wednesday, Friday, 3 PM-9 PM' when the window is uniform,
    'Wednesday 3 PM-4 PM, Thursday 7 PM-8 PM' when per-day times
    make it vary."""
    days_ord = [d for d in _VALID_DAYS if d in day_hits]
    wins = set(day_hits.values())
    if len(wins) == 1:
        sm, em = next(iter(wins))
        return (", ".join(d.capitalize() for d in days_ord)
                + f", {_fmt12_mins(sm)}–{_fmt12_mins(em)}")
    return ", ".join(
        f"{d.capitalize()} {_fmt12_mins(day_hits[d][0])}"
        f"–{_fmt12_mins(day_hits[d][1])}" for d in days_ord)


def _day_hits(candidate: dict, other: dict, shared) -> dict:
    """Per-day contested windows: {day: (sm, em)} where the two
    rules' spans actually intersect on that day."""
    out = {}
    for d in shared:
        a1, a2 = _rule_span_for_day(candidate, d)
        b1, b2 = _rule_span_for_day(other, d)
        if a1 < b2 and b1 < a2:
            out[d] = (max(a1, b1), min(a2, b2))
    return out


def _rule_days_of(r):
    """Effective weekday set — a one-shot contributes its date's
    weekday so it can collide with weekly rules."""
    import datetime as _dt
    osd = r.get("one_shot_date")
    if osd:
        try:
            return {_VALID_DAYS[_dt.date.fromisoformat(osd).weekday()]}
        except Exception:  # noqa: BLE001
            return set()
    return set(r.get("days") or [])


def _rules_dates_disjoint(a, b):
    """True when the two rules can provably never share a date
    (different one-shot dates, or a one-shot outside the other's
    active window)."""
    da, db = a.get("one_shot_date"), b.get("one_shot_date")
    if da and db:
        return da != db
    for osd, other_r in ((da, b), (db, a)):
        if not osd or other_r.get("annual"):
            continue
        af, at = other_r.get("active_from"), other_r.get("active_to")
        if (af and osd < af) or (at and osd > at):
            return True
    return False


def _rule_display_name(r) -> str:
    """Human name for warning/contest copy — a converted rule's
    source_ref can be a bare tag UUID, and tag names carry
    underscores that read badly in prose."""
    from krevon.programming_rules import FOLDER, _folder_label, _show_label, _tag_label
    if r.get("label"):
        name = r["label"]
    elif r.get("source_type") == FOLDER:
        name = _folder_label(r)
    elif r.get("source_type") == "tag_pool":
        name = _tag_label(r["source_ref"])
    else:
        name = _show_label(r["source_ref"]) or r["source_ref"]
    return str(name).replace("_", " ")


def _offair_conflict(rule_like: dict) -> Optional[dict]:
    """Does this rule's airtime land on AUTHORED off-air hours?
    (Specificity + explicit consent, 2026-09-26: the save asks 'wake
    the station just for this' vs 'put those hours back on the air'.)
    Implicit dark — empty cells — never asks: scheduling into nothing
    is just scheduling. Returns {day_hits, windows_txt} or None."""
    from krevon.station_io import StationIO
    station = rule_like.get("station_name")
    if not station:
        return None
    ok, raw, _err = StationIO().read_raw_station_config(station)
    if not ok or not raw:
        return None
    sc = raw.get("station_conf") or raw

    def _mins(t):
        h, m = str(t).split(":")[:2]
        return int(h) * 60 + int(m)

    day_hits: dict = {}
    for day in sorted(_rule_days_of(rule_like) or set()):
        cells = sc.get(day) or {}
        rs, re_ = _rule_span_for_day(rule_like, day)
        hit_ms = sorted(_mins(t) for t, v in cells.items()
                        if isinstance(v, dict)
                        and v.get("event") in ("offair", "signoff")
                        and rs <= _mins(t) < re_)
        if hit_ms:
            day_hits[day] = (hit_ms[0], hit_ms[-1] + 30)
    if not day_hits:
        return None
    return {"day_hits": day_hits,
            "windows_txt": _contest_windows_txt(day_hits)}


def _carve_offair_cells(station: str, day_hits: dict) -> int:
    """The 'put those hours back on the air for good' answer: delete
    the authored offair/signoff cells inside each day's window,
    normalize the grid, write the conf, reload stations. Returns the
    number of cells cleared."""
    from krevon.schedule_grid import normalize_station_grid
    from krevon.station_io import StationIO
    from krevon.station_manager import StationManager
    sio = StationIO()
    ok, raw, _err = sio.read_raw_station_config(station)
    if not ok or not raw:
        raise HTTPException(status_code=404,
                            detail=f"No station config for {station!r}")
    sc = raw.get("station_conf") or raw
    increment = int(sc.get("schedule_increment") or 30)
    cleared = 0
    for day, (sm, em) in day_hits.items():
        d = sc.get(day) or {}
        for m in range(sm, em, increment):
            t = f"{m // 60:02d}:{m % 60:02d}"
            cell = d.get(t)
            if isinstance(cell, dict) and cell.get("event") in ("offair",
                                                                "signoff"):
                del d[t]
                cleared += 1
    try:
        normalize_station_grid(sc)
    except Exception:  # noqa: BLE001
        pass
    path = sio.find_config_by_network_name(station)
    if not path:
        raise HTTPException(status_code=404,
                            detail=f"No conf file for {station!r}")
    try:
        with open(path, "rb") as f:
            before = f.read()
    except OSError:
        before = None
    ok2, msg = sio.write_station_config(path, raw)
    if not ok2:
        raise HTTPException(status_code=500, detail=msg)
    try:
        StationManager()._reload_stations()
    except Exception as e:  # noqa: BLE001
        # The caller rolls the rule back and says nothing was saved: so
        # put the sign-off hours back too (release review 2026-12-04:
        # they stayed deleted).
        if before is not None:
            try:
                with open(path, "wb") as f:
                    f.write(before)
                StationManager()._reload_stations()
            except Exception as e2:  # noqa: BLE001
                _log.warning("carve: could not put %s back after a failed "
                             "reload: %s", path, e2)
        raise HTTPException(status_code=500,
                            detail=f"The station's sign-off hours could not be "
                                   f"changed (reload failed: {e})")
    return cleared


def _open_contests(candidate: dict,
                   ignore_uuid: Optional[str] = None,
                   prior: Optional[dict] = None) -> list:
    """Same-kind rule overlaps that still need a WHO-WINS answer —
    the claim-stack's save-time question (2026-09-26: contested
    cells are decided by the user, once, at save; never by timestamp
    races). A contest is 'open' unless a preemption edge between the
    pair fully covers the contested region (either direction — a past
    answer stands until the region grows beyond it).

    `prior` (edits only) is the rule as it stands BEFORE the patch:
    an overlap that already existed at the same or larger extent is
    grandfathered — editing a rule never reshuffles standing
    decisions, including converted layers that predate the claim
    stack and have no recorded edges (2026-09-26 late: fixing
    Nurse Jackie's chunk length must not re-litigate every show
    carved into her day). Only overlap the edit CREATES or GROWS
    asks."""
    prog_io = ProgrammingIO()
    cand_kind = candidate.get("kind") or "slot"
    days = _rule_days_of(candidate)
    station = candidate["station_name"]
    edges = prog_io.list_preemptions(station)
    out = []
    for other in prog_io.list_rules(station):
        if other["uuid"] == ignore_uuid or not other.get("enabled", True):
            continue
        if (other.get("kind") or "slot") != cand_kind:
            continue  # slot-vs-fill is structural, never a contest
        shared = days & _rule_days_of(other)
        if not shared or _rules_dates_disjoint(candidate, other):
            continue
        hits = _day_hits(candidate, other, shared)
        if not hits:
            continue
        if prior is not None and not _rules_dates_disjoint(prior, other):
            shared_p = _rule_days_of(prior) & _rule_days_of(other)
            hits_p = _day_hits(prior, other, shared_p) if shared_p else {}
            if hits_p and all(
                    d in hits_p
                    and hits_p[d][0] <= v[0] and v[1] <= hits_p[d][1]
                    for d, v in hits.items()):
                continue   # overlap predates this edit — layering stands
        sm = min(v[0] for v in hits.values())
        em = max(v[1] for v in hits.values())
        shared_l = [d for d in _VALID_DAYS if d in hits]
        covered = False
        if ignore_uuid:
            for e in edges:
                if {e["winner_uuid"], e["loser_uuid"]} \
                        != {ignore_uuid, other["uuid"]}:
                    continue
                if e.get("days") and not set(shared_l) <= set(e["days"]):
                    continue
                if e.get("start_minute") is not None \
                        and not (e["start_minute"] <= sm
                                 and em <= (e.get("end_minute") or 0)):
                    continue
                covered = True
                break
        if covered:
            continue
        out.append({
            "other_uuid": other["uuid"],
            "other_name": _rule_display_name(other),
            "windows_txt": _contest_windows_txt(hits),
            "days": shared_l,
            "start_minute": sm,
            "end_minute": em,
            "start_hhmm": f"{sm // 60:02d}:{sm % 60:02d}",
            "end_hhmm": f"{em // 60:02d}:{em % 60:02d}",
        })
    return out


def _apply_preemption_answers(prog_io, rule: dict, contests: list,
                              answers: dict) -> None:
    for c in contests:
        take = answers[c["other_uuid"]]
        prog_io.set_preemption(
            station_name=rule["station_name"],
            winner_uuid=rule["uuid"] if take else c["other_uuid"],
            loser_uuid=c["other_uuid"] if take else rule["uuid"],
            days=c["days"], start_minute=c["start_minute"],
            end_minute=c["end_minute"])


def _rule_conflicts(candidate: dict,
                    ignore_uuid: Optional[str] = None) -> list:
    """Conflict warnings for a candidate rule: overlap vs other RULES
    and vs manual (non-rule) grid overrides on the same station /
    shared days / overlapping time range."""
    _mins = _mins_hhmm
    _rule_span = _rule_span_mins
    _days_of = _rule_days_of
    _dates_disjoint = _rules_dates_disjoint

    warnings = []
    cand_kind = candidate.get("kind") or "slot"
    s1, e1 = _rule_span(candidate)
    days = _days_of(candidate)
    prog_io = ProgrammingIO()

    for other in prog_io.list_rules(candidate["station_name"]):
        if other["uuid"] == ignore_uuid or not other.get("enabled", True):
            continue
        shared = days & _days_of(other)
        if not shared or _dates_disjoint(candidate, other):
            continue
        hits = _day_hits(candidate, other, shared)
        if not hits:
            continue
        _rule_name = _rule_display_name
        other_kind = other.get("kind") or "slot"
        if cand_kind != other_kind:
            # slot inside a fill (either direction): NOT a conflict —
            # appointments outrank fill chunks by design. Inform only.
            slot_rule = candidate if cand_kind == "slot" else other
            fill_rule = other if cand_kind == "slot" else candidate
            # Lead with the consequence (2026-09-26: warn up front
            # that it replaces the Nurse Jackie episode that would
            # have played there).
            if cand_kind == "slot":
                msg = (f"Replaces what the {_rule_name(fill_rule)} "
                       f"day-part would have aired at "
                       f"{_contest_windows_txt(hits)} — the fill plays "
                       f"around this slot and keeps its place.")
            else:
                msg = (f"The {_rule_name(slot_rule)} appointment keeps "
                       f"{_contest_windows_txt(hits)} — this fill "
                       f"plays around it.")
            warnings.append({
                "type": "slot_within_fill",
                "severity": "info",
                "days": [d for d in _VALID_DAYS if d in hits],
                "message": msg,
            })
            continue
        # The CONTESTED windows, not the other rule's authored start —
        # a day-long fill "starts" at 00:00 but the fight is only
        # where the spans intersect, per day.
        warnings.append({
            "type": "rule_overlap",
            "severity": "warning",
            "days": [d for d in _VALID_DAYS if d in hits],
            "other_rule_uuid": other["uuid"],
            "other_source_ref": other["source_ref"],
            "other_start_time": other["start_time"],
            "message": (
                f"Overlaps {_rule_name(other)} "
                f"({'fill' if other_kind == 'fill' else 'rule'}) on "
                f"{_contest_windows_txt(hits)}. You'll pick who takes "
                f"those cells when you save; the other keeps its "
                f"remaining days and its episode position."
            ),
        })

    # Conf-edge orphan check: a rule whose edge lands MID-WAY through a
    # conf-authored multi-cell block displaces the head; the authored
    # continued cells after the rule's end play OFF-AIR until the next
    # head (same physics the grid editor warns about). Fills covering a
    # range interior are fine — only the END boundary can orphan.
    try:
        from krevon.station_io import StationIO
        ok, raw, _e = StationIO().read_raw_station_config(
            candidate["station_name"])
        sc = (raw.get("station_conf") or raw) if ok and raw else {}
        inc = int(sc.get("schedule_increment") or 30)
        for day in sorted(days):
            cells = sc.get(day) or {}
            def _cell(m):
                return cells.get(f"{(m // 60) % 24:02d}:{m % 60:02d}")
            # end-boundary orphans
            orphan_min = 0
            m = e1
            while m < 24 * 60:
                c = _cell(m)
                if not isinstance(c, dict) or c.get("event") != "continued":
                    break
                orphan_min += inc
                m += inc
            if orphan_min:
                warnings.append({
                    "type": "conf_orphan_cells",
                    "severity": "warning",
                    "days": [day],
                    "message": (
                        f"On {day} this ends mid-way through a longer "
                        f"conf-authored block — {orphan_min} min after "
                        f"{_hhmm_of(e1)} would play OFF-AIR until the "
                        f"next authored block. Extend the rule to "
                        f"{_hhmm_of(m)} (or start it at a block "
                        f"boundary) to avoid the gap."
                    ),
                })
            # start-inside-continued: informational
            sc_cell = _cell(s1)
            if isinstance(sc_cell, dict) and sc_cell.get("event") == "continued":
                warnings.append({
                    "type": "conf_starts_mid_block",
                    "severity": "info",
                    "days": [day],
                    "message": (
                        f"On {day} this starts mid-way through a longer "
                        f"conf-authored block — that block airs "
                        f"shortened before the rule takes over."
                    ),
                })
    except Exception as _exc:  # noqa: BLE001
        _log.debug("conf-edge check skipped: %s", _exc)

    # Manual grid overrides (rule_uuid IS NULL) on shared days/time.
    for ov in prog_io.list_overrides(
            station_name=candidate["station_name"], enabled_only=True):
        if ov.get("rule_uuid"):
            continue
        ov_days = {ov["day_of_week"]} if ov.get("day_of_week") else set(_VALID_DAYS)
        # A dated change applies on its dates only, and not at all once
        # they have passed — it used to warn as if it aired every day,
        # for ever (audit 2026-10-03).
        _af, _at = ov.get("active_from"), ov.get("active_to")
        if _af and _at and not ov.get("annual"):
            import datetime as _dt
            try:
                d0 = _dt.date.fromisoformat(_af)
                d1 = _dt.date.fromisoformat(_at)
            except ValueError:
                d0 = d1 = None
            if d1 is not None:
                if d1 < _dt.date.today():
                    continue
                if (d1 - d0).days < 6:
                    span = {_VALID_DAYS[(d0 + _dt.timedelta(days=i)).weekday()]
                            for i in range((d1 - d0).days + 1)}
                    ov_days &= span
        shared = days & ov_days
        if not shared:
            continue
        s2 = _mins(ov["start_time"])
        e2 = s2 + int(ov["duration_minutes"])
        if s1 < e2 and s2 < e1:
            warnings.append({
                "type": "manual_override_overlap",
                "severity": "warning",
                "days": [d for d in _VALID_DAYS if d in shared],
                "override_id": ov["id"],
                "override_label": ov.get("label") or ov.get("source_ref"),
                "message": (
                    f"Overlaps a one-time change "
                    f"('{ov.get('label') or ov.get('source_ref')}'"
                    + (f" on {_af}" if _af and _af == _at else "")
                    + f" at {ov['start_time']}). A one-time change wins "
                    f"when both start at the same time; otherwise "
                    f"whichever starts first keeps the slot. The "
                    f"One-time changes list shows whether it airs."
                ),
            })
    return warnings


@router.get("/rules")
def list_programming_rules(station: Optional[str] = None):
    """Rules (with show_title + next-up cursor readout) for the
    Lineup page. Optional ?station= filter, which also includes the
    station's preemption edges so clients can badge who yields to
    whom."""
    prog_io = ProgrammingIO()
    out = {"rules": [_rule_with_extras(r)
                     for r in prog_io.list_rules(station)]}
    if station:
        out["preemptions"] = prog_io.list_preemptions(station)
    return out


@router.post("/rules/preview", dependencies=[Depends(require_admin)])
async def preview_programming_rule(request: Request):
    """Dry-run conflict check for a candidate rule (same payload as
    POST /rules; optional ignore_uuid when editing)."""
    payload = await request.json()
    cleaned = _validate_rule_payload(payload)
    return {"warnings": _rule_conflicts(
        cleaned, ignore_uuid=payload.get("ignore_uuid"))}


@router.post("/rules", status_code=201,
             dependencies=[Depends(require_admin)])
async def create_programming_rule(request: Request):
    """Create a rule + compile it (overrides + sequence). Does NOT
    regen — the Lineup page's Rebuild button does that explicitly
    (POST /rules/rebuild), keeping regens operator-initiated."""
    from krevon import programming_rules as pr
    payload = await request.json()
    cleaned = _validate_rule_payload(payload)
    # Claim-stack gate: contested cells need the user's WHO-WINS
    # answer in the same request (preemptions: [{other_uuid, take}]).
    # Unanswered contest -> 409 carrying the questions; no rule is
    # ever saved into a silent overlap.
    contests = await asyncio.to_thread(_open_contests, cleaned)
    answers = {str(a.get("other_uuid")): bool(a.get("take"))
               for a in (payload.get("preemptions") or [])}
    unanswered = [c for c in contests if c["other_uuid"] not in answers]
    if unanswered:
        raise HTTPException(status_code=409,
                            detail={"contested": unanswered})
    # Off-air gate (2026-09-26): landing on AUTHORED sign-off hours
    # needs the user's answer — wake the station just for this rule
    # ('pierce') or put those hours back on the air for good ('carve').
    carve_hits = None
    if not cleaned.get("airs_when_offair"):
        oc = await asyncio.to_thread(_offair_conflict, cleaned)
        if oc:
            ans = (payload.get("offair_answer") or "").strip()
            if ans == "pierce":
                cleaned["airs_when_offair"] = True
            elif ans == "carve":
                # Carve AFTER the rule row exists (review 2026-09-27):
                # clearing the hours first left a silent permanent conf
                # edit behind when the create failed.
                carve_hits = oc["day_hits"]
            else:
                raise HTTPException(status_code=409,
                                    detail={"offair": oc})
    prog_io = ProgrammingIO()
    rule = await asyncio.to_thread(lambda: prog_io.create_rule(**cleaned))
    if carve_hits:
        try:
            await asyncio.to_thread(
                _carve_offair_cells, cleaned["station_name"], carve_hits)
        except Exception as e:  # noqa: BLE001
            # Compensate: the user asked for rule+carve as ONE act —
            # a failed carve must not leave a half-done save behind
            # (review 2026-09-27). No artifacts exist yet
            # (compile runs below), so the row + any edges suffice.
            try:
                prog_io.delete_rule(rule["uuid"])
                prog_io.delete_preemptions_for_rule(rule["uuid"])
            except Exception:  # noqa: BLE001
                _log.exception("carve-rollback cleanup failed for %s",
                               rule["uuid"][:8])
            raise HTTPException(
                status_code=500,
                detail=("Couldn't put those hours back on the air "
                        f"({e}) — the rule was rolled back; nothing "
                        "was saved."))
    await asyncio.to_thread(
        _apply_preemption_answers, prog_io, rule, contests, answers)
    compiled = await asyncio.to_thread(pr.compile_rule, rule)
    if rule.get("anchor") == "from_start":
        await asyncio.to_thread(pr.restart_rule, rule)
    warnings = await asyncio.to_thread(
        _rule_conflicts, rule, ignore_uuid=rule["uuid"])
    return {"rule": _rule_with_extras(rule), "compiled": compiled,
            "warnings": warnings}


@router.patch("/rules/{rule_uuid}", dependencies=[Depends(require_admin)])
async def update_programming_rule(rule_uuid: str, request: Request):
    """Patch + recompile. NEVER touches the episode cursor (use
    /rules/{uuid}/restart for that)."""
    from krevon import programming_rules as pr
    prog_io = ProgrammingIO()
    existing = prog_io.get_rule(rule_uuid)
    if existing is None:
        raise HTTPException(status_code=404, detail="No such rule")
    payload = await request.json()
    cleaned = _validate_rule_payload(payload, is_update=True,
                                     existing=existing)
    cleaned.pop("anchor", None)   # anchor is a create-time concept
    # Claim-stack gate on the rule AS IT WOULD BE after this patch.
    # Contests already answered by a covering edge don't re-ask —
    # editing a rule never reshuffles standing decisions.
    eff = {**existing, **cleaned}
    # The grandfather only applies to edits on the SAME station that
    # aren't a RESUME. Resuming a paused rule must re-ask (contests
    # were rightly skipped while it slept — the TV's toggle already
    # asks); an edit of a still-paused rule is NOT a resume and stays
    # grandfathered — only the actual False→True transition re-asks
    # (review 2026-09-27: a label edit on a paused rule was
    # re-litigating everything).
    resuming = (not existing.get("enabled", True)) \
        and bool(cleaned.get("enabled"))
    prior = existing if (not resuming
                         and eff.get("station_name")
                         == existing.get("station_name")) else None
    contests = await asyncio.to_thread(
        _open_contests, eff, rule_uuid, prior)
    answers = {str(a.get("other_uuid")): bool(a.get("take"))
               for a in (payload.get("preemptions") or [])}
    unanswered = [c for c in contests if c["other_uuid"] not in answers]
    if unanswered:
        raise HTTPException(status_code=409,
                            detail={"contested": unanswered})
    # Off-air gate on the rule AS IT WOULD BE after this patch —
    # moving a rule onto sign-off hours asks the same wake-or-carve
    # question a create does. Grandfathered like contests: a rule
    # that already coexisted with those dark hours (it yields there
    # by design) isn't re-asked unless the edit GROWS the overlap.
    carve_hits = None
    if not eff.get("airs_when_offair") and not cleaned.get("airs_when_offair"):
        oc = await asyncio.to_thread(_offair_conflict, eff)
        if oc:
            prior_oc = (await asyncio.to_thread(_offair_conflict, existing)
                        if prior is not None else None)
            if prior_oc and all(
                    d in prior_oc["day_hits"]
                    and prior_oc["day_hits"][d][0] <= v[0]
                    and v[1] <= prior_oc["day_hits"][d][1]
                    for d, v in oc["day_hits"].items()):
                oc = None
        if oc:
            ans = (payload.get("offair_answer") or "").strip()
            if ans == "pierce":
                cleaned["airs_when_offair"] = True
            elif ans == "carve":
                # Carve ONLY the overlap this edit created — the user
                # approved waking the NEW cells, not deleting sign-off
                # the rule already coexisted with on other days
                # (review 2026-09-27: extending a run by one day was
                # carving every day's off-air). Applied after the
                # patch lands.
                carve_hits = oc["day_hits"]
                if prior_oc:
                    carve_hits = {
                        d: w for d, w in oc["day_hits"].items()
                        if not (d in prior_oc["day_hits"]
                                and prior_oc["day_hits"][d][0] <= w[0]
                                and w[1] <= prior_oc["day_hits"][d][1])
                    } or None
            else:
                raise HTTPException(status_code=409,
                                    detail={"offair": oc})
    rule = await asyncio.to_thread(
        lambda: prog_io.update_rule(rule_uuid, **cleaned))
    if carve_hits:
        try:
            await asyncio.to_thread(
                _carve_offair_cells, eff["station_name"], carve_hits)
        except Exception as e:  # noqa: BLE001
            # Compensate: restore the pre-patch values so a failed
            # carve doesn't leave a half-applied edit behind (review
            # 2026-09-27).
            try:
                prior_vals = {k: existing.get(k) for k in cleaned}
                await asyncio.to_thread(
                    lambda: prog_io.update_rule(rule_uuid, **prior_vals))
            except Exception:  # noqa: BLE001
                _log.exception("carve-rollback restore failed for %s",
                               rule_uuid[:8])
            raise HTTPException(
                status_code=500,
                detail=("Couldn't put those hours back on the air "
                        f"({e}) — the edit was rolled back; the rule "
                        "is unchanged."))
    await asyncio.to_thread(
        _apply_preemption_answers, prog_io, rule, contests, answers)
    compiled = await asyncio.to_thread(pr.compile_rule, rule)
    warnings = await asyncio.to_thread(
        _rule_conflicts, rule, ignore_uuid=rule_uuid)
    return {"rule": _rule_with_extras(rule), "compiled": compiled,
            "warnings": warnings}


@router.delete("/rules/{rule_uuid}", dependencies=[Depends(require_admin)])
async def delete_programming_rule(rule_uuid: str):
    """Delete the rule + its compiled overrides + its sequence (the
    cursor dies with the rule; Pause is the position-keeping option).
    Already-generated blocks air until the next rebuild."""
    from krevon import programming_rules as pr
    prog_io = ProgrammingIO()
    rule = prog_io.get_rule(rule_uuid)
    if rule is None:
        raise HTTPException(status_code=404, detail="No such rule")
    await asyncio.to_thread(pr.delete_rule_artifacts, rule)
    prog_io.delete_rule(rule_uuid)
    # Its claims die with it — whatever it was preempting resumes at
    # the next rebuild, and contests it was losing evaporate.
    prog_io.delete_preemptions_for_rule(rule_uuid)
    # Followers die with their primary: a rerun of nothing is nothing.
    removed_reruns = 0
    for dep in prog_io.list_rules(rule["station_name"]):
        if dep.get("rerun_of") == rule_uuid:
            await asyncio.to_thread(pr.delete_rule_artifacts, dep)
            prog_io.delete_rule(dep["uuid"])
            prog_io.delete_preemptions_for_rule(dep["uuid"])
            removed_reruns += 1
    return {"deleted": True, "reruns_removed": removed_reruns}


@router.get("/rules/{rule_uuid}/episodes")
def rule_episodes(rule_uuid: str):
    """The rule's sequence as (index, SxxEyy, title) rows plus the
    live cursor — feeds the 'Set next episode' pickers."""
    from krevon.programming_rules import sequence_identity
    prog_io = ProgrammingIO()
    rule = prog_io.get_rule(rule_uuid)
    if rule is None:
        raise HTTPException(status_code=404, detail="No such rule")
    if rule.get("order_mode") != "sequential" or rule.get("rerun_of"):
        raise HTTPException(status_code=400,
                            detail="Only in-order rules have a cursor")
    from krevon.sequence_io import SequenceIO
    st, seq_name, tag_path = sequence_identity(rule)
    seq = next((x for x in SequenceIO().get_all_sequences_for_station(st)
                if x.sequence_name == seq_name), None)
    if seq is None or not seq.episodes:
        raise HTTPException(status_code=404, detail="Sequence is empty")
    paths = [e.fpath for e in seq.episodes]
    meta = {}
    from krevon.db_util import connect_db as _cdb
    from krevon.library_io import LibraryIO
    with _cdb(LibraryIO().db_path) as conn:
        cur = conn.cursor()
        for chunk in range(0, len(paths), 500):
            part = paths[chunk:chunk + 500]
            q = ",".join("?" for _ in part)
            cur.execute(f"SELECT realpath, season_number, episode_number, "
                        f"episode_title FROM library_entries "
                        f"WHERE realpath IN ({q})", part)
            for r in cur.fetchall():
                meta[r[0]] = r[1:]
        cur.close()
    eps = []
    for i, fp in enumerate(paths):
        sn, en, tt = meta.get(fp, (None, None, None))
        eps.append({"index": i, "season_number": sn,
                    "episode_number": en, "episode_title": tt})
    return {"episodes": eps,
            "current_index": seq.current_index % len(paths)}


@router.post("/rules/{rule_uuid}/set-cursor",
             dependencies=[Depends(require_admin)])
async def set_rule_cursor(rule_uuid: str, request: Request):
    """Aim the episode cursor anywhere — 'Friday's run starts at
    season 4'. The only cursor-moving path besides restart."""
    from krevon.programming_rules import sequence_identity
    prog_io = ProgrammingIO()
    rule = prog_io.get_rule(rule_uuid)
    if rule is None:
        raise HTTPException(status_code=404, detail="No such rule")
    if rule.get("order_mode") != "sequential" or rule.get("rerun_of"):
        raise HTTPException(status_code=400,
                            detail="Only in-order rules have a cursor")
    payload = await request.json()
    try:
        index = int(payload.get("index"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="index required")
    from krevon.sequence_io import SequenceIO
    st, seq_name, tag_path = sequence_identity(rule)
    seq = next((x for x in SequenceIO().get_all_sequences_for_station(st)
                if x.sequence_name == seq_name), None)
    if seq is None or not seq.episodes:
        raise HTTPException(status_code=404, detail="Sequence is empty")
    if not (0 <= index < len(seq.episodes)):
        raise HTTPException(status_code=400,
                            detail=f"index out of range (0-{len(seq.episodes) - 1})")
    from krevon import programming_rules as pr
    await asyncio.to_thread(pr.move_cursor, rule, index)
    return {"ok": True, "rule": _rule_with_extras(prog_io.get_rule(rule_uuid))}


@router.post("/rules/{rule_uuid}/restart",
             dependencies=[Depends(require_admin)])
async def restart_programming_rule(rule_uuid: str):
    """Explicit 'start over': episode cursor back to S01E01. The only
    path that moves a cursor."""
    from krevon import programming_rules as pr
    prog_io = ProgrammingIO()
    rule = prog_io.get_rule(rule_uuid)
    if rule is None:
        raise HTTPException(status_code=404, detail="No such rule")
    await asyncio.to_thread(pr.restart_rule, rule)
    return {"rule": _rule_with_extras(prog_io.get_rule(rule_uuid))}


@router.post("/rules/rebuild-all", dependencies=[Depends(require_admin)])
def rebuild_all_stations():
    """Rebuild every station's schedule, one after another — the portal's
    twin of the TV Studio's Rebuild all (same job: pressing it in both
    places joins one run). Poll /programming/rules/rebuild-all/status."""
    from krevon.server.api.studio import start_fleet_rebuild
    return start_fleet_rebuild()


@router.get("/rules/rebuild-all/status", dependencies=[Depends(require_admin)])
def rebuild_all_stations_status(task_id: str = ""):
    from krevon.server.api.studio import fleet_rebuild_status
    return fleet_rebuild_status(task_id)


@router.post("/rules/rebuild", dependencies=[Depends(require_admin)])
def rebuild_programming_rules(station: str):
    """Regenerate the schedule windows claimed by a station's
    rule-compiled overrides — the Lineup page's Rebuild button (the
    operator presses it; nothing regens automatically). One async
    task walks every compiled override through the same surgical
    window regen the grid editor uses; poll
    /overrides/regen-status?task_id=."""
    import threading
    from krevon import regen_progress as _rp
    prog_io = ProgrammingIO()
    compiled = [o for o in prog_io.list_overrides(station_name=station)
                if o.get("rule_uuid")]
    # No early return when nothing is compiled: after the last rule is
    # paused or deleted, the rebuild is what takes its blocks off the
    # air (it used to refuse, and they aired to the horizon).
    progress = _rp.get()
    existing_tid = progress.find_running_for_station(station)
    if existing_tid:
        # Whatever is running (a one-time change's window, or a Rebuild
        # that read the rules before this press) may not cover what
        # changed since: the whole-station regen follows it in the same
        # task (review 2026-10-03 P5).
        def _again():
            result = _trigger_regen({"station_name": station}) or {}
            if result.get("error"):
                raise RuntimeError(str(result["error"]))
        if progress.add_followup(existing_tid, _again):
            return {"task_id": existing_tid, "deduped": True,
                    "overrides": len(compiled)}
    task_id = progress.start_run(
        override_id=None, station=station, action="rules_rebuild")

    def _worker():
        try:
            # ONE regen of the station's whole horizon covers every
            # compiled rule. Asked for with a dateless stub, never with
            # "the first compiled row": that row's own dates decided the
            # window, so a seasonal or one-day rule that sorted first
            # (earliest start time) rebuilt only its own days — or
            # nothing at all once it had expired — while the page
            # cleared its "needs rebuild" banner (review 2026-10-03).
            result = dict(_trigger_regen({"station_name": station}) or {})
            result["rule_overrides_covered"] = len(compiled)
            if result.get("error"):
                # A failed rebuild must not read as "done".
                progress.finish_run(task_id, error=str(result["error"]))
            else:
                progress.finish_run(task_id, result=result)
        except Exception as e:  # noqa: BLE001
            _log.exception("Rules rebuild worker failed: %s", e)
            progress.finish_run(task_id, error=repr(e))

    threading.Thread(target=_worker,
                     name=f"krevon-rules-rebuild-{task_id[:8]}",
                     daemon=True).start()
    return {"task_id": task_id, "deduped": False,
            "overrides": len(compiled)}


def tonight_blocks(station: str, hours: int = 14) -> dict:
    """The generated schedule from now forward, trimmed for display —
    one brain for the TV's Tonight screen and the portal's Tonight
    card."""
    from datetime import datetime, timedelta

    from krevon.station_manager import StationManager
    if StationManager().station_by_name(station) is None:
        raise HTTPException(status_code=404, detail=f"No station {station!r}")
    hours = max(1, min(48, int(hours)))
    now = datetime.now().replace(second=0, microsecond=0)
    from krevon.server.api.schedules import get_schedule
    body = get_schedule(station, now.isoformat(),
                        (now + timedelta(hours=hours)).isoformat())
    out = []
    for b in (body.get("schedule_blocks") or []):
        if not isinstance(b, dict):
            continue
        c = b.get("content") if isinstance(b.get("content"), dict) else {}
        sxe = None
        if c.get("season_number") is not None \
                and c.get("episode_number") is not None:
            try:
                sxe = (f"S{int(c['season_number']):02d}"
                       f"E{int(c['episode_number']):02d}")
            except Exception:  # noqa: BLE001
                pass
        out.append({
            "start": b.get("start_time"),
            "end": b.get("end_time"),
            "title": b.get("title") or c.get("title") or "Off air",
            "show": c.get("show_title"),
            "sxe": sxe,
        })
    return {"ok": True, "station": station, "now": now.isoformat(),
            "blocks": out}


@router.get("/rules/tonight")
def rules_tonight(station: str, hours: int = 14):
    """Portal Tonight card — same trimmed blocks the TV shows."""
    return tonight_blocks(station, hours)


def block_why(station: str, at_iso: str) -> dict:
    """'Why is this on?' — the decision trail behind the block airing
    at `at_iso`, composed into plain-English lines (2026-09-26:
    every 'wait, what happened?' moment was this feature missing).

    Sources, in story order:
      1. the liquid block itself (what + when),
      2. who put it there (rule / one-time override / hand-made
         override / the station's base grid / station hours),
      3. claim-stack edges covering that cell (who it beats or yields
         to, and that the user decided it),
      4. schedule_decisions rows for the slot (the generator's own
         diary: caps, displacements, stacking, misalignment escapes).
    """
    from datetime import datetime as _dt

    from krevon.liquid_io import LiquidIO
    from krevon.db_util import connect_db as _connect
    from krevon.station_manager import StationManager

    if StationManager().station_by_name(station) is None:
        raise HTTPException(status_code=404, detail=f"No station {station!r}")
    try:
        at = _dt.fromisoformat(str(at_iso).replace("T", " ")[:19])
    except Exception:
        raise HTTPException(status_code=400, detail=f"Bad time {at_iso!r}")
    at_s = at.isoformat(sep=" ", timespec="seconds")

    with _connect(LiquidIO().db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT lb.start_time, lb.end_time, lb.title, lb.liquid_type,
                   lb.override_id, so.rule_uuid, so.label, so.source_type,
                   so.source_ref, so.day_of_week, so.active_from,
                   so.active_to, so.annual, so.rule_kind
              FROM liquid_blocks lb
              LEFT JOIN station_slot_overrides so ON so.id = lb.override_id
             WHERE lb.station = ? AND lb.start_time <= ? AND lb.end_time > ?
             ORDER BY lb.start_time DESC LIMIT 1
            """,
            (station, at_s, at_s),
        )
        row = cur.fetchone()
        decisions = []
        if row:
            cur.execute(
                """
                SELECT decision_kind, rationale FROM schedule_decisions
                 WHERE station = ? AND slot_start >= ? AND slot_start < ?
                 ORDER BY id ASC LIMIT 12
                """,
                (station, row[0], row[1]),
            )
            decisions = cur.fetchall()
        cur.close()
    if not row:
        return {"ok": True, "found": False,
                "lines": ["Nothing is scheduled at that time yet — the "
                          "schedule may not extend that far."]}

    (b_start, b_end, b_title, b_type, override_id, rule_uuid, ov_label,
     ov_srctype, ov_srcref, ov_dow, ov_from, ov_to, ov_annual,
     ov_kind) = row
    offair = (b_type or "") == "LiquidOffAirBlock"
    is_once = bool(override_id and not rule_uuid and not ov_annual
                   and ov_dow is None and ov_from and ov_from == ov_to)

    def _fmt_dt(s):
        try:
            d = _dt.fromisoformat(str(s).replace("T", " ")[:19])
            return _strftime(d, "%A %-I:%M %p").replace(":00 ", " ")
        except Exception:
            return str(s)

    lines = [f"{b_title or 'Off air'} — {_fmt_dt(b_start)} to {_fmt_dt(b_end)}."]
    rule = None
    prog_io = ProgrammingIO()

    # Authored sign-off vs implicit dark (2026-09-26: an empty grid
    # cell is simply off-the-air time) — the
    # why-trail names which kind this is.
    def _authored_dark() -> bool:
        try:
            from krevon.station_io import StationIO
            ok2, raw2, _e = StationIO().read_raw_station_config(station)
            sc2 = (raw2 or {}).get("station_conf") or raw2 or {}
            day = _VALID_DAYS[at.weekday()]
            # Snap to the grid cell containing `at` — a mid-cell
            # probe (one-time override at :10) must still see the
            # authored event, not report implicit dark.
            inc = int(sc2.get("schedule_increment") or 30)
            snapped = (at.hour * 60 + at.minute) // inc * inc
            key = f"{snapped // 60:02d}:{snapped % 60:02d}"
            cell = (sc2.get(day) or {}).get(key)
            return isinstance(cell, dict) and cell.get("event") in (
                "offair", "signoff")
        except Exception:  # noqa: BLE001
            return False

    if offair:
        if _authored_dark():
            lines.append("The station is SIGNED OFF here — authored "
                         "off-air hours. Rules yield to them unless "
                         "marked “airs even when off the air”; one-time "
                         "changes and hand-made overrides always air "
                         "through.")
        else:
            lines.append("Nothing is scheduled here, so the station is "
                         "off the air — empty time is dark time. Add a "
                         "show, a fill, or a one-time change and it "
                         "will air.")
    elif is_once:
        lines.append(f"A ONE-TIME change put this here — just "
                     f"{ov_from}, then it's gone. It outranks the "
                     f"regular schedule for this slot only.")
        if _authored_dark():
            lines.append("The station is normally signed off at this "
                         "hour — this placement wakes it, then the "
                         "sign-off resumes.")
    elif rule_uuid:
        rule = prog_io.get_rule(rule_uuid)
        if rule:
            nm = _rule_display_name(rule)
            days = ", ".join(d.capitalize()[:3] for d in (rule.get("days") or []))
            kind = ("fills the day-part" if rule.get("kind") == "fill"
                    else "holds this appointment slot")
            order = ("a rerun that follows "
                     + _rule_display_name(prog_io.get_rule(rule["rerun_of"]) or {})
                     if rule.get("rerun_of")
                     else "plays in order" if rule.get("order_mode") == "sequential"
                     else "takes its shows in turn, each in order" if rule.get("order_mode") == "rotate"
                     else "plays its shows one at a time, each in order" if rule.get("order_mode") == "one_at_a_time"
                     else "shuffles its episodes")
            lines.append(f"Scheduled by the rule “{nm}” ({days}) — it "
                         f"{kind} and {order}.")
            if rule.get("airs_when_offair") and _authored_dark():
                lines.append("The station is normally signed off at "
                             "this hour — this rule wakes it (your "
                             "call, made when the rule was saved).")
        else:
            lines.append("Scheduled by a rule that has since been "
                         "removed — it airs until the next rebuild.")
    elif override_id:
        lines.append("A hand-made override from the portal's Overrides "
                     "page put this here.")
    else:
        lines.append("This comes from the station's base weekly grid "
                     "(its conf), not from a rule — rules and one-time "
                     "changes would outrank it.")

    # Claim-stack edges covering this cell, in user language.
    claims = []
    if rule_uuid:
        try:
            dow = at.strftime("%A").lower()
            cell_min = at.hour * 60 + at.minute
            for e in prog_io.list_preemptions(station):
                if rule_uuid not in (e.get("winner_uuid"), e.get("loser_uuid")):
                    continue
                if e.get("days") and dow not in e["days"]:
                    continue
                sm, em = e.get("start_minute"), e.get("end_minute")
                if sm is not None and em is not None \
                        and not (sm <= cell_min < em):
                    continue
                other = (e["loser_uuid"] if e["winner_uuid"] == rule_uuid
                         else e["winner_uuid"])
                other_nm = _rule_display_name(prog_io.get_rule(other) or {}) or "another rule"
                if e["winner_uuid"] == rule_uuid:
                    claims.append(f"It BEATS “{other_nm}” here — your "
                                  f"call, made when the overlap was saved.")
                else:
                    claims.append(f"It normally YIELDS to “{other_nm}” "
                                  f"here — if you saw this air, that rule "
                                  f"is paused or moved.")
        except Exception:  # noqa: BLE001
            pass
    lines.extend(claims)

    # The generator's own diary for this slot.
    for kind, rationale in decisions:
        if rationale:
            lines.append(f"Generator: {rationale}")

    return {"ok": True, "found": True,
            "block": {"start": str(b_start), "end": str(b_end),
                      "title": b_title, "offair": offair},
            "owner": {"rule_uuid": rule_uuid, "override_id": override_id,
                      "is_once": is_once},
            "lines": lines}


@router.get("/rules/why")
def rules_why(station: str, at: str):
    """Portal/TV shared: the decision trail for the block airing at
    `at` (ISO datetime)."""
    return block_why(station, at)


@router.get("/rules/station-programming")
def get_station_programming(station: str):
    """READ-ONLY view of everything ALREADY programming a station
    outside the rules layer, for the Lineup page (2026-09-24:
    Lineup can't be 'the real scheduler' until existing programming is
    visible in it). Returns:

      - conf_rows: the station conf's day_block coalesced into
        range-rows (contiguous same-content cells merged per day, then
        identical day-rows grouped): tags resolved to names, sequences
        with their live cursor position.
      - manual_overrides: grid-editor overrides (rule_uuid IS NULL).
      - increment_minutes: the station's schedule grid size (fills
        can't pick finer than this).

    Purely a read — nothing here mutates conf, rules, or schedules."""
    from krevon.station_io import StationIO
    from krevon.station_manager import StationManager

    ok, raw, err = StationIO().read_raw_station_config(station)
    if not ok or not raw:
        raise HTTPException(status_code=404,
                            detail=f"No station config for {station!r}")
    sc = raw.get("station_conf") or raw
    increment = int(sc.get("schedule_increment") or 30)

    def _tag_names(v):
        if v is None:
            return []
        vals = v if isinstance(v, (list, tuple)) else [v]
        out = []
        for t in vals:
            name = str(t)
            try:
                from krevon.tag_resolver import is_uuid, to_name
                if is_uuid(name):
                    name = to_name(name) or name
            except Exception:  # noqa: BLE001
                pass
            out.append(name)
        return out

    def _mins(t):
        h, m = t.split(":")
        return int(h) * 60 + int(m)

    def _hhmm(m):
        # End times may legitimately be 24:00 (a row running to
        # midnight); don't wrap that back to 00:00.
        if m >= 24 * 60:
            return "24:00"
        return f"{m // 60:02d}:{m % 60:02d}"

    # 1. Per-day: walk slots in order, coalescing contiguous runs of
    # identical (tags, sequence) signature. A span_cells block covers
    # its {'event':'continued'} cells; bare continued cells extend the
    # open run (their head defined the signature).
    per_day: dict = {}
    for day in _VALID_DAYS:
        cells = sc.get(day) or {}
        runs = []
        open_run = None
        for hhmm in sorted(cells.keys(), key=_mins):
            cell = cells.get(hhmm)
            start_m = _mins(hhmm)
            if not isinstance(cell, dict):
                continue
            if cell.get("event") == "continued":
                if open_run and open_run["end"] == start_m:
                    open_run["end"] = start_m + increment
                continue
            ev = cell.get("event")
            if ev:
                # signoff / offair cells — their own row kind, never
                # mistaken for an empty tag pool.
                sig = ((f"__event__:{ev}",), None)
            else:
                raw_tags = cell.get("tags")
                raw_list = (raw_tags if isinstance(raw_tags, (list, tuple))
                            else ([raw_tags] if raw_tags is not None else []))
                sig = (
                    tuple(sorted(str(t) for t in raw_list)),
                    cell.get("sequence") or None,
                )
            span = max(1, int(cell.get("span_cells") or 1))
            end_m = start_m + span * increment
            if (open_run and open_run["sig"] == sig
                    and open_run["end"] == start_m):
                open_run["end"] = end_m
            else:
                if open_run:
                    runs.append(open_run)
                open_run = {"sig": sig, "start": start_m, "end": end_m}
        if open_run:
            runs.append(open_run)
        per_day[day] = runs

    # 2. Group identical (start, end, sig) rows across days.
    grouped: dict = {}
    for day, runs in per_day.items():
        for r in runs:
            key = (r["start"], r["end"], r["sig"])
            grouped.setdefault(key, []).append(day)

    # Live cursor readout for conf sequences (name → position info).
    seq_info: dict = {}
    try:
        from krevon.sequence_io import SequenceIO
        for seq in SequenceIO().get_all_sequences_for_station(station):
            total = len(seq.episodes)
            info = {"current_index": seq.current_index,
                    "episode_count": total}
            try:
                if total:
                    rp = seq.episodes[seq.current_index % total].fpath
                    from krevon.library_io import LibraryIO
                    from krevon.db_util import connect_db as _cdb
                    with _cdb(LibraryIO().db_path) as conn:
                        cur = conn.cursor()
                        cur.execute(
                            "SELECT season_number, episode_number "
                            "FROM library_entries WHERE realpath = ? "
                            "LIMIT 1", (rp,))
                        row = cur.fetchone()
                        cur.close()
                    if row and row[0] is not None:
                        info["next_up"] = f"S{row[0]:02d}E{row[1]:02d}"
            except Exception:  # noqa: BLE001
                pass
            seq_info[seq.sequence_name] = info
    except Exception:  # noqa: BLE001
        pass

    # Converted-badge lookup: rules imported from conf rows carry the
    # row's structural key in converted_key.
    converted = {}
    for r in ProgrammingIO().list_rules(station):
        if r.get("converted_key"):
            converted[r["converted_key"]] = r

    conf_rows = []
    for (start, end, sig), days in sorted(grouped.items()):
        tag_ids, sequence = list(sig[0]), sig[1]
        days_l = [d for d in _VALID_DAYS if d in days]
        event = None
        if tag_ids and str(tag_ids[0]).startswith("__event__:"):
            event = str(tag_ids[0]).split(":", 1)[1]
            tag_ids = []
        row = {
            "days": days_l,
            "start_time": _hhmm(start),
            "end_time": _hhmm(end),
            "event": event,
            "tag_ids": tag_ids,
            "tags": _tag_names(tag_ids),
            "sequence": sequence,
            "sequence_info": seq_info.get(sequence) if sequence else None,
        }
        key = _conf_row_key(row)
        row["converted_key"] = key
        cr = converted.get(key)
        if cr:
            row["converted_rule_uuid"] = cr["uuid"]
            row["converted_rule_enabled"] = cr.get("enabled", False)
        conf_rows.append(row)

    manual = [o for o in ProgrammingIO().list_overrides(
        station_name=station, enabled_only=False)
        if not o.get("rule_uuid")]

    return {
        "station": station,
        "increment_minutes": increment,
        "conf_rows": conf_rows,
        "manual_overrides": manual,
    }


def _hhmm_of(m: int) -> str:
    return "midnight" if m >= 24 * 60 else f"{m // 60:02d}:{m % 60:02d}"


def _conf_row_key(row: dict) -> str:
    """Structural identity of a conf row — ties a converted rule back
    to the row it was imported from (badging + double-convert guard)."""
    return "|".join([
        f"{row['start_time']}-{row['end_time']}",
        ",".join(row["days"]),
        ",".join(sorted(str(t) for t in (row.get("tag_ids") or []))),
        row.get("sequence") or "",
    ])


@router.post("/rules/convert", dependencies=[Depends(require_admin)])
async def convert_conf_row_to_rule(request: Request):
    """Import one conf-programming row as a rule ('Convert to rule').

    Thin wrapper over _convert_row_impl (shared with
    /rules/convert-station). The rule is created **PAUSED** — per
    the 2026-09-24 graduation rule, converted rules only start
    mattering when the operator resumes them.

    Body: {station, row: {days, start_time, end_time, tag_ids,
    sequence?}} — the row as served by /rules/station-programming.
    """
    payload = await request.json()
    station = (payload.get("station") or "").strip()
    row = payload.get("row") or {}
    if not station or not row.get("days") or not row.get("start_time"):
        raise HTTPException(status_code=400, detail="station + row required")
    return await asyncio.to_thread(_convert_row_impl, station, row)


def _convert_row_impl(station: str, row: dict) -> dict:
    """Sync core of Convert-to-rule: create a PAUSED rule from one
    conf row, compile it, and seed the episode cursor for sequence
    rows from the last AIRED episode (current-file match, wrap-frozen
    cursor proof). Raises HTTPException on validation problems; runs
    in a worker thread."""
    from krevon import programming_rules as pr

    key = _conf_row_key(row)
    prog_io = ProgrammingIO()
    for r in prog_io.list_rules(station):
        if r.get("converted_key") == key:
            raise HTTPException(status_code=409,
                                detail="This row was already converted "
                                       "(delete that rule to redo).")

    from krevon.station_io import StationIO
    ok, raw, _err = StationIO().read_raw_station_config(station)
    sc = (raw.get("station_conf") or raw) if ok and raw else {}
    increment = int(sc.get("schedule_increment") or 30)

    sequence = row.get("sequence")
    tag_ids = [str(t) for t in (row.get("tag_ids") or [])]
    end_time = row.get("end_time") or ""
    if end_time == "24:00":
        end_time = "23:59"   # rules validate HH:MM; 23:59 ≈ run-to-midnight
    base = {
        "station_name": station,
        "days": [d for d in row["days"] if d in _VALID_DAYS],
        "start_time": row["start_time"],
        "end_time": end_time,
        "duration_minutes": increment,
        "kind": "fill",
        "enabled": False,          # PAUSED — inert until resumed
        "anchor": "continue",
    }
    if sequence:
        # Conf sequences on uses_library stations resolve their tag to
        # a derived_tag (a SHOW) — convert to a sequential show fill.
        if not tag_ids:
            raise HTTPException(status_code=400,
                                detail="Sequence row has no tag to resolve")
        show_ref = pr._tag_label(tag_ids[0])   # UUID → name (== derived_tag)
        if not pr._show_episode_files(show_ref):
            raise HTTPException(
                status_code=400,
                detail=f"Sequence tag {show_ref!r} has no episodes in "
                       f"the library — convert by hand.")
        base.update(source_type="show", source_ref=show_ref,
                    order_mode="sequential")
    else:
        if row.get("event"):
            raise HTTPException(
                status_code=400,
                detail=f"'{row['event']}' rows don't convert — rules-side, "
                       f"simply leaving that time unprogrammed does the "
                       f"same thing (the station goes off-air there).")
        if not tag_ids:
            raise HTTPException(status_code=400, detail="Row has no tags")
        base.update(source_type="tag_pool", source_ref=tag_ids[0],
                    order_mode="shuffle")

    cleaned = _validate_rule_payload(base)
    cleaned["enabled"] = False
    rule = prog_io.create_rule(converted_key=key, **cleaned)
    compiled = pr.compile_rule(rule)

    # Cursor copy for sequence rows: conf sequence position → the
    # rule's own sequence, matched by current FILE (robust to any
    # ordering difference), falling back to the raw index.
    copied = None
    if sequence:
        try:
            from krevon.sequence_io import SequenceIO
            sio = SequenceIO()
            conf_seq = sio.get_sequence(station, sequence,
                                        pr._tag_label(tag_ids[0]))
            st, seq_name, tag_path = pr.sequence_identity(rule)
            if conf_seq and conf_seq.episodes:
                # Adopt the conf sequence's EXACT episode order — the
                # continuity viewers have been watching. ensure_sequence
                # preserves it across every later recompile.
                pr.ensure_sequence(rule, force_order=[
                    ep.fpath for ep in conf_seq.episodes])
            new_seq = sio.get_sequence(st, seq_name, tag_path)
            if conf_seq and new_seq and conf_seq.episodes and new_seq.episodes:
                idx = conf_seq.current_index % len(conf_seq.episodes)
                # Ground-truth guard (2026-09-25): a cursor frozen by
                # the pre-fix wrap bug sat AT the episode count, which
                # mods to 0 and would silently restart the show on
                # conversion. The most recently AIRED (credited)
                # episode is authoritative — continue from it (+1)
                # whenever the airing history knows better.
                aired = _last_credited_sequence_index(
                    station, sequence, conf_seq)
                if aired is not None:
                    idx = (aired + 1) % len(conf_seq.episodes)
                cur_file = conf_seq.episodes[idx].fpath
                new_files = [e.fpath for e in new_seq.episodes]
                new_idx = (new_files.index(cur_file)
                           if cur_file in new_files
                           else min(idx, len(new_files) - 1))
                sio.update_current_index(st, seq_name, tag_path, new_idx)
                copied = new_idx
        except Exception as e:  # noqa: BLE001
            _log.warning("convert: cursor copy failed: %s", e)

    return {"rule": _rule_with_extras(prog_io.get_rule(rule["uuid"])),
            "compiled": compiled, "cursor_copied_to_index": copied}


@router.post("/rules/convert-station", dependencies=[Depends(require_admin)])
async def convert_station_to_rules(request: Request):
    """One-click 'Convert entire station' (grid-sunset tooling,
    2026-09-25): every unconverted, non-event conf row becomes a
    PAUSED rule via the same path as the per-row button — cursors
    seeded from airing ground truth. Nothing airs differently until
    the rules are resumed and a rebuild runs. Rows that fail
    validation are reported, not fatal."""
    payload = await request.json()
    station = (payload.get("station") or "").strip()
    if not station:
        raise HTTPException(status_code=400, detail="station required")

    def _work():
        sp = get_station_programming(station)
        out = {"converted": 0, "skipped_events": 0,
               "skipped_already_converted": 0, "errors": []}
        for row in sp["conf_rows"]:
            if row.get("event"):
                out["skipped_events"] += 1
                continue
            if row.get("converted_rule_uuid"):
                out["skipped_already_converted"] += 1
                continue
            try:
                _convert_row_impl(station, row)
                out["converted"] += 1
            except HTTPException as e:
                out["errors"].append({
                    "row": f"{','.join(row.get('days') or [])} "
                           f"{row.get('start_time')}–{row.get('end_time')} "
                           f"{row.get('sequence') or '+'.join(row.get('tags') or []) or '?'}",
                    "detail": str(e.detail),
                })
        return out
    return await asyncio.to_thread(_work)


@router.post("/rules/resume-all", dependencies=[Depends(require_admin)])
async def resume_all_rules(request: Request):
    """Resume every paused rule on a station (compile included) —
    the graduation runbook's middle step, and the fix for 'resumed
    35 of 36 by hand'. Regens stay operator-initiated: press Rebuild
    after."""
    payload = await request.json()
    station = (payload.get("station") or "").strip()
    if not station:
        raise HTTPException(status_code=400, detail="station required")

    def _work():
        from krevon import programming_rules as pr
        prog_io = ProgrammingIO()
        resumed = 0
        for r in prog_io.list_rules(station):
            if not r.get("enabled"):
                prog_io.update_rule(r["uuid"], enabled=True)
                pr.compile_rule(prog_io.get_rule(r["uuid"]))
                resumed += 1
        return {"resumed": resumed}
    return await asyncio.to_thread(_work)


@router.post("/rules/convert-override", dependencies=[Depends(require_admin)])
async def convert_override_to_rule(request: Request):
    """Promote a MANUAL override to a rule — the layer doctrine
    (2026-09-25): overrides are for special occasions;
    recurring programming belongs on the schedule as rules.

    Atomic swap: a rule is created with the override's exact claim
    (slot kind, same day/time/duration/tag pool, options carried
    over) and enablement, compiled, and the manual override row is
    deleted. No regen — the claim is identical, so nothing airs
    differently until the next rebuild re-attributes the blocks
    (block titles switch from the override's label to episode/movie
    names then)."""
    payload = await request.json()
    try:
        override_id = int(payload.get("override_id"))
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="override_id required")

    def _work():
        from krevon import programming_rules as pr
        prog_io = ProgrammingIO()
        ov = prog_io.get_override(override_id)
        if ov is None:
            raise HTTPException(status_code=404, detail="No such override")
        if ov.get("rule_uuid"):
            raise HTTPException(
                status_code=400,
                detail="That row is rule-compiled — edit its rule on the "
                       "Lineup page instead.")
        if ov.get("source_type") != "tag_pool":
            raise HTTPException(
                status_code=400,
                detail=f"source_type {ov.get('source_type')!r} overrides "
                       f"don't convert yet — convert by hand.")
        station = ov["station_name"]
        af, at = ov.get("active_from"), ov.get("active_to")
        one_shot = af if (af and af == at
                          and not ov.get("day_of_week")) else None
        days = ([ov["day_of_week"]] if ov.get("day_of_week")
                else ([] if one_shot else list(_VALID_DAYS)))
        base = {
            "station_name": station,
            "source_type": "tag_pool",
            "source_ref": ov["source_ref"],
            "days": days,
            "start_time": ov["start_time"],
            "duration_minutes": int(ov.get("duration_minutes") or 30),
            "kind": "slot",
            "order_mode": "shuffle",
            "anchor": "continue",
        }
        if one_shot:
            base["one_shot_date"] = one_shot
        elif af or at:
            base["active_from"], base["active_to"] = af, at
            if ov.get("annual"):
                base["annual"] = True
        for k in ("min_days_between_repeats", "banner_image_path",
                  "intro_clip_path"):
            if ov.get(k) not in (None, ""):
                base[k] = ov[k]
        key = (f"override:{ov.get('day_of_week') or one_shot or 'daily'}"
               f"|{ov['start_time']}|{ov.get('duration_minutes')}"
               f"|{ov['source_ref']}")
        for r in prog_io.list_rules(station):
            if r.get("converted_key") == key:
                raise HTTPException(
                    status_code=409,
                    detail="This override was already converted (delete "
                           "that rule to redo).")
        cleaned = _validate_rule_payload(base)
        cleaned["enabled"] = bool(ov.get("enabled", 1))
        rule = prog_io.create_rule(converted_key=key, **cleaned)
        compiled = pr.compile_rule(rule)
        prog_io.delete_override(override_id)
        return {"rule": _rule_with_extras(prog_io.get_rule(rule["uuid"])),
                "compiled": compiled,
                "deleted_override_id": override_id,
                "dropped_label": ov.get("label")}
    return await asyncio.to_thread(_work)


@router.post("/station-hours", dependencies=[Depends(require_admin)])
async def edit_station_hours(request: Request):
    """Author sign-off / off-air ranges from the Lineup page — the
    last thing only the legacy grid could edit (the grid-sunset
    blocker, 2026-09-25). Writes ONLY event cells in the station
    conf's day_blocks:

      action='set':   every cell in [start_time, end_time) becomes
                      {'event': 'offair'} (the first one 'signoff'
                      when signoff=true, playing the sign-off video).
                      Cells must currently be empty or event cells.
      action='clear': deletes signoff/offair cells in the range,
                      returning it to unprogrammed (filler airs there
                      until a rule claims it).

    Off-air overwrites whatever the grid held (2026-09-26) — conf-
    authored cells in range are displaced (counted in the response)
    and the normalize pass repairs cut span chains. No regen: like
    rules, hours changes air at the next rebuild."""
    payload = await request.json()
    station = (payload.get("station") or "").strip()
    action = payload.get("action")
    days = [d for d in (payload.get("days") or []) if d in _VALID_DAYS]
    signoff = bool(payload.get("signoff"))

    def _mins(t):
        try:
            h, m = str(t).split(":")
            return int(h) * 60 + int(m)
        except Exception:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"Bad time {t!r}")

    if not station or action not in ("set", "clear") or not days:
        raise HTTPException(
            status_code=400,
            detail="station, action ('set'|'clear') and days are required")
    start_m = _mins(payload.get("start_time"))
    end_m = _mins(payload.get("end_time"))
    if not (0 <= start_m < end_m <= 24 * 60):
        raise HTTPException(
            status_code=400,
            detail="start_time must be before end_time (end may be 24:00)")

    def _work():
        from krevon.station_io import StationIO
        from krevon.station_manager import StationManager
        sio = StationIO()
        ok, raw, _err = sio.read_raw_station_config(station)
        if not ok or not raw:
            raise HTTPException(status_code=404,
                                detail=f"No station config for {station!r}")
        sc = raw.get("station_conf") or raw
        if not any(d in sc for d in _VALID_DAYS):
            raise HTTPException(
                status_code=400,
                detail="Station has no weekly day_blocks grid to edit.")
        increment = int(sc.get("schedule_increment") or 30)
        slots = [f"{m // 60:02d}:{m % 60:02d}"
                 for m in range(start_m, end_m, increment)]
        # Off-air is the transmitter switch — it overwrites whatever
        # the grid held (2026-09-26: off-air hours can be set
        # anywhere). Conf-authored cells in range are displaced and
        # reported; the normalize pass below repairs any span chain
        # the overwrite cuts through.
        displaced = 0
        for day in days:
            d = sc.get(day) or {}
            for t in slots:
                cell = d.get(t)
                if (isinstance(cell, dict)
                        and cell.get("event") not in ("signoff", "offair")):
                    displaced += 1
        changed = 0
        for day in days:
            d = sc.setdefault(day, {})
            for i, t in enumerate(slots):
                if action == "set":
                    d[t] = {"event": "signoff"
                            if (signoff and i == 0) else "offair"}
                    changed += 1
                elif (isinstance(d.get(t), dict)
                        and d[t].get("event") in ("signoff", "offair")):
                    del d[t]
                    changed += 1
        try:
            from krevon.schedule_grid import normalize_station_grid
            fixes = normalize_station_grid(sc)
            if fixes:
                _log.info("station-hours: normalized %d span(s) after "
                          "overwrite: %s", len(fixes),
                          "; ".join(fixes[:8]))
        except Exception as e:  # noqa: BLE001
            _log.warning("station-hours: grid normalize skipped: %s", e)
        path = sio.find_config_by_network_name(station)
        if not path:
            raise HTTPException(status_code=404,
                                detail=f"No conf file found for {station!r}")
        ok2, msg = sio.write_station_config(path, raw)
        if not ok2:
            raise HTTPException(status_code=500, detail=msg)
        try:
            StationManager()._reload_stations()
        except Exception as e:  # noqa: BLE001
            raise HTTPException(
                status_code=500,
                detail=f"Conf written but station reload failed: {e} — "
                       f"restart the master to pick it up.")
        # FYI for the couch: enabled rules whose airtime falls inside
        # the new dark range — they stay scheduled but won't play
        # while the transmitter is off (off-air outranks rules).
        shadowed = []
        if action == "set":
            try:
                for r in ProgrammingIO().list_rules(station):
                    if not r.get("enabled", True):
                        continue
                    hits = {}
                    for d in (_rule_days_of(r) & set(days)):
                        rs, re_ = _rule_span_for_day(r, d)
                        if rs < end_m and start_m < re_:
                            hits[d] = (max(rs, start_m), min(re_, end_m))
                    if hits:
                        shadowed.append({
                            "name": _rule_display_name(r),
                            "windows_txt": _contest_windows_txt(hits)})
            except Exception:  # noqa: BLE001
                pass
        return {"ok": True, "action": action, "days": days,
                "cells_changed": changed, "shadowed_rules": shadowed,
                "displaced_cells": displaced if action == "set" else 0}
    return await asyncio.to_thread(_work)


@router.post("/graduation/snapshot", dependencies=[Depends(require_admin)])
async def graduation_snapshot(request: Request):
    """The pre-graduation parachute: capture manual overrides, every
    sequence cursor and the full future schedule window to a JSON
    file under runtime/graduation/ BEFORE converting a station.
    /graduation/diff checks against it; /graduation/rollback restores
    from it."""
    payload = await request.json()
    station = (payload.get("station") or "").strip()
    if not station:
        raise HTTPException(status_code=400, detail="station required")
    from krevon.graduation import snapshot_station
    return await asyncio.to_thread(snapshot_station, station)


@router.get("/graduation/diff")
def graduation_diff(station: str):
    """Current future schedule vs the latest graduation snapshot —
    the health check after graduating (and the proof after a
    rollback). Read-only."""
    from krevon.graduation import diff_station
    try:
        return diff_station(station)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/graduation/rollback", dependencies=[Depends(require_admin)])
async def graduation_rollback(request: Request):
    """Undo a graduation from the latest snapshot: rules (+compiled
    overrides +rule sequences) deleted, manual overrides re-inserted,
    conf sequence cursors mapped forward from the rule cursors, then
    the standard async regen rebuilds the window from conf. Poll the
    returned status_url; run /graduation/diff after to confirm the
    schedule is back."""
    payload = await request.json()
    station = (payload.get("station") or "").strip()
    if not station:
        raise HTTPException(status_code=400, detail="station required")
    from krevon.graduation import rollback_station
    try:
        report = await asyncio.to_thread(rollback_station, station)
    except FileNotFoundError as e:
        raise HTTPException(status_code=409, detail=str(e))
    task_id, _deduped = _trigger_regen_async(
        {"station_name": station}, action="graduation_rollback")
    report["regen_task_id"] = task_id
    report["status_url"] = f"/overrides/regen-status?task_id={task_id}"
    return report


def _last_credited_sequence_index(station: str, sequence_name: str,
                                  conf_seq) -> Optional[int]:
    """Index into ``conf_seq.episodes`` of the most recently AIRED
    (credited) episode of this conf sequence on this station, or None
    when nothing credited is on record (fresh sequence, or the file
    aired last is no longer in the episode list). Used by convert to
    seed the rule cursor from airing ground truth instead of a
    possibly wrap-frozen ``current_index``. For a stacked block the
    LAST stacked episode is the furthest aired."""
    import json as _json
    import sqlite3
    from krevon.station_manager import StationManager
    try:
        con = sqlite3.connect(StationManager().server_conf["db_path"])
        con.row_factory = sqlite3.Row
        row = con.execute(
            """SELECT content_json FROM liquid_blocks
                WHERE station = ? AND count_credited = 1
                  AND sequence_key LIKE ?
                ORDER BY start_time DESC LIMIT 1""",
            (station, f'%"{sequence_name}"%'),
        ).fetchone()
        if row is None:
            con.close()
            return None
        cj = _json.loads(row["content_json"])
        ids = cj if isinstance(cj, list) else [cj]
        if not ids:
            con.close()
            return None
        lib = con.execute(
            "SELECT realpath FROM library_entries WHERE id = ?",
            (ids[-1],),
        ).fetchone()
        con.close()
        if lib is None:
            return None
        by_path = {ep.fpath: i for i, ep in enumerate(conf_seq.episodes)}
        return by_path.get(lib["realpath"])
    except Exception:  # noqa: BLE001
        return None


# In-memory store for dry-run schedule previews (small, master-only).
_preview_jobs: dict = {}


@router.post("/rules/preview-schedule", dependencies=[Depends(require_admin)])
def start_schedule_preview(station: str, days: int = 7):
    """Dry-run: 'what would this station's next N days look like if ALL
    its rules (including paused/converted ones) were live?' Runs the
    real generator against a DB SNAPSHOT in an isolated SUBPROCESS —
    the live schedule, DB and confs are never written. Returns a
    task_id; poll GET /rules/preview-schedule/status."""
    import os
    import subprocess
    import sys
    import tempfile
    import threading
    import uuid as _uuid

    days = max(1, min(int(days or 7), 14))
    for tid, job in _preview_jobs.items():
        if job.get("station") == station and job.get("state") == "running":
            return {"task_id": tid, "deduped": True}

    task_id = _uuid.uuid4().hex
    out_path = tempfile.mktemp(prefix="lineup_preview_", suffix=".json")
    _preview_jobs[task_id] = {"state": "running", "station": station}

    def _worker():
        job = _preview_jobs[task_id]
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "krevon.programming_preview",
                 station, str(days), out_path],
                cwd=os.getcwd(), capture_output=True, text=True, timeout=600,
            )
            if proc.returncode != 0:
                job.update(state="error",
                           error=(proc.stderr or proc.stdout or "")[-600:])
                return
            with open(out_path, encoding="utf-8") as fh:
                result = json.load(fh)
            if result.get("ok"):
                job.update(state="done", result=result)
            else:
                job.update(state="error",
                           error=result.get("error", "unknown"))
        except Exception as e:  # noqa: BLE001
            _log.exception("schedule preview failed: %s", e)
            job.update(state="error", error=repr(e))
        finally:
            try:
                import os as _os
                _os.remove(out_path)
            except OSError:
                pass

    threading.Thread(target=_worker,
                     name=f"krevon-lineup-preview-{task_id[:8]}",
                     daemon=True).start()
    return {"task_id": task_id, "deduped": False}


@router.get("/rules/preview-schedule/status")
def schedule_preview_status(task_id: str):
    job = _preview_jobs.get(task_id)
    if job is None:
        raise HTTPException(status_code=404, detail="No such preview task")
    return job
