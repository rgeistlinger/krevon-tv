"""The "your server has an update" notice on a TV (2026-11-30).

Servers never update themselves; their owner does, with
``./krevon-server update``, and the TVs follow that night. To make sure the
owner hears about a new version, every TV shows a notice when its Guide or
its Settings opens — never over a show — and keeps showing it there until
someone dismisses it with OK or Back. Dismissed once, it stays away for
that version; the next version brings it back. Settings → Software Update
has a switch to turn these notices off on this TV
(``server_update_notices`` in confs/main_config.json, read fresh).

What the server knows comes from GET /system/server-update
(krevon/server_update_check.py): asked once an hour, with this TV's pairing
token. A TV on the server's own computer asks the check directly.

Qt-free so it can be tested: the tuner (input thread) calls show / hide /
dismiss, SettingsBridge reads snapshot() on its tick and draws the card.
While the card is up, runtime/server_notice.visible exists, so the API
process lets OK and Back through to the tuner instead of acting on the
show underneath (krevon/server/api/player.py web_key).
"""
from __future__ import annotations

import json
import logging
import os
import threading
from typing import Any, Callable, Dict, Optional

_log = logging.getLogger("Krevon.qt.server_notice")

STATE_PATH = os.path.join("runtime", "server_notice.json")
FLAG_PATH = os.path.join("runtime", "server_notice.visible")
MAIN_CONFIG_PATH = os.path.join("confs", "main_config.json")
POLL_SECONDS = 3600
FIRST_POLL_SECONDS = 30
HTTP_TIMEOUT_SECONDS = 15


def enabled() -> bool:
    """The per-TV switch; on unless set to false."""
    try:
        with open(MAIN_CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
        return not (isinstance(cfg, dict) and cfg.get("server_update_notices") is False)
    except (OSError, ValueError):
        return True


def flag_up() -> bool:
    """For the API process: is the card on screen right now?"""
    return os.path.exists(FLAG_PATH)


class ServerNotice:
    _instance: Optional["ServerNotice"] = None
    _instance_lock = threading.Lock()

    @classmethod
    def shared(cls) -> "ServerNotice":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._available: Optional[Dict[str, Any]] = None
        self._command = "./krevon-server update"
        self._how = ""
        self._visible = False
        self._context: Optional[str] = None
        self._wake: Optional[Callable[[], None]] = None
        self._stop = threading.Event()
        self._set_flag(False)

    # ----- what the server says ----------------------------------------

    def set_available(self, available: Optional[Dict[str, Any]], command: str = "",
                      how: str = "") -> None:
        with self._lock:
            self._available = available if isinstance(available, dict) and available.get("version") else None
            if command:
                self._command = command
            if how:
                self._how = how
            if self._available is None and self._visible:
                self._visible = False
                self._set_flag(False)

    def available(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            return dict(self._available) if self._available else None

    def dismissed_version(self) -> str:
        try:
            with open(STATE_PATH, encoding="utf-8") as f:
                st = json.load(f)
            return str(st.get("dismissed") or "") if isinstance(st, dict) else ""
        except (OSError, ValueError):
            return ""

    def pending(self) -> bool:
        """A version this TV has not dismissed, and notices are on."""
        a = self.available()
        return bool(a) and a["version"] != self.dismissed_version() and enabled()

    # ----- on screen ---------------------------------------------------

    def show(self, context: str) -> bool:
        """The Guide or Settings opened: put the card up if it is due."""
        if not self.pending():
            return False
        with self._lock:
            self._visible = True
            self._context = context
            self._set_flag(True)
        self._notify()
        return True

    def hide(self, context: Optional[str] = None) -> None:
        """The Guide or Settings closed: take the card down, not dismissed."""
        with self._lock:
            if not self._visible or (context is not None and context != self._context):
                return
            self._visible = False
            self._context = None
            self._set_flag(False)
        self._notify()

    def dismiss(self) -> None:
        """OK or Back on the card: gone for this version."""
        a = self.available()
        if a:
            try:
                os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
                tmp = STATE_PATH + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump({"dismissed": a["version"]}, f)
                os.replace(tmp, STATE_PATH)
            except OSError as e:
                _log.info("could not remember the dismissed server notice: %s", e)
        with self._lock:
            self._visible = False
            self._context = None
            self._set_flag(False)
        self._notify()

    @property
    def visible(self) -> bool:
        with self._lock:
            return self._visible

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            a = self._available or {}
            visible, command, how = self._visible, self._command, self._how
        version = str(a.get("version") or "")
        # The server says how in one whole sentence (it knows whether it
        # is the Docker install or the Mac or Windows app); a server from
        # before that gives only the command.
        how = how or (f"Whoever looks after the server can install it with {command} "
                      "in its Krevon folder.")
        return {
            "visible": visible and bool(version),
            "title": "Your Krevon server has an update",
            "text": (f"Krevon {version} is available for the server this TV plays from. "
                     f"{how} This TV updates itself after that."
                     if version else ""),
            "hint": "OK or Back to dismiss",
        }

    # ----- plumbing ----------------------------------------------------

    def set_wake(self, cb: Optional[Callable[[], None]]) -> None:
        self._wake = cb

    def _notify(self) -> None:
        cb = self._wake
        if cb is not None:
            try:
                cb()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _set_flag(up: bool) -> None:
        try:
            if up:
                os.makedirs(os.path.dirname(FLAG_PATH), exist_ok=True)
                with open(FLAG_PATH, "w", encoding="utf-8"):
                    pass
            elif os.path.exists(FLAG_PATH):
                os.remove(FLAG_PATH)
        except OSError:
            pass

    # ----- asking the server -------------------------------------------

    def refresh(self, master_url: str) -> None:
        """Ask the server once. Never raises; a failure keeps what we had."""
        try:
            if master_url:
                import requests
                from krevon import master_pairing
                r = requests.get(master_url.rstrip("/") + "/system/server-update",
                                 headers=master_pairing.auth_headers(),
                                 timeout=HTTP_TIMEOUT_SECONDS)
                if r.status_code != 200:
                    return
                su = (r.json() or {}).get("server_update") or {}
            else:
                from krevon import server_update_check
                su = server_update_check.status()
            self.set_available(su.get("available"), str(su.get("command") or ""),
                               str(su.get("how") or ""))
        except Exception as e:  # noqa: BLE001 — the next hour tries again
            _log.debug("server update notice: could not ask the server (%s)", e)

    def start_polling(self, master_url: str) -> None:
        def run() -> None:
            if self._stop.wait(FIRST_POLL_SECONDS):
                return
            while True:
                self.refresh(master_url)
                if self._stop.wait(POLL_SECONDS):
                    return
        threading.Thread(target=run, name="server-update-notice", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
