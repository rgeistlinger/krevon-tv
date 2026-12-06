"""The player's side of pairing with its master.

See krevon/player_pairing.py for the handshake. This module:

  * keeps this TV's pairing token (runtime/master_pairing.json, 0600) and
    hands it to cf_access, which adds it to every request to the master;
  * runs the pairing agent — a background thread in the player's API
    server that asks the master to pair when there is no (working) token,
    waits for an admin to approve it, and stores the token;
  * publishes where that stands (runtime/pairing_state.json) so the TV
    can show "approve this TV — code 4821" and the portal can say so too.

An older master has no /system/pairing routes: the agent sees a 404 and
leaves everything as it was.
"""
from __future__ import annotations

import json
import logging
import os
import socket
import sys
import threading
import time
from typing import Any, Dict, Optional

_log = logging.getLogger("Krevon.master_pairing")

TOKEN_PATH = os.path.join("runtime", "master_pairing.json")
STATE_PATH = os.path.join("runtime", "pairing_state.json")
TOKEN_HEADER = "X-Krevon-Player-Token"

_POLL_SECONDS = 5
_RECHECK_SECONDS = 600          # paired: is the token still good?
_RETRY_SECONDS = 60             # master unreachable / old master
_DENIED_RETRY_SECONDS = 300

_lock = threading.Lock()
_cached: Optional[Dict[str, Any]] = None
_cached_mtime: float = -1.0
_cached_checked: float = 0.0


# ---------------------------------------------------------------------------
# Token store
# ---------------------------------------------------------------------------

def _read_token_file() -> Optional[Dict[str, Any]]:
    """The stored pairing, re-read when the file changes (at most every
    2 s) — the token is written by the API server process and must reach
    the player process without a restart."""
    global _cached, _cached_mtime, _cached_checked
    now = time.time()
    with _lock:
        if now - _cached_checked < 2.0:
            return _cached
        _cached_checked = now
        try:
            mtime = os.path.getmtime(TOKEN_PATH)
        except OSError:
            _cached, _cached_mtime = None, -1.0
            return None
        if mtime == _cached_mtime:
            return _cached
        try:
            with open(TOKEN_PATH, encoding="utf-8") as f:
                data = json.load(f)
            _cached = data if isinstance(data, dict) and data.get("token") else None
        except Exception as e:  # noqa: BLE001
            _log.info("pairing token file unreadable: %s", e)
            _cached = None
        _cached_mtime = mtime
        return _cached


def token() -> Optional[str]:
    data = _read_token_file()
    return str(data["token"]) if data else None


def auth_headers() -> Dict[str, str]:
    t = token()
    return {TOKEN_HEADER: t} if t else {}


def _write_json(path: str, data: Dict[str, Any], mode: int = 0o600) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, indent=2, sort_keys=True)
    os.replace(tmp, path)


def _forget_cache() -> None:
    global _cached_checked, _cached_mtime
    with _lock:
        _cached_checked = 0.0
        _cached_mtime = -1.0


def store_token(tok: str, master_url: str, player_id: str = "", name: str = "") -> None:
    _write_json(TOKEN_PATH, {"token": tok, "master_url": master_url,
                             "player_id": player_id, "name": name,
                             "paired_at": time.time()})
    _forget_cache()


def clear_token() -> None:
    try:
        os.remove(TOKEN_PATH)
    except FileNotFoundError:
        pass
    _forget_cache()


# ---------------------------------------------------------------------------
# State for the TV screen / portal
# ---------------------------------------------------------------------------

def _publish(status: str, **extra: Any) -> None:
    """status: paired | waiting | denied | unsupported | unreachable"""
    state = {"status": status, "updated": time.time(), **extra}
    try:
        _write_json(STATE_PATH, state, 0o644)
    except OSError as e:
        _log.info("could not write pairing state: %s", e)


def state() -> Dict[str, Any]:
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {"status": "unknown"}
    except Exception:  # noqa: BLE001
        return {"status": "unknown"}


# ---------------------------------------------------------------------------
# The agent
# ---------------------------------------------------------------------------

def _display_name(conf: Dict[str, Any]) -> str:
    name = (conf.get("bonjour_name") or "").strip()
    if not name:
        try:
            name = socket.gethostname()
        except Exception:  # noqa: BLE001
            name = ""
    return name or "Krevon TV"


