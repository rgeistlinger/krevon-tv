"""Scheduler V2 — top-level path picker (orchestrator).

This module wires the sizing, overrun, and cost layers into the
canonical algorithm priority order from spec §4:

  Step 0: density check → maybe stack
  Step 1: clean fit (single ep ≤ slot)
  Step 2a: bleed (Q2 asymmetric absorption)
  Step 2b: forward cancel (with protection check, Q5)
  Step 2c: backward absorption (1-slot only, Q3 + Q9 guard)
  Step 3: multi-slot consume + random fill
  Step 4: sequence cursor ripple (existing v1 mechanism)
  Step 5: audit log writes (one row per non-trivial decision)

Phase 1 SCAFFOLD: this module exposes the function signatures and
the priority-order skeleton. Per-step implementations land in
Phases 2-5. Calls to unimplemented steps raise NotImplementedError
with a clear breadcrumb.

Pure: no DB access. Caller (the future scheduler_v2 generator)
hydrates the inputs (slots, available episodes, station_conf,
already-aired guard) and persists the outputs (resolved blocks +
decisions).

Spec: KREVON_SCHEDULER_V2.md §4.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from typing import Optional

from krevon.scheduler_v2.types import (
    BlockKind,
    ContentBlock,
    Decision,
    DecisionKind,
    OverrunStrategy,
    OverrunResolution,
    SizingDecision,
    Slot,
    StationConfig,
)
from krevon.scheduler_v2.sizing import decide_sizing
from krevon.scheduler_v2.overrun import (
    classify_overrun,
    compute_asymmetric_bleed,
)


# ============================================================
# Result type
# ============================================================

@dataclass(frozen=True)
class PathResult:
    """The complete output of resolving a single slot.

    Multiple slots may be touched (e.g. forward cancel sets the
    NEXT slot's block_kind=cancelled). All affected slots are in
    `slot_resolutions`, keyed by slot start_time.

    `decisions` is the list of audit-log rows to persist; length
    can be 1 (clean fit) or many (e.g. stack + sanity_rejected +
    break_stretch).
    """
    slot_resolutions: dict[datetime.datetime, dict] = field(default_factory=dict)
    decisions: list[Decision] = field(default_factory=list)


# ============================================================
# Entry point
# ============================================================

def pick_cheapest_path(
    *,
    slot: Slot,
    available_episodes: list[ContentBlock],
    next_slot: Optional[Slot] = None,
    prev_slot: Optional[Slot] = None,
    next_show_available_episodes: Optional[list[ContentBlock]] = None,
    prev_show_available_episodes: Optional[list[ContentBlock]] = None,
    station_conf: StationConfig,
    now: Optional[datetime.datetime] = None,
) -> PathResult:
    """Resolve a single slot per the canonical V2 algorithm.

    Inputs:
        slot: the slot to fill (start_time + duration).
        available_episodes: ordered next-up list for the slot's
            sequence.
        next_slot, next_show_available_episodes: needed for bleed
            and forward-cancel evaluation.
        prev_slot, prev_show_available_episodes: needed for
            backward absorption evaluation (Q3).
        station_conf: density_floor, minimum_commercial_floor, etc.
        now: current time, for the already-aired guard (Q9). If
            None, defaults to datetime.now().

    Output:
        PathResult with the slot resolutions and decision rows.
    """
    if now is None:
        now = datetime.datetime.now()

    result = PathResult()

    # ------------------------------------------------------------
    # Q9 guard: if slot is already-aired or currently-airing, do
    # nothing (caller should not be invoking us for past slots,
    # but defense-in-depth).
    # ------------------------------------------------------------
    if slot.start_time <= now < slot.end_time:
        # Currently airing — locked, do not modify.
        result.decisions.append(Decision(
            slot_start=slot.start_time,
            kind=DecisionKind.PROTECTION_HONORED,
            rationale="slot is currently airing — locked",
            details={"now": now.isoformat()},
        ))
        return result
    if slot.end_time <= now:
        # Past — locked, do not modify.
        result.decisions.append(Decision(
            slot_start=slot.start_time,
            kind=DecisionKind.PROTECTION_HONORED,
            rationale="slot has already aired — locked",
            details={"now": now.isoformat()},
        ))
        return result

    # ------------------------------------------------------------
    # Step 0/1: sizing — clean fit, stack, or break-stretch
    # ------------------------------------------------------------
    sizing = decide_sizing(
        slot_seconds=slot.duration_seconds,
        available_episodes=available_episodes,
        station_conf=station_conf,
    )

    # Did the chosen primary content overrun the slot?
    primary_seconds = sizing.total_content_seconds
    overrun_info = classify_overrun(
        content_seconds=primary_seconds,
        slot_seconds=slot.duration_seconds,
    )

    if not overrun_info.is_overrun:
        # Clean placement — record sizing decision and we're done.
        result.slot_resolutions[slot.start_time] = {
            "block_kind": sizing.kind.value,
            "content_blocks": [
                cb.realpath for cb in sizing.content_blocks
            ],
            "total_content_seconds": sizing.total_content_seconds,
            "pad_per_show_seconds": sizing.pad_seconds_per_show,
        }
        # Map sizing decision to audit kind
        if sizing.kind == BlockKind.STACK:
            audit_kind = DecisionKind.SIZING_STACK
        elif sizing.triggered_break_stretch:
            audit_kind = DecisionKind.SIZING_BREAK_STRETCH
        else:
            audit_kind = DecisionKind.SIZING_CLEAN_FIT
        result.decisions.append(Decision(
            slot_start=slot.start_time,
            kind=audit_kind,
            rationale=sizing.rationale,
            details={
                "content_seconds": sizing.total_content_seconds,
                "pad_per_show_seconds": sizing.pad_seconds_per_show,
                "stack_size": len(sizing.content_blocks),
            },
        ))
        return result

    # ------------------------------------------------------------
    # Step 2a: bleed — Q2 asymmetric absorption
    # ------------------------------------------------------------
    # Phase 1 stub: bleed evaluation requires next_slot + next show
    # pad accounting that we haven't wired up. Record the overrun
    # and bail with NotImplementedError so callers know to wait.
    raise NotImplementedError(
        f"Phase 1 scaffold: overrun resolution (Step 2+) lands in "
        f"Phase 3+. Slot={slot.start_time}, overrun="
        f"{overrun_info.overrun_seconds}s. Sizing chose "
        f"{sizing.kind} ({len(sizing.content_blocks)} eps). "
        f"Bleed/cancel/absorb not yet implemented."
    )
