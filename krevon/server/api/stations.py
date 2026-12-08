import logging
import threading
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from typing import Any, Dict, List, Optional

from krevon.auth import require_admin
from krevon.station_io import StationIO
from krevon.station_manager import StationManager

# Creating, reading, changing and deleting stations (the confs/*.json
# files), plus the schema, templates and server facts the station
# editor needs.
router = APIRouter(prefix="/stations", tags=["stations"])


# Process-wide save serialization. Two reasons we need this:
#
#   1. The FastAPI handlers below were originally `async def` but did
#      all-blocking work (file I/O, DB rename cascade, StationManager
#      reload). Five concurrent saves from a click-spamming user
#      thrashed the event loop AND raced on the same JSON file +
#      StationManager singleton. Even with the handlers now `def`
#      (so FastAPI runs them in a threadpool), the underlying
#      mutations aren't internally synchronized.
#
#   2. write_station_config -> _reload_stations rebuilds the in-memory
#      stations list. Concurrent reloads can produce a torn _name_index
#      dict that other readers (schedule generators, livetv, the
#      stations endpoint itself) end up holding stale views of.
#
# Granularity: one lock for the whole stations API. Save / create /
# delete are infrequent and short; per-station locking would be
# slightly faster on rapid edits to different stations but adds
# complexity for a pattern that isn't a real bottleneck.
_stations_write_lock = threading.Lock()


def _adult_content_dir_guard(config, expected_loop: bool = True) -> None:
    """Reject station saves that would point a non-loop station at
    library_roots.adult. The Adult Channels feature is loop-only AND
    administered exclusively from the PIN-gated /static/adult.html.

    Defense-in-depth: the gated admin page won't surface the option,
    but a direct API caller could still try. This catches it.

    Master-only validation (callers already require_master() before
    calling this).
    """
    import os as _os
    sc = config.station_conf if hasattr(config, "station_conf") else (config.get("station_conf") or {})
    content_dir = (sc.get("content_dir") or "").strip()
    if not content_dir:
        return
    try:
        roots = (StationManager().server_conf or {}).get("library_roots") or {}
    except Exception:
        roots = {}
    adult_root = (roots.get("adult") or "").rstrip("/")
    if not adult_root:
        return  # Adult feature unconfigured — nothing to guard against.

    cd_norm = content_dir.rstrip("/")
    is_under_adult = (
        cd_norm == adult_root
        or cd_norm.startswith(adult_root + "/")
    )
    if not is_under_adult:
        return

    net_type = (sc.get("network_type") or "").strip().lower()
    if expected_loop and net_type != "loop":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Stations pointing at the adult content tree must be "
                "type=loop and created via the dedicated admin page. "
                f"Got network_type={net_type!r}, content_dir={content_dir!r}."
            ),
        )

def _playlist_warnings(config) -> list:
    """Return human-readable warnings for a playlist station config.
    Empty list if everything looks fine. Doesn't raise — playlist
    config is permissive (operator might intentionally point at a
    not-yet-indexed folder), but the operator should know.

    Surfaced to the UI alongside the success response so the save
    happens AND the warning appears (vs hard-failing the save which
    would block legitimate edge cases).
    """
    import os as _os
    warnings: list = []
    sc = config.station_conf if hasattr(config, "station_conf") else (config.get("station_conf") or {})
    if (sc.get("network_type") or "").strip().lower() != "playlist":
        return warnings

    playlist_dir = (sc.get("playlist_dir") or "").strip()
    if not playlist_dir:
        warnings.append(
            "playlist_dir is empty — schedule generation will produce zero "
            "blocks. Set it to a folder under one of your library_roots."
        )
        return warnings

    # Is the folder inside any configured library_root?
    try:
        roots = (StationManager().server_conf or {}).get("library_roots") or {}
    except Exception:
        roots = {}
    pd_norm = _os.path.realpath(playlist_dir).rstrip("/")
    inside = False
    for root_path in roots.values():
        if not root_path:
            continue
        rp_norm = _os.path.realpath(root_path).rstrip("/")
        if pd_norm == rp_norm or pd_norm.startswith(rp_norm + "/"):
            inside = True
            break
    if not inside:
        warnings.append(
            f"playlist_dir {playlist_dir!r} is not inside any configured "
            f"library_root. The library scanner won't index its files, so "
            f"the playlist pool will be empty. Either move the folder under "
            f"a configured root (shows/ movies/ etc.) or add its parent as "
            f"a new library_root in the Library admin."
        )
        return warnings

    # The folder must actually contain library_entries rows (otherwise
    # scanner hasn't run on it yet OR the folder is empty).
    try:
        from krevon.library_io import LibraryIO
        prefix = pd_norm + "/"
        rows = LibraryIO().list_entries_under_path(prefix)
        playable = [r for r in rows
                    if (r.get("media_type") or "video") in ("video", "audio")
                    and float(r.get("duration") or 0) > 0]
        if not playable:
            warnings.append(
                f"No playable files indexed under {playlist_dir!r} yet. "
                f"Run a Library scan, then generate the schedule."
            )
    except Exception:
        # Don't block save on a library_io failure — best-effort hint only.
        pass

    if (sc.get("playlist_bumps_enabled") or False):
        if not (sc.get("bump_dir") or "").strip():
            warnings.append(
                "Bumps are enabled but bump_dir is empty. Bumps won't fire "
                "until you set the bump folder."
            )
        try:
            cadence = int(sc.get("playlist_bump_cadence_minutes") or 0)
        except (TypeError, ValueError):
            cadence = 0
        if cadence <= 0:
            warnings.append(
                "Bumps are enabled but cadence is 0/null. Set "
                "playlist_bump_cadence_minutes to a positive number."
            )
    return warnings


