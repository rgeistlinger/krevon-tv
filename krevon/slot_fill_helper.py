"""Surgical slot-fill helper — pick content for a SINGLE slot.

This module is V1's `LiquidSchedule._fill` extracted as a free
function (plus its private helpers `_break_info`,
`_find_aired_substitute`, `_find_tag_substitute`, and
`_calc_target_duration`).

Why a separate module: `library_post_scan.repair_orphan_blocks`
needs to surgically rewrite ONE block (an orphan whose dbid no
longer resolves) without regenerating the surrounding window — it
preserves the original block's row id + end_time and just swaps the
picked content. V2's `generate_range_v2` is range-oriented and
would shift neighbors, so it's the wrong tool for this. After V1
is deleted (Phase D), this helper lives on as the canonical
single-slot picker.

The functions here take explicit `station_conf` + `catalog`
parameters instead of `self.conf` / `self.catalog`. Behavior is
otherwise identical to V1's methods of the same names — same
contract for sequence cursor handling (caller-supplied
`gen_seq_cursors` dict), same override-substitution policy
(2026-05-04), same break_info shape.

Exposed functions:
    fill_slot(station_conf, catalog, slot_config, tag_str,
              current_mark, gen_seq_cursors, *, max_dur_s=None)
        → (LiquidBlock, next_mark)
    break_info_for(station_conf, catalog, slot_config, tag_str,
                   candidate_path)
        → (break_info_dict, break_strategy, increment_minutes)
    calc_target_duration(station_conf, duration_seconds,
                          increment_minutes=None)
        → int seconds

Exceptions raised:
    MatchingContentNotFound (re-exported from krevon.catalog)
"""

from __future__ import annotations

import datetime
import logging
import math
import random
from typing import Optional

from krevon.catalog import MatchingContentNotFound
from krevon.liquid_blocks import LiquidBlock
from krevon.path_query import PathQuery
from krevon.sequence_api import SequenceAPI

_l = logging.getLogger("Liquid.slot_fill_helper")


def calc_target_duration(
    station_conf: dict,
    duration_seconds: float,
    increment_minutes: Optional[int] = None,
) -> int:
    """Round `duration_seconds` UP to the next `increment` multiple
    (in seconds). `increment` defaults to the station's
    `schedule_increment` (minutes). Returns the raw duration unchanged
    when increment is zero."""
    if increment_minutes is None:
        increment_minutes = station_conf["schedule_increment"]
    multiple = increment_minutes * 60
    if multiple == 0:
        return duration_seconds
    return int(multiple * math.ceil(duration_seconds / multiple))


def break_info_for(
    station_conf: dict,
    catalog,
    slot_config: dict,
    tag_str: str,
    candidate_path: str,
):
    """Build (break_info, break_strategy, increment) for a candidate
    going into a slot. Mirrors V1 `_break_info` exactly. The result
    is what LiquidBlock.__init__ expects so `make_plan` runs without
    AttributeErrors.

    Resolution order:
      1. Defaults from `break_info` shape.
      2. Slot-level overrides (`start_bump`, `end_bump`, `bump_dir`,
         `commercial_dir`, `break_strategy`, `schedule_increment`).
      3. Station-level `tag_overrides[<candidate_path or tag_str>]`
         applied on top (path-based match has priority over tag-string
         match; both compete with the slot config).
    """
    break_info = {
        "start_bump": None,
        "end_bump": None,
        "bump_dir": None,
        "commercial_dir": None,
        "break_strategy": None,
        "increment": None,
    }

    if "start_bump" in slot_config:
        break_info["start_bump"] = catalog.get_start_bump(
            slot_config["start_bump"])
    if "end_bump" in slot_config:
        break_info["end_bump"] = catalog.get_end_bump(
            slot_config["end_bump"])

    break_info["bump_dir"] = slot_config.get(
        "bump_dir", station_conf.get("bump_dir"))
    break_info["commercial_dir"] = slot_config.get(
        "commercial_dir", station_conf.get("commercial_dir"))

    break_strategy = slot_config.get(
        "break_strategy", station_conf["break_strategy"])
    increment = slot_config.get(
        "schedule_increment", station_conf["schedule_increment"])

    if "tag_overrides" in station_conf:
        # Path-based override match needs content_dir as base.
        # uses_library stations typically have no content_dir, so
        # only the direct `tag_str → override` lookup is meaningful
        # there.
        content_dir = station_conf.get("content_dir")
        match = None
        if content_dir:
            match = PathQuery.match_any_from_base(
                candidate_path, content_dir,
                station_conf["tag_overrides"].keys(),
            )
        override = None
        if match:
            override = station_conf["tag_overrides"][match]
        elif tag_str in station_conf["tag_overrides"]:
            override = station_conf["tag_overrides"][tag_str]

        if override:
            if "start_bump" in override:
                break_info["start_bump"] = catalog.get_start_bump(
                    override["start_bump"])
            if "end_bump" in override:
                break_info["end_bump"] = catalog.get_end_bump(
                    override["end_bump"])
            break_info["bump_dir"] = override.get(
                "bump_dir", break_info["bump_dir"])
            break_info["commercial_dir"] = override.get(
                "commercial_dir", break_info["commercial_dir"])
            break_strategy = override.get(
                "break_strategy", break_strategy)
            increment = override.get(
                "schedule_increment", increment)

    return (break_info, break_strategy, increment)


