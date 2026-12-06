#!/usr/bin/env python3
"""Name the player builds that go with the next server release.

    tools/pin-client-builds.py [--mac <Mac release folder>] [--windows <Windows release folder>]
                               [--no-mac] [--no-windows]

Writes krevon/client_builds.json (2026-11-30): a household's Macs and
Windows TVs only ever get the builds their server release names
(krevon/client_builds.py). Run it before the release commit, commit the
file with it, then cut the server release (tools/release-server.sh).

  --mac      the folder the Mac repo's installer/release.sh made
             (krevon-mac-<version>/, with manifest.json); exactly that
             manifest.json must be uploaded to <site>/mac/<version>/.
  --windows  the folder with a Windows player release (built with
             packaging/krevon-player.spec and packaging/krevon-player.iss,
             see docs/releasing.md): its latest.json, signed with the
             release key, and the installer; upload both to
             <site>/windows/<number>/.
  --no-mac / --no-windows   name no build for that platform.

A platform given neither keeps what the file names now. The Windows
offer's signature is checked against install/release-signing-key.pem.
"""
import argparse
import hashlib
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from krevon import client_builds, release_signature  # noqa: E402


def mac_entry(folder: str) -> dict:
    data = open(os.path.join(folder, "manifest.json"), "rb").read()
    m = json.loads(data)
    if m.get("flavor", "plain") != "plain":
        sys.exit("that Mac build is not the public (plain) build")
    entry = {"version": m["version"], "build": m["build"],
             "manifest_sha256": hashlib.sha256(data).hexdigest()}
    # Every file the manifest names is here and is the file it names:
    # size and SHA-256 (release review 2026-12-04: only presence was
    # checked, so a wrong copy could be pinned).
    for part in (m, m.get("intel") or {}):
        for kind in ("update", "installer"):
            name = part.get(f"{kind}_file")
            if not name:
                continue
            _check_file(folder, name, part.get(f"{kind}_size"), part.get(f"{kind}_sha256"))
    return entry


def _check_file(folder: str, name: str, size, sha256) -> None:
    path = os.path.join(folder, name)
    if not os.path.isfile(path):
        sys.exit(f"{name} is not in {folder}")
    if size is not None and os.path.getsize(path) != int(size):
        sys.exit(f"{name} is not the size the manifest says")
    if sha256:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        if h.hexdigest() != sha256:
            sys.exit(f"{name} is not the file the manifest names (SHA-256)")


def windows_entry(folder: str) -> dict:
    offer = json.load(open(os.path.join(folder, "latest.json"), encoding="utf-8"))
    text = offer["manifest"]
    if not release_signature.verify_with_release_key(text.encode("utf-8"), offer["signature"]):
        sys.exit("latest.json is not signed with the key in install/release-signing-key.pem")
    m = json.loads(text)
    if m.get("product") != "krevon-windows-player":
        sys.exit("latest.json is not a Windows player release")
    _check_file(folder, m["file"], m["size"], m.get("sha256"))
    return {"version": m["version"], "number": m["number"],
            "manifest_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mac")
    ap.add_argument("--windows")
    ap.add_argument("--no-mac", action="store_true")
    ap.add_argument("--no-windows", action="store_true")
    a = ap.parse_args()
    try:
        current = json.load(open(client_builds.PATH, encoding="utf-8"))
    except (OSError, ValueError):
        current = {}
    out = {"format": 1, "mac": current.get("mac"), "windows": current.get("windows")}
    if a.mac:
        out["mac"] = mac_entry(a.mac)
    elif a.no_mac:
        out["mac"] = None
    if a.windows:
        out["windows"] = windows_entry(a.windows)
    elif a.no_windows:
        out["windows"] = None
    for platform in ("mac", "windows"):
        if out[platform] is not None and client_builds.check_entry(platform, out[platform]) is None:
            sys.exit(f"the {platform} entry is not well formed: {out[platform]}")
    with open(client_builds.PATH, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2)
        f.write("\n")
    for platform in ("mac", "windows"):
        e = out[platform]
        print(f"{platform:8} " + (f"{e['version']} ({'build ' + str(e.get('build') or e.get('number'))})"
                                  if e else "none"))
    print(f"wrote {os.path.relpath(client_builds.PATH, ROOT)} — commit it with the release")


if __name__ == "__main__":
    main()