# --- request and answer shapes -----------------------------------------
# The body of a create or update is the station file's own shape:
# {"station_conf": {...}}. Saves answer with what was saved and where.

class StationConfigRequest(BaseModel):
    """A station file's content, as sent by the station editor."""
    station_conf: Dict[str, Any] = Field(
        ...,
        description="The station's settings: network_name, channel_number, "
                    "network_type and the rest of the station file",
    )
    model_config = ConfigDict(json_schema_extra={"example": {"station_conf": {
        "network_name": "Evening Comedy", "channel_number": 12,
        "network_type": "standard", "schedule_increment": 30}}})


class StationConfigResponse(BaseModel):
    success: bool
    message: str
    network_name: Optional[str] = None
    channel_number: Optional[int] = None
    file_path: Optional[str] = None
    # Things worth knowing about a save that still went through (the
    # playlist sanity checks); the editor shows them after saving.
    warnings: List[str] = []


class StationListResponse(BaseModel):
    count: int
    stations: List[Dict[str, Any]]


def _refuse_unknown_station(station_manager, network_name):
    """404 unless the station is known: loaded, or at least on disk. A
    station whose file is there but did not load (a brand-new station
    with little in it) must still be editable and deletable. Returns
    the loaded station, or None for one that is only on disk."""
    loaded = station_manager.station_by_name(network_name)
    if loaded is None and StationIO().find_config_by_network_name(network_name) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail=f"Station '{network_name}' not found")
    return loaded


# StationIO's refusals that mean "clashes with another station" rather
# than "this station's settings are wrong".
_CLASH_WORDS = ("already used", "already exists", "too close")


def _raise_save_refusal(message):
    """A save StationIO refused: 409 for a clash with another station,
    400 for anything wrong with this one."""
    clash = any(word in message for word in _CLASH_WORDS)
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT if clash else status.HTTP_400_BAD_REQUEST,
        detail=message)


def _saved(message, network_name, config, file_path):
    """The answer to a create or update that went through."""
    return {
        "success": True,
        "message": message,
        "network_name": network_name,
        "channel_number": config.station_conf.get("channel_number"),
        "file_path": file_path,
        "warnings": _playlist_warnings(config),
    }

# Endpoints

@router.post("/reload", dependencies=[Depends(require_admin)])
def reload_stations():
    """Force the API process to re-read every conf/*.json from disk
    and rebuild StationManager's in-memory station list.

    Useful when something outside the normal create/update endpoints
    has mutated confs (test harness, bulk file edit, sync-from-master
    edge cases). Without this, the API process keeps serving the
    station list it loaded at startup — so endpoints like
    /build/schedule/generate can't find a station whose conf was
    just written but never POSTed through the regular create path.

    Master-role-gated. Idempotent.
    """
    from krevon.server.api.role_guard import require_master
    require_master()
    with _stations_write_lock:
        try:
            sm = StationManager()
            sm._reload_stations()
            return {
                "ok": True,
                "station_count": len(sm.stations),
                "names": [s["network_name"] for s in sm.stations],
            }
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"reload failed: {e}",
            )


