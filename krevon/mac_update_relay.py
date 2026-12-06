"""Mac player updates, relayed by this server (decision 2026-11-28).

A Mac player only ever talks to its own Krevon server, as the Linux TVs
do. Its updater (Sparkle) reads ``<server>/updates/appcast.xml`` and
downloads the update from the same server. This module decides what that
feed offers, and, when the server is set to relay, fetches new Mac
versions from Krevon's release site so the household's Macs get them
from home — also on a network with no internet, once the file is here.

Which Mac build: the one this server release names (krevon/client_builds.py,
2026-11-30), or a newer one Krevon's signed player list names for a server
of this version (krevon/player_channel.py, 2026-12-03). Macs update only
when their server has an update to give them; after a server is rolled
back the feed offers what fits that version again.

Two sources (``mac_updates.source`` in main_config.json):

  relay   The server downloads the named build from the release location
          (``RELEASE_URL`` in install/release-source.conf, the same
          setting the server's own releases use; empty = no site yet, and
          then nothing is ever fetched) into
          ``runtime/updates/relay/<version>/`` — its manifest must have
          the SHA-256 the server release names, and every file the size
          and SHA-256 its manifest names — and builds the feed from it.
          Once a day at most, and on demand from the portal. The named
          build and one other are kept, older ones removed.
  local   The feed is the appcast.xml someone put in ``runtime/updates/``
          by hand (the maintainer's own release.sh does that for his
          personal builds). Nothing is downloaded.
  auto    (the default) local when such a hand-placed appcast.xml exists,
          relay otherwise — so a server whose owner deploys his own
          builds keeps offering exactly those, and never a public build
          over them, without a setting changed first.

``mac_updates.relay: false`` stops all downloading (what is already held
is still offered). Failures are one INFO line and the next try is a day
later; with no location set, before setup is finished, or on a player,
the relay is silent.

Release site layout (made by the Mac repo's installer/release.sh):
    <RELEASE_URL>/mac/<version>/manifest.json  each release's manifest
    <RELEASE_URL>/mac/<version>/<file>         and its files

Signed feeds (2026-12-04). The Mac player accepts only a feed signed with
Krevon's Sparkle key (SURequireSignedFeed), and this server has no key. So
each release brings its own feed per build (manifest feed_file, its size
and SHA-256), written and signed by the release tool with enclosure URLs
"relay/<version>/<file>" — the very addresses this server serves. The
relay downloads and checks it like the other files and serves it byte for
byte. "Nothing to offer" is a feed signed once (_EMPTY_APPCAST). A release
from before has no feed; its feed is built here, unsigned, as before.

Two Mac builds (2026-12-02: the player ships as an Apple silicon and an
Intel download, no longer one universal app). The manifest's top-level
update_* / installer_* fields are the Apple silicon build, as a server
from before reads them, with "update_arch": "arm64"; the Intel build's
files are under "intel". A manifest without update_arch is a universal
build (every release before the split). Each Mac reads its own feed:
    appcast.xml        Apple silicon builds — and every universal build
                       installed before the split, on either kind of Mac.
                       Its item says sparkle:hardwareRequirements arm64,
                       so an Intel Mac on an old universal build never
                       installs an Apple-silicon-only update.
    appcast-intel.xml  Intel builds. A universal release is offered here
                       too (it runs on Intel); an Apple-silicon-only
                       release with no Intel build, never.
A server from before the split never sees a split release: it fetches
only the build its own release names (by its manifest's SHA-256). A
hand-placed appcast-intel.xml is served as it is by any server.
"""
from __future__ import annotations

import datetime
import email.utils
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
import urllib.request
from typing import Any, Callable, Dict, List, Optional
from xml.sax.saxutils import escape, quoteattr

from krevon.agent_supervisor import supervised

_log = logging.getLogger("Krevon.mac_update_relay")

