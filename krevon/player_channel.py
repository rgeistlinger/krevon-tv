"""Newer player builds between server releases (2026-12-03).

A household's Macs and Windows TVs update only from their own server, and
each server release names the player builds it came with
(krevon/client_builds.py). On its own that makes a player-only fix wait for
a server release that every household then has to install (2026-12-03:
a player-only fix that works with the current or previous server version
should be able to ship without a server update).

So Krevon's release site also carries one small signed list of the newest
player builds and the oldest server version each one works with:

    <RELEASE_URL>/players/channel.json
        {"channel": "<json text>", "signature": "<base64 DER>"}

    the text: {"product": "krevon-player-channel", "format": 1,
               "issued": "2026-12-03T21:00:00Z",
               "mac":     {"version", "build", "manifest_sha256", "min_server"} | null,
               "windows": {"version", "number", "manifest_sha256", "min_server"} | null}

The signature is Krevon's release key (krevon/release_signature.py), the
one that signs every release; the entries are checked like the ones in
client_builds.json, so the relays download a channel build exactly as they
do a pinned one, against its manifest's SHA-256.

A server follows the list (the portal's "Newer player fixes", on unless
switched off) and offers its players the channel's build when:

  * the list is signed with the release key,
  * it is no older than the newest list this server has already seen
    ("issued"), so an old list can't be played back to hold a fix back,
  * this server's own version is at least the entry's "min_server", and
  * the build is newer than the one this server release names.

Otherwise the release's own build stands. The server itself never updates
this way: only what it offers its players changes.
"""
from __future__ import annotations

import base64
import http.client
import json
import logging
import os
import re
import threading
import time
import urllib.error
from typing import Any, Dict, Optional

from krevon import client_builds

_log = logging.getLogger("Krevon.player_channel")

PRODUCT = "krevon-player-channel"
SITE_PATH = "players/channel.json"
MAX_BYTES = 64 * 1024
# The relays both refresh before their daily check; one fetch serves both.
REFETCH_AFTER_SECONDS = 3600
CACHE_NAME = "player-channel.json"

_ISSUED_RE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
_lock = threading.Lock()
_last_fetch = {"at": 0.0}


class ChannelError(Exception):
    """The list could not be fetched or is not one to trust; said in the
    log at info and the release's own builds stand."""


def _updates_dir() -> str:
    from krevon import mac_update_relay
    return mac_update_relay.UPDATES_DIR


def cache_path() -> str:
    return os.path.join(_updates_dir(), CACHE_NAME)


def _version_tuple(v: str) -> tuple:
    """1.0.0.dev0 -> (1, 0, 0): the release a build belongs to."""
    out = []
    for part in str(v or "").split("."):
        if not part.isdigit():
            break
        out.append(int(part))
    return tuple(out)


def server_version() -> str:
    from krevon import __version__
    return __version__


def read(data: bytes) -> Dict[str, Any]:
    """A signed list, checked: the release key's signature over the text,
    the product and the issue time. ChannelError otherwise. Entries are
    checked one by one in entry()."""
    from krevon import release_signature
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ChannelError("the player list is not JSON") from None
    if not isinstance(raw, dict) or not isinstance(raw.get("channel"), str) \
            or not isinstance(raw.get("signature"), str):
        raise ChannelError("the player list has no text and signature")
    text = raw["channel"]
    try:
        base64.b64decode(raw["signature"], validate=True)
        signed = release_signature.verify_with_release_key(text.encode("utf-8"), raw["signature"])
    except Exception:  # noqa: BLE001 — any failure is "not signed"
        signed = False
    if not signed:
        raise ChannelError("the player list is not signed with Krevon's release key")
    try:
        c = json.loads(text)
    except ValueError:
        raise ChannelError("the player list's text is not JSON") from None
    if not isinstance(c, dict) or c.get("product") != PRODUCT or c.get("format") != 1:
        raise ChannelError("not a Krevon player list")
    if not isinstance(c.get("issued"), str) or not _ISSUED_RE.match(c["issued"]):
        raise ChannelError("the player list has no issue time")
    return {"channel": c, "raw": raw}


def _cached() -> Optional[Dict[str, Any]]:
    """The newest list this server accepted, checked again (the file is
    on disk, the trust is in the signature)."""
    try:
        with open(cache_path(), "rb") as f:
            return read(f.read(MAX_BYTES + 1))
    except (OSError, ChannelError):
        return None


def _store(doc: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(cache_path()), exist_ok=True)
    tmp = cache_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(doc["raw"], f)
    os.replace(tmp, cache_path())


def refresh(location: str, *, force: bool = False, now: Optional[float] = None) -> str:
    """Fetch the list from the release site and keep it if it is signed and
    no older than the one held. Returns what happened, for the log;
    ChannelError when the site has no list or a bad one."""
    now = time.time() if now is None else now
    with _lock:
        if not force and now - _last_fetch["at"] < REFETCH_AFTER_SECONDS:
            return "fetched within the hour"
        _last_fetch["at"] = now
        from krevon import mac_update_relay as _mac
        url = f"{location}/{SITE_PATH}"
        try:
            with _mac._open(url) as resp:
                data = resp.read(MAX_BYTES + 1)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return "the release site has no player list"
            raise ChannelError(f"the release site did not answer ({_mac._reason(e)})") from None
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
            raise ChannelError(f"the release site did not answer ({_mac._reason(e)})") from None
        if len(data) > MAX_BYTES:
            raise ChannelError("the player list is too large")
        doc = read(data)
        held = _cached()
        if held and doc["channel"]["issued"] < held["channel"]["issued"]:
            raise ChannelError(f"the release site's player list ({doc['channel']['issued']}) is older "
                               f"than the one this server has ({held['channel']['issued']}); kept that one")
        if held and held["raw"] == doc["raw"]:
            return "unchanged"
        _store(doc)
        _log.info("player list from the release site (issued %s) kept", doc["channel"]["issued"])
        return "updated"


def follows() -> bool:
    """The portal's "Newer player fixes" switch (main_config.json
    mac_updates.channel / windows_updates.channel; on unless off)."""
    from krevon import mac_update_relay as _mac
    cfg = _mac._main_config()
    for key in ("mac_updates", "windows_updates"):
        block = cfg.get(key)
        if isinstance(block, dict) and block.get("channel") is False:
            return False
    return True


def entry(platform: str) -> Optional[Dict[str, Any]]:
    """The list's build for `platform` that this server may offer, or None:
    signed list held, well formed, and made for a server this old or
    older."""
    doc = _cached()
    if not doc:
        return None
    raw = doc["channel"].get(platform)
    e = client_builds.check_entry(platform, raw)
    if e is None:
        return None
    min_server = raw.get("min_server")
    if not isinstance(min_server, str) or not _version_tuple(min_server):
        return None
    if _version_tuple(server_version()) < _version_tuple(min_server):
        return None
    e["min_server"] = min_server
    e["issued"] = doc["channel"]["issued"]
    return e


def status() -> Dict[str, Any]:
    doc = _cached()
    return {"follow": follows(),
            "issued": doc["channel"]["issued"] if doc else None}
