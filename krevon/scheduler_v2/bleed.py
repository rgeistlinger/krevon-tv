"""Overrun ladder step 3 — "run long and catch up" (2026-10-06).

An episode a few minutes past its slot keeps the slot; the minutes it
runs over play at the START of the next block, which gives them back out
of its commercial time — broadcast's late start: the 8:30 sitcom starts
at 8:33 with shorter breaks and still ends at 9:00. Blocks stay on the
:00/:30 grid (the guide keeps nominal times); only plans change. The
carried minutes are a plan entry of their own, content_type
CARRYOVER, which the airtime-credit agent ignores (it counts features)
and now-showing reports as the show it continues.

If a block's commercials can't hold all of it, its own episode's tail
becomes the carry into the block after (never content cut). The
generator runs this as a trial and rolls it back — the overrun then
displaces as before — unless the schedule is back on the grid by the
deadline (generator.py, `bleed_ctx`).
"""
from __future__ import annotations

from typing import List, Optional, Tuple

CARRYOVER = "carryover"
_FEATURE = (None, "feature")


def _dur(e: dict) -> float:
    return float(e.get("duration") or 0)


def absorb(plan: List[dict], carry: dict, block_seconds: float,
           pad_path: str) -> Tuple[Optional[List[dict]], Optional[dict]]:
    """Fit `carry` ({path, skip, seconds, media_type}) at the head of a
    block's `plan`. Returns (new_plan, next_carry):
      - next_carry None: absorbed; new_plan sums to block_seconds.
      - next_carry dict: the block's commercials weren't enough; its own
        last feature's tail is what carries on.
      - (None, None): this block can't take a carry at all (no plan,
        or nothing but the carry's own show — keep things simple).
    Commercials and bumps go from the END of the block backwards (the
    closing pod first, then earlier ones), whole clips; an over-removal
    is padded with the station card (`pad_path`)."""
    if not plan:
        return None, None
    x = float(carry["seconds"])
    head = {"path": carry["path"], "skip": float(carry["skip"]),
            "duration": round(x, 3), "is_stream": False,
            "content_type": CARRYOVER,
            "media_type": carry.get("media_type") or "video"}
    entries = [dict(e) for e in plan]
    removed = 0.0
    keep: List[dict] = []
    for e in reversed(entries):
        if removed < x and e.get("content_type") not in _FEATURE \
                and e.get("content_type") != CARRYOVER:
            removed += _dur(e)
            continue
        keep.append(e)
    keep.reverse()
    nxt: Optional[dict] = None
    if removed >= x:
        excess = removed - x
        if excess > 0.05:
            keep.append({"path": pad_path, "skip": 0,
                         "duration": round(excess, 3), "is_stream": False,
                         "content_type": "bump", "media_type": "image"})
    else:
        # Not enough commercial time: this block's episode runs past its
        # end by what is left, and its tail becomes the next carry.
        short = x - removed
        feats = [i for i, e in enumerate(keep)
                 if e.get("content_type") in _FEATURE]
        if not feats:
            return None, None
        while short > 0.05 and feats:
            i = feats[-1]
            e = keep[i]
            d = _dur(e)
            take = min(d, short)
            tail_skip = float(e.get("skip") or 0) + d - take
            if nxt is None:
                nxt = {"path": e["path"], "skip": tail_skip,
                       "seconds": take,
                       "media_type": e.get("media_type") or "video"}
            else:
                # an earlier segment of the same feature: extend backwards
                nxt = {**nxt, "skip": tail_skip,
                       "seconds": nxt["seconds"] + take}
            if take >= d - 0.05:
                del keep[i]
                feats.pop()
            else:
                keep[i] = {**e, "duration": round(d - take, 3)}
            short -= take
        if short > 0.05:
            return None, None
    out = [head] + keep
    total = sum(_dur(e) for e in out)
    if nxt is None and abs(total - block_seconds) > 1.0:
        # the block's plan didn't sum to its length to begin with —
        # leave it alone rather than build on a broken plan
        return None, None
    return out, nxt


def deadline_for(block_end, mode: str = "hour"):
    """When the schedule must be back on the grid. 'hour': the first
    top of the hour after the overrunning block's slot ends (agreed
    2026-10-06); 'two_blocks': an hour after it ends."""
    import datetime
    if mode == "two_blocks":
        return block_end + datetime.timedelta(minutes=60)
    nxt = block_end.replace(minute=0, second=0, microsecond=0) \
        + datetime.timedelta(hours=1)
    return nxt
