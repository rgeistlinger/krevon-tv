"""Background agent: English subtitles for foreign-language episodes
(krevon/subtitle_translate.py does the work; the model is the
krevon-llm Ollama container the break judge uses).

Same GPU manners as the break judge: transcription first (an episode
needs its transcript before it can be translated anyway), never beside
Whisper or a hardware encode — the 4090 faults when llama-server shares
it with ctranslate2 or NVENC. Downloads arrive minutes apart and a
25-minute episode transcribes in ~30 s, so the gaps are long.

Tunables in main_config.json under `subtitle_translate`:
    {"enabled": true, "batch_files": 2, "interval_seconds": 20,
     "startup_delay_seconds": 300, "model": ..., "endpoint": ...}
"""
from __future__ import annotations

import logging
import threading
from typing import Optional

from krevon.agent_supervisor import supervised

_log = logging.getLogger("Krevon.subtitle_translate_agent")

_DEFAULT_BATCH = 6       # translations per GPU turn (~1 min each)
_DEFAULT_INTERVAL_SECONDS = 20
_DEFAULT_STARTUP_DELAY_SECONDS = 300


class _Singleton:
    instance: Optional["SubtitleTranslateAgent"] = None
    lock = threading.Lock()


def _load_config() -> dict:
    try:
        from krevon.station_io import StationIO
        mc = StationIO().load_main_config() or {}
        block = (mc.get("subtitle_translate") or {}) \
            if isinstance(mc, dict) else {}
        return block if isinstance(block, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


class SubtitleTranslateAgent:

    def __init__(self):
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=supervised(self._run, "subtitle_translate_agent", self),
            name="subtitle-translate-agent", daemon=True)

    def start(self) -> None:
        if self._thread.is_alive():
            return
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        cfg = _load_config()
        delay = float(cfg.get("startup_delay_seconds",
                              _DEFAULT_STARTUP_DELAY_SECONDS))
        if delay > 0 and self._stop.wait(delay):
            return
        _log.info("subtitle_translate_agent: started")
        down_logged = idle_logged = sick_logged = False
        while not self._stop.is_set():
            cfg = _load_config()
            if not cfg.get("enabled", True):
                if self._stop.wait(60):
                    return
                continue
            interval = max(5.0, float(cfg.get(
                "interval_seconds", _DEFAULT_INTERVAL_SECONDS)))
            try:
                from krevon import break_judge as bj
                from krevon import subtitle_translate as st
                from krevon.break_judge_agent import _endpoint_up, _gpu_shared
                model = str(cfg.get("model") or bj.MODEL)
                endpoint = str(cfg.get("endpoint") or bj.OLLAMA_URL)
                if not _endpoint_up(endpoint):
                    if not down_logged:
                        _log.info("subtitle_translate_agent: no LLM "
                                  "endpoint at %s — idle", endpoint)
                        down_logged = True
                    if self._stop.wait(300):
                        return
                    continue
                down_logged = False
                # Turns with Whisper (gpu_turn) instead of waiting for its
                # whole queue to empty — downloads landing all day kept
                # it from ever emptying (2026-11-21).
                from krevon import gpu_turn
                if not gpu_turn.take("subtitles"):
                    if self._stop.wait(30):
                        return
                    continue
                if _gpu_shared():          # an NVENC encode, or a stray batch
                    gpu_turn.release("subtitles")
                    if self._stop.wait(60):
                        return
                    continue
                conn = st._conn()
                try:
                    batch = max(1, int(cfg.get("batch_files",
                                               _DEFAULT_BATCH)))
                    # Files that already have English are only a probe —
                    # they don't count against the batch.
                    todo = st.candidates(conn, limit=batch + 40)
                    if not todo:
                        if not idle_logged:
                            _log.info("subtitle_translate_agent: caught up")
                            idle_logged = True
                        # Give the turn back BEFORE idling. This wait used
                        # to happen with the turn still held, and the loop
                        # took it again the instant it was released — so
                        # with nothing to translate, Whisper never got a
                        # turn: transcription stopped on 2026-11-21, the
                        # day the turns were introduced, and a show's new
                        # episodes (which need a transcript before they
                        # can be translated) waited forever
                        # (2026-11-28: 7 of 121 episodes of The Kitchen).
                        gpu_turn.release("subtitles")
                        if self._stop.wait(120):
                            return
                        continue
                    idle_logged = False
                    done = 0
                    for path, lang in todo:
                        if self._stop.is_set() or _gpu_shared() \
                                or done >= batch:
                            break
                        try:
                            status = st.translate_file(
                                path, lang, model=model, endpoint=endpoint,
                                conn=conn, yield_if=_gpu_shared)
                            if status == "ok":
                                done += 1
                            if sick_logged:
                                _log.info("subtitle_translate_agent: the "
                                          "model answers again")
                                sick_logged = False
                        except st.GPUBusy:
                            break        # the whole file again, later
                        except Exception as e:  # noqa: BLE001
                            # The model not answering is an outage, not
                            # the file: one warning, then wait it out.
                            if not bj.model_answers(model, endpoint):
                                if not sick_logged:
                                    _log.warning(
                                        "subtitle_translate_agent: the model "
                                        "isn't answering (%s) — pausing", e)
                                    sick_logged = True
                                # Same rule: never wait holding the turn.
                                gpu_turn.release("subtitles")
                                if self._stop.wait(600):
                                    return
                                break
                            _log.warning("subtitle_translate_agent: %s: %s",
                                         path, e)
                            st._record(conn, path, lang, "error",
                                       note=str(e)[:300])
                finally:
                    conn.close()
                    gpu_turn.release("subtitles")
            except Exception as e:  # noqa: BLE001
                _log.warning("subtitle_translate_agent tick failed: %s", e)
            if self._stop.wait(interval):
                return
        _log.info("subtitle_translate_agent: stopped")


def start_singleton() -> SubtitleTranslateAgent:
    with _Singleton.lock:
        if _Singleton.instance is None:
            _Singleton.instance = SubtitleTranslateAgent()
        _Singleton.instance.start()
        return _Singleton.instance
