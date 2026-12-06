"""House-wide loudness leveling — one definition for every screen.

The browser Live TV stream (livetv_broadcaster) and the TV players
(Linux Qt, Mac) all play through it. Master serves the players the
finished mpv `af` string from /player/audio-config, so changing how
the house levels audio is a master-only change.

A compressor + limiter, not loudnorm: loudnorm measures over a ~3 s
window and mpv restarts it whenever a file's audio format differs, so
a loud ad played at full volume for about half a second before it
caught up (seen on the TVs, 2026-10-01); in the encoder its
lookahead also stamped audio a minute ahead on a filter rebuild
(2026-09-30). The compressor acts within 10 ms and the limiter within
5 ms, with nothing to measure first. Measured on Live TV: ad-vs-show
spread 12.7 dB raw -> 3.5 dB.
"""
from __future__ import annotations


def leveling_filters(target_lufs: int = -24) -> str:
    """The libavfilter chain (no lavfi=[] wrapper)."""
    return (f"acompressor=threshold={int(target_lufs) - 2}dB:ratio=4:attack=10:"
            f"release=300:makeup=2,"
            f"alimiter=limit=0.84:attack=5:release=50:level=disabled")


def player_af(target_lufs: int = -24) -> str:
    """The mpv `af` property value for a TV player."""
    return f"lavfi=[{leveling_filters(target_lufs)}]"
