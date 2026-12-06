"""Multi-aspect Live TV coordinator.

Stations marked ``"livetv_multi_aspect": true`` in their station_conf
get a ``MultiAspectChannel`` instead of a bare ``ChannelBroadcaster``.
The coordinator runs TWO ``ChannelBroadcaster`` subprocess pairs in
parallel — one encoding at 16:9, one at 4:3 — both fed the same
schedule via mpv IPC. A stitcher thread composes a master HLS
playlist that references whichever variant matches each scheduled
block's source aspect, with ``#EXT-X-DISCONTINUITY`` markers between
aspect transitions. Browsers see single-axis bars at most: 16:9
content gets a 16:9 video that the browser fits to the display, 4:3
content gets a 4:3 video that the browser pillarboxes naturally.

Costs:
  * 2× CPU per channel (two parallel encoders). On a Xeon D-1527
    that's ~22-44% per active multi-aspect channel.
  * 2× disk for segment storage during the channel's lifetime
    (purged on stop). At 6s segments and 3000kbps video, ~2GB/hour
    per variant.

Drift between variants: the two mpv subprocesses spawn at slightly
different times so their first segments cover slightly different
wall-clock windows. We accept ~300ms of drift — at variant
transitions, the viewer might see a brief overlap or skip. Modern
HLS players handle this transparently; it's the same mechanism used
for ad insertion in commercial streams.

Architecture:
  ┌──────────────────────────────────────────────────┐
  │  MultiAspectChannel (one per multi-aspect station)
  │  ┌────────────────────┐  ┌────────────────────┐
  │  │ ChannelBroadcaster │  │ ChannelBroadcaster │
  │  │  variant=16x9      │  │  variant=4x3       │
  │  │  disable_extender  │  │  disable_extender  │
  │  └────┬───────────────┘  └────────────┬───────┘
  │       │       (loadfile via IPC)      │
  │       └─────────────┬────────────────┘
  │                     │
  │  ┌──────────────────▼──────────────────┐
  │  │ Coordinator extender thread         │
  │  │  - peeks schedule                   │
  │  │  - ffprobes each block's aspect     │
  │  │  - pushes loadfile to BOTH variants │
  │  │  - records (offset, duration, asp)  │
  │  └──────────────────┬──────────────────┘
  │                     │
  │  ┌──────────────────▼──────────────────┐
  │  │ Stitcher thread (every ~2s)         │
  │  │  - reads each variant's playlist    │
  │  │  - composes master/stream.m3u8 with │
  │  │    #EXT-X-DISCONTINUITY at switches │
  │  └─────────────────────────────────────┘
  └──────────────────────────────────────────────────┘
"""

from __future__ import annotations

import datetime
import logging
import os
import shutil
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from krevon.livetv_broadcaster import (
    ChannelBroadcaster,
    _BROADCAST_ROOT,
    _peek_schedule_window,
    _RELEASE_GRACE_SECONDS,
    _SCHEDULE_EXTEND_INTERVAL_SECONDS,
    _needs_more_schedule,
    _queue_running_low,
    _walk_past_gap,
)


_log = logging.getLogger("Krevon.livetv_multi_aspect")


# How often the stitcher rewrites the master playlist. Should be at
# most the segment duration so the player sees fresh segment
# references quickly. ffmpeg writes segments at hls_time=2s, so 2s
# is the natural cadence here.
_STITCHER_INTERVAL_SECONDS = 2.0


def _probe_aspect(realpath: str, default: float = 16.0/9.0) -> float:
    """Return the display aspect ratio of the given media file, or
    ``default`` on any failure. Cheap (~5-50ms) ffprobe call."""
    try:
        # `--` end-of-options before the path (review P2-04 followup,
        # code review P1 #28).
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height,display_aspect_ratio",
             "-of", "default=noprint_wrappers=1", "--", realpath],
            capture_output=True, text=True, timeout=8,
        )
        kv = {}
        for line in out.stdout.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                kv[k.strip()] = v.strip()
        dar = kv.get("display_aspect_ratio")
        if dar and ":" in dar:
            num, den = dar.split(":", 1)
            try:
                ratio = float(num) / float(den)
                if 0.4 < ratio < 4.0:
                    return ratio
            except (ValueError, ZeroDivisionError):
                pass
        try:
            w = int(kv.get("width") or 0)
            h = int(kv.get("height") or 0)
            if w > 0 and h > 0:
                return w / h
        except ValueError:
            pass
    except Exception as e:
        _log.warning("ffprobe failed for %s: %s", realpath, e)
    return default


