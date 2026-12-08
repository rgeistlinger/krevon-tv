"""Master-side per-channel HLS broadcaster.

v4 architecture: mpv subprocess (decoder + filter + transcoder) →
unix pipe → ffmpeg subprocess (-re paced HLS remuxer). mpv handles
file boundaries + normalization (the part it's good at); ffmpeg's
``-re`` flag handles real-time pacing (the part it's been good at
since 2002).

Why TWO subprocesses, not one?
------------------------------
v3 used libmpv-in-process with mpv's encode mode (``--o=...
--of=hls``). That should have worked, but mpv's encode mode is
fundamentally a TRANSCODER design: it has no rate clock when run
headless (no display vsync, no real audio device), so it ran the
encoder as fast as the CPU allowed regardless of ``untimed=no``.
Symptom: the entire programming block re-encoded in seconds, the
HLS rolling window deleted segments before browsers could fetch
them, the player appeared to "skip forward" by the rolling
window's length on every fetch. We tried the documented fixes
(``correct_pts=no``, ``video_sync=audio``, ``audio_wait_open``,
``cache_secs=30``, the audio aresample filter) and the skip
persisted — the rate cap simply isn't there in encode mode.

ffmpeg's ``-re`` flag IS the rate cap: it pretends-to-stream the
input at native frame rate, so the HLS muxer downstream produces
exactly one second of output per second of wall clock. By moving
the HLS muxing to ffmpeg with ``-c copy -re``, we get real-time
pacing without any re-encoding (mpv already encoded; ffmpeg just
remuxes packets). The pipe between them stays drained because
ffmpeg consumes constantly, so the v2 pipe-jam failure mode
(transient ffmpeg encoder stalls back-pressuring mpv) is gone —
``-c copy`` is too cheap to stall.

Pipeline shape::

    runtime/livetv/ch_N/                       (channel work dir)
      ├── stream.m3u8                          (HLS manifest)
      ├── seg00000.ts ...                      (HLS segments)
      └── mpv.sock                             (mpv IPC for loadfile)

    [mpv subprocess]
        --o=- --of=mpegts                      # write encoded TS to stdout
        --ovc=libx264 --oac=aac                # one encode pass
        --vf=lavfi=[scale,pad,fps=30,...]      # video PTS regeneration
        --af=lavfi=[aresample=async=1,...]     # audio PTS regeneration
        --input-ipc-server=mpv.sock            # extender feeds via IPC
              │
              ▼  (kernel pipe, 64KB buffer; ffmpeg drains it constantly)
    [ffmpeg subprocess]
        -re -i pipe:0                          # real-time input pacing
        -c copy                                # NO re-encode
        -f hls -hls_time 2 -hls_list_size 20
        -hls_flags delete_segments+independent_segments
                  +omit_endlist+discont_start
        -hls_segment_filename seg%05d.ts
        stream.m3u8

Architectural history (all 2026-04-29):
  v1  ffmpeg + concat demuxer. DTS spirals on mixed pools.
  v2  mpv-subprocess → ffmpeg-encoder via pipe. ffmpeg's encoder
      stalls back-pressured mpv via blocked stdout. Mode: pipe
      jam.
  v3  libmpv in-process, encode mode. Mode: encode mode bypasses
      real-time pacing, ran 12-15× wall-clock, HLS rolling window
      ate segments before browsers could fetch them.
  v4  (this) mpv subprocess → ffmpeg ``-re -c copy``. mpv encodes
      ONCE, ffmpeg only paces + remuxes. ``-re`` is the canonical
      real-time clock; ``-c copy`` keeps the pipe drained.

Lifecycle (unchanged externally):
  * Pure on-demand: first viewer fetch spawns the subprocess pair.
  * Idle reaper sweeps every 2s; release-flagged channels die in
    5s, idle channels die after ``livetv_idle_timeout_seconds``.
  * Schedule extender appends new files to mpv's playlist via
    IPC every 60s as wall-time advances.
  * Concurrency cap (``livetv_max_concurrent_channels``) returns
    503 to the N+1th client past the cap.

Replaces the per-player screen-capture path
-------------------------------------------
The pre-2026-04-29 design had each player run its own ffmpeg
x11grab / ScreenCaptureKit pipeline serving HLS at
``/stream/start`` + ``/hls/*``. That code (``krevon/stream_manager.py``,
mac-player ``StreamManager.swift`` + ``StreamRoutes.swift`` +
``ScreenCapturer.swift`` + ``HLSWriter.swift``) was retired with
this broadcaster — players don't host streams anymore, master
does, and players redirect/proxy ``/livetv/*`` upstream. Removed
in commit history, see the "remove obsolete screen-capture
livetv" commit.
"""

from __future__ import annotations

import datetime
import logging
import os
import shutil
import subprocess
import threading
import time
from typing import Any, Optional, List, Tuple

from krevon import mpv_ipc
from krevon import screens as _screens
from krevon import video_encoder as _venc

_log = logging.getLogger("Krevon.livetv_broadcaster")

# Where each channel's HLS output lives.
_BROADCAST_ROOT = "runtime/livetv"

_SCHEDULE_PEEK_SECONDS = 30 * 60
_SCHEDULE_EXTEND_INTERVAL_SECONDS = 60.0
# The extender tops the queue up only when less than this much schedule
# is still ahead of the wall clock. Without it every 60 s tick queued
# another 30-minute window from the end of the last one — Med TV,
# 2026-10-01, was queued to 10:22 four minutes after an 08:06 tune-in —
# and a schedule rebuild couldn't reach anything already queued.
_SCHEDULE_LOW_WATER_SECONDS = 15 * 60


def _needs_more_schedule(last_loaded_end: Optional[datetime.datetime],
                         now: Optional[datetime.datetime] = None) -> bool:
    """Is the queued schedule running low (or not started)?"""
    if last_loaded_end is None:
        return True
    now = now or datetime.datetime.now()
    return (last_loaded_end - now).total_seconds() < _SCHEDULE_LOW_WATER_SECONDS
def _queue_running_low(queued_until: Optional[float],
                       now_mono: Optional[float] = None) -> bool:
    """Is what mpv has queued about to run out — measured in REAL
    seconds on the monotonic clock? Naive wall-clock labels can't tell:
    on the fall-back night the schedule's labelled timeline is an hour
    shorter than real time, so the queue drained while the labels still
    said an hour was left — ~45 min of dead stream (wide review
    2026-10-01). The labels still decide WHERE the next window starts;
    this decides WHEN to fetch it."""
    if queued_until is None:
        return True
    now_mono = time.monotonic() if now_mono is None else now_mono
    return queued_until - now_mono < _SCHEDULE_LOW_WATER_SECONDS


def _walk_past_gap(last_end: Optional[datetime.datetime],
                   now: Optional[datetime.datetime] = None
                   ) -> datetime.datetime:
    """Where the next schedule peek starts after an EMPTY one: a window
    further on, never past now + one window, and never behind now (a
    stream re-anchors instead of replaying hours-old blocks)."""
    now = now or datetime.datetime.now()
    step = datetime.timedelta(seconds=_SCHEDULE_PEEK_SECONDS)
    if last_end is None:
        return now
    return max(min(last_end + step, now + step), now)


_full_seconds_cache: dict = {}


def _item_seconds(abs_path: str, start_at: Optional[float],
                  end_at: Optional[float]) -> float:
    """How long one queued item plays, in real seconds."""
    if start_at is not None and end_at is not None and end_at > start_at:
        return float(end_at - start_at)
    full = _full_seconds_cache.get(abs_path)
    if full is None:
        try:
            out = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", "--", abs_path],
                capture_output=True, text=True, timeout=5)
            full = float(out.stdout.strip() or 0)
        except Exception:  # noqa: BLE001
            full = 0.0
        if len(_full_seconds_cache) > 4096:
            _full_seconds_cache.clear()
        _full_seconds_cache[abs_path] = full
    if full <= 0:
        return 0.0
    return max(0.0, full - float(start_at or 0))


