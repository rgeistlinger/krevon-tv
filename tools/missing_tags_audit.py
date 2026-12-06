#!/usr/bin/env python3
"""Audit station configs for `tags` values that have no library content.

Each `network_type: "standard"` station's day/hour schedule slots
reference a `tags` value that the master uses to pull library
entries when generating a schedule. If a station references a tag
that has zero entries in the master's library, schedule generation
either produces empty blocks or silently substitutes whatever
filler the master can find — both states the user usually doesn't
want and would prefer to see flagged.

This script:
  1. Walks every `confs/*.json` station file
  2. Collects every distinct `tags` value across all day/hour slots
  3. Hits the master's `/library/entries/by-tag/{tag}` endpoint to
     count library entries for each
  4. Reports any tag with count==0 and which station(s) use it

Usage:
    python3 tools/missing_tags_audit.py --master http://localhost:7979
    python3 tools/missing_tags_audit.py --confs /path/to/confs

Exit codes:
    0 — every tag in use has library content
    1 — at least one tag is missing
    2 — IO / parse / network error
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
import urllib.parse
import urllib.error
from collections import defaultdict
from pathlib import Path

DAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def collect_tags(confs_dir: Path) -> dict[str, set[str]]:
    """Return {tag: {station_name, ...}} for every tag referenced
    across all standard-type station configs."""
    tag_to_stations: dict[str, set[str]] = defaultdict(set)
    for path in sorted(confs_dir.glob("*.json")):
        try:
            doc = json.loads(path.read_text())
        except Exception as e:
            print(f"WARN: failed to parse {path.name}: {e}", file=sys.stderr)
            continue
        conf = doc.get("station_conf") or {}
        if conf.get("network_type") != "standard":
            continue
        name = conf.get("network_name") or path.stem
        for day in DAY_NAMES:
            for slot in (conf.get(day) or {}).values():
                tag = slot.get("tags") if isinstance(slot, dict) else None
                if tag:
                    tag_to_stations[tag].add(name)
    return tag_to_stations


def tag_count(master: str, tag: str) -> int | None:
    """Hit master /library/entries/by-tag/{tag}, return count or None on error."""
    url = f"{master.rstrip('/')}/library/entries/by-tag/{urllib.parse.quote(tag, safe='')}"
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            data = json.load(resp)
        return int(data.get("count", 0))
    except (urllib.error.URLError, urllib.error.HTTPError, ValueError) as e:
        print(f"WARN: master query failed for tag {tag!r}: {e}", file=sys.stderr)
        return None


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--confs", type=Path, default=Path.home() / "Library/Application Support/KrevonPlayer/confs",
                   help="path to confs/ directory (default: KrevonPlayer's local mirror)")
    p.add_argument("--master", default="http://localhost:7979",
                   help="master URL (default: %(default)s)")
    args = p.parse_args()

    if not args.confs.is_dir():
        print(f"ERROR: confs dir not found: {args.confs}", file=sys.stderr)
        return 2

    tag_to_stations = collect_tags(args.confs)
    if not tag_to_stations:
        print("No standard-type station tags found.")
        return 0

    print(f"Scanning {len(tag_to_stations)} unique tag(s) across stations in {args.confs}\n")
    missing: list[tuple[str, set[str]]] = []
    network_errors = 0
    for tag in sorted(tag_to_stations):
        count = tag_count(args.master, tag)
        stations = tag_to_stations[tag]
        if count is None:
            network_errors += 1
            print(f"  ?    {tag!r:30} (network error)  → {', '.join(sorted(stations))}")
        elif count == 0:
            missing.append((tag, stations))
            print(f"  ✗    {tag!r:30} (0 entries)       → {', '.join(sorted(stations))}")
        else:
            print(f"  ok   {tag!r:30} ({count} entries)")

    # Exit-code contract (matches the docstring at the top of the
    # file): 0 = clean, 1 = at least one missing tag (report mode),
    # 2 = IO / network errors prevented us from giving a clean
    # signal. CI consumers depend on this — without exit 2 on
    # network failure, a reachability outage would silently report
    # "all tags clean" because the missing list stays empty.
    if network_errors:
        print(f"\n{network_errors} tag(s) couldn't be checked due to network errors", file=sys.stderr)
        return 2

    if missing:
        print(f"\n{len(missing)} tag(s) have no library content:")
        for tag, stations in missing:
            print(f"  - {tag!r} used by: {', '.join(sorted(stations))}")
        return 1

    print("\nAll tags have library content.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
