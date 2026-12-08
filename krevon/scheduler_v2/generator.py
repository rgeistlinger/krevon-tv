"""Scheduler V2 — top-level generator.

Phase 2 entry point: walks the schedule grid for one station,
calls the sizing layer for each slot, persists `liquid_blocks`
rows with V2-specific columns populated.

Phase 2 SCOPE:
    - Sequence-bearing slots (hour cells with `tags` + `sequence`)
      go through `decide_sizing` for clean-fit / stack / break-
      stretch decisions.
    - Signoff slots produce offair blocks (passthrough behavior).
    - OVERRUN, BLEED, CANCELLATION, RANDOM-FILL: not yet
      implemented. If a single ep exceeds its slot, the generator
      raises NotImplementedError so we know to wait for Phase 3+.
    - Tag-only-pool slots (no sequence) raise NotImplementedError;
      Phase 3+ adds catalog-pick logic.

Spec: KREVON_SCHEDULER_V2.md §4 (algorithm), §7 (Phase 2).
"""

from __future__ import annotations

import datetime
import json
import os
from typing import Optional

from krevon.dst_utils import advance_local_naive, block_end, real_seconds
from krevon.media_path import file_key, local_path, to_library_path
from krevon.scheduler_v2.types import (
    BlockKind,
    Decision,
    DecisionKind,
    OverrunStrategy,
    Slot,
    StationConfig,
)
from krevon.scheduler_v2.sizing import decide_sizing
from krevon.scheduler_v2.sizing import stack_cap_for as _stack_cap_for
from krevon.scheduler_v2.overrun import classify_overrun
from krevon.scheduler_v2.sequence_reader import read_sequence_episodes
from krevon.scheduler_v2.resolution import (
    FutureSlot,
    resolve_overrun,
)


# ============================================================
# Phase 10 — atomic-cell + multi-cell-span model (§16)
# ============================================================
#
# Per spec §16 (Model Pivot 2026-05-06 late evening):
#
# - CELL = one atomic `schedule_increment` slice (typically 30 min).
#   The iteration unit. The grid's finest authoring granularity.
# - SPAN = N consecutive cells held by one piece of content. N is
#   `ceil(tag.normal_duration_minutes × 60 / increment_seconds)`.
#   The span IS the picker's envelope: density, overrun trigger,
#   pad budget all use `span_seconds = N × increment_seconds`.
# - BLOCK = a row in `liquid_blocks`. ONE block per span. Cells
#   2..N of the span persist as additional rows with
#   `block_kind = consumed` pointing at the span's first row.
#
# §16.6 authoring shape: `day_block` stays hour-keyed today
# (`{"20": {"tags": "Cheers"}}`). At gen time, V2 expands each
# hour cell into M = 60min / increment atomic cells, all bearing
# the same tag. The picker walks them.
#
# §16.7 multi-cell conflict: a tag whose span requires more cells
# than are contiguously authored with the same tag (or empty
# signoff) is REFUSED. First cell becomes off-air pad with a
# `MULTICELL_SPAN_CONFLICT` audit row.


def _stack_display_title(titles) -> str:
    """Guide title for a stacked slot: every episode by name — the
    Saturday-morning broadcast convention (2026-05-14,
    backlog/guide_stack_visualization.md Option A). Same-show
    consecutive-episode runs collapse to 'Show S01E01–02'; anything
    else joins with ' + '. Falls back to the old 'first (+ N more)'
    only when the input is unusable."""
    import re as _re
    titles = [str(t).strip() for t in (titles or []) if t]
    if not titles:
        return ""
    if len(titles) == 1:
        return titles[0]
    parsed = []
    for t in titles:
        m = _re.match(r"^(.*?)[\s._-]*S(\d+)[\s._-]*E(\d+)\b", t,
                      _re.IGNORECASE)
        parsed.append((m.group(1).strip(), int(m.group(2)),
                       int(m.group(3))) if m else None)
    if all(parsed) and len({(p[0].lower(), p[1]) for p in parsed}) == 1:
        eps = [p[2] for p in parsed]
        if eps == list(range(eps[0], eps[0] + len(eps))):
            show, season = parsed[0][0], parsed[0][1]
            return (f"{show} S{season:02d}E{eps[0]:02d}"
                    f"–{eps[-1]:02d}")
        show, season = parsed[0][0], parsed[0][1]
        return f"{show} S{season:02d} " + " + ".join(
            f"E{e:02d}" for e in eps)
    return " + ".join(titles)


def _preflight_tag_metadata(
    station_conf: dict,
    tag_duration_map: dict[str, int],
) -> set[str]:
    """Phase 10C / Lock C (§15.3): scan every tag the station's
    day_block authors and return the set with no tag_metadata row.

    Walks all 7 day-of-week × 24-hour cells. Collects each authored
    `tags` value that GENUINELY needs a `normal_duration_minutes` row,
    and returns the SET of those that lack one.

    A tag's metadata is only required when the cell can't otherwise
    determine its own size:
      * `span_cells` present  → block-driven, size is explicit → NOT
        required (KREVON_SPAN_CELLS.md rule 1, span wins over tag).
      * `tags` + a following `{event: continued}` (continuation-chain
        HEAD) → the chain length is sized FROM the tag duration, so it
        IS required.
      * `tags` alone, no span, no following `continued` (a standalone
        single cell) → `_resolve_span_cells` point (3) already defaults
        this to ONE cell at runtime ("a tag in a cell takes that
        cell"). Requiring metadata here is a false refusal that
        contradicts the runtime — so it is NOT required. (Fixed
        2026-06-05: single-cell global-tag pools, e.g. a 30-min
        "Random" pool, were refused by this gate even though the
        runtime would happily run them as 30-min blocks.)

    Empty set = preflight passed; caller proceeds with regen.
    Non-empty set = caller refuses with a "fix these tags" message.

    Doesn't (yet) inspect override pool tag references or Q4 fill
    tags — those fall back to per-block Lock B (§15.2) graceful
    degradation if missing. Future expansion: add programming_io
    override scanning here.
    """
    from krevon.schedule_grid import authored_tags_requiring_duration
    seen_tags = authored_tags_requiring_duration(station_conf)
    missing = {t for t in seen_tags if t not in tag_duration_map}
    return missing


def _continuation_chain_status(
    station_conf: dict,
    tag_duration_map: dict[str, int],
    schedule_increment_minutes: int = 30,
) -> list[dict]:
    """§17.2.4 continuation-chain integrity check.

    Walks the day_block in week-time order (Mon 00:00 → Sun 23:30,
    optionally crossing the Sun→Mon boundary for cross-week chains)
    and verifies every continuation chain matches its head cell's
    `normal_duration_minutes`.

    Returns a list of error dicts (empty list = OK). Each error has:
      day, cell, message — operator-friendly.

    Catches the §17 cases:
      - Orphan `continued` (no preceding head)
      - Missing continuation (head's chain truncated by foreign content)
      - Extra continuation (chain longer than head's normal_duration)
      - Continuation broken by signoff / offair / different-tag content
      - Cross-day chains validated end-to-end

    Cell-keyed authoring only — hour-keyed legacy configs implicitly
    have correct chains by their authoring shape (every cell in the
    hour bears the same tag, and §16.7's same-tag adjacency rule
    handles the span). Hour-keyed configs are skipped (returns []
    without inspection); the migration tool converts them to
    cell-keyed where this check then applies.
    """
    days = ("monday", "tuesday", "wednesday", "thursday", "friday",
            "saturday", "sunday")
    errors: list[dict] = []

    # Build a flat ordered list of (day_idx, hour, minute, cell) for
    # the 7 × 48 = 336 cells of the week. Preserves insertion order
    # for cross-day chain inspection.
    flat: list[tuple[int, int, int, dict, str]] = []
    has_cell_keyed = False
    for day_idx, day in enumerate(days):
        day_block = station_conf.get(day) or {}
        for hour in range(24):
            for minute in (0, 30):
                # Use _hour_cell_at-equivalent resolution. The cell
                # may come from cell-keyed or hour-keyed.
                cell_key_padded = f"{hour:02d}:{minute:02d}"
                cell_key_unpadded = f"{hour}:{minute:02d}"
                cell = (
                    day_block.get(cell_key_padded)
                    or day_block.get(cell_key_unpadded)
                )
                if cell is not None:
                    has_cell_keyed = True
                    flat.append((day_idx, hour, minute, cell or {}, day))
                else:
                    legacy = day_block.get(str(hour))
                    flat.append((day_idx, hour, minute, legacy or {},
                                 day))

    if not has_cell_keyed:
        # Pure hour-keyed legacy config — skip the §17 check.
        return []

    # Walk and validate
    i = 0
    while i < len(flat):
        day_idx, hour, minute, cell, day_name = flat[i]
        cell_event = cell.get("event")
        cell_tags = cell.get("tags")

        if cell_event == "continued":
            # Orphan check: previous cell must be a head or another
            # continued belonging to a chain we'd already counted.
            # The forward walk only flags orphans at their FIRST
            # appearance — once a head is seen, we walk its expected
            # chain in one shot below.
            prev_cell = flat[i - 1][3] if i > 0 else {}
            prev_event = prev_cell.get("event") if prev_cell else None
            prev_has_tags = bool(prev_cell.get("tags")) if prev_cell else False
            if not prev_has_tags and prev_event != "continued":
                errors.append({
                    "day": day_name,
                    "cell": f"{hour:02d}:{minute:02d}",
                    "message": (
                        f"{day_name} {hour:02d}:{minute:02d} is marked "
                        f"'continued' but the preceding cell has no head "
                        f"content."
                    ),
                })
            i += 1
            continue

        if not cell_tags:
            # Signoff / offair / empty — nothing to validate
            i += 1
            continue

        # Head cell: how many continuation cells should it own?
        #
        # span_cells precedence (KREVON_SPAN_CELLS.md rule 1, same as
        # `_resolve_span_cells` and `_preflight_tag_metadata`/e54f64c):
        # an operator-authored `span_cells: N` on the head defines its
        # OWN envelope and WINS over the tag's normal_duration. Without
        # this, dragging a tag across cells (e.g. `cartoons` 30m across
        # 4 cells → span_cells:4) was REFUSED because the chain check
        # derived 0 continuations from normal_duration and then saw the
        # authored `continued` cells as orphans.
        norm_minutes = tag_duration_map.get(cell_tags)
        _authored_span = cell.get("span_cells")
        _span_n = None
        if _authored_span is not None:
            try:
                _span_n = int(_authored_span)
            except (TypeError, ValueError):
                _span_n = None
        if _span_n is not None and _span_n >= 1:
            expected_continuation = _span_n - 1
            chain_basis = f"span_cells={_span_n}"
        else:
            if norm_minutes is None or norm_minutes <= 0:
                # Lock C catches missing metadata before this check
                # fires; don't double-error here. Move on.
                i += 1
                continue
            expected_continuation = (
                norm_minutes // schedule_increment_minutes
            ) - 1
            if expected_continuation < 0:
                expected_continuation = 0
            chain_basis = f"normal_duration={norm_minutes}m"

        # Walk the next `expected_continuation` cells; each must be
        # `event: continued`. After that, the cell should NOT be
        # continued (or chain over-runs the head's span).
        for k in range(1, expected_continuation + 1):
            j = i + k
            if j >= len(flat):
                # End of week without finishing chain — only an error
                # if this is the last week we can wrap (cross-week
                # wraparound is allowed; if your head is at Sun 23:30
                # and normal_duration=60, the continued cell wraps to
                # Mon 00:00 on the NEXT regen pass). For now treat
                # as boundary-OK and let the next regen catch it.
                break
            j_cell = flat[j][3]
            j_event = j_cell.get("event")
            if j_event == "continued":
                continue
            # Failure: chain truncated
            errors.append({
                "day": day_name,
                "cell": f"{hour:02d}:{minute:02d}",
                "message": (
                    f"{day_name} {hour:02d}:{minute:02d} is "
                    f"'{cell_tags}' ({chain_basis}, "
                    f"expects {expected_continuation} continuation "
                    f"cell{'s' if expected_continuation != 1 else ''}), "
                    f"but cell {flat[j][4]} {flat[j][1]:02d}:{flat[j][2]:02d} "
                    f"is "
                    f"{'`' + j_event + '`' if j_event else ('content `' + str(j_cell.get('tags')) + '`' if j_cell.get('tags') else 'empty')}."
                ),
            })
            break

        # Extra-continuation check: cell at i + expected_continuation + 1
        # MUST NOT be `continued`.
        end_j = i + expected_continuation + 1
        if end_j < len(flat):
            end_cell = flat[end_j][3]
            if end_cell.get("event") == "continued":
                errors.append({
                    "day": day_name,
                    "cell": f"{hour:02d}:{minute:02d}",
                    "message": (
                        f"{day_name} {hour:02d}:{minute:02d} is "
                        f"'{cell_tags}' ({chain_basis}, "
                        f"spans only {expected_continuation} continuation "
                        f"cell{'s' if expected_continuation != 1 else ''}), "
                        f"but {flat[end_j][4]} {flat[end_j][1]:02d}:"
                        f"{flat[end_j][2]:02d} is also marked 'continued'."
                    ),
                })

        # Skip past the chain so we don't re-flag the continued cells
        # as orphans when we resume the outer loop.
        i = i + 1 + expected_continuation
        continue

    return errors


def _resolve_span_cells(
    tag: Optional[str],
    tag_duration_map: dict[str, int],
    increment_seconds: int,
    hour_cell: Optional[dict] = None,
) -> Optional[int]:
    """Return how many atomic cells (N) a span claims, or None when no
    span can be resolved at all.

    Resolution precedence (KREVON_SPAN_CELLS.md):
      1. `hour_cell.span_cells` (int >= 1) — operator-authored span via
         the schedule grid drag handle. Wins over tag metadata.
      2. `tag_metadata.normal_duration_minutes` — tag's explicit default.
      3. Tag is set but has no metadata → default to 1 cell.
         (Operator mental model: "a tag in a cell takes that cell.")
         Custom global tags and genre tags rarely carry their own
         tag_metadata row; without this default they'd hit
         MISSING_TAG_METADATA and fall to off-air on every authored
         use. Defaulting to 1 cell lets the picker run; if the pool
         is empty (e.g. typo'd tag name), the picker returns no
         candidates and the existing fallback path fires — same
         end-state as today but only for the genuine empty-pool case.
      4. No tag at all → None (caller treats as empty cell).

    N = ceil(seconds_needed / increment_seconds), clamped to at least 1.
    """
    if hour_cell is not None:
        authored = hour_cell.get("span_cells")
        try:
            authored_n = int(authored) if authored is not None else 0
        except (TypeError, ValueError):
            authored_n = 0
        if authored_n >= 1:
            return authored_n
    if not tag:
        return None
    minutes = tag_duration_map.get(tag)
    if minutes is None or minutes <= 0:
        # Tag referenced but no metadata — default to one cell.
        # See docstring point (3).
        return 1
    seconds_needed = int(minutes) * 60
    n = (seconds_needed + increment_seconds - 1) // increment_seconds
    return max(n, 1)


def _cursor_tag_name(tag_path: str) -> str:
    """Resolve a day_block tag value (a global-tag UUID post-Phase-3.5)
    to the NAME used as the in_memory_cursors / named_sequence key.
    The main generation loop, snapshot pin, and seed builder all key by
    NAME — any lookup built from a raw cell value MUST coerce through
    here or it silently misses the cursor (the bug family behind the
    2026-06 sequence saga; two more sites were found in the overrun
    resolver during the 2026-06-10 review)."""
    try:
        from krevon.tag_resolver import is_uuid as _iu, to_name as _tn
        if _iu(tag_path):
            resolved = _tn(tag_path)
            if resolved:
                return resolved
    except Exception:
        pass
    return tag_path


def _hour_cell_at(
    station_conf: dict,
    cell_dt: datetime.datetime,
) -> dict:
    """Read the day_block cell that covers this atomic cell.

    Phase 11 / §17 introduced cell-keyed authoring: each 30-min
    cell has its own key in `"HH:MM"` form (e.g. `"21:00"`,
    `"21:30"`). Legacy hour-keyed `"H"` configs are still readable
    during the migration window.

    Resolution order:
      1. Zero-padded cell key `"HH:MM"` — preferred (cell-keyed)
      2. Unpadded cell key `"H:MM"` — defensive (in case operator
         JSON omits zero-pad)
      3. Hour key `str(cell.hour)` — legacy hour-keyed back-compat;
         every atomic cell within the hour returns the same value

    Returns `{}` for any cell whose key is missing — caller
    interprets as off-air. (Phase 11 preflight will error on
    omitted cells; this helper stays tolerant for back-compat
    during migration.)
    """
    day_name = _DAYS_OF_WEEK[cell_dt.weekday()]
    day_block = station_conf.get(day_name) or {}
    cell_key_padded = f"{cell_dt.hour:02d}:{cell_dt.minute:02d}"
    cell_key_unpadded = f"{cell_dt.hour}:{cell_dt.minute:02d}"
    hour_key = str(cell_dt.hour)

    cell = day_block.get(cell_key_padded)
    if cell is not None:
        return cell or {}
    cell = day_block.get(cell_key_unpadded)
    if cell is not None:
        return cell or {}
    return day_block.get(hour_key) or {}


def _find_cold_span_head(
    station_conf: dict,
    cell_dt: datetime.datetime,
    increment_seconds: int,
    tag_duration_map: dict[str, int],
) -> Optional[tuple[dict, datetime.datetime, int]]:
    """Best-effort recovery for a cold `event=continued` cell.

    Walk backward up to 48 cells to find the nearest span head
    (`tags` cell). Return (head_cell, head_start_dt, head_n_cells)
    only when the resolved head span still covers `cell_dt`.
    """
    try:
        probe_dt = cell_dt
        for _ in range(48):
            probe_dt = probe_dt - datetime.timedelta(
                seconds=increment_seconds,
            )
            probe_cell = _hour_cell_at(station_conf, probe_dt)
            if probe_cell.get("tags"):
                head_tag = probe_cell.get("tags")
                head_n_cells = _resolve_span_cells(
                    head_tag,
                    tag_duration_map,
                    increment_seconds,
                    hour_cell=probe_cell,
                )
                if not head_n_cells:
                    return None
                head_end_ts = (
                    probe_dt.timestamp() + (head_n_cells * increment_seconds)
                )
                if head_end_ts > cell_dt.timestamp():
                    return probe_cell, probe_dt, head_n_cells
                return None
            if probe_cell.get("event") == "continued":
                continue
            return None
        return None
    except Exception:
        return None


def _check_span_authorized(
    station_conf: dict,
    first_cell_dt: datetime.datetime,
    n_cells: int,
    increment_seconds: int,
    tag: str,
) -> Optional[datetime.datetime]:
    """§16.7 / §17 multi-cell span authorization check.

    Walks cells 2..N (the continuation cells) and verifies each is
    an acceptable extension target. Acceptable forms:

      §17 cell-keyed (preferred):
        - `{"event": "continued"}` — explicit continuation marker

      §16 hour-keyed (legacy back-compat during migration):
        - same `tags` value as the head cell (implicit same-tag adjacency)
        - `{"event": "signoff"}` or empty — acceptable extension into dark
          (head's content claims the dark cell as part of its span)

    Returns None if the span is fully authorized. Returns the first
    conflicting cell's datetime when a DIFFERENT-tag content cell or
    foreign event is encountered (caller emits MULTICELL_SPAN_CONFLICT).
    """
    for i in range(1, n_cells):
        # DST-aware label so the cell lookup matches the loop cursor's
        # naming of the same cells on a DST night.
        cell_dt = advance_local_naive(first_cell_dt, increment_seconds * i)
        cell = _hour_cell_at(station_conf, cell_dt)
        if not cell:
            # Empty cell — acceptable for hour-keyed back-compat.
            # In cell-keyed §17 the preflight continuation-chain
            # check would have already errored on this case before
            # we got here.
            continue
        cell_event = cell.get("event")
        if cell_event == "continued":
            # §17 explicit continuation marker — perfect.
            continue
        if cell_event == "signoff":
            # Hour-keyed legacy: signoff was acceptable extension.
            # Cell-keyed §17 forbids signoff inside a continuation
            # chain, but preflight catches that — gen-time stays
            # tolerant for back-compat.
            continue
        cell_tag = cell.get("tags")
        if cell_tag == tag:
            # Same tag adjacency — §16 implicit expansion. Cell-keyed
            # configs use explicit `continued` markers instead, but
            # hour-keyed legacy still relies on this.
            continue
        # Different content (tag, offair, or foreign event) — conflict.
        return cell_dt
    return None


def _break_reel_plan(catalog, start_dt, span_s, reason, realpath="",
                     routine=False) -> str:
    """A plan of the station's break reel (commercials and bumps) for
    span_s seconds from start_dt, its BRB card covering what the reel
    can't tile; the plain card when there is no reel.

    `routine`: a Station Break the schedule asked for (a short gap), not
    a programme that couldn't be planned — logged at debug, not once per
    break in every rebuild (2026-12-02: 60+ lines naming no file)."""
    import logging
    what = realpath or f"{getattr(catalog, 'station_name', '') or 'the station'} at {start_dt:%Y-%m-%d %H:%M}"
    logging.getLogger("krevon.scheduler_v2").log(
        logging.DEBUG if routine else logging.INFO,
        "plan fallback filler (%s) for %s — %.0fs window filled "
        "with the station's break reel instead of dead air",
        reason, what, span_s,
    )
    if span_s <= 0:
        return json.dumps([])
    fb = None
    try:
        if catalog is not None:
            fb = (catalog.config.get("be_right_back_media")
                  or catalog.config.get("standby_image"))
    except Exception:  # noqa: BLE001
        fb = None
    brb = {
        "path": fb or "runtime/brb.png",
        "skip": 0,
        "duration": float(span_s),
        "is_stream": False,
        "content_type": "bump",
        "media_type": "image",
    }
    # A proper break reel (commercials + bumps) beats a static
    # card for a long gap — broadcast pads with promos before the
    # 8 PM movie, it doesn't park a slate. BRB covers whatever
    # sliver the reel can't tile, and the whole thing degrades to
    # the plain card when the reel machinery is unavailable.
    # Entries carry explicit non-feature content types so the
    # airtime-credit agent never mistakes filler for an airing.
    try:
        reel = catalog.make_reel_fill(start_dt, span_s,
                                      use_bumpers=True)
        entries = []
        acc = 0.0
        # make_reel_fill returns ReelBlock objects; the playable
        # clips live in each block's make_plan() (BlockPlanEntry
        # rows, already typed bump/commercial — review
        # 2026-09-27 P2: reading .path off the ReelBlock itself
        # skipped everything and always fell to the bare card).
        for blk in (reel or []):
            try:
                plan_entries = blk.make_plan()
            except Exception:  # noqa: BLE001
                continue
            for pe in (plan_entries or []):
                e = pe.toJSON() if hasattr(pe, "toJSON") else dict(pe)
                d = float(e.get("duration") or 0)
                if d <= 0 or not e.get("path") \
                        or acc + d > span_s + 1:
                    continue
                if e.get("content_type") in (None, "feature"):
                    # never let filler look like an airing
                    e["content_type"] = "commercial"
                entries.append(e)
                acc += d
        if entries:
            if span_s - acc > 0.5:
                tail = dict(brb)
                tail["duration"] = float(span_s - acc)
                entries.append(tail)
            return json.dumps(entries)
    except Exception:  # noqa: BLE001
        pass
    return json.dumps([brb])


def _build_plan_json(
    *,
    realpath: str,
    start_dt: datetime.datetime,
    end_dt: datetime.datetime,
    title: str,
    catalog,
    break_strategy: str = "standard",
    trim_to: "Optional[float]" = None,
) -> str:
    """V2 helper: build a real plan_json by delegating to V1's
    LiquidBlock.make_plan + ReelCutter pipeline.

    V2's algorithm decides WHICH content + WHAT slot span; the
    actual playback plan (chapter break placements, commercial
    pad reels) is identical machinery to V1. Reuse V1 code rather
    than reimplementing — guarantees byte-for-byte playback parity
    on the content+plan side.

    Returns a JSON string ready to insert into liquid_blocks.plan_json.
    NEVER returns an empty plan for a non-zero span (2026-09-27:
    empty plans were persisting as scheduled DEAD AIR — 147 future
    blocks fleet-wide, e.g. 44-min House episodes picked into 30-min
    windows capped by a neighboring fill's chunk grid. The oldest
    rule: unauthored off-air must never happen). When the
    entry can't be resolved or make_plan refuses the window, the
    block gets a filler plan (station BRB asset / standby image)
    instead of silence.
    """
    from krevon.liquid_blocks import LiquidBlock

    span_s = max(0.0, real_seconds(start_dt, end_dt))

    def _filler_plan(reason: str) -> str:
        return _break_reel_plan(catalog, start_dt, span_s, reason, realpath)

    entry = catalog.entry_by_fpath(realpath)
    if entry is None:
        return _filler_plan("catalog missing entry")
    # Overrun ladder step 2: the episode ends at its safe credits cut
    # (krevon/credits_cut.py) — the plan is built for the shorter
    # length and the feature's last segment stops at the cut.
    block_entry = entry
    if trim_to:
        import copy as _copy
        block_entry = _copy.copy(entry)
        block_entry.duration = float(trim_to)
    block = LiquidBlock(
        content=block_entry,
        start_time=start_dt,
        end_time=end_dt,
        title=title,
        break_strategy=break_strategy,
        # Truthy-but-empty break_info: LiquidBlock.__init__ only
        # sets start_bump/end_bump/bump_override/commercial_override
        # attrs inside `if break_info:`. {} is falsy so we use a
        # dict with explicit None values — passes the conditional,
        # `.get(...)` returns None, attrs are properly initialized.
        # Without this: make_plan AttributeErrors on
        # `self.start_bump`. Caught on prod sibling 2026-05-06.
        break_info={"start_bump": None, "end_bump": None,
                    "bump_dir": None, "commercial_dir": None},
    )
    try:
        block.make_plan(catalog)
    except Exception as exc:
        # make_plan refuses (e.g. window shorter than the content) —
        # fill the span with the station's filler asset. INFO, not
        # WARNING: the condition is fully handled, nothing dead-airs.
        return _filler_plan(f"make_plan: {exc}")
    plan = block.plan or []
    if not plan and span_s > 0:
        return _filler_plan("make_plan returned an empty plan")
    entries = [p.toJSON() for p in plan]
    if trim_to:
        from krevon.credits_cut import trimmed_plan
        entries = trimmed_plan(entries, entry.path, float(trim_to))
        short = span_s - sum(float(e.get("duration") or 0) for e in entries)
        if short > 0.5:
            # chapter rows that end short of the file: close the gap
            # with the station card rather than let the block run dry
            fb = None
            try:
                fb = (catalog.config.get("be_right_back_media")
                      or catalog.config.get("standby_image"))
            except Exception:  # noqa: BLE001
                fb = None
            entries.append({"path": fb or "runtime/brb.png", "skip": 0,
                            "duration": float(short), "is_stream": False,
                            "content_type": "bump", "media_type": "image"})
    from krevon.credits_cut import with_credits_at
    return json.dumps(with_credits_at(
        entries, squeeze_station=_squeeze_station(catalog)))


def _bleed_snapshot(**state) -> dict:
    """Copies of the generation pass's mutable state at the slot an
    overrun bleed starts (dicts/sets copied; values are immutable)."""
    out = {}
    for k, v in state.items():
        if isinstance(v, dict):
            out[k] = dict(v)
        elif isinstance(v, set):
            out[k] = set(v)
        else:
            out[k] = v
    return out


def _bleed_restore(snapshot: dict, **live) -> None:
    """Put the pass's dicts/sets back IN PLACE (callers hold references
    to the same objects)."""
    for k, obj in live.items():
        saved = snapshot[k]
        obj.clear()
        obj.update(saved)


def _bleed_advance(cur, station_name: str, trial: dict,
                   upto: datetime.datetime, pad_path: str) -> str:
    """Feed the carried minutes into the blocks written since the last
    call (start_time in [trial['cursor'], upto)). 'done' when a block
    gave them all back, 'fail' when it can't be done before the
    deadline (or a block can't take a carry), else 'pending'."""
    from krevon.scheduler_v2.bleed import absorb
    rows = cur.execute(
        "SELECT id, start_time, end_time, plan_json, liquid_type "
        "FROM liquid_blocks WHERE station = ? AND start_time >= ? "
        "AND start_time < ? ORDER BY start_time",
        (station_name, trial["cursor"], upto)).fetchall()
    for rid, st, en, pj, lt in rows:
        st_dt = st if isinstance(st, datetime.datetime) \
            else datetime.datetime.fromisoformat(str(st))
        en_dt = en if isinstance(en, datetime.datetime) \
            else datetime.datetime.fromisoformat(str(en))
        if st_dt != trial["cursor"] or st_dt >= trial["deadline"]:
            return "fail"
        if (lt or "") == "LiquidOffAirBlock":
            return "fail"
        # A catch-up that pushed another rule out only moved the
        # displacement down the line (a block taking its OWN fill's
        # next chunk is fine — those aren't logged as displacements).
        if cur.execute(
                "SELECT 1 FROM schedule_decisions WHERE station = ? AND "
                "decision_kind = 'override_displaced_by_earlier_extension' "
                "AND slot_start >= ? AND slot_start < ? LIMIT 1",
                (station_name, trial["end_dt"], en_dt)).fetchone():
            return "fail"
        try:
            plan = json.loads(pj) if pj else []
        except ValueError:
            return "fail"
        new, nxt = absorb(plan, trial["carry"],
                          float(real_seconds(st_dt, en_dt)), pad_path)
        if new is None:
            return "fail"
        from krevon.credits_cut import with_credits_at
        try:
            from krevon.station_manager import StationManager as _SMb
            _sq = bool((_SMb().station_by_name(station_name) or {}).get(
                "squeeze_credits"))
        except Exception:  # noqa: BLE001
            _sq = False
        cur.execute("UPDATE liquid_blocks SET plan_json = ? WHERE id = ?",
                    (json.dumps(with_credits_at(new, squeeze_station=_sq)),
                     rid))
        trial["cursor"] = en_dt
        trial["blocks"] = trial.get("blocks", 0) + 1
        if nxt is None:
            cur.execute(
                "INSERT INTO schedule_decisions (station, slot_start, "
                "decision_kind, rationale, details_json) "
                "VALUES (?, ?, ?, ?, ?)",
                (station_name, trial["slot_dt"], "overrun_bleed_absorbed",
                 f"{trial['title']} ran "
                 f"{trial['over'] / 60:.1f} min past its slot; the next "
                 f"{trial['blocks']} block(s) started late and gave the "
                 f"time back out of their commercials — on the grid again "
                 f"at {en_dt.strftime('%H:%M')}.",
                 json.dumps({"over_seconds": round(trial["over"], 1),
                             "blocks": trial["blocks"],
                             "back_on_grid": en_dt.isoformat()})))
            return "done"
        trial["carry"] = nxt
        if en_dt >= trial["deadline"]:
            return "fail"
    return "pending"


def _build_stacked_plan_json(
    *,
    content_blocks,
    start_dt: datetime.datetime,
    end_dt: datetime.datetime,
    title: str,
    catalog,
    break_strategy: str = "standard",
) -> str:
    """Stack-aware variant of ``_build_plan_json``.

    When the V2 sizing layer decides to stack N short features into a
    single slot, the resulting block_kind='stack' row carries a
    multi-entry ``content_json`` (one library_entries.id per feature)
    but historically only the first feature got a plan_json entry —
    the second+ episodes silently dropped at airtime, leaving the
    player with the first feature followed by a wall of commercial
    fill. That was always intended as a "follow-up", never shipped,
    until now (2026-05-14).

    Implementation
    --------------
    For each feature in order, build a per-feature sub-LiquidBlock
    that owns its share of the slot's content + buffer time, call its
    ``make_plan(catalog)``, and concatenate the resulting plan entries
    into a single combined plan_json. Buffer time is split evenly per
    feature so each gets its own trailing commercial pod — natural
    "show → pod → show → pod" rhythm rather than dumping everything
    after one show ends.

    Falls back to '[]' on any irrecoverable lookup error; partial
    success (k of N features resolved) just emits the resolved
    features' plans.
    """
    from krevon.liquid_blocks import LiquidBlock

    if not content_blocks:
        return json.dumps([])
    # Compatibility fast-path: single feature → same shape as the
    # legacy single-realpath builder. Avoids dividing buffer by 1 in
    # the loop below (no behavioral difference, just clearer trace).
    if len(content_blocks) == 1:
        return _build_plan_json(
            realpath=content_blocks[0].realpath,
            start_dt=start_dt,
            end_dt=end_dt,
            title=title,
            catalog=catalog,
            break_strategy=break_strategy,
        )

    total_secs = real_seconds(start_dt, end_dt)
    total_content = sum(int(cb.duration_seconds or 0) for cb in content_blocks)
    n = len(content_blocks)
    total_buffer = max(0.0, total_secs - total_content)
    buffer_per_feature = total_buffer / n

    combined_plan: list = []
    cursor = start_dt
    # When a sub-feature can't be resolved (None duration, no catalog
    # entry, or make_plan exception), we fill its share of the slot
    # with a BRB / standby_image bump so the combined plan duration
    # still matches end_dt. Without this fill, the slot under-fills
    # by (cb_duration + buffer_per_feature) per dropped feature →
    # dead air at the end of the block.
    fallback_path = None
    try:
        if catalog is not None:
            fallback_path = (
                catalog.config.get("be_right_back_media")
                or catalog.config.get("standby_image")
            )
    except Exception:
        fallback_path = None

    def _gap_fill_entry(seconds: float) -> dict:
        """Emit one plan entry covering a slot gap when a stack member
        couldn't be planned. Uses the station's BRB asset if present,
        otherwise a synthetic bump entry that the player will render
        as a black-screen filler."""
        return {
            "path": fallback_path or "runtime/brb.png",
            "skip": 0,
            "duration": float(seconds),
            "is_stream": False,
            "content_type": "bump",
            "media_type": "image",
        }

    for _i, cb in enumerate(content_blocks):
        _is_last = _i == len(content_blocks) - 1
        cb_duration = float(cb.duration_seconds or 0)
        sub_end = cursor + datetime.timedelta(
            seconds=max(0.0, cb_duration + buffer_per_feature),
        )
        share_secs = (sub_end - cursor).total_seconds()
        if cb_duration <= 0:
            # No real way to plan a zero-duration feature; emit a
            # gap-fill for this feature's slot share so subsequent
            # features still align.
            if share_secs > 0:
                combined_plan.append(_gap_fill_entry(share_secs))
            cursor = sub_end
            continue
        entry = catalog.entry_by_fpath(cb.realpath) if catalog is not None else None
        if entry is None:
            # Catalog lookup failed (file gone? rename mid-flight?).
            # Don't abort the whole stack — fill this feature's share
            # with BRB and continue.
            if share_secs > 0:
                combined_plan.append(_gap_fill_entry(share_secs))
            cursor = sub_end
            continue
        sub_block = LiquidBlock(
            content=entry,
            start_time=cursor,
            end_time=sub_end,
            title=(getattr(cb, "title", None) or title),
            break_strategy=break_strategy,
            # The "Coming Up Next" card belongs to the SLOT: the last
            # episode carries it, keyed by the slot's start (the only
            # start a card is ever rendered for).
            break_info={"start_bump": None, "end_bump": None,
                        "bump_dir": None, "commercial_dir": None,
                        "no_coming_up": not _is_last,
                        "coming_up_key": start_dt},
        )
        try:
            sub_block.make_plan(catalog)
        except Exception as exc:
            # Handled — the share gap-fills below, nothing dead-airs.
            import logging
            logging.getLogger("krevon.scheduler_v2").info(
                "stacked make_plan fell back to gap fill for %s: %s",
                cb.realpath, exc,
            )
            if share_secs > 0:
                combined_plan.append(_gap_fill_entry(share_secs))
            cursor = sub_end
            continue
        for p in (sub_block.plan or []):
            combined_plan.append(p.toJSON())
        cursor = sub_end

    from krevon.credits_cut import with_credits_at
    return json.dumps(with_credits_at(
        combined_plan, squeeze_station=_squeeze_station(catalog)))