@router.get("", response_model=StationListResponse)
def list_stations():
    """Every station file as it is on disk (no defaults filled in).

    Adult-loop stations (loop network_type + content_dir under
    library_roots.adult) are filtered OUT by default. The admin can
    flip them back on globally via the adult_show_in_main_admin
    toggle inside the gated /static/adult.html page. Direct API
    callers presenting a valid X-Adult-Token would also see them
    via the gated /system/adult/stations endpoint.
    """
    raw_stations = StationIO().list_raw_station_configs()

    # Apply the adult-station filter unless the operator has explicitly
    # turned on global visibility.
    try:
        conf = StationManager().server_conf or {}
    except Exception:
        conf = {}
    show_adult = bool(conf.get("adult_show_in_main_admin"))
    if not show_adult:
        roots = conf.get("library_roots") or {}
        adult_root = (roots.get("adult") or "").strip().rstrip("/")
        if adult_root:
            def _is_adult(s):
                # list_raw_station_configs returns station files in their
                # on-disk shape: {"station_conf": {...}}. Earlier the
                # filter read `s.get("network_type")` directly off the
                # outer dict — that key is always None on the raw shape,
                # so the filter never matched and adult-loop stations
                # leaked into the regular Stations admin list. Fixed
                # 2026-05-01 to drill into station_conf properly.
                conf = s.get("station_conf") or s
                if (str(conf.get("network_type") or "")).lower() != "loop":
                    return False
                cd = (conf.get("content_dir") or "").strip().rstrip("/")
                if not cd:
                    return False
                return cd == adult_root or cd.startswith(adult_root + "/")
            raw_stations = [s for s in raw_stations if not _is_adult(s)]

    # Apply features-disabled filter: stations bound to a disabled
    # feature should be hidden from the admin Stations list (parallel
    # to how they're hidden in the on-TV guide).
    features = (conf.get("features") or {}) if isinstance(conf, dict) else {}
    if isinstance(features, dict):
        ppv_off = features.get("ppv") is False
        games_off = features.get("games") is False
        music_off = features.get("music") is False
        tvshows_off = features.get("tvshows") is False
        # Channels bound to an add-on's switch: {channel: is it off}.
        # This list follows the switch as loaded, whatever the role.
        addon_off = {}
        try:
            from krevon import addons
            addon_off = addons.registry().channels_switched_off(
                features, None, None)
        except Exception:
            pass
        if ppv_off or games_off or music_off or tvshows_off \
                or any(addon_off.values()):
            ppv_ch = None
            tvshows_ch = None
            try:
                from krevon.ppv_bootstrap import PPV_CHANNEL
                ppv_ch = int(PPV_CHANNEL)
            except Exception:
                pass
            try:
                from krevon.tvshows_bootstrap import TVSHOWS_CHANNEL
                tvshows_ch = int(TVSHOWS_CHANNEL)
            except Exception:
                pass
            games_browse = None
            games_slot_lo = None
            games_slot_hi = None
            try:
                gr = conf.get("games_rentals") or {}
                games_browse = int(gr.get("browse_channel"))
                games_slot_lo = int(gr.get("slot_channel_base"))
                per_system = int(gr.get("max_slots_per_system") or 5)
                systems = gr.get("systems") or []
                games_slot_hi = games_slot_lo + (per_system * len(systems)) - 1
            except Exception:
                pass

            def _feature_disabled(s):
                sc = s.get("station_conf") or s
                ch = sc.get("channel_number")
                nt = (str(sc.get("network_type") or "")).lower()
                if ppv_off and ppv_ch is not None and ch == ppv_ch:
                    return True
                if tvshows_off and tvshows_ch is not None and ch == tvshows_ch:
                    return True
                if addon_off.get(ch):
                    return True
                if games_off and games_browse is not None and ch == games_browse:
                    return True
                if games_off and games_slot_lo is not None and games_slot_hi is not None \
                        and ch is not None and games_slot_lo <= ch <= games_slot_hi:
                    return True
                if music_off and nt == "music":
                    return True
                # Krevon Music (ch 6) is a web station — same switch.
                if music_off:
                    from krevon.music_bootstrap import is_music_station
                    if is_music_station(sc):
                        return True
                return False

            raw_stations = [s for s in raw_stations if not _feature_disabled(s)]

    return {"count": len(raw_stations), "stations": raw_stations}

