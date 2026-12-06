"""A Linux TV updates itself to its server's version (2026-11-30).

A Linux TV is a git checkout, updated with ``install/update.sh``, which
nothing ran but a person at the box (owner, 2026-11-30: "how can we make
updating work inside the app for windows and linux like we do for the mac
app?" — automatically at night, and from Settings on demand).

The version a TV updates to is its server's: the TVs run the same code as
the server, and a TV that is a version behind its server is what the
"player behind server" notes in the logs are about. The server says what
it runs at ``GET /version``: a release version ("1.2.0", tagged
``v1.2.0``) and the commit it was built from ("build"). A TV

  - takes the server's commit when the server knows it (a server built
    from a checkout, as the owner's own is) and this TV's repository has
    it after a fetch;
  - otherwise the server's release tag, for a release version;
  - and never goes backwards: only a commit or tag that comes after what
    this TV runs.

The update is ``install/update.sh <target>`` run as its own systemd unit
(``systemd-run --user``), so it survives the restart of the player it
ends with. At night (NIGHT_HOURS, local time) the agent does it by
itself, once a night, unless ``player_auto_update`` is false in
main_config.json; Settings → Software Update has "Update now".

What the agent found last is kept in runtime/player_update.json for the
Settings screen (the GUI process), which does not go to the network.

Linux TVs only: the Mac player updates through Sparkle; the Windows
player has its own updater.
"""
from __future__ import annotations

import datetime
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Dict, Optional, Tuple

from krevon.agent_supervisor import supervised

_log = logging.getLogger("Krevon.player_update")

STATE_PATH = os.path.join("runtime", "player_update.json")
LOG_PATH = os.path.join("runtime", "player_update.log")
NIGHT_HOURS = range(3, 5)        # 03:00–04:59, the TV's own clock
CHECK_EVERY = 15 * 60            # seconds between looks at the clock
UNIT = "krevon-update"
_SHA = re.compile(r"[0-9a-f]{7,40}")


def _repo_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _git(*args: str, timeout: float = 60.0) -> Tuple[int, str]:
    try:
        done = subprocess.run(["git", "-C", _repo_root(), *args],
                              capture_output=True, text=True, timeout=timeout)
        return done.returncode, (done.stdout or "").strip()
    except (OSError, subprocess.SubprocessError) as e:
        return 1, str(e)


def applies() -> bool:
    """Only a Linux TV that is a git checkout."""
    return (sys.platform.startswith("linux") and not getattr(sys, "frozen", False)
            and os.path.isdir(os.path.join(_repo_root(), ".git")))


def installed() -> str:
    code, out = _git("rev-parse", "HEAD")
    return out if code == 0 else ""


def server_version(master_url: str) -> Dict[str, str]:
    import requests
    r = requests.get(master_url.rstrip("/") + "/version", timeout=15)
    r.raise_for_status()
    data = r.json()
    return {"version": str(data.get("version") or ""), "build": str(data.get("build") or "")}


def _is_ancestor(older: str, newer: str) -> bool:
    return _git("merge-base", "--is-ancestor", older, newer)[0] == 0


def plan(server: Dict[str, str], fetch: bool = True) -> Dict[str, object]:
    """What this TV should update to: {"target", "describe"} with target
    None when it is up to date or cannot follow (and why in describe)."""
    mine = installed()
    if not mine:
        return {"target": None, "describe": "this TV is not a git checkout"}
    if fetch:
        code, out = _git("fetch", "--quiet", "--tags", "origin", timeout=180)
        if code != 0:
            return {"target": None, "describe": f"could not reach the code repository ({out[-120:]})"}
    version, build = server.get("version", ""), server.get("build", "").lower()
    if _SHA.fullmatch(build):
        code, sha = _git("rev-parse", "--verify", "--quiet", build + "^{commit}")
        if code == 0 and sha:
            if sha == mine:
                return {"target": None, "describe": "up to date with the server"}
            if _is_ancestor(mine, sha):
                return {"target": sha, "describe": f"the server's build {sha[:7]}"}
            return {"target": None, "describe": "this TV is newer than its server"}
    if version and "dev" not in version:
        tag = "v" + version
        code, sha = _git("rev-parse", "--verify", "--quiet", tag + "^{commit}")
        if code == 0 and sha:
            if sha == mine:
                return {"target": None, "describe": f"up to date with the server ({version})"}
            if _is_ancestor(mine, sha):
                return {"target": tag, "describe": f"Krevon {version}"}
            return {"target": None, "describe": "this TV is newer than its server"}
    return {"target": None, "describe": "the server's version is not in this TV's code repository"}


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
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(state, f)
        os.replace(tmp, STATE_PATH)
    except OSError as e:
        _log.info("update state not kept: %s", e)


