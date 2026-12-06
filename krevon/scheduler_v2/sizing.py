"""Scheduler V2 — sizing layer (Step 0/1 of the algorithm).

Implements Q1 (density floor 0.50) and Q6 (stacking sanity check
+ break-stretch fallback). Pure functions; no DB access, no
station-state mutation.

The sizing layer answers: "given a slot of duration X and a
sequence whose next episode is duration Y, what should we put in
the slot?" Possible outcomes:

  1. CLEAN_FIT     — single ep fits with adequate pad
  2. STACK         — density too low, stack 2 eps (sanity passes)
  3. BREAK_STRETCH — density too low BUT stacking would violate
                     2-min floor, fall back to single ep with
                     reel-cutter break-length stretch
  4. OVERRUN       — single ep exceeds slot, hand off to overrun
                     layer

Spec: KREVON_SCHEDULER_V2.md §3 Scenario H, §10 Q1/Q6.
"""

from __future__ import annotations

from typing import Optional

from krevon.scheduler_v2.types import (
    BlockKind,
    ContentBlock,
    SizingDecision,
    StationConfig,
)


# ============================================================
# Constants
# ============================================================

# Hard ceiling on how many episodes V2 will try to stack into a
# single slot. 8 covers every realistic case (8x ~3-min cartoon
# segments in a 30-min slot, plus pad) without entering pathological
# territory. The actual stack size chosen is the LARGEST 2..N that
# (a) fits the slot and (b) passes the sanity floor on commercial
# pad per show. Bumped from the implicit "2" cap on 2026-05-07.
MAX_STACK_CAP = 8

# A longer slot may stack more (2026-12-02): a 6-hour rule for a
# 26-minute show filled 3.5 hours (8 episodes) and left 2.5 hours off
# air. The cap grows with the slot, as if episodes were at least
# STACK_EPISODE_FLOOR_SECONDS long, so every slot up to 80 minutes
# keeps exactly MAX_STACK_CAP; ABSOLUTE_STACK_CAP bounds the rest.
STACK_EPISODE_FLOOR_SECONDS = 600
ABSOLUTE_STACK_CAP = 96