@router.get("/schema")
def get_station_schema():
    """Return the station config JSON schema so clients can build
    forms dynamically without hardcoding field definitions."""
    import json, os
    from krevon.media_path import code_dir
    schema_path = os.path.join(code_dir(), "krevon", "station_config_schema.json")
    if not os.path.exists(schema_path):
        # Fallback: look relative to the repo root
        schema_path = "station_config_schema.json"
    if not os.path.exists(schema_path):
        raise HTTPException(status_code=404, detail="Schema file not found.")
    with open(schema_path, "r") as f:
        return json.load(f)


@router.get("/server-info")
def get_server_info():
    """Return server-level configuration that clients need to operate:
    day_parts, TMDB status, bonjour name, API version, network type options.
    Intended for the Mac Studio app and other rich clients."""
    import socket
    from krevon.server.api_version import KREVON_API_VERSION

    conf = StationManager().server_conf

    tmdb_configured = bool(conf.get("tmdb_api_key"))
    day_parts = conf.get("day_parts", [])
    bonjour_name = conf.get("bonjour_name") or socket.gethostname().split(".")[0]
    server_port = conf.get("server_port", 7979)
    import os as _os
    role = conf.get("role", "standalone")
    headless = bool(_os.environ.get("KREVON_HEADLESS"))

    return {
        "api_version": KREVON_API_VERSION,
        "bonjour_name": bonjour_name,
        "server_port": server_port,
        "tmdb_configured": tmdb_configured,
        "day_parts": day_parts,
        "network_types": ["standard", "guide", "streaming", "web", "loop"],
        "break_strategies": ["standard", "end", "center"],
        "media_filters": ["video", "audio", "mixed"],
        "role": role,
        "headless": headless,
        # Players need master_url so on-TV pages (Game Rentals browse,
        # similar PPV-style flows) can route writes to master directly
        # when the local API doesn't have the endpoint. On master/
        # standalone this is None — page is hitting master directly so
        # relative URLs already work.
        "master_url": conf.get("master_url"),
    }


@router.get("/template/{template_name}")
def get_station_template(template_name: str):
    """Return a station-creation template with the hardcoded
    `/app/media/{shows,commercials,bumps}` paths substituted to
    match the live `library_roots` configuration.

    The static template files at krevon/server/static/templates/*.json
    bake in the legacy default paths. When users override library_roots
    in main_config.json (e.g. shows='/app/media/tvshows', bumps='/app/
    media/bump'), creating a new station from the static template
    drops content_dir='/app/media/shows' / bump_dir='/app/media/bumps'
    into the new station — neither of which exists.

    This endpoint loads the same JSON, then patches station_conf.{
    content_dir, commercial_dir, bump_dir} with the resolved values
    from server_conf['library_roots'] before returning it.

    Templates that don't ship in static/templates/ → 404.
    Template name validated against an allow-list to keep this from
    becoming a path-traversal hole.
    """
    import json
    import os as _os

    ALLOWED = {
        "loop", "music", "playlist", "standard", "streaming", "web",
    }
    if template_name not in ALLOWED:
        raise HTTPException(status_code=404, detail=f"Unknown template '{template_name}'.")

    from krevon.media_path import code_dir
    template_path = _os.path.join(
        code_dir(), "krevon", "server", "static", "templates", f"{template_name}.json"
    )
    if not _os.path.exists(template_path):
        raise HTTPException(status_code=404, detail=f"Template file missing.")

    with open(template_path, "r") as f:
        template = json.load(f)

    # Patch directory fields with live library_roots values when the
    # template carries the legacy hardcoded defaults. We only rewrite
    # the legacy defaults — if the template has any other path (or
    # the user has already customized it before save) we leave it.
    conf = StationManager().server_conf
    library_roots = conf.get("library_roots", {}) or {}
    legacy_to_root_key = {
        "/app/media/shows":       ("content_dir",     "shows"),
        "/app/media/commercials": ("commercial_dir",  "commercials"),
        "/app/media/bumps":       ("bump_dir",        "bumps"),
        # A Music channel starts on the owner's music folder: the wizard
        # names it "Music", and on the Mac and Windows apps it isn't
        # under /app/media at all (2026-12-05).
        "/app/media/music":       ("content_dir",     "music"),
    }
    sc = template.get("station_conf", {})
    for legacy_path, (field, root_key) in legacy_to_root_key.items():
        if sc.get(field) == legacy_path:
            override = library_roots.get(root_key)
            if override:
                sc[field] = override
    return template


