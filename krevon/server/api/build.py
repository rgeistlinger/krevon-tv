"""Schedule-building jobs started from the portal: add a day, week or
month to a station's schedule, rebuild a station's schedule, or generate
a date range.

Each POST checks what it can up front (so a mistake is a proper 400/404,
not a job that fails a moment later), then runs the work on a background
thread and answers with a task id. The page polls the matching status
route for the job's status and its log text until it is finished. Every
job snapshots the database first, tells the playout to reload afterwards
and records first airings for the NEW badge.
"""
import datetime
import logging
from functools import partial
import threading
import uuid
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from krevon.auth import require_admin
from krevon.station_manager import StationManager
from krevon.liquid_manager import LiquidManager
from krevon import scheduler as _scheduler
from krevon import backup_manager, first_aired_io

_log = logging.getLogger("Krevon.build_api")

router = APIRouter(prefix="/build", tags=["build"])

# Jobs a station's status is polled for. How many finished ones to keep:
# the master runs for months and nobody polls an old job.
_KEEP_FINISHED = 50
_FINISHED = ("done", "error")
_NO_RATIONALE = "V2 preflight refused: missing tag metadata."


class _Jobs:
    """The jobs of one kind: id -> {"status", "log", ...}, behind a lock
    because the worker writes while the page reads."""

    def __init__(self):
        self.records = {}
        self.lock = threading.Lock()

    def open(self, **extra) -> str:
        job_id = str(uuid.uuid4())
        with self.lock:
            self.records[job_id] = {"status": "starting", "log": "", **extra}
            # Forget finished jobs beyond the newest few (oldest first, as
            # they were added). A job still running is never dropped.
            finished = [k for k, job in self.records.items()
                        if job.get("status") in _FINISHED and k != job_id]
            for old in finished[:-_KEEP_FINISHED]:
                self.records.pop(old, None)
        return job_id

    def note(self, job_id, text, **fields):
        """Append to the job's log and set any fields, in one step."""
        with self.lock:
            job = self.records[job_id]
            job.update(fields)
            job["log"] += text

    def status_of(self, job_id):
        with self.lock:
            return self.records[job_id].get("status")

    def report(self, job_id) -> dict:
        """What the page polls: status and log, plus the refusal details
        when V2's preflight refused (so the portal can name the tags)."""
        with self.lock:
            job = self.records.get(job_id)
            if not job:
                return {"error": "Task ID not found."}
            out = {"status": job["status"], "log": job["log"]}
            if job.get("preflight_failed"):
                out["preflight_failed"] = True
                out["missing_tags"] = job.get("missing_tags", [])
                out["station"] = job.get("station", "")
            return out

    def run(self, job_id, work, log_failure=False):
        """Do `work` on a background thread; an exception ends the job
        with status "error" and the message in its log."""
        def worker():
            try:
                work()
            except Exception as e:
                if log_failure:
                    _log.exception("generate_schedule_range error: %s", e)
                self.note(job_id, f"Error: {e}\n", status="error")
        threading.Thread(target=worker, daemon=True).start()
        return {"task_id": job_id}


# Schedule rebuilds, add-time jobs and range generations. The dicts keep
# their old module names for anyone inspecting a running master.
_rebuilds = _Jobs()
_add_times = _Jobs()
_generations = _Jobs()
rebuild_tasks = _rebuilds.records
add_time_tasks = _add_times.records
generate_range_tasks = _generations.records


# The schedule extender only knows the exact words day, week and month;
# anything else would quietly extend nothing. Shorthands are accepted here
# and turned into those words.
_AMOUNT_ALIASES = {
    "day": "day", "1d": "day", "1day": "day", "days": "day",
    "week": "week", "1w": "week", "1week": "week", "weeks": "week",
    "month": "month", "1m": "month", "1month": "month", "months": "month",
}


def _normalize_amount(amount: str) -> str:
    """day, week or month for what the caller sent, or a 400 naming the
    accepted words."""
    key = (amount or "").strip().lower()
    if key not in _AMOUNT_ALIASES:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Invalid amount '{amount}'. Use one of: "
                f"day, week, month (or shorthand 1d, 1w, 1m)."
            ),
        )
    return _AMOUNT_ALIASES[key]


def _resolve_schedulable_station(network_name: str) -> dict:
    """The named station, if it has a schedule to build: 404 when there is
    no such station, 400 when its type (streaming, loop, web, music,
    emulator, guide) has no schedule. "all" is not checked here; the jobs
    skip such stations themselves."""
    station = StationManager().station_by_name(network_name)
    if station is None:
        raise HTTPException(
            status_code=404,
            detail=f"Station '{network_name}' not found.",
        )
    if not station.get("_has_schedule"):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Station '{network_name}' has network_type="
                f"'{station.get('network_type')}' which doesn't have a "
                f"schedule to rebuild. Schedules apply only to "
                f"network_type='standard' stations."
            ),
        )
    return station


