"""Overnight-only work for background tasks that read whole video files.

A task's config block (media_segments, content_verify,
chapter_detection in main_config.json) may say

    {"overnight_only": true}                 # 01:00 to 07:00
    {"overnight_only": true, "overnight_hours": [0, 6]}

and the task then works only inside those hours (server time, the TZ of
the container), so a small server's CPU is free while people watch. The
light profile (krevon/host_profile.py) sets it on a small server at
first setup; the Features page switches it.

Hours are [start, end): start inclusive, end exclusive, 0-23. An end
below the start wraps through midnight ([22, 6] = 22:00 to 06:00). A
window that starts and ends on the same hour, or a malformed one, means
the default.
"""

from __future__ import annotations

import datetime
from typing import Any, Dict, Optional, Tuple

DEFAULT_HOURS: Tuple[int, int] = (1, 7)


def hours(block: Optional[Dict[str, Any]]) -> Optional[Tuple[int, int]]:
    """The window of this block, or None when it may run any time."""
    if not isinstance(block, dict) or block.get("overnight_only") is not True:
        return None
    raw = block.get("overnight_hours")
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        try:
            start, end = int(raw[0]), int(raw[1])
        except (TypeError, ValueError):
            return DEFAULT_HOURS
        if 0 <= start <= 23 and 0 <= end <= 23 and start != end:
            return (start, end)
    return DEFAULT_HOURS


def _inside(hour: int, window: Tuple[int, int]) -> bool:
    start, end = window
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def is_open(block: Optional[Dict[str, Any]],
            now: Optional[datetime.datetime] = None) -> bool:
    """May the task work now?"""
    window = hours(block)
    if window is None:
        return True
    now = now or datetime.datetime.now()
    return _inside(now.hour, window)


def seconds_until_open(block: Optional[Dict[str, Any]],
                       now: Optional[datetime.datetime] = None) -> float:
    """Seconds until the window next opens; 0 when it is open."""
    window = hours(block)
    now = now or datetime.datetime.now()
    if window is None or _inside(now.hour, window):
        return 0.0
    opens = now.replace(hour=window[0], minute=0, second=0, microsecond=0)
    if opens <= now:
        opens += datetime.timedelta(days=1)
    return (opens - now).total_seconds()


def closes_at(block: Optional[Dict[str, Any]],
              now: Optional[datetime.datetime] = None
              ) -> Optional[datetime.datetime]:
    """When the open window ends; None when there is no window or it
    is closed now."""
    window = hours(block)
    now = now or datetime.datetime.now()
    if window is None or not _inside(now.hour, window):
        return None
    ends = now.replace(hour=window[1], minute=0, second=0, microsecond=0)
    if ends <= now:
        ends += datetime.timedelta(days=1)
    return ends


def describe(block: Optional[Dict[str, Any]]) -> Optional[str]:
    """The window as text for the page ("01:00-07:00"), None when there
    is no window."""
    window = hours(block)
    if window is None:
        return None
    return f"{window[0]:02d}:00–{window[1]:02d}:00"


def wait_seconds(block: Optional[Dict[str, Any]],
                 now: Optional[datetime.datetime] = None,
                 cap: float = 300.0) -> float:
    """How long a closed task sleeps before looking again: until the
    window opens, but never more than ``cap`` so a change on the
    Features page is noticed within a few minutes."""
    return max(1.0, min(cap, seconds_until_open(block, now)))
