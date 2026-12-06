"""Scheduler V2 — core data types.

All types are immutable dataclasses or enums. The pure-function
modules accept these and return new instances — never mutate
inputs. This keeps the algorithm trivially testable and
diff-friendly.

Conventions:
- Durations: integer SECONDS unless field name says otherwise.
  Avoids floating-point drift across long horizons.
- Slot identity: a slot is identified by (station_name, start_dt).
  No DB id at this layer — types are unaware of persistence.
- "next" / "prev" pointers are set by the caller (path_picker)
  rather than baked into the type; types stay flat.
"""

from __future__ import annotations

import datetime
import enum
from dataclasses import dataclass, field
from typing import Optional


# ============================================================
# Enums
# ============================================================

class BlockKind(str, enum.Enum):
    """What kind of block this slot holds.

    Persisted in liquid_blocks.block_kind (TEXT). String values
    are stable identifiers for SQLite + audit log.
    """
    CONTENT = "content"               # normal single-show block
    STACK = "stack"                   # 2+ episodes stacked into slot
    CONSUMED = "consumed"             # eaten by a multi-slot block
    CANCELLED = "cancelled"           # cancelled to absorb overrun
    RANDOM_FILL = "random_fill"       # operator-tagged or 75/25 mix
    OFFAIR = "offair"                 # signoff / standby


class DecisionKind(str, enum.Enum):
    """What kind of decision the scheduler made for this slot.

    Persisted in schedule_decisions.decision_kind. Audit log
    rows for one block can have multiple decisions (e.g. STACK
    + STACK_REJECTED + BREAK_STRETCH if stacking sanity failed).
    """
    SIZING_CLEAN_FIT = "sizing_clean_fit"
    SIZING_STACK = "sizing_stack"
    SIZING_STACK_REJECTED_FLOOR = "sizing_stack_rejected_floor"
    SIZING_BREAK_STRETCH = "sizing_break_stretch"
    BLEED = "bleed"
    PAD_DRAIN = "pad_drain"           # Q2 own-pad drained to 0
    FORWARD_CANCEL = "forward_cancel"
    BACKWARD_ABSORPTION = "backward_absorption"
    MULTI_SLOT_CONSUME = "multi_slot_consume"
    RANDOM_FILL = "random_fill"
    PROTECTION_SET = "protection_set"        # Q5 cancelled → flag set
    PROTECTION_HONORED = "protection_honored"  # Q5 protected, blocked cancel
    PROTECTION_BROKEN = "protection_broken"    # Q5 last-resort
    PROTECTION_STALL = "protection_stall"      # Q7 ≥3 gens warning
    GRID_DRIFT_DETECTED = "grid_drift_detected"  # cardinal contract violation
    MISSING_TAG_METADATA = "missing_tag_metadata"  # Lock B §15.2 — tag has no normal_duration
    MULTICELL_SPAN_CONFLICT = "multicell_span_conflict"  # §16.7 — span needs more cells than contiguously authored


class OverrunStrategy(str, enum.Enum):
    """Which path the algorithm chose to resolve an overrun.

    Used by OverrunResolution to record what happened.
    """
    BLEED_INTERNAL = "bleed_internal"        # own pad absorbed all overrun
    BLEED_CROSS_SHOW = "bleed_cross_show"    # bled into next show's pad
    FORWARD_CANCEL = "forward_cancel"
    FORWARD_CANCEL_PLUS_BLEED = "forward_cancel_plus_bleed"  # Step 2b3
    BACKWARD_ABSORPTION = "backward_absorption"
    COMBINED_BACKWARD_FORWARD = "combined_backward_forward"
    MULTI_SLOT_CONSUME = "multi_slot_consume"
    OVERRUNNING_CANCEL = "overrunning_cancel"  # Q5 last resort if next protected


# ============================================================
# Station config (subset relevant to v2)
# ============================================================

