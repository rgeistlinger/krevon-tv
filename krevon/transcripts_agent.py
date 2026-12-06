"""Background agent: library transcription, one subprocess batch at a
time (krevon/transcripts.py does the work — see its doc for why a
subprocess: the model's ~4GB VRAM is held only while a batch runs).

Same shape as the genre/segments agents — periodic, idempotent, the
transcripts_index ledger is the state. GPU-heavy by nature, so the
batch is the unit of politeness: one batch, then a breather.

Tunables in main_config.json under `transcripts`:
    {"enabled": true, "batch_episodes": 12,
     "interval_seconds": 30, "startup_delay_seconds": 300,
     "model": "large-v3-turbo"}

Phase 2 of backlog/media_segments_and_local_ai.md.
"""
from __future__ import annotations

import logging
from krevon.agent_supervisor import supervised
import os
import subprocess
import sys
import threading
import time
from typing import List, Optional

_log = logging.getLogger("Krevon.transcripts_agent")

_DEFAULT_BATCH = 12
_DEFAULT_INTERVAL_SECONDS = 30
_DEFAULT_STARTUP_DELAY_SECONDS = 300

#: The breaker: this many files set aside within the window means the
#: fault is the GPU's, and the agent waits rather than work through the
#: queue marking good files as errors.
SET_ASIDES_BEFORE_PAUSE = 3
SET_ASIDE_WINDOW_S = 3600
GPU_PAUSE_S = 1800


class _Singleton:
    instance: Optional["TranscriptsAgent"] = None
    lock = threading.Lock()


def _load_config() -> dict:
    try:
        from krevon.station_io import StationIO
        mc = StationIO().load_main_config() or {}
        block = (mc.get("transcripts") or {}) if isinstance(mc, dict) else {}
        return block if isinstance(block, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


class TranscriptsAgent:

    def __init__(self):
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=supervised(self._run, "transcripts_agent", self), name="transcripts-agent", daemon=True)

    def start(self) -> None:
        if self._thread.is_alive():
            return
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        cfg = _load_config()
        # A boot-time disable must NOT kill the thread — the Features
        # page toggle promises re-enable without a restart, so fall
        # into the loop, which waits while disabled.
        if not cfg.get("enabled", True):
            _log.info("transcripts_agent: disabled via config — waiting")
        try:
            import faster_whisper  # noqa: F401
        except Exception:  # noqa: BLE001
            _log.info("transcripts_agent: faster-whisper not installed "
                      "— idle (optional feature)")
            return
        delay = float(cfg.get("startup_delay_seconds",
                              _DEFAULT_STARTUP_DELAY_SECONDS))
        if delay > 0 and self._stop.wait(delay):
            return
        _log.info("transcripts_agent: started")
        idle_logged = False
        set_asides: List[float] = []
        while not self._stop.is_set():
            cfg = _load_config()
            if not cfg.get("enabled", True):
                if self._stop.wait(60):
                    return
                continue
            interval = max(10.0, float(cfg.get(
                "interval_seconds", _DEFAULT_INTERVAL_SECONDS)))
            batch = max(1, int(cfg.get("batch_episodes", _DEFAULT_BATCH)))
            from krevon.transcripts import DEFAULT_MODEL
            model = str(cfg.get("model") or DEFAULT_MODEL)
            try:
                from krevon.transcripts import pending_count
                left = pending_count()
                if left == 0:
                    if not idle_logged:
                        _log.info("transcripts_agent: caught up — every "
                                  "episode transcribed")
                        idle_logged = True
                    if self._stop.wait(300):
                        return
                    continue
                idle_logged = False
                # The subtitle translator may be mid-turn on the GPU:
                # wait for it (a turn is a few episodes, minutes).
                from krevon import gpu_turn
                if not gpu_turn.take("transcripts"):
                    if self._stop.wait(15):
                        return
                    continue
                _log.info("transcripts_agent: %d episode(s) pending — "
                          "batch of %d starting", left, batch)
                # Subprocess batch; generous timeout (a batch of 12
                # long episodes at worst-case CPU fallback).
                try:
                    r = subprocess.run(
                        [sys.executable, "-m", "krevon.transcripts",
                         "--limit", str(batch), "--model", model],
                        cwd=os.getcwd(), capture_output=True, text=True,
                        timeout=3600 * 4)
                except subprocess.TimeoutExpired:
                    gpu_turn.release("transcripts")
                    # Not a failure: the batch waits its turn while Live
                    # TV holds the encoder, and an evening of viewing can
                    # outlast the timeout. The files it didn't reach are
                    # still pending.
                    _log.info("transcripts_agent: batch stopped after 4 h "
                              "(it waits while Live TV encodes) — "
                              "starting a fresh one")
                    if self._stop.wait(interval):
                        return
                    continue
                finally:
                    gpu_turn.release("transcripts")
                tail = (r.stdout or "").strip().splitlines()
                if tail:
                    _log.info("transcripts_agent: %s", tail[-1])
                # Per-file failures happen in the subprocess and exit 0:
                # surface them here, or a broken install fails every
                # file in silence (2026-10-02: 170 files, zero warnings).
                failed = [ln for ln in (r.stderr or "").splitlines()
                          if "transcripts: FAILED" in ln]
                if failed:
                    _log.warning("transcripts_agent: %d file(s) failed this "
                                 "batch — last: %s", len(failed),
                                 failed[-1].split("FAILED", 1)[-1][:300])
                if r.returncode != 0:
                    # The process died (a GPU fault aborts it). Find the
                    # file it was on; one that kills two batches is set
                    # aside so the queue moves on instead of looping.
                    crashed = None
                    try:
                        from krevon.transcripts import note_batch_crash
                        crashed = note_batch_crash()
                    except Exception:  # noqa: BLE001
                        crashed = None
                    if crashed and crashed["set_aside"]:
                        _log.warning(
                            "transcripts_agent: %s crashed the batch %d "
                            "times — set aside, retried once tomorrow",
                            crashed["path"], crashed["crashes"])
                        # Several DIFFERENT files in a row is not the
                        # files — it's the GPU or the driver (2026-09-28
                        # ..30: every batch died whatever it was on).
                        # Setting files aside at that rate marks about
                        # forty good ones an hour as errors: stop and
                        # wait instead.
                        now = time.monotonic()
                        set_asides = [t for t in set_asides
                                      if now - t < SET_ASIDE_WINDOW_S]
                        set_asides.append(now)
                        if len(set_asides) >= SET_ASIDES_BEFORE_PAUSE:
                            _log.warning(
                                "transcripts_agent: %d different files "
                                "crashed their batches within the hour — "
                                "that points at the GPU, not the files. "
                                "Pausing transcription for %d minutes.",
                                len(set_asides), GPU_PAUSE_S // 60)
                            if self._stop.wait(GPU_PAUSE_S):
                                return
                            continue
                    elif crashed:
                        _log.warning(
                            "transcripts_agent: batch rc=%d while on %s "
                            "— trying it once more", r.returncode,
                            crashed["path"])
                    else:
                        _log.warning("transcripts_agent: batch rc=%d: %s",
                                     r.returncode,
                                     (r.stderr or "")[-300:])
            except Exception as e:  # noqa: BLE001
                _log.warning("transcripts_agent tick failed: %s", e)
            if self._stop.wait(interval):
                return
        _log.info("transcripts_agent: stopped")


def start_singleton() -> TranscriptsAgent:
    with _Singleton.lock:
        if _Singleton.instance is None:
            _Singleton.instance = TranscriptsAgent()
        _Singleton.instance.start()
        return _Singleton.instance
