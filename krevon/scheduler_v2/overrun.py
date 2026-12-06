"""Scheduler V2 — overrun layer (Step 2 of the algorithm).

Implements Q2 (asymmetric bleed: own pad → 0 first, then next
show's pad → 2-min floor). Pure functions; no DB access.

The overrun layer answers: "given a single content block whose
duration exceeds its slot, can we absorb the overrun via bleed,
or do we need to escalate (forward cancel, backward absorb,
multi-slot consume)?"

Two distinct outputs:
  1. classify_overrun: how much over, and by how much
  2. compute_asymmetric_bleed: given own_pad and next_show_pad,
     can the overrun be fully absorbed via bleed alone? If yes,
     how is it split between own-drain and cross-show?

If bleed absorption is insufficient, caller (path_picker) escalates
to cost-compare → forward cancel / backward absorb / consume.

Spec: KREVON_SCHEDULER_V2.md §3 Scenarios A/B/C, §10 Q2.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class OverrunInfo:
    """Result of classify_overrun — describes the scale of the
    overrun for downstream decisions."""
    is_overrun: bool
    overrun_seconds: int          # 0 if not overrun, positive if so
    full_slots_consumed: int      # how many full slots eaten
    remainder_seconds: int        # leftover after full-slot consume


def classify_overrun(
    *,
    content_seconds: int,
    slot_seconds: int,
) -> OverrunInfo:
    """How much does the content exceed its slot?

    Examples (60-min slot = 3600s):
        80m=4800s → overrun=1200s, full_slots=0, rem=1200s
        119m=7140s → overrun=3540s, full_slots=0, rem=3540s
        140m=8400s → overrun=4800s, full_slots=1, rem=1200s
                     (eats next 60m slot fully + 20m of slot after)
        60m=3600s → overrun=0
    """
    if content_seconds <= slot_seconds:
        return OverrunInfo(
            is_overrun=False,
            overrun_seconds=0,
            full_slots_consumed=0,
            remainder_seconds=0,
        )
    overrun = content_seconds - slot_seconds
    full = overrun // slot_seconds
    rem = overrun % slot_seconds
    return OverrunInfo(
        is_overrun=True,
        overrun_seconds=overrun,
        full_slots_consumed=full,
        remainder_seconds=rem,
    )


@dataclass(frozen=True)
class BleedPlan:
    """Q2 asymmetric bleed plan.

    `feasible` = True if the overrun fits within own_pad + (next_pad
    - floor). If False, caller must escalate.

    `own_pad_drained` = seconds drained from overrunning show's own
    pad (own goes from `own_pad_available` → `own_pad_available -
    own_pad_drained`, capped at 0).

    `cross_show_bleed` = seconds bled into next show's pad budget,
    only used if own pad alone is insufficient.
    """
    feasible: bool
    own_pad_drained: int
    cross_show_bleed: int
    next_show_pad_remaining: int  # AFTER bleed (≥ floor if feasible)
    rationale: str


def compute_asymmetric_bleed(
    *,
    overrun_seconds: int,
    own_pad_available: int,
    next_show_pad_available: int,
    minimum_commercial_floor_seconds: int,
) -> BleedPlan:
    """Q2 lock — asymmetric absorption order:
       1. Drain overrunning show's own pad to 0 (commercial-free
          presentation if needed)
       2. If still over, bleed into next show's pad down to floor.
       3. If still over, return infeasible (caller escalates).

    Worked example (Q2 spec):
        overrun=4*60=240s, own_pad=6*60=360s
        own absorbs all 240s; cross-show bleed=0, feasible=True.

        overrun=10*60=600s, own_pad=6*60=360s, next_pad=10*60=600s,
        floor=2*60=120s
        own drains 360s; remainder = 240s
        cross-show bleed = min(240s, 600s - 120s = 480s) = 240s
        next pad after = 600 - 240 = 360s (≥ floor) → feasible.

        overrun=20*60=1200s, own_pad=2*60=120s, next_pad=3*60=180s,
        floor=120s
        own drains 120s; remainder = 1080s
        cross-show available = 180 - 120 = 60s
        1080 > 60 → infeasible.
    """
    if overrun_seconds <= 0:
        return BleedPlan(
            feasible=True,
            own_pad_drained=0,
            cross_show_bleed=0,
            next_show_pad_remaining=next_show_pad_available,
            rationale="no_overrun",
        )

    # Step 1: drain own pad
    own_drain = min(overrun_seconds, max(own_pad_available, 0))
    remaining = overrun_seconds - own_drain

    if remaining <= 0:
        return BleedPlan(
            feasible=True,
            own_pad_drained=own_drain,
            cross_show_bleed=0,
            next_show_pad_remaining=next_show_pad_available,
            rationale=(
                f"absorbed internally: drained {own_drain}s of own "
                f"pad (had {own_pad_available}s); next show untouched"
            ),
        )

    # Step 2: bleed into next show's pad (down to floor)
    cross_available = max(
        next_show_pad_available - minimum_commercial_floor_seconds,
        0,
    )
    cross_bleed = min(remaining, cross_available)
    remaining_after_cross = remaining - cross_bleed
    next_pad_after = next_show_pad_available - cross_bleed

    if remaining_after_cross <= 0:
        return BleedPlan(
            feasible=True,
            own_pad_drained=own_drain,
            cross_show_bleed=cross_bleed,
            next_show_pad_remaining=next_pad_after,
            rationale=(
                f"feasible: own_drain={own_drain}s + "
                f"cross_bleed={cross_bleed}s, "
                f"next pad now {next_pad_after}s (floor="
                f"{minimum_commercial_floor_seconds}s)"
            ),
        )

    # Step 3: still over — caller escalates
    return BleedPlan(
        feasible=False,
        own_pad_drained=own_drain,
        cross_show_bleed=cross_bleed,
        next_show_pad_remaining=next_pad_after,
        rationale=(
            f"infeasible: {remaining_after_cross}s still over after "
            f"draining own pad ({own_drain}s) and bleeding into next "
            f"show ({cross_bleed}s, capped by floor)"
        ),
    )


def bleed_within_floor(
    *,
    next_show_pad_after_bleed: int,
    minimum_commercial_floor_seconds: int,
) -> bool:
    """Helper for Q7 invariant #2: bleed must leave next show's
    pad ≥ floor. Used by audit-time validation.
    """
    return next_show_pad_after_bleed >= minimum_commercial_floor_seconds
