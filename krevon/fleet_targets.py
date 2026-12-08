"""Persistent list of player boxes the fleet monitor should always
watch.

The passive ``player_registry`` already tracks any IP that has hit
``/system/db/dump`` recently (sync requests). That covers most
boxes most of the time — but it has gaps:

- Boxes that haven't synced since the last master restart aren't
  in the registry yet.
- A box that's POWERED OFF (e.g. user travelling with the family
  laptop) doesn't appear at all, so its absence isn't visible.
- Stale entries get evicted after an hour of silence; a box that
  crashed an hour ago disappears from the page entirely instead
  of showing as "down".

The persistent target list fills those gaps: anything in here is
shown on the fleet page even when offline / between sync calls,
with state of "unreachable" so the operator can see it's down.

Schema
------
``runtime/fleet_targets.json``::

    {
      "targets": [
        {"name": "Player 1", "ip": "192.168.1.10"},
        {"name": "Player 2", "ip": "192.168.1.11"}
      ]
    }

``ip`` is required. ``name`` is optional — used as the friendly
label on the fleet page. Port is auto-discovered (the monitor
sweeps 7979-4250 looking for a responsive endpoint).

Why a separate file rather than main_config.json
------------------------------------------------
Same reasoning as auto_extend_config.json: portal-managed runtime
state belongs in its own file so we can hot-reload, validate, and
edit it from the UI without touching the user's hand-edited
deployment config.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from typing import Any, Dict, List

# The platform tag an operator can give a box on the Clients page (blank =
# not said). Windows and the Apple TV were missing (2026-12-06); the iPhone
# (Watch: the phone as a TV) since 2026-12-07.
PLATFORMS = ("", "mac", "linux", "windows", "tvos", "ios")

_log = logging.getLogger("Krevon.fleet_targets")

DEFAULT_TARGETS_PATH = "runtime/fleet_targets.json"

# Permissive IP / hostname regex. We reject obviously bogus values
# (empty, contains spaces, contains a path slash) but don't try to
# fully validate IPv4 — the polling step will fail cleanly on a
# truly bad value and the operator will see the error in the UI.
# Strict hostname/IPv4 character class. Anything that isn't
# alphanumeric, dot, or hyphen is rejected before we consider an
# operator-supplied "IP" usable. Notably this DOES include `:` —
# we strip a trailing `:PORT` first (operator-error tolerance), so
# what reaches this regex is just the host portion.
_VALID_HOSTNAME_CHARS = re.compile(r"^[A-Za-z0-9.\-]+$")


def _normalize_ip(raw: str) -> str:
    """Strip whitespace + an accidentally-appended ``:PORT`` suffix.

    Operators consistently type forms like ``192.168.1.60:7979`` into
    the persistent-target IP field even though fleet_monitor
    auto-discovers the port. Without this strip the saved IP carries
    the colon, fleet_monitor builds ``http://<ip>:7979:<sweep_port>/
    ...`` (double colon, invalid URL), and the box silently never
    polls. Auto-heal: split on the LAST colon and keep the host part
    iff what follows is a positive integer.
    """
    s = (raw or "").strip()
    if ":" in s:
        host, _, port_part = s.rpartition(":")
        if host and port_part.isdigit() and 1 <= int(port_part) <= 65535:
            s = host
    return s


def load(path: str = DEFAULT_TARGETS_PATH) -> List[Dict[str, str]]:
    """Return the list of target entries. Missing file → empty list.

    Each entry is normalized to {"ip": str, "name": str}.
    """
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        _log.warning("Could not read fleet targets %s: %s", path, e)
        return []

    if not isinstance(raw, dict):
        return []
    targets = raw.get("targets")
    if not isinstance(targets, list):
        return []

    out: List[Dict[str, str]] = []
    for entry in targets:
        if not isinstance(entry, dict):
            continue
        ip = entry.get("ip")
        if not isinstance(ip, str):
            continue
        ip = _normalize_ip(ip)
        if not ip or not _VALID_HOSTNAME_CHARS.match(ip):
            continue
        name = entry.get("name") or ""
        if not isinstance(name, str):
            name = ""
        # Optional metadata. Backward-compat — entries persisted before
        # the schema bump don't have these and load as empty strings.
        platform = entry.get("platform") or ""
        if not isinstance(platform, str) or platform not in PLATFORMS:
            platform = ""
        notes = entry.get("notes") or ""
        if not isinstance(notes, str):
            notes = ""
        out.append({
            "ip": ip.strip(),
            "name": name.strip(),
            "platform": platform,
            "notes": notes.strip(),
        })
    return out


def save(targets: List[Dict[str, str]], path: str = DEFAULT_TARGETS_PATH) -> List[Dict[str, str]]:
    """Persist the target list atomically. Returns the saved (validated) list.

    Validates each entry. Rejects (ValueError) any entry missing an
    ``ip`` field or with characters that obviously aren't valid in
    an IP/hostname. Deduplicates by IP — two entries with the same
    IP collapse into one (last-wins for the name field).
    """
    if not isinstance(targets, list):
        raise ValueError("targets must be a list")

    seen_ips: Dict[str, Dict[str, str]] = {}
    for i, entry in enumerate(targets):
        if not isinstance(entry, dict):
            raise ValueError(f"target #{i} is not an object")
        ip = entry.get("ip")
        if not isinstance(ip, str) or not ip.strip():
            raise ValueError(f"target #{i} missing 'ip'")
        # Auto-strip a trailing :PORT (operator-error tolerance —
        # forms in the wild paste the player's full URL host:port).
        ip = _normalize_ip(ip)
        if not ip or not _VALID_HOSTNAME_CHARS.match(ip):
            raise ValueError(
                f"target #{i} ip {entry.get('ip')!r} is not a valid "
                f"IPv4 address or hostname (allowed characters: A-Z, "
                f"a-z, 0-9, '.', '-'). Don't include ':' or a port — "
                f"fleet_monitor auto-discovers the player's port."
            )
        name = entry.get("name") or ""
        if not isinstance(name, str):
            raise ValueError(f"target #{i} name must be a string")
        platform = entry.get("platform") or ""
        if not isinstance(platform, str) or platform not in PLATFORMS:
            raise ValueError(f"target #{i} platform must be one of: "
                             + ", ".join(repr(p) for p in PLATFORMS))
        notes = entry.get("notes") or ""
        if not isinstance(notes, str):
            raise ValueError(f"target #{i} notes must be a string")
        seen_ips[ip] = {
            "ip": ip,
            "name": name.strip(),
            "platform": platform,
            "notes": notes.strip(),
        }

    cleaned = list(seen_ips.values())

    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        prefix=os.path.basename(path) + ".",
        suffix=".tmp",
        dir=os.path.dirname(path) or ".",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump({"targets": cleaned}, f, indent=2)
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise

    _log.info("fleet targets saved: %d entries", len(cleaned))
    return cleaned
