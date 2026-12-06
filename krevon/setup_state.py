"""First-run setup state.

Determines whether the player needs to enter setup mode (no
configuration yet, or configuration exists but the wizard hasn't
marked it complete). Setup mode disables tuner / station-loading
behavior and gates the API server to expose ONLY the setup endpoints
+ the static wizard page. The wizard collects fields, POSTs to
/system/setup/save, which writes main_config.json with the
``setup_complete: true`` marker and exits the process so the
supervisor (systemd / launchd) restarts cleanly into normal mode.

Strict-on-marker (decision 5 of the First-Run Wizard project,
2026-04-28): a partial config is still in setup mode unless the
marker is present. If a manually-edited config has all the right
fields but lacks the marker, we boot into setup mode (and the
wizard pre-fills from existing values so the user can confirm).

Setup token (decision 2): on a fresh box, anyone on the LAN could
race to be the one who hits /system/setup/save first. To prevent
that we generate a 6-digit code at boot and require it as the
``X-Krevon-Setup-Token`` header on the save request. The token is
shown on the TV-side wizard (QML) and printed to the systemd
journal so an admin with shell access can also retrieve it. Mac
players don't enforce the token (the SwiftUI wizard runs locally
on the GUI) — the platform-specific save endpoint decides.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import threading
from typing import Optional

_log = logging.getLogger("Krevon.setup_state")

CONFIG_PATH = os.path.join("confs", "main_config.json")
MARKER_KEY = "setup_complete"

# Inter-process marker the API subprocess writes after a successful
# /system/setup/save; the player's main loop polls for it via QTimer
# and exits when present. Lives under runtime/ so it's namespaced to
# this Krevon install — two Krevon instances in different repo dirs on
# the same host can't cross-fire restarts (which `/tmp/...` would
# allow).
RESTART_MARKER_PATH = os.path.join("runtime", "setup-restart-pending")

# Process-lifetime token cache, guarded by a lock so two concurrent
# requests racing /system/setup/token + /system/setup/save can't both
# observe `_token is None` and produce different values.
_token: str | None = None
_token_lock = threading.Lock()

# Auto-migration is a one-shot: the first request that hits
# is_setup_required() per process flips this and skips the read+write
# from then on. Without it, the setup-mode middleware (which calls
# is_setup_required on every request) re-stats and re-parses the
# config file on every HTTP request.
_migrated_once = False
_migration_lock = threading.Lock()


def _looks_configured(raw: dict) -> bool:
    """Heuristic: does this config have enough fields to suggest the
    user has previously completed setup (just on an older build that
    didn't write the marker)? Used by the auto-migration path.

    Players need at minimum a master_url to be useful, OR the role
    must explicitly be set (a master, or a standalone). If neither
    is present the config is empty/stub and setup is genuinely needed.
    """
    if not isinstance(raw, dict):
        return False
    if (raw.get("master_url") or "").strip():
        return True
    if (raw.get("role") or "").strip() in ("master", "player", "standalone"):
        return True
    return False


def _maybe_auto_migrate() -> None:
    """One-time migration: if config exists, looks configured, and
    just lacks the setup_complete marker, write the marker so we
    don't kick a deployed rig into setup mode after upgrade. Runs
    at most once per process — the `_migrated_once` flag short-
    circuits subsequent calls so the setup-mode middleware
    (which calls is_setup_required on every HTTP request) doesn't
    re-stat/re-parse the file every time.
    """
    global _migrated_once
    if _migrated_once:
        return
    with _migration_lock:
        if _migrated_once:
            return
        try:
            if not os.path.isfile(CONFIG_PATH):
                return
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                return
            if raw.get(MARKER_KEY):
                return
            if not _looks_configured(raw):
                return
            raw[MARKER_KEY] = True
            tmp = CONFIG_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                json.dump(raw, f, indent=2, sort_keys=True)
            os.replace(tmp, CONFIG_PATH)
            _log.info(
                "auto-migrated existing main_config.json → added setup_complete marker"
            )
        except (OSError, ValueError) as e:
            _log.warning("setup_complete auto-migration failed: %s", e)
        finally:
            _migrated_once = True


# mtime-cached result so the auth + setup-mode middlewares don't
# stat+open+parse main_config.json on every single HTTP request.
_setup_required_cache: Optional[bool] = None
_setup_required_mtime: float = 0.0


def is_setup_required() -> bool:
    """True iff the player should boot in setup mode.

    Strict-on-marker (decision 5) but back-compat-friendly: an
    existing config that "looks configured" (has master_url or
    explicit role) but predates the marker gets the marker written
    automatically so deployed rigs don't get kicked into the wizard
    on upgrade.

    Cached on file mtime — re-parses only when main_config.json
    changes on disk. The previous uncached version was hit twice
    per request (setup_mode_gate + auth_gate) producing 2-4 stat()
    calls per static asset.
    """
    global _setup_required_cache, _setup_required_mtime
    try:
        try:
            mtime = os.path.getmtime(CONFIG_PATH)
        except OSError:
            mtime = 0.0
        if _setup_required_cache is not None and mtime == _setup_required_mtime:
            return _setup_required_cache

        if not os.path.isfile(CONFIG_PATH):
            _setup_required_cache = True
            _setup_required_mtime = mtime
            return True
        # Auto-migrate first so the read below sees the marker if
        # this is an existing-rig upgrade.
        _maybe_auto_migrate()
        # Refresh mtime after the maybe-migration so the cached value
        # tracks the post-migration state.
        try:
            mtime = os.path.getmtime(CONFIG_PATH)
        except OSError:
            pass
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            _setup_required_cache = True
            _setup_required_mtime = mtime
            return True
        result = not bool(raw.get(MARKER_KEY))
        _setup_required_cache = result
        _setup_required_mtime = mtime
        return result
    except (OSError, ValueError) as e:
        _log.warning("setup_required check failed (%s) — assuming setup needed", e)
        return True


def config_error() -> Optional[str]:
    """Why main_config.json can't be used, or None when it is fine or
    simply not there yet.

    A file that EXISTS but can't be parsed (a typo after a hand edit) is
    not "no configuration": the wizard must not run over it. Before
    2026-11-28 a parse error put the server in setup mode and saving the
    wizard replaced the whole file with just the wizard's fields."""
    if not os.path.isfile(CONFIG_PATH):
        return None
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except ValueError as e:
        return f"{CONFIG_PATH} is not valid JSON: {e}"
    except OSError as e:
        return f"{CONFIG_PATH} can't be read: {e}"
    if not isinstance(raw, dict):
        return f"{CONFIG_PATH} must contain a JSON object"
    return None


# The player makes the token and its API server checks it. On Linux the
# server is forked from the player and inherits the token; on Windows it
# is spawned as a fresh process, which would make a token of its own that
# no screen ever shows, so every save was refused (Windows player,
# 2026-11-29). The player hands it over through the environment, as
# request_trust does with the webview token.
SETUP_TOKEN_ENV = "KREVON_SETUP_TOKEN"


def current_token() -> str:
    """Return the 6-digit setup token, generating it once per process.

    The token is cryptographically random and won't collide across
    boots (so a fresh boot invalidates a stale wizard tab). A process
    started by the player takes the player's token from the environment.
    """
    global _token
    if _token is not None:
        return _token
    with _token_lock:
        if _token is not None:
            return _token
        handed = (os.environ.get(SETUP_TOKEN_ENV) or "").strip()
        if len(handed) == 6 and handed.isdigit():
            _token = handed
            return _token
        # 6 decimal digits, zero-padded. Plenty of entropy when paired
        # with the requirement that the requester also see the TV.
        _token = f"{secrets.randbelow(1_000_000):06d}"
        os.environ[SETUP_TOKEN_ENV] = _token
        _log.info("=" * 60)
        _log.info("Krevon SETUP MODE — token: %s", _token)
        from krevon import listen_port
        _log.info("Visit http://<this-host>:%d/static/setup.html to configure",
                  listen_port.port())
        _log.info("=" * 60)
        # Also to stdout so a journalctl-less console install can see it.
        try:
            print(f"\n[Krevon SETUP] One-time setup token: {_token}", flush=True)
        except Exception:
            pass
        return _token


def verify_token(provided: str | None) -> bool:
    """Constant-time compare against the live token. Empty / None
    fails. Returns True iff caller knows the current token."""
    if not provided:
        return False
    return secrets.compare_digest(str(provided), current_token())