@dataclass(frozen=True)
class StationConfig:
    """The slice of station_conf that v2 cares about. The
    full station config has 30+ fields; v2 only needs these.
    """
    name: str
    schedule_increment_minutes: int        # 30 or 60 typical
    density_floor: float = 0.50            # Q1 lock
    minimum_commercial_floor_minutes: int = 2  # Q2 + Q6 lock
    allow_backward_absorption: bool = True
    scheduler_version: str = "v2"          # 'v1' or 'v2'
    random_fill_dir: Optional[str] = None
    bumpers_dir: Optional[str] = None
    commercial_dir: Optional[str] = None
    # Tags marked as "flagship" — sequences with these tags get
    # higher cancellation cost. Configured per-station so the
    # operator can mark "the show I never want preempted" (e.g.
    # MTV's flagship countdown, Crime TV's premiere block, etc.)
    flagship_tags: tuple[str, ...] = field(default_factory=tuple)
    # Phase 6a — fallback content tag UUID for this station
    # (KREVON_OVERRIDES_REDESIGN.md §11 LOCKED). Optional; None means
    # use the global default from main_config.fallback_tag_id, which
    # itself is optional. When neither is set, off-air is the
    # fallback (legacy behavior).
    fallback_tag_id: Optional[str] = None
    # Overrun ladder step 3 (2026-10-06): an episode up to
    # overrun_bleed_max_minutes past its slot keeps it and its extra
    # minutes play at the start of the next block(s), out of their
    # commercial time — if the schedule is back on the grid by the
    # deadline ('hour': the next top of the hour; 'two_blocks').
    overrun_bleed: bool = True
    overrun_bleed_max_minutes: int = 10
    overrun_bleed_deadline: str = "hour"

    @property
    def schedule_increment_seconds(self) -> int:
        return self.schedule_increment_minutes * 60

    @property
    def minimum_commercial_floor_seconds(self) -> int:
        return self.minimum_commercial_floor_minutes * 60

    def is_flagship(self, tag: Optional[str]) -> bool:
        """True if `tag` is in this station's flagship_tags."""
        return bool(tag) and tag in self.flagship_tags

    @classmethod
    def from_dict(cls, d: dict) -> "StationConfig":
        """Build from raw station_conf dict (the JSON shape)."""
        flagship = d.get("flagship_tags") or ()
        if isinstance(flagship, list):
            flagship = tuple(flagship)
        return cls(
            name=d.get("network_name") or d.get("name", ""),
            schedule_increment_minutes=int(d.get("schedule_increment", 60)),
            density_floor=float(d.get("density_floor", 0.50)),
            minimum_commercial_floor_minutes=int(
                d.get("minimum_commercial_floor_minutes", 2)
            ),
            allow_backward_absorption=bool(
                d.get("allow_backward_absorption", True)
            ),
            scheduler_version=str(d.get("scheduler_version", "v2")),
            random_fill_dir=d.get("random_fill_dir"),
            bumpers_dir=d.get("bumpers_dir") or d.get("bump_dir"),
            commercial_dir=d.get("commercial_dir"),
            flagship_tags=tuple(flagship),
            fallback_tag_id=d.get("fallback_tag_id"),
            overrun_bleed=bool(d.get("overrun_bleed", True)),
            overrun_bleed_max_minutes=int(
                d.get("overrun_bleed_max_minutes", 10)),
            overrun_bleed_deadline=str(
                d.get("overrun_bleed_deadline", "hour")),
        )


# ============================================================
# Slot + content
# ============================================================

@dataclass(frozen=True)
class ContentBlock:
    """A piece of content (typically an episode) with a duration.

    Identified by `realpath` (typically a library_entries.realpath
    string). v2 doesn't care WHAT the file is, only how long.
    """
    realpath: str
    title: str
    duration_seconds: int
    sequence_name: Optional[str] = None       # None for non-sequence picks
    sequence_tag: Optional[str] = None
    sequence_ep_index: Optional[int] = None   # position in the sequence

    @property
    def duration_minutes(self) -> float:
        return self.duration_seconds / 60.0