def _classify_aspect(ratio: float) -> str:
    """Map a numeric aspect ratio to one of our two variant labels.

    The threshold is ~1.55 (midway between 4:3=1.333 and 16:9=1.778).
    Anything narrower lands in the 4:3 bucket; anything wider in the
    16:9 bucket. Ultrawide cinematic content (1.85, 2.35) ends up in
    16:9, where the encoder will letterbox it within the frame —
    correct, since 4:3 would letterbox it more.
    """
    return "4x3" if ratio < 1.55 else "16x9"


class MultiAspectChannel:
    """Coordinator for a station running parallel 16:9 + 4:3 encoders.

    Mimics ChannelBroadcaster's outward API (start, stop, is_alive,
    mark_viewer_alive, is_release_pending, request_release) so
    BroadcasterRegistry can hold either type behind the same calls.
    """

    def __init__(self, station: dict, settings: dict):
        self.station = station
        self.station_name = station.get("network_name") or "?"
        self.channel_number = int(station.get("channel_number") or 0)
        self.settings = settings
        self.ch_root = os.path.join(_BROADCAST_ROOT, f"ch_{self.channel_number}")
        self.master_dir = os.path.join(self.ch_root, "master")
        self.master_manifest = os.path.join(self.master_dir, "stream.m3u8")
        # The two variant broadcasters.
        self._variants: Dict[str, ChannelBroadcaster] = {}
        # Block aspect track: list of (encoder_offset_s, duration_s, aspect_label).
        # Appended in order as we push files. Read by the stitcher.
        self._blocks: List[Tuple[float, float, str]] = []
        self._blocks_lock = threading.Lock()
        # Encoder timeline cursor — sum of durations of all blocks
        # we've pushed so far. Anchored at coordinator start.
        self._next_offset = 0.0
        # Schedule extender state.
        self._last_loaded_block_end: Optional[datetime.datetime] = None
        # Monotonic time the stream started: _next_offset seconds of
        # content after it is what's queued (see _queue_running_low).
        self._t0_mono: Optional[float] = None
        # Threads + lifecycle.
        self._extender_thread: Optional[threading.Thread] = None
        self._stitcher_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._last_viewer_seen_at = time.time()
        self._release_requested_at: Optional[float] = None
        self._lock = threading.Lock()
        # ffprobe cache so we don't re-probe the same file a thousand
        # times when the schedule extender peeks it repeatedly.
        self._aspect_cache: Dict[str, float] = {}

    # ------------------------------------------------------------------
    # Outward API (ChannelBroadcaster-compatible)
    # ------------------------------------------------------------------

    def start(self) -> None:
        os.makedirs(self.master_dir, exist_ok=True)
        try:
            os.chmod(self.master_dir, 0o755)
        except OSError:
            pass
        # Wipe any stale master.
        for f in os.listdir(self.master_dir):
            if f.endswith(".m3u8"):
                try: os.unlink(os.path.join(self.master_dir, f))
                except OSError: pass

        # Spin up both variants. Both run with disable_extender=True
        # so this coordinator owns the schedule dispatch.
        for label, force in (("16x9", "16_9"), ("4x3", "4_3")):
            br = ChannelBroadcaster(
                self.station, self.settings,
                variant_label=label,
                force_aspect=force,
                disable_extender=True,
            )
            br.start()
            self._variants[label] = br
            _log.info(
                "ch %d: spawned variant %s (force_aspect=%s)",
                self.channel_number, label, force,
            )

        # Initial schedule load — peek + ffprobe + push to both variants.
        # Must run BEFORE waiting for manifests because each broadcaster
        # was spawned with disable_extender=True (no initial play
        # input), so until the coordinator pushes loadfiles, mpv idles
        # and ffmpeg never produces a segment.
        self._load_more_schedule(initial=True)

        # Wait for each variant's first manifest now that they have
        # input to play. ffmpeg writes the manifest on the first
        # segment flush — typically a few seconds after mpv's mpegts
        # packets arrive.
        deadline = time.time() + 30.0
        while time.time() < deadline:
            if all(os.path.isfile(br.manifest_path)
                   for br in self._variants.values()):
                _log.info(
                    "ch %d: all variant manifests ready",
                    self.channel_number,
                )
                break
            for label, br in list(self._variants.items()):
                if not br.is_alive():
                    raise RuntimeError(
                        f"ch {self.channel_number} variant {label}: "
                        f"died before producing manifest"
                    )
            time.sleep(0.25)

        # Launch coordinator extender + stitcher.
        self._extender_thread = threading.Thread(
            target=self._extender_loop,
            name=f"Krevon-LiveTV-CoordExt-ch{self.channel_number}",
            daemon=True,
        )
        self._extender_thread.start()
        self._stitcher_thread = threading.Thread(
            target=self._stitcher_loop,
            name=f"Krevon-LiveTV-Stitcher-ch{self.channel_number}",
            daemon=True,
        )
        self._stitcher_thread.start()

    def stop(self, reason: str = "explicit") -> None:
        _log.info("ch %d: multi-aspect stopping (%s)", self.channel_number, reason)
        self._stop_event.set()
        for label, br in list(self._variants.items()):
            try:
                br.stop(reason=reason)
            except Exception as e:
                _log.warning("ch %d: variant %s stop failed: %s",
                             self.channel_number, label, e)
        self._variants.clear()
        # Nuke channel work dir entirely.
        try:
            shutil.rmtree(self.ch_root, ignore_errors=True)
        except Exception:
            pass

    def is_alive(self) -> bool:
        # Review 2026-05-08 (P2-03): a multi-aspect channel
        # is alive only if ALL its variant encoders are still running.
        # Previous `any` returned True if even one variant was alive,
        # which let the stitcher keep emitting a master playlist that
        # referenced segments from a dead variant — viewers got
        # boundary glitches with no signal to operators that a variant
        # had died. Strict-AND lets the broadcaster registry's idle
        # reaper tear the whole channel down on partial failure; the
        # next viewer fetch respawns fresh (~5s black-screen blip,
        # auto-recovers).
        if not self._variants:
            return False
        return all(br.is_alive() for br in self._variants.values())

    def is_degraded(self) -> bool:
        """True if at least one variant is alive but at least one
        died. Distinct from is_alive (which is now strict-AND); used
        by /livetv/status to surface partial-failure state to the
        admin page so the operator sees the channel went down by
        encoder-death rather than guessing."""
        if not self._variants:
            return False
        states = [br.is_alive() for br in self._variants.values()]
        return any(states) and not all(states)

    def mark_viewer_alive(self) -> None:
        self._last_viewer_seen_at = time.time()
        for br in self._variants.values():
            try:
                br.mark_viewer_alive()
            except Exception:
                pass

    def is_release_pending(self) -> bool:
        return self._release_requested_at is not None

    def is_release_due(self) -> bool:
        req = self._release_requested_at
        if req is None:
            return False
        return (time.time() - req) >= _RELEASE_GRACE_SECONDS

    def request_release(self) -> None:
        self._release_requested_at = time.time()

    def last_viewer_seen_at(self) -> float:
        return self._last_viewer_seen_at

    def seconds_since_last_viewer(self) -> float:
        # BroadcasterRegistry.status() and _sweep_idle() both call this
        # on every broadcaster regardless of variant. Without it, the
        # /livetv/status endpoint 500s as soon as one multi-aspect
        # channel is in the registry, which means the live TV settings
        # page can't show active broadcasters and the idle reaper can't
        # see the multi-aspect channel for timeout enforcement.
        return time.time() - self._last_viewer_seen_at

    # ------------------------------------------------------------------
    # Schedule dispatch (coordinator-side extender)
    # ------------------------------------------------------------------

    def _load_more_schedule(self, *, initial: bool) -> None:
        """Peek upcoming schedule items, ffprobe each for aspect,
        push loadfile to all variants, and record block aspects in
        self._blocks for the stitcher."""
        if initial:
            # _peek_schedule_window requires a real datetime — ChannelBroadcaster
            # uses datetime.now() for the initial peek, mirror that.
            starting_at = datetime.datetime.now()
            skip_before = None
            self._t0_mono = time.monotonic()
        else:
            starting_at = self._last_loaded_block_end
            skip_before = self._last_loaded_block_end
            queued_until = (None if self._t0_mono is None
                            else self._t0_mono + self._next_offset)
            if not _queue_running_low(queued_until):
                return
        if starting_at is None:
            # The first load came back empty: anchor so later peeks run.
            self._last_loaded_block_end = _walk_past_gap(None)
            return
        items = _peek_schedule_window(
            self.station_name, starting_at, skip_before_end=skip_before,
            squeeze=bool((self.station or {}).get("squeeze_credits")),
        )
        if not items:
            # Gap or end of schedule: walk on instead of asking about
            # the same empty window for ever (wide review 2026-10-01).
            self._last_loaded_block_end = _walk_past_gap(
                None if initial else self._last_loaded_block_end)
            return
        for item in items:
            path, start_at, end_at, block_end = item
            abs_path = os.path.abspath(path) if not os.path.isabs(path) else path
            # Determine aspect for this block.
            ratio = self._aspect_cache.get(abs_path)
            if ratio is None:
                ratio = _probe_aspect(abs_path)
                self._aspect_cache[abs_path] = ratio
            aspect_label = _classify_aspect(ratio)
            # Compute encoded duration (end_at - start_at if both set,
            # else fall back to the full source's duration via
            # ffprobe).
            duration = self._compute_duration(abs_path, start_at, end_at)
            with self._blocks_lock:
                self._blocks.append((self._next_offset, duration, aspect_label))
                self._next_offset += duration
            # Push the loadfile to all variants. Each variant runs
            # `_append_via_ipc` with a single-element list — same
            # codepath as the legacy single-broadcaster extender.
            for label, br in self._variants.items():
                try:
                    br._append_via_ipc([item])
                except Exception as e:
                    _log.warning(
                        "ch %d variant %s: loadfile failed for %s: %s",
                        self.channel_number, label, path, e,
                    )
            self._last_loaded_block_end = block_end
        _log.info(
            "ch %d: pushed %d block(s) (next_offset=%.1fs, blocks tracked=%d)",
            self.channel_number, len(items), self._next_offset, len(self._blocks),
        )

    def _compute_duration(self, abs_path: str,
                          start_at: Optional[float],
                          end_at: Optional[float]) -> float:
        """How long this block will play in encoded seconds."""
        if start_at is not None and end_at is not None and end_at > start_at:
            return float(end_at - start_at)
        # Fall back to ffprobe of the source's duration; subtract
        # start_at if set.
        try:
            out = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", "--", abs_path],
                capture_output=True, text=True, timeout=5,
            )
            full = float(out.stdout.strip() or 0)
        except Exception:
            full = 0.0
        if full <= 0:
            return 0.0
        if start_at:
            return max(0.0, full - float(start_at))
        return full

    def _extender_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._load_more_schedule(initial=False)
            except Exception as e:
                _log.warning("ch %d: coord extender raised: %s",
                             self.channel_number, e)
            if self._stop_event.wait(_SCHEDULE_EXTEND_INTERVAL_SECONDS):
                return

    # ------------------------------------------------------------------
    # Stitcher — composes master/stream.m3u8 from variant playlists
    # ------------------------------------------------------------------

    def _stitcher_loop(self) -> None:
        # Wait for both variants to produce their first manifest.
        deadline = time.time() + 30.0
        while time.time() < deadline:
            if all(os.path.isfile(br.manifest_path)
                   for br in self._variants.values()):
                break
            if self._stop_event.wait(0.5):
                return
        # Steady-state composition loop.
        while not self._stop_event.is_set():
            try:
                self._compose_master()
            except Exception as e:
                _log.warning("ch %d: stitcher raised: %s",
                             self.channel_number, e)
            if self._stop_event.wait(_STITCHER_INTERVAL_SECONDS):
                return

    def _compose_master(self) -> None:
        """Read each variant's playlist and write a master playlist
        that references segments from the variant matching each
        scheduled block's aspect, with #EXT-X-DISCONTINUITY between
        variant switches.

        The variants use sliding-window HLS (live TV's default —
        ``-hls_list_size 20`` with ``delete_segments``), so old
        segments are pruned. We use the variants' MEDIA-SEQUENCE to
        figure out which segment numbers are still on disk and
        compose the master to match the same window. The master also
        uses sliding-window semantics — never references a segment
        that's about to be deleted.
        """
        # Read each variant's playlist (media_sequence + segments).
        variant_data: Dict[str, Tuple[int, List[Tuple[str, float]]]] = {}
        for label, br in self._variants.items():
            parsed = self._read_playlist_segments(br.manifest_path)
            if parsed is None:
                return  # variant manifest unreadable, skip this pass
            variant_data[label] = parsed
        if any(not segs for _, segs in variant_data.values()):
            return  # some variant has no segments yet

        # Find a sequence range that exists on BOTH variants. Each
        # variant covers [media_seq, media_seq + len(segs) - 1]; we
        # take the intersection.
        ranges = []
        for label, (mseq, segs) in variant_data.items():
            ranges.append((mseq, mseq + len(segs) - 1))
        common_lo = max(r[0] for r in ranges)
        common_hi = min(r[1] for r in ranges)
        if common_lo > common_hi:
            # No overlap — variants are out of sync (one is way ahead).
            # Wait for the slower one to catch up.
            return

        # Snapshot the block aspect track for variant selection.
        with self._blocks_lock:
            blocks_snapshot = list(self._blocks)
        primary_label = "16x9"  # fallback when blocks list is empty

        # Each variant's segment number i corresponds to logical
        # encoded time roughly (i * segment_duration). The encoder
        # produces 2-second segments, so segment N covers logical
        # time N*2 to (N+1)*2.
        # (More accurate would be to sum #EXTINF durations from seg 0,
        # but those are long gone in the sliding window. 2s is the
        # ffmpeg target and segments rarely deviate.)
        SEG_DUR = 2.0

        master_lines: List[str] = []
        master_lines.append("#EXTM3U")
        master_lines.append("#EXT-X-VERSION:6")
        master_lines.append("#EXT-X-TARGETDURATION:6")
        master_lines.append(f"#EXT-X-MEDIA-SEQUENCE:{common_lo}")
        master_lines.append("#EXT-X-INDEPENDENT-SEGMENTS")
        # Live TV's manifests use ``omit_endlist`` style — no PLAYLIST-TYPE,
        # no ENDLIST. Keep the same shape so hls.js treats the master
        # as a live stream (not VOD) and follows manifest refreshes.

        last_label: Optional[str] = None
        for seq in range(common_lo, common_hi + 1):
            mid_t = (seq + 0.5) * SEG_DUR
            label = self._aspect_at(blocks_snapshot, mid_t) or primary_label
            if label not in variant_data:
                label = primary_label
            mseq, segs = variant_data[label]
            idx = seq - mseq
            if not (0 <= idx < len(segs)):
                # Shouldn't happen given the intersection math but be defensive.
                continue
            seg_name, seg_dur = segs[idx]
            # Write a discontinuity marker the first time we cross a
            # variant boundary. NOT at master start — first variant
            # selection isn't a "switch."
            if last_label is not None and label != last_label:
                master_lines.append("#EXT-X-DISCONTINUITY")
            master_lines.append(f"#EXTINF:{seg_dur:.6f},")
            master_lines.append(f"{label}/{seg_name}")
            last_label = label

        # Atomic write.
        tmp = self.master_manifest + ".tmp"
        try:
            with open(tmp, "w", newline="\n") as f:
                f.write("\n".join(master_lines) + "\n")
            os.replace(tmp, self.master_manifest)
        except OSError as e:
            _log.warning("ch %d: master write failed: %s",
                         self.channel_number, e)
            try: os.unlink(tmp)
            except OSError: pass

    def _read_playlist_segments(self, manifest_path: str
                                ) -> Optional[Tuple[int, List[Tuple[str, float]]]]:
        """Parse an HLS manifest into ``(media_sequence, segments)``
        where segments is a list of ``(segment_filename, duration)``.

        media_sequence is the sequence number of the FIRST segment in
        the playlist — important because the live TV broadcaster uses
        a sliding window (``-hls_list_size 20``) and old segments get
        deleted, so the playlist's first segment is rarely seg00000.
        """
        try:
            with open(manifest_path) as f:
                lines = f.read().splitlines()
        except OSError:
            return None
        media_seq = 0
        segs: List[Tuple[str, float]] = []
        pending_dur: Optional[float] = None
        for line in lines:
            line = line.strip()
            if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
                try:
                    media_seq = int(line.split(":", 1)[1])
                except (ValueError, IndexError):
                    media_seq = 0
            elif line.startswith("#EXTINF:"):
                try:
                    payload = line[len("#EXTINF:"):]
                    dur_str = payload.split(",", 1)[0]
                    pending_dur = float(dur_str)
                except (ValueError, IndexError):
                    pending_dur = None
            elif line and not line.startswith("#"):
                if pending_dur is not None:
                    segs.append((line, pending_dur))
                    pending_dur = None
        return media_seq, segs

    @staticmethod
    def _aspect_at(blocks: List[Tuple[float, float, str]],
                   encoder_time: float) -> Optional[str]:
        """Which aspect_label is scheduled at the given encoder time?
        Linear scan; blocks are usually < 100 entries so it's cheap.
        Returns None if no block covers that time."""
        for offset, dur, label in blocks:
            if offset <= encoder_time < offset + dur:
                return label
        return None