def status() -> Dict[str, object]:
    """For Settings: installed commit, and what the last check found."""
    state = _read_state()
    mine = installed()
    state["installed"] = mine[:7]
    target = str(state.get("available") or "")
    if target and mine and (mine == target or (_SHA.fullmatch(target) and mine.startswith(target))):
        # Installed since the last check (the check after the restart
        # will say so too): nothing to offer.
        state["available"] = None
        state["describe"] = "up to date with the server"
    return state


def start(target: str) -> Tuple[bool, str]:
    """Run install/update.sh <target> as a unit of its own, so it outlives
    the player's restart at its end. (ok, message)."""
    if not _SHA.fullmatch(target) and not re.fullmatch(r"v[0-9][0-9A-Za-z.+-]*", target):
        return False, "not a version this TV can update to"
    script = os.path.join(_repo_root(), "install", "update.sh")
    log_path = os.path.join(_repo_root(), LOG_PATH)
    if shutil.which("systemd-run"):
        cmd = ["systemd-run", "--user", "--collect", f"--unit={UNIT}",
               "--description=Krevon update", "bash", "-c", f'exec bash "$0" "$1" >> "$2" 2>&1', script, target, log_path]
    else:
        cmd = ["setsid", "bash", "-c", f'exec bash "$0" "$1" >> "$2" 2>&1', script, target, log_path]
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=30,
                              cwd=_repo_root())
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"could not start the update: {e}"
    if done.returncode != 0:
        why = (done.stderr or done.stdout or "").strip().splitlines()
        return False, f"could not start the update: {why[-1] if why else done.returncode}"
    _write_state(started=time.time(), started_target=target)
    _log.info("updating this TV to %s (install/update.sh, log in %s)", target, LOG_PATH)
    return True, "Updating — Krevon restarts when it is done"


def check(master_url: str) -> Dict[str, object]:
    """Ask the server, work out the plan, keep it for Settings."""
    try:
        server = server_version(master_url)
    except Exception as e:  # noqa: BLE001
        result = {"target": None, "describe": f"could not ask the server ({e})"}
        server = {}
    else:
        result = plan(server)
    _write_state(checked=time.time(), server_version=server.get("version", ""),
                 server_build=server.get("build", "")[:7],
                 available=result["target"], describe=result["describe"])
    return result


def auto_enabled() -> bool:
    """``player_auto_update`` in main_config.json, read fresh (Settings
    changes it while the player runs). On unless set to false."""
    try:
        with open(os.path.join("confs", "main_config.json"), encoding="utf-8") as f:
            return json.load(f).get("player_auto_update", True) is not False
    except (OSError, ValueError, AttributeError):
        return True


class UpdateAgent:
    """Checks at night and updates when the server is ahead."""

    _instance: Optional["UpdateAgent"] = None
    _lock = threading.Lock()

    def __init__(self, master_url: str, auto: Optional[bool] = None):
        self._master_url = master_url
        self._auto = auto              # None: read main_config.json each night
        self._stop = threading.Event()
        self._done_night: Optional[datetime.date] = None

    @classmethod
    def start_singleton(cls, conf: dict) -> Optional["UpdateAgent"]:
        if not applies() or conf.get("role") != "player" or not conf.get("master_url"):
            return None
        with cls._lock:
            if cls._instance is not None:
                return cls._instance
            inst = cls(conf["master_url"])
            threading.Thread(target=supervised(inst._run, "player_update", inst),
                             name="Krevon-UpdateAgent", daemon=True).start()
            cls._instance = inst
            _log.info("update agent started: %s", "updates at night" if auto_enabled()
                      else "automatic updates off (player_auto_update)")
            return inst

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        # A first look shortly after start, so Settings can say where this
        # TV stands; then the clock every CHECK_EVERY.
        if self._stop.wait(120):
            return
        check(self._master_url)
        while not self._stop.wait(CHECK_EVERY):
            self._tick(datetime.datetime.now())

    def _tick(self, now: datetime.datetime) -> None:
        if now.hour not in NIGHT_HOURS:
            return
        tonight = now.date()
        if self._done_night == tonight:
            return
        self._done_night = tonight
        result = check(self._master_url)
        auto = auto_enabled() if self._auto is None else self._auto
        if result["target"] and auto:
            ok, message = start(str(result["target"]))
            if not ok:
                _log.info("night update not started: %s", message)