def _find_aired_substitute(
    station_conf: dict,
    catalog,
    seq_name: str,
    tag_str: str,
    max_dur_s: float,
    increment: int,
):
    """Find an already-aired episode of this sequence whose
    target_duration fits within `max_dur_s`. 'Already aired' =
    sequence row's index < DB `current_index`. Random pick from
    fitting eps. Returns CatalogEntry or None."""
    try:
        from krevon.sequence_io import SequenceIO
        seq = SequenceIO().get_sequence(
            station_conf["network_name"], seq_name, tag_str,
        )
    except Exception as e:
        _l.debug("aired-substitute lookup failed: %s", e)
        return None
    if seq is None:
        return None
    cutoff = int(seq.current_index or 0)
    if cutoff <= 0:
        return None
    candidates = []
    for ep in seq.episodes[:cutoff]:
        try:
            ce = catalog.entry_by_fpath(ep.fpath)
        except Exception:
            ce = None
        if ce is None or ce.duration is None or ce.duration <= 0:
            continue
        if calc_target_duration(station_conf, ce.duration, increment) <= max_dur_s:
            candidates.append(ce)
    if not candidates:
        return None
    return random.choice(candidates)


def _find_tag_substitute(
    catalog,
    tag_str: str,
    max_dur_s: float,
    current_mark: datetime.datetime,
):
    """Find an episode in the same tag pool whose duration fits
    `max_dur_s`. Uses `find_candidate` with the tight cap so the
    catalog's normal lowest-count selection still applies."""
    try:
        return catalog.find_candidate(tag_str, max_dur_s, current_mark)
    except Exception as e:
        _l.debug("tag-substitute lookup failed: %s", e)
        return None


