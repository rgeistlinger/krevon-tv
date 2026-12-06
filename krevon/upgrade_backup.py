"""A restore point the first time a new version starts.

Krevon changes its database as it upgrades (new columns are added on first
use, in many places), and there is no "downgrade". So the first start of a
different version takes a backup of the database as the old version left
it — labelled preUpgrade, kept in its own retention pool, restorable from
the Backups page like any other.

The version last seen is remembered in runtime/last_version.json. A fresh
install (no database yet) or the first run with this feature just records
the version.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Optional

_log = logging.getLogger("Krevon.upgrade_backup")

MARKER_PATH = os.path.join("runtime", "last_version.json")


def _read_last(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8") as f:
            value = json.load(f).get("version")
        return str(value) if value else None
    except (OSError, ValueError, AttributeError):
        return None


def _write_last(path: str, version: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump({"version": version}, f)
    os.replace(tmp, path)


def snapshot_if_version_changed(marker_path: str = MARKER_PATH,
                                current: Optional[str] = None,
                                create_backup=None) -> Optional[str]:
    """Back the database up if this is the first start of a new version.
    Returns the backup's file name, or None when no backup was taken.
    Never raises — a failed backup must not stop the server starting."""
    try:
        if current is None:
            from krevon import __version__ as current
        previous = _read_last(marker_path)
        if previous == current:
            return None
        made = None
        if previous is not None:
            if create_backup is None:
                from krevon.backup_manager import create_backup
            try:
                entry = create_backup(label="preUpgrade", is_auto=True)
                made = getattr(entry, "filename", None) or str(entry)
                _log.info("version changed %s → %s: database backed up as %s",
                          previous, current, made)
            except FileNotFoundError:
                pass                      # no database yet — nothing to keep
        _write_last(marker_path, current)
        return made
    except Exception as e:  # noqa: BLE001
        _log.info("pre-upgrade backup skipped: %s", e)
        return None