@router.get("/{network_name}")
def get_station_config(network_name: str):
    """The station's file as it is on disk (no defaults filled in), for
    the station editor."""
    found, file_content, why_not = StationIO().read_raw_station_config(network_name)
    if not found:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=why_not)
    return {"network_name": network_name, "station_config": file_content}

@router.post("", response_model=StationConfigResponse, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_admin)])
def create_station(config: StationConfigRequest):
    """Add a station. StationManager checks the settings, writes the
    file and reloads the station list.

    Sync `def` (not `async def`) so FastAPI dispatches it to its
    threadpool — the body does blocking file I/O + DB work that
    would freeze the event loop if run inside the loop directly.
    """
    from krevon.server.api.role_guard import require_master
    require_master()
    with _stations_write_lock:
        return _create_station_locked(config)


def _create_station_locked(config: StationConfigRequest):
    station_manager = StationManager()

    # Block creation of system-owned station types outright. These
    # exist only via auto-bootstrap (Guide, emulator slots) and can't
    # be made by hand from the user-facing Stations admin:
    #   - guide:    one Guide auto-provisioned on ch 1, period.
    #   - emulator: rental-pool slots are auto-provisioned by
    #               game_rentals_pool. Users don't make new ones from
    #               the Stations admin (would orphan the slot from
    #               the rental flow + put it on the wrong channel band).
    new_type = (config.station_conf.get("network_type") or "").strip().lower()
    if new_type == "guide":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "The Guide channel is hardwired and auto-created at channel 1. "
                "Edit the existing Guide station to change its display "
                "settings; you cannot create a second one."
            ),
        )
    if new_type == "emulator":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Emulator stations are auto-provisioned by the Game Rentals "
                "system. Add or remove rental slots by editing the "
                "`games_rentals` block in main_config.json — you can't make "
                "a one-off emulator station by hand."
            ),
        )

    # PPV is hardwired at channel 3 — refuse PPV-shape clones outright.
    # Other PPV protections (channel-number reservation, etc.) are
    # covered by the system-reserved-channels guard below.
    from krevon import ppv_bootstrap
    if ppv_bootstrap.is_ppv_station(config.station_conf):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "The PPV browse channel is hardwired and auto-created at "
                f"channel {ppv_bootstrap.PPV_CHANNEL}. You cannot create a "
                f"second PPV-shape station."
            ),
        )

    # System-reserved-channel guard — Guide ch 1, PPV ch 3, Games
    # browse ch 4, every emulator rental slot. The bootstraps own
    # those channels; users can never claim them. Centralized so
    # adding a new reserved-channel category (e.g. another always-on
    # auto-provisioned station type) is a one-line registry change.
    from krevon import system_reserved_channels
    new_ch_raw = config.station_conf.get("channel_number")
    try:
        new_ch_int = int(new_ch_raw) if new_ch_raw is not None else None
    except (TypeError, ValueError):
        new_ch_int = None
    if new_ch_int is not None:
        reserved = system_reserved_channels.reserved_channels()
        if new_ch_int in reserved:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Channel {new_ch_int} is reserved for "
                    f"{reserved[new_ch_int]} and cannot be assigned to a "
                    f"user-created station."
                ),
            )

    # Adult-content guard — stations pointing at library_roots.adult
    # MUST be loop-type. Created exclusively via the PIN-gated adult
    # admin page. Refuse here defense-in-depth so the regular Stations
    # admin can't accidentally point a standard / streaming / web /
    # emulator / music station at the adult tree.
    _adult_content_dir_guard(config, expected_loop=True)

    if "network_name" not in config.station_conf:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="network_name is required in station_conf")
    network_name = config.station_conf.get("network_name")
    # A second station of the same name would overwrite the first.
    already_there = station_manager.station_by_name(network_name)
    if already_there is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Station '{network_name}' already exists. Use PUT to update.")

    # StationManager validates, writes the file and reloads the stations.
    saved, message, file_path = station_manager.write_station_config(
        network_name, config.model_dump(), is_update=False)
    if not saved:
        _raise_save_refusal(message)
    return _saved(message, network_name, config, file_path)

