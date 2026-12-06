"""The Windows player updates itself from its server (2026-11-30: "how can
we make updating work inside the app for windows and linux like we do for
the mac app?" — automatically at night; Windows needs administrator
rights, so through an updater set up at install).

The server offers the newest Windows build as /updates/windows/latest.json
(krevon/server/server.py): a manifest — product, version, build number,
installer file name, size, SHA-256 — and its signature by Krevon's release
key. This TV

  1. reads the offer and checks the signature (krevon/release_signature.py,
     the public key shipped with the player) — a build number higher than
     its own is an update;
  2. downloads the installer from its server into
     %ProgramData%\\Krevon\\updates and checks size and SHA-256;
  3. writes the signed offer beside it (pending.json), starts the
     "Krevon Player Update" task and asks the player to close.

The task (set up by the installer, packaging/register-tasks.ps1) runs
packaging/apply-update.ps1 as SYSTEM: it checks the signature and the
checksum again with the key in Program Files — the download folder is the
user's, the decision is not — waits for the player to close, runs the
installer silently, and starts the player again in the signed-in user's
session ("Krevon Player Start" task).

At night (03:00–05:00) the agent does this by itself, once a night, unless
``player_auto_update`` is false; Settings → Software Update has Update now.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import logging
import os
import subprocess
import sys
import threading
import time
from typing import Dict, Optional, Tuple

from krevon.agent_supervisor import supervised

_log = logging.getLogger("Krevon.windows_update")

PRODUCT = "krevon-windows-player"
STATE_PATH = os.path.join("runtime", "windows_update.json")
UPDATE_TASK = "Krevon Player Update"
NIGHT_HOURS = range(3, 5)
CHECK_EVERY = 15 * 60


def stage_dir() -> str:
    return os.path.join(os.environ.get("PROGRAMDATA") or r"C:\ProgramData", "Krevon", "updates")


def applies() -> bool:
    """The packaged Windows player only."""
    return sys.platform == "win32" and bool(getattr(sys, "frozen", False))


def build_info() -> Dict[str, object]:
    """This build: {"version", "number", "build"} from
    krevon/windows_build.json, written when the build is made."""
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    try:
        with open(os.path.join(base, "krevon", "windows_build.json"), encoding="utf-8") as f:
            data = json.load(f)
        return {"version": str(data.get("version") or "?"), "number": int(data.get("number") or 0),
                "build": str(data.get("build") or "")}
    except (OSError, ValueError, TypeError):
        from krevon import __version__
        return {"version": __version__, "number": 0, "build": ""}


def tidy_stage(folder: Optional[str] = None) -> int:
    """Remove a staged update that is installed now (or older), as the
    user: the updater runs as SYSTEM and no longer deletes in this
    user-writable folder (release review 2026-12-04). Returns files gone."""
    folder = folder or stage_dir()
    pending = os.path.join(folder, "pending.json")
    if not os.path.isfile(pending):
        return 0
    try:
        with open(pending, encoding="utf-8") as f:
            number = int(json.loads(json.load(f)["manifest"]).get("number") or 0)
    except (OSError, ValueError, TypeError, KeyError):
        number = 0
    if number > int(build_info()["number"]):
        return 0                    # not installed yet: leave it for the updater
    gone = 0
    for name in os.listdir(folder):
        if name == "pending.json" or name.endswith((".exe", ".exe.part")):
            try:
                os.remove(os.path.join(folder, name))
                gone += 1
            except OSError:
                pass
    if gone:
        _log.info("update: cleared %d file(s) of an installed update", gone)
    return gone


def read_offer(raw: Dict[str, object]) -> Dict[str, object]:
    """The manifest of a signed offer; ValueError when the signature, the
    product or the fields are not right."""
    from krevon import release_signature
    text = raw.get("manifest") if isinstance(raw, dict) else None
    signature = raw.get("signature") if isinstance(raw, dict) else None
    if not isinstance(text, str) or not isinstance(signature, str):
        raise ValueError("the offer is not a signed manifest")
    if not release_signature.verify_with_release_key(text.encode("utf-8"), signature):
        raise ValueError("the offer's signature is not Krevon's")
    manifest = json.loads(text)
    if manifest.get("product") != PRODUCT:
        raise ValueError("the offer is not for the Windows player")
    name = str(manifest.get("file") or "")
    if (not name.endswith(".exe") or "/" in name or "\\" in name or ".." in name
            or len(str(manifest.get("sha256") or "")) != 64 or int(manifest.get("size") or 0) <= 0
            or int(manifest.get("number") or 0) <= 0):
        raise ValueError("the offer's manifest is incomplete")
    return manifest


def _get(master_url: str, path: str, **kw):
    import requests
    return requests.get(master_url.rstrip("/") + path, timeout=kw.pop("timeout", 30), **kw)


def _read_state() -> Dict[str, object]:
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(**fields) -> None:
    state = _read_state()
    state.update(fields)
    try:
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(tmp, STATE_PATH)
    except OSError as e:
        _log.info("update state not kept: %s", e)


def check(master_url: str) -> Dict[str, object]:
    """Ask the server; keep what it offers for Settings.
    {"available": manifest or None, "describe": str}."""
    mine = build_info()
    try:
        r = _get(master_url, "/updates/windows/latest.json")
        if r.status_code == 404:
            result = {"available": None, "describe": "the server offers no Windows update"}
        else:
            r.raise_for_status()
            manifest = read_offer(r.json())
            if int(manifest["number"]) > int(mine["number"]):
                result = {"available": manifest,
                          "describe": f"Krevon {manifest.get('version')} (build {manifest['number']})"}
            else:
                result = {"available": None, "describe": "up to date with the server"}
    except Exception as e:  # noqa: BLE001
        result = {"available": None, "describe": f"could not check ({e})"}
    _write_state(checked=time.time(), available=result["available"], describe=result["describe"])
    return result


def status() -> Dict[str, object]:
    state = _read_state()
    mine = build_info()
    state["installed"] = mine
    offer = state.get("available")
    if isinstance(offer, dict) and int(offer.get("number") or 0) <= int(mine["number"]):
        state["available"] = None
        state["describe"] = "up to date with the server"
    return state


def download(master_url: str) -> Tuple[Optional[str], str]:
    """Fetch the offer again (signed), then the installer into the stage
    folder, checked. (path or None, message)."""
    r = _get(master_url, "/updates/windows/latest.json")
    r.raise_for_status()
    raw = r.json()
    manifest = read_offer(raw)
    if int(manifest["number"]) <= int(build_info()["number"]):
        return None, "already up to date"
    folder = stage_dir()
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, manifest["file"])
    part = path + ".part"
    sha = hashlib.sha256()
    size = 0
    with _get(master_url, "/updates/windows/" + manifest["file"], stream=True, timeout=120) as resp:
        resp.raise_for_status()
        with open(part, "wb") as out:
            for chunk in resp.iter_content(chunk_size=1 << 20):
                if chunk:
                    out.write(chunk)
                    sha.update(chunk)
                    size += len(chunk)
    if size != int(manifest["size"]) or sha.hexdigest() != manifest["sha256"]:
        os.remove(part)
        return None, "the download is not the file the server's offer names"
    os.replace(part, path)
    with open(os.path.join(folder, "pending.json"), "w", encoding="utf-8") as f:
        json.dump({"manifest": raw["manifest"], "signature": raw["signature"]}, f)
    return path, f"downloaded {manifest['file']}"


def start_install() -> Tuple[bool, str]:
    """Start the updater task (it waits for the player to close)."""
    try:
        done = subprocess.run(["schtasks", "/Run", "/TN", UPDATE_TASK],
                              capture_output=True, text=True, timeout=30,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"could not start the updater: {e}"
    if done.returncode != 0:
        why = (done.stderr or done.stdout or "").strip().splitlines()
        return False, f"could not start the updater: {why[-1] if why else done.returncode}"
    return True, "Updating — Krevon closes and starts again"


# One update at a time: the night tick and Settings → Update now would
# otherwise both write the same .part file.
_update_lock = threading.Lock()


def update_now(master_url: str, close_player) -> Tuple[bool, str]:
    """Download, verify, start the updater, close the player."""
    if not _update_lock.acquire(blocking=False):
        return False, "an update is already under way"
    try:
        try:
            path, message = download(master_url)
        except Exception as e:  # noqa: BLE001
            return False, f"download failed: {e}"
        if not path:
            return False, message
        ok, message = start_install()
        if ok:
            _log.info("updating this TV: %s", os.path.basename(path))
            _write_state(started=time.time())
            close_player()
        return ok, message
    finally:
        _update_lock.release()


class UpdateAgent:
    """Checks soon after start, and updates at night when the server
    offers a newer build."""

    _instance: Optional["UpdateAgent"] = None
    _lock = threading.Lock()

    def __init__(self, master_url: str, close_player):
        self._master_url = master_url
        self._close_player = close_player
        self._stop = threading.Event()
        self._done_night: Optional[datetime.date] = None

    @classmethod
    def start_singleton(cls, conf: dict, close_player) -> Optional["UpdateAgent"]:
        if not applies() or conf.get("role") != "player" or not conf.get("master_url"):
            return None
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls(conf["master_url"], close_player)
                threading.Thread(target=supervised(cls._instance._run, "windows_update", cls._instance),
                                 name="Krevon-WindowsUpdate", daemon=True).start()
                _log.info("update agent started (build %s)", build_info()["number"])
            return cls._instance

    def update_now(self) -> Tuple[bool, str]:
        return update_now(self._master_url, self._close_player)

    def _run(self) -> None:
        try:
            tidy_stage()
        except OSError as e:
            _log.info("update: could not clear the stage folder: %s", e)
        if self._stop.wait(120):
            return
        check(self._master_url)
        while not self._stop.wait(CHECK_EVERY):
            self._tick(datetime.datetime.now())

    def _tick(self, now: datetime.datetime) -> None:
        from krevon import player_update
        if now.hour not in NIGHT_HOURS or self._done_night == now.date():
            return
        self._done_night = now.date()
        result = check(self._master_url)
        if result["available"] and player_update.auto_enabled():
            ok, message = self.update_now()
            if not ok:
                _log.info("night update not done: %s", message)
