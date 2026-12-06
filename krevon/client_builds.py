"""The player builds that go with this server release (2026-11-30).

A household's players update only when their server has an update to give
them, and only to the builds their server release was made with: a player
is never offered a build its server does not know. So the client builds are
named here, in the server's own code — krevon/client_builds.json, written
when a server release is cut (tools/pin-client-builds.py) and covered by
that release's signature — and nowhere else. The server downloads exactly
these builds from Krevon's release site (krevon/mac_update_relay.py,
krevon/windows_update_relay.py). Newer player builds can also come between
server releases, from Krevon's signed player list
(krevon/player_channel.py, 2026-12-03): target() is what a server offers.

Linux TVs need no entry: they move to their server's own version
(krevon/player_update.py).

    {"format": 1,
     "mac":     {"version": "1.2.0", "build": 10200,
                 "manifest_sha256": "<SHA-256 of mac/1.2.0/manifest.json>"},
     "windows": {"version": "1.0.0", "number": 1856,
                 "manifest_sha256": "<SHA-256 of the signed manifest text>"}}

null for a platform means this release offers that platform nothing.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, Optional

PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "client_builds.json")

_VERSION_RE = re.compile(r"^\d{1,4}(?:\.\d{1,4}){1,3}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
# The field that orders builds of each platform.
_NUMBER_FIELD = {"mac": "build", "windows": "number"}


def _load(path: Optional[str] = None) -> Dict[str, Any]:
    try:
        with open(path or PATH, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) and raw.get("format") == 1 else {}


def check_entry(platform: str, entry: Any) -> Optional[Dict[str, Any]]:
    """The entry, normalised, or None when it is missing or not well formed."""
    field = _NUMBER_FIELD.get(platform)
    if field is None or not isinstance(entry, dict):
        return None
    version = entry.get("version")
    number = entry.get(field)
    sha = str(entry.get("manifest_sha256") or "").lower()
    if (not isinstance(version, str) or not _VERSION_RE.match(version)
            or not isinstance(number, int) or isinstance(number, bool) or number <= 0
            or not _SHA_RE.match(sha)):
        return None
    return {"version": version, field: number, "manifest_sha256": sha}


def pinned(platform: str, path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """The build of `platform` ("mac" or "windows") this server release
    offers its players, or None."""
    return check_entry(platform, _load(path).get(platform))


def target(platform: str, path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """The build of `platform` this server offers its players: the one its
    release names, or a newer one Krevon's signed player list names for a
    server of this version (krevon/player_channel.py), unless the owner
    switched that off. A list entry carries "issued"; a release's own
    build does not."""
    pin = pinned(platform, path)
    try:
        from krevon import player_channel
        newer = player_channel.entry(platform) if player_channel.follows() else None
    except Exception:  # noqa: BLE001 — the release's own build always stands
        newer = None
    field = _NUMBER_FIELD[platform]
    if newer and (pin is None or newer[field] > pin[field]):
        return newer
    return pin