def _require_master():
    # Looked up on each call (players refuse with 403).
    from krevon.server.api.role_guard import require_master
    require_master()


def _every_station(network_name) -> bool:
    return not network_name or network_name == "all"


def _auto_snapshot(label: str, log_appender):
    """Back up the database before a schedule write and say so in the job
    log. Generation has written bad data before (2026-04-17: one 91-entry
    block hung the old guide); with a snapshot the way back is one step.
    A failed backup does not stop the job — it is said in the log and as
    a warning."""
    try:
        made = backup_manager.create_backup(label=label, is_auto=True)
    except FileNotFoundError:
        log_appender("No existing DB to back up (fresh install).\n")
    except Exception as e:
        _log.warning("Pre-op backup failed (continuing %s): %s", label, e)
        log_appender(f"WARNING: pre-op backup failed: {e}\n")
    else:
        log_appender(f"Created pre-op backup: {made.filename}\n")


def _record_new_airings(log_appender):
    """Record a first-aired time for every newly scheduled item, so the
    NEW badge knows about it now rather than at the next restart. Safe to
    repeat; a failure is noted and the job still succeeds."""
    try:
        recorded = first_aired_io.populate_from_blocks()
    except Exception as e:
        _log.warning("first_aired populate after schedule write failed: %s", e)
        log_appender(f"WARNING: first-aired tracking update failed: {e}\n")
        return
    if recorded:
        log_appender(f"Recorded {recorded} new first-aired timestamp(s).\n")


def _reload_playout(request: Request):
    """Have the playout pick up the new schedule: through the player's
    command queue when this server runs one, else here and now."""
    queue = request.app.state.player_command_queue
    if queue:
        queue.put({"command": "reload_data"})
    else:
        LiquidManager().reload_schedules()


def _drop_coming_up_bumpers(jobs, job_id, station):
    """Delete the station's rendered "Coming Up Next" bumpers once its
    schedule changes, so a player reading the share directly cannot play
    one about the old schedule (HLS and HTTP re-render by content). They
    are rendered again by their agent; a failure here is ignored."""
    try:
        from krevon import coming_up_bumper
        removed = coming_up_bumper.purge_station_bumpers(station["network_name"])
        if removed:
            jobs.note(job_id, f"Purged {removed} stale bumper file(s) for "
                              f"{station['network_name']}\n")
    except Exception:  # noqa: BLE001
        pass


def _refused(jobs, job_id, station, result) -> bool:
    """True, with the refusal in the job, when V2's preflight refused the
    station (a tag in its plan has no normal duration yet). V1 returns
    None, so only V2 answers with this dict."""
    if not (isinstance(result, dict) and result.get("preflight_failed")):
        return False
    name = station["network_name"]
    jobs.note(job_id, f"REFUSED: {name} — {result.get('rationale', _NO_RATIONALE)}\n",
              status="preflight_failed", preflight_failed=True,
              missing_tags=list(result.get("missing_tags", [])), station=name)
    return True


def _named_or_all(network_name):
    """The stations an add-time or rebuild job covers. A name is checked
    before the job starts; should the station vanish in between, the job
    ends in an error."""
    if _every_station(network_name):
        return StationManager().stations
    return [StationManager().station_by_name(network_name)]


@router.post("/schedule/add_time/{amount}/{network_name}", dependencies=[Depends(require_admin)])
def add_time_to_schedule(amount: str, network_name: str, request: Request):
    _require_master()
    amount = _normalize_amount(amount)
    if not _every_station(network_name):
        _resolve_schedulable_station(network_name)
    jobs = _add_times
    job_id = jobs.open()

    def work():
        jobs.note(job_id, "", status="running")
        note = partial(jobs.note, job_id)
        _auto_snapshot(f"preAddTime_{network_name}", note)
        for station in _named_or_all(network_name):
            if not station["_has_schedule"]:
                continue
            note(f"Adding {amount} to schedule for {station['network_name']}\n")
            _refused(jobs, job_id, station, _scheduler.add_amount(station, amount))
        # A refusal stays the job's status; the page shows it.
        finished = {} if jobs.status_of(job_id) == "preflight_failed" else {"status": "done"}
        jobs.note(job_id, "Add time to schedule complete.\nReloading data and state.\n",
                  **finished)
        _reload_playout(request)
        _record_new_airings(note)

    return jobs.run(job_id, work)


@router.get("/schedule/add_time/status/{task_id}")
def add_time_to_schedule_status(task_id: str):
    return _add_times.report(task_id)


