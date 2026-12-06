"""Cutting a show into pieces with its commercial breaks between them.

The result is a block's play list (plan_json): the opening bump, the
show's pieces and each reel's bumps and commercials in airing order, and
the closing bump.
"""
from __future__ import annotations

from krevon.block_plan import BlockPlanEntry
from krevon.media_processor import MediaProcessor


def _bump(bump: dict) -> BlockPlanEntry:
    return BlockPlanEntry(bump["path"], 0, bump["duration"], content_type="bump",
                          media_type=bump.get("media_type", "video"))


def _piece(show, skip, duration) -> BlockPlanEntry:
    return BlockPlanEntry(show.path, skip, duration, content_type=show.content_type,
                          media_type=show.media_type)


def _length(segment: dict) -> float:
    # segment_duration runs to the next segment's start (the last one to
    # the end of the file), closing the small gaps ffprobe leaves between
    # one chapter's end and the next one's start and keeping the credits.
    # Older break-point lists only have start and end.
    return segment.get("segment_duration", segment["chapter_end"] - segment["chapter_start"])


class ReelCutter:
    @staticmethod
    def cut_reels_into_base(base_clip, reel_blocks, base_offset, base_duration, break_strategy,
                            start_bump, end_bump, break_points=None):
        """The plan for one show (base_clip) and its reels.

        - No reels, break_strategy "end", or one reel with at most one
          segment: the show plays whole from base_offset for
          base_duration, then the reels.
        - "center": the show in two halves with all the reels between.
        - Several reels and no break points: the show in equal parts
          (its full duration over the number of reels), a reel after each.
        - Otherwise the break points decide: first segment, then a reel
          and the next segment in turn until both run out (leftover reels
          end the block, leftover segments play back to back).

        The reels are taken off reel_blocks as they are placed. The break
        points are put in time order in a new list, but their dicts gain
        segment_duration (see MediaProcessor.calc_black_segments).
        """
        if break_points:
            break_points = MediaProcessor.calc_black_segments(break_points, base_clip.duration)

        plan = []
        if start_bump:
            plan.append(_bump(start_bump))

        reel_count = len(reel_blocks) if reel_blocks else 0
        whole_show = (reel_count == 0
                      or break_strategy in ("end", "center")
                      or (reel_count == 1 and (not break_points or len(break_points) <= 1)))

        if whole_show:
            if break_strategy == "center":
                half = base_duration / 2
                plan.append(_piece(base_clip, base_offset, half))
            else:
                plan.append(_piece(base_clip, base_offset, base_duration))
            for reel in reel_blocks:
                plan += reel.make_plan()
            if break_strategy == "center":
                plan.append(_piece(base_clip, base_offset + half, half))
        elif not break_points:
            part = base_clip.duration / reel_count
            skip = base_offset
            for reel in reel_blocks[:reel_count]:
                plan.append(_piece(base_clip, skip, part))
                plan += reel.make_plan()
                skip += part
        else:
            first = break_points.pop(0)
            plan.append(_piece(base_clip, first["chapter_start"], _length(first)))
            while True:
                if reel_blocks:
                    plan += reel_blocks.pop(0).make_plan()
                if break_points:
                    segment = break_points.pop(0)
                    plan.append(_piece(base_clip, segment["chapter_start"], _length(segment)))
                if not break_points and not reel_blocks:
                    break

        if end_bump:
            plan.append(_bump(end_bump))
        return plan