UPDATES_DIR = os.path.join("runtime", "updates")
RELAY_DIRNAME = "relay"
# Shipped with the code, not in the data folder: on the Mac and Windows
# server apps the two differ, and a folder-relative path read nothing, so
# those servers offered their TVs no updates and never heard of a new
# Krevon (2026-12-05, Windows 11 ARM).
from krevon.media_path import code_dir as _code_dir
RELEASE_CONF = os.path.join(_code_dir(), "install", "release-source.conf")

CHECK_EVERY_SECONDS = 24 * 3600
STARTUP_DELAY_SECONDS = 600
TICK_SECONDS = 3600
KEEP_VERSIONS = 2
TIMEOUT_SECONDS = 30
MAX_MANIFEST_BYTES = 64 * 1024
MAX_FILE_BYTES = 2 * 1024 ** 3
_CHUNK = 1024 * 1024

_VERSION_RE = re.compile(r"^\d{1,4}(?:\.\d{1,4}){1,3}$")
_FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_SIG_RE = re.compile(r"^[A-Za-z0-9+/]{40,200}={0,2}$")
_MACOS_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){0,2}$")

# One check at a time: the daily one and a "Check now" from the portal
# must never download the same file twice side by side.
_check_lock = threading.Lock()


class RelayError(Exception):
    """A check that could not finish; the message is the INFO line."""


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def _main_config() -> dict:
    try:
        from krevon.station_io import StationIO
        mc = StationIO().load_main_config() or {}
        return mc if isinstance(mc, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def settings() -> Dict[str, Any]:
    mc = _main_config()
    block = mc.get("mac_updates")
    block = block if isinstance(block, dict) else {}
    source = str(block.get("source") or "auto").strip().lower()
    if source not in ("auto", "relay", "local"):
        source = "auto"
    return {"source": source, "relay": block.get("relay", True) is not False}


def relay_dir() -> str:
    return os.path.join(UPDATES_DIR, RELAY_DIRNAME)


ARCHES = ("arm64", "x86_64")
FEED_NAMES = {"arm64": "appcast.xml", "x86_64": "appcast-intel.xml"}


def _hand_placed_appcast(arch: str = "arm64") -> str:
    return os.path.join(UPDATES_DIR, FEED_NAMES[arch])


def effective_source(cfg: Optional[dict] = None) -> str:
    """'relay' or 'local' — what the feed is built from right now."""
    cfg = cfg or settings()
    if cfg["source"] in ("relay", "local"):
        return cfg["source"]
    return "local" if os.path.isfile(_hand_placed_appcast()) else "relay"


def release_location() -> str:
    """The release site's address, or "" when none is set (today).

    The same single setting the server's releases use: RELEASE_URL in
    install/release-source.conf, overridden by KREVON_RELEASE_SOURCE in
    the environment. Only an http(s) address counts here."""
    value = (os.environ.get("KREVON_RELEASE_SOURCE") or "").strip()
    if not value:
        try:
            with open(RELEASE_CONF, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("RELEASE_URL="):
                        value = line.split("=", 1)[1].strip().strip("'\"")
        except OSError:
            value = ""
    value = value.rstrip("/")
    if not value.lower().startswith(("https://", "http://")):
        return ""
    return value


def _is_master() -> bool:
    try:
        from krevon.station_manager import StationManager
        return (StationManager().server_conf or {}).get("role") in ("master", "standalone")
    except Exception:  # noqa: BLE001
        return False


def _setup_pending() -> bool:
    try:
        from krevon import setup_state
        return setup_state.is_setup_required()
    except Exception:  # noqa: BLE001 — can't tell: don't call out
        return True


def _pin() -> Optional[Dict[str, Any]]:
    """The Mac build to offer: this release's, or a newer one from Krevon's
    player list (krevon/client_builds.py target())."""
    from krevon import client_builds
    return client_builds.target("mac")


def _release_pin() -> Optional[Dict[str, Any]]:
    """The Mac build this server release names, whatever the player list says."""
    from krevon import client_builds
    return client_builds.pinned("mac")


def _is_pinned(m: Dict[str, Any], pin: Optional[Dict[str, Any]]) -> bool:
    return bool(pin) and m["version"] == pin["version"] and m["build"] == pin["build"]


# ---------------------------------------------------------------------------
# The manifest
# ---------------------------------------------------------------------------

def _int(value) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _file_entry(raw: dict, prefix: str, suffix: str, required: bool) -> Optional[dict]:
    name = raw.get(f"{prefix}_file")
    if not name and not required:
        return None
    size = _int(raw.get(f"{prefix}_size"))
    sha = str(raw.get(f"{prefix}_sha256") or "").lower()
    if not isinstance(name, str) or not _FILE_RE.match(name) or not name.endswith(suffix):
        raise RelayError(f"the manifest's {prefix}_file is not a {suffix} file name")
    if size is None or not 0 < size <= MAX_FILE_BYTES:
        raise RelayError(f"the manifest's {prefix}_size is not a sensible size")
    if not _SHA_RE.match(sha):
        raise RelayError(f"the manifest's {prefix}_sha256 is not a SHA-256")
    return {"file": name, "size": size, "sha256": sha}


def parse_manifest(data: bytes) -> Dict[str, Any]:
    """The Mac release manifest, checked; RelayError when it is not one."""
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise RelayError("the manifest is not JSON") from None
    if not isinstance(raw, dict) or raw.get("format") != 1:
        raise RelayError("the manifest is not a format-1 Mac release manifest")
    version = raw.get("version")
    if not isinstance(version, str) or not _VERSION_RE.match(version):
        raise RelayError("the manifest has no valid version")
    build = _int(raw.get("build"))
    if build is None or build <= 0:
        raise RelayError("the manifest has no valid build number")
    # Only the public build is ever published; one with add-ons compiled
    # in belongs to its owner's own server and must never travel through
    # here (decision 2026-11-28).
    if raw.get("flavor", "plain") != "plain":
        raise RelayError("the manifest is not for the public build")
    update = _file_entry(raw, "update", ".zip", True)
    signature = str(raw.get("update_ed_signature") or "")
    if not _SIG_RE.match(signature):
        raise RelayError("the manifest has no Sparkle signature for the update")
    update["ed_signature"] = signature
    installer = _file_entry(raw, "installer", ".pkg", False)
    # The release's own Sparkle feed for this build, signed by the release
    # tool (the server has no key to sign one). Releases from before
    # 2026-12-04 have none; their feed is built here, unsigned.
    feed = _file_entry(raw, "feed", ".xml", False)
    # What the top-level build runs on: "arm64" since the split, a
    # universal app before it (no update_arch).
    arch = raw.get("update_arch", "universal")
    if arch not in ("arm64", "universal"):
        raise RelayError("the manifest's update_arch is not arm64")
    intel = None
    if raw.get("intel") is not None:
        block = raw.get("intel")
        if not isinstance(block, dict):
            raise RelayError("the manifest's intel entry is not an object")
        i_update = _file_entry(block, "update", ".zip", True)
        i_sig = str(block.get("update_ed_signature") or "")
        if not _SIG_RE.match(i_sig):
            raise RelayError("the manifest has no Sparkle signature for the Intel update")
        i_update["ed_signature"] = i_sig
        intel = {"update": i_update,
                 "installer": _file_entry(block, "installer", ".pkg", False),
                 "feed": _file_entry(block, "feed", ".xml", False)}
        names = [e["file"] for e in (update, installer, feed, i_update,
                                     intel["installer"], intel["feed"]) if e]
        if len(set(names)) != len(names):
            raise RelayError("the manifest names the same file for both Macs")
    minimum = str(raw.get("minimum_macos") or "")
    if minimum and not _MACOS_RE.match(minimum):
        raise RelayError("the manifest's minimum_macos is not a macOS version")
    released = raw.get("released")
    whats_new = raw.get("whats_new")
    return {
        "format": 1,
        "version": version,
        "build": build,
        "flavor": "plain",
        "released": released if isinstance(released, str) else "",
        "minimum_macos": minimum,
        "whats_new": whats_new[:4000] if isinstance(whats_new, str) else "",
        "update": update,
        "installer": installer,
        "feed": feed,
        "arch": arch,
        "intel": intel,
    }


# ---------------------------------------------------------------------------
# What this server holds
# ---------------------------------------------------------------------------

def _version_files(m: dict) -> List[dict]:
    intel = m.get("intel") or {}
    return [f for f in (m.get("update"), m.get("installer"), m.get("feed"),
                        intel.get("update"), intel.get("installer"), intel.get("feed")) if f]


def _build_for(m: dict, arch: str) -> Optional[Dict[str, Any]]:
    """The update and installer of release `m` for a Mac of `arch`, with
    "arm64_only" when the update runs on Apple silicon alone; None when
    the release has nothing for that Mac."""
    if arch == "x86_64":
        if m.get("intel"):
            return {"feed": None, **m["intel"], "arm64_only": False}
        if m.get("arch", "universal") == "universal":
            return {"update": m["update"], "installer": m.get("installer"),
                    "feed": m.get("feed"), "arm64_only": False}
        return None
    return {"update": m["update"], "installer": m.get("installer"),
            "feed": m.get("feed"), "arm64_only": m.get("arch") == "arm64"}


def held_versions() -> List[Dict[str, Any]]:
    """Relayed versions that are complete, newest build first. A version
    counts only once its manifest.json is in place — written after its
    files were verified."""
    base = relay_dir()
    out = []
    try:
        names = os.listdir(base)
    except OSError:
        return []
    for name in names:
        if not _VERSION_RE.match(name):
            continue
        folder = os.path.join(base, name)
        try:
            with open(os.path.join(folder, "manifest.json"), "rb") as f:
                m = parse_manifest(f.read())
        except (OSError, RelayError):
            continue
        if m["version"] != name:
            continue
        if not all(os.path.isfile(os.path.join(folder, e["file"]))
                   and os.path.getsize(os.path.join(folder, e["file"])) == e["size"]
                   for e in _version_files(m)):
            continue
        out.append(m)
    out.sort(key=lambda m: m["build"], reverse=True)
    return out


def offered_versions() -> List[Dict[str, Any]]:
    """What the feed offers when relaying: the build to offer (_pin()) once
    it is held; until then the release's own, if held. Never another one —
    not a newer build left from before a rollback, not an older one."""
    held = held_versions()
    for pin in (_pin(), _release_pin()):
        match = [m for m in held if _is_pinned(m, pin)]
        if match:
            return match
    return []


def relayed_file(version: str, filename: str) -> Optional[str]:
    """Path of a file of a held version, or None. Only the files its
    manifest names are served."""
    for m in held_versions():
        if m["version"] == version:
            for e in _version_files(m):
                if e["file"] == filename:
                    return os.path.join(relay_dir(), version, filename)
    return None


def _local_offer(arch: str = "arm64") -> List[Dict[str, Any]]:
    """Versions in a hand-placed feed, for the portal."""
    try:
        with open(_hand_placed_appcast(arch), encoding="utf-8", errors="replace") as f:
            text = f.read(256 * 1024)
    except OSError:
        return []
    out = []
    for item in re.findall(r"<item>(.*?)</item>", text, re.S):
        short = re.search(r"<sparkle:shortVersionString>\s*([^<\s]+)", item)
        build = re.search(r"<sparkle:version>\s*(\d+)", item)
        out.append({"version": short.group(1) if short else "",
                    "build": int(build.group(1)) if build else 0})
    out.sort(key=lambda m: m["build"], reverse=True)
    return out


# ---------------------------------------------------------------------------
# The feed
# ---------------------------------------------------------------------------

# The feed with nothing in it, signed once with Krevon's Sparkle key
# (installer/sparkle-bin/sign_update in the Mac repository). The Mac
# player requires a signed feed (SURequireSignedFeed, 2026-12-04), so even
# "nothing new" must carry a signature or every check would be an error.
# Any change to these bytes needs a new signature.
_EMPTY_APPCAST = (
    '<?xml version="1.0" encoding="utf-8"?>\n'
    '<rss version="2.0" xmlns:sparkle="http://www.andymatuschak.org/xml-namespaces/sparkle">\n'
    "  <channel>\n    <title>Krevon Player</title>\n  </channel>\n</rss>\n"
    "<!-- sparkle-signatures:\n"
    "edSignature: VPgNIPn3DhMgkAcALucP0CJtKuYb5y61UEOOYzDdLojmiCQUpiWGZOb8VbrkM9Q+BkKTQzyuig/3BVhyBpBNBQ==\n"
    "length: 192\n"
    "-->\n"
)


def _pub_date(released: str) -> str:
    try:
        when = datetime.datetime.fromisoformat(released.replace("Z", "+00:00"))
        if when.tzinfo is None:
            when = when.replace(tzinfo=datetime.timezone.utc)
        return email.utils.format_datetime(when.astimezone(datetime.timezone.utc))
    except (ValueError, AttributeError):
        return ""


def build_appcast(versions: List[Dict[str, Any]], arch: str = "arm64") -> str:
    """Sparkle feed for the held versions, newest first, for a Mac of
    `arch` (appcast.xml: arm64; appcast-intel.xml: x86_64).

    Enclosure URLs are relative ("relay/<version>/<file>"): Sparkle 2
    resolves them against the feed's own address, so each Mac downloads
    from the very server address it asked — LAN name, IP or tunnel —
    and its pairing token never goes anywhere else. Sparkle itself
    offers only a build newer than the one installed."""
    if not versions:
        return _EMPTY_APPCAST
    items = []
    for m in sorted(versions, key=lambda v: v["build"], reverse=True):
        build = _build_for(m, arch)
        if build is None:
            continue
        u = build["update"]
        lines = [
            "    <item>",
            f"      <title>Version {escape(m['version'])}</title>",
        ]
        pub = _pub_date(m.get("released") or "")
        if pub:
            lines.append(f"      <pubDate>{escape(pub)}</pubDate>")
        lines += [
            f"      <sparkle:version>{m['build']}</sparkle:version>",
            f"      <sparkle:shortVersionString>{escape(m['version'])}</sparkle:shortVersionString>",
        ]
        if m.get("minimum_macos"):
            lines.append(f"      <sparkle:minimumSystemVersion>{escape(m['minimum_macos'])}"
                         "</sparkle:minimumSystemVersion>")
        if build["arm64_only"]:
            # An Intel Mac still on a universal build reads this feed:
            # Sparkle (2.3 and later) skips the item there.
            lines.append("      <sparkle:hardwareRequirements>arm64"
                         "</sparkle:hardwareRequirements>")
        if m.get("whats_new"):
            lines.append(f"      <description>{escape(m['whats_new'])}</description>")
        lines += [
            "      <enclosure",
            f"        url={quoteattr(RELAY_DIRNAME + '/' + m['version'] + '/' + u['file'])}",
            '        type="application/octet-stream"',
            f"        sparkle:edSignature={quoteattr(u['ed_signature'])}",
            f'        length="{u["size"]}" />',
            "    </item>",
        ]
        items.append("\n".join(lines))
    if not items:
        return _EMPTY_APPCAST
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<rss version="2.0" xmlns:sparkle="http://www.andymatuschak.org/xml-namespaces/sparkle">\n'
        "  <channel>\n    <title>Krevon Player</title>\n"
        + "\n".join(items) + "\n  </channel>\n</rss>\n"
    )


def appcast_bytes(arch: str = "arm64") -> bytes:
    """What /updates/appcast.xml (arm64) or /updates/appcast-intel.xml
    (x86_64) answers. Never an error: with nothing to offer it is an
    empty feed, which a Mac reads as "up to date"."""
    if effective_source() == "local":
        try:
            with open(_hand_placed_appcast(arch), "rb") as f:
                return f.read()
        except OSError:
            return _EMPTY_APPCAST.encode("utf-8")
    offered = offered_versions()
    signed = _signed_feed(offered, arch)
    if signed is not None:
        return signed
    return build_appcast(offered, arch).encode("utf-8")


def _signed_feed(offered: List[Dict[str, Any]], arch: str) -> Optional[bytes]:
    """The release's own signed feed for a Mac of `arch`, exactly as the
    release tool wrote it (its size and SHA-256 were checked when it was
    fetched), or None when the release has none. The relay offers one
    version at a time, so that feed is the whole answer."""
    if len(offered) != 1:
        return None
    m = offered[0]
    build = _build_for(m, arch)
    feed = (build or {}).get("feed")
    if not feed:
        return None
    try:
        with open(os.path.join(relay_dir(), m["version"], feed["file"]), "rb") as f:
            data = f.read(MAX_MANIFEST_BYTES + 1)
    except OSError:
        return None
    if len(data) != feed["size"] or hashlib.sha256(data).hexdigest() != feed["sha256"]:
        return None
    return data


# ---------------------------------------------------------------------------
# State (last check), kept beside the relayed files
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

def _user_agent() -> str:
    try:
        from krevon import __version__
    except Exception:  # noqa: BLE001
        __version__ = "?"
    return f"Krevon/{__version__} (Mac update relay; +https://krevon.tv)"


def _open(url: str, headers: Optional[dict] = None):
    req = urllib.request.Request(url, headers={"User-Agent": _user_agent(), **(headers or {})})
    return urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS)  # noqa: S310 — http(s) only, checked


