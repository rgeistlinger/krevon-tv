#!/usr/bin/env python3
"""Make Krevon's signed player list: newer player builds between server
releases (krevon/player_channel.py, 2026-12-03).

    tools/player-list.py --min-server <version> --sign <release key.pem> --out <folder>
                         [--mac <Mac release folder>] [--windows <Windows release folder>]
                         [--from <the channel.json on the site now>]
                         [--no-mac] [--no-windows]

Writes <out>/players/channel.json; upload it to <site>/players/channel.json
after the builds it names are on the site (<site>/mac/<version>/,
<site>/windows/<number>/, as for a server release). Servers of version
--min-server or later then offer those builds to their players, if newer
than the ones their own release names.

  --min-server  the oldest server version these builds work with. Every
                server this or newer offers them; give the oldest one the
                builds were tested against.
  --mac / --windows   the release folders, as for tools/pin-client-builds.py.
  --from        the list on the site now: a platform given neither keeps
                its entry (with its own min_server).
  --no-mac / --no-windows   name no build for that platform.
  --sign        the release key (it never leaves the maintainer's Mac); the
                result is checked against install/release-signing-key.pem.
"""
import argparse
import base64
import datetime
import importlib.util
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from krevon import client_builds, player_channel, release_signature  # noqa: E402

_spec = importlib.util.spec_from_file_location("pin_client_builds",
                                               os.path.join(ROOT, "tools", "pin-client-builds.py"))
pin_tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pin_tool)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--min-server", required=True)
    ap.add_argument("--sign", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--mac")
    ap.add_argument("--windows")
    ap.add_argument("--from", dest="previous")
    ap.add_argument("--no-mac", action="store_true")
    ap.add_argument("--no-windows", action="store_true")
    a = ap.parse_args()
    if not player_channel._version_tuple(a.min_server):
        sys.exit(f"--min-server {a.min_server!r} is not a version")

    entries = {"mac": None, "windows": None}
    if a.previous:
        with open(a.previous, "rb") as f:
            try:
                old = player_channel.read(f.read())["channel"]
            except player_channel.ChannelError as e:
                sys.exit(f"--from: {e}")
        entries = {p: old.get(p) for p in entries}
    if a.mac:
        entries["mac"] = dict(pin_tool.mac_entry(a.mac), min_server=a.min_server)
    elif a.no_mac:
        entries["mac"] = None
    if a.windows:
        entries["windows"] = dict(pin_tool.windows_entry(a.windows), min_server=a.min_server)
    elif a.no_windows:
        entries["windows"] = None
    for platform, e in entries.items():
        if e is not None and client_builds.check_entry(platform, e) is None:
            sys.exit(f"the {platform} entry is not well formed: {e}")

    issued = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    text = json.dumps({"product": player_channel.PRODUCT, "format": 1, "issued": issued,
                       **entries}, sort_keys=True)
    sig = subprocess.run(["openssl", "dgst", "-sha256", "-sign", a.sign],
                         input=text.encode("utf-8"), capture_output=True, check=True).stdout
    doc = {"channel": text, "signature": base64.b64encode(sig).decode("ascii")}
    data = json.dumps(doc).encode("utf-8")
    try:
        player_channel.read(data)
    except player_channel.ChannelError as e:
        sys.exit(f"the list does not check out against install/release-signing-key.pem: {e}")
    if not release_signature.verify_with_release_key(text.encode("utf-8"), doc["signature"]):
        sys.exit("not signed with the release key")

    out = os.path.join(a.out, "players")
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "channel.json"), "wb") as f:
        f.write(data)
    for platform, e in entries.items():
        number = e and (e.get("build") or e.get("number"))
        print(f"{platform:8} " + (f"{e['version']} (build {number}) for servers {e['min_server']} and later"
                                  if e else "none"))
    print(f"issued {issued}; wrote {os.path.join(out, 'channel.json')}; upload it to <site>/players/channel.json")


if __name__ == "__main__":
    main()
