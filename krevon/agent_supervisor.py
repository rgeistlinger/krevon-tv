"""Background agents restart themselves instead of dying silently.

Every agent runs `while not stopped: <tick>` in a daemon thread, with a
try around the tick — but config parsing (float()/int() of a value
hand-edited to null), the "ran today?" DB check and similar lines sat
OUTSIDE that try in several agents. One exception there ended the
thread for good: no more transcripts, subtitles, health pass or
backups, with only a traceback on the container's stderr (wide review
2026-10-01). `supervised` wraps an agent's run method: if it raises,
the traceback is logged as a WARNING (an agent dying is exactly what the
zero-warnings rule should surface) and the run starts again a minute
later, until the agent is stopped.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Optional

_log = logging.getLogger("Krevon.agent_supervisor")

RETRY_SECONDS = 60.0


def _stop_event_of(agent) -> Optional[threading.Event]:
    for attr in ("_stop", "_stop_event", "_stopped", "_shutdown"):
        ev = getattr(agent, attr, None)
        if isinstance(ev, threading.Event):
            return ev
    return None


def supervised(run: Callable[[], None], name: str,
               agent=None, retry_seconds: float = RETRY_SECONDS
               ) -> Callable[[], None]:
    """Thread target that keeps `run` alive. A normal return (the agent
    was stopped, or is disabled) ends it as before."""
    def _target() -> None:
        while True:
            try:
                run()
                return
            except Exception:  # noqa: BLE001
                _log.warning("%s died — restarting in %.0f s", name,
                             retry_seconds, exc_info=True)
            stop = _stop_event_of(agent) if agent is not None else None
            if stop is not None:
                if stop.wait(retry_seconds):
                    return
            else:
                time.sleep(retry_seconds)
    return _target