class PairingAgent:
    """Keeps this player paired. One per API server process."""

    def __init__(self, master_url: str, name: str, platform: str = "linux",
                 on_paired=None, http=None, sleep=None):
        self.master_url = master_url.rstrip("/")
        self.name = name
        self.platform = platform
        self.on_paired = on_paired
        self._http = http          # injectable for tests
        self._sleep = sleep or self._wait
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # -- plumbing -----------------------------------------------------------
    def _wait(self, seconds: float) -> None:
        self._stop.wait(seconds)

    def _session(self):
        if self._http is not None:
            return self._http
        import requests  # noqa: PLC0415
        return requests

    def _get(self, path: str):
        return self._session().get(self.master_url + path, timeout=10)

    def _post(self, path: str, body: Dict[str, Any]):
        return self._session().post(self.master_url + path, json=body, timeout=10)

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="pairing-agent",
                                        daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                delay = self.step()
            except Exception as e:  # noqa: BLE001
                _log.info("pairing agent: %s", e)
                delay = _RETRY_SECONDS
            self._sleep(delay)

    # -- one turn of the loop ----------------------------------------------
    def step(self) -> float:
        """Do one thing; return how long to wait before the next."""
        stored = _read_token_file()
        if stored and (stored.get("master_url") or "").rstrip("/") != self.master_url:
            _log.info("this TV now points at a different master — pairing again")
            clear_token()
            stored = None
        if stored:
            return self._check_token()
        return self._pair()

    def _check_token(self) -> float:
        try:
            r = self._get("/system/pairing/whoami")
        except Exception:  # noqa: BLE001
            return _RETRY_SECONDS      # unreachable: keep the token
        if r.status_code == 200:
            _publish("paired", master_url=self.master_url)
            return _RECHECK_SECONDS
        if r.status_code == 401:
            _log.info("the master no longer accepts this TV's pairing — asking again")
            clear_token()
            return 0
        if r.status_code == 404:
            # A master without pairing: the token is unused, nothing to do.
            _publish("unsupported", master_url=self.master_url)
            return _RECHECK_SECONDS
        return _RETRY_SECONDS

    def _pair(self) -> float:
        try:
            r = self._get("/system/pairing/status")
        except Exception:  # noqa: BLE001
            _publish("unreachable", master_url=self.master_url)
            return _RETRY_SECONDS
        if r.status_code == 404:
            _publish("unsupported", master_url=self.master_url)
            return _RECHECK_SECONDS
        if r.status_code != 200:
            _publish("unreachable", master_url=self.master_url)
            return _RETRY_SECONDS
        required = bool((r.json() or {}).get("required", True))

        r = self._post("/system/pairing/request",
                       {"name": self.name, "platform": self.platform})
        if r.status_code != 200:
            _publish("unreachable", master_url=self.master_url, required=required)
            return _RETRY_SECONDS
        req = r.json()
        _log.info("asked the master to pair this TV as '%s' — approve it on "
                  "the server's Clients page (code %s)", self.name, req.get("code"))
        deadline = time.time() + float(req.get("expires_in") or 900)
        while not self._stop.is_set() and time.time() < deadline:
            _publish("waiting", master_url=self.master_url, name=self.name,
                     code=req.get("code"), required=required)
            self._sleep(_POLL_SECONDS)
            try:
                p = self._post("/system/pairing/poll", {
                    "request_id": req["request_id"],
                    "poll_secret": req["poll_secret"]})
                body = p.json() if p.status_code == 200 else {}
            except Exception:  # noqa: BLE001
                continue
            status = body.get("status")
            if status == "approved" and body.get("token"):
                store_token(body["token"], self.master_url,
                            body.get("player_id") or "", self.name)
                _publish("paired", master_url=self.master_url)
                _log.info("this TV is now paired with the master")
                if self.on_paired:
                    try:
                        self.on_paired()
                    except Exception as e:  # noqa: BLE001
                        _log.info("post-pairing sync failed: %s", e)
                return _RECHECK_SECONDS
            if status == "denied":
                _publish("denied", master_url=self.master_url, name=self.name,
                         required=required)
                _log.info("the master denied this TV's pairing request")
                return _DENIED_RETRY_SECONDS
            if status == "expired":
                return 0
        return 0


_agent: Optional[PairingAgent] = None


def start_agent(conf: Dict[str, Any], on_paired=None) -> Optional[PairingAgent]:
    """Start the pairing agent on a player. No-op elsewhere / without a
    master_url / when already started."""
    global _agent
    if _agent is not None:
        return _agent
    if (conf.get("role") or "") != "player":
        return None
    master_url = (conf.get("master_url") or "").strip()
    if not master_url:
        return None
    # The Windows player said "linux" (the default) when asking to pair
    # (2026-12-03); the Mac player is a separate app and says its own.
    platform = "windows" if sys.platform == "win32" else "linux"
    _agent = PairingAgent(master_url, _display_name(conf), platform=platform,
                          on_paired=on_paired)
    _agent.start()
    return _agent
