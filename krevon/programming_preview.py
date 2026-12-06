"""Dry-run schedule preview for the Lineup page (2026-09-24).

Answers "what would this station's next N days look like if ALL its
rules — including paused/converted ones — were live?" WITHOUT touching
the real schedule: the whole run happens against a consistent SQLite
snapshot of the DB, rules are enabled + compiled in the SNAPSHOT only,
and a real surgical window regen writes blocks there. The live DB,
conf files and schedules are never written.

⚠️ RUNS AS A SUBPROCESS ONLY (``python3 -m krevon.programming_preview
<station> <days> <out_json>``): it patches the process-global
StationManager db_path to the snapshot, which would be catastrophic
inside the live server process. The API endpoint spawns it via
subprocess for hard isolation.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys


def run_preview(station: str, days: int, out_path: str) -> None:
    from krevon.station_manager import StationManager

    sm = StationManager()
    src = sm.server_conf["db_path"]
    snap = f"/tmp/lineup_preview_{os.getpid()}.db"

    result = {"station": station, "days": days}
    try:
        # Consistent snapshot even while the live server writes (WAL):
        # sqlite's backup API, not a raw file copy.
        with sqlite3.connect(src) as s, sqlite3.connect(snap) as d:
            s.backup(d)

        # Everything from here on sees ONLY the snapshot.
        sm.server_conf["db_path"] = snap

        from krevon import programming_rules as pr
        from krevon.programming_io import ProgrammingIO
        prog = ProgrammingIO()

        rules = prog.list_rules(station)
        for r in rules:
            if not r.get("enabled"):
                prog.update_rule(r["uuid"], enabled=True)
        compiled_total = 0
        overrides = []
        for r in prog.list_rules(station):
            pr.compile_rule(r)
        overrides = [o for o in prog.list_overrides(station_name=station)
                     if o.get("rule_uuid")]
        compiled_total = len(overrides)
        result["rules"] = len(rules)
        result["compiled_overrides"] = compiled_total

        if overrides:
            # The whole station's next `days`, asked for with a dateless
            # stub — never "the first compiled row", whose own dates
            # (a one-day or seasonal rule sorting first) decided the
            # window (the Rebuild fix b218810; review 2026-10-03).
            from krevon.programming.overrides import (
                regenerate_window_for_override)
            regen = regenerate_window_for_override(
                {"station_name": station}, horizon_days=days)
            result["regen"] = {k: regen.get(k) for k in
                               ("blocks_in_window", "window_start",
                                "window_end", "reason")}

        # Read back the would-be schedule.
        import datetime
        now = datetime.datetime.now()
        end = now + datetime.timedelta(days=days)
        con = sqlite3.connect(snap)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            """
            SELECT lb.start_time, lb.end_time, lb.title, lb.liquid_type,
                   lb.override_id, so.rule_uuid
              FROM liquid_blocks lb
              LEFT JOIN station_slot_overrides so ON so.id = lb.override_id
             WHERE lb.station = ? AND lb.end_time > ? AND lb.start_time < ?
             ORDER BY lb.start_time
            """,
            (station, now.isoformat(sep=" "), end.isoformat(sep=" ")),
        ).fetchall()
        con.close()
        result["blocks"] = [{
            "start": str(r["start_time"]),
            "end": str(r["end_time"]),
            "title": r["title"],
            "offair": (r["liquid_type"] or "") == "LiquidOffAirBlock",
            "rule_uuid": r["rule_uuid"],
        } for r in rows]
        result["ok"] = True
    except Exception as e:  # noqa: BLE001
        import traceback
        result["ok"] = False
        result["error"] = f"{e}\n{traceback.format_exc()[-800:]}"
    finally:
        for p in (snap, snap + "-wal", snap + "-shm"):
            try:
                os.remove(p)
            except OSError:
                pass

    with open(out_path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(result, fh)


if __name__ == "__main__":
    run_preview(sys.argv[1], int(sys.argv[2]), sys.argv[3])