@router.put("/{network_name}", response_model=StationConfigResponse, dependencies=[Depends(require_admin)])
def update_station(network_name: str, config: StationConfigRequest):
    """Change (or rename) a station. Same checks and reload as a
    create, plus the guards for system channels and renames below.

    Sync `def` (not `async def`) so FastAPI dispatches it to its
    threadpool — the body does blocking file I/O + DB rename cascade
    + StationManager reload that would freeze the event loop if
    run inline. Combined with `_stations_write_lock`, click-spammed
    saves from the editor serialize cleanly instead of racing.
    """
    from krevon.server.api.role_guard import require_master
    require_master()
    with _stations_write_lock:
        return _update_station_locked(network_name, config)


def _update_station_locked(network_name: str, config: StationConfigRequest):
    station_manager = StationManager()

    # Normalize the weekly schedule grid's continuation chains BEFORE
    # persisting, so an overlapping/half-finished edit can never save an
    # inconsistent span (head `span_cells` out of sync with its
    # `continued` markers) that would later make the station refuse to
    # regenerate. Deterministic + in place; logs what it reconciled.
    try:
        from krevon.schedule_grid import normalize_station_grid
        if isinstance(config.station_conf, dict):
            _fixes = normalize_station_grid(config.station_conf)
            if _fixes:
                logging.getLogger("krevon.stations").info(
                    "%s: normalized %d schedule-grid span(s) on save: %s",
                    network_name, len(_fixes), "; ".join(_fixes[:12]),
                )
    except Exception as _e:  # noqa: BLE001
        logging.getLogger("krevon.stations").warning(
            "%s: schedule-grid normalize on save skipped: %s",
            network_name, _e)

    existing_station = _refuse_unknown_station(station_manager, network_name)

    # Adult-content guard — same constraint as create. Refuse if the
    # proposed update points a non-loop station at the adult tree, OR
    # if it tries to MOVE an existing adult-loop station's content_dir
    # outside the adult tree (defense-in-depth; the gated admin page
    # is the only intended caller for adult-loop edits).
    _adult_content_dir_guard(config, expected_loop=True)

    # System-reserved-channel guard for PUT — when the existing station
    # sits on a reserved channel (Guide ch 1, PPV ch 3, Games browse
    # ch 4, an emulator rental slot 401-410+), the channel number is
    # locked. Display fields stay editable. Centralizes what used to
    # be three separate Guide / PPV / (missing-Games) checks.
    from krevon import system_reserved_channels
    existing_ch = (existing_station or {}).get("channel_number") if existing_station else None
    try:
        existing_ch_int = int(existing_ch) if existing_ch is not None else None
    except (TypeError, ValueError):
        existing_ch_int = None
    if existing_ch_int is not None:
        reserved = system_reserved_channels.reserved_channels()
        if existing_ch_int in reserved:
            new_ch = config.station_conf.get("channel_number")
            if new_ch is not None and int(new_ch) != existing_ch_int:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"Channel {existing_ch_int} is reserved for "
                        f"{reserved[existing_ch_int]}. Display settings can "
                        f"be edited freely, but the channel number is "
                        f"hardwired."
                    ),
                )

    # Reserved-channel extra lock: network_type can't be changed for
    # any station sitting on a system-reserved channel (Guide,
    # Weather, PPV, Games browse, TV Shows, rental-pool slots
    # 401-410+). Each one of these is bootstrapped with a specific
    # network_type the rest of the system depends on:
    #   guide   → 'guide'   (Guide)
    #   web     → 'web'     (PPV, Games browse, TV Shows)
    #   emulator→ 'emulator'(rental slots)
    # Letting the operator change one would break the bootstrap's
    # idempotency check on the next master start AND break the page-
    # specific UI (PPV web_url, emulator pool registration, etc).
    # Channel-number lock is handled by the reserved-channels guard
    # above; this enforces the type lock.
    existing_type = (existing_station or {}).get("network_type") if existing_station else None
    if existing_ch_int is not None:
        from krevon import system_reserved_channels
        reserved = system_reserved_channels.reserved_channels()
        if existing_ch_int in reserved:
            new_type = (config.station_conf.get("network_type") or "").strip().lower()
            existing_type_norm = (existing_type or "").strip().lower()
            if new_type and existing_type_norm and new_type != existing_type_norm:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"Channel {existing_ch_int} is reserved for "
                        f"{reserved[existing_ch_int]}. Its network_type "
                        f"is locked to `{existing_type_norm}` and cannot "
                        f"be changed."
                    ),
                )

    # PPV-specific extra locks: network_type stays `web` and web_url
    # stays pointed at the bundled ppv.html. (Channel-number lock is
    # handled by the reserved-channels guard above.)
    from krevon import ppv_bootstrap
    if existing_ch_int == ppv_bootstrap.PPV_CHANNEL:
        new_type = (config.station_conf.get("network_type") or "").strip().lower()
        new_web_url = (config.station_conf.get("web_url") or "")
        if new_type and new_type != "web":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "The PPV station's network_type cannot be changed. "
                    "It must remain `web`."
                ),
            )
        if new_web_url and ppv_bootstrap.PPV_WEB_URL_FRAGMENT not in new_web_url.lower():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "The PPV station's web_url must point at the bundled "
                    f"{ppv_bootstrap.PPV_WEB_URL_FRAGMENT} page."
                ),
            )

    # Rename detection — if the body's network_name differs from the
    # URL's, the operator is renaming the station. Every DB table
    # keyed on the old name must be cascaded to the new name in a
    # single transaction BEFORE the save (so a partial failure doesn't
    # orphan rows). Without this cascade, the schedule (liquid_blocks),
    # sequence cursors (named_sequence!), rotation history
    # (station_first_aired, station_rotation), override rows
    # (station_slot_overrides), and legacy catalog (catalog_entries)
    # all keep the OLD name and the renamed station appears empty in
    # the guide. Seen with Crime → Crime TV 2026-05-03;
    # was on the backlog before that as the TestNBC → TestMBC bug from
    # 2026-05-01. Restoring after the rename loses sequence position
    # for any in-flight viewer (the cursor was at the old name's row
    # and no longer matches the new name's blocks).
    new_network_name_pending = (config.station_conf.get("network_name") or "").strip()
    renamed = bool(new_network_name_pending
                   and new_network_name_pending != network_name)
    if renamed:
        # The cascade and the config must agree on the name, to the
        # character (a trailing space split them).
        config.station_conf["network_name"] = new_network_name_pending
        # Everything that can refuse the save is checked BEFORE the
        # cascade commits (review 2026-10-03).
        _ok, _why, _fp, _old = station_manager.station_io.preflight_save(
            network_name, config.model_dump(), station_manager.stations,
            is_update=True)
        if not _ok:
            raise HTTPException(
                status_code=(status.HTTP_409_CONFLICT
                             if ("already" in _why or "too close" in _why)
                             else status.HTTP_400_BAD_REQUEST),
                detail=_why)
    if renamed:
        try:
            from krevon.liquid_io import LiquidIO
            from krevon.db_util import connect_db
            from krevon.station_cascade import (
                cascade_rename,
                cascade_rename_collision_check,
            )
            with connect_db(LiquidIO().db_path) as conn:
                # Collision check first — refuse the rename if any
                # station-keyed table already has rows for the new
                # name. Helps catch the "operator typed the name of
                # an EXISTING station" foot-gun before any mutation.
                collisions = cascade_rename_collision_check(conn, new_network_name_pending)
                if collisions:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=(
                            f"Cannot rename: target name '{new_network_name_pending}' "
                            f"already has rows in: " +
                            ", ".join(f"{t}={n}" for t, n in collisions.items())
                        ),
                    )
                conn.execute("BEGIN IMMEDIATE")
                try:
                    updated = cascade_rename(
                        conn, network_name, new_network_name_pending,
                    )
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            total_updated = sum(updated.values())
            import logging as _logging
            _logging.getLogger("Krevon.api_stations").info(
                "Rename '%s' → '%s' cascaded across %d row(s) in DB (%d table(s))",
                network_name, new_network_name_pending,
                total_updated, len(updated),
            )
        except HTTPException:
            raise
        except Exception as _ex:
            # Pre-2026-05-14: this branch logged a warning and let the
            # file rename proceed anyway. That created split-brain
            # state where the station config moved to the new name but
            # DB rows kept the old name, requiring manual SQL to fix.
            # Now we abort the request so the operator can retry once
            # the underlying problem (DB locked, disk full, etc.) is
            # resolved.
            import logging as _logging
            _logging.getLogger("Krevon.api_stations").exception(
                "Rename DB cascade failed for '%s' → '%s' — aborting rename "
                "to avoid split-brain state: %s",
                network_name, new_network_name_pending, _ex,
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=(
                    f"Rename aborted: DB cascade failed ({_ex}). "
                    "Station config left at the old name. Retry once "
                    "the underlying error is resolved."
                ),
            )

    # StationManager validates, writes the file and reloads the stations.
    written, message, file_path = station_manager.write_station_config(
        network_name, config.model_dump(), is_update=True)

    if not written and renamed:
        # The rows are already under the new name and the config could
        # not be written (disk, permissions): put the rows back, so the
        # station is whole under its old name.
        try:
            from krevon.liquid_io import LiquidIO as _LIO
            from krevon.db_util import connect_db as _cdb
            from krevon.station_cascade import cascade_rename as _undo
            with _cdb(_LIO().db_path) as _conn:
                _conn.execute("BEGIN IMMEDIATE")
                try:
                    _undo(_conn, new_network_name_pending, network_name)
                    _conn.commit()
                except Exception:
                    _conn.rollback()
                    raise
        except Exception as _ex:  # noqa: BLE001
            import logging as _logging
            _logging.getLogger("Krevon.api_stations").exception(
                "Rename '%s' → '%s': the config save failed (%s) AND the "
                "database could not be put back (%s) — rows are under "
                "the new name, the config under the old",
                network_name, new_network_name_pending, message, _ex)

    if not written:
        _raise_save_refusal(message)
    # A rename answers with the new name.
    return _saved(message, config.station_conf.get("network_name", network_name),
                  config, file_path)