_IDLE_REAPER_INTERVAL_SECONDS = 2.0
_RELEASE_GRACE_SECONDS = 5.0


# ---------------------------------------------------------------------
# Schedule peek — same logic as before. Returns flat list of
# (path, start_seconds, end_seconds, block_end_time) tuples.
# ---------------------------------------------------------------------


def _station_id_abs(station_name: str, filler_path: str) -> Optional[str]:
    """Absolute path of the channel's Station ID when ``filler_path`` is
    the shipped black filler and the master has rendered one."""
    if not _screens.is_gap_filler(filler_path):
        return None
    p = _screens.station_id_for({"network_name": station_name})
    return os.path.abspath(p) if p else None


def _station_screen_abs(station_name: str, kind: str) -> Optional[str]:
    """Absolute path of the channel's own Goodnight / Off-air screen when
    the master has rendered it, else the shipped generic file; None when
    neither is on disk. Same order as the TVs (screens.resolve)."""
    p = _screens.resolve({"network_name": station_name}, kind)
    return os.path.abspath(p) if p else None


def _looped(path: str, duration: float, offset: float,
            block_end: datetime.datetime) -> list:
    """``duration`` seconds of a looping clip (the Off-air screen, the
    Station ID) as items of at most one pass each, starting ``offset``
    seconds in. One item for the whole stretch would end when the clip
    does (three minutes) and leave the rest of a 30-minute block empty."""
    clip = _item_seconds(path, None, None)
    if clip <= 0:
        return []
    return [_Item(path, s0, s1, block_end)
            for s0, s1 in _screens.id_pieces(duration, offset, clip)]


def _gap_pad(station_name: str, block: Any, duration: float) -> list:
    """What fills a block whose plan has nothing left to play: during
    off-air hours the channel's Off-air screen (the goodnight picture);
    in a programme block the channel's Station ID, or the Off-air screen
    when it has none. It used to be the shipped test card every time."""
    off_air = getattr(block, "liquid_type", "") == "LiquidOffAirBlock" \
        or type(block).__name__ == "LiquidOffAirBlock"
    if not off_air:
        sid = _screens.station_id_for({"network_name": station_name})
        if sid:
            return _looped(os.path.abspath(sid), duration, 0.0, block.end_time)
    screen = _station_screen_abs(station_name, "offair")
    return _looped(screen, duration, 0.0, block.end_time) if screen else []


class _Item(tuple):
    """A schedule-peek item, ``(filepath, start_seconds, end_seconds,
    block_end_time)``. `squeeze` is set on an episode's end-credits
    item on a squeeze_credits station: {"boundary": block end,
    "next_path": next show in the same block or None} — the broadcaster
    burns the Coming Up Next promo around it (krevon/livetv_squeeze.py)."""
    squeeze: Optional[dict] = None

    def __new__(cls, path, start, end, block_end, squeeze=None):
        obj = super().__new__(cls, (path, start, end, block_end))
        obj.squeeze = squeeze
        return obj


