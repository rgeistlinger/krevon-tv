"""Scheduler V2 — overrun resolution orchestrator (Step 2 of the
algorithm).

Pure functions that take a primary content block + ordered list of
upcoming slot/content pairs + station config, and return the
cheapest absorption path.

THREE PATHS evaluated:
  (a) PURE BLEED — Step 2a. Small overrun absorbable into next
      show's pad alone (own-pad → 0 then cross-show → floor).
      Primary block stays at slot boundary; no slots cancelled.
  (b) FORWARD CANCEL — Step 2b1. Round content_total UP to next
      slot boundary; cancel the slots in between; primary block
      extends to consumed_duration. Pad = consumed_duration -
      content_total.
  (c) CANCEL + BLEED-ON-END — Step 2b3. Hybrid: cancel N slots
      where N is chosen so that remainder = content - (N+1)*slot
      fits in slot N+2's pad budget (≥ floor remaining). Often
      cheaper than (b) because we cancel one fewer slot.

PROTECTION CHECK (Q5): a candidate forward-cancel slot whose
sequence is `cancellation_protected` is excluded from the option.
If all options are blocked by protection, last-resort is
OVERRUNNING_CANCEL (cancel the primary itself, replace with
random fill — not implemented in Phase 3, raises).

COST MODEL (initial):
  - Pure bleed: 0 (free)
  - Each cancelled slot: cost from cost.py compute_cancel_cost
    (1.0 base + flagship bonus + protected = ∞)
  - Bleed-on-end has 0 added cost beyond the cancellations
  - Tie-break: pure bleed wins (zero disruption); else fewer
    cancellations wins; else flagship-free wins.

Spec: KREVON_SCHEDULER_V2.md §3 Scenarios A/B/C/E, §4 Step 2.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional

from krevon.scheduler_v2.types import (
    ContentBlock,
    OverrunStrategy,
    OverrunResolution,
    StationConfig,
)
from krevon.scheduler_v2.overrun import (
    classify_overrun,
    compute_asymmetric_bleed,
)
from krevon.scheduler_v2.cost import compute_cancel_cost


# ============================================================
# Future slot view (input to resolver)
# ============================================================

@dataclass(frozen=True)
class FutureSlot:
    """A slot upcoming after the primary slot. Used by the
    resolver to evaluate bleed targets and cancel candidates.

    `expected_content` is what would normally air there (already
    sized, not yet committed). `pad_budget_seconds` is its
    commercial-pad allocation BEFORE any bleed. `is_protected` is
    Q5 protection flag (forbids cancellation).
    """
    expected_content: Optional[ContentBlock]
    pad_budget_seconds: int
    is_protected: bool = False
    is_flagship: bool = False


# ============================================================
# Helpers
# ============================================================

def _round_up_to_slot_boundary(seconds: int, slot_seconds: int) -> int:
    """Round seconds up to the next multiple of slot_seconds."""
    if slot_seconds <= 0:
        return seconds
    return math.ceil(seconds / slot_seconds) * slot_seconds


# ============================================================
# Path evaluators (each returns OverrunResolution or None)
# ============================================================

def _try_pure_bleed(
    *,
    overrun_seconds: int,
    primary_pad: int,
    forward_slots: list[FutureSlot],
    floor_seconds: int,
) -> Optional[OverrunResolution]:
    """Step 2a — pure asymmetric bleed. Feasible only if first
    upcoming slot's content can absorb the overrun without
    cancellation.

    Q5 note: bleed into a PROTECTED next show is ALLOWED. Protection
    means 'can't cancel'; bleeding only reduces the show's commercial
    pad, the show still airs. As long as the bleed fits within
    pad - floor, the protected show still airs (just with fewer
    commercials)."""
    if not forward_slots:
        return None
    next_slot = forward_slots[0]
    if next_slot.expected_content is None:
        # Empty next slot — no pad to bleed into; defer to other
        # paths (forward cancel still applies if we want a longer
        # primary block).
        return None

    plan = compute_asymmetric_bleed(
        overrun_seconds=overrun_seconds,
        own_pad_available=primary_pad,
        next_show_pad_available=next_slot.pad_budget_seconds,
        minimum_commercial_floor_seconds=floor_seconds,
    )
    if not plan.feasible:
        return None

    if plan.cross_show_bleed > 0:
        strategy = OverrunStrategy.BLEED_CROSS_SHOW
    else:
        strategy = OverrunStrategy.BLEED_INTERNAL
    return OverrunResolution(
        strategy=strategy,
        overrun_seconds=overrun_seconds,
        primary_pad_drained_seconds=plan.own_pad_drained,
        bleed_seconds_into_next=plan.cross_show_bleed,
        cancelled_slot_offset=None,
        rationale=plan.rationale,
    )


def _try_forward_cancel(
    *,
    content_seconds: int,
    slot_seconds: int,
    forward_slots: list[FutureSlot],
    floor_seconds: int,
    allow_bleed_on_end: bool = True,
) -> Optional[tuple[OverrunResolution, float, int]]:
    """Step 2b — forward cancel.

    Walk forward through future slots, accumulating slot_seconds
    of "available room" until content_seconds fits.

    Two flavors:
      Pure b1: cancel ALL slots up through the one that fully
        contains content_seconds.
      Hybrid b3: cancel N-1 slots, then bleed remainder into slot
        N's pad. Only if `allow_bleed_on_end`.

    Returns (OverrunResolution, total_cost, slots_consumed) for
    the cheapest variant, or None if no future slots OR all
    candidates are protected.

    `slots_consumed` counts slots eaten by the primary BEYOND its
    own slot (so cancelled-count = slots_consumed; total slots
    occupied by primary block = slots_consumed + 1).
    """
    if content_seconds <= slot_seconds:
        return None  # not actually overrunning
    overrun = content_seconds - slot_seconds
    if not forward_slots:
        return None  # no slots to consume

    # Walk forward, tracking cumulative cancel cost
    cumulative_cancel_cost = 0.0
    available = 0  # extra slot-seconds available so far

    best: Optional[tuple[OverrunResolution, float, int]] = None

    for i, fs in enumerate(forward_slots):
        # Cost to cancel this slot
        slot_cost = compute_cancel_cost(
            content=fs.expected_content,
            is_protected_flag=fs.is_protected,
            is_flagship=fs.is_flagship,
            is_backward_candidate=False,
        )
        if slot_cost == math.inf:
            # Protected — can't cancel. Stop walking forward.
            break

        cumulative_cancel_cost += slot_cost
        available += slot_seconds
        slots_consumed = i + 1

        # Check pure-cancel fit (b1)
        if available >= overrun:
            # Content fits within (slot + cancelled-slots)
            res = OverrunResolution(
                strategy=OverrunStrategy.FORWARD_CANCEL,
                overrun_seconds=overrun,
                primary_pad_drained_seconds=0,
                bleed_seconds_into_next=0,
                cancelled_slot_offset=slots_consumed,
                forward_cancel_slots=slots_consumed,
                rationale=(
                    f"forward_cancel: content {content_seconds}s "
                    f"fits in slot + {slots_consumed} cancelled "
                    f"slot(s) (cost={cumulative_cancel_cost})"
                ),
            )
            if best is None or cumulative_cancel_cost < best[1]:
                best = (res, cumulative_cancel_cost, slots_consumed)
            # Don't keep walking — pure b1 already fits
            break

        # Check hybrid b3 (bleed-on-end into next slot's pad)
        if allow_bleed_on_end and i + 1 < len(forward_slots):
            after_slot = forward_slots[i + 1]
            if (
                not after_slot.is_protected
                and after_slot.expected_content is not None
            ):
                remainder = overrun - available
                # Bleed into after_slot's pad (own pad of primary
                # not applicable here — primary's pad already 0
                # from rounding decision)
                plan = compute_asymmetric_bleed(
                    overrun_seconds=remainder,
                    own_pad_available=0,
                    next_show_pad_available=after_slot.pad_budget_seconds,
                    minimum_commercial_floor_seconds=floor_seconds,
                )
                if plan.feasible:
                    cost = cumulative_cancel_cost  # bleed itself is free
                    res = OverrunResolution(
                        strategy=OverrunStrategy.FORWARD_CANCEL_PLUS_BLEED,
                        overrun_seconds=overrun,
                        primary_pad_drained_seconds=0,
                        bleed_seconds_into_next=plan.cross_show_bleed,
                        cancelled_slot_offset=slots_consumed,
                        forward_cancel_slots=slots_consumed,
                        rationale=(
                            f"forward_cancel+bleed_end: cancel "
                            f"{slots_consumed} slot(s), bleed "
                            f"{plan.cross_show_bleed}s into slot "
                            f"after that (cost={cost})"
                        ),
                    )
                    if best is None or cost < best[1]:
                        best = (res, cost, slots_consumed)

    return best


def _try_backward_absorb(
    *,
    content_seconds: int,
    slot_seconds: int,
    prev_slot: Optional[FutureSlot],
    forward_slots: list[FutureSlot],
    floor_seconds: int,
) -> Optional[tuple[OverrunResolution, float]]:
    """Step 2c — backward absorption (Q3 lock: 1 slot only).

    Cancel the immediately-previous slot to give the primary block
    extra room. Q9 already-aired guard is the CALLER's
    responsibility — pass `prev_slot=None` if start_time ≤ now.

    The primary slides backward in time, occupying prev_slot's
    airtime + its own. If 2 slots aren't enough room for the
    content, a combined backward+forward cancel may help; that's
    handled by combining this with _try_forward_cancel results
    (the resolver picks whichever combo is cheapest).

    Returns (OverrunResolution, total_cost) or None.
    """
    if prev_slot is None:
        return None
    if prev_slot.is_protected:
        # Per Q5 lock: protected slots are excluded
        return None
    if prev_slot.expected_content is None:
        # Don't backward-absorb empty/signoff slots. The slot grid
        # is law (the #1 contract): a primary block backward-
        # absorbing into signoff time means content plays where
        # the operator authored "off-air." That violates operator
        # intent. If the operator wants 24-hour content, they
        # author 24-hour content. Backward absorb is only valid
        # when there's a real prev show to displace.
        return None

    # Cost to cancel the prev slot
    prev_cost = compute_cancel_cost(
        content=prev_slot.expected_content,
        is_protected_flag=prev_slot.is_protected,
        is_flagship=prev_slot.is_flagship,
        is_backward_candidate=True,
    )
    if prev_cost == math.inf:
        return None

    # With prev slot absorbed, primary has access to (prev + own) =
    # 2 * slot_seconds of room
    available = 2 * slot_seconds
    overrun = content_seconds - slot_seconds  # positive

    if available >= content_seconds:
        # Pure backward absorb — content fits in prev + own slot
        res = OverrunResolution(
            strategy=OverrunStrategy.BACKWARD_ABSORPTION,
            overrun_seconds=overrun,
            primary_pad_drained_seconds=0,
            bleed_seconds_into_next=0,
            cancelled_slot_offset=-1,  # negative = backward
            forward_cancel_slots=0,
            rationale=(
                f"backward_absorb: cancel prev slot, primary spans "
                f"prev + own = {available}s for {content_seconds}s "
                f"content (cost={prev_cost})"
            ),
        )
        return (res, prev_cost)

    # Backward absorb alone insufficient — combined backward + forward.
    # Walk forward AFTER absorbing prev to cover the remainder.
    forward_cancel_res = _try_forward_cancel(
        content_seconds=content_seconds - slot_seconds,  # prev slot already absorbed
        slot_seconds=slot_seconds,
        forward_slots=forward_slots,
        floor_seconds=floor_seconds,
        allow_bleed_on_end=False,  # combined keeps it simple — pure b1 only
    )
    if forward_cancel_res is None:
        return None
    fwd_res, fwd_cost, fwd_slots = forward_cancel_res
    total_cost = prev_cost + fwd_cost
    res = OverrunResolution(
        strategy=OverrunStrategy.COMBINED_BACKWARD_FORWARD,
        overrun_seconds=overrun,
        primary_pad_drained_seconds=0,
        bleed_seconds_into_next=fwd_res.bleed_seconds_into_next,
        cancelled_slot_offset=-1,  # backward marker
        forward_cancel_slots=fwd_slots,
        rationale=(
            f"combined_backward+forward: cancel prev + "
            f"{fwd_slots} forward slot(s) "
            f"(cost={total_cost})"
        ),
    )
    return (res, total_cost)


# ============================================================
# Top-level resolver
# ============================================================

def resolve_overrun(
    *,
    primary: ContentBlock,
    primary_pad_seconds: int,
    slot_seconds: int,
    forward_slots: list[FutureSlot],
    prev_slot: Optional[FutureSlot] = None,
    station_conf: StationConfig,
) -> OverrunResolution:
    """Pick the cheapest overrun absorption path.

    Algorithm (Step 2 priority order):
      1. Try pure bleed (Step 2a). If feasible, prefer this — zero
         visual disruption.
      2. Try forward-cancel options (b1 pure, b3 hybrid).
      3. Try backward absorption (Step 2c, Q3 1-slot lock + Q9
         already-aired guard handled by caller).
      4. Pick cheapest among all feasible options.
      5. If no options feasible, raise — last-resort
         (overrunning-cancel via Q5 protection break) is Phase 5+.

    `prev_slot` is the slot immediately before primary's slot.
    Caller passes None if prev_slot.start_time <= now (Q9 guard)
    or if station_conf.allow_backward_absorption is False.
    """
    overrun_info = classify_overrun(
        content_seconds=primary.duration_seconds,
        slot_seconds=slot_seconds,
    )
    if not overrun_info.is_overrun:
        return OverrunResolution(
            strategy=OverrunStrategy.BLEED_INTERNAL,
            overrun_seconds=0,
            rationale="no_overrun",
        )

    floor = station_conf.minimum_commercial_floor_seconds

    # ---- Step 2a: pure bleed — DISABLED until pad-drain is realized ----
    # The persistence layer never implemented bleed physically: the
    # primary block still spans only its own slot while its plan holds
    # longer content (truncated tail at the next block boundary), and
    # the next show's block is built with its full, un-drained pad
    # (_persist_overrun_resolution's own comment says reel-cutter
    # pad-drain "lands later" — it never did). Choosing a bleed
    # therefore yields a plan/airtime mismatch, not a graceful absorb.
    # Forward cancel + backward absorption ARE fully realized, so the
    # resolver is restricted to those until the reel-cutter work lands.
    # (2026-06-10 review; matters now because the same review fixed the
    # hour-key bug that had been masking this whole code path.)
    bleed_res = None

    # ---- Step 2b: forward cancel options (no bleed-on-end — same
    # unrealized pad-drain as above) ----
    cancel_res = _try_forward_cancel(
        content_seconds=primary.duration_seconds,
        slot_seconds=slot_seconds,
        forward_slots=forward_slots,
        floor_seconds=floor,
        allow_bleed_on_end=False,
    )

    # ---- Step 2c: backward absorption (if allowed) ----
    backward_res = None
    if station_conf.allow_backward_absorption and prev_slot is not None:
        backward_res = _try_backward_absorb(
            content_seconds=primary.duration_seconds,
            slot_seconds=slot_seconds,
            prev_slot=prev_slot,
            forward_slots=forward_slots,
            floor_seconds=floor,
        )

    # ---- Pick cheapest ----
    options: list[tuple[OverrunResolution, float]] = []
    if bleed_res is not None:
        options.append((bleed_res, 0.0))  # pure bleed has cost 0
    if cancel_res is not None:
        res, cost, _slots = cancel_res
        options.append((res, cost))
    if backward_res is not None:
        res, cost = backward_res
        options.append((res, cost))

    if not options:
        # Q5 last-resort: OVERRUNNING_CANCEL. Every other path is
        # blocked (typically all forward slots are protected from
        # prior cancellations). The overrunning show itself gets
        # cancelled this week and replaced with random fill in its
        # own slot. Period-authentic: 'Macgyver doesn't air this
        # week' so the protected A-Team finally airs next week
        # uncancelled.
        return OverrunResolution(
            strategy=OverrunStrategy.OVERRUNNING_CANCEL,
            overrun_seconds=overrun_info.overrun_seconds,
            primary_pad_drained_seconds=0,
            bleed_seconds_into_next=0,
            cancelled_slot_offset=0,  # primary's own slot is "cancelled"
            forward_cancel_slots=0,
            rationale=(
                f"overrunning_cancel: no other absorption path. "
                f"overrun={overrun_info.overrun_seconds}s, "
                f"forward_protected_count="
                f"{sum(1 for s in forward_slots if s.is_protected)}/"
                f"{len(forward_slots)}. "
                f"Primary cancelled this regen; replaced with random "
                f"fill in own slot. Primary's cursor does NOT advance."
            ),
        )

    # Sort by cost ASCENDING; pure bleed (0.0) wins ties naturally
    options.sort(key=lambda x: x[1])
    return options[0][0]
