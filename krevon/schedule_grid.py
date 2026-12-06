"""Continuation-chain normalization for the weekly schedule grid.

A multi-cell span in the schedule grid is authored as a HEAD cell
(`{"tags": <tag/uuid>, "span_cells": N, ...}`) followed by N-1
`{"event": "continued"}` cells. Editing can leave the head's
`span_cells` out of sync with the actual `continued` markers — e.g.
dropping new content onto a cell that was a continuation of an earlier
span, without shrinking that earlier head or clearing its now-stray
trailing `continued`. The V2 generator's integrity check then REFUSES
to build (a station can get wedged into an un-regennable state).

This module reconciles a grid deterministically so it's always
internally consistent. Canonical rule — **new content wins, spans
truncate to fit**:

  - A head's span is truncated at the first following cell that is NOT
    a `continued` cell (a new placement / empty / signoff wins).
  - `span_cells` is set to the actual continuation count + 1 (removed
    when it collapses to a single cell).
  - `continued` markers beyond a head's span, and orphan `continued`
    markers with no preceding head, are cleared.

Used at two layers:
  1. WRITE-TIME (station save) — prevents an inconsistent grid from
     ever being persisted.
  2. GENERATOR SELF-HEAL — the V2 generator normalizes + logs instead
     of hard-refusing, so a pre-existing / imported / older-data grid
     regenerates cleanly rather than blocking.

Pure + dependency-free; unit-testable. 2026-05-30.
"""
from __future__ import annotations

from typing import List, Optional, Tuple

DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday",
        "saturday", "sunday")


def _slot_keys() -> List[str]:
    """All 48 half-hour cell keys for a day, in week-time order."""
    return [f"{h:02d}:{m:02d}" for h in range(24) for m in (0, 30)]


def _get_cell(day_block: dict, key: str) -> Tuple[Optional[dict], Optional[str]]:
    """Fetch a cell tolerating padded ('06:30') and unpadded ('6:30')
    key forms. Returns (cell, real_key) or (None, None)."""
    if key in day_block:
        return day_block[key], key
    alt = f"{int(key[:2])}:{key[3:]}"
    if alt in day_block:
        return day_block[alt], alt
    return None, None


def authored_tags_requiring_duration(station_conf: dict) -> set:
    """Return the set of tag strings authored on this station's day_block
    that GENUINELY require a `normal_duration_minutes` row to schedule.

    SINGLE SOURCE OF TRUTH for "does this tag need a duration?" — both the
    V2 generation preflight (`generator._preflight_tag_metadata`) and the
    boot/regen integrity check (`schedule_integrity`) call this so they
    can never drift (the drift between them is exactly what wedged the
    Random TV channel — one was fixed, the mirror wasn't).

    A tag needs a duration only when the cell can't size itself:
      * `span_cells` present       → block-driven, size explicit → NO.
      * `tags` + a following `{event: continued}` (a continuation-chain
        HEAD) → chain length is sized FROM the tag duration → YES.
      * `tags` alone, no span, not a chain head (a standalone single
        cell) → `_resolve_span_cells` defaults it to ONE cell at
        runtime ("a tag in a cell takes that cell") → NO.

    Caller diffs the returned set against its own duration map to find
    the tags that are actually missing metadata.
    """
    try:
        increment_min = int(station_conf.get("schedule_increment", 30) or 30)
    except (TypeError, ValueError):
        increment_min = 30

    def _is_continuation_head(day_block, cell_key, next_day_block) -> bool:
        try:
            hh, mm = cell_key.split(":")
            cur = int(hh) * 60 + int(mm)
        except (ValueError, AttributeError):
            return True  # legacy hour-key ('9') — be conservative
        nxt = cur + increment_min
        if nxt >= 24 * 60:
            nxt -= 24 * 60          # rolls into next day
            block = next_day_block
        else:
            block = day_block
        nk_h, nk_m = nxt // 60, nxt % 60
        nc = (block.get(f"{nk_h:02d}:{nk_m:02d}")
              or block.get(f"{nk_h}:{nk_m:02d}"))
        return isinstance(nc, dict) and nc.get("event") == "continued"

    needs: set = set()
    for di, day in enumerate(DAYS):
        day_block = station_conf.get(day) or {}
        next_day_block = station_conf.get(DAYS[(di + 1) % 7]) or {}
        for cell_key, cell in day_block.items():
            if not isinstance(cell, dict):
                continue
            tag = cell.get("tags")
            if not (isinstance(tag, str) and tag):
                continue
            try:
                span = (int(cell["span_cells"])
                        if cell.get("span_cells") is not None else 0)
            except (TypeError, ValueError):
                span = 0
            if span >= 1:
                continue
            if not _is_continuation_head(day_block, cell_key, next_day_block):
                continue
            needs.add(tag)
    return needs