@router.post("/schedule/reset/{network_name}", dependencies=[Depends(require_admin)])
def rebuild_schedule(network_name: str, request: Request):
    """Throw the station's schedule away and build it again."""
    _require_master()
    if not _every_station(network_name):
        _resolve_schedulable_station(network_name)
    jobs = _rebuilds
    job_id = jobs.open()

    def work():
        jobs.note(job_id, f"Starting schedule rebuild for {network_name}\n", status="running")
        note = partial(jobs.note, job_id)
        _auto_snapshot(f"preScheduleRebuild_{network_name}", note)
        for station in _named_or_all(network_name):
            if not station["_has_schedule"]:
                continue
            LiquidManager().reset_schedule(station, True)
            _drop_coming_up_bumpers(jobs, job_id, station)
            note(f"Rebuilt schedule for {station['network_name']}\n")
        jobs.note(job_id, "Schedule rebuild complete.\nReloading data and state.\n",
                  status="done")
        _reload_playout(request)
        _record_new_airings(note)

    return jobs.run(job_id, work)


@router.get("/schedule/reset/status/{task_id}")
def rebuild_schedule_status(task_id: str):
    return _rebuilds.report(task_id)


# ---------------------------------------------------------------------------
# Date-range schedule generation
# ---------------------------------------------------------------------------

class GenerateRangeRequest(BaseModel):
    from_date: str           # ISO date, e.g. "2026-05-01"
    to_date: str             # ISO date, included, e.g. "2026-05-31"
    replace_existing: bool = True


def _midnight(iso_text):
    return datetime.datetime.fromisoformat(iso_text).replace(
        hour=0, minute=0, second=0, microsecond=0)


@router.post("/schedule/generate/{network_name}", dependencies=[Depends(require_admin)])
def generate_schedule_range(
    network_name: str,
    body: GenerateRangeRequest,
    request: Request,
):
    """Generate (or generate again) the schedule for some days only;
    blocks outside them stay as they are, so next month can get a new
    line-up while this one plays on.

    Both dates are included. With ``replace_existing`` (the default) the
    window's blocks are replaced; without it only its gaps are filled.
    """
    _require_master()
    try:
        start = _midnight(body.from_date)
        # The end date is included: the window ends at the next midnight.
        end = _midnight(body.to_date) + datetime.timedelta(days=1)
    except ValueError as e:
        return {"error": f"Invalid date format: {e}. Use YYYY-MM-DD."}
    if start >= end:
        return {"error": "from_date must be before to_date"}

    jobs = _generations
    # One generation per station at a time: it holds the database's write
    # lock for its whole run (30-60 s), so a second one would only wait
    # and then fail with "database is locked". Asking again while one runs
    # hands back that one to poll. Different stations run side by side.
    with jobs.lock:
        for running_id, job in jobs.records.items():
            if (job.get("network_name") == network_name
                    and job.get("status") in ("starting", "running")):
                return {
                    "task_id": running_id,
                    "deduped": True,
                    "message": (
                        f"A regen for {network_name} is already in "
                        f"progress; returning existing task_id."
                    ),
                }
    job_id = jobs.open(network_name=network_name)

    def work():
        jobs.note(job_id, f"Generating schedule for {network_name} "
                          f"from {body.from_date} to {body.to_date} "
                          f"(replace_existing={body.replace_existing})\n",
                  status="running")
        note = partial(jobs.note, job_id)
        _auto_snapshot(f"preGenerate_{network_name}", note)
        if _every_station(network_name):
            stations = StationManager().stations
        else:
            found = StationManager().station_by_name(network_name)
            stations = [found] if found else []
        for station in stations:
            name = station["network_name"]
            if not station.get("_has_schedule"):
                note(f"Skipping {name} — no schedule configured\n")
                continue
            note(f"Processing {name}...\n")
            if body.replace_existing:
                _drop_coming_up_bumpers(jobs, job_id, station)
            result = _scheduler.generate_range(
                station, start, end, replace_existing=body.replace_existing)
            if not _refused(jobs, job_id, station, result):
                note(f"Done: {name}\n")
        # A refusal stays the job's status, or the portal would say "Done"
        # for a station that got no blocks.
        if jobs.status_of(job_id) == "preflight_failed":
            note("Schedule range generation finished with refusals "
                 "(see REFUSED lines above).\n")
        else:
            jobs.note(job_id, "Schedule range generation complete.\n", status="done")
        _reload_playout(request)
        # /summary caches its answer for a few seconds; drop it so the
        # portal's counts show the new schedule straight away.
        try:
            from krevon.server.api.summary import invalidate_summary_cache
            invalidate_summary_cache()
        except Exception:
            pass
        _record_new_airings(note)

    return jobs.run(job_id, work, log_failure=True)


@router.get("/schedule/generate/status/{task_id}")
def generate_schedule_range_status(task_id: str):
    return _generations.report(task_id)
