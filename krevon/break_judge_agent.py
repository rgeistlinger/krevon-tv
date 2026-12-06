"""Background agent: LLM break judgment for every transcribed episode
(krevon/break_judge.py does the work; the model lives in the
krevon-llm Ollama container, so this thread is just HTTP + sqlite —
no subprocess, no VRAM held by the server).

Same shape as the transcripts agent — periodic, idempotent, the
break_judge_ledger is the state. Follows transcription: an episode
becomes eligible the moment its transcript lands, so this agent
trails the Whisper agent through the library. Fully optional: no
reachable Ollama endpoint → idle log once, Krevon unchanged.

Tunables in main_config.json under `break_judge`:
    {"enabled": true, "batch_episodes": 8, "interval_seconds": 20,
     "startup_delay_seconds": 420, "model": ..., "endpoint": ...}

Phase 3 rung 1 of backlog/media_segments_and_local_ai.md.
"""
from __future__ import annotations

import json
import logging
from krevon.agent_supervisor import supervised
import os
import threading
import urllib.request
from typing import Optional

_log = logging.getLogger("Krevon.break_judge_agent")

_DEFAULT_BATCH = 8
_DEFAULT_INTERVAL_SECONDS = 20
_DEFAULT_STARTUP_DELAY_SECONDS = 420


class _Singleton:
    instance: Optional["BreakJudgeAgent"] = None
    lock = threading.Lock()


def _load_config() -> dict:
    try:
        from krevon.station_io import StationIO
        mc = StationIO().load_main_config() or {}
        block = (mc.get("break_judge") or {}) if isinstance(mc, dict) \
            else {}
        return block if isinstance(block, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _endpoint_up(endpoint: str) -> bool:
    try:
        with urllib.request.urlopen(
                endpoint.rstrip("/") + "/api/version",
                timeout=3) as resp:
            json.loads(resp.read().decode("utf-8"))
        return True
    except Exception:  # noqa: BLE001
        return False


# NVENC encoders: Live TV's mpv (--ovc=h264_nvenc) and ffmpeg conversions.
# Two Live TV encoders beside llama-server: 14 llama-server Xid 31 MMU
# faults in 4 minutes, none in the 4 hours before or after (2026-10-06,
# ch 18). The stream never noticed — only the judge's runner died.
_NVENC = (b"_nvenc",)


def _gpu_shared(needles=(b"krevon.transcripts",) + _NVENC) -> bool:
    """True while another process works the 4090 in a way llama-server
    can't share: a transcription batch or a hardware video encode. The
    4090 throws MMU faults (Xid 31, runners core-dumping every minute
    or two) when llama-server shares it with ctranslate2 or NVENC —
    everything self-heals but the churn wastes most of the throughput.
    Those are the jobs people are waiting on (or watching), so the
    judge yields and fills the gaps; alone it gets the GPU to itself."""
    try:
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as fh:
                    cmd = fh.read()
            except OSError:
                continue
            if any(n in cmd for n in needles):
                return True
    except OSError:
        pass
    return False


class BreakJudgeAgent:

    def __init__(self):
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=supervised(self._run, "break_judge_agent", self), name="break-judge-agent", daemon=True)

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
            _log.info("break_judge_agent: disabled via config — waiting")
        delay = float(cfg.get("startup_delay_seconds",
                              _DEFAULT_STARTUP_DELAY_SECONDS))
        if delay > 0 and self._stop.wait(delay):
            return
        _log.info("break_judge_agent: started")
        idle_logged = False
        down_logged = False
        sick_logged = False
        while not self._stop.is_set():
            cfg = _load_config()
            if not cfg.get("enabled", True):
                if self._stop.wait(60):
                    return
                continue
            interval = max(5.0, float(cfg.get(
                "interval_seconds", _DEFAULT_INTERVAL_SECONDS)))
            batch = max(1, int(cfg.get("batch_episodes",
                                       _DEFAULT_BATCH)))
            try:
                from krevon import break_judge as bj
                model = str(cfg.get("model") or bj.MODEL)
                endpoint = str(cfg.get("endpoint") or bj.OLLAMA_URL)
                if not _endpoint_up(endpoint):
                    if not down_logged:
                        _log.info("break_judge_agent: no LLM endpoint "
                                  "at %s — idle (optional feature)",
                                  endpoint)
                        down_logged = True
                    if self._stop.wait(300):
                        return
                    continue
                down_logged = False
                # Full serialization with transcription (not just
                # "batch in flight"): the judge slipping into the 30s
                # inter-batch gaps still collided when the next batch
                # started mid-episode. Transcription drains first;
                # the judge inherits an exclusive GPU afterward and
                # clears its backlog at ~350 episodes/hour.
                from krevon.transcripts import pending_count as _tpc
                if _tpc() > 0 or _gpu_shared():
                    if self._stop.wait(120):
                        return
                    continue
                paths = bj.pending_paths(batch)
                if not paths:
                    if not idle_logged:
                        _log.info("break_judge_agent: caught up with "
                                  "transcription")
                        idle_logged = True
                    if self._stop.wait(300):
                        return
                    continue
                idle_logged = False
                judged = 0
                failures = 0
                sick = False
                for p in paths:
                    if self._stop.is_set():
                        return
                    if _gpu_shared():
                        break   # yield mid-batch; rest next tick
                    try:
                        stats = bj.judge_episode(
                            p, model=model, endpoint=endpoint,
                            yield_if=_gpu_shared)
                        bj.mark_done(p, stats["candidates"])
                        judged += stats["judged"]
                        failures = 0
                    except bj.GPUBusy:
                        break   # resumes from its saved verdicts later
                    except bj.ModelNotAnswering as e:
                        # The model is up but answers nothing (a stuck
                        # Ollama runner — restart krevon-llm). One
                        # warning per outage, then wait it out.
                        if not sick_logged:
                            _log.warning("break_judge_agent: %s — pausing; "
                                         "restart the krevon-llm container "
                                         "if it doesn't recover", e)
                            sick_logged = True
                        sick = True
                        break
                    except ValueError:
                        # Not in library / transcript vanished —
                        # ledger-mark so it stops re-surfacing; a
                        # future re-transcription re-opens nothing,
                        # which is fine (judgments key off chapter
                        # boundaries, not transcripts).
                        bj.mark_done(p, 0)
                    except Exception as e:  # noqa: BLE001
                        # Endpoint hiccup: leave unmarked for retry,
                        # move on; three in a row means the endpoint
                        # is sick, not the episodes — bail out.
                        _log.warning("break_judge_agent: %s: %s",
                                     p, e)
                        failures += 1
                        if failures >= 3:
                            break
                if sick:
                    if self._stop.wait(600):
                        return
                    continue
                if sick_logged:
                    _log.info("break_judge_agent: the model answers again")
                    sick_logged = False
                left = bj.pending_count()
                _log.info("break_judge_agent: batch done — %d "
                          "verdicts, %d episode(s) still pending",
                          judged, left)
            except Exception as e:  # noqa: BLE001
                _log.warning("break_judge_agent tick failed: %s", e)
            if self._stop.wait(interval):
                return
        _log.info("break_judge_agent: stopped")


def start_singleton() -> BreakJudgeAgent:
    with _Singleton.lock:
        if _Singleton.instance is None:
            _Singleton.instance = BreakJudgeAgent()
        _Singleton.instance.start()
        return _Singleton.instance
