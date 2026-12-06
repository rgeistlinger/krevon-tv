"""Transcode background worker.

Single thread, serial queue. On startup, resets any stale 'running'
job rows (master restart safety), then loops:

  1. claim next queued job (atomic state flip → running)
  2. probe source duration (for progress %)
  3. invoke ffmpeg with `-progress pipe:1`, parse out_time_us
  4. update job row's progress_pct as ffmpeg emits lines
  5. on exit: mark done (if ok + output file exists) or failed
  6. sleep briefly, loop

Started from FastAPI's @app.on_event('startup'). Daemon thread so it
dies cleanly with the process. No-op on player roles (worker only
runs on master / standalone).

Output path is ``<src basename>.converted.<target_ext>`` in the
source dir. Phase 0 never overwrites — that's Phase 1's swap-in
workflow.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
import time
from typing import Optional

from krevon.station_manager import StationManager
from krevon.transcode_io import TranscodeIO

_log = logging.getLogger("Krevon.transcode_worker")

# Polling cadence when the queue is empty. Short enough that admin UI
# "Enqueue" → job-starts feels instant; long enough that the worker
# thread isn't a hot spinner.
_IDLE_POLL_SECONDS = 2.0

# Progress update throttle — write to DB at most once per N seconds.
# ffmpeg `-progress pipe:1` emits every ~0.5s; we don't need that
# resolution in the DB and it'd thrash the row.
_PROGRESS_THROTTLE_S = 2.0

# Stall watchdog: a healthy ffmpeg emits `-progress pipe:1` lines every
# ~0.5s. If it produces NO output for this long it's hung (bad file,
# dead source mount, pipe deadlock) — kill it so the single serial
# worker can't wedge the whole queue forever. Generous enough to ride
# out slow NFS opens / large-file probes; we deliberately do NOT cap
# total runtime so a legitimately slow CPU encode isn't killed.
_FFMPEG_STALL_TIMEOUT_S = 180.0


_worker_thread: Optional[threading.Thread] = None
_shutdown = threading.Event()


def start_worker() -> bool:
    """Idempotent. Spawns the background thread if not already running.
    Returns True if a new thread was started, False if one was already
    alive. Master/standalone only."""
    global _worker_thread

    try:
        role = StationManager().server_conf.get("role")
    except Exception:
        role = None
    if role not in ("master", "standalone", None):
        _log.info("transcode worker: skipping on role=%s", role)
        return False

    if _worker_thread and _worker_thread.is_alive():
        return False

    try:
        TranscodeIO().reset_stale_running()
    except Exception as e:  # noqa: BLE001
        _log.warning("reset_stale_running failed: %s", e)

    _shutdown.clear()
    _worker_thread = threading.Thread(
        target=_run_loop,
        name="transcode-worker",
        daemon=True,
    )
    _worker_thread.start()
    _log.info("transcode worker started")
    return True


def stop_worker() -> None:
    """Signal the loop to exit. Doesn't kill the in-flight ffmpeg —
    that finishes naturally."""
    _shutdown.set()


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _run_loop() -> None:
    io = TranscodeIO()
    while not _shutdown.is_set():
        try:
            job = io.claim_next_queued()
        except Exception as e:  # noqa: BLE001
            _log.exception("claim_next_queued failed: %s", e)
            time.sleep(_IDLE_POLL_SECONDS)
            continue

        if job is None:
            time.sleep(_IDLE_POLL_SECONDS)
            continue

        try:
            _process_job(io, job)
        except Exception as e:  # noqa: BLE001
            _log.exception("transcode job %s crashed: %s", job["id"], e)
            try:
                io.mark_failed(job["id"], f"worker crashed: {e!r}")
            except Exception:
                pass


def _process_job(io: TranscodeIO, job: dict) -> None:
    """Run one job end-to-end. Updates state via the IO layer."""
    job_id = int(job["id"])
    src = job["src_path"]
    fmt = job["target_format"]

    if not os.path.isfile(src):
        io.mark_failed(job_id, f"source file does not exist: {src}")
        return

    out_path = _output_path_for(src, fmt)
    if os.path.exists(out_path):
        # Don't silently overwrite — fail and let operator decide.
        io.mark_failed(job_id, f"output already exists: {out_path}")
        return

    duration = _probe_duration_seconds(src)
    if duration is not None:
        io.update_progress(job_id, 0.0, duration_s=duration)

    cmd = _build_ffmpeg_cmd(src, out_path, job)
    _log.info("transcode job %s: %s -> %s", job_id, src, out_path)

    try:
        rc, err, cancelled = _run_ffmpeg_with_progress(
            cmd,
            duration,
            lambda pct: io.update_progress(job_id, pct),
            cancel_check=lambda: io.get_state(job_id) == "cancelled",
        )
    except Exception as e:  # noqa: BLE001
        # Try to clean up a partial output so a retry can re-create
        _cleanup_partial(out_path)
        io.mark_failed(job_id, f"ffmpeg exec failed: {e!r}")
        return

    if cancelled:
        # Operator hit cancel mid-encode — partial output is garbage.
        # Leave the row's state='cancelled' as the cancel() call set it.
        _cleanup_partial(out_path)
        _log.info("transcode job %s cancelled mid-run; partial output removed", job_id)
        return

    if rc != 0:
        _cleanup_partial(out_path)
        io.mark_failed(job_id, err or f"ffmpeg exit {rc}")
        return

    if not (os.path.isfile(out_path) and os.path.getsize(out_path) > 0):
        io.mark_failed(job_id, "output file missing or empty after ffmpeg exit 0")
        return

    # Encode finished successfully. If the job asked for the in-place
    # library swap, do it now. Failures here mark the job 'failed' even
    # though the encode is done — operator can inspect the error and
    # decide whether to re-run swap or accept the .converted sibling.
    if int(job.get("swap_after_done") or 0):
        try:
            from krevon.transcode_swap import swap_in_transcoded
            swap_summary = swap_in_transcoded(
                source_realpath=src,
                converted_realpath=out_path,
            )
            _log.info("swap-in completed for job %s: %s", job_id, swap_summary)
            # Track the FINAL (post-swap) path as the canonical output.
            io.mark_done(job_id, swap_summary.get("new_realpath") or out_path)
        except Exception as e:  # noqa: BLE001
            _log.exception("swap-in failed for job %s: %s", job_id, e)
            io.mark_failed(job_id, f"encode ok; swap-in failed: {e!r}")
        return

    io.mark_done(job_id, out_path)
    _log.info("transcode job %s done -> %s", job_id, out_path)


def _output_path_for(src: str, target_format: str) -> str:
    base = os.path.splitext(src)[0]
    return f"{base}.converted.{target_format}"


def _probe_duration_seconds(path: str) -> Optional[float]:
    """ffprobe → format.duration in seconds. None on failure."""
    if not shutil.which("ffprobe"):
        return None
    try:
        out = subprocess.check_output(
            [
                "ffprobe", "-v", "error", "-show_entries", "format=duration",
                "-of", "default=nw=1:nk=1", path,
            ],
            stderr=subprocess.DEVNULL,
            timeout=30,
        ).decode("utf-8").strip()
        return float(out) if out else None
    except (subprocess.SubprocessError, ValueError, OSError):
        return None


def _build_ffmpeg_cmd(src: str, out_path: str, job: dict) -> list:
    """Build the ffmpeg argv. Mostly defaults; the per-job overrides
    are video_codec / audio_codec / crf / preset / threads / nice_level.

    CPU throttling
    --------------
    Two levers, applied together (the admin UI's "Low/Medium/High"
    presets translate to combinations of these):
      * ``nice_level`` (0..19): wraps ffmpeg in ``nice -n N`` so the
        kernel hands CPU to anything else that wants it first. nice
        19 lets the encode peak when the box is idle but yields
        instantly when Plex / shares / sync activity needs cycles.
      * ``threads`` (0 = unlimited): ffmpeg's ``-threads N`` flag
        caps the worker pool. Setting threads=4 on an 8-thread NAS
        leaves half the box free for other duties even when idle.

    Subtitle handling:
      * MKV: -c:s copy — preserves any embedded subs (PGS, SRT, ASS)
        without re-encoding. mpv reads them all.
      * MP4: -c:s mov_text — most MP4-incompatible sub codecs get
        converted to MP4's text track. PGS/image subs are simply
        dropped (no good MP4 mapping; warn in error if it matters).
    """
    fmt = job["target_format"]
    vcodec = job["video_codec"] or "libx264"
    acodec = job["audio_codec"] or "aac"
    crf = int(job["crf"] or 20)
    preset = job["preset"] or "medium"
    threads = int(job.get("threads") or 0)
    nice_level = int(job.get("nice_level") if job.get("nice_level") is not None else 19)

    # Prefix with `nice -n N` when nice is available + level > 0. On
    # platforms without nice (Windows dev hosts), fall through and
    # rely on ffmpeg's default scheduling.
    from krevon.low_priority import nice_prefix
    prefix: list = nice_prefix(nice_level)

    # Video encoder args. NVENC (h264_nvenc / hevc_nvenc) speaks a different
    # dialect than x264/x265: -cq instead of -crf, and p1..p7 instead of the
    # named speed presets. Translate so the operator can pick GPU encoding
    # from the Convert UI. If an NVENC codec is requested on a host without a
    # working GPU (CPU-only master / NAS failback), fall back to libx264 so
    # the job still runs instead of erroring out.
    from krevon import video_encoder as _venc
    if _venc.is_hardware(vcodec) and not _venc._hw_encoder_functional(vcodec):
        _log.warning("transcode: %s requested but GPU not usable on this host; "
                     "falling back to %s", vcodec, _venc.CPU_ENCODER)
        vcodec = _venc.CPU_ENCODER
    if _venc.is_nvenc(vcodec):
        vargs = ["-c:v", vcodec, "-rc", "vbr", "-cq", str(crf), "-b:v", "0",
                 "-preset", _venc.x264_preset_to_nvenc(preset), "-pix_fmt", "yuv420p"]
    elif _venc.is_hardware(vcodec):
        # VideoToolbox, AMF, Media Foundation: their own dialects.
        vargs = _venc.video_codec_args(encoder=vcodec, crf=crf, preset=preset,
                                       profile=None, level=None)
    else:
        vargs = ["-c:v", vcodec, "-crf", str(crf), "-preset", preset]

    cmd = list(prefix) + [
        "ffmpeg", "-nostdin", "-hide_banner", "-y",
        "-i", src,
        "-map", "0",                # all streams (video + audio + subs)
        *vargs,
        "-c:a", acodec, "-b:a", "192k",
    ]
    if threads > 0:
        cmd += ["-threads", str(threads)]
    if fmt == "mkv":
        cmd += ["-c:s", "copy"]
    else:  # mp4
        cmd += [
            "-c:s", "mov_text",
            "-movflags", "+faststart",
        ]
    cmd += [
        # Progress to stdout in machine-readable form
        "-progress", "pipe:1",
        # Suppress everything except errors on stderr so our parser
        # has a clean stream + error capture stays useful
        "-loglevel", "error",
        out_path,
    ]
    return cmd


def _run_ffmpeg_with_progress(
    cmd: list,
    duration_s: Optional[float],
    on_progress,
    cancel_check=None,
):
    """Run ffmpeg, parse `-progress pipe:1` lines for `out_time_us`,
    call ``on_progress(pct)`` as the value crosses 0.5%-resolution
    boundaries. Periodically calls ``cancel_check()`` — if it returns
    True, SIGTERMs ffmpeg (escalates to SIGKILL after a grace window).

    Returns ``(returncode, stderr_text, cancelled)``.
    """
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=1,
        text=True,
    )

    last_pct = 0.0
    last_write = 0.0
    last_cancel_check = 0.0
    cancelled = False
    stalled = False

    # Stall watchdog: kill ffmpeg if it stops producing output for
    # _FFMPEG_STALL_TIMEOUT_S. The `for line in proc.stdout` iterator
    # below blocks indefinitely on a hung ffmpeg (and cancel_check only
    # runs when a line arrives), so without this a single hung encode
    # wedges the serial worker — and the whole queue — forever.
    _activity = [time.monotonic()]
    _watch_stop = threading.Event()

    def _watchdog():
        nonlocal stalled
        while not _watch_stop.wait(5.0):
            if (time.monotonic() - _activity[0]) > _FFMPEG_STALL_TIMEOUT_S:
                stalled = True
                _log.warning(
                    "ffmpeg produced no output for %.0fs — killing as stalled",
                    _FFMPEG_STALL_TIMEOUT_S,
                )
                try:
                    proc.kill()
                except Exception:
                    pass
                return

    _wd = threading.Thread(target=_watchdog, name="ffmpeg-stall-watchdog",
                           daemon=True)
    _wd.start()

    # Drain stderr CONCURRENTLY. It was only read after exit, so a
    # warning-heavy/failing encode filled the ~64KB pipe, ffmpeg blocked
    # on the write, progress stopped, and the stall watchdog killed a
    # perfectly recoverable encode with a misleading 'stalled' error.
    _err_chunks: list = []

    def _drain_stderr():
        try:
            assert proc.stderr is not None
            for eline in proc.stderr:
                if len(_err_chunks) < 400:   # cap memory; head is what matters
                    _err_chunks.append(eline)
        except Exception:
            pass

    _err_t = threading.Thread(target=_drain_stderr,
                              name="ffmpeg-stderr-drain", daemon=True)
    _err_t.start()

    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            if _shutdown.is_set():
                # process-level shutdown — let ffmpeg finish; Phase 1
                # adds SIGTERM-on-cancel
                break
            now = time.monotonic()
            _activity[0] = now
            # Poll cancel status at most every ~2s. ffmpeg emits many
            # progress lines per second; we don't want to hammer SQLite.
            if cancel_check is not None and (now - last_cancel_check) >= 2.0:
                last_cancel_check = now
                try:
                    if cancel_check():
                        cancelled = True
                        _log.info("ffmpeg cancel detected — sending SIGTERM")
                        try:
                            proc.terminate()
                        except Exception:
                            pass
                        break
                except Exception:
                    pass
            line = line.strip()
            if not line.startswith("out_time_us=") or not duration_s:
                continue
            try:
                us = int(line.split("=", 1)[1])
            except (ValueError, IndexError):
                continue
            t = us / 1_000_000.0
            pct = max(0.0, min(99.5, (t / duration_s) * 100.0))
            if pct - last_pct >= 0.5 and (now - last_write) >= _PROGRESS_THROTTLE_S:
                try:
                    on_progress(round(pct, 1))
                except Exception:
                    pass
                last_pct = pct
                last_write = now
    finally:
        # Loop exited (EOF / break / stall-kill) — stop the watchdog.
        _watch_stop.set()
        try:
            proc.stdout.close()  # type: ignore[union-attr]
        except Exception:
            pass

    if cancelled:
        # Give ffmpeg a few seconds to flush + exit on SIGTERM; SIGKILL
        # if it ignores us. (libx264 normally exits within ~1s.)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _log.warning("ffmpeg did not exit on SIGTERM; sending SIGKILL")
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
    else:
        # Bounded — if ffmpeg closed stdout but won't exit (and the
        # watchdog hasn't already killed it), don't block the worker
        # forever.
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            _log.warning("ffmpeg stdout closed but process didn't exit — killing")
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass

    # stderr was drained concurrently (see _drain_stderr above); give the
    # reader a moment to flush the tail, then collect.
    try:
        _err_t.join(timeout=5)
    except Exception:
        pass
    err = "".join(_err_chunks)
    try:
        proc.stderr.close()  # type: ignore[union-attr]
    except Exception:
        pass
    if stalled:
        stall_msg = (f"ffmpeg stalled — no output for "
                     f"{_FFMPEG_STALL_TIMEOUT_S:.0f}s; killed by watchdog")
        err = f"{stall_msg}: {err}".strip() if err else stall_msg
    return proc.returncode, err.strip(), cancelled


def _cleanup_partial(out_path: str) -> None:
    try:
        if os.path.exists(out_path):
            os.remove(out_path)
    except OSError as e:
        _log.warning("could not remove partial output %s: %s", out_path, e)
