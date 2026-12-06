"""One stretch of one file in a block's play list.

A block's plan is a list of these. Its JSON form is what gets stored in
liquid_blocks.plan_json, and both players read that text (the Linux tuner
and the Mac player's PlanItem), so the keys, their order and the rule
that credits_at only appears when it is known must not change.
"""
# Plans are built by the thousand during schedule generation: postponed
# annotations keep the attribute hints below free at run time.
from __future__ import annotations

from typing import Optional


class BlockPlanEntry:
    def __init__(self, the_path: str, skip: float = 0, duration: float = -1,
                 is_stream: bool = False, content_type: str = "feature",
                 media_type: str = "video", credits_at: Optional[float] = None):
        self.path: str = the_path
        # Seconds into the file where this stretch starts, and how long
        # it plays (-1: to the end).
        self.skip: float = skip
        self.duration: float = duration
        self.is_stream: bool = is_stream
        self.content_type: str = content_type
        self.media_type: str = media_type
        # Seconds into the FILE where the episode's end credits start
        # (after its last spoken line). Stations with squeeze_credits
        # shrink the picture there. None when unknown, or when the
        # credits are not inside this stretch.
        self.credits_at: Optional[float] = credits_at

    def toJSON(self) -> dict:
        plan_item = {
            "path": self.path,
            "skip": self.skip,
            "duration": self.duration,
            "is_stream": self.is_stream,
            "content_type": self.content_type,
            "media_type": self.media_type,
        }
        # Left out rather than written as null: plans stored before the
        # field existed have no key at all, and readers treat both alike.
        if self.credits_at is not None:
            plan_item["credits_at"] = self.credits_at
        return plan_item

    def __str__(self) -> str:
        # Log lines only; not parsed anywhere.
        return "PlanEntry: %s skip=%s duration=%s" % (self.path, self.skip, self.duration)
