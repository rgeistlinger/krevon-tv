"""Leaving the server process on purpose: a stop, or a restart its
supervisor (Docker, or the Mac and Windows server apps) carries out.

A restart used os._exit straight away, which skips `finally` blocks and
atexit: a transcription batch it had started kept running (on Windows it
held files the installer must replace) and database snapshots were left
in the temp folder (release review 2026-12-04). ``exit_now`` ends the
helper processes and runs the atexit work first."""
from __future__ import annotations

import atexit
import logging
import os

_log = logging.getLogger("Krevon.process_exit")


def stop_helpers(grace: float = 5.0) -> int:
    """End the helper processes this server started (a transcription
    batch, a transcode, a render): asked to stop first, then ended.
    Returns how many there were."""
    try:
        import psutil
        kids = psutil.Process().children(recursive=True)
    except Exception:  # noqa: BLE001
        return 0
    if not kids:
        return 0
    for k in kids:
        try:
            k.terminate()
        except psutil.Error:
            pass
    _gone, alive = psutil.wait_procs(kids, timeout=grace)
    for k in alive:
        try:
            k.kill()
        except psutil.Error:
            pass
    _log.info("stopped %d helper process(es) on the way out", len(kids))
    return len(kids)


def exit_now(code: int, *, _exit=None) -> None:
    """Stop the helpers, run the atexit work, then leave with ``code``.
    os._exit is looked up here, not bound when this module loads."""
    try:
        stop_helpers()
    except Exception as e:  # noqa: BLE001
        _log.info("could not stop the helper processes: %s", e)
    try:
        atexit._run_exitfuncs()
    except Exception as e:  # noqa: BLE001
        _log.info("exit work raised: %s", e)
    (_exit or os._exit)(code)
