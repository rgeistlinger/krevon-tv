"""Background agent: the incoming queue (krevon/incoming.py does the
work). Every few minutes it notices new uploads in media/incoming, waits
for each to finish copying, then works out what it is and what should
happen to it. Report-only in M-IN-1: nothing is moved.

Tunables in main_config.json under `incoming` (see incoming.DEFAULTS):
    {"enabled": true, "interval_seconds": 300, "startup_delay_seconds": 120}
"""
from __future__ import annotations

import logging
from krevon.agent_supervisor import supervised
import threading
from typing import Optional

_log = logging.getLogger("Krevon.incoming_agent")


class _Singleton:
    instance: Optional["IncomingAgent"] = None
    lock = threading.Lock()


class IncomingAgent:

    def __init__(self):
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = threading.Thread(
            target=supervised(self._run, "incoming_agent", self), name="incoming-agent", daemon=True)

    def start(self) -> None:
        if self._thread.is_alive():
            return
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def _run(self) -> None:
        from krevon import incoming
        delay = float(incoming.config().get("startup_delay_seconds", 120))
        if delay > 0 and self._stop.wait(delay):
            return
        _log.info("incoming_agent: started")
        while not self._stop.is_set():
            cfg = incoming.config()
            if cfg.get("enabled", True):
                try:
                    res = incoming.run_once(cfg)
                    if any(res.get(k) for k in ("sync", "identify")):
                        _log.info("incoming_agent: %s", res)
                except Exception as e:  # noqa: BLE001
                    _log.warning("incoming_agent tick failed: %s", e)
            self._wake.wait(max(30.0, float(cfg.get("interval_seconds", 300))))
            self._wake.clear()
        _log.info("incoming_agent: stopped")


def start_singleton() -> IncomingAgent:
    with _Singleton.lock:
        if _Singleton.instance is None:
            _Singleton.instance = IncomingAgent()
        _Singleton.instance.start()
        return _Singleton.instance


def get_singleton() -> Optional[IncomingAgent]:
    return _Singleton.instance
