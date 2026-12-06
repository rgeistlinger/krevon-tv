"""Read-only integrity audit of the TV library: disk vs database vs
sequences vs the schedule. Changes nothing.

Run on the master (inside the container):
    PYTHONPATH=/app python3 tools/library_audit.py [--show TAG] [--json OUT]

The checks live in krevon/library_health.py (the nightly health agent
runs them too). Each check prints a count and examples. A clean library prints only
zeros (plus the informational sections). Born 2026-09-30 after a server
agent running stale code silently undid a renumber — the kind of drift
nothing else would have surfaced.
"""
from __future__ import annotations

import argparse
import json
import sys


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--show", help="limit to one derived_tag")
    ap.add_argument("--json", help="also write the findings here")
    ap.add_argument("--examples", type=int, default=8)
    a = ap.parse_args()
    from krevon.library_health import audit
    info, F = audit(a.show)
    # ── report ──────────────────────────────────────────────────────
    for k, v in info.items():
        print(f"{k}: {v}")
    print("-" * 60)
    order = sorted(F, key=lambda k: -len(F[k]))
    if not order:
        print("ALL CLEAN")
    for k in order:
        print(f"{len(F[k]):5d}  {k}")
        for x in F[k][:a.examples]:
            print(f"         {x}")
    if a.json:
        with open(a.json, "w") as fh:
            json.dump({"info": info, "findings": F}, fh, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
