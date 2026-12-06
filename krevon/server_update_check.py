"""Is there a newer Krevon for this server? (2026-11-30)

Servers never update themselves: the owner runs ``./krevon-server update``
when it suits them, and the household's players follow that night. So the
owner has to hear that a new version exists. Once a day at most (and when
an admin presses Check now) the server reads the release site's
``<RELEASE_URL>/latest/manifest.json`` — the manifest ``./krevon-server
update`` itself reads, signed with Krevon's release key — and remembers
the newest version. Nothing is downloaded.

What is newer is worked out when asked, against the version running now,
so once the server is updated the notice is gone by itself.

Who is told: the portal (a banner on every admin page), and every TV,
which shows a notice when its Guide or Settings opens until someone
dismisses it there (krevon/qt/server_notice.py, the Mac app's
ServerUpdateNotice). ``./krevon-server update --check`` answers the same.

Silent until a release location is set (``RELEASE_URL`` in
install/release-source.conf), before setup is finished, and on players.
A failed check is one INFO line and a new try the next day.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from typing import Any, Dict, Optional, Tuple

from krevon.agent_supervisor import supervised

_log = logging.getLogger("Krevon.server_update_check")

STATE_PATH = os.path.join("runtime", "server_update.json")
CHECK_EVERY_SECONDS = 24 * 3600
STARTUP_DELAY_SECONDS = 600
TICK_SECONDS = 3600
MAX_MANIFEST_BYTES = 64 * 1024
MAX_SIGNATURE_BYTES = 1024
UPDATE_COMMAND = "./krevon-server update"

# How this server was installed, which decides how its owner updates it
# (2026-11-30: the Mac and Windows servers are apps). The apps set
# KREVON_INSTALL when they start the server; unset means the Docker
# install that ./krevon-server looks after.
_HOW = {
    "docker": ("./krevon-server update",
               "Whoever looks after the server can install it by running "
               "./krevon-server update in the server's Krevon folder."),
    "mac-app": ("Update in the Krevon Server app",
                "Whoever looks after the server can install it from the "
                "Krevon Server menu on that Mac (Update)."),
    "windows-app": ("Update in the Krevon Server app",
                    "Whoever looks after the server can install it from the "
                    "Krevon Server icon on that PC (Update)."),
}


def install_kind() -> str:
    from krevon import install_kind as _ik
    return _ik.kind()


def update_command() -> str:
    """Short form, for logs and the TVs released before "how" existed."""
    return _HOW[install_kind()][0]


def how_to_update() -> str:
    """One whole sentence: the TVs and the portal show it as it is."""
    return _HOW[install_kind()][1]

_VERSION_RE = re.compile(r"^\d{1,4}(?:\.\d{1,4}){1,3}$")
_check_lock = threading.Lock()


class CheckError(Exception):
    pass


def installed_version() -> str:
    from krevon import __version__
    return __version__


def version_key(version: str) -> Tuple[int, ...]:
    """(1, 10, 0) for "1.10.0"; () for anything that is not a version."""
    if not isinstance(version, str) or not _VERSION_RE.match(version):
        return ()
    parts = tuple(int(p) for p in version.split("."))
    return parts + (0,) * (4 - len(parts))


def is_newer(candidate: str, than: str) -> bool:
    a, b = version_key(candidate), version_key(than)
    return bool(a) and bool(b) and a > b


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

def read_state() -> Dict[str, Any]:
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            st = json.load(f)
        return st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(**changes) -> None:
    st = read_state()
    st.update(changes)
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(st, f, indent=1, sort_keys=True)
    os.replace(tmp, STATE_PATH)


def available() -> Optional[Dict[str, str]]:
    """The newer Krevon the release site has, or None."""
    latest = read_state().get("latest")
    if not isinstance(latest, dict):
        return None
    version = str(latest.get("version") or "")
    if not is_newer(version, installed_version()):
        return None
    return {"version": version,
            "released": str(latest.get("released") or ""),
            "whats_new": str(latest.get("whats_new") or "")[:4000]}


def status() -> Dict[str, Any]:
    st = read_state()
    return {
        "installed": installed_version(),
        "available": available(),
        "command": update_command(),
        "how": how_to_update(),
        "install": install_kind(),
        "last_check": st.get("last_check"),
        "last_result": st.get("last_result"),
        "last_message": st.get("last_message"),
        "checking": _check_lock.locked(),
        "idle_reason": why_not(),
    }


# ---------------------------------------------------------------------------
# One check
# ---------------------------------------------------------------------------

def why_not() -> Optional[str]:
    from krevon import mac_update_relay as _m
    if not _m._is_master():
        return "not a server"
    if _m._setup_pending():
        return "setup is not finished"
    if not _m.release_location():
        return "no release location is set"
    return None


def _read(url: str, limit: int) -> bytes:
    import http.client
    import urllib.error
    from krevon import mac_update_relay as _m
    try:
        with _m._open(url) as resp:
            data = resp.read(limit + 1)
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
        raise CheckError(f"the release site did not answer ({_m._reason(e)})") from None
    if len(data) > limit:
        raise CheckError(f"{url.rsplit('/', 1)[-1]} is too large")
    return data


def _key_path() -> str:
    from krevon import release_signature
    return release_signature.default_public_key_path()


def fetch_latest(location: str) -> Dict[str, str]:
    """The release site's latest server manifest, its signature checked."""
    from krevon import release_signature
    try:
        with open(_key_path(), encoding="utf-8") as f:
            pem = f.read()
    except OSError:
        pem = ""
    # Without the release key nothing can be checked, and an unchecked
    # manifest is not believed: no update information at all.
    if "-----BEGIN PUBLIC KEY-----" not in pem:
        raise CheckError("this server has no release key to check the release site's manifest with")
    data = _read(f"{location}/latest/manifest.json", MAX_MANIFEST_BYTES)
    signature = _read(f"{location}/latest/manifest.json.sig", MAX_SIGNATURE_BYTES)
    try:
        key = release_signature.public_key_from_pem(pem)
    except ValueError:
        raise CheckError("this server's release key cannot be read") from None
    if not release_signature.verify(data, signature, key):
        raise CheckError("the release site's manifest is not signed with Krevon's release key")
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise CheckError("the release site's manifest is not JSON") from None
    if not isinstance(raw, dict) or raw.get("format") != 1 or not version_key(str(raw.get("version"))):
        raise CheckError("the release site's manifest is not a Krevon server manifest")
    return {"version": raw["version"],
            "released": str(raw.get("released") or ""),
            "whats_new": str(raw.get("whats_new") or "")[:4000]}