def _normalize_days(station_conf: dict, days: Tuple[str, ...],
                    increment_minutes: int,
                    tag_duration_map: Optional[dict]) -> List[str]:
    """Shared walker: reconcile continuation chains IN PLACE across the
    given day sequence as ONE FLAT TIMELINE (matching the generator's
    `_continuation_chain_status`, which validates the flattened week).

    Walking per-day was the midnight bug: a head at 23:30 spanning into
    the next day was truncated at the day boundary AND the next day's
    00:00 `continued` was cleared as an "orphan" — then persisted at
    station save, silently shrinking every cross-midnight show. The flat
    walk lets chains adopt/backfill across midnight.

    End-of-week boundary (a Sunday-night chain that would wrap to
    Monday): mirror the integrity check's "boundary-OK" stance — an
    authored span_cells that runs off the end of the week is left
    intact, not truncated. (A leading Monday 00:00 `continued` is still
    cleared as an orphan; the integrity check flags that shape too, so
    week-wrap chains are uniformly unsupported rather than half-eaten.)
    """
    changes: List[str] = []
    inc = increment_minutes if (increment_minutes and increment_minutes > 0) else 30
    tag_duration_map = tag_duration_map or {}
    keys = _slot_keys()
    flat: List[Tuple[str, str]] = [(day, k) for day in days for k in keys]
    n = len(flat)

    def cell_at(idx: int) -> Tuple[Optional[dict], str, str]:
        day, key = flat[idx]
        block = station_conf.get(day)
        if not isinstance(block, dict):
            return None, day, key
        c, _real = _get_cell(block, key)
        return c, day, key

    i = 0
    while i < n:
        cell, day, key = cell_at(i)
        if not isinstance(cell, dict) or not cell:
            i += 1
            continue
        if cell.get("event") == "continued":
            # Reached here only if NOT consumed by a head's chain walk
            # below → orphan. Clear the marker.
            cell.pop("event", None)
            changes.append(f"{day} {key}: cleared orphan 'continued'")
            i += 1
            continue
        if not cell.get("tags"):
            i += 1            # signoff / offair / empty
            continue

        # Head cell. Authored span_cells WINS (defines its own envelope).
        # With none authored, derive the intended span from the tag's
        # normal_duration so a lone 60m head gets its continuation filled.
        declared = cell.get("span_cells")
        try:
            declared_n = int(declared) if declared is not None else None
        except (TypeError, ValueError):
            declared_n = None
        if declared_n is not None and declared_n < 1:
            declared_n = None

        # Two knobs:
        #  * adopt_cap — how many trailing `continued` cells this head may
        #    CLAIM. Authored span_cells caps it at declared-1 (truncate to
        #    fit). With NO authored span, adoption is UNBOUNDED so a real
        #    head never orphans its own continuation — this is what stops a
        #    bare head+`continued` grid (SciFi's shape) from being stripped.
        #  * backfill_to — only with NO authored span + a duration map: the
        #    normal_duration-derived cell count, up to which EMPTY cells get
        #    materialized as `continued` (the grid editor renders these as an
        #    inferred ↑; the generator's check needs them explicit).
        if declared_n is not None:
            adopt_cap = declared_n - 1
            backfill_to = 0
        else:
            adopt_cap = None                 # unbounded adopt
            norm = tag_duration_map.get(cell.get("tags"))
            backfill_to = (max(1, int(norm) // inc)
                           if (norm and int(norm) > 0) else 1)

        # Walk forward (crossing midnight freely): adopt existing
        # `continued`, backfill empties within backfill_to, and STOP at
        # the first new head / explicit off-air (new content wins, span
        # truncates to fit).
        actual = 0
        k = 1
        hit_week_end = False
        while True:
            j = i + k
            if j >= n:
                hit_week_end = True
                break
            if adopt_cap is not None and k > adopt_cap:
                break
            jc, jday, jkey = cell_at(j)
            if isinstance(jc, dict) and jc.get("event") == "continued":
                actual += 1
                k += 1
                continue
            is_empty = (not isinstance(jc, dict) or not jc
                        or (not jc.get("tags") and not jc.get("event")))
            if declared_n is None and is_empty and k < backfill_to:
                # setdefault: a cross-midnight backfill may land on a day
                # the conf doesn't carry yet.
                station_conf.setdefault(jday, {})[jkey] = {"event": "continued"}
                changes.append(
                    f"{jday} {jkey}: filled 'continued' "
                    f"(auto-span for {day} {key})")
                actual += 1
                k += 1
                continue
            break
        new_n = actual + 1
        if declared_n is not None:
            if hit_week_end and new_n < declared_n:
                # Chain ran off the end of the authored week — boundary-
                # OK (see docstring). Keep the authored span untouched.
                pass
            elif new_n != declared_n:
                if new_n <= 1:
                    if cell.pop("span_cells", None) is not None:
                        changes.append(
                            f"{day} {key}: span_cells {declared!r} -> none")
                else:
                    cell["span_cells"] = new_n
                    changes.append(
                        f"{day} {key}: span_cells {declared!r} -> {new_n}")
        elif new_n > 1:
            # Stamp the derived span so downstream span_cells consumers agree.
            cell["span_cells"] = new_n
            changes.append(
                f"{day} {key}: span_cells none -> {new_n} (from duration)")
        # Skip past the head + its (now-consistent) continuations.
        i = i + new_n
    return changes


def normalize_day_block(day_block: dict, increment_minutes: int = 30,
                        tag_duration_map: Optional[dict] = None) -> List[str]:
    """Reconcile ONE day's continuation chains IN PLACE (single-day view
    of `_normalize_days`; the end of the day is treated as the week
    boundary). Returns human-readable change descriptions.

    `tag_duration_map` (tag/uuid -> normal_duration_minutes), when given,
    enables BACKFILL: a head with NO authored `span_cells` whose tag's
    normal_duration spans multiple cells (e.g. a 60m show in a 30m grid)
    gets its trailing continuation cells materialized as `{event:
    'continued'}`. Without it (write-time callers), authored spans are
    only reconciled DOWN to their actual `continued` markers.

    NOTE: cross-midnight chains need week context — callers holding a
    full station conf must use `normalize_station_grid`, which walks all
    seven days as one timeline."""
    if not isinstance(day_block, dict) or not day_block:
        return []
    wrapper = {"_day": day_block}
    out = _normalize_days(wrapper, ("_day",), increment_minutes,
                          tag_duration_map)
    return [c.replace("_day ", "") for c in out]


def normalize_station_grid(station_conf: dict,
                           increment_minutes: int = 30,
                           tag_duration_map: Optional[dict] = None) -> List[str]:
    """Normalize a station conf's whole week IN PLACE as ONE flat
    timeline — chains adopt and backfill ACROSS midnight (see
    `_normalize_days`; this is what fixes 23:30-spanning shows being
    shrunk at save time). Returns combined change descriptions, each
    prefixed with its day. `tag_duration_map` enables normal_duration
    backfill; omit it for write-time (span_cells-only) passes."""
    if not isinstance(station_conf, dict):
        return []
    return _normalize_days(station_conf, DAYS, increment_minutes,
                           tag_duration_map)