def fill_slot(
    station_conf: dict,
    catalog,
    slot_config: dict,
    tag_str: str,
    current_mark: datetime.datetime,
    gen_seq_cursors: dict,
    *,
    max_dur_s: Optional[float] = None,
):
    """Pick content for one slot and build the LiquidBlock around it.

    Args:
        station_conf: station config dict.
        catalog: a ShowCatalog instance for the same station.
        slot_config: the slot config dict (from station_conf[day][hour]).
        tag_str: the resolved tag the caller wants content for.
        current_mark: the slot's start_time (datetime).
        gen_seq_cursors: caller-owned mutable dict for in-memory
            sequence cursor tracking. Keyed by
            `(network_name, sequence_name, tag_path)` → next index.
            Lets the caller batch multiple `fill_slot` calls without
            advancing the DB cursor (which only advances when a
            block actually airs).
        max_dur_s: when set, the picked block's target_duration MUST
            be ≤ max_dur_s. Used by callers expecting an upcoming
            override slot — without this an overrun would silently
            swallow the override.

    Returns:
        (new_block, next_mark) — LiquidBlock + the moment the slot
        ends. Caller is free to override `new_block.end_time` if it
        needs a specific end (e.g. orphan repair preserving original
        block's window).

    Raises:
        MatchingContentNotFound: tag had no candidates.

    Substitution policy when natural pick overruns `max_dur_s`:
        1. Sequence slot: search aired eps for one that fits.
           Random pick. Block carries NO sequence_key so cursor
           stays on original next ep (it'll play in a later slot).
        2. Tag slot: re-call find_candidate with tight duration cap.
        3. Last resort: accept the overrun (logs loud). Override
           gets silently swallowed by cursor jump.
    """
    seq_key = None
    seq_name = None
    candidate = None

    if "sequence" in slot_config:
        seq_name = slot_config["sequence"]
        # Non-mutating advance via the caller-owned cursor dict.
        next_seq = SequenceAPI.peek_next_for_generation(
            station_conf, seq_name, tag_str, gen_seq_cursors,
        )
        if next_seq:
            candidate = catalog.entry_by_fpath(next_seq.fpath)
        seq_key = SequenceAPI.make_sequence_key(
            station_conf, seq_name, tag_str)
    else:
        # 23 hours: legacy "find anything within a reasonable window"
        # cap from V1; we preserve it verbatim.
        candidate = catalog.find_candidate(
            tag_str, 23 * 3600, current_mark)

    # Override-window substitution policy.
    if candidate is not None and max_dur_s is not None:
        _, _, _inc = break_info_for(
            station_conf, catalog, slot_config, tag_str, candidate.path)
        natural_target = calc_target_duration(
            station_conf, candidate.duration, _inc)
        if natural_target > max_dur_s:
            substitute = None
            if seq_name is not None:
                substitute = _find_aired_substitute(
                    station_conf, catalog, seq_name, tag_str,
                    max_dur_s, _inc,
                )
            if substitute is None:
                substitute = _find_tag_substitute(
                    catalog, tag_str, max_dur_s, current_mark)
            if substitute is not None:
                _l.info(
                    "fill_slot: candidate %s (%.0fs target) would overrun "
                    "override at +%.0fs; substituting %s (%.0fs natural)",
                    getattr(candidate, "path", "?"), natural_target,
                    max_dur_s,
                    getattr(substitute, "path", "?"),
                    substitute.duration,
                )
                candidate = substitute
                # Substitute MUST NOT advance the sequence cursor —
                # original next-in-sequence ep stays for next slot.
                seq_key = None
                if seq_name is not None:
                    try:
                        cur_key = (
                            station_conf["network_name"], seq_name, tag_str,
                        )
                        if cur_key in gen_seq_cursors:
                            gen_seq_cursors[cur_key] = max(
                                0, gen_seq_cursors[cur_key] - 1,
                            )
                    except Exception:
                        pass
            else:
                _l.warning(
                    "fill_slot: candidate %s would overrun override at +%.0fs "
                    "but no fitting substitute found; accepting overrun. "
                    "Override will be silently swallowed by cursor jump.",
                    getattr(candidate, "path", "?"), max_dur_s,
                )

    if candidate is None:
        raise MatchingContentNotFound(
            f"Could not find content for tag {tag_str} — please add "
            f"content, check your configuration and retry"
        )

    # Clip-show kickback removed 2026-05-12 — feature retired (see
    # backlog/path_ux_cleanup.md #6). Generator no longer needs to
    # detect candidates that landed in a clip-show subfolder.

    break_info, break_strategy, increment = break_info_for(
        station_conf, catalog, slot_config, tag_str, candidate.path,
    )
    # NOTE: the "Coming Up Next" bumper end_bump is injected centrally in
    # LiquidBlock.make_plan (covers the v2 generator + this repair path),
    # so it's intentionally NOT set here.

    target_duration = calc_target_duration(
        station_conf, candidate.duration, increment)
    next_mark = current_mark + datetime.timedelta(
        seconds=target_duration)
    new_block = LiquidBlock(
        candidate, current_mark, next_mark, candidate.title,
        break_strategy, break_info,
    )
    if seq_key:
        new_block.sequence_key = seq_key
    return (new_block, next_mark)
