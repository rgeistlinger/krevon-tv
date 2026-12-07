"""Waiting work that is not getting done is noticed.

Every background job here logs when it fails. None of them could say
"I have had work waiting for a week and have finished none of it" —
from the inside a job that never gets its turn looks idle and healthy.
That is how transcription stood still from 2026-11-21 to 2026-11-28:
the subtitle translator kept the graphics card's turn while it had
nothing to do, Whisper politely polled for it for seven days, 115
episodes waited, and the log held no warning at all (2026-11-28: jobs
such as subtitle translations must not silently stop getting done).

So this looks from the outside, at the data, and knows nothing about why
a job might be stuck: for each queue, how much is waiting, and a mark
that changes whenever anything is finished. Work waiting with the mark
unchanged for STALL_HOURS is a stall, whatever the cause — a turn never
given, a dead thread, a wait that never ends. It is logged as a WARNING
(once, then once a day while it lasts) and shown under Local LLM on the
Features page.

Not a stall: a job its owner switched off, one whose optional software
is not installed, one with no language model to talk to, and the break
judge while transcription still has work (it follows transcription by
design). Time the server was not running does not count.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from krevon.agent_supervisor import supervised

_log = logging.getLogger("Krevon.queue_watch")

STALL_HOURS = 12.0
REMIND_HOURS = 24.0
CHECK_SECONDS = 600.0
STARTUP_DELAY_SECONDS = 900.0       # after the jobs' own start-up delays
STATE_FILE = os.path.join("runtime", "queue_watch.json")


@dataclass(frozen=True)
class Queue:
    key: str
    title: str                                   # "Transcription"
    things: str                                  # "episodes"
    measure: Callable[[], Tuple[int, str]]       # (waiting, finished-mark)
    idle_because: Callable[[], Optional[str]]    # why it is right to wait
    hint: Optional[Callable[[], Optional[str]]] = None   # what it waits on


# ---------------------------------------------------------------------
# The queues
# ---------------------------------------------------------------------

def _block(name: str) -> dict:
    from krevon.station_io import StationIO
    cfg = StationIO().load_main_config() or {}
    block = cfg.get(name) if isinstance(cfg, dict) else None
    return block if isinstance(block, dict) else {}


def _db():
    from krevon.db_util import connect_db
    from krevon.library_io import LibraryIO
    return connect_db(LibraryIO().db_path)


def _mark(sql: str) -> str:
    """How many rows a job has written, and when the last one was."""
    conn = _db()
    try:
        return "/".join(str(v) for v in conn.execute(sql).fetchone())
    finally:
        conn.close()


def _llm_reachable(block: dict) -> bool:
    from krevon import break_judge as bj
    from krevon.break_judge_agent import _endpoint_up
    return _endpoint_up(str(block.get("endpoint") or bj.OLLAMA_URL))


def _transcripts_measure() -> Tuple[int, str]:
    from krevon.transcripts import pending_count
    return pending_count(), _mark(
        "SELECT COUNT(*), MAX(created_at) FROM transcripts_index")


def _transcripts_idle() -> Optional[str]:
    import importlib.util
    if not _block("transcripts").get("enabled", True):
        return "switched off"
    if importlib.util.find_spec("faster_whisper") is None:
        return "the speech model is not installed"
    return None


def _translate_measure() -> Tuple[int, str]:
    from krevon import subtitle_translate as st
    conn = st._conn()
    try:
        waiting = st.pending_count(conn)
    finally:
        conn.close()
    return waiting, _mark(
        "SELECT COUNT(*), MAX(created_at) FROM subtitle_translations")


def _translate_idle() -> Optional[str]:
    block = _block("subtitle_translate")
    if not block.get("enabled", True):
        return "switched off"
    if not _llm_reachable(block):
        return "no language model to talk to"
    return None


def _judge_measure() -> Tuple[int, str]:
    from krevon.break_judge import pending_count
    return pending_count(), _mark(
        "SELECT (SELECT COUNT(*) FROM break_judgments), "
        "(SELECT COUNT(*) FROM break_judge_ledger), "
        "(SELECT MAX(done_at) FROM break_judge_ledger)")


def _judge_idle() -> Optional[str]:
    block = _block("break_judge")
    if not block.get("enabled", True):
        return "switched off"
    if not _llm_reachable(block):
        return "no language model to talk to"
    if _transcripts_idle() is None and _transcripts_measure()[0] > 0:
        return "it follows transcription, which still has work"
    return None


_TURN_NAMES = {"transcripts": "transcription", "subtitles": "subtitle translation"}


def _gpu_hint() -> Optional[str]:
    """What has the graphics card, for the message."""
    from krevon import gpu_turn
    from krevon.break_judge_agent import _NVENC, _gpu_shared
    if _gpu_shared(needles=_NVENC):
        return "a video encode is using the graphics card"
    holder = gpu_turn.holder()
    if holder:
        return f"{_TURN_NAMES.get(holder, holder)} holds the graphics card's turn"
    return None


QUEUES: Tuple[Queue, ...] = (
    Queue("transcripts", "Transcription", "episodes",
          _transcripts_measure, _transcripts_idle, _gpu_hint),
    Queue("subtitle_translate", "Subtitle translation", "episodes",
          _translate_measure, _translate_idle, _gpu_hint),
    Queue("break_judge", "Break judging", "episodes",
          _judge_measure, _judge_idle, _gpu_hint),
)


# ---------------------------------------------------------------------
# The check
# ---------------------------------------------------------------------

_last: List[Dict[str, Any]] = []
_last_lock = threading.Lock()


def _read_state(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            state = json.load(fh)
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(path: str, state: Dict[str, Any]) -> None:
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(state, fh)
        os.replace(tmp, path)
    except OSError as e:
        _log.debug("queue_watch: could not save %s: %s", path, e)


def _hours(n: float) -> str:
    n = int(n)
    if n < 48:
        return f"{n} hours"
    return f"{n // 24} days"


def check(now: Optional[float] = None,
          queues: Sequence[Queue] = QUEUES,
          state_file: Optional[str] = None) -> List[Dict[str, Any]]:
    """Look at every queue once. Returns one entry per queue:
    {key, title, waiting, state: ok|idle|moving|stalled, since, hours,
    message}."""
    global _last
    now = time.time() if now is None else now
    path = STATE_FILE if state_file is None else state_file
    state = _read_state(path)
    queues_state: Dict[str, Any] = state.get("queues") \
        if isinstance(state.get("queues"), dict) else {}

    # Hours the server was not looking do not count as hours of standing
    # still: move every clock forward by the gap.
    seen = state.get("checked_at")
    if isinstance(seen, (int, float)) and now - seen > 3 * CHECK_SECONDS:
        gap = now - seen - CHECK_SECONDS
        for entry in queues_state.values():
            if isinstance(entry, dict):
                for field in ("moved_at", "warned_at"):
                    if isinstance(entry.get(field), (int, float)):
                        entry[field] += gap

    out: List[Dict[str, Any]] = []
    for q in queues:
        entry = queues_state.get(q.key)
        entry = entry if isinstance(entry, dict) else None
        try:
            why = q.idle_because()
            waiting, mark = (0, "") if why else q.measure()
        except Exception as e:  # noqa: BLE001 — a fresh install has no tables yet
            _log.debug("queue_watch: %s could not be read: %s", q.key, e)
            continue
        if why or waiting <= 0:
            if entry and entry.get("warned_at"):
                _log.info("queue_watch: %s is no longer standing still (%s)",
                          q.title.lower(), why or "nothing is waiting")
            queues_state.pop(q.key, None)
            out.append({"key": q.key, "title": q.title, "waiting": 0,
                        "state": "idle" if why else "ok", "message": why or ""})
            continue
        if entry is None or entry.get("mark") != mark:
            if entry and entry.get("warned_at"):
                _log.info("queue_watch: %s is moving again", q.title.lower())
            queues_state[q.key] = {"mark": mark, "moved_at": now}
            out.append({"key": q.key, "title": q.title, "waiting": waiting,
                        "state": "moving", "message": ""})
            continue
        stood = (now - float(entry.get("moved_at") or now)) / 3600.0
        if stood < STALL_HOURS:
            out.append({"key": q.key, "title": q.title, "waiting": waiting,
                        "state": "moving", "message": ""})
            continue
        hint = None
        if q.hint is not None:
            try:
                hint = q.hint()
            except Exception:  # noqa: BLE001 — the hint is a courtesy
                hint = None
        message = (f"{waiting} {q.things} waiting and nothing finished for "
                   f"{_hours(stood)}" + (f" ({hint})" if hint else ""))
        warned = entry.get("warned_at")
        if not isinstance(warned, (int, float)) \
                or now - warned >= REMIND_HOURS * 3600:
            _log.warning("queue_watch: %s is standing still: %s",
                         q.title.lower(), message)
            entry["warned_at"] = now
        out.append({"key": q.key, "title": q.title, "waiting": waiting,
                    "state": "stalled", "hours": round(stood, 1),
                    "since": entry.get("moved_at"), "message": message})

    _write_state(path, {"checked_at": now, "queues": queues_state})
    with _last_lock:
        _last = out
    return out


def status() -> List[Dict[str, Any]]:
    """What the last check found (empty before the first one)."""
    with _last_lock:
        return [dict(e) for e in _last]


def stalled() -> List[Dict[str, Any]]:
    return [e for e in status() if e.get("state") == "stalled"]


# ---------------------------------------------------------------------
# The thread
# ---------------------------------------------------------------------

class QueueWatch:
    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=supervised(self._run, "queue_watch", self),
            name="queue-watch", daemon=True)

    def start(self) -> None:
        if not self._thread.is_alive():
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        if self._stop.wait(STARTUP_DELAY_SECONDS):
            return
        while not self._stop.is_set():
            check()
            if self._stop.wait(CHECK_SECONDS):
                return


class _Singleton:
    instance: Optional[QueueWatch] = None
    lock = threading.Lock()


def start_singleton() -> QueueWatch:
    with _Singleton.lock:
        if _Singleton.instance is None:
            _Singleton.instance = QueueWatch()
        _Singleton.instance.start()
        return _Singleton.instance