# Day-of-week names matching V1's day_block keys
_DAYS_OF_WEEK = (
    "monday", "tuesday", "wednesday", "thursday",
    "friday", "saturday", "sunday",
)


REGEN_COMMIT_SECONDS = 5.0
#: Pause after each of those commits so other writers get the lock.
REGEN_YIELD_SECONDS = 0.1


def generate_range_v2(
    *,
    station_conf: dict,
    start_dt: datetime.datetime,
    end_dt: datetime.datetime,
    replace_existing: bool = True,
    sequence_anchor: str = "schedule",
) -> dict:
    """V2 generator entry point. Replaces V1's
    LiquidSchedule.generate_range for stations whose
    `scheduler_version == 'v2'`.

    Behavior contract (matches V1 where applicable):
      - start_dt snapped down to hour boundary (slot configs are
        hour-keyed in station_conf).
      - Existing blocks in [start_dt, end_dt) are deleted first if
        replace_existing=True.
      - Each generated slot becomes a row in liquid_blocks with
        block_kind, slot_count, decision_id, last_modified_at
        populated.
      - Each non-trivial decision becomes a row in
        schedule_decisions (audit log).

    Returns a summary dict for diagnostics:
        {"slots_generated": int, "decisions_written": int,
         "skipped_unimplemented": int}
    """
    from krevon.liquid_io import LiquidIO
    from krevon.db_util import connect_db
    from krevon.tag_metadata_io import TagMetadataIO
    import time as _time
    import logging as _logging
    import os as _os

    # Performance instrumentation (added 2026-05-09 as part of the
    # schedule-gen perf investigation). Cumulative timers per phase,
    # logged at end. Cost is microseconds of perf_counter() per slot —
    # negligible vs. the work being timed. Keep enabled by default
    # since the summary lands in the build log the operator already
    # reads via the Schedule progress panel; set
    # KREVON_PERF_LOG=0 to silence.
    _perf_enabled = _os.environ.get("KREVON_PERF_LOG", "1") != "0"
    _perf_log = _logging.getLogger("krevon.scheduler_v2.perf")
    _perf_total_t0 = _time.perf_counter()
    _perf = {
        "setup": 0.0,
        "catalog_build": 0.0,
        "slot_loop": 0.0,
        "override_total": 0.0,
        "override_match_only": 0.0,
        "override_applied": 0,        # count of override slots
        # Sub-buckets within override-applied path (only filled
        # when at least one slot matched).
        "ov_history": 0.0,            # _load_recent_override_picks_lru
        "ov_pick": 0.0,               # pick_for_slot (pool + library lookups)
        "ov_title": 0.0,              # resolve_title
        "ov_plan": 0.0,               # _build_plan_json (chapter + reel fill)
        "ov_libid": 0.0,              # library_entries id fetch
        "ov_insert": 0.0,             # final INSERT block + decision
        "read_episodes": 0.0,
        "sizing": 0.0,
        "persist_sizing": 0.0,
        "commit": 0.0,
        "total": 0.0,
        "slots": 0,
    }

    sc = StationConfig.from_dict(station_conf)
    increment_seconds = sc.schedule_increment_seconds

    # Phase 6a §11 — capture server_conf once for the fallback dispatch
    # below. StationManager is a singleton; instantiating here is cheap
    # (returns the cached instance) and the server_conf dict is the same
    # one used everywhere else for global config reads.
    try:
        from krevon.station_manager import StationManager as _SM
        _server_conf_for_fallback = _SM().server_conf or {}
    except Exception:
        _server_conf_for_fallback = {}
    # §16: the iteration unit is the atomic cell. cell_seconds is
    # always equal to schedule_increment_seconds; named for readability
    # alongside the per-content `span_seconds = N × cell_seconds`.
    cell_seconds = increment_seconds
    station_name = sc.name

    # Snap start down to hour boundary (V1 contract — see
    # liquid_schedule.py docstring on regen-mid-slot landmines).
    # Gap-fill (the extender) starts where the schedule ENDS, and a
    # block may end on the half hour (a 90-minute film; the hour rule's
    # natural ends): snapping that back to :00 laid a new block over the
    # tail's last half hour (review 2026-10-03). It starts on the next
    # cell boundary instead — never earlier than asked.
    if replace_existing:
        start_dt = start_dt.replace(minute=0, second=0, microsecond=0)
    else:
        _floor = start_dt.replace(minute=0, second=0, microsecond=0)
        _into = (start_dt - _floor).total_seconds()
        if _into % increment_seconds:
            _into = (int(_into // increment_seconds) + 1) * increment_seconds
        start_dt = _floor + datetime.timedelta(seconds=_into)

    # No commercials, back to back (2026-12-07): blocks there start off
    # the grid, so a window edge inside a day would wipe half a run or
    # lay a new one over an old block. Its rebuilds re-plan whole days —
    # from the day's midnight (the block on the air still stays: the
    # roll-forward below) to the next midnight.
    from krevon import commercials_mode as _cm_window
    if _cm_window.is_back_to_back(station_conf):
        from krevon.scheduler_v2.back_to_back import whole_days
        start_dt, end_dt = whole_days(start_dt, end_dt,
                                      replace_existing=replace_existing)

    # Sequence-cursor-contract Rule 1+2 enforcement (2026-05-08):
    # an in-progress block (start_time <= now < end_time) must be left
    # untouched across a wipe+regen, regardless of the snap above. The
    # snap-down crosses into the in-progress hour cell which would
    # otherwise be deleted by the wipe and then re-picked from the
    # cursor — yielding a different episode mid-airing. Roll start_dt
    # FORWARD past any in-progress block so the wipe never sees it.
    if replace_existing:
        from krevon.db_util import connect_db as _connect
        from krevon.liquid_io import LiquidIO as _LiquidIO
        real_now = datetime.datetime.now()
        try:
            with _connect(_LiquidIO().db_path) as _conn:
                _cur = _conn.cursor()
                _cur.execute(
                    "SELECT start_time, end_time FROM liquid_blocks "
                    "WHERE station = ? AND start_time <= ? AND end_time > ? "
                    "ORDER BY end_time DESC LIMIT 1",
                    (station_name,
                     real_now.strftime("%Y-%m-%d %H:%M:%S"),
                     real_now.strftime("%Y-%m-%d %H:%M:%S")),
                )
                row = _cur.fetchone()
                _cur.close()
            if row is not None:
                in_prog_end = datetime.datetime.fromisoformat(row[1])
                # Only roll start_dt forward — never backward, and
                # never past end_dt.
                if start_dt < in_prog_end and in_prog_end <= end_dt:
                    import logging as _lm
                    _lm.getLogger("krevon.scheduler_v2").info(
                        "regen window snapped past in-progress block: "
                        "start_dt %s -> %s (preserves currently-airing "
                        "content from wipe)",
                        start_dt, in_prog_end,
                    )
                    start_dt = in_prog_end
        except Exception as _exc:
            import logging as _lm
            _lm.getLogger("krevon.scheduler_v2").warning(
                "in-progress block lookup failed; proceeding with snap-only: %s",
                _exc,
            )

    # Nothing is written into time that has already gone by. With a
    # block on the air the roll-forward above covers it; with NOTHING on
    # the air (a new station, a lapsed schedule) "generate today" laid
    # blocks from midnight to now, the credit agent took them all as
    # aired a minute later, and every sequence moved past episodes
    # nobody saw — a new station's shows started at episode 3 (review
    # 2026-10-03; the same hole add_amount closed on 2026-10-01). Only
    # for a window that straddles now: generating a day wholly in the
    # past (tests, a deliberate back-fill) is left alone.
    _now = datetime.datetime.now()
    if start_dt < _now < end_dt:
        _cell_now = _now.replace(second=0, microsecond=0) - datetime.timedelta(
            seconds=(_now.minute * 60) % increment_seconds)
        if start_dt < _cell_now:
            import logging as _lm
            _lm.getLogger("krevon.scheduler_v2").info(
                "generation window for %s starts in the past with nothing "
                "on the air: %s -> %s", station_name, start_dt, _cell_now)
            start_dt = _cell_now

    # Build the catalog once per generation pass — used by the
    # plan-building helpers (which delegate to V1's
    # LiquidBlock.make_plan + ReelCutter for real playback plans).
    from krevon.catalog import ShowCatalog
    _catalog_t0 = _time.perf_counter()
    catalog = ShowCatalog(station_conf)
    _perf["catalog_build"] = _time.perf_counter() - _catalog_t0

    # Phase 10: Load tag metadata once. The picker uses this to
    # decide each block's effective slot envelope. One DB hit per
    # regen pass; in-memory lookups for every block.
    tag_duration_map: dict[str, int] = TagMetadataIO().get_duration_map()

    # Phase 10C / Lock C (§15.3): preflight gate. Refuse to generate
    # if any authored tag in the station's day_block lacks
    # tag_metadata. Per-block graceful degradation (Lock B) catches
    # missing-metadata cases AT runtime as off-air pads — but at the
    # station level this gate gives the operator a clear up-front
    # error listing every tag they need to set, rather than a
    # schedule full of off-air audit rows after the fact.
    #
    # Returns {ok: False, missing_tags: [...]} on failure; caller
    # surfaces to the API / portal so the operator gets a wizard-
    # friendly message. Soft preflight: doesn't enforce override
    # pool tags or Q4 fill tags yet (those are rarer and fall back
    # to runtime Lock B + audit log).
    missing_tags = _preflight_tag_metadata(
        station_conf, tag_duration_map,
    )
    if missing_tags:
        return {
            "ok": False,
            "preflight_failed": True,
            "missing_tags": sorted(missing_tags),
            "rationale": (
                f"V2 cannot generate {station_name!r} — these tags "
                f"have no normal_duration_minutes set: "
                f"{', '.join(sorted(missing_tags))}. Set them via "
                f"the show detail page or genres page, then try "
                f"again."
            ),
            "slots_generated": 0,
            "decisions_written": 0,
            "skipped_unimplemented": 0,
        }

    # §17.2.4 continuation-chain integrity. SELF-HEAL FIRST: normalize
    # the in-memory grid so an inconsistent chain (a span_cells count
    # out of sync with its `continued` markers — e.g. from an overlap-
    # ping edit, an import, or older data authored before this check
    # tightened) is reconciled deterministically and LOGGED, rather
    # than hard-refusing and wedging the station. The check below then
    # passes; it stays as a true backstop in case normalization can't
    # resolve something.
    try:
        import logging  # local: this fn otherwise binds `logging as _logging`
        from krevon.schedule_grid import normalize_station_grid
        _grid_fixes = normalize_station_grid(
            station_conf, increment_minutes=increment_seconds // 60,
            tag_duration_map=tag_duration_map)
        if _grid_fixes:
            # INFO, not warning: the self-heal repair IS the designed
            # graceful path (backfill span from duration / adopt bare
            # continuations). Routine + handled, not an actionable warning.
            _gen_log = logging.getLogger("krevon.scheduler_v2")
            _gen_log.info(
                "%s: auto-repaired %d schedule-grid continuation "
                "issue(s) before generation: %s",
                station_name, len(_grid_fixes), "; ".join(_grid_fixes[:12]),
            )
    except Exception as _e:  # noqa: BLE001
        logging.getLogger("krevon.scheduler_v2").warning(
            "%s: schedule-grid normalize skipped: %s", station_name, _e)

    chain_errors = _continuation_chain_status(
        station_conf, tag_duration_map,
        schedule_increment_minutes=increment_seconds // 60,
    )
    if chain_errors:
        rationale_lines = [
            f"V2 cannot generate {station_name!r} — continuation "
            f"chain integrity failed:"
        ]
        for err in chain_errors[:8]:
            rationale_lines.append(f"  • {err['message']}")
        if len(chain_errors) > 8:
            rationale_lines.append(
                f"  … and {len(chain_errors) - 8} more"
            )
        return {
            "ok": False,
            "preflight_failed": True,
            "chain_errors": chain_errors,
            "rationale": "\n".join(rationale_lines),
            "slots_generated": 0,
            "decisions_written": 0,
            "skipped_unimplemented": 0,
        }

    # Phase 10E: Construct ProgrammingIO ONCE up front, BEFORE the
    # generator's write transaction opens. This is the fix for the
    # "DB locked" hang Phase 7 prod-soak surfaced.
    #
    # ProgrammingIO.__init__ runs three CREATE-TABLE-IF-NOT-EXISTS
    # statements + a DELETE-with-subquery cleanup. Pre-fix, we
    # constructed it INSIDE _try_apply_override, which fired on
    # every block iteration. The DELETE tried to acquire the
    # writer slot while the generator already held it — SQLite
    # blocked indefinitely (busy_timeout defaults to 0).
    #
    # Constructing here BEFORE `with connect_db(db_path) as conn`
    # ensures cleanup runs to completion against an empty lock,
    # then `_try_apply_override` reuses the cached instance for
    # the cheap `find_overrides_starting_at` SELECT.
    # A store that can't be opened (database locked, a failed schema
    # step) used to mean "no rules": the pass went on and laid the whole
    # window from the fallback pool as if nothing were authored — and on
    # a regen it had already wiped what was there (review 2026-10-03).
    # Try again briefly, then refuse: nothing has been deleted yet, so
    # the existing schedule stands and the caller reports the failure.
    from krevon.programming_io import ProgrammingIO as _ProgIO
    prog_io: Optional[object] = None
    for _attempt in range(3):
        try:
            prog_io = _ProgIO()
            break
        except Exception as _exc:  # noqa: BLE001
            if _attempt == 2:
                raise RuntimeError(
                    f"schedule generation for {station_name!r} stopped: "
                    f"the programming rules could not be read ({_exc})"
                ) from _exc
            _time.sleep(2.0)

    # Pre-load station overrides ONCE for the whole generation pass.
    # Per-slot matching becomes a Python list scan instead of a fresh
    # connection + SELECT (~30ms each on Synology spinning disk). For
    # a 1-month gen this collapses ~1500 queries into 1 — measured 60%
    # win on Crime TV. Empty-list shortcut means stations with zero
    # overrides skip the per-slot work entirely.
    # The three reads below get the same treatment as opening the
    # store: a failed read is not "this station has no rules".
    def _read_rules(what, fn):
        for _attempt in range(3):
            try:
                return fn()
            except Exception as _exc:  # noqa: BLE001
                if _attempt == 2:
                    raise RuntimeError(
                        f"schedule generation for {station_name!r} "
                        f"stopped: its {what} could not be read ({_exc})"
                    ) from _exc
                _time.sleep(2.0)

    station_overrides_cache: list = _read_rules(
        "one-time changes and rule claims",
        lambda: prog_io.list_enabled_overrides(station_name)) or []
    station_preemptions_cache: list = _read_rules(
        "preemptions",
        lambda: prog_io.list_preemptions(station_name)) or []
    # Rules by uuid, once per pass — the dark gate consults the
    # winning claim's airs_when_offair flag per cell (2026-09-26,
    # specificity + explicit consent doctrine).
    station_rules_cache: dict = {
        r["uuid"]: r for r in (_read_rules(
            "lineup rules", lambda: prog_io.list_rules(station_name)) or [])}

    db_path = LiquidIO().db_path

    # Schedule-as-truth (2026-05-08) + never skip an episode
    # (2026-10-01): capture the sequence-keyed episodes already
    # scheduled in the window BEFORE the wipe. Each sequence's run in
    # the window starts where the old schedule's run started (its
    # earliest episode here) and then simply follows the cursor, so an
    # unchanged regen lays the identical run — and a slot an override,
    # an overrun or a rule change took pushes its episode to the
    # sequence's next slot, with every later one shifting by one.
    # (This used to force the cursor to the old episode at EVERY slot:
    # the slot after a displaced one was pinned to E+1 and E was never
    # scheduled — wide review 2026-10-01, S8.) `sequence_anchor=
    # "continue"` skips the anchor: the pass continues from the blocks
    # before it (the ripple pass behind a window that shifted a run).
    sequence_assignment_snapshot = (
        _snapshot_existing_sequence_assignments(
            station_name=station_name,
            window_start=start_dt,
            window_end=end_dt,
        ) if sequence_anchor == "schedule" else {})
    # Cache for (seq_name, tag_path) → {fpath: idx} so the
    # slot-loop's snapshot lookups don't re-query SequenceIO each
    # time. Filled lazily on first hit per sequence.
    _seq_idx_cache: dict = {}

    # Seed in_memory_cursors from existing committed blocks BEFORE
    # window_start. Mirror of V1's _seed_cursors_from_existing_blocks
    # (liquid_schedule.py). Without this, an extend (replace_existing
    # =False) seeds every sequence's in-memory cursor from the DB's
    # `current_index` and produces eps duplicating the existing
    # schedule. A wipe+regen during a block's airing seeds from a
    # current_index that's been over-advanced (predicate bug or
    # otherwise) and shifts the in-progress block's content.
    #
    # Walking past blocks committed BEFORE window_start gives an
    # always-correct seed: "what ep would the cursor be at if we
    # were continuing from the existing schedule's last pick before
    # this window started." Idempotent (uses max()), tolerant of
    # missing data (skips blocks whose content can't be resolved
    # back to a sequence position).
    in_memory_cursors_seed = _seed_cursors_from_existing_blocks_v2(
        station_name=station_name,
        window_start=start_dt,
    )

    # In-flight LRU map of paths picked by overrides during this
    # generation pass: dict[path, datetime] = most-recent slot_dt.
    # Threaded into _try_apply_override → picker so consecutive
    # override slots in the same run see each other's picks and
    # rotate through the pool round-robin. Without this every
    # fresh-install (or any pool with all-zero play_count) sees
    # identical state and the deterministic sort returns the same
    # path repeatedly. Surfaced 2026-05-08: 11 weeks × 2 Saturday
    # Afternoon Movies blocks all picked David Lynch's Art Life.
    override_picks_in_flight: dict = {}

    # In-memory episode cursors for programming-rule sequential
    # overrides, keyed by sequence identity. Same contract as the
    # named-sequence slots' in_memory_cursors: generation walks
    # forward within this pass; the DB cursor only advances at air
    # time (credit agent). Without this, one rule airing N slots in a
    # single pass would lay the SAME next-up episode into all N.
    rule_sequence_cursors: dict = {}

    _perf["setup"] = _time.perf_counter() - _perf_total_t0
    _slot_loop_t0 = _time.perf_counter()

    with connect_db(db_path) as conn:
        cur = conn.cursor()

        # Replace existing blocks in window if requested
        if replace_existing:
            cur.execute(
                "DELETE FROM liquid_blocks "
                "WHERE station = ? "
                "AND start_time >= ? AND start_time < ?",
                (station_name, start_dt, end_dt),
            )
            cur.execute(
                "DELETE FROM schedule_decisions "
                "WHERE station = ? "
                "AND slot_start >= ? AND slot_start < ?",
                (station_name, start_dt, end_dt),
            )

        # In-memory cursor map: (sequence_name, tag) → cursor index.
        # When we commit a slot that consumes from a sequence, we
        # advance the cursor by len(content_blocks). The DB cursor
        # (named_sequence.current_index) is NOT mutated here —
        # advancement happens via the existing airtime-credit
        # mechanism after blocks air.
        #
        # Cancelled slots have their cursor NOT advanced — same V1
        # contract. Phase 3 forward-cancel uses cancelled_slot_times
        # to skip cancelled slot processing.
        in_memory_cursors: dict[tuple, int] = dict(in_memory_cursors_seed)
        in_memory_cursors.update(_sequence_run_anchors(
            station_name=station_name,
            snapshot=sequence_assignment_snapshot,
            cache=_seq_idx_cache,
        ))
        cancelled_slot_times: set = set()

        # Phase 4 backward-absorb support: track the immediately-
        # previous slot's persistence info so we can DELETE its
        # liquid_blocks row and ROLL BACK its cursor advance if
        # backward absorb wins on the current slot.
        #
        # Shape:
        #   {"slot_dt": datetime, "block_kind": str,
        #    "cursor_key": tuple|None, "cursor_before": int|None}
        # cursor_before is the cursor value PRIOR to this slot's
        # advancement (None if the slot didn't advance any cursor —
        # e.g. signoff).
        last_persisted_slot: Optional[dict] = None

        slots_generated = 0
        decisions_written = 0
        skipped = 0

        # Phase 10 (Lock A §15.1): iterate by HOUR (block), not by
        # `schedule_increment`. The hour cell is the operator's
        # unit of authoring; the picker decides the slot envelope
        # within each block from the tag's normal_duration_minutes.
        slot_dt = start_dt
        _dst_prev: Optional[datetime.datetime] = None
        _last_commit = _time.monotonic()
        # Overrun ladder step 3 ("run long and catch up", 2026-10-06):
        # a bleed is a TRIAL under a savepoint — the blocks after it
        # are generated normally and given the carried minutes; if the
        # grid isn't back by the deadline everything since the
        # overrunning slot rolls back and that slot is redone without
        # bleeding (it displaces, as before).
        from krevon.scheduler_v2.bleed import deadline_for as _bleed_deadline
        bleed_ctx: dict = {
            "enabled": bool(sc.overrun_bleed),
            "max_seconds": int(sc.overrun_bleed_max_minutes) * 60,
            "no_bleed": set(),
        }
        _bleed_trial: Optional[dict] = None
        _bleed_pad = (station_conf.get("be_right_back_media")
                      or station_conf.get("standby_image")
                      or "runtime/brb.png")
        from krevon import commercials_mode as _commercials_mode
        from krevon.scheduler_v2 import back_to_back as _back_to_back
        _b2b_station = _commercials_mode.is_back_to_back(station_conf)
        while True:
            if _bleed_trial is not None:
                _verdict = _bleed_advance(cur, station_name, _bleed_trial,
                                          slot_dt, _bleed_pad)
                if _verdict == "done":
                    cur.execute("RELEASE bleed_trial")
                    _bleed_trial = None
                elif _verdict == "fail" or slot_dt >= end_dt:
                    cur.execute("ROLLBACK TO bleed_trial")
                    cur.execute("RELEASE bleed_trial")
                    _snap = _bleed_trial["snapshot"]
                    _bleed_restore(
                        _snap,
                        in_memory_cursors=in_memory_cursors,
                        cancelled_slot_times=cancelled_slot_times,
                        override_picks_in_flight=override_picks_in_flight,
                        rule_sequence_cursors=rule_sequence_cursors)
                    last_persisted_slot = _snap["last_persisted_slot"]
                    slots_generated = _snap["slots_generated"]
                    decisions_written = _snap["decisions_written"]
                    skipped = _snap["skipped"]
                    _dst_prev = _snap["_dst_prev"]
                    bleed_ctx["no_bleed"].add(_bleed_trial["slot_dt"])
                    try:
                        cur.execute(
                            "INSERT INTO schedule_decisions (station, "
                            "slot_start, decision_kind, rationale, "
                            "details_json) VALUES (?, ?, ?, ?, ?)",
                            (station_name, _bleed_trial["slot_dt"],
                             "overrun_bleed_declined",
                             f"{_bleed_trial['title']} runs "
                             f"{_bleed_trial['over'] / 60:.1f} min past "
                             "its slot, but the shows after it couldn't "
                             "give that back out of their commercials "
                             f"by {_bleed_trial['deadline'].strftime('%H:%M')}"
                             " — it takes the next slot instead.",
                             json.dumps({"over_seconds":
                                         round(_bleed_trial["over"], 1)})))
                    except Exception:  # noqa: BLE001
                        pass
                    slot_dt = _bleed_trial["slot_dt"]
                    _bleed_trial = None
                    continue
            if slot_dt >= end_dt:
                break
            # Commit between slots every few seconds (wide review
            # 2026-10-01, V9). One transaction for the whole pass held
            # SQLite's writer lock for minutes (Sitcom TV 386 s, Random
            # TV 581 s): every agent's write failed 'database is locked'
            # meanwhile. The cost: readers see the not-yet-regenerated
            # rest of the window empty until the pass reaches it, and a
            # pass that dies part-way leaves it so — scheduler.
            # generate_range then fills it off-air.
            if (_bleed_trial is None
                    and _time.monotonic() - _last_commit
                    >= REGEN_COMMIT_SECONDS):
                # (never mid-trial: a commit would end the savepoint)
                conn.commit()
                # Let a waiting writer in before the next trial takes
                # the lock again (BEGIN IMMEDIATE): SQLite's busy
                # handler polls on a backoff and kept missing the
                # instant between commit and re-lock — the break
                # judge's answers timed out after 30 s during the
                # 2026-10-06 fleet rebuild.
                _time.sleep(REGEN_YIELD_SECONDS)
                _last_commit = _time.monotonic()
            # Fall-back (DST ends): the DST-aware cursor walks real time,
            # so the repeated 01:xx hour comes round again with the SAME
            # naive labels. Writing it collided on UNIQUE(station,
            # start_time): the second block overwrote the first, its
            # episode vanished and the cursor had already moved past it
            # — a skip + a double on every sequence airing then (wide
            # review 2026-10-01). The naive timeline holds that hour
            # once: resume where this pass's blocks already end, and the
            # repeated real hour replays it (the replay accepted
            # 2026-05-11).
            if _dst_prev is not None and slot_dt <= _dst_prev:
                slot_dt = _dst_fallback_resume(
                    cur, station_name, start_dt, slot_dt, _dst_prev,
                    cell_seconds, end_dt)
                if slot_dt >= end_dt:
                    continue    # the loop head settles any bleed trial
            _dst_prev_before = _dst_prev
            _dst_prev = slot_dt
            # Skip blocks already consumed by an earlier overrun
            # (forward-cancelled or multi-slot consumed).
            if slot_dt in cancelled_slot_times:
                slot_dt = advance_local_naive(slot_dt, cell_seconds)
                continue

            # ---- Override pass (Phase 7 — match V1 behavior) ----
            # Operator overrides take precedence over the day_block
            # catalog rules. V1 checks ProgrammingIO at each slot
            # boundary; V2 mirrors that. If an override starts at
            # this slot (within the increment tolerance), use the
            # override's tag_pool + duration and skip the normal
            # sizing path. Slots covered by the override are added
            # to cancelled_slot_times so the main loop continues
            # past them.
            _t0 = _time.perf_counter()
            # Off-air vs claims (2026-09-26, specificity + explicit
            # consent): authored dark hours beat RULES unless the rule
            # carries airs_when_offair (the save-time "wake the
            # station just for this" answer). MANUAL overrides always
            # air — a hand placement is the operator saying "power the
            # transmitter for this", then the hours resume.
            _dark = _hour_cell_at(station_conf, slot_dt).get("event") \
                in ("offair", "signoff")
            # Cheap pre-filter: in-memory match against the cached
            # override list. If no match, skip the function call
            # entirely (saves a function-call frame + pick_for_slot
            # imports etc per slot). When there IS a match, we still
            # call _try_apply_override which redoes the match (small
            # waste but keeps the function self-contained for callers
            # that don't pass the cache).
            _has_match = False
            if station_overrides_cache:
                _t_match = _time.perf_counter()
                _matches = _match_override_in_memory(
                    station_overrides_cache, slot_dt,
                    increment_seconds // 60,
                )
                _perf["override_match_only"] += _time.perf_counter() - _t_match
                _has_match = bool(_matches)
            # No commercials, back to back (2026-12-07): a fill chunk
            # starts a run of episodes, Coming Up card between them, to
            # the stretch's hard end (scheduler_v2/back_to_back.py); a
            # pass that starts inside a stretch (after the block on the
            # air) picks the run up there. The pass resumes on the grid.
            if _b2b_station:
                _b2b_end = _back_to_back.step(
                    cur=cur, station_conf=station_conf,
                    station_name=station_name, slot_dt=slot_dt,
                    window_end=end_dt, slot_seconds=increment_seconds,
                    catalog=catalog,
                    matches=(_matches if _has_match else []),
                    dark=_dark, prog_io=prog_io,
                    station_rules_cache=station_rules_cache,
                    station_overrides_cache=station_overrides_cache,
                    station_preemptions_cache=station_preemptions_cache,
                    in_flight_picks=override_picks_in_flight,
                    rule_seq_cursors=rule_sequence_cursors,
                    pass_window_start=start_dt)
                if _b2b_end is not None:
                    _perf["override_applied"] += 1
                    _perf["override_total"] += _time.perf_counter() - _t0
                    slots_generated += 1
                    # Nothing after a run may undo a block of it (the
                    # conf path's backward absorb).
                    last_persisted_slot = None
                    slot_dt = _b2b_end
                    continue
            if not _has_match:
                override_handled = None
            else:
                _bleed_pre = None
                if bleed_ctx["enabled"] and _bleed_trial is None:
                    _begin_write(conn, cur)
                    cur.execute("SAVEPOINT bleed_trial")
                    _bleed_pre = _bleed_snapshot(
                        in_memory_cursors=in_memory_cursors,
                        cancelled_slot_times=cancelled_slot_times,
                        override_picks_in_flight=override_picks_in_flight,
                        rule_sequence_cursors=rule_sequence_cursors,
                        last_persisted_slot=(dict(last_persisted_slot)
                                             if last_persisted_slot
                                             else None),
                        slots_generated=slots_generated,
                        decisions_written=decisions_written,
                        skipped=skipped,
                        _dst_prev=_dst_prev_before)
                override_handled = _try_apply_override(
                    cur=cur,
                    station_conf=station_conf,
                    station_name=station_name,
                    slot_dt=slot_dt,
                    slot_seconds=increment_seconds,
                    catalog=catalog,
                    cancelled_slot_times=cancelled_slot_times,
                    prog_io=prog_io,
                    in_flight_picks=override_picks_in_flight,
                    station_overrides_cache=station_overrides_cache,
                    station_preemptions_cache=station_preemptions_cache,
                    perf=_perf,
                    rule_seq_cursors=rule_sequence_cursors,
                    dark_cell=_dark,
                    station_rules_cache=station_rules_cache,
                    pass_window_start=start_dt,
                    bleed_ctx=(bleed_ctx if _bleed_pre is not None
                               else None),
                )
                if _bleed_pre is not None:
                    _started = bleed_ctx.pop("started", None)
                    if _started is not None and override_handled is not None:
                        _bleed_trial = {
                            **_started,
                            "snapshot": _bleed_pre,
                            "cursor": _started["end_dt"],
                            "deadline": _bleed_deadline(
                                _started["end_dt"],
                                sc.overrun_bleed_deadline),
                            "over": _started["carry"]["seconds"],
                        }
                    else:
                        cur.execute("RELEASE bleed_trial")
                if override_handled is not None:
                    _perf["override_applied"] += 1
            _perf["override_total"] += _time.perf_counter() - _t0
            if override_handled is not None:
                slots_generated += 1
                last_persisted_slot = {
                    "slot_dt": slot_dt,
                    "block_kind": "content",
                    "cursor_key": None,
                    "cursor_before": None,
                }
                slot_dt = advance_local_naive(slot_dt, override_handled)
                continue

            # Phase 11 / §17: cell-keyed authoring, fallback to
            # hour-keyed during migration. _hour_cell_at handles the
            # resolution order ("HH:MM" → "H:MM" → "H").
            hour_cell = _hour_cell_at(station_conf, slot_dt)
            _cold_span_override = None
            # --- cold mid-span continued: span head was before
            # window start ---
            if hour_cell.get("event") == "continued":
                _cold = _find_cold_span_head(
                    station_conf,
                    slot_dt,
                    increment_seconds,
                    tag_duration_map,
                )
                if _cold is not None:
                    _head_cell, _head_start_dt, _head_n_cells = _cold
                    _elapsed = int(
                        (slot_dt - _head_start_dt).total_seconds()
                        / increment_seconds
                    )
                    _remaining = _head_n_cells - _elapsed
                    if (
                        _remaining >= 1
                        and _head_cell.get("tags")
                        and not _head_cell.get("sequence")
                    ):
                        hour_cell = _head_cell
                        _cold_span_override = _remaining

            # Phase 10: Block is always 60min. The picker's slot
            # envelope (used for density / overrun / pad budget)
            # comes from the cell's tag's normal_duration_minutes,
            # resolved per-branch below. Falls back to block_seconds
            # for cells without a tag (signoff, override).
            slot = Slot(
                start_time=slot_dt,
                duration_seconds=cell_seconds,
            )

            # Branch by hour-cell shape
            cell_event = hour_cell.get("event")
            if cell_event == "signoff":
                # Sign-off (cinematic) — persist offair block; the
                # plan-builder will lead with runtime/signoff.mp4 then
                # off_air_pattern.mp4.
                _persist_offair_block(
                    cur, station_name, slot_dt, cell_seconds,
                )
                slots_generated += 1
                last_persisted_slot = {
                    "slot_dt": slot_dt,
                    "block_kind": "offair",
                    "cursor_key": None,
                    "cursor_before": None,
                }

            elif cell_event == "offair":
                # §17: explicit dark cell, no cinematic. Distinct from
                # signoff at the player level (different plan_json),
                # but at the scheduler level both are persisted as
                # offair blocks. Player handles the runtime difference.
                #
                # Phase 6a §11 LOCKED 2026-05-10 (design clarification):
                # event=offair is OPERATOR-AUTHORED dark intent. Authored
                # off-air must be maintained — the fallback content tag
                # does NOT fire here. (Override extension CAN still
                # consume event=offair cells when extending past its
                # authored slot — that path lives in _try_apply_override
                # and is unaffected by this branch.)
                _persist_offair_block(
                    cur, station_name, slot_dt, cell_seconds,
                )
                slots_generated += 1
                last_persisted_slot = {
                    "slot_dt": slot_dt,
                    "block_kind": "offair",
                    "cursor_key": None,
                    "cursor_before": None,
                }

            elif cell_event == "continued":
                # §17: this cell is authored as a continuation of the
                # previous head's span. In the normal case the head
                # already added this slot to `cancelled_slot_times` so
                # we'd never get here — the outer loop skip at the top
                # of the iteration would have caught it. So if we DO
                # reach this branch, the head was never written (e.g.
                # an override displaced it, or the head's tag had no
                # eligible content) and this cell is an ORPHAN with
                # no covering block.
                #
                # Phase 6a §11: orphan continuation = system-caused
                # off-air. The operator authored a multi-cell block
                # here; the system failed to deliver. Try fallback
                # first; fall through to off-air.
                fired = _phase6a_persist_one_cell_fallback_or_offair(
                    cur=cur,
                    station_name=station_name,
                    station_conf=station_conf,
                    server_conf=_server_conf_for_fallback,
                    slot_dt=slot_dt,
                    slot_seconds=cell_seconds,
                    catalog=catalog,
                    in_flight_picks=override_picks_in_flight,
                    prog_io=prog_io,
                )
                slots_generated += 1
                last_persisted_slot = {
                    "slot_dt": slot_dt,
                    "block_kind": (
                        BlockKind.CONTENT.value if fired else "offair"
                    ),
                    "cursor_key": None,
                    "cursor_before": None,
                }

            elif hour_cell.get("sequence") and hour_cell.get("tags"):
                # Sequence block — sizing decision
                seq_name = hour_cell["sequence"]
                tag_path = hour_cell["tags"]
                # Phase 3.5: hour_cell["tags"] is a global_tags UUID
                # post-migration. The cursor seed (built from prior
                # liquid_blocks' sequence_key, line 2864ff) is keyed
                # by NAME because sequence_key stores NAME. To keep
                # the seed/lookup keys consistent — so wipe+regen
                # actually picks up the prior cursor and doesn't reset
                # to current_index — normalize cursor_key to NAME.
                # Same fix shape as the snapshot pin at line 1086,
                # and the SequenceIO coercion in sequence_io.py.
                cursor_tag_path = tag_path
                try:
                    from krevon.tag_resolver import is_uuid as _is_uuid_c, to_name as _to_name_c
                    if _is_uuid_c(cursor_tag_path):
                        resolved = _to_name_c(cursor_tag_path)
                        if resolved:
                            cursor_tag_path = resolved
                except Exception:
                    pass
                cursor_key = (seq_name, cursor_tag_path)
                in_memory_cursor = in_memory_cursors.get(cursor_key)

                # Phase 10 §16 Lock B + span_cells phase: resolve span.
                # Precedence: head cell span_cells > tag normal_duration >
                # missing → off-air pad with audit row.
                n_cells = _resolve_span_cells(
                    tag_path, tag_duration_map, increment_seconds,
                    hour_cell=hour_cell,
                )
                if n_cells is None:
                    # Phase 6a §11: system-caused off-air. Operator
                    # authored a sequence/tag here but tag_metadata
                    # has no normal_duration_minutes — system can't
                    # size the cell. Try fallback first.
                    _persist_missing_metadata_decision(
                        cur, station_name, slot_dt,
                        tag=tag_path,
                        cell_kind="sequence",
                    )
                    decisions_written += 1
                    fired = _phase6a_persist_one_cell_fallback_or_offair(
                        cur=cur,
                        station_name=station_name,
                        station_conf=station_conf,
                        server_conf=_server_conf_for_fallback,
                        slot_dt=slot_dt,
                        slot_seconds=cell_seconds,
                        catalog=catalog,
                        in_flight_picks=override_picks_in_flight,
                        prog_io=prog_io,
                    )
                    slots_generated += 1
                    last_persisted_slot = {
                        "slot_dt": slot_dt,
                        "block_kind": (
                            BlockKind.CONTENT.value if fired else "offair"
                        ),
                        "cursor_key": None,
                        "cursor_before": None,
                    }
                    slot_dt = advance_local_naive(slot_dt, cell_seconds)
                    continue

                # §16: tag claims N cells. The span_seconds is the
                # picker's envelope for density / overrun / pad.
                span_seconds = n_cells * cell_seconds
                # §16.7: peek at cells 2..N — must be same tag or
                # signoff/empty. Else conflict → off-air pad + audit.
                conflict_cell = _check_span_authorized(
                    station_conf, slot_dt, n_cells,
                    increment_seconds, tag_path,
                ) if n_cells > 1 else None
                if conflict_cell is not None:
                    # Phase 6a §11: system-caused off-air.
                    _persist_span_conflict_decision(
                        cur, station_name, slot_dt,
                        tag=tag_path,
                        required_cells=n_cells,
                        conflicting_cell_dt=conflict_cell,
                    )
                    decisions_written += 1
                    fired = _phase6a_persist_one_cell_fallback_or_offair(
                        cur=cur,
                        station_name=station_name,
                        station_conf=station_conf,
                        server_conf=_server_conf_for_fallback,
                        slot_dt=slot_dt,
                        slot_seconds=cell_seconds,
                        catalog=catalog,
                        in_flight_picks=override_picks_in_flight,
                        prog_io=prog_io,
                    )
                    slots_generated += 1
                    last_persisted_slot = {
                        "slot_dt": slot_dt,
                        "block_kind": (
                            BlockKind.CONTENT.value if fired else "offair"
                        ),
                        "cursor_key": None,
                        "cursor_before": None,
                    }
                    slot_dt = advance_local_naive(slot_dt, cell_seconds)
                    continue
                # For backward-compat with downstream code, alias
                # span_seconds as the picker's slot envelope.
                tag_slot_seconds = span_seconds

                _t0 = _time.perf_counter()
                eps = read_sequence_episodes(
                    station_name=station_name,
                    sequence_name=seq_name,
                    tag_path=tag_path,
                    in_memory_cursor=in_memory_cursor,
                    # Phase 11D: bumped 4→8 to match MAX_STACK_CAP
                    # in sizing.py. decide_sizing now tries stacks
                    # of 2..8 (largest-fit-with-sanity wins), so it
                    # needs that many candidates. Short-segment
                    # cartoons (3-5 min) used to stack at 2 with
                    # heavy commercial padding; now they pack
                    # 4-6 deep when sanity passes. Longer slots read
                    # more (stack_cap_for, 2026-12-02).
                    max_count=_stack_cap_for(span_seconds),
                )
                _perf["read_episodes"] += _time.perf_counter() - _t0

                if not eps:
                    # Phase 6a §11: sequence has no eligible episodes
                    # (cursor exhausted / all candidates filtered).
                    # System-caused off-air — try fallback first.
                    fired = _phase6a_persist_one_cell_fallback_or_offair(
                        cur=cur,
                        station_name=station_name,
                        station_conf=station_conf,
                        server_conf=_server_conf_for_fallback,
                        slot_dt=slot_dt,
                        slot_seconds=cell_seconds,
                        catalog=catalog,
                        in_flight_picks=override_picks_in_flight,
                        prog_io=prog_io,
                    )
                    slots_generated += 1
                    last_persisted_slot = {
                        "slot_dt": slot_dt,
                        "block_kind": (
                            BlockKind.CONTENT.value if fired else "offair"
                        ),
                        "cursor_key": None,
                        "cursor_before": None,
                    }
                    slot_dt = advance_local_naive(slot_dt, cell_seconds)
                    continue

                ep0 = eps[0]
                # §16 refinement: same-tag adjacency span extension.
                # If the picked ep's actual_duration exceeds the
                # tag's normal span BUT adjacent cells are authored
                # with the SAME tag (or signoff/empty acceptable
                # extension targets), extend the span to fit. This
                # is multi-slot consume driven by content size +
                # operator authoring intent.
                #
                # Real case: Twin Peaks pilot is 94 min. Tag
                # normal_duration=60. Operator authored hours 14, 15,
                # 16 all as Twin_Peaks. The pilot should span 14:00→
                # 16:00 (4 cells, 120 min envelope), NOT trigger
                # overrun resolution that cancels the pilot itself.
                # Cursor advances by 1 (one ep aired across 4 cells)
                # so ep2 starts at 16:00.
                #
                # Same-tag continuation cells aren't "cancelled" —
                # they're absorbed by the same sequence's previous
                # ep. The cursor only advances ONCE.
                required_cells = (
                    ep0.duration_seconds + cell_seconds - 1
                ) // cell_seconds
                if required_cells > n_cells:
                    # 2026-05-08: when a long-running ep
                    # absorbs into the next slot of the same
                    # sequence, take the WHOLE next slot — never
                    # leave a partial-slot gap. The displaced ep
                    # rotates to the next cycle; the long ep gets
                    # the full slot's commercial pad budget so the
                    # block fills cleanly with show + commercials/
                    # bumpers.
                    #
                    # Old behavior (rejected): consumed only enough
                    # cells to fit the ep's runtime. A 86-min ep
                    # consuming a 60-min cell only took the FIRST
                    # 30-min cell of the next 60-min slot, leaving
                    # a 30-min off-air gap before the next show. V1
                    # actually shifted the entire day forward; V2
                    # was supposed to fix that without leaving gaps.
                    # The bug was extending by minimum cells only.
                    #
                    # New behavior: walk adjacent cells; when a cell
                    # is the HEAD of a same-tag authored slot
                    # (explicit `tags`), absorb its FULL n_cells.
                    # When it's a continuation/signoff/empty cell,
                    # absorb cell-by-cell. Stop only on different
                    # tag (or end of authored day).
                    extended_n = n_cells

                    def _claimed(first_cell: int, count: int) -> bool:
                        # An override starting in any of these cells
                        # must air on time (2026-05-04): the long
                        # episode may not grow over it. It used to — the
                        # override was silently dropped (harness
                        # override_displaces_long_seq_episode).
                        return any(_match_override_in_memory(
                            station_overrides_cache,
                            advance_local_naive(
                                slot_dt, cell_seconds * (first_cell + k)),
                            cell_seconds // 60) for k in range(count))
                    while extended_n < required_cells:
                        # DST-aware label for the cell lookup.
                        next_dt = advance_local_naive(
                            slot_dt, cell_seconds * extended_n)
                        next_cell = _hour_cell_at(station_conf, next_dt)
                        nc_tag = next_cell.get("tags") if next_cell else None
                        if nc_tag == tag_path:
                            # Head of a NEW same-tag authored slot.
                            # Absorb its full n_cells in one step so
                            # the displaced slot's content gets
                            # rotated cleanly without leaving a
                            # partial-slot gap.
                            absorbed_n = _resolve_span_cells(
                                nc_tag, tag_duration_map, increment_seconds,
                            ) or 1
                            if _claimed(extended_n, absorbed_n):
                                break
                            extended_n += absorbed_n
                        elif (
                            not next_cell or
                            next_cell.get("event") == "signoff" or
                            next_cell.get("event") == "continued"
                        ):
                            # Mid-slot continuation, signoff, or
                            # genuinely-empty cell. Step by 1 — the
                            # parent same-tag slot's HEAD absorption
                            # already counted its full span when we
                            # entered.
                            if _claimed(extended_n, 1):
                                break
                            extended_n += 1
                        else:
                            # Different tag in next cell — can't
                            # extend further.
                            break
                    if extended_n >= required_cells:
                        cells_consumed_by_extension = extended_n - n_cells
                        n_cells = extended_n
                        span_seconds = n_cells * cell_seconds
                        # Audit log: per the design framing, the
                        # extension is conceptually "cancel the next
                        # ep(s) of the same sequence so the long ep
                        # has room to play; cursor doesn't advance
                        # past those cancelled positions because
                        # they didn't air." Log as forward_cancel
                        # decisions so the audit tells the right
                        # story (rather than silently absorbing).
                        if cells_consumed_by_extension > 0:
                            cur.execute(
                                """
                                INSERT INTO schedule_decisions
                                    (station, slot_start, decision_kind,
                                     rationale, details_json)
                                VALUES (?, ?, ?, ?, ?)
                                """,
                                (
                                    station_name,
                                    slot_dt,
                                    "forward_cancel",
                                    (
                                        f"ep at {slot_dt:%H:%M} runs "
                                        f"{ep0.duration_seconds // 60} min, "
                                        f"longer than tag.normal_duration "
                                        f"span ({n_cells - cells_consumed_by_extension} "
                                        f"cells = "
                                        f"{(n_cells - cells_consumed_by_extension) * cell_seconds // 60} min). "
                                        f"Same-tag adjacency: extended span "
                                        f"by {cells_consumed_by_extension} cell(s) "
                                        f"to {n_cells * cell_seconds // 60} min. "
                                        f"Cells absorbed are continuations of "
                                        f"the same sequence; sequence cursor "
                                        f"advances by 1 (one ep aired across "
                                        f"the extended span)."
                                    ),
                                    json.dumps({
                                        "tag": tag_path,
                                        "sequence": seq_name,
                                        "ep_realpath": ep0.realpath,
                                        "actual_duration_seconds":
                                            ep0.duration_seconds,
                                        "original_n_cells":
                                            n_cells - cells_consumed_by_extension,
                                        "extended_n_cells": n_cells,
                                        "cells_absorbed":
                                            cells_consumed_by_extension,
                                    }),
                                ),
                            )
                            decisions_written += 1
                # Phase 10 §14.7: overrun trigger is `actual >
                # tag.normal_duration - floor`, NOT `actual >
                # schedule_increment`. Most prod content (e.g.
                # 44min Babylon 5 in 60min normal slot) no longer
                # triggers overrun resolution.
                tag_slot_seconds = span_seconds  # refresh after extension
                ovr = classify_overrun(
                    content_seconds=ep0.duration_seconds,
                    slot_seconds=tag_slot_seconds,
                )

                if ovr.is_overrun:
                    # ---- Phase 3+4: overrun resolution ----
                    # Phase 10: forward/prev slot walking is by block
                    # The overrun resolver and forward/prev walks
                    # operate on the SAME unit — full BLOCK (60min
                    # hour cell). When the resolver decides "cancel
                    # 1 forward slot", that means cancelling one
                    # full hour (60min of airtime). The resolver's
                    # available-room accumulator adds slot_seconds
                    # per cancelled forward slot; passing the SAME
                    # block_seconds value to all three (forward
                    # walk step, resolver math, persistence) keeps
                    # the math consistent.
                    #
                    # Earlier draft mismatched: forward walk stepped
                    # by cell (30min) while resolver added span
                    # (60min) per cancel. Resolver thought 1 cancel
                    # = 60min available, but persistence only
                    # extended by 30min of cells. Pilot 97min in
                    # 60min block + 1 forward "slot" supposedly
                    # cancelled, but block stayed 60min → pilot
                    # truncated.
                    block_seconds = 3600  # one hour cell
                    forward_slots = _build_forward_slots(
                        cur=cur,
                        station_conf=station_conf,
                        station_name=station_name,
                        starting_after_dt=slot_dt,
                        slot_seconds=block_seconds,
                        in_memory_cursors=in_memory_cursors,
                        cancelled_slot_times=cancelled_slot_times,
                        sc=sc,
                        max_lookahead=4,
                        overrides_cache=station_overrides_cache,
                    )

                    # Build prev_slot view for backward absorb (Q3, Q9)
                    prev_slot_view = _build_prev_slot(
                        cur=cur,
                        station_conf=station_conf,
                        station_name=station_name,
                        prev_slot_dt=slot_dt - datetime.timedelta(
                            seconds=block_seconds
                        ),
                        slot_seconds=block_seconds,
                        last_persisted_slot=last_persisted_slot,
                        sc=sc,
                        now=datetime.datetime.now(),
                        start_dt=start_dt,  # Q9: prev must be ≥ start
                    )
                    if (last_persisted_slot or {}).get("cursor_key") \
                            == cursor_key:
                        # The slot before is this sequence's previous
                        # episode: absorbing it would air this one in
                        # its place and that one never (or out of
                        # order). Another show's slot can be absorbed —
                        # its cursor rolls back, so its episode moves
                        # to its next slot (2026-10-01: never
                        # skip an episode).
                        prev_slot_view = None

                    resolution = resolve_overrun(
                        primary=ep0,
                        primary_pad_seconds=0,
                        slot_seconds=block_seconds,
                        forward_slots=forward_slots,
                        prev_slot=prev_slot_view,
                        station_conf=sc,
                    )

                    # Q5 last-resort: OVERRUNNING_CANCEL. Primary's
                    # own slot becomes random_fill. Cursor does NOT
                    # advance so the cancelled ep replays next regen
                    # (and its protection clears once it airs).
                    if resolution.strategy == OverrunStrategy.OVERRUNNING_CANCEL:
                        _persist_overrunning_cancel(
                            cur=cur,
                            station_name=station_name,
                            slot_dt=slot_dt,
                            slot_seconds=cell_seconds,
                            primary=ep0,
                            seq_name=seq_name,
                            tag_path=tag_path,
                            rationale=resolution.rationale,
                        )
                        decisions_written += 1
                        slots_generated += 1
                        last_persisted_slot = {
                            "slot_dt": slot_dt,
                            "block_kind": "random_fill",
                            "cursor_key": cursor_key,
                            "cursor_before": in_memory_cursor,
                        }
                        # Do NOT advance cursor — cancelled show
                        # replays next regen (same V1 contract).
                        slot_dt = advance_local_naive(slot_dt, cell_seconds)
                        continue

                    # Branch: backward absorb requires undoing prev slot
                    if resolution.strategy in (
                        OverrunStrategy.BACKWARD_ABSORPTION,
                        OverrunStrategy.COMBINED_BACKWARD_FORWARD,
                    ):
                        # Undo prev slot's persistence + cursor advance
                        if last_persisted_slot is not None:
                            prev_dt = last_persisted_slot["slot_dt"]
                            cur.execute(
                                "DELETE FROM liquid_blocks "
                                "WHERE station = ? AND start_time = ?",
                                (station_name, prev_dt),
                            )
                            cur.execute(
                                "DELETE FROM schedule_decisions "
                                "WHERE station = ? AND slot_start = ?",
                                (station_name, prev_dt),
                            )
                            # Roll back cursor
                            prev_ck = last_persisted_slot.get("cursor_key")
                            prev_cb = last_persisted_slot.get("cursor_before")
                            if prev_ck is not None:
                                if prev_cb is None:
                                    in_memory_cursors.pop(prev_ck, None)
                                else:
                                    in_memory_cursors[prev_ck] = prev_cb

                        # Persist primary at prev_BLOCK_dt spanning
                        # back. Backward absorb consumes 1 hour cell
                        # (the prev hour). slot_seconds=block_seconds
                        # so persistence's block_span math = (1+0)*3600
                        # for pure backward, or (2+fwd_count)*3600 for
                        # combined.
                        primary_start_dt = (
                            slot_dt - datetime.timedelta(
                                seconds=block_seconds
                            )
                        )
                        primary_seconds, cancelled_count = (
                            _persist_overrun_resolution(
                                cur=cur,
                                station_name=station_name,
                                slot_dt=primary_start_dt,
                                slot_seconds=block_seconds,
                                primary=ep0,
                                resolution=resolution,
                                seq_name=seq_name,
                                tag_path=tag_path,
                                catalog=catalog,
                            )
                        )
                        decisions_written += 1 + cancelled_count
                        slots_generated += 1

                        # Q5: clear primary's protection if it was
                        # protected — it's airing now (in the prev
                        # slot, post backward-absorb).
                        _clear_protection_if_aired(
                            cur=cur,
                            station_name=station_name,
                            seq_name=seq_name,
                            tag_path=tag_path,
                            aired_realpath=ep0.realpath,
                        )

                        # Mark forward-cancelled slots (combined case
                        # has cancelled_count > 0 forward) + the
                        # backward-absorbed prev slot. Q5: protect
                        # cancelled slots' eps for next regen.
                        cancelled_dts = []
                        # The prev hour was backward-absorbed
                        prev_cancelled_dt = (
                            primary_start_dt  # = previous hour cell
                        )
                        cancelled_dts.append(prev_cancelled_dt)
                        # Plus forward HOURS if combined (each cancel
                        # = 1 hour cell, units of block_seconds).
                        for i in range(1, cancelled_count + 1):
                            fwd_dt = primary_start_dt + datetime.timedelta(
                                seconds=block_seconds * (i + 1)
                            )
                            cancelled_dts.append(fwd_dt)
                        # Mark ALL cells covered by the primary span
                        # (back+own+forward) so the per-cell loop
                        # iteration skips them.
                        n_cells_consumed = primary_seconds // cell_seconds
                        for i in range(1, n_cells_consumed):
                            cont_dt = primary_start_dt + datetime.timedelta(
                                seconds=cell_seconds * i,
                            )
                            cancelled_slot_times.add(cont_dt)
                        _mark_protections_for_cancelled_slots(
                            station_conf=station_conf,
                            station_name=station_name,
                            cancelled_slot_dts=cancelled_dts,
                            in_memory_cursors=in_memory_cursors,
                            cur=cur,
                        )

                        _advance_cursor(
                            in_memory_cursors=in_memory_cursors,
                            cursor_key=cursor_key,
                            prev_cursor=in_memory_cursor,
                            consumed=1,
                            station_name=station_name,
                            seq_name=seq_name,
                            tag_path=tag_path,
                        )
                        last_persisted_slot = {
                            "slot_dt": primary_start_dt,
                            "block_kind": "content",
                            "cursor_key": cursor_key,
                            "cursor_before": in_memory_cursor,
                        }
                        slot_dt = advance_local_naive(slot_dt, cell_seconds)
                        continue

                    # Forward / bleed paths — persist at slot_dt with
                    # BLOCK_SECONDS as the slot unit (matches forward
                    # walk above). Each "cancelled forward slot" =
                    # 1 hour cell of cancellation; persistence extends
                    # primary block by cancelled_count * 3600s.
                    primary_seconds, cancelled_count = (
                        _persist_overrun_resolution(
                            cur=cur,
                            station_name=station_name,
                            slot_dt=slot_dt,
                            slot_seconds=block_seconds,
                            primary=ep0,
                            resolution=resolution,
                            seq_name=seq_name,
                            tag_path=tag_path,
                            catalog=catalog,
                        )
                    )
                    decisions_written += 1 + cancelled_count
                    slots_generated += 1

                    # Q5: clear primary's protection if it was the
                    # protected ep — it's airing now.
                    _clear_protection_if_aired(
                        cur=cur,
                        station_name=station_name,
                        seq_name=seq_name,
                        tag_path=tag_path,
                        aired_realpath=ep0.realpath,
                    )

                    # cancelled_dts marks the START of each cancelled
                    # HOUR (block unit). For Q5 protection, those are
                    # the slots whose normal eps got displaced.
                    cancelled_dts = []
                    for i in range(1, cancelled_count + 1):
                        # DST-aware label — must match the loop cursor.
                        fwd_dt = advance_local_naive(
                            slot_dt, block_seconds * i)
                        cancelled_dts.append(fwd_dt)
                    _mark_protections_for_cancelled_slots(
                        station_conf=station_conf,
                        station_name=station_name,
                        cancelled_slot_dts=cancelled_dts,
                        in_memory_cursors=in_memory_cursors,
                        cur=cur,
                    )

                    # Mark ALL continuation cells (cells 2..N of the
                    # primary's full block_span) so the per-cell loop
                    # iteration skips them. block_span = primary_seconds
                    # (returned from _persist_overrun_resolution) and
                    # spans `primary_seconds / cell_seconds` cells
                    # total. The first cell is slot_dt itself; mark
                    # the rest.
                    n_cells_consumed = primary_seconds // cell_seconds
                    for i in range(1, n_cells_consumed):
                        # DST-aware label (see cont_dt note below).
                        cont_dt = advance_local_naive(
                            slot_dt, cell_seconds * i)
                        cancelled_slot_times.add(cont_dt)

                    _advance_cursor(
                        in_memory_cursors=in_memory_cursors,
                        cursor_key=cursor_key,
                        prev_cursor=in_memory_cursor,
                        consumed=1,
                        station_name=station_name,
                        seq_name=seq_name,
                        tag_path=tag_path,
                    )
                    last_persisted_slot = {
                        "slot_dt": slot_dt,
                        "block_kind": "content",
                        "cursor_key": cursor_key,
                        "cursor_before": in_memory_cursor,
                    }
                    slot_dt = advance_local_naive(slot_dt, cell_seconds)
                    continue

                # ---- Non-overrun: §16 sizing path ----
                # §16.4: density denominator is the SPAN duration
                # (= N × cell_seconds). For Cheers (normal=30,
                # increment=30), span=30min → density of a 22-min ep
                # = 73%. For Babylon_5 (normal=60, increment=30),
                # span=60min → density of a 22-min ep = 37% (stack
                # candidate per Q1).
                _t0 = _time.perf_counter()
                sizing = decide_sizing(
                    slot_seconds=span_seconds,
                    available_episodes=eps,
                    station_conf=sc,
                )
                _perf["sizing"] += _time.perf_counter() - _t0

                decision_id = _persist_decision(
                    cur, station_name, slot_dt, sizing,
                )
                decisions_written += 1

                # §16.11 (revised): persist ONE block whose end_time
                # spans the full N cells. No continuation rows — V1
                # handles multi-slot content as a single block whose
                # end_time crosses cell boundaries; consumers (guide,
                # player) iterate by liquid_blocks rows and naturally
                # render the span as a single entry. The cancelled_
                # slot_times set marks cells 2..N as visited so the
                # picker loop doesn't re-process them, but no DB rows
                # are written for those cells.
                _t0 = _time.perf_counter()
                _persist_sizing_block(
                    cur, station_name, slot_dt, span_seconds,
                    sizing, decision_id, catalog=catalog,
                )
                _perf["persist_sizing"] += _time.perf_counter() - _t0
                slots_generated += 1
                for i in range(1, n_cells):
                    # advance_local_naive, NOT raw timedelta: these
                    # labels must match what the main loop's DST-aware
                    # cursor will call the same cells, or on a DST
                    # night the continuation set misses/collides and
                    # spans double-book (2026-06-10 review).
                    cont_dt = advance_local_naive(slot_dt, cell_seconds * i)
                    cancelled_slot_times.add(cont_dt)
                last_persisted_slot = {
                    "slot_dt": slot_dt,
                    "block_kind": sizing.kind.value,
                    "cursor_key": cursor_key,
                    "cursor_before": in_memory_cursor,
                }

                # Q5: clear protection for any of the aired episodes
                # in this sizing decision (clean fit = 1 ep,
                # stack = 2). If they were protected, they just aired.
                for cb in sizing.content_blocks:
                    _clear_protection_if_aired(
                        cur=cur,
                        station_name=station_name,
                        seq_name=seq_name,
                        tag_path=tag_path,
                        aired_realpath=cb.realpath,
                    )

                consumed = len(sizing.content_blocks)
                if consumed > 0:
                    # The cursor must advance PAST the LAST picked
                    # episode's actual index in the sequence — not by
                    # `consumed` from prev_cursor. When the sequence
                    # has entries pointing at realpaths that no longer
                    # exist in library_entries, read_sequence_episodes
                    # silently filters them (returns fewer eps), and
                    # the picked block's sequence_ep_index can be
                    # GREATER than prev_cursor + consumed - 1. If we
                    # only advance by `consumed`, the next iteration
                    # picks the same ep.
                    last_idx = sizing.content_blocks[-1].sequence_ep_index
                    if last_idx is not None:
                        _set_cursor_to(
                            in_memory_cursors=in_memory_cursors,
                            cursor_key=cursor_key,
                            new_cursor=last_idx + 1,
                            station_name=station_name,
                            seq_name=seq_name,
                            tag_path=tag_path,
                        )
                    else:
                        _advance_cursor(
                            in_memory_cursors=in_memory_cursors,
                            cursor_key=cursor_key,
                            prev_cursor=in_memory_cursor,
                            consumed=consumed,
                            station_name=station_name,
                            seq_name=seq_name,
                            tag_path=tag_path,
                        )

            elif hour_cell.get("tags"):
                # Tag-only block (no sequence). Phase 10 §14.5:
                # picker is fit-responsible — pool is filtered to
                # episodes whose duration ≤ slot_envelope - floor,
                # then least-played wins. Non-sequenced blocks
                # NEVER produce overrun (the picker excludes
                # candidates that wouldn't fit).
                tag = hour_cell["tags"]
                # §16 Lock B + span_cells phase: head cell's span_cells
                # wins over tag normal_duration; missing both → off-air.
                n_cells = _cold_span_override
                if n_cells is None:
                    n_cells = _resolve_span_cells(
                        tag, tag_duration_map, increment_seconds,
                        hour_cell=hour_cell,
                    )
                if n_cells is None:
                    # Phase 6a §11: system-caused off-air; try fallback.
                    _persist_missing_metadata_decision(
                        cur, station_name, slot_dt,
                        tag=tag,
                        cell_kind="tag_only",
                    )
                    decisions_written += 1
                    fired = _phase6a_persist_one_cell_fallback_or_offair(
                        cur=cur,
                        station_name=station_name,
                        station_conf=station_conf,
                        server_conf=_server_conf_for_fallback,
                        slot_dt=slot_dt,
                        slot_seconds=cell_seconds,
                        catalog=catalog,
                        in_flight_picks=override_picks_in_flight,
                        prog_io=prog_io,
                    )
                    slots_generated += 1
                    last_persisted_slot = {
                        "slot_dt": slot_dt,
                        "block_kind": (
                            BlockKind.CONTENT.value if fired else "offair"
                        ),
                        "cursor_key": None,
                        "cursor_before": None,
                    }
                    slot_dt = advance_local_naive(slot_dt, cell_seconds)
                    continue

                # §16: span_seconds = N × cell_seconds. Used for fit
                # filtering, pad calculation, and block persistence.
                span_seconds = n_cells * cell_seconds
                # §16.7: peek next N-1 cells. Different tag = conflict.
                conflict_cell = None
                if n_cells > 1 and _cold_span_override is None:
                    conflict_cell = _check_span_authorized(
                        station_conf, slot_dt, n_cells,
                        increment_seconds, tag,
                    )
                if conflict_cell is not None:
                    # Phase 6a §11: system-caused off-air; try fallback.
                    _persist_span_conflict_decision(
                        cur, station_name, slot_dt,
                        tag=tag,
                        required_cells=n_cells,
                        conflicting_cell_dt=conflict_cell,
                    )
                    decisions_written += 1
                    fired = _phase6a_persist_one_cell_fallback_or_offair(
                        cur=cur,
                        station_name=station_name,
                        station_conf=station_conf,
                        server_conf=_server_conf_for_fallback,
                        slot_dt=slot_dt,
                        slot_seconds=cell_seconds,
                        catalog=catalog,
                        in_flight_picks=override_picks_in_flight,
                        prog_io=prog_io,
                    )
                    slots_generated += 1
                    last_persisted_slot = {
                        "slot_dt": slot_dt,
                        "block_kind": (
                            BlockKind.CONTENT.value if fired else "offair"
                        ),
                        "cursor_key": None,
                        "cursor_before": None,
                    }
                    slot_dt = advance_local_naive(slot_dt, cell_seconds)
                    continue
                tag_slot_seconds = span_seconds  # alias for downstream

                # Tag-only sizing — span_cells phase:
                # Build the candidate pool (expanding genre tags),
                # filter to entries that fit the slot envelope with the
                # commercial floor, then hand the LRU-sorted top
                # MAX_STACK_CAP entries to decide_sizing(). The same
                # function the sequence path uses chooses CLEAN_FIT vs.
                # STACK vs. BREAK_STRETCH. Result: when the operator
                # drags a tag/genre across N cells, the pool is sized
                # density-aware — short content stacks to fill, long
                # content cleanly fits one item, sparse pools
                # break_stretch a single ep.
                pick_sizing = None
                try:
                    # Genre tag expansion (unchanged): drama → union
                    # of [Miami_Vice, House, ...] tag pools.
                    from krevon.genres import GenreCatalog
                    if GenreCatalog.is_genre(tag):
                        member_tags = GenreCatalog.shows_in(tag)
                        pool = []
                        for member in member_tags:
                            sub = catalog.get_all_by_tag(member)
                            if sub:
                                pool.extend(sub)
                    else:
                        pool = catalog.get_all_by_tag(tag) or []
                    if pool:
                        # §14.5: each picked entry must fit the slot.
                        # Non-sequenced blocks never overrun, so we
                        # filter the pool BEFORE handing it to
                        # decide_sizing.
                        # Floor drops to zero when needed (overrun
                        # ladder, 2026-10-06): the whole slot is room.
                        max_content = max(tag_slot_seconds, 0)
                        fit_pool = [
                            c for c in pool
                            if int(getattr(c, "duration", 0) or 0)
                                <= max_content
                        ]
                        if fit_pool:
                            # LRU ordering with CRC tiebreak — same
                            # pattern picker.py uses for cross-show
                            # variety on equal play counts. Without
                            # CRC, sorting by realpath alone would
                            # cluster same-show eps in stacks.
                            from krevon.programming.picker import (
                                shuffle_key as _shuffle_key,
                            )
                            def _lru_key(c):
                                return (
                                    int(getattr(c, "count", 0) or 0),
                                    _shuffle_key(station_name, c.realpath),
                                    c.realpath or "",
                                )
                            fit_pool_sorted = sorted(fit_pool, key=_lru_key)
                            from krevon.scheduler_v2.sizing import (
                                decide_sizing as _decide,
                                stack_cap_for as _cap_for,
                            )
                            candidates = fit_pool_sorted[:_cap_for(tag_slot_seconds)]
                            from krevon.scheduler_v2.types import (
                                ContentBlock as _CB_inner_pre,
                            )
                            cb_list = [
                                _CB_inner_pre(
                                    realpath=c.realpath,
                                    title=getattr(c, "title", "") or "",
                                    duration_seconds=int(
                                        getattr(c, "duration", 0) or 0
                                    ),
                                    sequence_name=None,
                                    sequence_tag=tag,
                                    sequence_ep_index=None,
                                )
                                for c in candidates
                            ]
                            pick_sizing = _decide(
                                slot_seconds=tag_slot_seconds,
                                available_episodes=cb_list,
                                station_conf=sc,
                            )
                            # Bump in-memory `count` on every picked
                            # entry so subsequent picks within the
                            # same regen rotate. The persistent
                            # play_count advances separately via
                            # airtime credit when blocks air.
                            picked_paths = {
                                cb.realpath
                                for cb in pick_sizing.content_blocks
                            }
                            for c in candidates:
                                if c.realpath in picked_paths:
                                    try:
                                        c.count += 1
                                    except Exception:
                                        pass
                            if not pick_sizing.content_blocks:
                                pick_sizing = None
                        # else: no fit_pool → fall through to fallback
                except Exception as exc:
                    import logging as _lm
                    _lm.getLogger("krevon.scheduler_v2").warning(
                        "tag-only pick failed for tag=%r: %s", tag, exc,
                    )
                    pick_sizing = None
                if pick_sizing is None:
                    # Phase 6a §11: tag-only pick failed (no eligible
                    # candidate fits the slot envelope). System-caused
                    # off-air — try fallback first.
                    fired = _phase6a_persist_one_cell_fallback_or_offair(
                        cur=cur,
                        station_name=station_name,
                        station_conf=station_conf,
                        server_conf=_server_conf_for_fallback,
                        slot_dt=slot_dt,
                        slot_seconds=cell_seconds,
                        catalog=catalog,
                        in_flight_picks=override_picks_in_flight,
                        prog_io=prog_io,
                    )
                    slots_generated += 1
                    last_persisted_slot = {
                        "slot_dt": slot_dt,
                        "block_kind": (
                            BlockKind.CONTENT.value if fired else "offair"
                        ),
                        "cursor_key": None,
                        "cursor_before": None,
                    }
                    slot_dt = advance_local_naive(slot_dt, cell_seconds)
                    continue

                # Span-fill boundary contract (LOCKED 2026-05-18 —
                # nothing may start off the grid).
                # Final form: UNIVERSAL boundary-fill for every span
                # (n_cells > 1). The earlier block-kind, then
                # content-length, discriminators were both too
                # narrow — a STACK (movie OR sitcom) concatenates
                # content at runtime offsets (02:20:21, 00:24:xx)
                # which is off-grid. There is no on-grid way to
                # honor "stack N into one block".
                #
                # The boundary-fill loop rounds EVERY pick up to the
                # next schedule increment and starts it on a grid
                # boundary. Start-alignment is length-gated inside
                # the loop (`_start_ok`): a feature/movie (block >
                # one increment) may only start on the HOUR; short
                # 30-min-class content (block ≤ one increment) may
                # start on any grid boundary (:00 or :30). So:
                #   * a 22-min-sitcom tag × 4 cells → 4 consecutive
                #     30-min grid blocks at :00/:30 (one ep each,
                #     padded with commercials) — 4 stacked episodes,
                #     each landing on the grid (2026-05-18).
                #   * a movie tag × N cells → each movie rounded,
                #     hour-aligned, fallback bridges :30 gaps + tail.
                # STACK-over-span is retired for span cells.
                # Single-cell (n_cells == 1, no span_cells) is NOT a
                # span and stays on the legacy decide_sizing path —
                # don't perturb normal per-cell scheduling.
                _t0 = _time.perf_counter()
                if n_cells > 1:
                    # Loop drives every pick itself (LRU-front of the
                    # same fit pool decide_sizing saw) and emits its
                    # own per-block decision rows — so we do NOT
                    # pre-persist decide_sizing's grouping decision.
                    _bf = _persist_span_with_boundary_fill(
                        cur=cur,
                        station_name=station_name,
                        station_conf=station_conf,
                        server_conf=_server_conf_for_fallback,
                        span_start_dt=slot_dt,
                        span_seconds=(
                            n_cells * cell_seconds
                            if _cold_span_override is not None
                            else span_seconds
                        ),
                        increment_seconds=increment_seconds,
                        first_sizing=None,
                        first_decision_id=None,
                        candidate_pool=fit_pool_sorted,
                        min_commercial_floor_seconds=(
                            sc.minimum_commercial_floor_seconds
                        ),
                        catalog=catalog,
                        end_dt=end_dt,
                        in_flight_picks=override_picks_in_flight,
                        prog_io=prog_io,
                    )
                    decisions_written += _bf["decisions"]
                    slots_generated += _bf["slots"]
                    _last_kind = _bf["last_block_kind"]
                else:
                    # n_cells == 1: a single authored cell, NOT a
                    # span. Legacy decide_sizing path, unchanged —
                    # one block sized to the cell; no span semantics.
                    pick_decision_id = _persist_decision(
                        cur, station_name, slot_dt, pick_sizing,
                    )
                    decisions_written += 1
                    _persist_sizing_block(
                        cur, station_name, slot_dt, span_seconds,
                        pick_sizing, pick_decision_id, catalog=catalog,
                    )
                    slots_generated += 1
                    _last_kind = pick_sizing.kind.value
                _perf["persist_sizing"] += _time.perf_counter() - _t0

                for i in range(1, n_cells):
                    # advance_local_naive, NOT raw timedelta: these
                    # labels must match what the main loop's DST-aware
                    # cursor will call the same cells, or on a DST
                    # night the continuation set misses/collides and
                    # spans double-book (2026-06-10 review).
                    cont_dt = advance_local_naive(slot_dt, cell_seconds * i)
                    cancelled_slot_times.add(cont_dt)
                last_persisted_slot = {
                    "slot_dt": slot_dt,
                    "block_kind": _last_kind,
                    "cursor_key": None,
                    "cursor_before": None,
                }

            else:
                # Empty/unknown cell. Phase 6a §11 (LOCKED): try the
                # fallback content tag pool first. If a fallback is
                # configured (per-station or global) and produces
                # content, fill the gap with picked items + plan-built
                # commercials. If no fallback is configured OR the
                # pool is empty, fall through to off-air (legacy
                # behavior preserved for unconfigured installs).
                if hour_cell:
                    # Future cell shapes (event types we don't know
                    # about) — log so the operator can surface via
                    # the integrity audit. STILL try fallback before
                    # off-air; off-air is the absolute last resort.
                    import logging as _log_mod
                    _log_mod.getLogger("krevon.scheduler_v2").warning(
                        "V2 generator: unknown hour cell shape, "
                        "trying fallback then offair: slot=%s cell=%r",
                        slot_dt, hour_cell,
                    )
                # Phase 6a fallback dispatch.
                resume_dt = _phase6a_try_fill_gap_with_fallback(
                    cur=cur,
                    station_name=station_name,
                    station_conf=station_conf,
                    server_conf=_server_conf_for_fallback,
                    slot_dt=slot_dt,
                    end_dt_window=end_dt,
                    slot_seconds=cell_seconds,
                    catalog=catalog,
                    in_flight_picks=override_picks_in_flight,
                    prog_io=prog_io,
                    overrides_cache=station_overrides_cache,
                )
                if resume_dt is not None and resume_dt > slot_dt:
                    # Fallback produced content for one or more cells.
                    # Advance slot_dt past the filled cells; loop
                    # iteration's normal `slot_dt += cell_seconds` is
                    # SKIPPED via continue (we set slot_dt directly).
                    slots_generated += int(
                        (resume_dt - slot_dt).total_seconds()
                        // cell_seconds
                    ) or 1
                    last_persisted_slot = {
                        "slot_dt": resume_dt - datetime.timedelta(
                            seconds=cell_seconds
                        ),
                        "block_kind": BlockKind.CONTENT.value,
                        "cursor_key": None,
                        "cursor_before": None,
                    }
                    slot_dt = resume_dt
                    continue
                # No fallback / pool empty / fallback failed — current
                # cell off-airs as before.
                _persist_offair_block(
                    cur, station_name, slot_dt, cell_seconds,
                )
                slots_generated += 1
                last_persisted_slot = {
                    "slot_dt": slot_dt,
                    "block_kind": "offair",
                    "cursor_key": None,
                    "cursor_before": None,
                }

            slot_dt = advance_local_naive(slot_dt, cell_seconds)

        # Clean up consumed shadow rows. Anything in
        # liquid_blocks_shadow whose start_time fell within this
        # regen window has now been honored (or the window's
        # genuinely empty for that slot, in which case the shadow
        # entry would be wrong to keep around). Either way, this
        # regen pass is done with them.
        cur.execute(
            "DELETE FROM liquid_blocks_shadow "
            "WHERE station = ? AND start_time >= ? AND start_time < ?",
            (station_name, start_dt, end_dt),
        )

        _perf["slot_loop"] = _time.perf_counter() - _slot_loop_t0
        _commit_t0 = _time.perf_counter()
        conn.commit()
        _perf["commit"] = _time.perf_counter() - _commit_t0
        cur.close()

    _perf["slots"] = slots_generated
    _perf["total"] = _time.perf_counter() - _perf_total_t0

    if _perf_enabled:
        # Compute "other" inside the slot loop = loop_total minus the
        # named buckets that fall inside it. Catalog build counts toward
        # setup, not slot_loop.
        named_in_loop = (
            _perf.get("override_total", 0.0)
            + _perf.get("read_episodes", 0.0)
            + _perf.get("sizing", 0.0)
            + _perf.get("persist_sizing", 0.0)
        )
        loop_other = max(0.0, _perf.get("slot_loop", 0.0) - named_in_loop)
        slots = _perf["slots"] or 1
        ms_per = _perf["total"] * 1000.0 / slots
        _perf_log.info(
            "perf %s: total=%.2fs slots=%d (%.1f ms/slot) | "
            "setup=%.2fs (catalog_build=%.2fs) loop=%.2fs commit=%.2fs | "
            "override_total=%.2fs (match_only=%.3fs applied=%d) read_eps=%.2fs sizing=%.2fs persist=%.2fs other=%.2fs",
            station_name,
            _perf["total"], _perf["slots"], ms_per,
            _perf.get("setup", 0.0), _perf.get("catalog_build", 0.0),
            _perf.get("slot_loop", 0.0), _perf.get("commit", 0.0),
            _perf.get("override_total", 0.0),
            _perf.get("override_match_only", 0.0),
            _perf.get("override_applied", 0),
            _perf.get("read_episodes", 0.0),
            _perf.get("sizing", 0.0), _perf.get("persist_sizing", 0.0),
            loop_other,
        )
        # Override-applied path sub-buckets — only log if any applied
        if _perf.get("override_applied", 0) > 0:
            _perf_log.info(
                "perf %s override-applied breakdown (n=%d): "
                "history=%.2fs pick=%.2fs title=%.2fs plan=%.2fs libid=%.2fs insert=%.2fs",
                station_name, _perf.get("override_applied", 0),
                _perf.get("ov_history", 0.0),
                _perf.get("ov_pick", 0.0),
                _perf.get("ov_title", 0.0),
                _perf.get("ov_plan", 0.0),
                _perf.get("ov_libid", 0.0),
                _perf.get("ov_insert", 0.0),
            )

    return {
        "slots_generated": slots_generated,
        "decisions_written": decisions_written,
        "skipped_unimplemented": skipped,
        "perf": _perf if _perf_enabled else None,
    }


# ============================================================
# Persistence helpers (raw SQL, not V1's LiquidIO.put_liquid_blocks
# because we need to set V2-specific columns).
# ============================================================

def _persist_offair_block(
    cur,
    station_name: str,
    start_dt: datetime.datetime,
    duration_seconds: int,
):
    end_dt = block_end(start_dt, duration_seconds)
    cur.execute(
        """
        INSERT INTO liquid_blocks (
            station, liquid_type, start_time, end_time,
            break_strategy, title, sequence_key, break_info,
            content_json, plan_json, count_credited, override_id,
            block_kind, slot_count, decision_id, last_modified_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(station, start_time) DO UPDATE SET
            liquid_type      = excluded.liquid_type,
            end_time         = excluded.end_time,
            break_strategy   = excluded.break_strategy,
            title            = excluded.title,
            sequence_key     = excluded.sequence_key,
            break_info       = excluded.break_info,
            content_json     = excluded.content_json,
            plan_json        = excluded.plan_json,
            override_id      = excluded.override_id,
            block_kind       = excluded.block_kind,
            slot_count       = excluded.slot_count,
            decision_id      = excluded.decision_id,
            last_modified_at = excluded.last_modified_at
        """,
        (
            station_name,
            "LiquidOffAirBlock",
            start_dt,
            end_dt,
            "none",
            "Off-Air",
            None,           # sequence_key
            None,           # break_info
            json.dumps([]),  # content_json — NOT NULL constraint, use empty list
            json.dumps([]),  # plan_json (empty)
            0,              # count_credited
            None,           # override_id
            BlockKind.OFFAIR.value,
            1,              # slot_count
            None,           # decision_id
            datetime.datetime.now(),
        ),
    )


def _persist_sizing_block(
    cur,
    station_name: str,
    start_dt: datetime.datetime,
    duration_seconds: int,
    sizing,
    decision_id: Optional[int],
    catalog=None,
):
    """Persist a CLEAN_FIT or STACK block. content_json is a JSON
    list of library_entries.realpath strings (or ids — see note
    below).

    NOTE: V1's put_liquid_blocks stores library_entries IDs
    (catalog dbid). For V2 we want the SAME shape so the existing
    consumers (player, guide, etc.) keep working. Look up ids here.
    """
    from krevon.library_io import LibraryIO
    from krevon.db_util import connect_db

    end_dt = block_end(start_dt, duration_seconds)
    realpaths = [cb.realpath for cb in sizing.content_blocks]

    # Look up library_entries.id for each realpath
    lib_db = LibraryIO().db_path
    placeholders = ",".join("?" for _ in realpaths)
    with connect_db(lib_db) as lconn:
        lcur = lconn.cursor()
        lcur.execute(
            f"SELECT realpath, id FROM library_entries "
            f"WHERE realpath IN ({placeholders})",
            realpaths,
        )
        id_by_path = {r[0]: r[1] for r in lcur.fetchall()}
        lcur.close()

    ids = [id_by_path.get(rp) for rp in realpaths]
    ids = [i for i in ids if i is not None]

    if not ids:
        # No library_entries rows — fallback to offair
        _persist_offair_block(
            cur, station_name, start_dt, duration_seconds,
        )
        return

    if len(ids) == 1:
        content_json = json.dumps(ids[0])
    else:
        content_json = json.dumps(ids)

    title = sizing.content_blocks[0].title
    if len(sizing.content_blocks) > 1:
        title = _stack_display_title(
            [b.title for b in sizing.content_blocks]) \
            or f"{title} (+ {len(sizing.content_blocks) - 1} more)"

    seq_name = sizing.content_blocks[0].sequence_name
    seq_tag = sizing.content_blocks[0].sequence_tag
    # Phase 3.5 follow-up (2026-06-04): bake the resolved NAME into
    # sequence_key, not the raw global_tags UUID. named_sequence.tag_path
    # is always the NAME, and the cursor-seed/snapshot paths above already
    # normalize to NAME — but this write was missed in the original
    # migration, so post-migration blocks stored a UUID here. That made
    # the Sequences page join (sequence_key.tag_path vs named_sequence.
    # tag_path) fail for every migrated show. Resolve here so new blocks
    # are internally consistent; the page also normalizes defensively.
    if seq_tag:
        try:
            from krevon.tag_resolver import is_uuid as _is_uuid_sk, to_name as _to_name_sk
            if _is_uuid_sk(seq_tag):
                _resolved_sk = _to_name_sk(seq_tag)
                if _resolved_sk:
                    seq_tag = _resolved_sk
        except Exception:  # noqa: BLE001
            pass
    sequence_key = json.dumps({
        "sequence_name": seq_name,
        "tag_path": seq_tag,
    }) if seq_name and seq_tag else None

    # Build a real plan_json by delegating to V1's
    # LiquidBlock.make_plan + ReelCutter (so the player has the same
    # structure V1 produces — chapter breaks, commercial pad reels,
    # bumps). For STACK, every content_block now gets a sub-plan,
    # concatenated in order with each feature's share of slot buffer
    # going to its own trailing commercial pod. Pre-2026-05-14 stack
    # blocks emitted plan_json for content_blocks[0] only — second
    # features silently dropped at airtime.
    plan_json = json.dumps([])
    if catalog is not None:
        plan_json = _build_stacked_plan_json(
            content_blocks=sizing.content_blocks,
            start_dt=start_dt,
            end_dt=end_dt,
            title=title,
            catalog=catalog,
        )

    cur.execute(
        """
        INSERT INTO liquid_blocks (
            station, liquid_type, start_time, end_time,
            break_strategy, title, sequence_key, break_info,
            content_json, plan_json, count_credited, override_id,
            block_kind, slot_count, decision_id, last_modified_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(station, start_time) DO UPDATE SET
            liquid_type      = excluded.liquid_type,
            end_time         = excluded.end_time,
            break_strategy   = excluded.break_strategy,
            title            = excluded.title,
            sequence_key     = excluded.sequence_key,
            break_info       = excluded.break_info,
            content_json     = excluded.content_json,
            plan_json        = excluded.plan_json,
            override_id      = excluded.override_id,
            block_kind       = excluded.block_kind,
            slot_count       = excluded.slot_count,
            decision_id      = excluded.decision_id,
            last_modified_at = excluded.last_modified_at
        """,
        (
            station_name,
            "LiquidBlock",
            start_dt,
            end_dt,
            "standard",
            title,
            sequence_key,
            None,
            content_json,
            plan_json,           # ← V1-compatible plan via make_plan
            0,
            None,
            sizing.kind.value,  # block_kind
            1,                  # slot_count (multi-slot lands Phase 5)
            decision_id,
            datetime.datetime.now(),
        ),
    )


def _round_block_seconds(
    content_seconds: int,
    min_commercial_floor_seconds: int,
    increment_seconds: int,
) -> int:
    """Span-fill block sizing (LOCKED 2026-05-18; floor relaxed
    2026-10-06).

    A feature placed inside a tag span gets a block sized to the
    SMALLEST schedule-increment multiple that holds the content — NOT
    the full authored span. The commercial floor no longer forces an
    extra increment: commercial floors may drop to zero if needed
    (2026-10-06, the overrun ladder), so a 59-minute
    movie takes an hour with a minute of ads, not 90 minutes. With
    increment=30min:
        128-min movie → 150 min
         54-min movie →  60 min
         59-min movie →  60 min
    The remainder of the span is filled by more picks / §11 fallback
    rather than stretching one movie's commercials across the whole
    window. See `_persist_span_with_boundary_fill`.
    min_commercial_floor_seconds is kept for the callers' signature.
    """
    need = int(content_seconds)
    if increment_seconds <= 0:
        return need
    n = -(-need // increment_seconds)  # ceil division
    return max(1, n) * increment_seconds


def _persist_span_with_boundary_fill(
    *,
    cur,
    station_name: str,
    station_conf: dict,
    server_conf: dict,
    span_start_dt: datetime.datetime,
    span_seconds: int,
    increment_seconds: int,
    first_sizing,
    first_decision_id: Optional[int],
    candidate_pool: list,
    min_commercial_floor_seconds: int,
    catalog,
    end_dt: datetime.datetime,
    in_flight_picks: dict,
    prog_io,
) -> dict:
    """Fill an authored tag span with successive boundary-rounded
    SINGLE-FEATURE blocks (LOCKED 2026-05-18 — supersedes the
    KREVON_SPAN_CELLS spec's "no fallback inside a span" decision).

    Contract:
      * Each feature's block = `_round_block_seconds(...)` (content +
        ≥floor, rounded UP to the next schedule increment). Movies are
        NEVER stretched to fill the whole authored span.
      * A feature may only START on the hour (minute 0) OR at the
        authored span head (`span_start_dt` — explicit operator
        authoring always wins). 30-min/fallback content may land on
        the half hour; features may not.
      * When the fill cursor is on a :30 with a feature waiting, or
        nothing in the pool fits the remaining time, the gap is
        bridged with §11 fallback content (duration-capped to the
        next legal :00, or the span end), off-airing only if no
        fallback pool is configured/usable.

    Only the single-feature outcomes (CLEAN_FIT / BREAK_STRETCH) reach
    here; STACK (short-content marathons) keeps the legacy one-block-
    over-span path and never calls this. Returns
    {'decisions': n, 'slots': n, 'last_block_kind': str}.
    """
    from krevon.scheduler_v2.types import (
        BlockKind as _BK,
        ContentBlock as _CB,
        SizingDecision as _SD,
    )

    span_end_dt = block_end(span_start_dt, span_seconds)

    def _start_ok(dt: datetime.datetime, blk_seconds: int) -> bool:
        # Length-gated grid-start rule (LOCKED 2026-05-18 — nothing
        # may start off the grid):
        #   * authored span head: always OK (explicit operator place).
        #   * short content (block ≤ one schedule increment, i.e.
        #     30-min-class) may start on ANY grid boundary — :00 or
        #     :30. `fill` is always increment-aligned (span head is
        #     on the grid; every block/bridge advances by an
        #     increment multiple), so this is always true here.
        #   * a feature/movie (block > one increment) may only start
        #     on the HOUR (minute 0).
        if dt == span_start_dt:
            return True
        if blk_seconds <= increment_seconds:
            return True
        return dt.minute == 0 and dt.second == 0 and dt.microsecond == 0

    def _next_top_of_hour(dt: datetime.datetime) -> datetime.datetime:
        if dt.minute == 0 and dt.second == 0 and dt.microsecond == 0:
            nxt = dt + datetime.timedelta(hours=1)
        else:
            nxt = (dt + datetime.timedelta(hours=1)).replace(
                minute=0, second=0, microsecond=0,
            )
        return nxt

    def _pick_single(max_secs: int, used: set):
        """LRU-front pool entry whose rounded block fits max_secs and
        hasn't already been placed in THIS span. Returns
        (SizingDecision, CatalogEntry) or (None, None).

        No repeat pass: if every distinct pool entry that fits has
        already aired in this span, we return None so the remainder
        is bridged with §11 fallback. Rule (2026-05-18): if another
        movie fits there, use it; if not, fill the remaining time with
        fallback content. Replaying the same
        movie within one marathon to dodge fallback is worse than
        fallback's own variety.

        Bumps in-memory `count` on the chosen entry so the persistent
        LRU rotation advances across regens."""
        for ce in candidate_pool:
            rp = getattr(ce, "realpath", None)
            if rp is None or rp in used:
                continue
            dur = int(getattr(ce, "duration", 0) or 0)
            if dur <= 0:
                continue
            blk = _round_block_seconds(
                dur, min_commercial_floor_seconds, increment_seconds,
            )
            if blk <= max_secs:
                try:
                    ce.count = int(getattr(ce, "count", 0) or 0) + 1
                except Exception:
                    pass
                cb = _CB(
                    realpath=rp,
                    title=getattr(ce, "title", "") or "",
                    duration_seconds=dur,
                    sequence_name=None,
                    sequence_tag=None,
                    sequence_ep_index=None,
                )
                sd = _SD(
                    kind=_BK.CONTENT,
                    content_blocks=(cb,),
                    total_content_seconds=dur,
                    pad_seconds_per_show=max(blk - dur, 0),
                    rationale=(
                        "span_fill clean_fit "
                        f"dur={dur}s block={blk}s"
                    ),
                    triggered_break_stretch=False,
                )
                return sd, ce
        return None, None

    fill = span_start_dt
    remaining = int(span_seconds)
    used_paths: set = set()
    pending = first_sizing
    pending_decision_id = first_decision_id
    decisions = 0
    slots = 0
    last_kind = (
        first_sizing.kind.value if first_sizing is not None else "offair"
    )
    guard = 0

    while remaining > 0 and guard < 1000:
        guard += 1

        if pending is None:
            pending, _ = _pick_single(remaining, used_paths)
            pending_decision_id = None  # fresh pick needs its own row

        placed = False
        if pending is not None:
            cb0 = pending.content_blocks[0]
            blk = _round_block_seconds(
                cb0.duration_seconds,
                min_commercial_floor_seconds,
                increment_seconds,
            )
            if blk <= remaining and _start_ok(fill, blk):
                did = pending_decision_id
                if did is None:
                    did = _persist_decision(
                        cur, station_name, fill, pending,
                    )
                    decisions += 1
                _persist_sizing_block(
                    cur, station_name, fill, blk,
                    pending, did, catalog=catalog,
                )
                last_kind = pending.kind.value
                used_paths.add(cb0.realpath)
                fill += datetime.timedelta(seconds=blk)
                remaining -= blk
                pending = None
                pending_decision_id = None
                slots += 1
                placed = True
            elif blk > remaining:
                # Even rounded, the waiting feature can't fit the rest
                # of the span — stop placing features, fallback the
                # remainder below.
                pending = None
                pending_decision_id = None
        if placed:
            continue

        # No content placed this turn → bridge with §11 fallback.
        if pending is not None and not _start_ok(fill, blk):
            # A feature is ready but the cursor is on an illegal :30
            # (only movies hit this — short content is grid-legal
            # anywhere) — bridge to the next :00, then retry there.
            bridge_end = min(_next_top_of_hour(fill), span_end_dt)
        else:
            # Nothing in the pool fits the remaining span — fallback
            # fills all the way to the span end.
            bridge_end = span_end_dt

        bridge_secs = int((bridge_end - fill).total_seconds())
        if bridge_secs <= 0:
            bridge_end = span_end_dt
            bridge_secs = remaining

        resume = None
        try:
            resume = _phase6a_try_fill_gap_with_fallback(
                cur=cur,
                station_name=station_name,
                station_conf=station_conf,
                server_conf=server_conf,
                slot_dt=fill,
                end_dt_window=end_dt,
                slot_seconds=increment_seconds,
                catalog=catalog,
                in_flight_picks=in_flight_picks,
                prog_io=prog_io,
                explicit_gap_end=bridge_end,
            )
        except Exception as exc:
            import logging as _lm
            _lm.getLogger("krevon.scheduler_v2").warning(
                "span-fill fallback bridge failed at %s: %s", fill, exc,
            )
            resume = None

        if resume is None or resume <= fill:
            _persist_offair_block(
                cur, station_name, fill, bridge_secs,
            )
            last_kind = "offair"
            slots += 1
        else:
            last_kind = BlockKind.CONTENT.value
            slots += 1
            if resume < bridge_end:
                _persist_offair_block(
                    cur, station_name, resume,
                    int((bridge_end - resume).total_seconds()),
                )
        fill = bridge_end
        remaining = int((span_end_dt - fill).total_seconds())

    return {
        "decisions": decisions,
        "slots": slots,
        "last_block_kind": last_kind,
    }


def _advance_cursor(
    *,
    in_memory_cursors: dict,
    cursor_key: tuple,
    prev_cursor,
    consumed: int,
    station_name: str,
    seq_name: str,
    tag_path: str,
):
    """Advance an in-memory cursor by `consumed` episodes, wrapping
    at sequence length. Looks up the sequence to determine length.
    """
    from krevon.sequence_io import SequenceIO
    full_seq = SequenceIO().get_sequence(
        station_name=station_name,
        sequence_name=seq_name,
        tag_path=tag_path,
    )
    if not (full_seq and full_seq.episodes):
        return
    n = len(full_seq.episodes)
    base = (
        prev_cursor
        if prev_cursor is not None
        else full_seq.current_index
    )
    in_memory_cursors[cursor_key] = (base + consumed) % n


def _set_cursor_to(
    *,
    in_memory_cursors: dict,
    cursor_key: tuple,
    new_cursor: int,
    station_name: str,
    seq_name: str,
    tag_path: str,
):
    """Set the in-memory cursor to a specific position, wrapping at
    sequence length.

    Diagnosed 2026-05-07: when a sequence has entries whose realpaths
    no longer exist in library_entries (broken sequence_entries —
    common after media rescan), `read_sequence_episodes` silently
    skips them. The picker then receives a list whose entry [0] has
    `sequence_ep_index` > prev_cursor. Advancing the cursor by
    `consumed=1` from prev_cursor would land on the SAME entry we
    just picked, since the next index is filtered. We need to set
    cursor = picked_last_index + 1 so subsequent iterations skip
    past what was already played.
    """
    from krevon.sequence_io import SequenceIO
    full_seq = SequenceIO().get_sequence(
        station_name=station_name,
        sequence_name=seq_name,
        tag_path=tag_path,
    )
    if not (full_seq and full_seq.episodes):
        return
    n = len(full_seq.episodes)
    in_memory_cursors[cursor_key] = new_cursor % n


def _build_forward_slots(
    *,
    cur,
    station_conf: dict,
    station_name: str,
    starting_after_dt: datetime.datetime,
    slot_seconds: int,
    in_memory_cursors: dict,
    cancelled_slot_times: set,
    sc: StationConfig,
    max_lookahead: int = 4,
    overrides_cache: Optional[list] = None,
) -> list[FutureSlot]:
    """Look ahead up to `max_lookahead` slots from `starting_after_dt`
    and return what would normally air in each. Used by the
    overrun resolver to evaluate bleed/cancel options.

    For each forward slot:
      - signoff cell → FutureSlot(None, 0) (cancellable for cost 0)
      - sequence cell → peek next ep, FutureSlot with content +
        pad_budget = slot_seconds - ep.duration
      - already-cancelled (in cancelled_slot_times) → skip
        (shouldn't be in lookahead from a fresh resolution call)
    """
    out: list[FutureSlot] = []
    # advance_local_naive: lookahead labels feed cancelled_slot_times
    # membership + cell lookups, so they must match the main loop's
    # DST-aware cursor labels.
    dt = advance_local_naive(starting_after_dt, slot_seconds)
    for _ in range(max_lookahead):
        if dt in cancelled_slot_times:
            dt = advance_local_naive(dt, slot_seconds)
            continue
        # _hour_cell_at handles cell-keyed ("HH:MM") grids with legacy
        # hour-key fallback. The old direct str(hour) read returned {}
        # for every cell on a modern grid, making every forward slot
        # look EMPTY — compute_cancel_cost then priced cancelling it at
        # 0.0, so overruns silently displaced authored programming.
        hour_cell = _hour_cell_at(station_conf, dt)

        if overrides_cache and _match_override_in_memory(
                overrides_cache, dt, slot_seconds // 60):
            # An override airs here on time (2026-05-04) — an
            # overrun may not cancel it. It used to, silently.
            out.append(FutureSlot(
                expected_content=None,
                pad_budget_seconds=0,
                is_protected=True,
            ))
        elif hour_cell.get("event") == "signoff":
            out.append(FutureSlot(
                expected_content=None,
                pad_budget_seconds=0,
                is_protected=False,
                is_flagship=False,
            ))
        elif hour_cell.get("sequence") and hour_cell.get("tags"):
            seq_name = hour_cell["sequence"]
            tag_path = hour_cell["tags"]
            # in_memory_cursors is keyed by NAME (main loop coerces);
            # the raw cell value is a UUID post-Phase-3.5 — an uncoerced
            # key always missed, peeking the stale DB cursor instead.
            cursor_key = (seq_name, _cursor_tag_name(tag_path))
            in_memory_cursor = in_memory_cursors.get(cursor_key)
            eps = read_sequence_episodes(
                station_name=station_name,
                sequence_name=seq_name,
                tag_path=tag_path,
                in_memory_cursor=in_memory_cursor,
                max_count=1,
            )
            if eps:
                ep = eps[0]
                pad = max(slot_seconds - ep.duration_seconds, 0)
                # Q5 protection check: if this ep's realpath matches
                # the sequence's protected_realpath, mark protected
                protected = _is_episode_protected(
                    cur=cur,
                    station_name=station_name,
                    seq_name=seq_name,
                    tag_path=tag_path,
                    ep_realpath=ep.realpath,
                )
                out.append(FutureSlot(
                    expected_content=ep,
                    pad_budget_seconds=pad,
                    is_protected=protected,
                    is_flagship=sc.is_flagship(tag_path),
                ))
            else:
                # Empty sequence — same as signoff for our purposes
                out.append(FutureSlot(
                    expected_content=None,
                    pad_budget_seconds=0,
                ))
        else:
            # Tag-only or unknown — bail with no info, treat as
            # uncancellable (effectively protected for now)
            out.append(FutureSlot(
                expected_content=None,
                pad_budget_seconds=0,
                is_protected=True,
            ))
        dt = advance_local_naive(dt, slot_seconds)
    return out


def _build_prev_slot(
    *,
    cur,
    station_conf: dict,
    station_name: str,
    prev_slot_dt: datetime.datetime,
    slot_seconds: int,
    last_persisted_slot: Optional[dict],
    sc: StationConfig,
    now: datetime.datetime,
    start_dt: datetime.datetime,
) -> Optional[FutureSlot]:
    """Build a FutureSlot view of the slot immediately before the
    overrun slot, for backward-absorption evaluation.

    Returns None if:
      - prev_slot_dt is at-or-before now (Q9 already-aired guard)
      - prev_slot_dt is before this regen window (don't reach back
        into territory we don't own)
      - station has allow_backward_absorption=False (caller checks
        this too, but defensive)
      - last_persisted_slot is None (no prev slot in this run)
    """
    if not sc.allow_backward_absorption:
        return None
    # Q9: prev slot must be in the future (or currently airing IS
    # also locked — strictly future)
    end_of_prev = prev_slot_dt + datetime.timedelta(seconds=slot_seconds)
    if end_of_prev <= now:
        return None
    if prev_slot_dt < start_dt:
        # We didn't generate prev slot in this regen run; don't
        # reach back outside our window
        return None
    if last_persisted_slot is None:
        return None
    if last_persisted_slot.get("slot_dt") != prev_slot_dt:
        # State drift (cancelled-slot skip etc.) — refuse to
        # reach back if our breadcrumb doesn't match
        return None

    # Inspect prev_slot_dt's cell to decide its content view.
    # _hour_cell_at: cell-keyed grids ("HH:MM") with legacy fallback —
    # the old str(hour) read returned {} on modern grids, which made
    # backward absorption silently dead (fell through to "refuse").
    hour_cell = _hour_cell_at(station_conf, prev_slot_dt)

    if hour_cell.get("event") == "signoff":
        # Cancellable for cost 0 (no show to lose)
        return FutureSlot(
            expected_content=None,
            pad_budget_seconds=0,
            is_protected=False,
            is_flagship=False,
        )

    if hour_cell.get("sequence") and hour_cell.get("tags"):
        # Need the SAME ep we already persisted there — peek with
        # cursor_before so we get the actual content that aired.
        seq_name = hour_cell["sequence"]
        tag_path = hour_cell["tags"]
        # Use last_persisted_slot's cursor_before for accurate peek
        eps = read_sequence_episodes(
            station_name=station_name,
            sequence_name=seq_name,
            tag_path=tag_path,
            in_memory_cursor=last_persisted_slot.get("cursor_before"),
            max_count=1,
        )
        if eps:
            ep = eps[0]
            pad = max(slot_seconds - ep.duration_seconds, 0)
            protected = _is_episode_protected(
                cur=cur,
                station_name=station_name,
                seq_name=seq_name,
                tag_path=tag_path,
                ep_realpath=ep.realpath,
            )
            return FutureSlot(
                expected_content=ep,
                pad_budget_seconds=pad,
                is_protected=protected,
                is_flagship=sc.is_flagship(tag_path),
            )

    # Unknown / tag-only / empty — refuse backward absorb
    return None


def _mark_protections_for_cancelled_slots(
    *,
    station_conf: dict,
    station_name: str,
    cancelled_slot_dts: list,
    in_memory_cursors: dict,
    cur,
):
    """For each cancelled slot, look up the sequence that would have
    aired there + the realpath of the next-up episode, and mark it
    as Q5-protected. Also writes a PROTECTION_SET audit row.

    Called after the resolver chooses a path that cancels slots, so
    on the next regen those slots' expected eps cost ∞ and can't be
    cancelled again.
    """
    import json as _json
    from krevon.scheduler_v2.types import DecisionKind as _DK

    for cancelled_dt in cancelled_slot_dts:
        # Cell-keyed lookup + NAME-keyed cursor (see _build_forward_slots
        # / _cursor_tag_name): the old str(hour) read returned {} on
        # modern grids, so cancelled slots' next-up episodes never got
        # Q5-protected — the next regen could cancel them again.
        hour_cell = _hour_cell_at(station_conf, cancelled_dt)
        if not (hour_cell.get("sequence") and hour_cell.get("tags")):
            continue
        seq_name = hour_cell["sequence"]
        tag_path = hour_cell["tags"]
        cursor_key = (seq_name, _cursor_tag_name(tag_path))
        in_memory_cursor = in_memory_cursors.get(cursor_key)
        eps = read_sequence_episodes(
            station_name=station_name,
            sequence_name=seq_name,
            tag_path=tag_path,
            in_memory_cursor=in_memory_cursor,
            max_count=1,
        )
        if not eps:
            continue
        ep = eps[0]
        _mark_episode_protected(
            cur=cur,
            station_name=station_name,
            seq_name=seq_name,
            tag_path=tag_path,
            ep_realpath=ep.realpath,
        )
        cur.execute(
            """
            INSERT INTO schedule_decisions
                (station, slot_start, decision_kind, rationale, details_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                station_name,
                cancelled_dt,
                _DK.PROTECTION_SET.value,
                f"flagged {seq_name} ep at realpath={ep.realpath} "
                f"as cancellation-protected for next regen",
                _json.dumps({
                    "sequence_name": seq_name,
                    "tag_path": tag_path,
                    "realpath": ep.realpath,
                }),
            ),
        )


def _is_episode_protected(
    *,
    cur,  # use existing cursor
    station_name: str,
    seq_name: str,
    tag_path: str,
    ep_realpath: str,
) -> bool:
    """Q5 lock — check if this realpath is currently protected
    for the given sequence (cancelled in a prior generation)."""
    # Phase 3.5 UUID-tolerance: callers pass `tag_path` from
    # day_block.tags (UUIDs post-Phase-3.5) but named_sequence.tag_path
    # stores the legacy NAME by design. Coerce before query.
    from krevon.sequence_io import _coerce_tag_to_name
    tag_path = _coerce_tag_to_name(tag_path)
    cur.execute(
        "SELECT cancellation_protected_realpath FROM named_sequence "
        "WHERE station = ? AND sequence_name = ? AND tag_path = ?",
        (station_name, seq_name, tag_path),
    )
    row = cur.fetchone()
    if row is None or not row[0]:
        return False
    return row[0] == ep_realpath


def _mark_episode_protected(
    *,
    cur,  # use existing cursor to avoid nested-connection lock
    station_name: str,
    seq_name: str,
    tag_path: str,
    ep_realpath: str,
):
    """Q5 mark: when the resolver cancels an episode, flag it as
    protected so the next regen pass cancels something else
    instead. Protection clears when the episode actually airs.

    Uses the generator's existing cursor to stay within its
    transaction (avoids 'database is locked' from a parallel
    connection).
    """
    # Phase 3.5 UUID-tolerance: see _is_episode_protected.
    from krevon.sequence_io import _coerce_tag_to_name
    tag_path = _coerce_tag_to_name(tag_path)
    cur.execute(
        "UPDATE named_sequence "
        "SET cancellation_protected_realpath = ? "
        "WHERE station = ? AND sequence_name = ? AND tag_path = ?",
        (ep_realpath, station_name, seq_name, tag_path),
    )


def _clear_protection_if_aired(
    *,
    cur,  # use existing cursor
    station_name: str,
    seq_name: str,
    tag_path: str,
    aired_realpath: str,
):
    """Q5 clear: when a previously-protected episode actually
    airs, clear its protection so future schedules can again
    cancel it if needed."""
    # Phase 3.5 UUID-tolerance: see _is_episode_protected.
    from krevon.sequence_io import _coerce_tag_to_name
    tag_path = _coerce_tag_to_name(tag_path)
    cur.execute(
        "SELECT cancellation_protected_realpath FROM named_sequence "
        "WHERE station = ? AND sequence_name = ? AND tag_path = ?",
        (station_name, seq_name, tag_path),
    )
    row = cur.fetchone()
    if row is None or not row[0]:
        return
    if row[0] == aired_realpath:
        cur.execute(
            "UPDATE named_sequence "
            "SET cancellation_protected_realpath = NULL "
            "WHERE station = ? AND sequence_name = ? AND tag_path = ?",
            (station_name, seq_name, tag_path),
        )


def _snapshot_existing_sequence_assignments(
    *,
    station_name: str,
    window_start: datetime.datetime,
    window_end: datetime.datetime,
) -> dict:
    """Snapshot the sequence-keyed feature realpath at each slot in
    [window_start, window_end). Returns:
        dict[(slot_iso_string, seq_name, tag_path)] = realpath

    The CONTRACT this implements (2026-05-08):
      Wipe + regen on a station with sequences must produce
      LITERALLY THE SAME sequence content. Operators authored the
      schedule slot-by-slot; the cursor's job is bookkeeping for
      what's aired, not driving regen. Once a sequence-keyed block
      has been committed at slot T with episode E, any regen that
      includes slot T re-emits episode E for that slot — even if
      the cursor has moved.

    Caller (generate_range_v2) calls this BEFORE the wipe DELETE
    runs, so the snapshot captures exactly what was on disk going
    in. After the wipe, the slot loop consults the snapshot when
    filling sequence cells; if the snapshot has an entry for
    (slot_dt, seq, tag), the cursor is forced to that ep's index
    before read_sequence_episodes runs, so decide_sizing receives
    the same input as the original gen and produces the same eps.

    Reads plan_json[0].path because that's where the resolved
    feature lives. Multi-ep stack blocks have all eps in plan_json
    in order — first one anchors the cursor, the rest follow
    naturally from decide_sizing's deterministic stack pick.
    """
    import json as _json
    from krevon.liquid_io import LiquidIO
    from krevon.db_util import connect_db

    out: dict = {}
    try:
        with connect_db(LiquidIO().db_path) as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT start_time, plan_json, sequence_key "
                "FROM liquid_blocks "
                "WHERE station = ? AND sequence_key IS NOT NULL "
                "AND start_time >= ? AND start_time < ?",
                (station_name, window_start, window_end),
            )
            rows = cur.fetchall()
            # Also fold in any shadow rows that survived a recent
            # Reset for this station + window. Shadow is the post-
            # Reset survivor of the 2026-05-08 contract: a
            # Reset → Add Time flow has the shadow standing in for
            # the just-deleted blocks so the regen reproduces the
            # same sequence content. Shadow rows take precedence
            # over plan_json reads for the same (slot, seq, tag) key
            # — the shadow is the operator's canonical "what was
            # there." Consumed rows are deleted after the regen
            # finishes (see consumer in generate_range_v2).
            shadow_rows = cur.execute(
                "SELECT start_time, sequence_name, tag_path, feature_realpath "
                "FROM liquid_blocks_shadow "
                "WHERE station = ? AND start_time >= ? AND start_time < ?",
                (station_name, window_start, window_end),
            ).fetchall()
            cur.close()
    except Exception as e:
        import logging as _lm
        _lm.getLogger("krevon.scheduler_v2").debug(
            "snapshot_sequence_assignments query failed: %s", e,
        )
        return out

    # Shadow first: more recent operator-canonical state. Live
    # liquid_blocks rows fill in any (slot, seq, tag) the shadow
    # didn't cover (e.g. extends into a window beyond the shadow's
    # captured range).
    for start_iso, seq_name, tag_path, rp in shadow_rows:
        if not (start_iso and seq_name and tag_path and rp):
            continue
        out[(start_iso, seq_name, tag_path)] = rp

    for start_iso, pj, sk_raw in rows:
        if not pj or not sk_raw:
            continue
        try:
            plan = _json.loads(pj)
            sk = _json.loads(sk_raw) if isinstance(sk_raw, str) else sk_raw
        except Exception:
            continue
        if not isinstance(plan, list) or not plan:
            continue
        if not isinstance(sk, dict):
            continue
        seq_name = sk.get("sequence_name")
        tag_path = sk.get("tag_path")
        if not (seq_name and tag_path):
            continue
        # Find first feature-content entry in the plan (skip bumps,
        # commercials). plan entries are dicts with content_type.
        feature_path = None
        for entry in plan:
            if not isinstance(entry, dict):
                continue
            if entry.get("content_type") == "feature":
                feature_path = entry.get("path")
                break
        if not feature_path:
            # Fallback: use plan[0].path if no explicit feature found.
            if isinstance(plan[0], dict):
                feature_path = plan[0].get("path")
        if not feature_path:
            continue
        # Stored as built (library retire/rename rewrites it by prefix);
        # the episode lookup below matches it through media_path.file_key.
        rp = local_path(feature_path)
        # Don't overwrite a shadow entry — shadow takes precedence.
        out.setdefault((start_iso, seq_name, tag_path), rp)
    return out


def _sequence_run_anchors(*, station_name: str, snapshot: dict,
                          cache: dict) -> dict:
    """{(seq_name, tag NAME): index of the EARLIEST episode the old
    schedule had for that sequence in this window} — where the regen's
    run of each sequence starts. Episodes no longer in the sequence
    are passed over (the next scheduled one anchors)."""
    firsts: dict = {}
    for (start_iso, seq_name, tag_path), rp in sorted(snapshot.items()):
        key = (seq_name, _cursor_tag_name(tag_path))
        if key in firsts:
            continue
        idx = _seq_idx_for_realpath(station_name=station_name,
                                    seq_name=seq_name, tag_path=tag_path,
                                    realpath=rp, cache=cache)
        if idx is not None:
            firsts[key] = idx
    return firsts


def _seq_idx_for_realpath(
    station_name: str,
    seq_name: str,
    tag_path: str,
    realpath: str,
    cache: dict,
) -> "int | None":
    """Return the sequence_index for `realpath` in the named sequence,
    or None if not found. `cache` is a dict[(seq_name, tag_path)] →
    {fpath: idx} populated lazily so repeated lookups for the same
    sequence don't re-fetch."""
    cache_key = (seq_name, tag_path)
    if cache_key not in cache:
        from krevon.sequence_io import SequenceIO
        seq = SequenceIO().get_sequence(station_name, seq_name, tag_path)
        if seq is None or not seq.episodes:
            cache[cache_key] = {}
        else:
            # Each episode by its stored path and by media_path.file_key
            # (real path, case-folded where the file system ignores case):
            # a path built from library_roots through a link, a mapped
            # drive or another case still finds it (review 2026-12-04).
            by_path = {}
            for i, ep in enumerate(seq.episodes):
                by_path.setdefault(ep.fpath, i)
                by_path.setdefault(file_key(ep.fpath), i)
            cache[cache_key] = by_path
    found = cache[cache_key]
    idx = found.get(realpath)
    return idx if idx is not None else found.get(file_key(realpath))


def _dst_fallback_resume(cur, station_name: str,
                         start_dt: datetime.datetime,
                         slot_dt: datetime.datetime,
                         prev_dt: datetime.datetime,
                         cell_seconds: int,
                         end_dt: "datetime.datetime | None" = None,
                         ) -> datetime.datetime:
    """The first cell at or after the naive time this pass has already
    scheduled up to (a block that began before the repeated hour may
    run past it), walking the DST-aware cursor so it stays real.

    Only this pass's window counts (start_time < end_dt): blocks that
    already sit beyond it (an extend keeps the schedule after its
    window) would otherwise push the frontier past end_dt, and the rest
    of the window after the repeated hour was left empty."""
    frontier = prev_dt + datetime.timedelta(seconds=1)
    try:
        if end_dt is not None:
            row = cur.execute(
                "SELECT MAX(end_time) FROM liquid_blocks WHERE station = ? "
                "AND start_time >= ? AND start_time < ?",
                (station_name, start_dt, end_dt)).fetchone()
        else:
            row = cur.execute(
                "SELECT MAX(end_time) FROM liquid_blocks WHERE station = ? "
                "AND start_time >= ?", (station_name, start_dt)).fetchone()
        if row and row[0]:
            end = (datetime.datetime.fromisoformat(row[0])
                   if isinstance(row[0], str) else row[0])
            frontier = max(frontier, end)
    except Exception:  # noqa: BLE001
        pass
    import logging as _lm
    _lm.getLogger("krevon.scheduler_v2").info(
        "%s: clocks fell back at %s — the repeated hour replays; "
        "scheduling resumes at %s", station_name, slot_dt, frontier)
    while slot_dt < frontier:
        slot_dt = advance_local_naive(slot_dt, cell_seconds)
    return slot_dt


def _seed_cursors_from_existing_blocks_v2(
    *,
    station_name: str,
    window_start: datetime.datetime,
) -> dict:
    """Walk every sequence-keyed liquid_block at this station whose
    start_time is BEFORE window_start, and return an
    `in_memory_cursors` dict where each key=(seq_name, tag_path) maps
    to "max episode_index already committed for this seq before the
    window" + 1. Idempotent (uses max()), tolerant of missing data
    (skips blocks that don't resolve to a sequence position).

    Mirror of V1's LiquidSchedule._seed_cursors_from_existing_blocks.
    Without this, V2's `generate_range_v2` seeds every sequence from
    the DB's `current_index` regardless of what's already in the
    schedule:

      * Extend (replace_existing=False) duplicates eps already in
        existing future blocks
      * Wipe+regen during an in-progress block seeds from a current_
        index that may have been over-advanced and shifts the
        in-progress block's content (the prod-bite that hit Crime
        TV 2026-05-08).

    The walk is keyed on `start_time < window_start`, so committed
    blocks INSIDE the regen window (the ones replace_existing=True
    is about to delete, or that extend's window doesn't touch) are
    correctly NOT considered. Only PRIOR blocks anchor the seed.
    """
    import json as _json
    from krevon.liquid_io import LiquidIO
    from krevon.sequence_io import SequenceIO
    from krevon.db_util import connect_db

    out: dict = {}
    sio = SequenceIO()
    seq_ep_idx_cache: dict = {}  # (seq_name, tag) -> {fpath: idx}

    try:
        with connect_db(LiquidIO().db_path) as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT content_json, sequence_key FROM liquid_blocks "
                "WHERE station = ? AND sequence_key IS NOT NULL "
                "AND start_time < ? ORDER BY start_time",
                (station_name, window_start),
            )
            rows = cur.fetchall()
            cur.close()
    except Exception as e:
        import logging as _lm
        _lm.getLogger("krevon.scheduler_v2").debug(
            "seed_cursors: liquid_blocks query failed: %s", e,
        )
        return out

    if not rows:
        return out

    # Resolve dbids → realpaths in one batch query.
    all_dbids: set = set()
    parsed_rows = []
    for content_json, sk_raw in rows:
        try:
            sk = _json.loads(sk_raw) if isinstance(sk_raw, str) else sk_raw
        except Exception:
            continue
        if not isinstance(sk, dict):
            continue
        try:
            dbids = (_json.loads(content_json)
                     if isinstance(content_json, str) else content_json)
        except Exception:
            continue
        # The LAST episode of a stacked block is the one the sequence
        # reached: seeding from dbids[0] made an extend after [E5, E6]
        # start at E6 again (wide review 2026-10-01; the rule path and
        # the credit agent already use the last).
        if isinstance(dbids, list):
            dbid = dbids[-1] if dbids else None
        else:
            dbid = dbids
        if dbid is None:
            continue
        try:
            dbid_int = int(dbid)
        except (TypeError, ValueError):
            continue
        all_dbids.add(dbid_int)
        parsed_rows.append((sk, dbid_int))

    if not all_dbids:
        return out

    # Batch lookup realpaths from library_entries.
    realpath_by_dbid: dict = {}
    try:
        with connect_db(LiquidIO().db_path) as conn:
            cur = conn.cursor()
            placeholders = ",".join("?" * len(all_dbids))
            cur.execute(
                f"SELECT id, realpath FROM library_entries "
                f"WHERE id IN ({placeholders})",
                tuple(all_dbids),
            )
            for r in cur.fetchall():
                realpath_by_dbid[r[0]] = r[1]
            cur.close()
    except Exception as e:
        import logging as _lm
        _lm.getLogger("krevon.scheduler_v2").debug(
            "seed_cursors: library_entries lookup failed: %s", e,
        )
        return out

    # Walk every prior block, find its sequence_index, bump cursor.
    from krevon.tag_resolver import is_uuid as _is_uuid_seed, to_name as _to_name_seed
    for sk, dbid_int in parsed_rows:
        seq_name = sk.get("sequence_name")
        tag_path = sk.get("tag_path")
        if not (seq_name and tag_path):
            continue
        # Phase 3.5 follow-up (2026-06-04): the generation loop looks up
        # this seed by RESOLVED NAME (cursor_tag_path, line ~1279), but
        # blocks baked before the migration store tag_path as a global_
        # tags UUID here. Without resolving, the seed key (seq_name, UUID)
        # never matches the lookup key (seq_name, NAME) — the seed is
        # silently dropped and the sequence falls back to current_index on
        # every extend/regen (the "sequences ignored / reset to ep 1"
        # bug). Normalize to NAME so an extend continues from where the
        # baked schedule actually ends. (get_sequence resolves internally
        # too, so passing NAME below is also correct.)
        if _is_uuid_seed(tag_path):
            _resolved_seed = _to_name_seed(tag_path)
            if _resolved_seed:
                tag_path = _resolved_seed
        rp = realpath_by_dbid.get(dbid_int)
        if not rp:
            continue
        cache_key = (seq_name, tag_path)
        if cache_key not in seq_ep_idx_cache:
            seq = sio.get_sequence(station_name, seq_name, tag_path)
            if seq is None or not seq.episodes:
                seq_ep_idx_cache[cache_key] = {}
                continue
            seq_ep_idx_cache[cache_key] = {
                ep.fpath: i for i, ep in enumerate(seq.episodes)
            }
        idx = seq_ep_idx_cache[cache_key].get(rp)
        if idx is None:
            continue
        # Cursor sits at "next-to-pick" → idx + 1, modulo n
        n = len(seq_ep_idx_cache[cache_key])
        next_idx = (idx + 1) % n if n else 0
        # parsed_rows is walked in start_time order, so the LAST prior
        # block for this sequence is authoritative — overwrite
        # (most-recent wins). The old `next_idx > prev` numeric-max kept
        # a stale HIGH index when the sequence WRAPPED before
        # window_start (… → n-1 → 0 → 1), seeding extend/regen from the
        # wrong cursor and duplicating/skipping episodes. (Review pass 2, #9.)
        out[cache_key] = next_idx

    return out


def _load_recent_override_picks_lru(
    cur,
    station_name: str,
    around_dt: datetime.datetime,
    days_window: int,
) -> dict:
    """Return dict[path, datetime] mapping each catalog path picked by
    a committed override OR Phase 6a fallback-pool block at
    `station_name` within `days_window` days of `around_dt` to its
    block start_time. Used to seed pick_for_slot's recent_picks LRU
    map so re-runs of generation AND generations that overlap an
    existing schedule range respect prior commits — paths picked
    recently sort to the back of the pool naturally.

    Pre-2026-05-13 this filtered `override_id IS NOT NULL`, which
    correctly captured override picks but missed fallback-pool picks
    (those land with `override_id=NULL` and only a `schedule_decisions`
    row with `decision_kind='fallback_pool_pick'` to identify them).
    Result: a window regened twice before its content actually aired
    started picking the same fallback content again because the LRU
    history was empty. The decision_id-join here restores fallback
    rotation on back-to-back regens. (Code review 2026-05-13 P1 #56.)

    Reads plan_json[0].path from each matching block — that's where
    the override's resolved feature is recorded; content_json holds
    a catalog dbid which would require a join. plan_json is right
    there in the row.
    """
    from datetime import timedelta as _td
    import json as _json
    lo = (around_dt - _td(days=days_window)).strftime("%Y-%m-%d %H:%M:%S")
    hi = (around_dt + _td(days=days_window)).strftime("%Y-%m-%d %H:%M:%S")
    cur.execute(
        "SELECT lb.plan_json, lb.start_time FROM liquid_blocks lb "
        " LEFT JOIN schedule_decisions sd ON sd.id = lb.decision_id "
        " WHERE lb.station = ? "
        "   AND ( lb.override_id IS NOT NULL "
        "         OR sd.decision_kind = 'fallback_pool_pick' ) "
        "   AND lb.start_time >= ? AND lb.start_time <= ?",
        (station_name, lo, hi),
    )
    out: dict = {}
    for (pj, start_str) in cur.fetchall():
        if not pj or not start_str:
            continue
        try:
            plan = _json.loads(pj)
            block_dt = datetime.datetime.fromisoformat(start_str)
        except Exception:
            continue
        if isinstance(plan, list) and plan and isinstance(plan[0], dict):
            p = plan[0].get("path")
            if p:
                # Keep the latest commit per path.
                prev = out.get(p)
                if prev is None or block_dt > prev:
                    out[p] = block_dt
    return out


_DOW_NAMES_SCHED = (
    "monday", "tuesday", "wednesday", "thursday",
    "friday", "saturday", "sunday",
)


def _match_override_in_memory(
    overrides: list,
    when: datetime.datetime,
    tolerance_minutes: int = 0,
) -> list:
    """In-memory mirror of ProgrammingIO.find_overrides_starting_at.

    Filters a pre-loaded list of enabled overrides down to those that
    apply at `when`. Used by the scheduler hot loop (formerly hit the
    DB once per slot — see list_enabled_overrides docstring).

    Behavior MUST match the SQL in find_overrides_starting_at + its
    annual MM-DD post-filter. If the SQL changes, change this too.
    """
    if not overrides:
        return []
    date_iso = when.date().isoformat()
    today_md = when.strftime("%m-%d")
    dow_str = _DOW_NAMES_SCHED[when.weekday()]
    when_hhmm = when.strftime("%H:%M")
    if tolerance_minutes > 0:
        upper_dt = when + datetime.timedelta(minutes=tolerance_minutes)
        if upper_dt.date() != when.date():
            upper_hhmm = "23:59"
        else:
            upper_hhmm = upper_dt.strftime("%H:%M")
    else:
        upper_hhmm = None

    out = []
    for o in overrides:
        # Day-of-week: NULL means daily, else exact match. Mirror
        # the SQL `IS NULL OR day_of_week = ?` exactly — an empty
        # string is NOT treated as "any day" (SQL wouldn't match it
        # against any specific dow either). UI never inserts empty
        # strings; defensive in case of manual DB edits.
        ow_dow = o.get("day_of_week")
        if ow_dow is not None and ow_dow != dow_str:
            continue
        # HH:MM match (with optional tolerance window).
        ot = o.get("start_time") or ""
        if upper_hhmm is None:
            if ot != when_hhmm:
                continue
        else:
            if not (when_hhmm <= ot < upper_hhmm):
                continue
        # Annual vs. dated active window.
        is_annual = bool(o.get("annual"))
        af = o.get("active_from")
        at = o.get("active_to")
        if is_annual:
            if not af or not at:
                continue
            from_md = af[5:10] if len(af) >= 10 else af
            to_md = at[5:10] if len(at) >= 10 else at
            if from_md <= to_md:
                if not (from_md <= today_md <= to_md):
                    continue
            else:
                # Wraps year boundary
                if not (today_md >= from_md or today_md <= to_md):
                    continue
        else:
            if af and date_iso < af:
                continue
            if at and date_iso > at:
                continue
        out.append(o)
    # Match SQL's ORDER BY (fills last), start_time, id — appointment
    # slot rules + manual overrides outrank day-part fill chunks at
    # the same instant.
    out.sort(key=lambda r: (
        1 if r.get("rule_kind") == "fill" else 0,
        r.get("start_time") or "", r.get("id") or 0,
    ))
    return out


# ----------------------------------------------------------------------
# Phase 6a — fallback content tag (KREVON_OVERRIDES_REDESIGN.md §11
# LOCKED 2026-05-10). When the V2 generator would emit unauthored
# off-air (empty day_block cell, displaced override slot, picker
# exhaustion), it picks from the operator-configured fallback tag
# pool instead. Per-station override > main_config global > nothing
# (legacy off-air). 50/50 pure-random per gap between single-fill
# (one big item) and multi-fill (multiple small items).
# ----------------------------------------------------------------------


def _phase6a_resolve_fallback_tag_id(
    station_conf: dict,
    server_conf: dict,
) -> Optional[str]:
    """Return the fallback global_tag UUID to use for this station,
    or None if neither station-level nor global default is configured.
    Station beats global per the §11 lock."""
    if station_conf:
        sc_fb = station_conf.get("fallback_tag_id")
        if sc_fb:
            return sc_fb
    if server_conf:
        gl_fb = server_conf.get("fallback_tag_id")
        if gl_fb:
            return gl_fb
    return None


def _phase6a_lookahead_gap_end(
    *,
    slot_dt: datetime.datetime,
    end_dt: datetime.datetime,
    station_conf: dict,
    slot_seconds: int,
    overrides_cache: Optional[list] = None,
) -> datetime.datetime:
    """Walk forward from slot_dt until the first authored cell —
    one with `tags`, `sequence`, OR an explicit `event`. The returned
    datetime is where the gap ENDS and the loop should resume. The
    gap covers ``[slot_dt, returned_dt)``.

    "Authored" includes `event=signoff` / `event=offair` / `event=continued`
    because those are operator-explicit. Empty cells and cells the
    generator doesn't recognize are NOT authored and become
    fallback fill targets.

    Capped at end_dt so the gap can't extend past the regen window.
    """
    cur = slot_dt
    while cur < end_dt:
        # A rule or a one-time change that STARTS at a later cell is
        # authored too. The walk only read the station grid, so a
        # fallback run over empty cells swallowed a change placed inside
        # it: the loop resumed past it and the change never aired, with
        # nothing logged (review 2026-10-03). The first cell is the
        # caller's — the main loop already offered it to the overrides.
        if cur > slot_dt and overrides_cache and _match_override_in_memory(
                overrides_cache, cur, slot_seconds // 60):
            break
        cell = _hour_cell_at(station_conf, cur)
        if cell.get("tags") or cell.get("sequence"):
            # Authored content / sequence — gap ends here.
            break
        if cell.get("event"):
            # Phase 6a §11 LOCKED 2026-05-10 (design clarification):
            # ANY operator-authored event (signoff / offair /
            # continued) is authored intent. Fallback does not
            # consume authored off-air. Gap ends here.
            break
        cur += datetime.timedelta(seconds=slot_seconds)
    return cur


def _phase6a_pick_for_fallback_gap(
    *,
    fallback_tag_id: str,
    gap_seconds: int,
    slot_dt: datetime.datetime,
    slot_seconds: int,
    in_flight_picks: dict,
    prog_io,
    station_name: Optional[str] = None,
) -> list:
    """Pick a list of CatalogEntries to fill a gap from the fallback
    pool, applying the §11 LOCKED rules:

      * Hard rule — fallback NEVER displaces later authored content.
        Each picked candidate must fit within the remaining gap; if
        nothing fits, the residual is left for off-air handling.
      * 50/50 pure random per gap between SINGLE mode (one big item)
        and MULTI mode (multiple small items). When the chosen mode
        fails, fall through to the other.
      * LRU repeat tolerance is RELAXED. If no fitting candidate is
        past min_days_between_repeats, the picker still picks the
        most-LRU fitting candidate. Off-air is the last resort, not
        a normal outcome.

    Returns a list of (CatalogEntry, block_seconds) tuples in air
    order. block_seconds is the cell-rounded duration the caller
    should persist for that pick. An empty list means the fallback
    pool produced nothing for this gap (caller falls back to
    off-air for the whole gap).
    """
    # Lazy-import the picker to avoid module-load-time cycles.
    try:
        from krevon.programming.picker import pick_candidates_for_slot
    except Exception:
        return []

    # Pull the full ranked candidate list once.
    ranked = pick_candidates_for_slot(
        tag_name=fallback_tag_id,
        when=slot_dt,
        recent_picks=dict(in_flight_picks or {}),
        prog_io=prog_io,
        station_name=station_name,
    )
    if not ranked:
        return []

    # Filter to candidates with valid duration metadata that fit
    # within the gap (no displacement of later authored content).
    in_gap = [
        c for c in ranked
        if c.duration is not None and 0 < c.duration <= gap_seconds
    ]
    if not in_gap:
        return []

    import random

    def _ceil_to_cell(seconds: float) -> int:
        cells = int(seconds // slot_seconds)
        if (seconds % slot_seconds) > 0:
            cells += 1
        return max(1, cells) * slot_seconds

    use_single = random.random() < 0.5

    def _try_single():
        # Pick ONE item, LRU-front of the eligible candidates.
        # Same picker semantics as the override path uses for
        # tag-pool slot fills: never-picked items sort first;
        # ties break by ledger play_count then path lex order.
        # Each fallback fire on a different cell sees a slightly
        # different LRU-front because the prior pick has shifted
        # to the back of the rank.
        #
        # NO longest-bias. Earlier (d9d2222) this took the LRU-
        # front 10-item prefix and picked the longest in it,
        # under the rationale that the chosen item should "fill
        # most of the gap." But the gap fills naturally regardless:
        # block_seconds rounds up to the next cell boundary, and
        # plan-build pads with commercials/bumps to that boundary.
        # The longest-bias just biased the rotation toward shows
        # whose episodes happen to be a few seconds longer than
        # other shows in the pool — Cheers + Caroline + AbFab
        # ate 226/226 of a 7-day Crime TV regen even though the
        # pool had 18 distinct shows. 2026-05-10: the longest-bias
        # had no justification, so it was dropped.
        chosen = in_gap[0]
        # The hour rule: on the half hour the pool supplies half-hour
        # content when it has any (the loop comes back on the hour for
        # the rest of the gap). An hour-long pick airs at :30 only when
        # the pool has nothing shorter — the alternative is dead air.
        if slot_dt.minute or slot_dt.second:
            chosen = next((c for c in in_gap
                           if c.duration <= HALF_HOUR_CLASS_SECONDS),
                          chosen)
        bs = min(_ceil_to_cell(chosen.duration), gap_seconds)
        return [(chosen, bs)]

    def _try_multi():
        # Fill cell-by-cell with shorter items, in-flight-aware
        # (don't pick the same item twice in this gap).
        out = []
        cur_remaining = gap_seconds
        used = set()
        # Filter to single-cell-or-smaller candidates only.
        small = [
            c for c in in_gap
            if c.duration is not None and c.duration <= slot_seconds
        ]
        if not small:
            return []  # multi mode can't engage; caller may fall back to single
        for candidate in small:
            if cur_remaining < slot_seconds:
                break  # less than 1 cell remaining — let commercials fill
            if candidate.path in used:
                continue
            out.append((candidate, slot_seconds))
            used.add(candidate.path)
            cur_remaining -= slot_seconds
        # If we ran out of unique items but still have gap left,
        # rotate through the same set again — the locked rule:
        # repeat earlier than ideal rather than off-air.
        while cur_remaining >= slot_seconds and small:
            for candidate in small:
                if cur_remaining < slot_seconds:
                    break
                out.append((candidate, slot_seconds))
                cur_remaining -= slot_seconds
            if not out or len(out) > 96:  # safety cap: 48 hours of cells
                break
        return out

    # Attempt the chosen mode first; fall through to the other if it
    # produces nothing.
    if use_single:
        result = _try_single() or _try_multi()
    else:
        result = _try_multi() or _try_single()
    return result


def _phase6a_persist_fallback_block(
    *,
    cur,
    station_name: str,
    start_dt: datetime.datetime,
    block_seconds: int,
    content,  # CatalogEntry
    catalog,
    fallback_tag_id: str,
) -> None:
    """Persist one fallback-pool block to liquid_blocks. Mirrors
    ``_try_apply_override``'s persist path but without override_id
    (since this isn't an override) and uses the resolve_title path
    for the block title.
    """
    end_dt = block_end(start_dt, block_seconds)
    block_min = block_seconds // 60
    content_min = (
        int(content.duration / 60) if content.duration else None
    )

    # Title resolution: use friendly resolved title when available,
    # else fall through to the catalog entry's title.
    try:
        from krevon.programming.title_resolver import resolve_title
        lookup_path = (
            getattr(content, "realpath", None)
            or getattr(content, "path", None)
            or content.title
        )
        title = resolve_title(lookup_path) or content.title
    except Exception:
        title = content.title

    # Audit row first for the decision link.
    cur.execute(
        """
        INSERT INTO schedule_decisions
            (station, slot_start, decision_kind, rationale, details_json)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            station_name,
            start_dt,
            "fallback_pool_pick",
            f"fallback_tag={fallback_tag_id} picked {title} "
            f"({block_min}m block; content={content_min}m)",
            json.dumps({
                "fallback_tag_id": fallback_tag_id,
                "title": title,
                "duration_min": block_min,
                "content_duration_min": content_min,
                "candidate_path": getattr(content, "path", None),
            }),
        ),
    )
    decision_id = cur.lastrowid

    # Build plan_json via the same V1 LiquidBlock pipeline overrides
    # use, so commercial padding works identically.
    plan_json_value = _build_plan_json(
        realpath=content.realpath,
        start_dt=start_dt,
        end_dt=end_dt,
        title=title,
        catalog=catalog,
    )

    # Look up library_entries.id for content_json.
    try:
        from krevon.library_io import LibraryIO
        from krevon.db_util import connect_db as _connect_db
        with _connect_db(LibraryIO().db_path) as lconn:
            lcur = lconn.cursor()
            lcur.execute(
                "SELECT id FROM library_entries WHERE realpath = ?",
                (content.realpath,),
            )
            row = lcur.fetchone()
            lcur.close()
        content_id = row[0] if row else None
    except Exception:
        content_id = None
    content_json = (
        json.dumps(content_id) if content_id is not None else json.dumps([])
    )

    # slot_count is the number of authoring cells this block
    # consumes. Caller has already cell-rounded block_seconds.
    # We use 1800 (30-min cells) as the divisor — the standard
    # schedule_increment. Stations using non-30-min increments
    # would produce skewed slot_count, but slot_count is a
    # metadata hint (used by UI for span display), not a
    # correctness gate, and overrides have the same approximation
    # in their persist path. Acceptable simplification for v1.
    slot_count = max(1, block_seconds // 1800)

    cur.execute(
        """
        INSERT INTO liquid_blocks (
            station, liquid_type, start_time, end_time,
            break_strategy, title, sequence_key, break_info,
            content_json, plan_json, count_credited, override_id,
            block_kind, slot_count, decision_id, last_modified_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(station, start_time) DO UPDATE SET
            liquid_type      = excluded.liquid_type,
            end_time         = excluded.end_time,
            break_strategy   = excluded.break_strategy,
            title            = excluded.title,
            sequence_key     = excluded.sequence_key,
            break_info       = excluded.break_info,
            content_json     = excluded.content_json,
            plan_json        = excluded.plan_json,
            override_id      = excluded.override_id,
            block_kind       = excluded.block_kind,
            slot_count       = excluded.slot_count,
            decision_id      = excluded.decision_id,
            last_modified_at = excluded.last_modified_at
        """,
        (
            station_name,
            "LiquidBlock",
            start_dt,
            end_dt,
            "standard",
            title,
            None,                # sequence_key (fallback isn't a sequence)
            None,                # break_info
            content_json,
            plan_json_value,
            0,                   # count_credited
            None,                # override_id (NOT an override)
            BlockKind.CONTENT.value,
            slot_count,
            decision_id,
            datetime.datetime.now(),
        ),
    )


def _phase6a_try_fill_gap_with_fallback(
    *,
    cur,
    station_name: str,
    station_conf: dict,
    server_conf: dict,
    slot_dt: datetime.datetime,
    end_dt_window: datetime.datetime,
    slot_seconds: int,
    catalog,
    in_flight_picks: Optional[dict] = None,
    prog_io=None,
    explicit_gap_end: Optional[datetime.datetime] = None,
    overrides_cache: Optional[list] = None,
) -> Optional[datetime.datetime]:
    """Try to fill an unauthored cell run with content from the
    fallback pool. Returns the datetime where the main loop should
    resume, or None to indicate "no fallback configured / available;
    caller writes off-air per current behavior."

    Two call modes:
      * **Lookahead mode** (default, ``explicit_gap_end=None``):
        used by the empty-cell catch-all branch. The helper walks
        forward from slot_dt finding the run of unauthored empty
        cells (stopping at any operator-authored cell), then fills
        that run.
      * **Explicit gap mode** (``explicit_gap_end=<dt>``): used by
        system-caused-off-air failure sites (missing tag metadata,
        span conflict, sequence-with-no-episodes, etc.). The cell
        at slot_dt IS authored — operator wanted content here —
        but the system can't deliver. Caller knows the gap is just
        this one cell (or whatever they want to fill); helper
        skips the lookahead and uses the passed datetime as the
        gap end.

    The returned datetime is the END of the persisted fallback fill.
    Cells from slot_dt to the returned dt have liquid_blocks rows
    written. The main loop should resume from the returned dt.

    On any error in the picker/persist machinery, returns None and
    the caller persists off-air for the current cell — defensive
    fall-through ensures the regen never crashes on a fallback bug.
    """
    fallback_uuid = _phase6a_resolve_fallback_tag_id(
        station_conf, server_conf,
    )

    if explicit_gap_end is not None:
        gap_end = explicit_gap_end
    else:
        gap_end = _phase6a_lookahead_gap_end(
            slot_dt=slot_dt,
            end_dt=end_dt_window,
            station_conf=station_conf,
            slot_seconds=slot_seconds,
            overrides_cache=overrides_cache,
        )
    # Real seconds: on the spring-forward night the labels hold an hour
    # that never airs, and the picks would be sized an hour too long.
    gap_seconds = int(real_seconds(slot_dt, gap_end))
    if gap_seconds <= 0:
        return None  # nothing to fill

    def _break_or_offair():
        # Neither the station nor the server has a fallback (or the
        # fallback has nothing that fits): a short gap gets a station
        # break, longer ones the off-air screen (2026-12-01).
        return _phase6a_fill_short_gap_with_break(
            cur=cur, station_name=station_name, station_conf=station_conf,
            slot_dt=slot_dt, gap_end=gap_end, catalog=catalog)

    if not fallback_uuid:
        return _break_or_offair()

    try:
        plan = _phase6a_pick_for_fallback_gap(
            fallback_tag_id=fallback_uuid,
            gap_seconds=gap_seconds,
            slot_dt=slot_dt,
            slot_seconds=slot_seconds,
            in_flight_picks=in_flight_picks or {},
            prog_io=prog_io,
            station_name=station_conf.get("network_name"),
        )
    except Exception as e:
        import logging as _lm
        _lm.getLogger("krevon.scheduler_v2").warning(
            "fallback picker failed at %s: %s — off-airing this cell",
            slot_dt, e,
        )
        return None

    if not plan:
        return _break_or_offair()  # pool empty / no fit

    # Persist each pick in order.
    cur_dt = slot_dt
    for content, block_seconds in plan:
        # Don't run past gap_end (defensive — _pick_for_fallback_gap
        # should already enforce, but cell-rounding can trip the
        # final pick by a cell). Real seconds: on the spring-forward
        # night the naive labels hold an hour that never airs.
        remaining = int(real_seconds(cur_dt, gap_end))
        if remaining <= 0:
            break
        block_seconds = min(block_seconds, remaining)
        try:
            _phase6a_persist_fallback_block(
                cur=cur,
                station_name=station_name,
                start_dt=cur_dt,
                block_seconds=block_seconds,
                content=content,
                catalog=catalog,
                fallback_tag_id=fallback_uuid,
            )
            # Track this pick so consecutive fallback fires within
            # the same generation pass don't lock onto the same
            # item.
            if in_flight_picks is not None:
                in_flight_picks[content.path] = cur_dt
        except Exception as e:
            import logging as _lm
            _lm.getLogger("krevon.scheduler_v2").warning(
                "fallback persist failed for %s at %s: %s",
                content.path, cur_dt, e,
            )
            # Stop the fill here; let the main loop off-air the rest.
            return cur_dt if cur_dt > slot_dt else None
        # Where the block just written ends (block_end, as the persist
        # stored it): plain naive math falls an hour short across the
        # spring-forward gap, and the next pick overlapped this one.
        cur_dt = block_end(cur_dt, block_seconds)

    return cur_dt if cur_dt > slot_dt else None


# The longest unscheduled gap a station break fills when there is no
# fallback; longer gaps get the off-air screen, not hours of ads.
BREAK_FILL_MAX_SECONDS = 3600


def _phase6a_fill_short_gap_with_break(
    *,
    cur,
    station_name: str,
    station_conf: dict,
    slot_dt: datetime.datetime,
    gap_end: datetime.datetime,
    catalog,
) -> Optional[datetime.datetime]:
    """Fill an unscheduled gap of up to BREAK_FILL_MAX_SECONDS with the
    station's break reel (commercials and its bumps), as one block.
    Returns where the main loop resumes, or None to leave the caller's
    off-air screen: a longer gap, a commercial-free station, or no
    reel to make (2026-12-01: with no fallback set, a block an overrun
    pushed out left its hour to the off-air screen)."""
    gap_seconds = int((gap_end - slot_dt).total_seconds())
    if gap_seconds <= 0 or gap_seconds > BREAK_FILL_MAX_SECONDS:
        return None
    if catalog is None or station_conf.get("commercial_free"):
        return None
    # A gap that has already gone dark stays dark until the next
    # programme (2026-12-02): the gap is judged again at every cell, so
    # a 3.5-hour gap went off air until its last hour "fit" and got an
    # hour of commercials before the show.
    try:
        cur.execute(
            "SELECT 1 FROM liquid_blocks WHERE station = ? AND end_time = ?"
            " AND liquid_type = 'LiquidOffAirBlock' LIMIT 1",
            (station_name, slot_dt))
        if cur.fetchone():
            return None
    except Exception:  # noqa: BLE001
        pass
    try:
        plan_json_value = _break_reel_plan(
            catalog, slot_dt, float(gap_seconds), "no fallback",
            realpath=f"{station_name} at {slot_dt:%Y-%m-%d %H:%M}", routine=True)
        plan = json.loads(plan_json_value)
    except Exception as e:  # noqa: BLE001
        import logging as _lm
        _lm.getLogger("krevon.scheduler_v2").info(
            "station break for the gap at %s failed: %s", slot_dt, e)
        return None
    # Only a reel counts: a lone BRB card is no better than off-air.
    if not any(e.get("content_type") in ("commercial", "bump") and
               e.get("media_type") != "image" for e in plan):
        return None
    cur.execute(
        """
        INSERT INTO schedule_decisions
            (station, slot_start, decision_kind, rationale, details_json)
        VALUES (?, ?, ?, ?, ?)
        """,
        (station_name, slot_dt, "station_break_fill",
         f"no fallback: {gap_seconds // 60}m gap filled with the "
         f"station's break reel",
         json.dumps({"gap_seconds": gap_seconds})),
    )
    decision_id = cur.lastrowid
    end_dt = block_end(slot_dt, gap_seconds)
    cur.execute(
        """
        INSERT INTO liquid_blocks (
            station, liquid_type, start_time, end_time,
            break_strategy, title, sequence_key, break_info,
            content_json, plan_json, count_credited, override_id,
            block_kind, slot_count, decision_id, last_modified_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(station, start_time) DO UPDATE SET
            liquid_type      = excluded.liquid_type,
            end_time         = excluded.end_time,
            break_strategy   = excluded.break_strategy,
            title            = excluded.title,
            sequence_key     = excluded.sequence_key,
            break_info       = excluded.break_info,
            content_json     = excluded.content_json,
            plan_json        = excluded.plan_json,
            override_id      = excluded.override_id,
            block_kind       = excluded.block_kind,
            slot_count       = excluded.slot_count,
            decision_id      = excluded.decision_id,
            last_modified_at = excluded.last_modified_at
        """,
        (station_name, "LiquidBlock", slot_dt, end_dt, "standard",
         "Station Break", None, None, json.dumps([]), plan_json_value, 0,
         None, BlockKind.RANDOM_FILL.value, max(1, gap_seconds // 1800),
         decision_id, datetime.datetime.now()),
    )
    return gap_end


def _phase6a_persist_one_cell_fallback_or_offair(
    *,
    cur,
    station_name: str,
    station_conf: dict,
    server_conf: dict,
    slot_dt: datetime.datetime,
    slot_seconds: int,
    catalog,
    in_flight_picks: Optional[dict],
    prog_io,
) -> bool:
    """Drop-in helper for system-caused off-air failure sites
    (missing-tag-metadata, span-conflict, sequence-with-no-episodes,
    etc.). Tries the fallback pool for ONE cell at slot_dt; on any
    failure (no fallback configured, pool empty, picker error)
    persists off-air via the legacy ``_persist_offair_block`` path.

    Returns True if fallback fired (a content block was persisted),
    False if off-air was persisted (legacy behavior preserved).
    Either way, EXACTLY ONE block was written for this cell —
    callers don't need to handle the persist themselves.
    """
    cell_end = slot_dt + datetime.timedelta(seconds=slot_seconds)
    resume_dt = _phase6a_try_fill_gap_with_fallback(
        cur=cur,
        station_name=station_name,
        station_conf=station_conf,
        server_conf=server_conf,
        slot_dt=slot_dt,
        end_dt_window=cell_end,
        explicit_gap_end=cell_end,
        slot_seconds=slot_seconds,
        catalog=catalog,
        in_flight_picks=in_flight_picks,
        prog_io=prog_io,
    )
    if resume_dt is not None and resume_dt > slot_dt:
        return True
    _persist_offair_block(cur, station_name, slot_dt, slot_seconds)
    return False


def _phase6a_compute_block_seconds(
    *,
    content_seconds,
    slot_seconds: int,
    authored_duration_seconds: int,
) -> int:
    """Phase 6a — content-driven block duration, rounded up to next
    cell boundary. See KREVON_OVERRIDES_REDESIGN.md §2 (Type 1):
    block end is driven by the picked content's duration, not by
    the authored slot duration.

    Falls back to ``authored_duration_seconds`` when the picked
    content has missing/invalid duration metadata (defensive — the
    picker should have filtered these out, but if anything slips
    through we'd rather use the operator's authored intent than
    crash with a divide-by-zero).
    """
    try:
        content_seconds = float(content_seconds or 0)
    except (TypeError, ValueError):
        content_seconds = 0.0
    if content_seconds <= 0:
        return int(authored_duration_seconds)
    # Round up to next cell boundary so the block lands on a clean
    # 30-min (or whatever schedule_increment is) tick.
    cells = int(content_seconds // slot_seconds)
    if (content_seconds % slot_seconds) > 0:
        cells += 1
    return max(1, cells) * slot_seconds


def _phase6a_find_displaced_overrides(
    *,
    our_override_id: int,
    slot_dt: datetime.datetime,
    end_dt: datetime.datetime,
    station_overrides_cache: Optional[list],
    slot_seconds: int,
) -> list:
    """Phase 6a — return the list of later overrides on the same
    station whose start cell falls inside our extended block's
    range, i.e. they get **displaced** by our extension.

    Design clarification 2026-05-10 afternoon: the earlier
    override has priority. When its content-driven block extends
    past its authored slot, any later override whose start cell
    is consumed gets displaced — its slot falls back to authored
    day_block content (no separate liquid_block written for the
    displaced override). This mirrors normal overrun/bleed
    semantics for authored content.

    This helper used to be a bool ("hard-pin collision") that
    GATED the block. Layer 2a's bool-and-skip behavior was wrong
    per the rule: it was creating unauthored off-air at the
    EARLIER slot when the later one was the conflict. The current
    helper returns the displacement list for AUDIT logging only —
    the block is still written; the displaced overrides simply
    don't fire because their start cells are already in
    ``cancelled_slot_times``.

    Returns ``[]`` when no later override is displaced. Returns
    ``[]`` when ``station_overrides_cache`` is None (callers
    without pre-load skip the check; pre-loading is the V2
    default).
    """
    displaced: list = []
    if not station_overrides_cache:
        return displaced
    for other in station_overrides_cache:
        if not isinstance(other, dict):
            continue
        if other.get("id") == our_override_id:
            continue
        if not other.get("enabled", True):
            continue
        # Walk cells in (slot_dt, end_dt). For each cell, ask the
        # matcher whether THIS other override would have fired
        # there. If yes → it's displaced by our block. We capture
        # the FIRST displaced cell (one displacement per other
        # override is enough for the audit log).
        cur_dt = slot_dt + datetime.timedelta(seconds=slot_seconds)
        while cur_dt < end_dt:
            try:
                hits = _match_override_in_memory(
                    [other], cur_dt, slot_seconds // 60,
                )
            except Exception:
                hits = []
            if hits:
                displaced.append({
                    "override_id": other.get("id"),
                    "rule_uuid": other.get("rule_uuid"),
                    "would_have_started_at": cur_dt,
                    "label": other.get("label"),
                    "source_ref": other.get("source_ref"),
                    "duration_minutes": other.get("duration_minutes"),
                })
                break  # one displacement record per other override
            cur_dt = advance_local_naive(cur_dt, slot_seconds)
    return displaced


def _rule_tail_continuation_index(
    *,
    station_name: str,
    rule: Optional[dict],
    seq_name: str,
    tag_path: str,
    before_dt: str,
):
    """Next in-memory index for a rule sequence's FIRST pick of a
    generation pass: continue from the last block still on the
    schedule before this pass's window, falling back to the
    persistent cursor (None) when no tail exists.

    Why: the regen wipe starts at the next midnight and PRESERVES
    today's remaining blocks — they will still air. Laying the window
    straight from the persistent cursor (= last AIRED + 1) would
    re-schedule those preserved-but-unaired episodes, drifting every
    show with a slot pending between rebuild time and midnight by one
    episode (caught by the Crime graduation dress rehearsal).

    Matches the tail by the rule's own sequence_key AND, for
    converted rules, the source conf sequence's key — the first
    post-conversion rebuild continues a tail the CONF laid. For a
    stacked tail block the LAST stacked episode is the furthest
    scheduled. Read-only; opens its own connection (WAL snapshot —
    fine, because a sequence's first pick precedes any of this pass's
    own writes for it)."""
    try:
        from krevon.db_util import connect_db as _cdb
        from krevon.sequence_io import SequenceIO
        from krevon.station_manager import StationManager as _SM
        names = [seq_name]
        ck = (rule or {}).get("converted_key") or ""
        if ck and "|" in ck and not ck.startswith("override:"):
            names.append(ck.split("|")[-1])
        con = _cdb(_SM().server_conf["db_path"])
        cur = con.cursor()
        like = " OR ".join("sequence_key LIKE ?" for _ in names)
        cur.execute(
            f"SELECT content_json, id FROM liquid_blocks "
            f"WHERE station = ? AND start_time < ? AND ({like}) "
            f"ORDER BY start_time DESC LIMIT 1",
            [station_name, before_dt] + [f'%"{n}"%' for n in names],
        )
        row = cur.fetchone()
        if row is None or not row[0]:
            cur.close()
            con.close()
            return None
        # The cursor was moved by hand (Restart / Set next episode)
        # after this tail was laid: the tail no longer says what comes
        # next — the cursor does (krevon/cursor_moves.py).
        from krevon import cursor_moves as _moves
        if _moves.predates_move(con, station_name, seq_name, row[1]):
            cur.close()
            con.close()
            return None
        cj = json.loads(row[0])
        ids = cj if isinstance(cj, list) else [cj]
        if not ids:
            cur.close()
            con.close()
            return None
        cur.execute("SELECT realpath FROM library_entries WHERE id = ?",
                    (ids[-1],))
        lib = cur.fetchone()
        cur.close()
        con.close()
        if lib is None:
            return None
        rseq = SequenceIO().get_sequence(station_name, seq_name, tag_path)
        if not rseq or not rseq.episodes:
            return None
        for i, ep in enumerate(rseq.episodes):
            if ep.fpath == lib[0]:
                return i + 1
        return None
    except Exception:  # noqa: BLE001
        return None


FIT_SKIPS_BEFORE_AIRING = 2
#: Within this much of an in-order show, a pool fill packs (picks the
#: candidate leaving the least room before it) …
PACK_BEFORE_SHOW_S = 4 * 3600
#: … among this many of its best-ranked candidates that fit, so the
#: rotation still decides most of what airs.
PACK_CANDIDATES = 8
#: … none of them aired this close (either side).
PACK_FRESH_DAYS = 2


def _aired_within(cur, station_name: str, content,
                  slot_dt: datetime.datetime, days: int,
                  recent: Optional[dict] = None) -> bool:
    """Did this item air on the station within `days` either side of
    `slot_dt` — this pass's picks (`recent`, keyed by path) or the
    schedule already laid?"""
    path = getattr(content, "realpath", None) or getattr(content, "path", "")
    rel = to_library_path(path) if path and os.path.isabs(path) else path
    window = datetime.timedelta(days=max(1, days))
    for key in {path, rel, getattr(content, "path", None)}:
        when = (recent or {}).get(key) if key else None
        if isinstance(when, datetime.datetime) \
                and abs(when - slot_dt) < window:
            return True
    try:
        lo = slot_dt - datetime.timedelta(days=max(1, days))
        hi = slot_dt + datetime.timedelta(days=max(1, days))
        return cur.execute(
            "SELECT 1 FROM liquid_blocks WHERE station = ? AND start_time "
            "> ? AND start_time < ? AND plan_json LIKE ? LIMIT 1",
            (station_name, lo, hi, '%' + json.dumps(rel)[1:-1] + '%'),
        ).fetchone() is not None
    except Exception:  # noqa: BLE001
        return False


def _pack_leftover(room_s: float, content, slot_seconds: int) -> float:
    """Room left before the wall once `content` airs: its block runs to
    the next slot boundary."""
    dur = float(getattr(content, "duration", 0) or 0)
    step = max(1, int(slot_seconds))
    used = -(-int(dur) // step) * step
    return max(0.0, float(room_s) - used)
#: Content up to this long is half-hour-class: it may start at :30.
#: Anything longer is hour-class (or a movie) and starts on the hour
#: unless the USER authored the :30 start (appointments are exempt).
HALF_HOUR_CLASS_SECONDS = 35 * 60


def _fit_skips_before(cur, station_name: str, content,
                      slot_dt: datetime.datetime) -> int:
    """How often this pool item was passed over for not fitting since
    it last aired here (slots before `slot_dt`) — each airing starts
    the count again, or a film that had its turn would never be
    skipped again."""
    path = getattr(content, "realpath", None) or getattr(content, "path", "")
    rel = to_library_path(path) if path and os.path.isabs(path) else path
    try:
        last = cur.execute(
            "SELECT MAX(start_time) FROM liquid_blocks WHERE station = ? "
            "AND start_time < ? AND plan_json LIKE ?",
            (station_name, slot_dt, '%' + json.dumps(rel)[1:-1] + '%'),
        ).fetchone()[0]
        row = cur.execute(
            "SELECT COUNT(*) FROM schedule_decisions WHERE station = ? "
            "AND decision_kind = 'fill_fit_skipped' AND slot_start < ? "
            "AND slot_start > ? AND details_json LIKE ?",
            (station_name, slot_dt, last or "",
             '%' + json.dumps({"skipped_path": path})[1:-1] + '%'),
        ).fetchone()
        return int(row[0] or 0)
    except Exception:  # noqa: BLE001
        return 0


def _log_fit_skip(cur, station_name: str, skipped, chosen,
                  slot_dt: datetime.datetime) -> None:
    try:
        cur.execute(
            "INSERT INTO schedule_decisions (station, slot_start, "
            "decision_kind, rationale, details_json) VALUES (?, ?, ?, ?, ?)",
            (station_name, slot_dt, "fill_fit_skipped",
             f"{getattr(skipped, 'title', None) or '?'} "
             f"({float(skipped.duration or 0) / 60:.0f} min) doesn't fit "
             f"this window with its breaks — "
             f"{getattr(chosen, 'title', None) or '?'} "
             f"({float(chosen.duration or 0) / 60:.0f} min) airs; the "
             f"long one gets its turn after "
             f"{FIT_SKIPS_BEFORE_AIRING} pass-overs.",
             json.dumps({"skipped_path": getattr(skipped, "realpath", None)
                         or getattr(skipped, "path", None),
                         "chosen_path": getattr(chosen, "realpath", None)
                         or getattr(chosen, "path", None)})),
        )
    except Exception:  # noqa: BLE001
        pass


def _pool_fit_room(window_seconds, station_conf: dict) -> "Optional[int]":
    """Longest content that fits a window of `window_seconds` (None: no
    window). The whole window: the commercial floor drops to zero when
    an episode fills its slot (overrun ladder, 2026-10-06 — a
    29-minute Nurse Jackie airs in its half hour the way Showtime ran
    it, not passed over for wanting two minutes of ads). station_conf
    is kept for the callers' signature."""
    if not window_seconds:
        return None
    return max(0, int(window_seconds))


def _squeeze_station(catalog) -> bool:
    """Does this plan's station squeeze end credits (station conf
    squeeze_credits)? Its plans then give every episode a squeeze —
    on a commercial when the credits can't carry it."""
    try:
        return bool((getattr(catalog, "config", None) or {}).get(
            "squeeze_credits"))
    except Exception:  # noqa: BLE001
        return False


def _begin_write(conn, cur) -> None:
    """Open the pass's transaction holding the WRITE lock from the
    start (BEGIN IMMEDIATE). A deferred BEGIN read first and wrote
    later: when any other connection committed in between — the break
    judge commits after every answer — SQLite refused the write at once
    ("database is locked", no busy wait). Six of eleven stations died
    part-way through the 2026-10-06 fleet rebuild that way. An implicit
    transaction already open holds the lock (its first statement was a
    write)."""
    if not conn.in_transaction:
        cur.execute("BEGIN IMMEDIATE")


def _inorder_show_rule(rule) -> bool:
    """A show played IN ORDER (a sequential show rule) — the claims
    that always outrank any other fill (2026-10-06: a show with an
    in-order sequence attached always has priority; block fills rank
    lower)."""
    return bool(rule) and rule.get("source_type") != "tag_pool" \
        and rule.get("order_mode") == "sequential"


def _shows_wall_against(me_rule, other_rule) -> bool:
    """Is `other_rule` a wall `me_rule` may never run into, consume or
    not? An in-order show against any fill that isn't one: a Fright TV
    movie picked at 19:00 consumed American Horror Story's 20:00 hour
    35 half-hours a week (2026-10-06)."""
    return _inorder_show_rule(other_rule) and not _inorder_show_rule(me_rule)


def _fill_pin_boundary(*, override, slot_dt, horizon_dt,
                       station_overrides_cache, station_conf,
                       slot_seconds, preemptions=None,
                       rules_by_uuid=None, consume=False):
    """First cell after slot_dt (up to horizon_dt) that a FILL block
    may not cross (2026-09-26: fills never displace authored
    content): any override belonging to ANOTHER rule (slot
    or foreign fill), any authored conf cell (content, event,
    continued), or an off-air/signoff cell. The fill's OWN sibling
    chunks pass through — a 60-min pick eating its own next chunk is
    the organic day-part behavior. Returns the boundary datetime or
    None.

    Claim-stack awareness (2026-09-27): a foreign FILL chunk is only
    a wall when that rival actually WINS against this fill. Two
    overlapping fills with different chunk grids (Med TV: a 30-min
    background pool under Saving Hope's 60-min stretch) were treating
    each other's chunk starts as hard walls EVEN WHERE the user's
    who-wins answer had already crowned a winner — boxing both into
    30-min windows that no 44-min episode fits, which scheduled hours
    of dead-air slivers. A preemption edge saying this fill beats
    that rival at that cell removes the wall (the rival's chunk gets
    displaced by this block's extension, exactly like a sibling).
    Slots and authored conf stay walls unconditionally — fills always
    yield at an appointment's door. Un-adjudicated fill pairs keep
    capping each other (status quo: the carve-a-stretch-out-of-a-
    background layering)."""
    probe = slot_dt + datetime.timedelta(seconds=slot_seconds)
    me = override.get("rule_uuid")

    def _is_wall(f, when):
        # Slots / manual overrides / anything not a fill: always a
        # wall. Only an adjudicated LOSING fill chunk passes through.
        if not me or f.get("rule_kind") != "fill":
            return True
        # An in-order show outranks any other fill outright — no
        # consumption, no specificity rung, no who-wins answer needed.
        if rules_by_uuid and _shows_wall_against(
                rules_by_uuid.get(me), rules_by_uuid.get(f.get("rule_uuid"))):
            return True
        if consume:
            # OVERRUN CONSUMPTION mode (2026-09-27: rules act like
            # authored cells — the weeks-old slot-consumption
            # doctrine, restored for stretch rules): time priority
            # governs — an earlier block whose content runs long may
            # consume a later stretch chunk (it gets cancelled and its
            # in-order episode ripples forward). Appointments, conf
            # cells and sign-off stay hard walls (checked above /
            # by the caller); only an explicit who-wins edge saying
            # the rival beats us keeps a stretch chunk standing.
            other_c = f.get("rule_uuid")
            if not other_c:
                return True
            dow_c = _DOW_NAMES_SCHED[when.weekday()]
            cell_c = when.hour * 60 + when.minute
            verdict_c = None
            for e in (preemptions or []):
                if {e["winner_uuid"], e["loser_uuid"]} != {me, other_c}:
                    continue
                if e.get("days") and dow_c not in e["days"]:
                    continue
                sm, em = e.get("start_minute"), e.get("end_minute")
                if sm is not None and em is not None \
                        and not (sm <= cell_c < em):
                    continue
                verdict_c = (e["winner_uuid"] == me)
            if verdict_c is not None:
                return not verdict_c
            return False   # no edge — consumable, not a wall
        other = f.get("rule_uuid")
        if not other:
            return True
        dow = _DOW_NAMES_SCHED[when.weekday()]
        cell_min = when.hour * 60 + when.minute
        verdict = None
        for e in (preemptions or []):   # ORDER BY id: latest answer wins
            if {e["winner_uuid"], e["loser_uuid"]} != {me, other}:
                continue
            if e.get("days") and dow not in e["days"]:
                continue
            sm, em = e.get("start_minute"), e.get("end_minute")
            if sm is not None and em is not None \
                    and not (sm <= cell_min < em):
                continue
            verdict = (e["winner_uuid"] == me)
        if verdict is not None:
            return not verdict  # explicit answer governs the wall
        # No edge on record — specificity rung (2026-09-27): the
        # NARROWER fill wins the overlap, so a broader background is
        # not walled by a rival it structurally beats, and a narrow
        # carve IS walled by nothing broader. Unknown spans keep the
        # conservative wall.
        if rules_by_uuid:
            mine = _fill_span_minutes(rules_by_uuid.get(me))
            theirs = _fill_span_minutes(rules_by_uuid.get(other))
            if mine is not None and theirs is not None and mine != theirs:
                return theirs < mine   # narrower rival = a real wall
        return True     # tie/unknown — keep the wall

    while probe < horizon_dt:
        cell = _hour_cell_at(station_conf, probe)
        # Sign-off/off-air cells are walls UNCONDITIONALLY — a
        # consumable (or specificity-losing) chunk sitting on one must
        # not hide the dark boundary behind it (review
        # 2026-09-27, P0 #2). ONLY those two: 'continued' is a
        # continuation marker of converted grids, present on half the
        # cells of every graduated station — treating any truthy event
        # as a wall collapsed envelopes to 30 minutes fleet-wide. Conf
        # CONTENT cells only wall where no rule chunk claims the cell
        # (rules win those cells at rebuild — conversion doctrine).
        if cell and cell.get("event") in ("offair", "signoff"):
            return probe
        hits = _match_override_in_memory(
            station_overrides_cache or [], probe, 0)
        foreign = [h for h in hits
                   if (h.get("rule_uuid") != me or not me)
                   and _is_wall(h, probe)]
        if foreign:
            return probe
        if not hits and cell and (cell.get("tags")
                                  or cell.get("sequence")):
            return probe
        probe += datetime.timedelta(seconds=slot_seconds)
    return None


def _rerun_content(*, station_name, primary, slot_dt, cur=None, count=1):
    """RERUN rules (2026-09-26): the follower's content = the episode
    its PRIMARY rule most recently laid on the schedule before this
    slot. Uses the pass's own cursor first so a Saturday rerun sees
    the Wednesday block written earlier in the SAME generation pass;
    falls back to a fresh read-only connection, then to peeking the
    primary's persistent cursor (premiere week: encore the pilot).
    Returns a pick_for_slot-shaped candidate or None."""
    if not primary:
        return None
    from types import SimpleNamespace

    from krevon.programming_rules import sequence_identity
    try:
        _st, seq_name, tag_path = sequence_identity(primary)
    except Exception:  # noqa: BLE001
        return None
    names = [seq_name]
    ck = primary.get("converted_key") or ""
    if ck and "|" in ck and not ck.startswith("override:"):
        names.append(ck.split("|")[-1])
    like = " OR ".join("sequence_key LIKE ?" for _ in names)
    qb = (f"SELECT content_json FROM liquid_blocks WHERE station = ? "
          f"AND start_time < ? AND ({like}) "
          f"ORDER BY start_time DESC LIMIT 1")
    ab = [station_name, slot_dt.isoformat()] + [f'%\"{n}\"%' for n in names]

    def _lookup(c):
        # Depth-aware: flatten the primary's most recent blocks
        # (stacked blocks carry several ids) newest-first until we
        # hold `count` episode ids, then flip to chronological — the
        # back-to-back catch-up order.
        c.execute(qb.replace("LIMIT 1", "LIMIT ?"), ab + [max(count, 1)])
        rows = c.fetchall()
        ids_desc = []
        for row in rows:
            if not row or not row[0]:
                continue
            try:
                cj = json.loads(row[0])
            except Exception:  # noqa: BLE001
                continue
            ids = cj if isinstance(cj, list) else [cj]
            ids_desc.extend(reversed([i for i in ids if i is not None]))
            if len(ids_desc) >= count:
                break
        if not ids_desc:
            return None
        chrono = list(reversed(ids_desc[:max(count, 1)]))
        q = ",".join("?" for _ in chrono)
        c.execute(f"SELECT id, realpath, title, duration FROM "
                  f"library_entries WHERE id IN ({q})", chrono)
        by_id = {r[0]: r[1:] for r in c.fetchall()}
        rows2 = [by_id[i] for i in chrono if i in by_id]
        return rows2 or None

    r2 = None
    try:
        if cur is not None:
            r2 = _lookup(cur)
    except Exception:  # noqa: BLE001
        r2 = None
    if r2 is None:
        try:
            from krevon.db_util import connect_db as _cdb
            from krevon.station_manager import StationManager as _SM
            with _cdb(_SM().server_conf["db_path"]) as con:
                c2 = con.cursor()
                r2 = _lookup(c2)
                c2.close()
        except Exception:  # noqa: BLE001
            r2 = None
    if r2:
        if len(r2) > 1:
            from types import SimpleNamespace as _NS
            cbs = tuple(_NS(realpath=x[0], title=x[1],
                            duration_seconds=float(x[2] or 0),
                            sequence_ep_index=0) for x in r2)
            return SimpleNamespace(
                path=cbs[0].realpath, realpath=cbs[0].realpath,
                title=cbs[0].title,
                duration=float(sum(cb.duration_seconds for cb in cbs)),
                stack=cbs)
        realpath, title, duration = r2[0][0], r2[0][1], float(r2[0][2] or 0)
        return SimpleNamespace(path=realpath, realpath=realpath,
                               title=title, duration=duration)
    realpath = title = None
    duration = 0.0
    if False:
        pass
    else:
        # Premiere fallback: peek (never advance) the primary cursor.
        try:
            from krevon.db_util import connect_db as _cdb
            from krevon.sequence_io import SequenceIO
            from krevon.station_manager import StationManager as _SM
            seqs = SequenceIO().get_all_sequences_for_station(_st)
            seq = next((x for x in seqs if x.sequence_name == seq_name), None)
            if seq and seq.episodes:
                fp = seq.episodes[seq.current_index % len(seq.episodes)].fpath
                with _cdb(_SM().server_conf["db_path"]) as con:
                    c3 = con.cursor()
                    c3.execute("SELECT realpath, title, duration FROM "
                               "library_entries WHERE realpath = ?", (fp,))
                    r3 = c3.fetchone()
                    c3.close()
                if r3:
                    realpath, title, duration = r3[0], r3[1], float(r3[2] or 0)
        except Exception:  # noqa: BLE001
            pass
    if not realpath:
        return None
    return SimpleNamespace(path=realpath, realpath=realpath,
                           title=title, duration=duration)


def _pick_sequence_episode(*, rule, identity, station_name, rule_seq_cursors,
                           slot_dt, tail_before_dt, station_conf,
                           authored_seconds):
    """The next episode(s) of one rule sequence — an in-order show, or
    one show of a folder rule (identity = its (station, name, tag_path)):
    (content, sequence_key), or (None, None) when the sequence is empty."""
    from types import SimpleNamespace
    from krevon.scheduler_v2.sequence_reader import read_sequence_episodes
    from krevon.scheduler_v2.sizing import decide_sizing, stack_cap_for
    from krevon.scheduler_v2.types import StationConfig
    st, seq_name, tag_path = identity
    key = (st, seq_name, tag_path)
    mem = rule_seq_cursors.get(key) if rule_seq_cursors is not None else None
    if mem is None:
        # Tail continuation (2026-09-25) — the rule-path port of
        # the conf contract "generation continues from what is
        # already scheduled; the persistent cursor only seeds a
        # fully wiped window". A rebuild's wipe starts at the NEXT
        # MIDNIGHT, preserving today's remaining blocks; without
        # this, every show with a slot still pending today was
        # re-laid one episode behind (the Crime graduation
        # rehearsal's 110-slot drift).
        # Tail anchor = the PASS WINDOW START (the wipe
        # boundary), never this pick's own slot_dt: blocks at or
        # beyond the window are the OLD schedule being replaced —
        # counting one as "already laid" skipped its episode when
        # the new pass consumed that airing (Dead Boy Detectives
        # E04, fleet rebuild 2026-09-27). Preserved-but-unaired
        # blocks all live before the window; in-pass continuity
        # rides rule_seq_cursors.
        _tail_anchor = tail_before_dt or slot_dt
        if _tail_anchor > slot_dt:
            _tail_anchor = slot_dt
        mem = _rule_tail_continuation_index(
            station_name=station_name, rule=rule,
            seq_name=seq_name, tag_path=tag_path,
            before_dt=_tail_anchor.isoformat(
                sep=" ", timespec="seconds"),
        )
    eps = read_sequence_episodes(
        station_name=st, sequence_name=seq_name, tag_path=tag_path,
        in_memory_cursor=mem,
        max_count=stack_cap_for(authored_seconds or 0),
    )
    if not eps:
        return None, None
    # Conf-path parity: the same sizing brain (decide_sizing)
    # chooses clean-fit vs stacking short episodes into the
    # authored duration — Powerpuff-style shorts pack 2+ per
    # half-hour exactly like the day_block sequence path,
    # instead of one-per-chunk at half pace.
    stack = (eps[0],)
    if station_conf is not None and authored_seconds:
        try:
            sizing = decide_sizing(
                slot_seconds=int(authored_seconds),
                available_episodes=eps,
                station_conf=StationConfig.from_dict(station_conf),
            )
            if sizing.content_blocks:
                stack = tuple(sizing.content_blocks)
        except Exception:  # noqa: BLE001
            stack = (eps[0],)
    if rule_seq_cursors is not None:
        rule_seq_cursors[key] = stack[-1].sequence_ep_index + 1
    sequence_key = json.dumps({
        "sequence_name": seq_name,
        "tag_path": tag_path,
    })
    total_seconds = sum(int(cb.duration_seconds or 0) for cb in stack)
    content = SimpleNamespace(
        path=stack[0].realpath, realpath=stack[0].realpath,
        title=stack[0].title, duration=float(total_seconds),
        stack=stack,
    )
    return content, sequence_key


def _folder_tail(*, station_name, rule, before_dt):
    """(show, last realpath) of a folder rule's last block on the
    schedule before ``before_dt``, or None."""
    from krevon.db_util import connect_db as _cdb
    from krevon.station_manager import StationManager as _SM
    prefix = f'rule_{rule["uuid"][:8]}_'
    try:
        with _cdb(_SM().server_conf["db_path"]) as con:
            row = con.execute(
                "SELECT sequence_key, content_json FROM liquid_blocks "
                "WHERE station = ? AND start_time < ? AND sequence_key LIKE ? "
                "ORDER BY start_time DESC LIMIT 1",
                (station_name, before_dt, f'%"{prefix}%')).fetchone()
            if not row:
                return None
            show = (json.loads(row[0]) or {}).get("tag_path")
            ids = json.loads(row[1]) if row[1] else []
            ids = ids if isinstance(ids, list) else [ids]
            rp = None
            if ids:
                r = con.execute("SELECT realpath FROM library_entries WHERE id = ?",
                                (ids[-1],)).fetchone()
                rp = r[0] if r else None
            return show, rp
    except Exception:  # noqa: BLE001
        return None


def _pick_folder_content(*, rule, station_name, recent, rule_seq_cursors,
                         slot_dt, tail_before_dt, station_conf,
                         authored_seconds, envelope_seconds):
    """A folder rule's pick (2026-12-07): its hand-picked shows in the
    owner's order —
      shuffle:       any episode of any show (fresh first, fitting first);
      rotate:        the next episode of show A, then B, then C …, each
                     show keeping its own place;
      one_at_a_time: show A in order to its last episode, then B …
    Each show's place is its own sequence (folder_sequence_identity),
    advanced at airtime like an in-order show's; which show is next comes
    from this pass, else from the rule's last block on the schedule."""
    import random as _random
    from types import SimpleNamespace

    from krevon.programming_rules import folder_sequence_identity, folder_shows
    shows = folder_shows(rule)
    if not shows:
        return None, None
    mode = rule.get("order_mode")
    cursors = rule_seq_cursors if rule_seq_cursors is not None else {}

    if mode not in ("rotate", "one_at_a_time"):
        from krevon.db_util import connect_db as _cdb
        from krevon.station_manager import StationManager as _SM
        marks = ",".join("?" for _ in shows)
        with _cdb(_SM().server_conf["db_path"]) as con:
            pool = con.execute(
                f"SELECT realpath, title, duration FROM library_entries "
                f"WHERE category = 'shows' AND derived_tag IN ({marks}) "
                f"AND realpath IS NOT NULL AND realpath != ''", shows).fetchall()
        if not pool:
            return None, None
        if envelope_seconds:
            fitting = [r for r in pool if float(r[2] or 0) <= envelope_seconds]
            pool = fitting or pool
        rng = _random.Random(f"{station_name}|{slot_dt.isoformat()}|{rule['uuid']}")
        fresh = [r for r in pool if r[0] not in (recent or {})]
        stale = [r for r in pool if r[0] in (recent or {})]
        rng.shuffle(fresh)
        rng.shuffle(stale)
        rp, title, dur = (fresh + stale)[0]
        return SimpleNamespace(path=rp, realpath=rp, title=title or rp,
                               duration=float(dur or 0)), None

    from krevon.sequence_io import SequenceIO
    sio = SequenceIO()
    n = len(shows)
    key = ("folder", rule["uuid"])
    nxt = cursors.get(key)
    if nxt is None:
        anchor = min(tail_before_dt or slot_dt, slot_dt)
        tail = _folder_tail(station_name=station_name, rule=rule,
                            before_dt=anchor.isoformat(sep=" ", timespec="seconds"))
        nxt = 0
        if tail is not None and tail[0] in shows:
            i = shows.index(tail[0])
            nxt = i + 1
            if mode == "one_at_a_time":
                seq = sio.get_sequence(*folder_sequence_identity(rule, tail[0]))
                last = seq.episodes[-1].fpath if seq is not None and seq.episodes else None
                nxt = i + 1 if (last is None or tail[1] == last) else i
    for k in range(n):
        idx = (nxt + k) % n
        ident = folder_sequence_identity(rule, shows[idx])
        content, sk = _pick_sequence_episode(
            rule=rule, identity=ident, station_name=station_name,
            rule_seq_cursors=cursors, slot_dt=slot_dt,
            tail_before_dt=tail_before_dt, station_conf=station_conf,
            authored_seconds=authored_seconds)
        if content is None:
            continue
        after = idx + 1
        if mode == "one_at_a_time":
            seq = sio.get_sequence(*ident)
            count = len(seq.episodes) if seq is not None else 0
            if count and cursors.get(tuple(ident), 0) < count:
                after = idx            # the show isn't finished: stay on it
        cursors[key] = after % n
        return content, sk
    return None, None


def _pick_show_rule_content(
    *,
    override: dict,
    station_name: str,
    recent: dict,
    rule_seq_cursors: Optional[dict],
    slot_dt: datetime.datetime,
    prog_io=None,
    station_conf: Optional[dict] = None,
    authored_seconds: Optional[int] = None,
    cur=None,
    envelope_seconds: Optional[int] = None,
    tail_before_dt: Optional[datetime.datetime] = None,
):
    """Content pick for a programming-rule compiled override
    (source_type='show', Lineup Phase 1 2026-09-24). Returns
    (content, sequence_key) — content shaped like pick_for_slot's
    candidate (.path/.realpath/.title/.duration) so the downstream
    block-build path is shared with tag_pool overrides.

    sequential: the rule's auto-managed named_sequence supplies the
      next-up episode. `rule_seq_cursors` is a per-generation-pass
      in-memory cursor (keyed by sequence identity) so a rule airing
      five nights this week lays out E1..E5, not E1 five times; the
      PERSISTENT cursor still only advances when episodes AIR (credit
      agent, via the sequence_key we return).

    shuffle: deterministic-per-slot random episode from the show,
      preferring episodes outside the recent-picks LRU window.
      Determinism (seeded on station|slot|show) keeps regens of the
      same slot stable, mirroring the upsert-on-(station,start_time)
      idempotency of the rest of the pass.
    """
    from types import SimpleNamespace

    # Phase 10E contract: NEVER construct ProgrammingIO here — its
    # __init__ runs a cleanup DELETE that blocks on the generator's
    # own open write transaction (the 2026-09-24 Lab TV rebuild
    # stall). Reuse the pass-wide instance handed down from
    # generate_range_v2; without one, degrade to shuffle below.
    rule = None
    rule_uuid = override.get("rule_uuid")
    if rule_uuid and prog_io is not None:
        try:
            rule = prog_io.get_rule(rule_uuid)
        except Exception:  # noqa: BLE001
            rule = None

    source_ref = override["source_ref"]

    # RERUN follower: replay the primary's most recent episode; no
    # sequence_key so the credit agent never advances the primary.
    rerun_of = (rule or {}).get("rerun_of")
    if rerun_of and prog_io is not None:
        try:
            primary = prog_io.get_rule(rerun_of)
        except Exception:  # noqa: BLE001
            primary = None
        content = _rerun_content(station_name=station_name,
                                 primary=primary, slot_dt=slot_dt, cur=cur,
                                 count=int((rule or {}).get("rerun_count")
                                           or 1))
        if content is not None:
            return content, None
        # primary vanished / nothing resolvable — degrade to the
        # shuffle path below so the slot still airs the right SHOW

    order_mode = (rule or {}).get("order_mode") or "shuffle"

    if order_mode == "sequential" and rule is not None \
            and rule.get("source_type") != "folder":
        from krevon.programming_rules import sequence_identity
        return _pick_sequence_episode(
            rule=rule, identity=sequence_identity(rule), station_name=station_name,
            rule_seq_cursors=rule_seq_cursors, slot_dt=slot_dt,
            tail_before_dt=tail_before_dt, station_conf=station_conf,
            authored_seconds=authored_seconds)

    if rule is not None and rule.get("source_type") == "folder":
        return _pick_folder_content(
            rule=rule, station_name=station_name, recent=recent,
            rule_seq_cursors=rule_seq_cursors, slot_dt=slot_dt,
            tail_before_dt=tail_before_dt, station_conf=station_conf,
            authored_seconds=authored_seconds, envelope_seconds=envelope_seconds)

    # shuffle (or the owning rule vanished — degrade to shuffle so the
    # slot still airs the right SHOW rather than going off-air)
    import random as _random
    from krevon.station_manager import StationManager
    from krevon.db_util import connect_db as _connect_db
    with _connect_db(StationManager().server_conf["db_path"]) as lconn:
        lcur = lconn.cursor()
        lcur.execute(
            """
            SELECT realpath, title, duration FROM library_entries
             WHERE category = 'shows' AND derived_tag = ?
               AND realpath IS NOT NULL AND realpath != ''
            """,
            (source_ref,),
        )
        pool = lcur.fetchall()
        lcur.close()
    if not pool:
        return None, None
    # Fit-first (2026-09-26): when an authored boundary caps this
    # block, prefer episodes that FIT — "random fill should never
    # pick a 60 minute show to fill a 30 minute fill slot". Falls
    # back to the whole pool when nothing fits (the block cap then
    # cuts, audited).
    if envelope_seconds:
        fitting = [r for r in pool if float(r[2] or 0) <= envelope_seconds]
        if fitting:
            pool = fitting
    rng = _random.Random(f"{station_name}|{slot_dt.isoformat()}|{source_ref}")
    # Shuffle fills the authored length too (2026-09-26: a 30-minute
    # show in shuffle mode in a 120-minute slot still fills it with 4
    # episodes). Deterministic fresh-first
    # ordering, then the SAME sizing brain as the conf/sequential
    # paths decides how many pack in — commercial-floor sanity
    # included, so density >= floor still means one episode, and an
    # oversized episode still airs in full (overrun stays the
    # block-end layer's job).
    fresh = [r for r in pool if r[0] not in recent]
    stale = [r for r in pool if r[0] in recent]
    rng.shuffle(fresh)
    rng.shuffle(stale)
    ordered = fresh + stale
    if station_conf is not None and authored_seconds:
        from krevon.scheduler_v2.sizing import decide_sizing, stack_cap_for
        from krevon.scheduler_v2.types import StationConfig
        budget = int(min(authored_seconds, envelope_seconds)
                     if envelope_seconds else authored_seconds)
        cands = [SimpleNamespace(realpath=r[0], title=(r[1] or r[0]),
                                 duration_seconds=int(float(r[2] or 0)),
                                 sequence_ep_index=None)
                 for r in ordered[:stack_cap_for(budget)]
                 if float(r[2] or 0) > 0]
        if cands:
            try:
                sizing = decide_sizing(
                    slot_seconds=budget,
                    available_episodes=cands,
                    station_conf=StationConfig.from_dict(station_conf),
                )
                if len(sizing.content_blocks) > 1:
                    stack = tuple(sizing.content_blocks)
                    total = sum(int(cb.duration_seconds or 0)
                                for cb in stack)
                    content = SimpleNamespace(
                        path=stack[0].realpath, realpath=stack[0].realpath,
                        title=stack[0].title, duration=float(total),
                        stack=stack,
                    )
                    return content, None
            except Exception:  # noqa: BLE001
                pass
    rp, title, dur = ordered[0]
    content = SimpleNamespace(
        path=rp, realpath=rp, title=title or rp,
        duration=float(dur or 0),
    )
    return content, None



def _fill_span_minutes(rule) -> "Optional[int]":
    """Total span of a FILL rule in minutes (start..end), or None for
    slots / malformed rows. The specificity rung compares these."""
    if not rule or (rule.get("kind") or "slot") != "fill" \
            or not rule.get("end_time"):
        return None
    try:
        sh, sm = str(rule["start_time"]).split(":")[:2]
        eh, em = str(rule["end_time"]).split(":")[:2]
        return (int(eh) * 60 + int(em)) - (int(sh) * 60 + int(sm))
    except Exception:  # noqa: BLE001
        return None


def _resolve_contested_override(overrides, preemptions, slot_dt,
                                rules_by_uuid=None):
    """Pick the winning override among the matched candidates.

    Claim-stack semantics (2026-09-26): when several rules claim the
    SAME cell, the winner is the EXPLICIT preemption edge the user
    confirmed at save time — never a timestamp race. Candidates are
    grouped to the leader's kind-class (slots outrank fills, unchanged)
    and start_time (an earlier start inside the tolerance window still
    leads, unchanged); edges then eliminate confirmed losers within the
    group. A contest with no covering edge falls back to the lowest
    override id — the exact pre-claim-stack behavior — and is logged,
    because saves are supposed to have asked."""
    leader = overrides[0]
    lead_fill = (leader.get("rule_kind") == "fill")
    group = [o for o in overrides
             if (o.get("rule_kind") == "fill") == lead_fill
             and o["start_time"] == leader["start_time"]]
    if len(group) < 2:
        return leader
    # Specificity rung (2026-09-26, "just this once"): a DATED
    # one-shot claim outranks weekly claims at the same cell — "this
    # Saturday only" beats "every Saturday" without a preemption edge.
    # Among several dated one-shots the LATEST save wins (the most
    # recent "tonight, actually…" decision).
    dated = [o for o in group
             if not o.get("annual") and o.get("day_of_week") is None
             and o.get("active_from")
             and o.get("active_from") == o.get("active_to")]
    if dated:
        group = sorted(dated, key=lambda o: -o["id"])
        if len(group) == 1:
            return group[0]
    dow = _DOW_NAMES_SCHED[slot_dt.weekday()]
    try:
        h, m = str(leader["start_time"]).split(":")
        cell_min = int(h) * 60 + int(m)
    except Exception:
        cell_min = None
    present = {o.get("rule_uuid") for o in group if o.get("rule_uuid")}
    pair_loser = {}
    for e in (preemptions or []):   # ORDER BY id: latest answer wins a pair
        if e["winner_uuid"] not in present or e["loser_uuid"] not in present:
            continue
        if e.get("days") and dow not in e["days"]:
            continue
        sm, em = e.get("start_minute"), e.get("end_minute")
        if sm is not None and em is not None and cell_min is not None \
                and not (sm <= cell_min < em):
            continue
        pair = frozenset((e["winner_uuid"], e["loser_uuid"]))
        pair_loser[pair] = e["loser_uuid"]
    beaten = set(pair_loser.values())
    alive = [o for o in group if o.get("rule_uuid") not in beaten
             or not o.get("rule_uuid")]
    if not alive:
        alive = group  # every claimant beaten -> ignore edges, fall back
    # Specificity rung for LAYERED FILLS (2026-09-27): converted
    # stations layer a narrow fill over an all-day background with NO
    # recorded who-wins edges — the layering itself IS the intent ("a
    # 7 PM AHS hour carved into the Horror Movies day" means AHS wins
    # 7 PM). Absent an explicit edge, the NARROWER weekly span wins
    # the contested cell; the background flows around it. Explicit
    # edges (checked above) always outrank this rung, and slots are
    # untouched (they never reach here in a fill group).
    if len(alive) > 1 and rules_by_uuid:
        spans = [(_fill_span_minutes(rules_by_uuid.get(
            o.get("rule_uuid") or "")), o) for o in alive]
        if all(s is not None for s, _o in spans):
            best = min(s for s, _o in spans)
            narrowest = [o for s, o in spans if s == best]
            if len(narrowest) < len(alive):
                alive = narrowest
    if len(alive) > 1:
        import logging as _lm
        _lm.getLogger("krevon.scheduler_v2").debug(
            "unresolved contest at %s (%s claimants) - falling back to "
            "lowest id", slot_dt, len(alive))
    return alive[0]


def _try_apply_override(
    *,
    cur,
    station_conf: dict,
    station_name: str,
    slot_dt: datetime.datetime,
    slot_seconds: int,
    catalog,
    cancelled_slot_times: set,
    prog_io=None,
    dark_cell: bool = False,
    station_rules_cache: Optional[dict] = None,
    in_flight_picks: Optional[dict] = None,
    station_overrides_cache: Optional[list] = None,
    station_preemptions_cache: Optional[list] = None,
    perf: Optional[dict] = None,
    rule_seq_cursors: Optional[dict] = None,
    pass_window_start: Optional[datetime.datetime] = None,
    bleed_ctx: Optional[dict] = None,
) -> Optional[int]:
    """If a programming override starts at this slot (within
    schedule_increment tolerance), persist the override block and
    return the override's duration in seconds. Otherwise None.

    Mirrors V1's behavior: ProgrammingIO finds the override,
    pick_for_slot picks content from the tag_pool with
    min_days_between_repeats logic, the resulting block is
    persisted with override_id set so consumers (UI, audit,
    title resolver) can identify it.

    Slots inside the override's duration are added to
    cancelled_slot_times so the main loop skips them.
    """
    # Phase 10E: prog_io is now constructed ONCE by generate_range_v2
    # outside its write transaction (avoiding the SQLite lock cascade).
    # Falling through to a fresh construct here is preserved as a
    # defensive fallback for callers that don't pass it (none in
    # the V2 codebase today).
    if prog_io is None:
        try:
            from krevon.programming_io import ProgrammingIO
            prog_io = ProgrammingIO()
        except Exception:
            return None  # programming overlay unavailable
    try:
        from krevon.programming.picker import pick_for_slot
    except Exception:
        return None  # programming overlay unavailable

    tolerance_minutes = slot_seconds // 60
    # Hot-path optimization (2026-05-09): if the caller pre-loaded the
    # station's enabled overrides, do the per-slot match in memory.
    # Empty cache means "no overrides" → fast return without any
    # filtering work. Falls through to the DB path when no cache was
    # passed (e.g. callers other than generate_range_v2).
    if station_overrides_cache is not None:
        if not station_overrides_cache:
            return None
        overrides = _match_override_in_memory(
            station_overrides_cache, slot_dt, tolerance_minutes,
        )
    else:
        try:
            overrides = prog_io.find_overrides_starting_at(
                station_name, slot_dt,
                tolerance_minutes=tolerance_minutes,
            )
        except Exception as exc:
            import logging as _lm
            _lm.getLogger("krevon.scheduler_v2").warning(
                "override lookup failed at %s: %s", slot_dt, exc,
            )
            return None
    if not overrides:
        return None

    preempt = station_preemptions_cache
    if preempt is None:
        try:
            preempt = prog_io.list_preemptions(station_name)
        except Exception:
            preempt = []
    override = _resolve_contested_override(overrides, preempt, slot_dt,
                                           station_rules_cache)
    if override["source_type"] not in ("tag_pool", "show", "specific_item", "folder"):
        # Future source types — V2 doesn't yet handle
        return None
    # Authored dark hours: rules yield unless the save-time answer was
    # "wake the station just for this" (airs_when_offair); a MANUAL
    # override always airs — the most deliberate act wins, then the
    # sign-off resumes (2026-09-26).
    if dark_cell:
        _ru = override.get("rule_uuid")
        if _ru:
            _rule_row = (station_rules_cache or {}).get(_ru)
            if _rule_row is None and prog_io is not None:
                try:
                    _rule_row = prog_io.get_rule(_ru)
                except Exception:  # noqa: BLE001
                    _rule_row = None
            if not (_rule_row and _rule_row.get("airs_when_offair")):
                return None   # sign-off wins; the conf path lays dark

    # Phase 6a: ``duration_minutes`` is the AUTHORED slot duration —
    # used as the off-air fallback length when the picked content's
    # extended block would collide with a later hard pin
    # (§8 Q1 LOCKED: off-air slot's original duration with audit).
    # The actual block end is content-driven, computed AFTER pick
    # below. See KREVON_OVERRIDES_REDESIGN.md §2 (Type 1) + §5.
    authored_duration_min = override["duration_minutes"]
    authored_duration_seconds = authored_duration_min * 60
    # A fill laid on the station's own grid (one chunk per cell) has no
    # authored unit: its chunks are just where the system looks next. A
    # fill whose slot length the user set longer (60 / 90 / 120-minute
    # chunks) is different — each chunk start is a time the user's own
    # arithmetic chose, :30 included, and the chunk is a real window.
    _system_grid_fill = (override.get("rule_kind") == "fill"
                         and authored_duration_seconds <= slot_seconds)

    min_days = int(override.get("min_days_between_repeats") or 7)
    # Build the LRU map from:
    #   (a) other overrides this generation pass already resolved to
    #       (in_flight_picks — populated below on success),
    #   (b) committed liquid_blocks override picks within ±min_days
    #       of this slot at the same station (each path → its
    #       commit slot_dt), so re-runs of generate respect prior
    #       commits and adjacent slots across batched generations
    #       see consistent state.
    recent: dict = dict(in_flight_picks or {})
    import time as _t
    _t0_history = _t.perf_counter()
    try:
        committed = _load_recent_override_picks_lru(
            cur, station_name, slot_dt, min_days,
        )
        # Keep the most-recent datetime if a path appears in both
        # in-flight and committed history.
        for p, dt in committed.items():
            prev = recent.get(p)
            if prev is None or dt > prev:
                recent[p] = dt
    except Exception as _exc:
        import logging as _lm
        _lm.getLogger("krevon.scheduler_v2").debug(
            "override-picks history load failed at %s: %s", slot_dt, _exc,
        )
    if perf is not None:
        perf["ov_history"] = perf.get("ov_history", 0.0) + (_t.perf_counter() - _t0_history)

    _t0_pick = _t.perf_counter()
    # Pre-pick envelope for FILL chunks: distance to the first
    # authored boundary (another rule's override, conf content, or
    # dark cells). The pickers then choose content that fits, so
    # fills stop drawing overlong episodes against an appointment.
    fill_envelope = None
    fill_boundary = None
    if override.get("rule_kind") == "fill":
        fill_boundary = _fill_pin_boundary(
            override=override, slot_dt=slot_dt,
            horizon_dt=slot_dt + datetime.timedelta(hours=8),
            station_overrides_cache=station_overrides_cache,
            station_conf=station_conf, slot_seconds=slot_seconds,
            preemptions=preempt, rules_by_uuid=station_rules_cache)
        if fill_boundary is not None:
            fill_envelope = int((fill_boundary - slot_dt).total_seconds())
        # Broadcast alignment (2026-09-26): the system never
        # STARTS hour-class content on the half hour, and movies
        # always start on the hour — so a fill chunk at :30 only
        # picks half-hour-class content (<=35 min). Authored slots
        # are exempt: the schedule author chose that time on purpose.
        if slot_dt.minute != 0 and _system_grid_fill:
            _align_cap = 35 * 60
            fill_envelope = (min(fill_envelope, _align_cap)
                             if fill_envelope else _align_cap)
    # Is the wall ahead an in-order show this fill must never run into
    # (2026-10-06)? Then the pick has to END before it — no
    # long-film release, packing near it, the station fill for a gap
    # nothing fits.
    _show_wall = False
    if fill_boundary is not None and station_rules_cache:
        _me_rule = station_rules_cache.get(override.get("rule_uuid"))
        for _h in _match_override_in_memory(
                station_overrides_cache or [], fill_boundary, 0):
            if _h.get("rule_uuid") != override.get("rule_uuid") \
                    and _shows_wall_against(
                        _me_rule, station_rules_cache.get(_h.get("rule_uuid"))):
                _show_wall = True
                break
    # sequence_key persisted on the block: NULL for tag-pool picks;
    # set for rule-compiled sequential show picks so the airtime-credit
    # agent advances the rule's episode cursor when the block airs.
    override_sequence_key = None
    _cursors_before_pick = (dict(rule_seq_cursors)
                            if rule_seq_cursors is not None else None)
    if override["source_type"] == "specific_item":
        # One exact library item ("movie night is THIS movie",
        # 2026-09-26) — no pool, no LRU, no cursor. Content-driven
        # block end + reel padding behave exactly like any pick.
        content = None
        try:
            from types import SimpleNamespace as _SNS

            from krevon.db_util import connect_db as _cdb3
            from krevon.station_manager import StationManager as _SM3
            with _cdb3(_SM3().server_conf["db_path"]) as _lc:
                _cur3 = _lc.cursor()
                _cur3.execute(
                    "SELECT realpath, title, duration FROM library_entries "
                    " WHERE id = ? AND realpath IS NOT NULL",
                    (int(override["source_ref"]),))
                _row3 = _cur3.fetchone()
                _cur3.close()
            if _row3:
                content = _SNS(path=_row3[0], realpath=_row3[0],
                               title=_row3[1] or _row3[0],
                               duration=float(_row3[2] or 0))
        except Exception:  # noqa: BLE001
            content = None
    elif override["source_type"] in ("show", "folder"):
        # Programming-rule compiled override (Lineup, 2026-09-24):
        # the show's next-up episode (sequential, cursor-ordered) or a
        # repeat-spaced random episode (shuffle). Order/anchor live on
        # the owning programming_rules row (rule_uuid).
        content, override_sequence_key = _pick_show_rule_content(
            override=override,
            station_name=station_name,
            recent=recent,
            rule_seq_cursors=rule_seq_cursors,
            slot_dt=slot_dt,
            tail_before_dt=pass_window_start,
            prog_io=prog_io,
            station_conf=station_conf,
            authored_seconds=authored_duration_seconds,
            cur=cur,
            envelope_seconds=fill_envelope,
        )
    else:
        content = pick_for_slot(
            tag_name=override["source_ref"],
            slot_duration_seconds=authored_duration_seconds,
            when=slot_dt,
            min_days_between_repeats=min_days,
            recent_picks=recent,
            prog_io=prog_io,
            station_name=station_name,
        )
        # The window a pick must fit: the distance to the next wall, or
        # the authored slot. NOT a grid fill's own 30-minute chunk — with
        # no wall in sight that "window" made every hour show on the
        # hour look too long, pass over twice and air on the third try
        # (review 2026-10-03).
        _fit_room = _pool_fit_room(
            fill_envelope or (None if _system_grid_fill
                              else authored_duration_seconds),
            station_conf)
        # Near an in-order show, pack: the pick that leaves the least
        # room before it (B, 2026-10-06) — a 97-minute film at
        # 17:00 left 19:00-20:00 to the station fill where a 2h50 one
        # ends on time.
        _pack = bool(_show_wall and _fit_room
                     and _fit_room <= PACK_BEFORE_SHOW_S)
        if (content is not None and _fit_room
                and (float(content.duration or 0) > _fit_room or _pack)):
            # Walk the ranking for the best-ranked candidate that FITS
            # its window (commercials shrink to whatever room is left).
            # Measured against the authored window too, not only a
            # yield envelope: a 2-hour movie slot with no wall drew
            # Blue Velvet (120.5 min), which rounded the block up to 3
            # hours — 59 minutes of filler, two T.J. Hooker airings
            # pushed out (Crime TV, span-fill review 2026-10-02). When
            # nothing in the pool fits, the pick stands (overrun rules
            # below).
            try:
                from krevon.programming.picker import pick_candidates_for_slot
                ranked = pick_candidates_for_slot(
                    tag_name=override["source_ref"],
                    when=slot_dt,
                    min_days_between_repeats=min_days,
                    recent_picks=recent,
                    prog_io=prog_io,
                    slot_duration_seconds=authored_duration_seconds,
                    station_name=station_name,
                ) or []
                fits = [c for c in ranked
                        if float(c.duration or 0) <= _fit_room]
                fit = fits[0] if fits else None
                if _pack and fits:
                    # Packing never buys a repeat: nothing that aired
                    # within PACK_FRESH_DAYS (a 7-day window empties a
                    # 40-film pool that airs ~10 a day).
                    _fresh = [c for c in fits if not _aired_within(
                        cur, station_name, c, slot_dt, PACK_FRESH_DAYS,
                        recent)]
                    _top = (_fresh or fits)[:PACK_CANDIDATES]
                    fit = min(_top, key=lambda c: (
                        _pack_leftover(_fit_room, c, slot_seconds),
                        _top.index(c)))
                # Starvation guard (otherwise it would never air):
                # the ranking keeps a long film on top, so fit-first
                # alone would skip it forever. It is passed over at
                # most FIT_SKIPS_BEFORE_AIRING times; then it airs and
                # the slot extends as before. Skips are logged in
                # schedule_decisions, so the count spans extender
                # passes and regens (a regen re-logs its own window in
                # slot order).
                #
                # The guard is for a film too long for its AUTHORED
                # window. It must never release content against the
                # half-hour alignment cap: there the long pick isn't
                # starving, it simply belongs on the hour, where it
                # fits. Counting those passes let hour shows air at
                # :30 after two skips (my regression, e544422: Random
                # TV went from 1 misaligned block in 8 days to 49 —
                # found 2026-10-03). At a :30 fill chunk the fitting
                # pick always wins and no skip is counted.
                _aligning = _system_grid_fill and slot_dt.minute != 0
                if fit is not None and (_aligning or _show_wall):
                    # never released across an in-order show either:
                    # long films get their turns where there is room
                    content = fit
                elif fit is not None and _fit_skips_before(
                        cur, station_name, content, slot_dt) \
                        < FIT_SKIPS_BEFORE_AIRING:
                    _log_fit_skip(cur, station_name, content, fit, slot_dt)
                    content = fit
            except Exception:  # noqa: BLE001
                pass
    # THE HOUR RULE (2026-10-03, firm): hour-long shows never start on
    # the half hour unless the user authored it that way; the system
    # must never cause that — movies too. When
    # a block ends at :30 and this fill has nothing half-hour-sized to
    # offer (an hour-show pool, a movie pool, a sequential show's next
    # episode), the half hour goes to the station's FALLBACK POOL and
    # the fill resumes on the hour. This replaces the 2026-09-26 escape
    # hatch, which aired the hour show at :30 and logged it (95 such
    # blocks in the live schedule: Drama TV, Fright TV and others).
    # The pick is discarded untouched: in-pass show cursors are put
    # back, so the episode airs at its next on-the-hour chunk. Only if
    # the fallback pool has nothing that fits does the old path run.
    #
    # Grid fills only. A fill with a longer slot length the user set has
    # no chunk at the next :00 to resume on — handing its :30 chunks to
    # the fallback pool meant the show never aired at all (review
    # 2026-10-03); those starts are the user's own.
    if (_system_grid_fill and slot_dt.minute != 0
            and content is not None
            and float(content.duration or 0) > HALF_HOUR_CLASS_SECONDS):
        _resume = None
        try:
            from krevon.station_manager import StationManager as _SMf
            _resume = _phase6a_try_fill_gap_with_fallback(
                cur=cur, station_name=station_name,
                station_conf=station_conf,
                server_conf=_SMf().server_conf,
                slot_dt=slot_dt,
                end_dt_window=slot_dt + datetime.timedelta(
                    seconds=slot_seconds),
                explicit_gap_end=slot_dt + datetime.timedelta(
                    seconds=slot_seconds),
                slot_seconds=slot_seconds, catalog=catalog,
                in_flight_picks=in_flight_picks, prog_io=prog_io)
        except Exception:  # noqa: BLE001 — fall back to the old path
            _resume = None
        if _resume is not None and _resume > slot_dt:
            if rule_seq_cursors is not None \
                    and _cursors_before_pick is not None:
                rule_seq_cursors.clear()
                rule_seq_cursors.update(_cursors_before_pick)
            try:
                cur.execute(
                    "INSERT INTO schedule_decisions (station, slot_start, "
                    "decision_kind, rationale, details_json) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (station_name, slot_dt, "fill_half_hour_to_fallback",
                     f"{getattr(content, 'title', None) or '?'} "
                     f"({float(content.duration or 0) / 60:.0f}m) would "
                     "have started on the half hour — the fallback pool "
                     "takes this half hour and it starts on the hour.",
                     json.dumps({"rule_uuid": override.get("rule_uuid"),
                                 "held_path": getattr(content, "path",
                                                      None)})))
            except Exception:  # noqa: BLE001
                pass
            return int((_resume - slot_dt).total_seconds())

    # OVERRUN LADDER step 2 (2026-10-06): an episode past its
    # slot by less than its end credits ends inside the credits — at
    # the later of the credits start and the last spoken word
    # (krevon/credits_cut.py: "if it errs, it does so inside the
    # credits") — instead of taking the next slot. Downstream the
    # picked item simply IS the shorter length; the plan builder stops
    # the feature at `trim_to`.
    _ladder_env = None
    for _cand in (fill_envelope, authored_duration_seconds):
        if _cand:
            _ladder_env = (_cand if _ladder_env is None
                           else min(_ladder_env, _cand))
    if (content is not None and _ladder_env
            and float(content.duration or 0) > _ladder_env
            and getattr(content, "realpath", None)):
        try:
            from krevon.credits_cut import safe_cut
            _cut = safe_cut(content.realpath, float(content.duration))
        except Exception:  # noqa: BLE001
            _cut = None
        if _cut and _cut <= _ladder_env:
            try:
                import copy as _copy
                _full = float(content.duration)
                _trimmed = _copy.copy(content)
                _trimmed.duration = _cut
                _trimmed.trim_to = _cut
                content = _trimmed
                cur.execute(
                    "INSERT INTO schedule_decisions (station, slot_start, "
                    "decision_kind, rationale, details_json) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (station_name, slot_dt, "overrun_credits_trimmed",
                     f"{getattr(content, 'title', None) or '?'} runs "
                     f"{_full / 60:.1f}m, {_full - _ladder_env:.0f}s past "
                     f"its slot — it ends inside its credits "
                     f"({_full - _cut:.0f}s of them cut) and keeps its "
                     "slot.",
                     json.dumps({"rule_uuid": override.get("rule_uuid"),
                                 "path": content.realpath,
                                 "full_seconds": round(_full, 1),
                                 "cut_seconds": round(_cut, 1)})))
            except Exception:  # noqa: BLE001
                pass

    # OVERRUN LADDER step 3 — run long and catch up (2026-10-06):
    # a single episode at most overrun_bleed_max_minutes
    # past its slot keeps the slot, plays straight through it, and its
    # extra minutes open the next block (krevon/scheduler_v2/bleed.py).
    # The main loop runs it as a trial: if the blocks after can't give
    # the minutes back out of their commercial time by the deadline,
    # everything rolls back and this slot is redone the old way
    # (bleed_ctx["no_bleed"]), which displaces.
    _bleed = None
    if (bleed_ctx is not None and bleed_ctx.get("enabled")
            and content is not None and _ladder_env
            and float(content.duration or 0) > _ladder_env
            and slot_dt not in bleed_ctx.get("no_bleed", ())
            and len(tuple(getattr(content, "stack", None) or ())) <= 1
            and getattr(content, "realpath", None)
            and int(_ladder_env) % int(slot_seconds) == 0):
        _over = float(content.duration) - float(_ladder_env)
        _bentry = None
        if _over <= float(bleed_ctx.get("max_seconds") or 0) \
                and catalog is not None:
            try:
                _bentry = catalog.entry_by_fpath(content.realpath)
            except Exception:  # noqa: BLE001
                _bentry = None
        # Into this rule's OWN next chunk only for a multi-show pool,
        # whose next pick is a fresh, usually shorter, show (Sitcom TV:
        # Archer at 16:02 beats Blackadder taking an hour with 27
        # minutes of ads). A single-show stretch's next chunk is just
        # its next long episode: there the episode takes the hour as
        # ordinary day-part behavior (Drama TV trial 2026-10-06 — a
        # Beef bleed made the next chunk overrun and push Nurse Jackie
        # out).
        if (_bentry is not None and override.get("rule_uuid")
                and override.get("source_type") == "show"):
            _next = _match_override_in_memory(
                station_overrides_cache or [],
                slot_dt + datetime.timedelta(seconds=int(_ladder_env)), 0)
            if _next and _next[0].get("rule_uuid") == override["rule_uuid"]:
                _bentry = None
        if _bentry is not None:
            _bleed = {"env": int(_ladder_env), "over": _over,
                      "path": _bentry.path}

    # Nothing this fill has ends before the in-order show ahead (A,
    # 2026-10-06: a movie that can't fit before it means station
    # fill): the gap up to the show goes to
    # the station's fallback pool, the pick is put back, and the show
    # airs on time. A few minutes over still runs long and catches up
    # (_bleed) like any overrun.
    if (_show_wall and content is not None and _bleed is None
            and fill_boundary is not None
            and float(content.duration or 0)
            > (fill_boundary - slot_dt).total_seconds()):
        _resume = None
        try:
            from krevon.station_manager import StationManager as _SMs
            _resume = _phase6a_try_fill_gap_with_fallback(
                cur=cur, station_name=station_name,
                station_conf=station_conf,
                server_conf=_SMs().server_conf,
                slot_dt=slot_dt, end_dt_window=fill_boundary,
                explicit_gap_end=fill_boundary,
                slot_seconds=slot_seconds, catalog=catalog,
                in_flight_picks=in_flight_picks, prog_io=prog_io)
        except Exception:  # noqa: BLE001 — fall through to the old path
            _resume = None
        if _resume is not None and _resume > slot_dt:
            if rule_seq_cursors is not None \
                    and _cursors_before_pick is not None:
                rule_seq_cursors.clear()
                rule_seq_cursors.update(_cursors_before_pick)
            try:
                cur.execute(
                    "INSERT INTO schedule_decisions (station, slot_start, "
                    "decision_kind, rationale, details_json) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (station_name, slot_dt, "fill_gap_before_show_to_fallback",
                     f"{getattr(content, 'title', None) or '?'} "
                     f"({float(content.duration or 0) / 60:.0f}m) would run "
                     f"into the in-order show at "
                     f"{fill_boundary.strftime('%H:%M')} — the station fill "
                     f"takes {slot_dt.strftime('%H:%M')}–"
                     f"{_resume.strftime('%H:%M')} and the show airs on time.",
                     json.dumps({"rule_uuid": override.get("rule_uuid"),
                                 "held_path": getattr(content, "path",
                                                      None)})))
            except Exception:  # noqa: BLE001
                pass
            return int((_resume - slot_dt).total_seconds())

    # OVERRUN CONSUME (2026-09-27: rules act like authored cells, per
    # the long-settled consumption rules): when nothing
    # fits the yield-boundary — a sequential fill's fixed next-up ran
    # long, or a pool has nothing short enough — the authored content
    # AIRS and consumes forward, Scenario A/B/E style: the beheaded
    # peer chunk is cancelled (displacement logs it, its in-order
    # episode ripples via the untouched cursor), breaks pad the
    # remainder. Appointments, authored conf and sign-off stay hard
    # walls: when THEY block the span, the overrunner cancels itself
    # into the filler reel instead (the resolver's own last resort).
    overrun_consume = False
    # Trigger on the AUTHORED unit too, not just the yield envelope: a
    # narrow carve over a broad background often has NO yield wall at
    # all (all rivals broader → envelope None), and its overruns were
    # silently skipping the consume path — no audit, no whole-chunk
    # cancellation (review 2026-09-27 P2). Overrun = content exceeds
    # whichever is smaller: the wall distance or the rule's own chunk.
    _trigger_env = None
    for _cand in (fill_envelope, authored_duration_seconds):
        if _cand:
            _trigger_env = (_cand if _trigger_env is None
                            else min(_trigger_env, _cand))
    if (override.get("rule_kind") == "fill" and content is not None
            and _bleed is None
            and _trigger_env
            and float(content.duration or 0) > _trigger_env):
        hard_boundary = _fill_pin_boundary(
            override=override, slot_dt=slot_dt,
            horizon_dt=slot_dt + datetime.timedelta(hours=8),
            station_overrides_cache=station_overrides_cache,
            station_conf=station_conf, slot_seconds=slot_seconds,
            preemptions=preempt, rules_by_uuid=station_rules_cache,
            consume=True)
        # No wall found means "no wall within the SEARCH HORIZON",
        # never "no wall at all" — the horizon itself becomes the cap,
        # or an unbounded consumption could cross a later appointment
        # and the consume probe-loop below would have no finite bound
        # (Review 2026-09-27, P0 #1/#3).
        if hard_boundary is None:
            hard_boundary = slot_dt + datetime.timedelta(hours=8)
        hard_env = int((hard_boundary - slot_dt).total_seconds())
        if float(content.duration or 0) <= hard_env:
            overrun_consume = True
            fill_boundary = hard_boundary
            fill_envelope = hard_env
            try:
                cur.execute(
                    """
                    INSERT INTO schedule_decisions
                        (station, slot_start, decision_kind, rationale,
                         details_json)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        station_name, slot_dt, "fill_overrun_consumed",
                        f"{getattr(content, 'title', None) or '?'} runs "
                        f"{float(content.duration or 0) / 60:.0f}m — longer than "
                        "its window; it airs and consumes forward "
                        "(the beheaded chunk is cancelled and its "
                        "episode moves to its next airing).",
                        json.dumps({
                            "rule_uuid": override.get("rule_uuid"),
                            "content_seconds": float(content.duration or 0),
                        }),
                    ),
                )
            except Exception:  # noqa: BLE001
                pass
    if perf is not None:
        perf["ov_pick"] = perf.get("ov_pick", 0.0) + (_t.perf_counter() - _t0_pick)
    if content is None:
        # Picker couldn't produce content; let the catalog path fill
        return None

    # Alignment audit: a :30 fill chunk that STILL holds hour-class
    # content means nothing shorter existed in the pool — visible in
    # the decisions log rather than silently violating the standard.
    if (override.get("rule_kind") == "fill" and slot_dt.minute != 0
            and content is not None
            and float(content.duration or 0) > 35 * 60):
        try:
            cur.execute(
                """
                INSERT INTO schedule_decisions
                    (station, slot_start, decision_kind, rationale,
                     details_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (station_name, slot_dt, "fill_misaligned_pick",
                 f"half-hour chunk holds hour-class content "
                 f"({content.title or '?'}, "
                 f"{int(float(content.duration or 0) // 60)} min) — "
                 f"nothing half-hour-class was available in the pool.",
                 json.dumps({"duration_seconds": float(content.duration or 0)})),
            )
        except Exception:  # noqa: BLE001
            pass

    # Phase 6a layer 2 — content-driven block end.
    # Pre-Phase-6a, the override block ran exactly authored_duration
    # seconds. The picker silently dropped any candidate whose
    # duration exceeded that. Layer 1 dropped the picker's filter;
    # layer 2 makes the block END align to the picked content's
    # actual duration, rounded up to the next cell boundary, so the
    # full content airs cleanly.
    block_seconds = _phase6a_compute_block_seconds(
        content_seconds=content.duration,
        slot_seconds=slot_seconds,
        authored_duration_seconds=authored_duration_seconds,
    )
    if _bleed is not None:
        block_seconds = _bleed["env"]      # keeps its slot; the rest carries
    end_dt = block_end(slot_dt, block_seconds)

    # A block ends at its NATURAL end — content plus its commercials,
    # rounded to the grid — and never pads onward to a "clean"
    # boundary (2026-10-03: if an overrun fits better with natural
    # commercial fill to a half hour, the remaining half hour goes to
    # the fallback pool). The 2026-05-10 pad-through-
    # "continued"-cells step is retired: it gave Blue Velvet 58 minutes
    # of ads in a 3-hour block and a 20-minute Scrubs a 60-minute one.
    # What follows the block is decided by whoever owns the next cell:
    # a rule's chunk (the hour rule above keeps it on the hour), or,
    # for an orphaned old-grid "continued" cell, the fallback pool
    # (the main loop's orphan branch).
    block_seconds = int(real_seconds(slot_dt, end_dt))

    # Fills never displace authored content (2026-09-26) —
    # hard guarantee behind the fit-first pick: if the block still
    # crosses the boundary (nothing fit, or a sequential fill's fixed
    # next-up ran long), cap it there. The cut lands on the
    # background fill, never on the appointment / authored grid.
    if override.get("rule_kind") == "fill" and fill_boundary is not None \
            and end_dt > fill_boundary:
        cur.execute(
            """
            INSERT INTO schedule_decisions
                (station, slot_start, decision_kind, rationale,
                 details_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                station_name,
                slot_dt,
                "fill_capped_at_authored_boundary",
                f"fill block ({content.title or '?'}) capped at "
                f"{fill_boundary.strftime('%H:%M')} — authored content "
                f"starts there and fills never displace it.",
                json.dumps({
                    "fill_override_id": override["id"],
                    "capped_from": end_dt.isoformat(),
                    "capped_to": fill_boundary.isoformat(),
                }),
            ),
        )
        end_dt = fill_boundary
        block_seconds = int(real_seconds(slot_dt, end_dt))

    # Phase 6a — displacement detection (rule 2026-05-10
    # afternoon). The earlier override has priority and its
    # content-driven block fires AS AUTHORED. Any later override
    # whose start cell falls within our extension is "displaced":
    # it doesn't fire (because its start cell ends up in
    # cancelled_slot_times via the slot_count loop below), and its
    # slot falls back to whatever the day_block authors at the
    # cell where the loop next resumes. This mirrors normal
    # overrun/bleed rules for authored content — earlier blocks
    # win, later blocks yield.
    #
    # Before the correction, layer 2a checked this same list and
    # SKIPPED the earlier override on collision (creating
    # unauthored off-air at the earlier slot). Decision: that
    # was wrong; later overrides are not hard pins, they're
    # displacement candidates. We log the displacement(s) so
    # operators can see WHY the later override didn't fire, but
    # we keep building the earlier block.
    # (Retired 2026-10-03, with the hour rule: an overrunning block used
    # to be stretched to the END of any peer fill chunk it beheaded, "so
    # no orphaned span can fall to dark" — a 62-minute episode ahead of a
    # peer's 60-minute chunk became a two-hour block with 58 minutes of
    # ads. A block ends at its natural end now; the beheaded chunk is
    # still cancelled whole (slot_count below, logged as a displacement)
    # and what is left of its time goes to the fallback pool like any
    # other leftover half hour.)
    displaced = _phase6a_find_displaced_overrides(
        our_override_id=override["id"],
        slot_dt=slot_dt,
        end_dt=end_dt,
        station_overrides_cache=station_overrides_cache,
        slot_seconds=slot_seconds,
    )
    for d in displaced:
        # A rule's block running through its OWN later chunks is not a
        # displacement — a 48-minute episode in an hour simply covers
        # the fill's :30 chunk. Those were 987 of 1,199 "displaced"
        # records in the upcoming schedule (audit 2026-10-03), burying
        # the real ones: one rule's block pushing out another's.
        if d.get("rule_uuid") and d["rule_uuid"] == override.get("rule_uuid"):
            continue
        cur.execute(
            """
            INSERT INTO schedule_decisions
                (station, slot_start, decision_kind, rationale, details_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                station_name,
                d["would_have_started_at"],
                "override_displaced_by_earlier_extension",
                f"override_id={d['override_id']} "
                f"({d.get('label') or d.get('source_ref') or '?'}) was "
                f"displaced by override_id={override['id']} "
                f"({override.get('label') or content.title or '?'}) "
                f"running from {slot_dt.strftime('%H:%M')} to "
                f"{end_dt.strftime('%H:%M')}. It does not air at that "
                f"time; the schedule resumes at "
                f"{end_dt.strftime('%H:%M')}.",
                json.dumps({
                    "displacing_override_id": override["id"],
                    "displaced_override_id": d["override_id"],
                    "displacing_block_start": slot_dt.isoformat(),
                    "displacing_block_end": end_dt.isoformat(),
                    "displaced_would_have_started_at": (
                        d["would_have_started_at"].isoformat()
                    ),
                }),
            ),
        )

    # Record this pick so subsequent override slots in the same
    # generation pass see it.
    _stack = tuple(getattr(content, "stack", None) or ())
    if in_flight_picks is not None:
        if len(_stack) > 1:
            for _cb in _stack:
                in_flight_picks[_cb.realpath] = slot_dt
        else:
            in_flight_picks[content.path] = slot_dt

    # Title resolution. Manual overrides keep their operator-authored
    # label ("saturday afternoon movies"). Rule-compiled overrides
    # always carry a label (the rule's show/tag name), but for conf
    # parity the BLOCK shows the episode title ("The Crystal Skull",
    # not "The A-Team") — the label belongs on the rule card, and the
    # guide + info banner read block titles.
    _t0_title = _t.perf_counter()
    if override.get("rule_uuid"):
        title = (
            (getattr(content, "title", None) or "").strip()
            or override.get("label")
            or override["source_ref"]
        )
    elif override.get("label"):
        title = override["label"]
    else:
        try:
            from krevon.programming.title_resolver import resolve_title
            lookup_path = (
                getattr(content, "realpath", None)
                or getattr(content, "path", None)
                or content.title
            )
            title = resolve_title(lookup_path)
        except Exception:
            title = content.title
    if len(_stack) > 1:
        # Conf STACK title: every episode by name (guide honesty —
        # see _stack_display_title). Each stacked pick resolves
        # through the same title path as the primary.
        _stitles = []
        for _cb in _stack:
            try:
                from krevon.programming.title_resolver import \
                    resolve_title as _rt
                _stitles.append(_rt(
                    getattr(_cb, "realpath", None)
                    or getattr(_cb, "path", None) or _cb.title))
            except Exception:  # noqa: BLE001
                _stitles.append(getattr(_cb, "title", "") or "")
        title = _stack_display_title(_stitles) \
            or f"{title} (+ {len(_stack) - 1} more)"
    if perf is not None:
        perf["ov_title"] = perf.get("ov_title", 0.0) + (_t.perf_counter() - _t0_title)

    # Build a real plan_json via the V1 LiquidBlock pipeline. Stacked
    # picks reuse the conf path's stack-aware builder so every
    # feature gets its own sub-plan + trailing commercial pod.
    _t0_plan = _t.perf_counter()
    if len(_stack) > 1:
        plan_json_value = (
            _build_stacked_plan_json(
                content_blocks=_stack,
                start_dt=slot_dt,
                end_dt=end_dt,
                title=title,
                catalog=catalog,
            ) if catalog is not None else json.dumps([])
        )
    else:
        if _bleed is not None:
            # The episode plays straight through its slot — no ads to
            # give back — and what's left of it opens the next block.
            _span = float(real_seconds(slot_dt, end_dt))
            from krevon.credits_cut import with_credits_at
            plan_json_value = json.dumps(with_credits_at([{
                "path": _bleed["path"], "skip": 0, "duration": _span,
                "is_stream": False, "content_type": "feature",
                "media_type": "video"}],
                squeeze_station=bool(station_conf.get("squeeze_credits"))))
            bleed_ctx["started"] = {
                "slot_dt": slot_dt, "end_dt": end_dt,
                "title": getattr(content, "title", None) or "?",
                "carry": {"path": _bleed["path"], "skip": _span,
                          "seconds": float(content.duration) - _span,
                          "media_type": "video"},
            }
        else:
            plan_json_value = _build_plan_json(
                realpath=content.realpath,
                start_dt=slot_dt,
                end_dt=end_dt,
                title=title,
                catalog=catalog,
                trim_to=getattr(content, "trim_to", None),
            )
    if perf is not None:
        perf["ov_plan"] = perf.get("ov_plan", 0.0) + (_t.perf_counter() - _t0_plan)

    # Look up library_entries.id(s) for content_json (same shape as
    # the conf path: bare id for one feature, id list for a stack).
    _t0_libid = _t.perf_counter()
    from krevon.library_io import LibraryIO
    from krevon.db_util import connect_db as _connect_db
    _rps = ([cb.realpath for cb in _stack]
            if len(_stack) > 1 else [content.realpath])
    with _connect_db(LibraryIO().db_path) as lconn:
        lcur = lconn.cursor()
        lcur.execute(
            "SELECT realpath, id FROM library_entries "
            f"WHERE realpath IN ({','.join('?' for _ in _rps)})",
            _rps,
        )
        _id_by_rp = {r[0]: r[1] for r in lcur.fetchall()}
        lcur.close()
    if perf is not None:
        perf["ov_libid"] = perf.get("ov_libid", 0.0) + (_t.perf_counter() - _t0_libid)
    _ids = [_id_by_rp[rp] for rp in _rps if rp in _id_by_rp]
    if not _ids:
        content_json = json.dumps([])
    elif len(_stack) > 1:
        content_json = json.dumps(_ids)
    else:
        content_json = json.dumps(_ids[0])

    _t0_insert = _t.perf_counter()
    # Audit row for the override decision. Phase 6a logs both the
    # AUTHORED slot duration (operator's intent — kept for backward
    # readability) AND the actual content-driven block duration
    # (so debugging "why is this block 150m when the override said
    # 120m?" is one query away).
    block_min = block_seconds // 60
    content_min = (
        int(content.duration / 60)
        if content.duration is not None else None
    )
    cur.execute(
        """
        INSERT INTO schedule_decisions
            (station, slot_start, decision_kind, rationale, details_json)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            station_name,
            slot_dt,
            "override_applied",
            f"override_id={override['id']}: {title} "
            f"({block_min}m block; content={content_min}m; "
            f"authored={authored_duration_min}m; "
            f"tag_pool='{override['source_ref']}')",
            json.dumps({
                "override_id": override["id"],
                "title": title,
                # Phase 6a: keys preserved for back-compat
                # (consumers reading audit rows still find them).
                "duration_min": block_min,
                "authored_duration_min": authored_duration_min,
                "content_duration_min": content_min,
                "tag_pool": override["source_ref"],
            }),
        ),
    )
    decision_id = cur.lastrowid

    # Persist the override block (override_id IS set so consumers
    # can identify override-derived blocks). Phase 6a: slot_count
    # is derived from the content-driven block_seconds, NOT the
    # authored duration.
    slot_count = max(1, (block_seconds + slot_seconds - 1) // slot_seconds)
    cur.execute(
        """
        INSERT INTO liquid_blocks (
            station, liquid_type, start_time, end_time,
            break_strategy, title, sequence_key, break_info,
            content_json, plan_json, count_credited, override_id,
            block_kind, slot_count, decision_id, last_modified_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(station, start_time) DO UPDATE SET
            liquid_type      = excluded.liquid_type,
            end_time         = excluded.end_time,
            break_strategy   = excluded.break_strategy,
            title            = excluded.title,
            sequence_key     = excluded.sequence_key,
            break_info       = excluded.break_info,
            content_json     = excluded.content_json,
            plan_json        = excluded.plan_json,
            override_id      = excluded.override_id,
            block_kind       = excluded.block_kind,
            slot_count       = excluded.slot_count,
            decision_id      = excluded.decision_id,
            last_modified_at = excluded.last_modified_at
        """,
        (
            station_name,
            "LiquidBlock",
            slot_dt,
            end_dt,
            "standard",
            title,
            override_sequence_key,  # NULL for tag-pool; set for rule
                                    # sequential picks (cursor advances
                                    # at air time via credit agent)
            None,
            content_json,
            plan_json_value,
            0,
            override["id"],      # ← THE override_id linkage
            BlockKind.CONTENT.value,
            slot_count,
            decision_id,
            datetime.datetime.now(),
        ),
    )

    if perf is not None:
        perf["ov_insert"] = perf.get("ov_insert", 0.0) + (_t.perf_counter() - _t0_insert)

    # Mark the override's other slots as consumed so main loop skips
    # them. Phase 6a: slot_count covers the content-driven extension,
    # so cells past the originally-authored slot but within the
    # extended block are correctly cancelled.
    for i in range(1, slot_count):
        cancelled_slot_times.add(
            slot_dt + datetime.timedelta(seconds=slot_seconds * i)
        )

    return block_seconds


def _persist_overrunning_cancel(
    *,
    cur,
    station_name: str,
    slot_dt: datetime.datetime,
    slot_seconds: int,
    primary,  # ContentBlock — the cancelled overrunning show
    seq_name: str,
    tag_path: str,
    rationale: str,
):
    """Q5 last-resort OVERRUNNING_CANCEL persistence: write a
    PLAYABLE block in primary's slot. Audit log records that the
    primary's sequence ep was cancelled this regen.

    Phase 7 minimum: we don't yet have the random-fill candidate
    picker (Q4 chain — operator-tagged → 75/25 commercials/bumpers
    → offair). Use OffAir as the safe fallback so the player has
    SOMETHING to show. Once Q4 picker lands, switch to RANDOM_FILL
    with an actual content_json pointing at a picked clip.

    Note: primary's cursor does NOT advance (caller's
    responsibility to skip _advance_cursor).
    """
    import json as _json
    from krevon.scheduler_v2.types import (
        BlockKind as _BK,
        DecisionKind as _DK,
    )
    end_dt = block_end(slot_dt, slot_seconds)

    # Audit decision row (also serves as decision_id for the block)
    cur.execute(
        """
        INSERT INTO schedule_decisions
            (station, slot_start, decision_kind, rationale, details_json)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            station_name,
            slot_dt,
            _DK.PROTECTION_BROKEN.value,
            rationale,
            _json.dumps({
                "cancelled_realpath": primary.realpath,
                "sequence_name": seq_name,
                "tag_path": tag_path,
                "fill_strategy": "offair_until_random_fill_picker_lands",
            }),
        ),
    )
    decision_id = cur.lastrowid

    # Phase 7 minimum: persist as OffAir so player has playable
    # fallback. Block kind is still RANDOM_FILL for audit clarity
    # (the ABSTRACT decision was random-fill; the CONCRETE persisted
    # block uses the offair codepath until the picker lands).
    cur.execute(
        """
        INSERT INTO liquid_blocks (
            station, liquid_type, start_time, end_time,
            break_strategy, title, sequence_key, break_info,
            content_json, plan_json, count_credited, override_id,
            block_kind, slot_count, decision_id, last_modified_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(station, start_time) DO UPDATE SET
            liquid_type      = excluded.liquid_type,
            end_time         = excluded.end_time,
            break_strategy   = excluded.break_strategy,
            title            = excluded.title,
            sequence_key     = excluded.sequence_key,
            break_info       = excluded.break_info,
            content_json     = excluded.content_json,
            plan_json        = excluded.plan_json,
            override_id      = excluded.override_id,
            block_kind       = excluded.block_kind,
            slot_count       = excluded.slot_count,
            decision_id      = excluded.decision_id,
            last_modified_at = excluded.last_modified_at
        """,
        (
            station_name,
            "LiquidOffAirBlock",  # ← real block class, player can render
            slot_dt,
            end_dt,
            "none",
            f"Off-Air (preempt: {primary.title[:30]})",
            None,
            None,
            _json.dumps([]),
            _json.dumps([]),
            0,
            None,
            _BK.OFFAIR.value,     # ← matches the block class
            1,
            decision_id,
            datetime.datetime.now(),
        ),
    )


def _persist_overrun_resolution(
    *,
    cur,
    station_name: str,
    slot_dt: datetime.datetime,
    slot_seconds: int,
    primary,  # ContentBlock
    resolution,  # OverrunResolution
    seq_name: str,
    tag_path: str,
    catalog=None,
) -> tuple[int, int]:
    """Persist the primary block + cancellation audit rows for an
    overrun resolution.

    Strategy outcomes:
      BLEED_INTERNAL / BLEED_CROSS_SHOW:
          primary block spans 1 slot (its own); audit row records
          bleed/pad_drain. NOTE for Phase 3: pad-drain on primary's
          own commercials is conceptual — actual reel-cutter
          implementation lands later. We just persist the audit.

      FORWARD_CANCEL / FORWARD_CANCEL_PLUS_BLEED:
          primary block spans (cancelled_slot_offset + 1) slots.
          Each cancelled slot gets a schedule_decisions row of
          kind FORWARD_CANCEL. If +BLEED, additionally record bleed.

    Returns (primary_total_seconds, cancelled_count).
    """
    import json
    from krevon.scheduler_v2.types import (
        BlockKind as _BK,
        DecisionKind as _DK,
        OverrunStrategy as _OS,
    )

    strategy = resolution.strategy
    fwd_count = resolution.forward_cancel_slots

    # Compute block span + how many forward audit rows to write.
    # Backward absorb (pure): primary spans 2 slots (prev + own).
    # Combined backward+forward: prev (1) + own (1) + N forward.
    # Forward / forward+bleed: own + N forward slots.
    # Multi-slot consume (forward N>=1 with content rounded up):
    # block_span = (1 + N) * slot_seconds; if content < block_span
    # the in-block remainder is random-filled.
    if strategy == _OS.BACKWARD_ABSORPTION:
        block_span_seconds = 2 * slot_seconds  # prev + own
        cancelled_count = 0  # no forward audit rows for pure backward
    elif strategy == _OS.COMBINED_BACKWARD_FORWARD:
        block_span_seconds = (2 + fwd_count) * slot_seconds
        cancelled_count = fwd_count  # forward audit rows for the forward portion
    else:
        # Forward / forward+bleed
        cancelled_count = max(fwd_count, 0)
        block_span_seconds = slot_seconds * (cancelled_count + 1)

    # ---- Primary block persistence ----
    # Title gets a small annotation for stack/cancellation context
    title = primary.title

    # Look up library_entries.id for primary's realpath
    from krevon.library_io import LibraryIO
    from krevon.db_util import connect_db as _connect_db
    with _connect_db(LibraryIO().db_path) as lconn:
        lcur = lconn.cursor()
        lcur.execute(
            "SELECT id FROM library_entries WHERE realpath = ?",
            (primary.realpath,),
        )
        row = lcur.fetchone()
        lcur.close()
    if row is None:
        # Synthetic/missing — fall back to offair (defensive)
        _persist_offair_block(
            cur, station_name, slot_dt, slot_seconds,
        )
        return (0, 0)

    primary_id = row[0]
    content_json = json.dumps(primary_id)
    sequence_key = json.dumps({
        "sequence_name": seq_name,
        "tag_path": tag_path,
    })

    # Audit row for the primary's overrun-resolution decision
    if strategy == _OS.BLEED_INTERNAL:
        primary_kind = _DK.PAD_DRAIN
    elif strategy == _OS.BLEED_CROSS_SHOW:
        primary_kind = _DK.BLEED
    elif strategy == _OS.FORWARD_CANCEL:
        primary_kind = _DK.FORWARD_CANCEL
    elif strategy == _OS.FORWARD_CANCEL_PLUS_BLEED:
        primary_kind = _DK.FORWARD_CANCEL  # primary decision; bleed audited separately below
    elif strategy == _OS.BACKWARD_ABSORPTION:
        primary_kind = _DK.BACKWARD_ABSORPTION
    elif strategy == _OS.COMBINED_BACKWARD_FORWARD:
        primary_kind = _DK.BACKWARD_ABSORPTION  # primary decision; forward + bleed in details
    else:
        primary_kind = _DK.FORWARD_CANCEL

    cur.execute(
        """
        INSERT INTO schedule_decisions
            (station, slot_start, decision_kind, rationale, details_json)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            station_name,
            slot_dt,
            primary_kind.value,
            resolution.rationale,
            json.dumps({
                "strategy": strategy.value,
                "overrun_seconds": resolution.overrun_seconds,
                "primary_pad_drained_seconds":
                    resolution.primary_pad_drained_seconds,
                "bleed_seconds_into_next":
                    resolution.bleed_seconds_into_next,
                "cancelled_slot_offset":
                    resolution.cancelled_slot_offset,
            }),
        ),
    )
    decision_id = cur.lastrowid

    # If +BLEED hybrid, write a separate BLEED audit row pointing
    # at slot_dt + (cancelled_count+1) * slot_seconds (the show
    # whose pad got eaten).
    if strategy == _OS.FORWARD_CANCEL_PLUS_BLEED:
        bleed_slot = slot_dt + datetime.timedelta(
            seconds=slot_seconds * (cancelled_count + 1)
        )
        cur.execute(
            """
            INSERT INTO schedule_decisions
                (station, slot_start, decision_kind, rationale, details_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                station_name,
                bleed_slot,
                _DK.BLEED.value,
                f"bleed_on_end: {resolution.bleed_seconds_into_next}s "
                f"into pad of show at {bleed_slot}",
                json.dumps({
                    "bleed_seconds": resolution.bleed_seconds_into_next,
                    "primary_slot": slot_dt.isoformat(),
                }),
            ),
        )

    # ---- Persist primary as a single multi-slot block ----
    end_dt = block_end(slot_dt, block_span_seconds)

    # Build a real plan_json (V1 LiquidBlock.make_plan + ReelCutter)
    plan_json_value = json.dumps([])
    if catalog is not None:
        plan_json_value = _build_plan_json(
            realpath=primary.realpath,
            start_dt=slot_dt,
            end_dt=end_dt,
            title=title,
            catalog=catalog,
        )

    cur.execute(
        """
        INSERT INTO liquid_blocks (
            station, liquid_type, start_time, end_time,
            break_strategy, title, sequence_key, break_info,
            content_json, plan_json, count_credited, override_id,
            block_kind, slot_count, decision_id, last_modified_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(station, start_time) DO UPDATE SET
            liquid_type      = excluded.liquid_type,
            end_time         = excluded.end_time,
            break_strategy   = excluded.break_strategy,
            title            = excluded.title,
            sequence_key     = excluded.sequence_key,
            break_info       = excluded.break_info,
            content_json     = excluded.content_json,
            plan_json        = excluded.plan_json,
            override_id      = excluded.override_id,
            block_kind       = excluded.block_kind,
            slot_count       = excluded.slot_count,
            decision_id      = excluded.decision_id,
            last_modified_at = excluded.last_modified_at
        """,
        (
            station_name,
            "LiquidBlock",
            slot_dt,
            end_dt,
            "standard",
            title,
            sequence_key,
            None,
            content_json,
            plan_json_value,
            0,
            None,
            _BK.CONTENT.value,
            cancelled_count + 1,  # slot_count = primary + cancelled
            decision_id,
            datetime.datetime.now(),
        ),
    )

    # ---- Audit rows for each cancelled slot ----
    for i in range(1, cancelled_count + 1):
        # DST-aware label — schedule_decisions.slot_start must match
        # the loop cursor's naming of the cancelled slots.
        cancelled_dt = advance_local_naive(slot_dt, slot_seconds * i)
        cur.execute(
            """
            INSERT INTO schedule_decisions
                (station, slot_start, decision_kind, rationale, details_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                station_name,
                cancelled_dt,
                _DK.FORWARD_CANCEL.value,
                f"slot consumed by primary at {slot_dt.isoformat()}",
                json.dumps({
                    "primary_slot": slot_dt.isoformat(),
                    "cancellation_offset": i,
                }),
            ),
        )

    # ---- Multi-slot consume audit (Phase 5: when primary spans
    # ≥ 2 slots beyond own, log MULTI_SLOT_CONSUME for the overall
    # action — distinct from FORWARD_CANCEL which logs per-slot).
    if cancelled_count >= 2:
        cur.execute(
            """
            INSERT INTO schedule_decisions
                (station, slot_start, decision_kind, rationale, details_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                station_name,
                slot_dt,
                _DK.MULTI_SLOT_CONSUME.value,
                f"primary spans {cancelled_count + 1} slots "
                f"({block_span_seconds}s) for {primary.duration_seconds}s "
                f"of content",
                json.dumps({
                    "block_span_seconds": block_span_seconds,
                    "content_seconds": primary.duration_seconds,
                    "slots_consumed": cancelled_count + 1,
                }),
            ),
        )

    # ---- Random fill audit (Phase 5: when content < block_span,
    # the leftover time is filled with random content per Q4 chain.
    # Phase 5 just records the intent; Phase 6 reel-cutter
    # integration actually picks the fill content.)
    fill_seconds = block_span_seconds - primary.duration_seconds
    if fill_seconds > 0 and cancelled_count >= 1:
        # Anchor the random_fill audit at the start of the
        # leftover region (i.e., where content_end falls within
        # the primary block).
        fill_start = slot_dt + datetime.timedelta(
            seconds=primary.duration_seconds
        )
        cur.execute(
            """
            INSERT INTO schedule_decisions
                (station, slot_start, decision_kind, rationale, details_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                station_name,
                fill_start,
                _DK.RANDOM_FILL.value,
                f"in-block random fill: {fill_seconds}s after "
                f"{primary.duration_seconds}s of content within "
                f"primary block",
                json.dumps({
                    "primary_slot": slot_dt.isoformat(),
                    "fill_seconds": fill_seconds,
                    "fill_strategy": "75_25_commercials_bumpers",  # Q4 default
                }),
            ),
        )

    return (block_span_seconds, cancelled_count)


def _persist_consumed_continuation(
    cur,
    station_name: str,
    cell_dt: datetime.datetime,
    duration_seconds: int,
    *,
    spanning_decision_id: Optional[int],
    spanning_first_cell_dt: datetime.datetime,
):
    """§16.8: cells 2..N of a multi-cell span persist as
    `block_kind = consumed` rows pointing at the span's first cell.

    These rows are visible to the audit log + integrity invariants
    but `count_credited = 0` permanently — they don't represent
    independent ep airings (§16.9). The player's tune logic
    typically returns the FIRST cell's row when asked for "what's
    on at cell_dt"; consumed rows are bookkeeping.
    """
    end_dt = block_end(cell_dt, duration_seconds)
    cur.execute(
        """
        INSERT INTO liquid_blocks (
            station, liquid_type, start_time, end_time,
            break_strategy, title, sequence_key, break_info,
            content_json, plan_json, count_credited, override_id,
            block_kind, slot_count, decision_id, last_modified_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            station_name,
            "LiquidOffAirBlock",
            cell_dt,
            end_dt,
            "standard",
            f"(consumed by {spanning_first_cell_dt:%H:%M})",
            None,
            None,
            json.dumps({}),
            json.dumps([]),
            0,                  # count_credited — never credited
            None,
            "consumed",         # block_kind = consumed
            1,
            spanning_decision_id,
            datetime.datetime.now(),
        ),
    )


def _persist_span_conflict_decision(
    cur,
    station_name: str,
    slot_start: datetime.datetime,
    *,
    tag: str,
    required_cells: int,
    conflicting_cell_dt: datetime.datetime,
) -> int:
    """§16.7 audit: tag's span requires more cells than contiguously
    authored with the same tag. Block becomes off-air pad; this
    audit row tells the operator why.
    """
    rationale = (
        f"tag {tag!r} requires {required_cells} consecutive cells "
        f"of authored span, but cell {conflicting_cell_dt:%Y-%m-%d %H:%M} "
        f"is authored with a different tag. V2 refuses to overwrite "
        f"operator authoring; falls back to off-air pad. Fix via the "
        f"grid editor (it auto-spans multi-cell content on drop)."
    )
    cur.execute(
        """
        INSERT INTO schedule_decisions
            (station, slot_start, decision_kind, rationale, details_json)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            station_name,
            slot_start,
            DecisionKind.MULTICELL_SPAN_CONFLICT.value,
            rationale,
            json.dumps({
                "tag": tag,
                "required_cells": required_cells,
                "conflicting_cell": conflicting_cell_dt.isoformat(),
            }),
        ),
    )
    return cur.lastrowid


def _persist_missing_metadata_decision(
    cur,
    station_name: str,
    slot_start: datetime.datetime,
    *,
    tag: str,
    cell_kind: str,
) -> int:
    """Lock B §15.2: log a `MISSING_TAG_METADATA` decision when the
    picker encounters a tag with no `normal_duration_minutes` set.

    The block was already persisted as off-air pad. This row gives
    the operator a clear "why is this off-air" answer in the audit
    log, plus a list of tags to fill in before the next regen.
    """
    rationale = (
        f"tag {tag!r} has no normal_duration_minutes set "
        f"(cell={cell_kind}). V2 cannot pick content for this "
        f"block until operator fills in the duration via the "
        f"show detail page or genres page."
    )
    cur.execute(
        """
        INSERT INTO schedule_decisions
            (station, slot_start, decision_kind, rationale, details_json)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            station_name,
            slot_start,
            DecisionKind.MISSING_TAG_METADATA.value,
            rationale,
            json.dumps({"tag": tag, "cell_kind": cell_kind}),
        ),
    )
    return cur.lastrowid


def _persist_decision(
    cur,
    station_name: str,
    slot_start: datetime.datetime,
    sizing,
) -> int:
    """Insert a schedule_decisions row capturing the sizing
    decision. Returns the new row's id for liquid_blocks.decision_id."""
    if sizing.kind == BlockKind.STACK:
        kind = DecisionKind.SIZING_STACK
    elif sizing.triggered_break_stretch:
        kind = DecisionKind.SIZING_BREAK_STRETCH
    else:
        kind = DecisionKind.SIZING_CLEAN_FIT

    details = {
        "content_seconds": sizing.total_content_seconds,
        "pad_per_show_seconds": sizing.pad_seconds_per_show,
        "stack_size": len(sizing.content_blocks),
        "content_realpaths": [cb.realpath for cb in sizing.content_blocks],
    }
    cur.execute(
        """
        INSERT INTO schedule_decisions
            (station, slot_start, decision_kind, rationale, details_json)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            station_name,
            slot_start,
            kind.value,
            sizing.rationale,
            json.dumps(details),
        ),
    )
    return cur.lastrowid
