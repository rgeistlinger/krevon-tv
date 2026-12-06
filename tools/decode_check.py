"""Find library videos whose content ends before their recorded length.

A file can carry a correct-looking header and still stop early: an
interrupted copy (Lost Girl S1E12 died at 29 of 44 min), a broken rip
(Good Eats S4E05's audio ended at 1:48), or a header that simply claims
too much (Young Sheldon S5E03 said 60 min for a 20-min episode — the
scheduler planned 40 minutes of dead air). Nothing else catches these:
the file opens, probes and plays until it doesn't.

Pass 1 decodes 4 s of video near each file's end (~0.2 s/file, three at
a time, niced; resumable — rerun to continue). Pass 2 measures where
video and audio really end for every file that failed.

Run on the master (inside the container), read-only:
    PYTHONPATH=/app python3 tools/decode_check.py [--show TAG] [--fresh]
Results: runtime/decode_check.jsonl (pass 1), printed report (pass 2).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor

from krevon.media_decode import classify, tail_ok

OUT = "runtime/decode_check.jsonl"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--show", help="limit to one derived_tag")
    ap.add_argument("--fresh", action="store_true",
                    help="forget earlier results and check everything again")
    a = ap.parse_args()
    from krevon.content_verify import _conn

    if a.fresh and os.path.exists(OUT):
        os.remove(OUT)
    done = set()
    if os.path.exists(OUT):
        with open(OUT) as fh:
            for ln in fh:
                try:
                    done.add(json.loads(ln)["path"])
                except (ValueError, KeyError):
                    pass
    c = _conn()
    sql = ("SELECT realpath, duration FROM library_entries WHERE category "
           "IN ('shows', 'movies') AND duration > 120")
    args = []
    if a.show:
        sql += " AND derived_tag = ?"
        args.append(a.show)
    rows = [(r[0], r[1]) for r in c.execute(sql + " ORDER BY realpath", args)
            if r[0] not in done and os.path.exists(r[0])]
    print(f"pass 1: {len(rows)} file(s) to check ({len(done)} already done)",
          flush=True)
    with open(OUT, "a") as fh, ThreadPoolExecutor(3) as ex:
        for r in ex.map(lambda x: tail_ok(*x), rows):
            fh.write(json.dumps(r) + "\n")
            fh.flush()

    with open(OUT) as fh:
        failed = [json.loads(ln) for ln in fh if '"ok": false' in ln]
    durs = {r[0]: r[1] for r in c.execute(
        "SELECT realpath, duration FROM library_entries")}
    failed = [f for f in failed if f["path"] in durs
              and (not a.show or f"/{a.show}/" in f["path"])]
    print(f"\npass 2: measuring {len(failed)} file(s) that failed\n")
    print(f"{'recorded':>9} {'video':>7} {'audio':>7}  verdict  file")
    for f in failed:
        du = float(durs[f["path"]])
        cls = classify(f["path"], du)
        v, au, verdict = cls["video_end"], cls["audio_end"], cls["verdict"]
        print(f"{du:9.0f} {v:7.0f} {au:7.0f}  {verdict:8} {f['path']}",
              flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
