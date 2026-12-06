"""Scheduler V2 — cost compare + protection check (Q5).

Pure functions for ranking cancellation candidates. The
path_picker uses these to choose the cheapest absorption path
when bleed alone is insufficient.

Cost model (initial implementation, refinable later):
    cost = base_cost(content) - flagship_bonus + protection_∞

  base_cost = 1.0 (every block costs 1 unit by default)
  flagship_bonus: shows tagged as flagship cost more to cancel
                  (subtract makes their cost HIGHER... wait, no:
                  flagship cost = 1.0 + bonus → caller picks
                  lowest cost, flagship is least likely chosen)
  protection_∞: protected blocks have effective infinity cost
                (Q5 — never picked unless last-resort)

Future refinements (deferred until v2 in production):
    - Cost weighted by content_type (movie vs episode)
    - Cost weighted by audience-popularity metric
    - Per-station cost overrides

Spec: KREVON_SCHEDULER_V2.md §10 Q5.
"""

from __future__ import annotations

import math
from typing import Optional

from krevon.scheduler_v2.types import ContentBlock


# ============================================================
# Protection
# ============================================================

def is_protected(
    *,
    block_protected_flag: bool,
) -> bool:
    """Currently a passthrough — but kept as a function so future
    additions (e.g. per-station opt-out, content-type exemptions)
    can plug in without rewiring callers."""
    return bool(block_protected_flag)


# ============================================================
# Cost
# ============================================================

# Tunable knobs — exposed as module constants for harness testing
# and future per-station override.
_BASE_COST = 1.0
_FLAGSHIP_BONUS = 5.0  # 5x more expensive to cancel a flagship
_PROTECTED_COST = math.inf
_FORWARD_PENALTY = 0.0   # tie-breaker: prefer backward when equal
_BACKWARD_PENALTY = 0.1  # ...so backward costs slightly more on a tie


def compute_cancel_cost(
    *,
    content: Optional[ContentBlock],
    is_protected_flag: bool,
    is_flagship: bool = False,
    is_backward_candidate: bool = False,
) -> float:
    """Compute the cost of cancelling this block.

    `content` may be None for empty/offair slots — those have a
    cost of 0 (always-cheapest "cancel candidate," which means
    nothing actually gets cancelled).

    `is_flagship` is a per-content marker (could come from a tag,
    a per-station list, or a future "popularity" score).

    `is_backward_candidate` adds a small penalty so that, all else
    equal, forward cancellation wins ties. Reasoning: forward
    cancel keeps prior airing intact; backward absorption rewrites
    a future slot's contents — slightly more disruptive.

    Returns:
        float (may be math.inf for protected blocks).
    """
    # Protection FIRST: _build_forward_slots uses content=None +
    # is_protected=True as its "unknown/tag-only — treat as
    # uncancellable" sentinel. Returning 0.0 for content-None before
    # this check made that sentinel free to cancel — the opposite of
    # its intent. Genuinely empty slots (signoff) carry
    # is_protected=False and still cost 0.
    if is_protected(block_protected_flag=is_protected_flag):
        return _PROTECTED_COST
    if content is None:
        return 0.0
    cost = _BASE_COST
    if is_flagship:
        cost += _FLAGSHIP_BONUS
    if is_backward_candidate:
        cost += _BACKWARD_PENALTY
    else:
        cost += _FORWARD_PENALTY
    return cost


def cheapest_index(costs: list[float]) -> Optional[int]:
    """Return the index of the cheapest non-infinite cost, or None
    if all costs are inf."""
    best_idx = None
    best_cost = math.inf
    for i, c in enumerate(costs):
        if c < best_cost:
            best_cost = c
            best_idx = i
    if best_cost == math.inf:
        return None
    return best_idx