def _peek_schedule_window(
    station_name: str,
    starting_at: datetime.datetime,
    window_seconds: int = _SCHEDULE_PEEK_SECONDS,
    skip_before_end: Optional[datetime.datetime] = None,
    squeeze: bool = False,
) -> List[Tuple[str, float, Optional[float], datetime.datetime]]:
    """Return upcoming schedule items as
    ``(filepath, start_seconds, end_seconds, block_end_time)``.
    Same shape + semantics as the v2 implementation; preserved
    intact because the planning logic is independent of how the
    items are fed to mpv. With `squeeze` (the station's
    squeeze_credits), an episode entry carrying `credits_at` is
    queued as two items — up to the credits, then the credits, the
    second tagged for the squeezed promo (_Item.squeeze)."""
    try:
        from krevon.liquid_io import LiquidIO
        from krevon.media_path import resolve_library_path
    except Exception as e:
        _log.warning("schedule peek: import failed: %s", e)
        return []

    end = starting_at + datetime.timedelta(seconds=window_seconds)
    try:
        blocks = LiquidIO().query_liquid_blocks(
            station_name,
            starting_at.strftime("%Y-%m-%d %H:%M:%S"),
            end.strftime("%Y-%m-%d %H:%M:%S"),
        )
    except Exception as e:
        _log.warning("schedule peek: query_liquid_blocks failed: %s", e)
        return []

    IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp")

    out: List[Tuple[str, float, Optional[float], datetime.datetime]] = []
    is_first_block = True
    # Local copy of starting_at — we re-anchor it forward when a
    # block's plan is exhausted before wall-clock reaches its
    # nominal end (see the "plan-exhausted skip" path below).
    effective_starting_at = starting_at
    for block in blocks:
        if skip_before_end is not None and block.end_time <= skip_before_end:
            continue
        plan = getattr(block, "plan", None) or []
        elapsed = 0.0
        if is_first_block and effective_starting_at > block.start_time:
            elapsed = (effective_starting_at - block.start_time).total_seconds()

        # Track items emitted from THIS block so we can detect the
        # "plan exhausted but wall-clock still inside block" boundary
        # case after iterating. This was Bug B in the long-standing
        # tune-in-wrong-block hunt: at a block transition, several
        # things conspire to leave a block emitting zero items:
        #  * Float-summed entry durations totaling slightly LESS
        #    than (block.end_time - block.start_time) — e.g. plan
        #    sums to 1799.4 for a 1800s block; tune at 1799s and
        #    every entry's `entry_end_in_plan <= elapsed + 0.5`
        #    fires.
        #  * Image fillers at the tail — a still other than the
        #    shipped black filler (which becomes the Station ID when
        #    the channel has one) is filtered by the IMAGE_EXTS guard
        #    regardless of duration, so plan_total can include it but
        #    it never emits.
        #  * "Gap-at-end-of-plan" schedules with ~24 min of content
        #    in a 30 min block — fires up to 6 minutes before
        #    boundary.
        # When the outer loop falls through with no items emitted,
        # the NEXT block's first entry lands as item 1 with
        # start=0.0. mpv encodes that frame-zero IMMEDIATELY at
        # tune-in time, so the player sees the next block's content
        # AT TUNE-IN, not at the block boundary — potentially many
        # minutes early.
        #
        # Fix: count emissions from this block; if zero, emit a
        # single off-air pad item with duration = (block.end_time
        # - effective_starting_at). The pad plays at wall-clock
        # pace (ffmpeg -re), so by the time mpv finishes it and
        # advances to the next block's frame-zero, wall-clock HAS
        # crossed the boundary and the new content plays at the
        # right moment. The pad is the channel's own Off-air screen
        # in off-air hours, else its Station ID (_gap_pad); no pad
        # (= same as old buggy behavior, no worse) when it has neither.
        emitted_for_block = 0
        block_open_index = len(out)

        cumulative = 0.0
        for idx, entry in enumerate(plan):
            entry_path = getattr(entry, "path", None)
            entry_skip = float(getattr(entry, "skip", 0) or 0)
            entry_dur = float(getattr(entry, "duration", 0) or 0)
            is_stream = bool(getattr(entry, "is_stream", False))
            if not entry_path or entry_dur <= 0 or is_stream:
                cumulative += entry_dur
                continue
            screen_kind = _screens.generic_kind(entry_path)
            if screen_kind == "offair":
                # The shipped off-air card becomes the channel's own
                # Off-air screen, looped for the whole entry, as on the TVs.
                entry_end_in_plan = cumulative + entry_dur
                screen = _station_screen_abs(station_name, "offair")
                if screen and not (elapsed > 0 and entry_end_in_plan <= elapsed + 0.5):
                    into = max(0.0, elapsed - cumulative) if elapsed > 0 else 0.0
                    items = _looped(screen, entry_dur, into, block.end_time)
                    out.extend(items)
                    if items:
                        emitted_for_block += 1
                cumulative = entry_end_in_plan
                continue
            if entry_path.lower().endswith(IMAGE_EXTS):
                # The black filler becomes the channel's Station ID here
                # too, as on the TVs (release review 2026-11-28): the
                # looping clip in slices that add up to the gap. Any
                # other still is skipped as before.
                sid = _station_id_abs(station_name, entry_path)
                entry_end_in_plan = cumulative + entry_dur
                if sid and not (elapsed > 0 and entry_end_in_plan <= elapsed + 1.0):
                    into = max(0.0, elapsed - cumulative) if elapsed > 0 else 0.0
                    for s0, s1 in _screens.id_pieces(entry_dur, into):
                        out.append(_Item(sid, s0, s1, block.end_time))
                    emitted_for_block += 1
                cumulative = entry_end_in_plan
                continue
            # "Coming Up Next" bumper: ensure the file exists (render it
            # on demand if the agent hasn't yet), else skip ONLY that
            # bumper entry so mpv never stalls on a missing reserved
            # slot. Never affects normal content entries.
            _is_bumper = False
            try:
                from krevon import coming_up_bumper as _cub
                _is_bumper = _cub.is_bumper_path(entry_path)
                if _is_bumper and not _cub.ensure_bumper_rendered(entry_path):
                    cumulative += entry_dur
                    continue
            except Exception as _e:
                if _is_bumper:
                    cumulative += entry_dur
                    continue  # bumper only; fall through for real content
            resolved = resolve_library_path(entry_path) or entry_path
            if screen_kind == "goodnight":
                # The channel's own Goodnight (it names the return time).
                resolved = _station_screen_abs(station_name, "goodnight") or resolved
            if resolved.startswith("http://") or resolved.startswith("https://"):
                cumulative += entry_dur
                continue
            entry_end_in_plan = cumulative + entry_dur
            if elapsed > 0 and entry_end_in_plan <= elapsed + 0.5:
                cumulative = entry_end_in_plan
                continue
            start_in_file = entry_skip
            this_dur = entry_dur
            if elapsed > 0 and cumulative < elapsed:
                offset_into_entry = elapsed - cumulative
                if entry_dur - offset_into_entry < 1.0:
                    cumulative = entry_end_in_plan
                    continue
                start_in_file = entry_skip + offset_into_entry
                this_dur = entry_dur - offset_into_entry
            end_in_file = start_in_file + this_dur
            credits_at = getattr(entry, "credits_at", None) if squeeze else None
            if credits_at is not None and float(credits_at) < end_in_file - 1.0:
                # tuned in during the credits → the whole item is credits
                credits_at = max(float(credits_at), start_in_file)
                nxt = next((getattr(e, "path", None) for e in plan[idx + 1:]
                            if getattr(e, "content_type", "feature")
                            in (None, "feature")
                            and getattr(e, "path", None) not in (None, entry_path)),
                           None)
                if credits_at - start_in_file >= 0.5:
                    out.append(_Item(resolved, start_in_file, credits_at,
                                     block.end_time))
                out.append(_Item(resolved, credits_at, end_in_file,
                                 block.end_time,
                                 {"boundary": block.end_time,
                                  "next_path": nxt}))
            else:
                out.append(_Item(resolved, start_in_file, end_in_file,
                                 block.end_time))
            emitted_for_block += 1
            cumulative = entry_end_in_plan

        # Plan-exhausted pad (see big comment block above the inner
        # loop for the full explanation). If the inner loop produced
        # zero playable items but wall-clock is still inside this
        # block's nominal interval, we'd otherwise fall through to
        # the next block's frame-zero — which the player would see
        # AT TUNE-IN INSTANT instead of at the block boundary. Pad
        # the gap (_gap_pad: the channel's Off-air screen or Station
        # ID) so the next block plays at the right wall-clock moment.
        if emitted_for_block == 0 and is_first_block:
            pad_duration = (block.end_time - effective_starting_at).total_seconds()
            if pad_duration > 0.5:
                out.extend(_gap_pad(station_name, block, pad_duration))
            effective_starting_at = block.end_time
            # Stay first-block-true so the NEXT block re-anchors
            # elapsed against its own start_time correctly.
            continue

        is_first_block = False
    return out


# ---------------------------------------------------------------------
# Per-channel broadcaster — libmpv in-process
# ---------------------------------------------------------------------


