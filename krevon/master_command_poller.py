"""Master → player command poller for the Linux Qt player.

Sibling to `master_health.py`. While master_health.py answers "is
master alive?", this module answers "did the operator queue anything
for me to do?" — the inbound side of the operator-from-anywhere
admin pattern.

Architecture (see krevon/player_command_queue.py for the master
side):

  1. Daemon thread polls master every POLL_INTERVAL_SECONDS:
       GET <master_url>/player/cmd/poll?host=<hostname>
  2. Master returns any queued commands targeting this host and
     atomically marks them claimed.
  3. Each returned command dispatches to a local handler. The MVP
     handler covers `sync_from_master`; new verbs are added as
     additional cases.
  4. Player POSTs the outcome:
       POST <master_url>/player/cmd/<id>/result
       body = {"result": {...}, "error": "string"}
     Master records the result; the operator's portal UI shows
     ✓ or ✗ on the originating button.

Scoping:
- Cheap (~3-5s poll cadence). Single HTTP call per cycle when nothing
  is queued; the queue endpoint is shaped for high-frequency polling.
- Skipped on standalone deployments — only role=player boxes that
  have a master_url get the poller started.
- Failures are silent at INFO; debug-level logs carry the detail.
  We must never panic the player thread on a master-side bug.

Handler safety:
- `sync_from_master` invokes the existing local sync routine that
  the master-push path also called via /system/sync-from-master.
  Same code, same atomicity guarantees.
- New handlers should remain side-effect-tolerant: an operator who
  re-fires a command after thinking the first attempt failed should
  not break the player.
"""

from __future__ import annotations

import platform
import json
import logging
import socket
import threading
import time
from typing import Any, Dict, Optional
from urllib.error import URLError
from urllib.request import Request, urlopen


_log = logging.getLogger("Krevon.qt.master_command_poller")


POLL_INTERVAL_SECONDS = 5.0
HTTP_TIMEOUT_SECONDS = 8.0
#: How long a queued sync waits for a sync already running on this box.
SYNC_LOCK_WAIT_S = 300.0


class MasterCommandPoller:
    """Daemon thread that polls master for operator commands.

    Wire up in krevon_player_qt.py:

        poller = MasterCommandPoller(master_url=...)
        poller.start()

    Stop with `poller.stop()` on player shutdown so the thread
    drops cleanly.
    """

    def __init__(self, master_url: str, app: Any,
                 hostname: Optional[str] = None) -> None:
        self._master_url = master_url.rstrip("/")
        self._app = app  # FastAPI app — passed to sync handler shim
        self._hostname = hostname or socket.gethostname() or "linux"
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._poll_loop,
            name="Krevon-MasterCommandPoller",
            daemon=True,
        )
        self._thread.start()
        _log.info(
            "master command poller started (url=%s, host=%s, interval=%.1fs)",
            self._master_url, self._hostname, POLL_INTERVAL_SECONDS,
        )

    def stop(self) -> None:
        self._stop_event.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=2.0)
        self._thread = None

    # ------------------------------------------------------------------

    def _poll_loop(self) -> None:
        # Stagger the first poll so master gets a chance to come up
        # if the player boots first.
        time.sleep(3.0)
        while not self._stop_event.is_set():
            try:
                self._tick_once()
            except Exception as e:  # noqa: BLE001
                _log.debug("poll tick raised: %s", e)
            # Sleep in small chunks so stop() exits promptly.
            slept = 0.0
            while slept < POLL_INTERVAL_SECONDS:
                if self._stop_event.is_set():
                    return
                time.sleep(0.5)
                slept += 0.5

    def _tick_once(self) -> None:
        url = (
            f"{self._master_url}/player/cmd/poll"
            f"?host={self._hostname}"
        )
        req = Request(
            url,
            method="GET",
            headers={
                "User-Agent": f"Krevon-Player/1.0 ({self._hostname}; {platform.system()})",
                "X-Krevon-Player-Host": self._hostname,
            },
        )
        try:
            with urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
                if resp.status != 200:
                    return
                body = resp.read()
        except (URLError, OSError) as e:
            _log.debug("poll URLError: %s", e)
            return
        try:
            data = json.loads(body)
        except Exception as e:  # noqa: BLE001
            _log.debug("poll body parse failed: %s", e)
            return
        cmds = data.get("commands") or []
        if not cmds:
            return
        _log.info("dispatching %d queued command(s)", len(cmds))
        for cmd in cmds:
            self._dispatch(cmd)

    def _dispatch(self, cmd: Dict[str, Any]) -> None:
        cid = cmd.get("id")
        verb = cmd.get("command")
        params = cmd.get("params") or {}
        if not cid or not verb:
            return
        _log.info("running command %s id=%s params=%s", verb, cid, params)
        try:
            if verb == "sync_from_master":
                result = self._run_sync_from_master()
            else:
                self._post_result(cid, error=f"unknown command: {verb}")
                return
        except Exception as e:  # noqa: BLE001
            _log.exception("command %s failed: %s", verb, e)
            self._post_result(cid, error=repr(e))
            return
        self._post_result(cid, result=result)

    def _run_sync_from_master(self) -> Dict[str, Any]:
        """Trigger the local sync-from-master routine — same code
        path the legacy `POST /system/sync/{ip}` push flow called
        on each player. We invoke it directly to avoid loopback HTTP.

        Uses the same shim pattern sync_agent.py uses so
        `_do_sync_from_master` can read `request.app.state` (it
        pokes the player command queue to reload data after a
        successful swap)."""
        from krevon.server.api import system_health as sh
        from krevon.sync_agent import _RequestShim
        # _do_sync_from_master's contract is "caller holds the sync
        # lock": the hourly SyncAgent and the HTTP endpoint take it, this
        # path didn't — two syncs sharing one temp file could swap an
        # empty database into the live one (review 2026-10-03). WAIT for
        # a sync already running rather than skip: it may have fetched
        # the master's database before the regen that queued this.
        if not sh._sync_in_progress_lock.acquire(timeout=SYNC_LOCK_WAIT_S):
            return {"ok": False, "stage": "lock",
                    "error": "another sync was still running after "
                             f"{SYNC_LOCK_WAIT_S:.0f}s"}
        try:
            result = sh._do_sync_from_master(_RequestShim(self._app))
            if isinstance(result, dict) and result.get("ok"):
                with sh._last_sync_lock:
                    sh._last_sync_completed_at = time.monotonic()
            return result
        finally:
            sh._sync_in_progress_lock.release()

    def _post_result(
        self,
        cmd_id: str,
        *,
        result: Optional[Dict[str, Any]] = None,
        error: Optional[str] = None,
    ) -> None:
        url = f"{self._master_url}/player/cmd/{cmd_id}/result"
        body = json.dumps({
            "result": result,
            "error": error,
        }).encode("utf-8")
        req = Request(
            url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "User-Agent": f"Krevon-Player/1.0 ({self._hostname}; {platform.system()})",
                "X-Krevon-Player-Host": self._hostname,
            },
        )
        try:
            with urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
                _log.info("posted result for %s → %s", cmd_id, resp.status)
        except (URLError, OSError) as e:
            _log.warning("result POST for %s failed: %s", cmd_id, e)