@dataclass(frozen=True)
class Slot:
    """A single grid slot — start_time anchored, duration =
    schedule_increment.

    `cancellation_protected` reflects whether the sequence cursor
    pointing at this slot's expected content was protected by a
    prior generation's cancellation (Q5).
    """
    start_time: datetime.datetime
    duration_seconds: int                     # = schedule_increment
    expected_content: Optional[ContentBlock] = None
    cancellation_protected: bool = False

    @property
    def end_time(self) -> datetime.datetime:
        return self.start_time + datetime.timedelta(
            seconds=self.duration_seconds
        )

    def aligned_to_grid(self, increment_seconds: int) -> bool:
        """Q7 invariant #1: start_time aligned to grid increment."""
        # Use minute-of-day (since increment is always minute-aligned)
        m = self.start_time.minute + self.start_time.hour * 60
        inc_m = increment_seconds // 60
        return (m * 60) % increment_seconds == 0


# ============================================================
# Sizing decision (Q1 + Q6 outputs)
# ============================================================

@dataclass(frozen=True)
class SizingDecision:
    """Result of running the sizing layer on a (slot, content) pair.

    `kind`:
      CLEAN_FIT     — single ep fits within floor + slot
      STACK         — multiple eps stacked, sanity passed
      BREAK_STRETCH — single ep, density below floor but stack
                      would violate floor (Q6 fallback)
      OVERRUN       — single ep exceeds slot; pass to overrun layer

    `content_blocks` is the chosen list of ContentBlocks (1 for
    CLEAN_FIT/BREAK_STRETCH/OVERRUN, ≥2 for STACK).
    `total_content_seconds` is the sum across content_blocks.
    """
    kind: BlockKind  # CONTENT or STACK
    content_blocks: tuple[ContentBlock, ...]
    total_content_seconds: int
    pad_seconds_per_show: int                 # commercial pad allocation
    rationale: str                            # human-readable reason
    triggered_break_stretch: bool = False     # Q6 fallback marker


# ============================================================
# Overrun resolution
# ============================================================

@dataclass(frozen=True)
class OverrunResolution:
    """How an overrun was resolved.

    Fields meaning depends on `strategy`:
      BLEED_INTERNAL   — `bleed_seconds_into_next` = 0
      BLEED_CROSS_SHOW — `bleed_seconds_into_next` > 0
      FORWARD_CANCEL   — `forward_cancel_slots` > 0, no bleed
      FORWARD_CANCEL_PLUS_BLEED — forward_cancel_slots > 0, bleed > 0
      BACKWARD_ABSORPTION — `cancelled_slot_offset` = -1, only prev cancelled
      COMBINED_BACKWARD_FORWARD — backward + forward_cancel_slots
      OVERRUNNING_CANCEL — primary itself cancelled, replaced by fill
    """
    strategy: OverrunStrategy
    overrun_seconds: int
    primary_pad_drained_seconds: int = 0
    bleed_seconds_into_next: int = 0
    cancelled_slot_offset: Optional[int] = None  # -1 = backward, ignored for forward (use forward_cancel_slots)
    forward_cancel_slots: int = 0  # count of forward slots cancelled (Phase 5+)
    rationale: str = ""


# ============================================================
# Decision (audit log row, in-memory)
# ============================================================

@dataclass(frozen=True)
class Decision:
    """An audit-log row before persistence.

    `slot_start` identifies the slot the decision applies to.
    `kind` is the DecisionKind. `details` is a dict of
    decision-specific data (durations, references, etc.) that
    serializes to JSON for the schedule_decisions.details column.
    """
    slot_start: datetime.datetime
    kind: DecisionKind
    rationale: str
    details: dict = field(default_factory=dict)