class ChannelBroadcaster:
    """One mpv+ffmpeg subprocess pair per channel-variant.

    A "variant" is one output aspect (e.g. ``"primary"`` for the
    historical single-aspect mode, or ``"16x9"`` / ``"4x3"`` when a
    multi-aspect coordinator is running both side by side). Multi-
    aspect channels run two ChannelBroadcaster instances in parallel,
    each producing its own HLS at its own aspect; a stitcher composes
    a master playlist that references whichever variant matches the
    currently-airing block's aspect.

    `variant_label` disambiguates the output dir + IPC socket so
    multiple instances per channel coexist without stomping on each
    other. Default ``"primary"`` matches the historical single-
    encoder behavior — single-aspect channels keep using it and
    nothing about their on-disk layout changes (their files just sit
    one directory deeper now under ``ch_N/primary/``).

    `force_aspect` lets a coordinator override the station's
    ``livetv_aspect`` setting per-variant, so it can spawn BOTH 16:9
    and 4:3 instances on the same station regardless of what the
    config field says.
    """

    def __init__(self, station: dict, settings: dict,
                 *, variant_label: str = "primary",
                 force_aspect: Optional[str] = None,
                 disable_extender: bool = False):
        self.station = station
        self.station_name: str = station.get("network_name") or "?"
        self.channel_number: int = int(station.get("channel_number") or 0)
        self.settings = settings
        self.variant_label = variant_label
        self.force_aspect = force_aspect
        self.disable_extender = disable_extender
        # Per-variant output dir: ch_5/primary, ch_5/16x9, ch_5/4x3.
        # Path is consumed by both this broadcaster (writing) and the
        # /livetv/channel/{N}/{seg}.ts endpoint (reading); the API
        # layer uses _channel_dir() which knows about this nesting.
        ch_root = os.path.join(_BROADCAST_ROOT, f"ch_{self.channel_number}")
        self.output_dir = os.path.join(ch_root, variant_label)
        self.manifest_path = os.path.join(self.output_dir, "stream.m3u8")
        # A Unix socket in the output folder; a named pipe on Windows.
        self.ipc_socket_path = mpv_ipc.ipc_path(self.output_dir)
        # Subprocess handles + log readers.
        self._mpv_proc: Optional[subprocess.Popen] = None
        self._ffmpeg_proc: Optional[subprocess.Popen] = None
        self._mpv_log_thread: Optional[threading.Thread] = None
        self._ffmpeg_log_thread: Optional[threading.Thread] = None
        self._extender_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._last_viewer_seen_at: float = time.time()
        self._release_requested_at: Optional[float] = None
        self._lock = threading.Lock()
        self._ipc_lock = threading.Lock()  # serialize IPC writes
        self._last_loaded_block_end: Optional[datetime.datetime] = None
        # Monotonic time mpv's queue runs out (see _queue_running_low).
        self._queued_until: Optional[float] = None

    # ---- lifecycle ----

    def start(self) -> None:
        """Spawn the mpv+ffmpeg subprocess pair, push initial
        schedule items via mpv IPC, launch the extender thread."""
        try:
            os.umask(0o022)
        except Exception:
            pass
        os.makedirs(self.output_dir, exist_ok=True)
        try:
            os.chmod(self.output_dir, 0o755)
        except OSError:
            pass

        # Wipe stale segments + manifests + sockets from any prior run
        # (the socket may be in the temp folder: mpv_ipc.ipc_path).
        mpv_ipc.clear(self.ipc_socket_path)
        for f in os.listdir(self.output_dir):
            full = os.path.join(self.output_dir, f)
            if f.endswith(".ts") or f.endswith(".m3u8") or f == "mpv.sock":
                try:
                    os.unlink(full)
                except OSError:
                    pass

        # Sanity: confirm the binaries exist before forking.
        for tool in ("mpv", "ffmpeg"):
            if shutil.which(tool) is None:
                raise RuntimeError(
                    f"livetv: '{tool}' not on PATH; install via Dockerfile/apt"
                )

        s = self.settings
        h = int(s.get("livetv_video_height", 720))
        # Per-station aspect override: a sitcom-only channel can
        # set "livetv_aspect": "4_3" in its station_conf to encode at
        # 4:3 dims, so 4:3 content fills the encoded frame instead
        # of getting baked-in pillarbox bars. Browser fullscreen on
        # a 16:9 monitor naturally pillarboxes a 4:3 video the same
        # amount — net visual result is identical, BUT 16:9 content
        # on a 4:3-set channel gets letterboxed by the encoder, so
        # the override is only worth it on channels that are
        # exclusively (or near-exclusively) 4:3.
        # Default is 16:9 for backward compatibility with the
        # existing live TV encoder behavior.
        # force_aspect (set by the multi-variant coordinator) wins
        # over the station-level livetv_aspect, so a coordinator can
        # spawn both 16:9 and 4:3 variants on the same channel
        # regardless of what the config says.
        aspect_label = (self.force_aspect
                        or self.station.get("livetv_aspect")
                        or s.get("livetv_default_aspect")
                        or "16_9")
        if str(aspect_label).strip() == "4_3":
            # Round to even — h264 needs it.
            w = ((h * 4 // 3) // 2) * 2
        else:
            w = int(s.get("livetv_video_width", 1280))
        fps = int(s.get("livetv_video_fps", 30))
        # the frame the encoder is locked to — a squeezed-credits item's
        # own filter (krevon/livetv_squeeze.py) must produce exactly it
        self._frame = (w, h, fps)
        v_kbps = int(s.get("livetv_video_bitrate_kbps", 2000))
        a_kbps = int(s.get("livetv_audio_bitrate_kbps", 96))
        preset = s.get("livetv_x264_preset") or "ultrafast"
        gop = fps * 2

        # Filter graph for video normalization. mpv's --vf takes a
        # SINGLE `lavfi=[<libavfilter graph>]` filter to embed a
        # full ffmpeg filter chain. Earlier wrong forms:
        #   * Multiple `lavfi=[a],lavfi=[b]` — mpv parses each as a
        #     separate independent graph; only the first runs.
        #   * `lavfi=graph=[...]` — mpv interprets `graph` as the
        #     option key, not as the bracketed-content marker, so
        #     the graph never registers.
        # The "Ignoring mid-stream parameter changes!" warning that
        # caused the 10s-skip symptom is from vo/lavc: it discards
        # frames whose params (size, SAR, pix_fmt, AND color
        # metadata) don't match the encoder's init params. Locking
        # size+SAR+fps+pix_fmt isn't enough — `setparams` forces
        # the color metadata too so heterogeneous source files
        # (BT.601 SD, BT.709 HD, full-range, limited-range, mixed
        # commercials) all reach the encoder with IDENTICAL frame
        # params, init never invalidates, no frames get dropped.
        vf = (
            f"lavfi=["
            f"scale=iw*sar:ih,"
            f"scale={w}:{h}:force_original_aspect_ratio=decrease:flags=lanczos,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black,"
            f"setsar=1,"
            f"fps={fps},"
            f"format=yuv420p,"
            f"setparams=range=tv:colorspace=bt709:color_primaries=bt709:color_trc=bt709"
            f"]"
        )

        # Audio filter chain. Earlier (v3) included `aresample=async=1`
        # to regenerate audio timestamps continuously across file
        # boundaries — but that was diagnosing the wrong problem.
        # The "skip" was encode-mode not pacing; ffmpeg's `-re` now
        # solves that. With `async=1` still active alongside the
        # video `fps=30` regeneration, audio and video timelines
        # were each independently regenerated and slowly drifted
        # apart over a long playback (audio sync issue).
        #
        # Keep the channel/format normalization (encoder needs
        # uniform input). Drop the async resampling: with
        # `gapless-audio=yes`, mpv handles file-boundary continuity
        # natively, and `--video-sync=audio` keeps video pegged to
        # whatever the audio clock actually is, drift-free.
        #
        # Loudness leveling (Tier 1, 2026-06-03): when enabled, hot
        # commercials are pulled toward the program level. Non-destructive:
        # a playback-time filter, source files untouched.
        #
        # 2026-09-30: loudnorm is OUT of the live chain. mpv rebuilds the
        # audio filter graph at every switch to a file with a different
        # audio format (48 kHz episode -> 32 kHz bumper -> 44.1 kHz ad),
        # and loudnorm — which holds ~3 s of lookahead — emitted audio
        # stamped ~60 s in the future on that rebuild ("[ao/lavc] audio
        # frame pts went backwards ... autofixed"). The server stream
        # recovers, but a browser's player that buffered audio a minute
        # ahead never does: low-pitched, crackling sound until a reload
        # (seen on Toon TV). Reproduced offline; gone without loudnorm.
        # A compressor + limiter has no lookahead buffer, so a rebuild is
        # harmless, and it still pulls hot commercials toward the show
        # (measured: ad-vs-show spread 12.7 dB raw -> 3.5 dB).
        _norm = "aresample=48000,aformat=channel_layouts=stereo:sample_fmts=fltp"
        _loudness_on = bool((s.get("features") or {}).get("loudness", True))
        if _loudness_on:
            _lufs = int(s.get("livetv_loudness_target_lufs", -24))
            from krevon.audio_leveling import leveling_filters
            af = f"lavfi=[{_norm},{leveling_filters(_lufs)}]"
        else:
            af = f"lavfi=[{_norm}]"

        # libavformat HLS muxer options. `discont_start` adds an
        # `#EXT-X-DISCONTINUITY` tag at the start of each segment
        # any time a discontinuity DOES slip past the filter chain;
        # hls.js treats it as a clean cut instead of "must catch
        # up to live edge", so even the worst case stays smooth.
        ofopts = (
            f"hls_time=2,"
            f"hls_list_size=20,"
            f"hls_flags=delete_segments+independent_segments+omit_endlist+discont_start,"
            f"hls_segment_filename={os.path.join(self.output_dir, 'seg%05d.ts')}"
        )

        # Video encoder options. Encoder is host-selected via
        # KREVON_VIDEO_ENCODER (libx264 default; h264_nvenc on the GPU
        # master). The vf chain above already outputs 8-bit yuv420p, so
        # h264_nvenc — which can't encode 10-bit H.264 — always gets a
        # valid input. The libx264 branch is byte-identical to before.
        _ovc = _venc.live_encoder()
        # The per-encoder option strings live in video_encoder.live_ovcopts
        # (nvenc: p-state preset, tune=ull — ULTRA-low-latency, no
        # B-frames or lookahead, which plain tune=ll lacked, making the
        # live edge lag and HLS underrun — CBR for steady segment timing;
        # libx264: tune=zerolatency, capped VBR; VideoToolbox and AMF
        # their own low-latency CBR).
        ovcopts = _venc.live_ovcopts(_ovc, preset=preset, v_kbps=v_kbps, gop=gop)

        # Audio encoder options. `ac` (channel count) and `ar` (sample
        # rate) are NOT avcodec options — they're routed elsewhere by
        # mpv (audio_channels= and audio_samplerate= MPV() kwargs,
        # set above). Putting them here produces "AVOption 'ac' not
        # found" warnings on every start. Bitrate is the only real
        # encoder knob we set.
        # mpv's AAC is only an intermediate: ffmpeg below re-encodes the
        # audio onto a gapless timeline, so mpv encodes generously and
        # the second pass loses nothing audible.
        oacopts = f"b={max(256, 2 * a_kbps)}000"

        # ---- mpv argv ----
        # Long but every flag is load-bearing. See the docstring at
        # top-of-file for the architectural rationale.
        # Subtitles: default OFF for the browser stream so a source
        # MKV with embedded subs doesn't burn captions onto every
        # viewer's video by default. Operator can flip on globally
        # via livetv_subtitle_burn_in. Per-viewer subtitle toggling
        # would require pass-through as a sidecar WebVTT track —
        # backlogged separately (mpv→ffmpeg pipe loses sub streams,
        # so it's a real pipeline change, not a flag flip).
        burn_in_subs = bool(s.get("livetv_subtitle_burn_in", False))
        mpv_argv = [
            "mpv",
            "--idle=yes",
            "--no-keep-open",
            *([] if burn_in_subs else ["--sid=no", "--sub-visibility=no"]),
            # Pacing stack (defense-in-depth; the real rate clock
            # is ffmpeg's `-re` further down the pipeline, but
            # making mpv well-behaved keeps the pipe drained):
            "--gapless-audio=yes",
            # NOTE: dropped `--no-correct-pts`. Combined with
            # `--video-sync=audio` it caused A/V drift: --no-correct-
            # pts tells mpv to compute timestamps from frame count
            # (treats source PTS as untrustworthy), while
            # --video-sync=audio assumes timestamps ARE trustworthy
            # for syncing. The two assumptions disagree. With
            # gapless-audio + the video-sync below, mpv handles
            # file boundaries natively and PTS-corrected timestamps
            # keep audio and video in lockstep.
            "--video-sync=audio",
            "--audio-wait-open=0.5",
            "--cache=yes",
            "--cache-secs=30",
            "--demuxer-max-bytes=100M",
            "--untimed=no",
            "--audio-samplerate=48000",
            "--audio-channels=stereo",
            # Filter chains — regenerate clean timestamps so the
            # downstream remuxer never sees a discontinuity.
            f"--vf={vf}",
            f"--af={af}",
            # Encode-once-to-stdout. mpv writes mpegts; ffmpeg
            # downstream just remuxes (no re-encode).
            "--o=-",
            "--of=mpegts",
            # mpegts_copyts=no: strip source timestamps, generate
            # fresh monotonic ones at the muxer. Belt-and-suspenders
            # alongside the fps/aresample filters.
            "--ofopts=mpegts_copyts=no",
            f"--ovc={_ovc}",
            f"--ovcopts={ovcopts}",
            "--oac=aac",
            f"--oacopts={oacopts}",
            # IPC server for the schedule extender. Unix socket
            # under the channel work dir; we reach it via plain
            # AF_UNIX from the extender thread.
            f"--input-ipc-server={self.ipc_socket_path}",
            # Less log noise than info; we still capture stderr.
            "--msg-level=all=warn",
        ]

        # ---- ffmpeg argv ----
        seg_pattern = os.path.join(self.output_dir, "seg%05d.ts")
        ffmpeg_argv = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel", "warning",
            # Give ffmpeg enough bytes to lock onto the stream
            # cleanly; if probesize is too small ffmpeg can hang
            # at startup waiting for stream parameters.
            "-probesize", "5M",
            "-analyzeduration", "5M",
            # THE rate clock for the whole pipeline.
            "-re",
            "-i", "pipe:0",
            "-map", "0",
            "-c:v", "copy",
            # Audio is re-encoded onto one continuous timeline. Many
            # source files' picture and sound end at different times —
            # 'Catch That Pepsi Spirit' (22 kHz mono, audio from
            # -0.046 s) runs its picture 0.7 s past its sound — and mpv
            # encodes that tail with no audio, so the next file's sound
            # started after a 683 ms hole; a file whose sound outlasts
            # its picture overlapped the next by ~100 ms instead
            # (captured on Toon TV, 2026-10-01). Holes became hls.js's
            # injected silent frames, the trigger for Chrome's
            # low-pitched audio. aresample fills holes with silence and
            # trims overlaps, following the timestamps mpv gave the
            # video, so lip sync is untouched.
            "-af", "aresample=async=1:min_hard_comp=0.01",
            "-c:a", "aac",
            "-b:a", f"{a_kbps}k",
            "-f", "hls",
            "-hls_time", "2",
            # 40 s window (was 24 s) so browser players can sit ~16 s
            # behind live — a deeper cushion against a late segment.
            # With ~1-3 s buffered, one slow fetch through the tunnel
            # ran Chrome dry (DEMUXER_UNDERFLOW) at a file switch and its
            # audio came back low-pitched and crackly until a pause or
            # reload (2026-09-30).
            "-hls_list_size", "20",
            "-hls_flags",
            "delete_segments+independent_segments+omit_endlist+discont_start",
            "-hls_segment_filename", seg_pattern,
            self.manifest_path,
        ]

        _log.info("ch %d: spawning mpv: %s",
                  self.channel_number, " ".join(mpv_argv[:6]) + " …")
        _log.info("ch %d: spawning ffmpeg: %s",
                  self.channel_number, " ".join(ffmpeg_argv[:8]) + " …")

        try:
            self._mpv_proc = subprocess.Popen(
                mpv_argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        except Exception as e:
            _log.error("ch %d: mpv spawn failed: %s",
                       self.channel_number, e)
            raise

        try:
            self._ffmpeg_proc = subprocess.Popen(
                ffmpeg_argv,
                stdin=self._mpv_proc.stdout,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        except Exception as e:
            _log.error("ch %d: ffmpeg spawn failed: %s",
                       self.channel_number, e)
            try:
                self._mpv_proc.terminate()
            except Exception:
                pass
            raise

        # Close mpv's stdout in the parent so ffmpeg gets the only
        # remaining read end of the pipe. Without this, when ffmpeg
        # exits the SIGPIPE that should propagate to mpv may not
        # fire (parent still holds an open read end).
        try:
            self._mpv_proc.stdout.close()
        except Exception:
            pass

        # Drain stderr in background threads so neither subprocess
        # blocks on a full stderr pipe, and so we get warnings in
        # our own log stream.
        self._mpv_log_thread = threading.Thread(
            target=self._drain_stderr,
            args=(self._mpv_proc.stderr, "mpv"),
            name=f"Krevon-LiveTV-mpvlog-ch{self.channel_number}",
            daemon=True,
        )
        self._mpv_log_thread.start()
        self._ffmpeg_log_thread = threading.Thread(
            target=self._drain_stderr,
            args=(self._ffmpeg_proc.stderr, "ffmpeg"),
            name=f"Krevon-LiveTV-ffmpeglog-ch{self.channel_number}",
            daemon=True,
        )
        self._ffmpeg_log_thread.start()

        # Wait for mpv's IPC socket to appear (it's created when
        # mpv finishes startup, typically within 1-2s).
        sock_deadline = time.time() + 10.0
        while time.time() < sock_deadline:
            if mpv_ipc.ready(self.ipc_socket_path):
                break
            if self._mpv_proc.poll() is not None:
                raise RuntimeError(
                    f"ch {self.channel_number}: mpv exited before IPC socket appeared "
                    f"(rc={self._mpv_proc.returncode})"
                )
            time.sleep(0.1)
        else:
            raise RuntimeError(
                f"ch {self.channel_number}: mpv IPC socket never appeared"
            )

        # When running under a multi-aspect coordinator, the
        # coordinator owns schedule peeking + IPC dispatch (it has to
        # push the SAME files to all variants in lockstep). Skip the
        # local initial load + extender thread in that mode.
        if self.disable_extender:
            _log.info(
                "ch %d %s: disable_extender=True (coordinator-managed)",
                self.channel_number, self.variant_label,
            )
        else:
            items = self._fetch_schedule_items(initial=True)
            if items:
                self._append_via_ipc(items)
            else:
                self._load_off_air_fallback()
                _log.warning(
                    "ch %d: no schedule items at start — playing off-air pad",
                    self.channel_number,
                )
            # Launch schedule extender thread.
            self._extender_thread = threading.Thread(
                target=self._extender_loop,
                name=f"Krevon-LiveTV-Ext-ch{self.channel_number}",
                daemon=True,
            )
            self._extender_thread.start()

        # When disable_extender is set the coordinator hasn't pushed
        # its schedule yet — there's nothing for mpv to play, so
        # waiting here would spin uselessly until timeout. Coordinator
        # handles its own manifest wait after pushing initial files.
        if self.disable_extender:
            return

        # Wait briefly for the manifest. ffmpeg writes it on the
        # first segment flush — usually 3-5s after the first
        # mpegts packets arrive (~hls_time=2s).
        deadline = time.time() + 25.0
        while time.time() < deadline:
            if os.path.exists(self.manifest_path):
                return
            if self._encoder_failed:
                raise RuntimeError(
                    f"ch {self.channel_number}: encoder failed to start "
                    f"({self._encoder_failed})")
            # Bail early if either subprocess died.
            if self._mpv_proc.poll() is not None:
                raise RuntimeError(
                    f"ch {self.channel_number}: mpv exited before manifest "
                    f"(rc={self._mpv_proc.returncode})"
                )
            if self._ffmpeg_proc.poll() is not None:
                raise RuntimeError(
                    f"ch {self.channel_number}: ffmpeg exited before manifest "
                    f"(rc={self._ffmpeg_proc.returncode})"
                )
            time.sleep(0.25)
        # No playlist after 25 s: a dead start, not a slow one. Fail it
        # so the registry tears the pair down and the viewer's retry
        # spawns a fresh one (it used to just warn and leave the
        # channel dead until the viewer left).
        raise RuntimeError(
            f"ch {self.channel_number}: no playlist within 25 s of start")

    # Lines worth ignoring in subprocess stderr. mpv + ffmpeg are
    # both chatty about benign muxer details; filter the known
    # noise so genuine warnings stand out.
    _STDERR_NOISE_PHRASES = (
        "has duration 0. The segment duration may not be precise",
        "Application provided invalid, non monotonically increasing dts",
        # ffmpeg's "Last message repeated N times" — internal collapse,
        # not actionable.
        "Last message repeated",
        # Our `_send_ipc` is one-shot (open/write/close per command);
        # mpv's IPC server logs a Broken pipe every time it tries to
        # send a reply we never read. The loadfile commands DO land
        # — these are reply-side errors, not send-side — so they're
        # cosmetic noise. If you ever change `_send_ipc` to read
        # replies (e.g. for command success checking), drop this
        # filter so genuine pipe errors surface.
        "[ipc_",
    )

    # mpv messages meaning the encoder never came up (or fell over):
    # 2026-10-01 06:55 Med TV's h264_nvenc session collided with a
    # Whisper batch on the GPU ("CreateInputBuffer failed", Xid 109),
    # mpv idled with no video chain, and the channel sat dead for 77 s
    # until the viewer gave up. A respawn a few seconds later works —
    # by then transcription has yielded the GPU.
    _ENCODER_FAILED_PHRASES = (
        "Could not initialize video chain",
        "Could not initialize encoder",
        "CreateInputBuffer failed",
        "Failed to initialize audio driver",
    )
    _encoder_failed: Optional[str] = None

    def _drain_stderr(self, stream, who: str) -> None:
        """Read a subprocess's stderr line-by-line and forward to
        the Python logger. Exits when stream EOFs (subprocess
        exited)."""
        try:
            for raw in iter(stream.readline, b""):
                line = raw.decode("utf-8", errors="replace").rstrip()
                if not line:
                    continue
                if any(noise in line for noise in self._STDERR_NOISE_PHRASES):
                    continue
                if who == "mpv" and any(
                        p in line for p in self._ENCODER_FAILED_PHRASES):
                    # mpv stays running but encodes nothing — mark the
                    # pipeline dead so the registry respawns it on the
                    # viewer's next fetch.
                    self._encoder_failed = line
                _log.info("ch %d [%s]: %s",
                          self.channel_number, who, line)
        except Exception as e:
            _log.debug("ch %d: stderr drain (%s) raised: %s",
                       self.channel_number, who, e)
        finally:
            try:
                stream.close()
            except Exception:
                pass

    def stop(self, reason: str = "explicit") -> None:
        """Tear down both subprocesses + threads. Idempotent."""
        _log.info("ch %d: stop (%s)", self.channel_number, reason)
        self._stop_event.set()

        # Polite IPC quit first — gives mpv a chance to flush.
        if (self._mpv_proc is not None
                and self._mpv_proc.poll() is None
                and mpv_ipc.ready(self.ipc_socket_path)):
            try:
                self._send_ipc({"command": ["quit"]})
            except Exception:
                pass

        # Then SIGTERM both. ffmpeg first so its read end of the
        # pipe closes — gives mpv SIGPIPE on its next write, which
        # it handles gracefully.
        for proc, name in (
            (self._ffmpeg_proc, "ffmpeg"),
            (self._mpv_proc, "mpv"),
        ):
            if proc is None:
                continue
            try:
                if proc.poll() is None:
                    proc.terminate()
            except Exception as e:
                _log.warning("ch %d: %s.terminate raised: %s",
                             self.channel_number, name, e)

        # Wait, then escalate to SIGKILL if needed.
        for proc, name in (
            (self._ffmpeg_proc, "ffmpeg"),
            (self._mpv_proc, "mpv"),
        ):
            if proc is None:
                continue
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                _log.warning("ch %d: %s did not exit on SIGTERM, killing",
                             self.channel_number, name)
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception:
                    pass

        self._mpv_proc = None
        self._ffmpeg_proc = None

        # Join helper threads.
        for t in (self._mpv_log_thread, self._ffmpeg_log_thread,
                  self._extender_thread):
            if t is not None and t.is_alive():
                t.join(timeout=2.0)
        self._mpv_log_thread = None
        self._ffmpeg_log_thread = None
        self._extender_thread = None

        # Clean up segments + manifest + socket. Fresh broadcaster
        # always writes from scratch.
        mpv_ipc.clear(self.ipc_socket_path)
        if os.path.isdir(self.output_dir):
            for f in os.listdir(self.output_dir):
                full = os.path.join(self.output_dir, f)
                if (f.endswith(".ts") or f.endswith(".m3u8")
                        or f == "mpv.sock"):
                    try:
                        os.unlink(full)
                    except OSError:
                        pass

    def is_alive(self) -> bool:
        """Both subprocesses have to be alive for the channel to be
        live. If either died, the pipeline is broken; the registry
        will replace us on the next viewer fetch."""
        if self._mpv_proc is None or self._ffmpeg_proc is None:
            return False
        if self._encoder_failed:
            return False
        return (self._mpv_proc.poll() is None
                and self._ffmpeg_proc.poll() is None)

    # ---- viewer tracking ----

    def mark_viewer_alive(self) -> None:
        with self._lock:
            self._last_viewer_seen_at = time.time()
            self._release_requested_at = None

    def seconds_since_last_viewer(self) -> float:
        with self._lock:
            return time.time() - self._last_viewer_seen_at

    def request_release(self) -> None:
        with self._lock:
            self._release_requested_at = time.time()

    def is_release_due(self) -> bool:
        with self._lock:
            req = self._release_requested_at
        if req is None:
            return False
        return (time.time() - req) >= _RELEASE_GRACE_SECONDS

    def is_release_pending(self) -> bool:
        """Has a release been requested at all (regardless of whether
        the grace window has elapsed)? Used by the registry to evict
        flipped-away broadcasters eagerly when a new tune is at the
        concurrency cap."""
        with self._lock:
            return self._release_requested_at is not None

    # ---- playlist feeding via libmpv API ----

    def _fetch_schedule_items(self, initial: bool = False):
        now = datetime.datetime.now()
        if initial or self._last_loaded_block_end is None:
            starting_at = now
            skip_before = None
        else:
            starting_at = self._last_loaded_block_end
            skip_before = self._last_loaded_block_end
        items = _peek_schedule_window(
            self.station_name, starting_at, skip_before_end=skip_before,
            squeeze=bool(self.station.get("squeeze_credits")),
        )
        _log.info(
            "ch %d: schedule peek returned %d items (initial=%s, starting_at=%s)",
            self.channel_number, len(items), initial, starting_at,
        )
        return items

    # ---- IPC ----

    def _send_ipc(self, payload: dict) -> Optional[dict]:
        """Send a JSON command to mpv via its IPC socket (krevon/mpv_ipc.py:
        a Unix socket, or a named pipe on Windows). Read
        the reply and return the parsed dict (or ``None`` on read
        failure / timeout). We log non-success replies — silently
        dropping them is how the v4-deploy-day "tune-in starts at
        wrong place" bug got obscured: the per-loadfile `start=`
        option was being rejected by mpv but the IPC error reply
        was being thrown away."""
        with self._ipc_lock:
            return mpv_ipc.request(self.ipc_socket_path, payload)

    def _append_via_ipc(self, items) -> None:
        """Push files to mpv's playlist via IPC loadfile commands.
        ``items`` is the schedule-peek tuple list."""
        for item in items:
            path, start_at, end_at, block_end = item
            abs_path = os.path.abspath(path) if not os.path.isabs(path) else path
            opts: dict = {}
            if start_at and start_at > 0:
                opts["start"] = f"{start_at:.3f}"
            if end_at is not None and end_at > 0:
                opts["end"] = f"{end_at:.3f}"
            vf = self._squeeze_vf(getattr(item, "squeeze", None))
            if vf:
                opts["vf"] = vf
                # burned-in captions would land on the promo
                opts["sid"] = "no"
            # mpv 0.34+ loadfile signature:
            #     loadfile <url> [<flags> [<index> [<options>]]]
            # The `<options>` dict is the 4TH positional — ALWAYS.
            # You can't skip the index arg to pass options at slot
            # 3; mpv parses positionally and rejects the dict-where-
            # an-int-is-expected with "invalid parameter".
            #
            # For append-play the index arg is documented as ignored,
            # but it still has to BE THERE to keep options at the
            # right slot. -1 is the canonical "no specific index"
            # value (some examples in mpv docs use 0; either works
            # since the value is ignored for append-play).
            cmd = ["loadfile", abs_path, "append-play", -1]
            if opts:
                cmd.append(opts)
            _log.info(
                "ch %d: loadfile %s start=%s end=%s",
                self.channel_number, os.path.basename(abs_path),
                f"{start_at:.1f}" if start_at else "0",
                f"{end_at:.1f}" if end_at else "EOF",
            )
            try:
                reply = self._send_ipc({"command": cmd})
            except Exception as e:
                _log.warning("ch %d: IPC loadfile %s failed: %s",
                             self.channel_number, abs_path, e)
                continue
            if reply is not None and reply.get("error") not in (None, "success"):
                _log.warning("ch %d: loadfile %s rejected by mpv: %s",
                             self.channel_number, os.path.basename(abs_path),
                             reply.get("error"))
            else:
                now_m = time.monotonic()
                self._queued_until = max(self._queued_until or now_m, now_m) \
                    + _item_seconds(abs_path, start_at, end_at)
            if block_end is not None:
                if (self._last_loaded_block_end is None
                        or block_end > self._last_loaded_block_end):
                    self._last_loaded_block_end = block_end

    def _squeeze_vf(self, sq: Optional[dict]) -> Optional[str]:
        """The per-file video filter for an end-credits item on a
        squeeze station: the picture in the credits box, the Coming Up
        Next promo around it. Only on a 16:9 frame (the layout is drawn
        for one); None → the credits play full-frame as before."""
        frame = getattr(self, "_frame", None)
        if not sq or not frame:
            return None
        w, h, fps = frame
        if abs(w / h - 16 / 9) > 0.02:
            return None
        from krevon import livetv_squeeze
        png = livetv_squeeze.panel_for(self.station, sq["boundary"],
                                       sq.get("next_path"), w, h)
        return livetv_squeeze.vf_for(png, w, h, fps) if png else None

    def _load_off_air_fallback(self) -> None:
        # The channel's own Off-air loop when the master has rendered
        # one, as on the TVs (release review 2026-11-28).
        standby = os.path.abspath(
            _screens.resolve(self.station, "offair")
            or os.path.join("runtime", "off_air_pattern.mp4"),
        )
        if os.path.isfile(standby):
            try:
                self._send_ipc({
                    "command": ["loadfile", standby, "append-play"],
                })
                now_m = time.monotonic()
                self._queued_until = max(self._queued_until or now_m, now_m) \
                    + _item_seconds(standby, None, None)
            except Exception as e:
                _log.warning("ch %d: off-air loadfile failed: %s",
                             self.channel_number, e)

    def _extender_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                if _queue_running_low(self._queued_until):
                    items = self._fetch_schedule_items(initial=False)
                    if items:
                        self._append_via_ipc(items)
                    else:
                        # A gap of 30+ min or the schedule's end: the
                        # same empty window was asked about for ever.
                        # Walk on (never past now + one window), and
                        # pad with the off-air pattern meanwhile.
                        self._last_loaded_block_end = _walk_past_gap(
                            self._last_loaded_block_end)
                        self._load_off_air_fallback()
            except Exception as e:
                _log.warning(
                    "ch %d: playlist extender raised: %s",
                    self.channel_number, e,
                )
            if self._stop_event.wait(_SCHEDULE_EXTEND_INTERVAL_SECONDS):
                return


# ---------------------------------------------------------------------
# Registry / lifecycle
# ---------------------------------------------------------------------


class BroadcasterRegistry:
    _instance: Optional["BroadcasterRegistry"] = None
    _instance_lock = threading.Lock()

    @classmethod
    def shared(cls) -> "BroadcasterRegistry":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = BroadcasterRegistry()
                cls._instance._start_reaper()
            return cls._instance

    def __init__(self) -> None:
        # Values are either ChannelBroadcaster (single-aspect channel)
        # or MultiAspectChannel (parallel 16:9 + 4:3 variants). Both
        # implement the same outward API: start, stop, is_alive,
        # mark_viewer_alive, is_release_pending, request_release.
        self._broadcasters: dict[int, Any] = {}
        self._lock = threading.Lock()
        self._reaper_started = False

    def get_or_start(self, channel_number: int) -> Optional[Any]:
        from krevon.station_manager import StationManager
        conf = StationManager().server_conf or {}
        if not bool(conf.get("livetv_enabled", True)):
            _log.info("livetv disabled by config; refusing channel %d",
                      channel_number)
            return None
        station = StationManager().station_by_channel(channel_number)
        if station is None:
            return None
        with self._lock:
            existing = self._broadcasters.get(channel_number)
            if existing is not None and existing.is_alive():
                existing.mark_viewer_alive()
                return existing
            if existing is not None:
                try:
                    existing.stop("dead-restart")
                except Exception:
                    pass
                self._broadcasters.pop(channel_number, None)
            cap = int(conf.get("livetv_max_concurrent_channels", 2))
            live = sum(1 for b in self._broadcasters.values() if b.is_alive())
            if live >= cap:
                # Cap-hit eviction: a user channel-flipping fast leaves
                # the previous broadcaster in the release-grace window
                # (request_release fired, real teardown waits ~5s for
                # the double-click-back case). If we're at the cap and
                # any of those pending broadcasters exist, evict them
                # NOW so the new tune doesn't 503. Without this, fast
                # flipping past the cap is a guaranteed "channel won't
                # tune" until the reaper catches up. The double-click
                # case still works — the user just gets a fresh
                # broadcaster instead of recovering the old one (an
                # extra ~3s spin-up, vs a hard refusal).
                evicted = []
                for ch, b in list(self._broadcasters.items()):
                    if ch == channel_number:
                        continue
                    if b.is_alive() and b.is_release_pending():
                        try:
                            b.stop("evicted at cap (release-pending)")
                        except Exception:
                            pass
                        self._broadcasters.pop(ch, None)
                        evicted.append(ch)
                if evicted:
                    _log.info("evicted release-pending channels %s to free a slot for ch %d",
                              evicted, channel_number)
                    live = sum(1 for b in self._broadcasters.values() if b.is_alive())
                if live >= cap:
                    _log.info("concurrency cap %d reached; refusing channel %d",
                              cap, channel_number)
                    return None
            settings = {k: v for k, v in conf.items() if k.startswith("livetv_")}
            # Loudness leveling on/off is a house-wide feature flag
            # (features.loudness, default on), not a livetv_ key — pass
            # the features dict through so the af-chain builder can read it.
            settings["features"] = conf.get("features") or {}
            # Multi-aspect channels (parallel 16:9 + 4:3 encoders +
            # stitcher writing a master playlist) resolve from a
            # tri-state override:
            #   station_conf.livetv_multi_aspect = True   -> force on
            #   station_conf.livetv_multi_aspect = False  -> force off
            #   station_conf.livetv_multi_aspect missing  -> follow
            #       the global default in main_config.json
            #       (`livetv_multi_aspect_default`, defaults False).
            # Lets operators flip the whole fleet to multi-aspect from
            # the live TV settings page while still pinning specific
            # stations to single-encoder when their content is
            # uniformly one aspect (e.g. a show that is always 4:3, no benefit).
            station_pref = station.get("livetv_multi_aspect")
            if station_pref is None:
                use_multi = bool(conf.get("livetv_multi_aspect_default", False))
            else:
                use_multi = bool(station_pref)
            if use_multi:
                from krevon.livetv_multi_aspect import MultiAspectChannel
                broadcaster: Any = MultiAspectChannel(station, settings)
            else:
                broadcaster = ChannelBroadcaster(station, settings)
            try:
                broadcaster.start()
            except Exception as e:
                _log.warning("ch %d: start raised: %s", channel_number, e)
                # start() can fail AFTER spawning the mpv+ffmpeg pair
                # (IPC-socket timeout, pre-manifest death) — without a
                # teardown the orphaned pair has no registry reference,
                # the reaper never sees it, and repeated tune attempts
                # stack more pairs. stop() is idempotent and tolerates
                # half-started state.
                try:
                    broadcaster.stop("start-failed")
                except Exception as e2:
                    _log.warning("ch %d: teardown after failed start "
                                 "raised: %s", channel_number, e2)
                return None
            broadcaster.mark_viewer_alive()
            self._broadcasters[channel_number] = broadcaster
            return broadcaster

    def mark_viewer_alive(self, channel_number: int) -> None:
        with self._lock:
            b = self._broadcasters.get(channel_number)
        if b is not None:
            b.mark_viewer_alive()

    def request_release(self, channel_number: int) -> bool:
        with self._lock:
            b = self._broadcasters.get(channel_number)
        if b is not None:
            b.request_release()
            return True
        return False

    def status(self) -> list:
        with self._lock:
            entries = list(self._broadcasters.items())
        out = []
        for ch, b in entries:
            row = {
                "channel": ch,
                "alive": b.is_alive(),
                "seconds_since_viewer": round(b.seconds_since_last_viewer(), 1),
            }
            # Review 2026-05-08 (P2-03): if a multi-aspect
            # channel has a dead variant but at least one alive, surface
            # that state explicitly so the admin page can show "degraded"
            # rather than just "alive". Single-aspect ChannelBroadcaster
            # doesn't have is_degraded; getattr-with-default keeps the
            # call shape uniform.
            degraded = getattr(b, "is_degraded", None)
            if callable(degraded):
                try:
                    row["degraded"] = bool(degraded())
                except Exception:
                    row["degraded"] = False
            out.append(row)
        return out

    def stop_all(self) -> None:
        with self._lock:
            entries = list(self._broadcasters.items())
            self._broadcasters.clear()
        for ch, b in entries:
            try:
                b.stop("shutdown")
            except Exception:
                pass

    def _start_reaper(self) -> None:
        if self._reaper_started:
            return
        self._reaper_started = True
        t = threading.Thread(
            target=self._reaper_loop,
            name="Krevon-LiveTV-IdleReaper",
            daemon=True,
        )
        t.start()

    def _reaper_loop(self) -> None:
        while True:
            time.sleep(_IDLE_REAPER_INTERVAL_SECONDS)
            try:
                self._sweep_idle()
            except Exception as e:
                _log.warning("idle reaper sweep raised: %s", e)

    def _sweep_idle(self) -> None:
        from krevon.station_manager import StationManager
        try:
            conf = StationManager().server_conf or {}
        except Exception:
            return
        timeout = float(conf.get("livetv_idle_timeout_seconds", 60))
        with self._lock:
            entries = list(self._broadcasters.items())
        for ch, b in entries:
            should_reap = False
            reason = ""
            if not b.is_alive():
                should_reap = True
                reason = "mpv core shut down"
            elif b.is_release_due():
                should_reap = True
                reason = "client released (grace expired)"
            elif b.seconds_since_last_viewer() > timeout:
                should_reap = True
                reason = (f"idle {b.seconds_since_last_viewer():.0f}s "
                          f"(timeout {timeout:.0f}s)")
            if should_reap:
                _log.info("ch %d: reaping (%s)", ch, reason)
                try:
                    b.stop(reason)
                except Exception:
                    pass
                with self._lock:
                    # Pop ONLY if the mapping still holds the broadcaster
                    # we just stopped. stop() takes seconds; a viewer
                    # re-tuning during that window makes get_or_start
                    # install a FRESH broadcaster for the same channel —
                    # an unconditional pop would orphan it (mpv+ffmpeg
                    # keep running unmanaged, and the next tune spawns a
                    # second pair writing the same segment dir).
                    if self._broadcasters.get(ch) is b:
                        self._broadcasters.pop(ch, None)
