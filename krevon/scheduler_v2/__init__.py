"""Scheduler V2 — programming-director model.

Phase 1 scaffold: pure-function modules that can be unit-tested
in isolation. NO integration with liquid_manager, LiquidSchedule,
or any production code path yet. The existing v1 scheduler
continues to run unmodified until Phase 7 cutover.

Module layout:
    types.py        — dataclasses + enums (BlockKind, DecisionKind,
                      Slot, ContentBlock, OverrunResolution, etc.)
    sizing.py       — slot-grid construction, density check, stack
                      sanity check (Q1 + Q6 logic)
    overrun.py      — bleed math, asymmetric absorption (Q2),
                      overrun classification
    cost.py         — cancellation cost compare with protection
                      check (Q5)
    path_picker.py  — top-level pick_cheapest_path orchestrator

Spec: KREVON_SCHEDULER_V2.md (design notes kept outside this repository)
Phase 0 harness: tests/scheduler_v2_*.py
"""

from krevon.scheduler_v2.types import (
    BlockKind,
    DecisionKind,
    Slot,
    ContentBlock,
    SizingDecision,
    OverrunResolution,
    Decision,
    StationConfig,
)
from krevon.scheduler_v2.sizing import (
    compute_density,
    should_stack,
    stacking_passes_sanity,
    decide_sizing,
)
from krevon.scheduler_v2.overrun import (
    classify_overrun,
    compute_asymmetric_bleed,
    bleed_within_floor,
)
from krevon.scheduler_v2.cost import (
    compute_cancel_cost,
    is_protected,
)

__all__ = [
    # types
    "BlockKind", "DecisionKind", "Slot", "ContentBlock",
    "SizingDecision", "OverrunResolution", "Decision",
    "StationConfig",
    # sizing
    "compute_density", "should_stack", "stacking_passes_sanity",
    "decide_sizing",
    # overrun
    "classify_overrun", "compute_asymmetric_bleed", "bleed_within_floor",
    # cost
    "compute_cancel_cost", "is_protected",
]