@router.delete("/{network_name}", response_model=StationConfigResponse, dependencies=[Depends(require_admin)])
def delete_station(network_name: str):
    """
    Delete a station configuration and all associated database data
    (catalog entries, schedule blocks, sequences).

    Sync `def` + global write lock — same rationale as create / update.
    """
    from krevon.server.api.role_guard import require_master
    require_master()
    with _stations_write_lock:
        return _delete_station_locked(network_name)


def _delete_station_locked(network_name: str):
    station_manager = StationManager()

    existing_station = _refuse_unknown_station(station_manager, network_name)

    # System-reserved channels — Guide (1), PPV (3), Games browse (4),
    # TV Shows (5), Weather (2), and the game-rental slot pool
    # (401-410+) — are hardwired and cannot be deleted from the
    # admin UI. To remove one from user-facing channel-up/down nav,
    # the operator hides it via the Features admin page (PPV / Games /
    # TV Shows) or sets `hidden: true` on the station's edit form (Guide).
    # The frontend (stations.html) already gates the Delete button for
    # these; this server-side check is defense-in-depth against any
    # caller that bypasses the UI (curl, dev tools, etc).
    existing_ch = (existing_station or {}).get("channel_number") if existing_station else None
    try:
        existing_ch_int = int(existing_ch) if existing_ch is not None else None
    except (TypeError, ValueError):
        existing_ch_int = None
    if existing_ch_int is not None:
        from krevon import system_reserved_channels
        reserved = system_reserved_channels.reserved_channels()
        if existing_ch_int in reserved:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Channel {existing_ch_int} is reserved for "
                    f"{reserved[existing_ch_int]} and cannot be deleted. "
                    f"Use the Features admin page to hide it instead "
                    f"(or, for the Guide, set `hidden: true` on its "
                    f"edit form)."
                ),
            )

    # StationManager removes the station's rows, then its file. A delete
    # it could not finish (database busy) is a server-side failure the
    # caller may retry.
    deleted, message = station_manager.delete_station_config(network_name)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                            detail=message)
    # Its rendered Coming Up cards go with it (they would otherwise sit
    # there until the agent's reaper aged them out). Never fails the delete.
    try:
        from krevon import coming_up_bumper
        coming_up_bumper.purge_station_bumpers(network_name, remove_dir=True)
    except Exception as e:  # noqa: BLE001
        logging.getLogger(__name__).info(
            "Coming Up cards of deleted station %s not removed: %s", network_name, e)
    return {"success": True, "message": message, "network_name": network_name}