def fetch_manifest(location: str, pin: Dict[str, Any]) -> Dict[str, Any]:
    """The manifest of the build `pin` names, checked against it: the same
    bytes the server release was made with, and that version and build."""
    url = f"{location}/mac/{pin['version']}/manifest.json"
    try:
        with _open(url) as resp:
            data = resp.read(MAX_MANIFEST_BYTES + 1)
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
        raise RelayError(f"the release site did not answer ({_reason(e)})") from None
    if len(data) > MAX_MANIFEST_BYTES:
        raise RelayError("the manifest is too large")
    if hashlib.sha256(data).hexdigest() != pin["manifest_sha256"]:
        raise RelayError(f"the release site's manifest for Mac {pin['version']} is not the one "
                         "this Krevon release names; nothing was downloaded")
    m = parse_manifest(data)
    if not _is_pinned(m, pin):
        raise RelayError("the manifest is for a different Mac build than this Krevon release names")
    return m


def _reason(e: Exception) -> str:
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}"
    if isinstance(e, urllib.error.URLError):
        return str(e.reason)
    return str(e) or type(e).__name__


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(_CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def download(url: str, part: str, size: int, sha256: str,
             should_stop: Callable[[], bool] = lambda: False) -> None:
    """Fetch `url` into `part`, continuing what an earlier try left, and
    check it against the manifest. On a checksum mismatch the file is
    removed; an incomplete one is kept, so the next try continues it."""
    have = os.path.getsize(part) if os.path.isfile(part) else 0
    if have > size:
        os.remove(part)
        have = 0
    if have < size:
        headers = {"Range": f"bytes={have}-"} if have else {}
        try:
            with _open(url, headers) as resp:
                status = getattr(resp, "status", 200)
                mode = "wb"
                if have and status == 206:
                    start = re.match(r"bytes (\d+)-", resp.headers.get("Content-Range", ""))
                    if not start or int(start.group(1)) != have:
                        os.remove(part)
                        raise RelayError(f"{os.path.basename(part)}: the site answered a "
                                         "different part than asked")
                    mode = "ab"
                else:
                    have = 0           # the whole file came back
                with open(part, mode) as out:
                    while True:
                        if should_stop():
                            raise RelayError("stopped; the download continues next time")
                        chunk = resp.read(_CHUNK)
                        if not chunk:
                            break
                        have += len(chunk)
                        if have > size:
                            raise RelayError(f"{os.path.basename(part)} is larger than "
                                             "the manifest says")
                        out.write(chunk)
        except RelayError:
            if os.path.isfile(part) and os.path.getsize(part) > size:
                os.remove(part)
            raise
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
            # 416: the site's file is shorter than what is already here —
            # what is here can't be the start of it.
            if isinstance(e, urllib.error.HTTPError) and e.code == 416 and os.path.isfile(part):
                os.remove(part)
            raise RelayError(f"downloading {os.path.basename(url)} failed ({_reason(e)}); "
                             "it continues next time") from None
    got = os.path.getsize(part)
    if got != size:
        raise RelayError(f"{os.path.basename(url)} is incomplete ({got} of {size} bytes); "
                         "it continues next time")
    if _sha256(part) != sha256:
        os.remove(part)
        raise RelayError(f"{os.path.basename(url)} does not match the manifest's checksum; "
                         "it was discarded and is not offered")


def _publish(m: Dict[str, Any], parts: Dict[str, str]) -> None:
    """Move verified files into relay/<version>/ and write its manifest
    last: from that moment the version is offered."""
    folder = os.path.join(relay_dir(), m["version"])
    if os.path.isdir(folder):
        shutil.rmtree(folder)
    os.makedirs(folder)
    for name, part in parts.items():
        os.replace(part, os.path.join(folder, name))
    stored = {
        "format": 1, "version": m["version"], "build": m["build"], "flavor": "plain",
        "released": m["released"], "minimum_macos": m["minimum_macos"],
        "whats_new": m["whats_new"],
        "update_file": m["update"]["file"], "update_size": m["update"]["size"],
        "update_sha256": m["update"]["sha256"],
        "update_ed_signature": m["update"]["ed_signature"],
    }
    if m.get("installer"):
        stored.update({"installer_file": m["installer"]["file"],
                       "installer_size": m["installer"]["size"],
                       "installer_sha256": m["installer"]["sha256"]})
    if m.get("feed"):
        stored.update({"feed_file": m["feed"]["file"], "feed_size": m["feed"]["size"],
                       "feed_sha256": m["feed"]["sha256"]})
    if m.get("arch") == "arm64":
        stored["update_arch"] = "arm64"
    if m.get("intel"):
        i = m["intel"]
        block = {"update_file": i["update"]["file"], "update_size": i["update"]["size"],
                 "update_sha256": i["update"]["sha256"],
                 "update_ed_signature": i["update"]["ed_signature"]}
        if i.get("installer"):
            block.update({"installer_file": i["installer"]["file"],
                          "installer_size": i["installer"]["size"],
                          "installer_sha256": i["installer"]["sha256"]})
        if i.get("feed"):
            block.update({"feed_file": i["feed"]["file"], "feed_size": i["feed"]["size"],
                          "feed_sha256": i["feed"]["sha256"]})
        stored["intel"] = block
    tmp = os.path.join(folder, "manifest.json.tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(stored, f, indent=1)
    os.replace(tmp, os.path.join(folder, "manifest.json"))


def prune(keep: int = KEEP_VERSIONS) -> List[str]:
    """Keep the named build and the newest others up to `keep` versions;
    remove the rest (and folders that never finished). Only
    relay/<version>/ folders are touched."""
    held = held_versions()
    pins = (_pin(), _release_pin())
    keep_names = {m["version"] for m in held if any(_is_pinned(m, p) for p in pins)}
    for m in held:
        if len(keep_names) >= keep:
            break
        keep_names.add(m["version"])
    removed = []
    try:
        names = os.listdir(relay_dir())
    except OSError:
        return removed
    for name in names:
        if _VERSION_RE.match(name) and name not in keep_names:
            shutil.rmtree(os.path.join(relay_dir(), name), ignore_errors=True)
            removed.append(name)
    return removed


def _download_version(location: str, m: Dict[str, Any],
                      should_stop: Callable[[], bool]) -> None:
    partial = os.path.join(relay_dir(), ".partial")
    os.makedirs(partial, exist_ok=True)
    wanted = {e["file"] + ".part" for e in _version_files(m)}
    # A half download of a version that is no longer the latest is of no use.
    for name in os.listdir(partial):
        if name not in wanted:
            try:
                os.remove(os.path.join(partial, name))
            except OSError:
                pass
    parts = {}
    for e in _version_files(m):
        part = os.path.join(partial, e["file"] + ".part")
        download(f"{location}/mac/{m['version']}/{e['file']}", part,
                 e["size"], e["sha256"], should_stop)
        parts[e["file"]] = part
    _publish(m, parts)


# ---------------------------------------------------------------------------
# One check
# ---------------------------------------------------------------------------

def why_not() -> Optional[str]:
    """Why no check would run now, or None. These are normal states and
    are never logged."""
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
        return "this Krevon release comes with no Mac player build"
    return None


def run_once(*, force: bool = False, now: Optional[float] = None,
             should_stop: Callable[[], bool] = lambda: False) -> Dict[str, Any]:
    """Check the release site once (unless checked within a day and not
    forced). Returns {"result": ..., "message": ...}; never raises."""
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
        from krevon import windows_update_relay
        windows_update_relay._refresh_player_list(location, force)
        pin = _pin()
        if pin is None:
            return {"result": "skipped",
                    "message": "this Krevon release comes with no Mac player build"}
        try:
            if any(_is_pinned(m, pin) for m in held_versions()):
                # Already here: the build's files are not asked for again.
                message = (f"up to date (Mac player {pin['version']}, "
                           + ("a player fix from Krevon's player list)" if pin.get("issued")
                              else "the build of this Krevon release)"))
                result = "up to date"
                prune()
            else:
                m = fetch_manifest(location, pin)
                _download_version(location, m, should_stop)
                prune()
                message = f"Mac player {m['version']} downloaded and offered"
                result = "downloaded"
                _log.info("Mac player %s (build %d) downloaded from the release site; "
                          "offered to this server's Macs", m["version"], m["build"])
        except RelayError as e:
            message, result = str(e), "failed"
            _log.info("Mac update check: %s — trying again tomorrow", e)
        except Exception as e:  # noqa: BLE001 — never a warning in normal operation
            message, result = f"{type(e).__name__}: {e}", "failed"
            _log.info("Mac update check failed (%s) — trying again tomorrow", message)
        try:
            _write_state(last_check=now, last_result=result, last_message=message)
        except OSError:
            pass
        return {"result": result, "message": message}
    finally:
        _check_lock.release()


def check_in_background() -> bool:
    """"Check now" from the portal: start a check without waiting for it.
    False when one is already running."""
    if _check_lock.locked():
        return False
    threading.Thread(target=run_once, kwargs={"force": True},
                     name="mac-update-check", daemon=True).start()
    return True


def status() -> Dict[str, Any]:
    """For the portal's "Mac player updates" panel."""
    cfg = settings()
    source = effective_source(cfg)
    if source == "local":
        offered = _local_offer()
    else:
        def _installer(m, arch):
            b = _build_for(m, arch) or {}
            i = b.get("installer")
            return f"/updates/{RELAY_DIRNAME}/{m['version']}/{i['file']}" if i else ""
        offered = []
        for m in offered_versions():
            row = {"version": m["version"], "build": m["build"],
                   "installer": _installer(m, "arm64")}
            # The Intel installer, when the release has a separate one.
            intel = _installer(m, "x86_64")
            if intel and intel != row["installer"]:
                row["installer_intel"] = intel
            offered.append(row)
    st = read_state()
    pin = _pin()
    from krevon import player_channel
    return {
        "pinned": {"version": pin["version"], "build": pin["build"]} if pin else None,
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
    instance: Optional["MacUpdateRelayAgent"] = None
    lock = threading.Lock()


class MacUpdateRelayAgent:

    def __init__(self):
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=supervised(self._run, "mac_update_relay", self),
            name="mac-update-relay", daemon=True)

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
            # run_once decides whether a day has passed, so a restart
            # never adds a second check that day.
            run_once(should_stop=self._stop.is_set)
            if self._stop.wait(TICK_SECONDS):
                return


def start_singleton() -> MacUpdateRelayAgent:
    with _Singleton.lock:
        if _Singleton.instance is None:
            _Singleton.instance = MacUpdateRelayAgent()
        _Singleton.instance.start()
        return _Singleton.instance
