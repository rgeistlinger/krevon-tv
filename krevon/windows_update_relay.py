"""Windows player updates, relayed by this server (2026-11-30).

A Windows TV only ever talks to its own Krevon server: it reads
``<server>/updates/windows/latest.json`` and downloads the installer from
the same server (krevon/windows_update.py on the TV). This module decides
what that offers — the same way krevon/mac_update_relay.py does for Macs:

  * only the Windows build this server release names
    (krevon/client_builds.py), or a newer one Krevon's signed player list
    names for a server of this version (krevon/player_channel.py,
    2026-12-03): a TV updates only when its server has an update to give
    it;
  * relay   the server downloads that build from the release location
            (RELEASE_URL in install/release-source.conf) into
            ``runtime/updates/windows/relay/<number>/``: its latest.json
            must be signed with Krevon's release key and carry exactly the
            manifest the server release names, and the installer must have
            the size and SHA-256 that manifest gives. Once a day at most,
            and from the portal's Check now.
  * local   the latest.json and installer someone put in
            ``runtime/updates/windows/`` by hand (the maintainer's
            windows-release.sh does that for his own builds). Nothing is
            downloaded.
  * auto    (the default) local when such a latest.json exists, relay
            otherwise.

``windows_updates`` in main_config.json: {"source": "auto" | "relay" |
"local", "relay": true}. The TV checks the signature and the checksum
again before anything runs, and the updater checks both once more as
SYSTEM (packaging/apply-update.ps1).

Release site layout (made by ops-private/windows-release.sh):
    <RELEASE_URL>/windows/<number>/latest.json   {"manifest", "signature"}
    <RELEASE_URL>/windows/<number>/<installer>   the installer it names
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import logging
import os
import re
import shutil
import threading
import time
import urllib.error
from typing import Any, Callable, Dict, List, Optional

from krevon import mac_update_relay as _mac
from krevon.agent_supervisor import supervised
from krevon.mac_update_relay import RelayError

_log = logging.getLogger("Krevon.windows_update_relay")

WINDOWS_DIR = os.path.join("runtime", "updates", "windows")
RELAY_DIRNAME = "relay"
PRODUCT = "krevon-windows-player"

CHECK_EVERY_SECONDS = _mac.CHECK_EVERY_SECONDS
STARTUP_DELAY_SECONDS = _mac.STARTUP_DELAY_SECONDS
TICK_SECONDS = _mac.TICK_SECONDS
KEEP_BUILDS = 2
MAX_OFFER_BYTES = 64 * 1024
MAX_FILE_BYTES = 2 * 1024 ** 3

_VERSION_RE = re.compile(r"^\d{1,4}(?:\.\d{1,4}){1,3}$")
_FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.exe$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_NUMBER_DIR_RE = re.compile(r"^\d{1,9}$")

_check_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def _main_config() -> dict:
    return _mac._main_config()


def _is_master() -> bool:
    return _mac._is_master()


def _setup_pending() -> bool:
    return _mac._setup_pending()


def release_location() -> str:
    return _mac.release_location()


def _pin() -> Optional[Dict[str, Any]]:
    """The build to offer: this release's, or a newer one from Krevon's
    player list (krevon/client_builds.py target())."""
    from krevon import client_builds
    return client_builds.target("windows")


def _release_pin() -> Optional[Dict[str, Any]]:
    """The build this server release names, whatever the player list says."""
    from krevon import client_builds
    return client_builds.pinned("windows")


def settings() -> Dict[str, Any]:
    block = _main_config().get("windows_updates")
    block = block if isinstance(block, dict) else {}
    source = str(block.get("source") or "auto").strip().lower()
    if source not in ("auto", "relay", "local"):
        source = "auto"
    return {"source": source, "relay": block.get("relay", True) is not False}


def relay_dir() -> str:
    return os.path.join(WINDOWS_DIR, RELAY_DIRNAME)


def _hand_placed_offer() -> str:
    return os.path.join(WINDOWS_DIR, "latest.json")


def effective_source(cfg: Optional[dict] = None) -> str:
    cfg = cfg or settings()
    if cfg["source"] in ("relay", "local"):
        return cfg["source"]
    return "local" if os.path.isfile(_hand_placed_offer()) else "relay"


# ---------------------------------------------------------------------------
# The offer: {"manifest": "<json text>", "signature": "<base64 DER>"}
# ---------------------------------------------------------------------------

def read_offer(data: bytes) -> Dict[str, Any]:
    """A signed Windows offer, checked: Krevon's signature over the
    manifest, the product, and sensible fields. RelayError otherwise."""
    from krevon import release_signature
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise RelayError("the Windows offer is not JSON") from None
    if not isinstance(raw, dict) or not isinstance(raw.get("manifest"), str) \
            or not isinstance(raw.get("signature"), str):
        raise RelayError("the Windows offer has no manifest and signature")
    text = raw["manifest"]
    try:
        base64.b64decode(raw["signature"], validate=True)
        signed = release_signature.verify_with_release_key(text.encode("utf-8"), raw["signature"])
    except Exception:  # noqa: BLE001 — any failure is "not signed"
        signed = False
    if not signed:
        raise RelayError("the Windows offer is not signed with Krevon's release key")
    try:
        m = json.loads(text)
    except ValueError:
        raise RelayError("the Windows manifest is not JSON") from None
    if not isinstance(m, dict) or m.get("product") != PRODUCT:
        raise RelayError("the offer is not a Windows player release")
    version, number = m.get("version"), m.get("number")
    name, size = m.get("file"), m.get("size")
    sha = str(m.get("sha256") or "").lower()
    if (not isinstance(version, str) or not _VERSION_RE.match(version)
            or not isinstance(number, int) or isinstance(number, bool) or number <= 0
            or not isinstance(name, str) or not _FILE_RE.match(name)
            or not isinstance(size, int) or isinstance(size, bool) or not 0 < size <= MAX_FILE_BYTES
            or not _SHA_RE.match(sha)):
        raise RelayError("the Windows manifest is missing a field or has a bad one")
    return {"version": version, "number": number, "build": str(m.get("build") or ""),
            "file": name, "size": size, "sha256": sha,
            "manifest_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "raw": {"manifest": text, "signature": raw["signature"]}}


def _is_pinned(o: Dict[str, Any], pin: Optional[Dict[str, Any]]) -> bool:
    return (bool(pin) and o["number"] == pin["number"] and o["version"] == pin["version"]
            and o["manifest_sha256"] == pin["manifest_sha256"])


# ---------------------------------------------------------------------------
# What this server holds
# ---------------------------------------------------------------------------

def held_builds() -> List[Dict[str, Any]]:
    """Relayed builds that are complete, highest number first. A build
    counts only once its latest.json is in place — written after the
    installer was verified."""
    out = []
    try:
        names = os.listdir(relay_dir())
    except OSError:
        return []
    for name in names:
        if not _NUMBER_DIR_RE.match(name):
            continue
        folder = os.path.join(relay_dir(), name)
        try:
            with open(os.path.join(folder, "latest.json"), "rb") as f:
                o = read_offer(f.read(MAX_OFFER_BYTES + 1))
        except (OSError, RelayError):
            continue
        exe = os.path.join(folder, o["file"])
        if str(o["number"]) != name or not os.path.isfile(exe) or os.path.getsize(exe) != o["size"]:
            continue
        o["folder"] = folder
        out.append(o)
    out.sort(key=lambda o: o["number"], reverse=True)
    return out


def offered_build() -> Optional[Dict[str, Any]]:
    """The relayed build the TVs are offered: the one to offer (_pin())
    once it is held; until then the release's own, if held. Never
    another one."""
    held = held_builds()
    for pin in (_pin(), _release_pin()):
        for o in held:
            if _is_pinned(o, pin):
                return o
    return None


def offer_path() -> Optional[str]:
    """The latest.json the TVs get, or None (nothing offered)."""
    if effective_source() == "local":
        path = _hand_placed_offer()
        return path if os.path.isfile(path) else None
    o = offered_build()
    return os.path.join(o["folder"], "latest.json") if o else None


def installer_path(filename: str) -> Optional[str]:
    """Path of an installer the TVs may download, or None."""
    if not _FILE_RE.match(filename or ""):
        return None
    if effective_source() == "local":
        path = os.path.join(WINDOWS_DIR, filename)
        return path if os.path.isfile(path) else None
    o = offered_build()
    if o and o["file"] == filename:
        return os.path.join(o["folder"], filename)
    return None


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

def _state_path() -> str:
    return os.path.join(relay_dir(), "state.json")


def read_state() -> Dict[str, Any]:
    try:
        with open(_state_path(), encoding="utf-8") as f:
            st = json.load(f)
            return st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(**changes) -> None:
    st = read_state()
    st.update(changes)
    os.makedirs(relay_dir(), exist_ok=True)
    tmp = _state_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(st, f, indent=1, sort_keys=True)
    os.replace(tmp, _state_path())


# ---------------------------------------------------------------------------
# Downloading
# ---------------------------------------------------------------------------

def fetch_offer(location: str, pin: Dict[str, Any]) -> Dict[str, Any]:
    url = f"{location}/windows/{pin['number']}/latest.json"
    try:
        with _mac._open(url) as resp:
            data = resp.read(MAX_OFFER_BYTES + 1)
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
        raise RelayError(f"the release site did not answer ({_mac._reason(e)})") from None
    if len(data) > MAX_OFFER_BYTES:
        raise RelayError("the Windows offer is too large")
    o = read_offer(data)
    if not _is_pinned(o, pin):
        raise RelayError(f"the release site's Windows build {pin['number']} is not the one "
                         "this Krevon release names; nothing was downloaded")
    return o


def _download_build(location: str, o: Dict[str, Any],
                    should_stop: Callable[[], bool]) -> None:
    partial = os.path.join(relay_dir(), ".partial")
    os.makedirs(partial, exist_ok=True)
    wanted = o["file"] + ".part"
    for name in os.listdir(partial):
        if name != wanted:
            try:
                os.remove(os.path.join(partial, name))
            except OSError:
                pass
    part = os.path.join(partial, wanted)
    _mac.download(f"{location}/windows/{o['number']}/{o['file']}", part,
                  o["size"], o["sha256"], should_stop)
    folder = os.path.join(relay_dir(), str(o["number"]))
    if os.path.isdir(folder):
        shutil.rmtree(folder)
    os.makedirs(folder)
    os.replace(part, os.path.join(folder, o["file"]))
    tmp = os.path.join(folder, "latest.json.tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(o["raw"], f)
    os.replace(tmp, os.path.join(folder, "latest.json"))


def prune(keep: int = KEEP_BUILDS) -> List[str]:
    """Keep the named build and the highest others up to `keep`."""
    held = held_builds()
    pins = (_pin(), _release_pin())
    keep_names = {str(o["number"]) for o in held if any(_is_pinned(o, p) for p in pins)}
    for o in held:
        if len(keep_names) >= keep:
            break
        keep_names.add(str(o["number"]))
    removed = []
    try:
        names = os.listdir(relay_dir())
    except OSError:
        return removed
    for name in names:
        if _NUMBER_DIR_RE.match(name) and name not in keep_names:
            shutil.rmtree(os.path.join(relay_dir(), name), ignore_errors=True)
            removed.append(name)
    return removed


# ---------------------------------------------------------------------------
# One check
# ---------------------------------------------------------------------------

def why_not() -> Optional[str]:
    if not _is_master():
        return "not a server"
    if _setup_pending():
        return "setup is not finished"
    cfg = settings()
    if effective_source(cfg) == "local":
        return "this server offers its own files (source: local)"
    if not cfg["relay"]:
        return "the relay is switched off"
    if not release_location():
        return "no release location is set"
    from krevon import player_channel
    if _pin() is None and not player_channel.follows():
        return "this Krevon release comes with no Windows player build"
    return None


def run_once(*, force: bool = False, now: Optional[float] = None,
             should_stop: Callable[[], bool] = lambda: False) -> Dict[str, Any]:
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
        location = release_location()
        _refresh_player_list(location, force)
        pin = _pin()
        if pin is None:
            return {"result": "skipped",
                    "message": "this Krevon release comes with no Windows player build"}
        try:
            held = offered_build()
            if held is not None and _is_pinned(held, pin):
                message = (f"up to date (Windows player {pin['version']}, build {pin['number']}, "
                           + ("a player fix from Krevon's player list)" if pin.get("issued")
                              else "the build of this Krevon release)"))
                result = "up to date"
                prune()
            else:
                o = fetch_offer(location, pin)
                _download_build(location, o, should_stop)
                prune()
                message = f"Windows player {o['version']} (build {o['number']}) downloaded and offered"
                result = "downloaded"
                _log.info("Windows player %s (build %d) downloaded from the release site; "
                          "offered to this server's Windows TVs", o["version"], o["number"])
        except RelayError as e:
            message, result = str(e), "failed"
            _log.info("Windows update check: %s — trying again tomorrow", e)
        except Exception as e:  # noqa: BLE001 — never a warning in normal operation
            message, result = f"{type(e).__name__}: {e}", "failed"
            _log.info("Windows update check failed (%s) — trying again tomorrow", message)
        try:
            _write_state(last_check=now, last_result=result, last_message=message)
        except OSError:
            pass
        return {"result": result, "message": message}
    finally:
        _check_lock.release()


def _refresh_player_list(location: str, force: bool) -> None:
    """Krevon's signed player list, fetched before deciding (once an hour
    at most for both relays; Check now fetches again)."""
    from krevon import player_channel
    if not player_channel.follows():
        return
    try:
        player_channel.refresh(location, force=force)
    except player_channel.ChannelError as e:
        _log.info("player list: %s", e)
    except Exception as e:  # noqa: BLE001 — never in the way of the release's own build
        _log.info("player list could not be read (%s: %s)", type(e).__name__, e)


def check_in_background() -> bool:
    if _check_lock.locked():
        return False
    threading.Thread(target=run_once, kwargs={"force": True},
                     name="windows-update-check", daemon=True).start()
    return True


def status() -> Dict[str, Any]:
    cfg = settings()
    source = effective_source(cfg)
    offered = []
    if source == "local":
        try:
            with open(_hand_placed_offer(), "rb") as f:
                o = read_offer(f.read(MAX_OFFER_BYTES + 1))
            offered = [{"version": o["version"], "number": o["number"]}]
        except (OSError, RelayError):
            offered = []
    else:
        o = offered_build()
        offered = [{"version": o["version"], "number": o["number"]}] if o else []
    st = read_state()
    pin = _pin()
    from krevon import player_channel
    return {
        "pinned": {"version": pin["version"], "number": pin["number"]} if pin else None,
        "from_player_list": bool(pin and pin.get("issued")),
        "player_list": player_channel.status(),
        "source": source,
        "source_setting": cfg["source"],
        "relay": cfg["relay"],
        "location_set": bool(release_location()),
        "offered": offered,
        "last_check": st.get("last_check"),
        "last_result": st.get("last_result"),
        "last_message": st.get("last_message"),
        "checking": _check_lock.locked(),
        "idle_reason": why_not(),
    }


# ---------------------------------------------------------------------------
# The daily agent
# ---------------------------------------------------------------------------

class _Singleton:
    instance: Optional["WindowsUpdateRelayAgent"] = None
    lock = threading.Lock()


class WindowsUpdateRelayAgent:

    def __init__(self):
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=supervised(self._run, "windows_update_relay", self),
            name="windows-update-relay", daemon=True)

    def start(self) -> None:
        if not self._thread.is_alive():
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        if not _is_master():
            return
        if self._stop.wait(STARTUP_DELAY_SECONDS):
            return
        while not self._stop.is_set():
            run_once(should_stop=self._stop.is_set)
            if self._stop.wait(TICK_SECONDS):
                return


def start_singleton() -> WindowsUpdateRelayAgent:
    with _Singleton.lock:
        if _Singleton.instance is None:
            _Singleton.instance = WindowsUpdateRelayAgent()
        _Singleton.instance.start()
        return _Singleton.instance