def stack_cap_for(slot_seconds) -> int:
    """How many episodes a slot this long may stack."""
    try:
        need = -(-int(slot_seconds) // STACK_EPISODE_FLOOR_SECONDS)
    except (TypeError, ValueError):
        return MAX_STACK_CAP
    return max(MAX_STACK_CAP, min(ABSOLUTE_STACK_CAP, need))


# ============================================================
# Pure helpers (testable without any setup)
# ============================================================

def compute_density(
    content_seconds: int,
    slot_seconds: int,
) -> float:
    """Density = content / slot. Returns 0.0 to 1.0+ (>1.0 means
    overrun)."""
    if slot_seconds <= 0:
        return 0.0
    return content_seconds / slot_seconds


def should_stack(
    density: float,
    floor: float,
) -> bool:
    """Q1: density < floor → attempt stack.

    Strict less-than: 0.50 density does NOT stack (it's exactly at
    floor, single fit). 0.49 density DOES stack.
    """
    return density < floor


def stacking_passes_sanity(
    *,
    slot_seconds: int,
    stacked_content_seconds: int,
    stack_size: int,
    minimum_commercial_floor_seconds: int,
) -> bool:
    """Q6 sanity: stacking is permitted only if combined content
    leaves enough commercial pad for each stacked show to meet the
    minimum_commercial_floor.

    Math: slot - sum(content) >= floor * N

    Returns True if stack is safe to commit. False → caller falls
    back to BREAK_STRETCH (single ep + stretched per-break duration).
    """
    if stack_size < 2:
        return False  # not really a stack
    pad_seconds = slot_seconds - stacked_content_seconds
    floor_required = minimum_commercial_floor_seconds * stack_size
    return pad_seconds >= floor_required


def pad_per_show_after_stack(
    *,
    slot_seconds: int,
    stacked_content_seconds: int,
    stack_size: int,
) -> int:
    """How much commercial pad each stacked show gets, AFTER the
    sanity check has passed. Integer seconds."""
    if stack_size <= 0:
        return 0
    pad_total = slot_seconds - stacked_content_seconds
    return max(pad_total, 0) // stack_size


# ============================================================
# Top-level sizing decision
# ============================================================

def decide_sizing(
    *,
    slot_seconds: int,
    available_episodes: list[ContentBlock],
    station_conf: StationConfig,
) -> SizingDecision:
    """Decide what content to place in a slot of `slot_seconds`.

    Inputs:
        slot_seconds: target slot duration (= schedule_increment)
        available_episodes: ordered list of next available eps
            from the slot's sequence. Index 0 = next-up, 1 = the
            one after, etc. Caller passes at least 1, ideally 2+
            so stacking can be evaluated.
        station_conf: density_floor, minimum_commercial_floor.

    Output:
        SizingDecision with kind=CONTENT or STACK, the chosen
        content_blocks, total content seconds, and pad-per-show.

    Note: this function does NOT detect overrun (single ep
    exceeding slot). That's the overrun layer's job. Callers
    should evaluate overrun first; if no overrun, call sizing.

    Algorithm (Q1 + Q6):
        if no episodes available → CLEAN_FIT with empty (caller
            must handle by falling back to random fill).
        ep0 = available_episodes[0]
        density = ep0.duration / slot
        if density >= floor:
            CLEAN_FIT (single ep, normal pad)
        else:
            attempt stack of ep0 + ep1 (if avail):
                if sanity passes → STACK
                else → BREAK_STRETCH (single ep0 with stretched breaks)
    """
    if not available_episodes:
        # No content to schedule; caller handles via random fill
        # or offair pad.
        return SizingDecision(
            kind=BlockKind.CONTENT,
            content_blocks=tuple(),
            total_content_seconds=0,
            pad_seconds_per_show=0,
            rationale="no_episodes_available",
        )

    ep0 = available_episodes[0]
    density = compute_density(ep0.duration_seconds, slot_seconds)

    # ---- Above floor → clean fit (single episode) ----
    if not should_stack(density, station_conf.density_floor):
        # ep0 fits cleanly with pad = slot - content
        pad = max(slot_seconds - ep0.duration_seconds, 0)
        return SizingDecision(
            kind=BlockKind.CONTENT,
            content_blocks=(ep0,),
            total_content_seconds=ep0.duration_seconds,
            pad_seconds_per_show=pad,
            rationale=(
                f"clean_fit density={density:.2f} >= floor="
                f"{station_conf.density_floor:.2f}"
            ),
        )

    # ---- Below floor → attempt stack ----
    # 2026-05-07 / Phase 11D: was hardcoded stack-of-2. Now tries the
    # LARGEST stack that fits content-wise AND passes sanity (≥ floor
    # commercial pad per stacked show), walking down from the largest
    # candidate to 2. Cap at MAX_STACK_CAP=8 to prevent pathological
    # cases (1-second eps) and because the eps list passed in is
    # typically capped by the caller's max_count anyway.
    #
    # Why largest-fit and not "tightest fit": the goal of stacking
    # is to use the slot fully — short eps in a 30-min slot should
    # play 4-5 episodes back-to-back, not 2 with 20-min commercial
    # padding. The sanity gate ensures each stacked show still gets
    # the configured commercial floor (default 2 min).
    if len(available_episodes) >= 2:
        floor_s = station_conf.minimum_commercial_floor_seconds
        max_try = min(len(available_episodes), stack_cap_for(slot_seconds))
        # Walk from largest candidate down. First stack that passes
        # both content-fits and sanity wins.
        for stack_size in range(max_try, 1, -1):
            stack = available_episodes[:stack_size]
            combined = sum(e.duration_seconds for e in stack)
            # Content-fits: combined must not exceed slot. (Sanity
            # below is stricter — requires pad too — but we cheap-
            # out here to avoid useless sanity calls.)
            if combined > slot_seconds:
                continue
            if stacking_passes_sanity(
                slot_seconds=slot_seconds,
                stacked_content_seconds=combined,
                stack_size=stack_size,
                minimum_commercial_floor_seconds=floor_s,
            ):
                pad_each = pad_per_show_after_stack(
                    slot_seconds=slot_seconds,
                    stacked_content_seconds=combined,
                    stack_size=stack_size,
                )
                return SizingDecision(
                    kind=BlockKind.STACK,
                    content_blocks=tuple(stack),
                    total_content_seconds=combined,
                    pad_seconds_per_show=pad_each,
                    rationale=(
                        f"stack density={density:.2f} < floor="
                        f"{station_conf.density_floor:.2f}, "
                        f"size={stack_size}, "
                        f"pad_each={pad_each}s ≥ {floor_s}s"
                    ),
                )
        # No stack size 2..max_try passed → break-stretch (Q6)
        # fallback. Compute the would-be 2-stack pad for the
        # diagnostic message (the original failure case operators
        # are most likely to be looking at).
        ep1 = available_episodes[1]
        combined2 = ep0.duration_seconds + ep1.duration_seconds
        pad_total = slot_seconds - ep0.duration_seconds
        return SizingDecision(
            kind=BlockKind.CONTENT,
            content_blocks=(ep0,),
            total_content_seconds=ep0.duration_seconds,
            pad_seconds_per_show=pad_total,
            rationale=(
                f"break_stretch density={density:.2f} < floor, "
                f"no stack size 2..{max_try} passed sanity "
                f"(2-stack would give "
                f"{max((slot_seconds - combined2) // 2, 0)}s "
                f"pad/show, < {floor_s}s floor) — single ep "
                f"with stretched breaks"
            ),
            triggered_break_stretch=True,
        )

    # Only 1 ep available, can't stack — single ep with whatever
    # pad results. Reel-cutter will stretch breaks if needed.
    pad_total = slot_seconds - ep0.duration_seconds
    return SizingDecision(
        kind=BlockKind.CONTENT,
        content_blocks=(ep0,),
        total_content_seconds=ep0.duration_seconds,
        pad_seconds_per_show=pad_total,
        rationale=(
            f"single_ep_only density={density:.2f}, no second ep "
            f"available for stacking"
        ),
        triggered_break_stretch=True,
    )