def run_once(*, force: bool = False, now: Optional[float] = None) -> Dict[str, Any]:
    if not _check_lock.acquire(blocking=False):
        return {"result": "busy", "message": "a check is already running"}
    try:
        reason = why_not()
        if reason:
            return {"result": "skipped", "message": reason}
        now = time.time() if now is None else now
        last = read_state().get("last_check")
        if not force and isinstance(last, (int, float)) and now - last < CHECK_EVERY_SECONDS:
            return {"result": "not due", "message": "checked within the last day"}
        from krevon import mac_update_relay as _m
        changes: Dict[str, Any] = {"last_check": now}
        try:
            latest = fetch_latest(_m.release_location())
            changes["latest"] = latest
            if is_newer(latest["version"], installed_version()):
                result, message = "available", f"Krevon {latest['version']} is available"
                if read_state().get("told") != latest["version"]:
                    changes["told"] = latest["version"]
                    _log.info("Krevon %s is available for this server (running %s); "
                              "update with %s", latest["version"], installed_version(),
                              update_command())
            else:
                result, message = "up to date", f"up to date (Krevon {installed_version()})"
        except CheckError as e:
            result, message = "failed", str(e)
            _log.info("server update check: %s — trying again tomorrow", e)
        except Exception as e:  # noqa: BLE001 — never a warning in normal operation
            result, message = "failed", f"{type(e).__name__}: {e}"
            _log.info("server update check failed (%s) — trying again tomorrow", message)
        changes.update(last_result=result, last_message=message)
        try:
            _write_state(**changes)
        except OSError:
            pass
        return {"result": result, "message": message}
    finally:
        _check_lock.release()


def check_in_background() -> bool:
    if _check_lock.locked():
        return False
    threading.Thread(target=run_once, kwargs={"force": True},
                     name="server-update-check", daemon=True).start()
    return True


# ---------------------------------------------------------------------------
# The daily agent
# ---------------------------------------------------------------------------

class _Singleton:
    instance: Optional["ServerUpdateCheckAgent"] = None
    lock = threading.Lock()


class ServerUpdateCheckAgent:

    def __init__(self):
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=supervised(self._run, "server_update_check", self),
            name="server-update-check", daemon=True)

    def start(self) -> None:
        if not self._thread.is_alive():
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        from krevon import mac_update_relay as _m
        if not _m._is_master():
            return
        if self._stop.wait(STARTUP_DELAY_SECONDS):
            return
        while not self._stop.is_set():
            run_once()
            if self._stop.wait(TICK_SECONDS):
                return


def start_singleton() -> ServerUpdateCheckAgent:
    with _Singleton.lock:
        if _Singleton.instance is None:
            _Singleton.instance = ServerUpdateCheckAgent()
        _Singleton.instance.start()
        return _Singleton.instance
