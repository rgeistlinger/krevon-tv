"""
Krevon Headless Master Server

Runs the FastAPI web server and background agents (schedule, library
rescan, etc.) WITHOUT the mpv player or any display dependency. Designed to run on a
NAS in a Docker container as the authoritative admin server while player
boxes handle the TV playback.

Usage:
    python3 headless_server.py
    python3 headless_server.py --port 7979 --verbose
    python3 headless_server.py --logfile runtime/krevon.log
"""

import argparse
import logging
import os
import sys

# Signal to other modules that we're running headless — no display,
# no mpv, no Tkinter. Checked by StationManager to skip the guide
# channel validation that requires a display.
os.environ["KREVON_HEADLESS"] = "1"

# How long a stop waits for open requests. A TV streaming /media/stream
# keeps its request open for the whole programme, so without a limit a
# clean stop waits on it and the server app has to kill the process.
GRACEFUL_SHUTDOWN_S = 5


def _port_free(host: str, port: int) -> bool:
    """Can this server listen on host:port? (SO_REUSEADDR as uvicorn
    sets it, so a port only in TIME_WAIT after a restart counts as free;
    on Windows SO_EXCLUSIVEADDRUSE, or a second bind would succeed.)"""
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == "nt":
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((host if host not in ("", "0.0.0.0") else "0.0.0.0", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def main():
    parser = argparse.ArgumentParser(
        description="Krevon Headless Master Server"
    )
    parser.add_argument("-p", "--port", type=int, help="Override API server port")
    parser.add_argument("--host", type=str, help="Override bind host")
    parser.add_argument("-v", "--verbose", action="store_true", help="Debug logging")
    parser.add_argument("--logfile", type=str, help="Log to file instead of stdout")
    args = parser.parse_args()
    from krevon import listen_port
    listen_port.remember(args.port)
    # The helpers this server starts (python -m krevon.screens_render and
    # the like) find the code from any folder: the Mac and Windows server
    # apps run it in their data folder, apart from the code.
    from krevon.media_path import code_dir
    _pp = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
    if code_dir() not in _pp:
        os.environ["PYTHONPATH"] = os.pathsep.join([code_dir()] + _pp)

    # Configure logging
    log_level = logging.DEBUG if args.verbose else logging.INFO
    log_format = "%(asctime)s:%(levelname)s:%(name)s:%(message)s"
    formatter = logging.Formatter(log_format)

    handlers = [logging.StreamHandler(sys.stdout)]  # stdout for docker logs
    if args.logfile:
        os.makedirs(os.path.dirname(args.logfile) or ".", exist_ok=True)
        # Use rotating file handler to match the player's log behavior
        from logging.handlers import RotatingFileHandler
        handlers.append(RotatingFileHandler(
            args.logfile, maxBytes=5 * 1024 * 1024, backupCount=5
        ))

    root = logging.getLogger()
    root.setLevel(log_level)
    # Clear any pre-existing handlers (e.g. uvicorn's default)
    for h in list(root.handlers):
        root.removeHandler(h)
    for h in handlers:
        h.setFormatter(formatter)
        h.setLevel(log_level)
        root.addHandler(h)

    logger = logging.getLogger("Krevon.headless")

    logger.info("=" * 60)
    logger.info("Krevon Headless Master Server starting")
    logger.info("=" * 60)

    # Ensure runtime + confs directories exist. confs/ being missing on
    # a fresh container start was previously an opaque "StationManager
    # init failed" error; mkdir-ing it lets the friendlier "Loaded 0
    # stations" path run instead.
    os.makedirs("runtime", exist_ok=True)
    os.makedirs("confs", exist_ok=True)

    # The server's settings and the stations. Without them there is
    # nothing to serve, so a failure ends the process here (and Docker
    # starts it again) rather than half-starting the portal.
    from krevon.station_manager import StationManager
    try:
        krevon_stations = StationManager()
    except Exception as e:
        logger.error("Failed to initialize StationManager: %s", e)
        sys.exit(1)

    conf = krevon_stations.server_conf
    logger.info("Loaded %d station(s)", len(krevon_stations.stations))

    # Another program on the port (a Krevon player on the same computer
    # listens on 7979 too; 2026-11-30, the Windows server and player on
    # one PC): say so plainly and tell the server app, which waits and
    # shows it, instead of uvicorn's bind error and a restart loop.
    # Checked as soon as the settings are read, so a start that cannot
    # listen exits before it updates the database, snapshots it for an
    # upgrade or starts the agents (the app tries again every minute).
    from krevon import install_kind
    _listen_host = args.host or conf.get("server_host", "0.0.0.0")
    _listen_port = args.port or conf.get("server_port", 7979)
    if install_kind.is_server_app() and not _port_free(_listen_host, int(_listen_port)):
        logger.error("Port %s is taken by another program on this computer "
                     "(a Krevon player?). Choose another port for the server "
                     "(confs/main_config.json server_port), or quit that "
                     "program.", _listen_port)
        sys.exit(install_kind.PORT_TAKEN_EXIT_CODE)

    # The database, before anything below opens it (krevon/db_schema.py).
    # Master / standalone only — a player's database is a copy of the
    # master's.
    #   1. A database last used by a NEWER Krevon is not opened: older
    #      code writing to it can damage it. The server stays up only to
    #      say so (portal + log) instead of exiting into a restart loop.
    #   2. First start of a new version: keep the database as the old
    #      version left it (krevon/upgrade_backup.py).
    #   3. Then the schema changes this version brings are made here, in
    #      one go, and the database is stamped with the schema version.
    if conf.get("role") in ("master", "standalone"):
        from krevon import db_schema
        refusal = db_schema.newer_database_error(conf["db_path"])
        if refusal:
            db_schema.serve_refusal(
                refusal, args.host or conf.get("server_host", "0.0.0.0"),
                args.port or conf.get("server_port", 7979))
            return
        from krevon import upgrade_backup
        backup = upgrade_backup.snapshot_if_version_changed()
        db_schema.ensure_schema(backed_up=backup is not None)

    # Cloudflare Access: on a PLAYER box, attach service-token headers to
    # every request this process makes to the master (the sync-from-master
    # pulls + the _master_proxy). Must run before those start. No-op unless
    # a runtime/cf_access.json token file is present (so the master itself
    # and LAN players on the direct IP are unaffected).
    if conf.get("role") == "player":
        try:
            from krevon import cf_access
            cf_access.install_for_player((conf.get("master_url") or "").strip())
        except Exception as e:  # noqa: BLE001
            logger.warning("cf_access install (server) failed: %s", e)

    # The files Krevon ships in runtime/, into a server app's own data
    # folder (krevon/shipped_runtime.py; nothing to do in Docker).
    try:
        from krevon import shipped_runtime
        shipped_runtime.seed()
    except Exception as e:  # noqa: BLE001
        logger.info("shipped runtime files not copied: %s", e)

    # ffmpeg, ffprobe and the rest: the app's own folder first on PATH,
    # and one clear line for each one that's missing (krevon/programs.py).
    try:
        from krevon import programs
        programs.check_at_start()
    except Exception as e:  # noqa: BLE001
        logger.info("program check failed: %s", e)

    # Setup-mode banner — when main_config.json lacks the
    # setup_complete marker (fresh install, fresh container with no
    # config bind), generate the wizard token NOW and print the
    # full visit URL prominently so the operator doesn't have to
    # docker-exec curl localhost to discover it.
    #
    # For headless server installs this is virtually always the
    # case — the operator is on a different box from the master,
    # so the localhost-only token endpoint is unreachable from
    # their browser. The token still gates POST /system/setup/save
    # against random LAN scripting; we just hand the operator a
    # one-click URL with it pre-filled.
    try:
        from krevon import setup_state
        if setup_state.is_setup_required():
            host_ip = "<this-host>"
            try:
                import socket as _sk
                # Best-effort discovery of an outward-facing IP. Falls
                # back to <this-host> if the box has no default route
                # (rare on a Synology).
                _sk_test = _sk.socket(_sk.AF_INET, _sk.SOCK_DGRAM)
                _sk_test.connect(("8.8.8.8", 80))
                host_ip = _sk_test.getsockname()[0]
                _sk_test.close()
            except Exception:
                pass
            from krevon import listen_port
            port = listen_port.port(conf)
            url = f"http://{host_ip}:{port}/"
            banner = "=" * 70
            logger.info(banner)
            logger.info("Krevon SETUP MODE — first-run wizard ready")
            logger.info("Visit:  %s", url)
            logger.info("(any device on your LAN can complete setup)")
            logger.info(banner)
            try:
                # Mirror to stdout so `docker logs` shows it cleanly
                # even if the python logging handler is journal-only.
                print(f"\n{banner}\n[Krevon SETUP] Visit: {url}\n"
                      f"(any device on your LAN can complete setup)\n{banner}\n",
                      flush=True)
            except Exception:
                pass
    except Exception as e:
        logger.warning("setup-mode banner failed (non-fatal): %s", e)

    # What this machine is (cores, RAM, hardware encoder, NAS, network):
    # read once now and logged in one line, so the setup wizard and the
    # Features page have it ready (krevon/host_profile.py). In a thread:
    # checking a hardware encoder can take a few seconds.
    if conf.get("role") != "player":
        try:
            import threading as _th
            from krevon import host_profile
            _th.Thread(target=host_profile.current, name="host-profile",
                       daemon=True).start()
        except Exception as e:  # noqa: BLE001
            logger.warning("host profile check failed (non-fatal): %s", e)

    # A TZ with no zone file behind it does not fail; the clock just
    # stays on UTC and every schedule is off by hours (krevon/clock_zone.py).
    from krevon.clock_zone import unknown_zone
    if unknown_zone():
        logger.warning("TZ=%s in .env is not a time zone this server knows, so it "
                       "keeps time in UTC. Use a name like America/New_York, then "
                       "run: docker compose up -d", unknown_zone())

    # Backfill the first-aired tracker from existing schedule data.
    # Idempotent (INSERT OR IGNORE) — safe to call on every boot.
    # Means a fresh deploy on top of an existing DB picks up the
    # current schedule's debut dates instantly rather than waiting
    # for the next schedule write to discover them.
    try:
        from krevon import first_aired_io
        inserted = first_aired_io.populate_from_blocks()
        if inserted:
            logger.info("first_aired backfill: %d new debut timestamps recorded", inserted)
    except Exception as e:
        logger.warning("first_aired backfill failed: %s", e)

    # Start the fleet monitor — polls every known player every 15s
    # so the /system/fleet endpoint serves a fresh cached snapshot
    # without each browser refresh fanning out to every player.
    try:
        from krevon import fleet_monitor
        fleet_monitor.start_singleton()
    except Exception as e:
        logger.warning("Failed to start fleet monitor: %s", e)

    # Start the schedule auto-extender agent. Default config has
    # enabled=false so a fresh master never silently modifies
    # schedules — user opts in via the portal. The agent ticks
    # whether enabled or not so a config change takes effect on the
    # next tick without restart.
    try:
        from krevon import schedule_extender_agent
        schedule_extender_agent.start_singleton()
    except Exception as e:
        logger.warning("Failed to start schedule extender agent: %s", e)

    # Initialize the Programming overlay schema (tags, tag_assignments,
    # station_slot_overrides). Idempotent — first instantiation creates
    # tables and runs ALTER TABLE migrations as needed; subsequent
    # boots no-op. Doing it here at boot rather than lazily on first
    # request means migrations land in the boot log (easier to spot
    # failures) and the schema is ready before any HTTP request hits.
    try:
        from krevon.programming_io import ProgrammingIO
        ProgrammingIO()
        logger.info("Programming overlay schema initialized")
    except Exception as e:
        logger.warning("Failed to initialize Programming schema: %s", e)

    # v1.5 — Universal Library schema. Same idempotent-create pattern.
    # Standard stations will eventually consume from library_entries
    # instead of catalog_entries; this just makes sure the tables
    # exist so the rest of the system can populate them.
    try:
        from krevon.library_io import LibraryIO
        LibraryIO()
        logger.info("Universal library schema initialized")
    except Exception as e:
        logger.warning("Failed to initialize Library schema: %s", e)

    # M-GR-1 — Game Rentals pool. Idempotently creates the browse
    # channel + per-system rental slot stations from the
    # main_config.games_rentals block. As of 2026-05-01 the block has
    # a non-null schema default (channel 4 + NES 401-405 + SNES
    # 406-410) so this provisions on every clean install — opt-out
    # is a future admin-page toggle, not a config-file decision.
    #
    # Lives here because the Docker container starts the master with
    # python3 headless_server.py; server.run_with_shutdown_queue (the
    # TV's API process) has its own copy of these start-up steps.
    #
    # Pass server_conf (schema-validated, defaults applied) NOT raw
    # main_config.json — the latter would silently skip the default
    # and leave a fresh install without a Games channel.
    try:
        if conf.get("role") in ("master", "standalone"):
            from krevon import game_rentals_pool
            game_rentals_pool.ensure_slot_stations(krevon_stations.server_conf)
    except Exception as e:
        logger.warning("Game rentals pool ensure failed (continuing without rentals): %s", e)

    # M-GR-2 — Game Rentals schema. Idempotent CREATE TABLE IF NOT
    # EXISTS for the game_rentals table + indexes. Same pattern as
    # the Library / Programming schema bootstrap above.
    try:
        from krevon import game_rentals_io
        game_rentals_io.GameRentalsIO()
        logger.info("Game rentals schema initialized")
    except Exception as e:
        logger.warning("Failed to initialize Game rentals schema: %s", e)

    # Guide bootstrap — guarantee a Guide station at channel 1.
    # Hardwired channel; users never create or delete it. Idempotent;
    # no-op if the Guide is already at ch 1. Same hook as the TV's
    # API process (server.run_with_shutdown_queue).
    try:
        if conf.get("role") in ("master", "standalone"):
            from krevon import guide_bootstrap
            guide_bootstrap.ensure_guide_station()
    except Exception as e:
        logger.warning("Guide bootstrap failed (continuing without auto-created Guide): %s", e)

    # PPV bootstrap — guarantee a PPV station at channel 3. Same
    # hardwired-reserved-channel pattern as Guide (ch 1) + Games
    # browse (ch 4). Master-only; idempotent.
    try:
        if conf.get("role") in ("master", "standalone"):
            from krevon import ppv_bootstrap
            ppv_bootstrap.ensure_ppv_station()
    except Exception as e:
        logger.warning("PPV bootstrap failed (continuing without auto-created PPV): %s", e)

    # TV Shows bootstrap — guarantee the TV Shows hub at channel 5 (and
    # move an existing one there). This path never ran it before
    # 2026-11-28: the station only existed because it was hand-made, and
    # a fresh headless install got no TV Shows channel at all.
    try:
        if conf.get("role") in ("master", "standalone"):
            from krevon import tvshows_bootstrap
            tvshows_bootstrap.ensure_tvshows_station()
    except Exception as e:
        logger.warning("TV Shows bootstrap failed (continuing without auto-created TV Shows): %s", e)

    # Weather bootstrap — guarantee a Weather station at channel 2.
    try:
        if conf.get("role") in ("master", "standalone"):
            from krevon import weather_bootstrap
            weather_bootstrap.ensure_weather_station()
    except Exception as e:
        logger.warning("Weather bootstrap failed (continuing without auto-created Weather): %s", e)

    # Studio bootstrap — the on-TV station manager at channel 99
    # (PIN-gated web channel; couch face of the Lineup rules engine).
    try:
        if conf.get("role") in ("master", "standalone"):
            from krevon import studio_bootstrap
            studio_bootstrap.ensure_studio_station()
    except Exception as e:
        logger.warning("Studio bootstrap failed (continuing without auto-created Studio): %s", e)

    # Krevon Music bootstrap — the on-TV music hub at channel 97. The
    # number was reserved, but the station only existed where it had
    # been made by hand; a fresh install had nothing there (2026-11-28).
    try:
        if conf.get("role") in ("master", "standalone"):
            from krevon import music_bootstrap
            music_bootstrap.ensure_music_station()
    except Exception as e:
        logger.warning("Krevon Music bootstrap failed (continuing without auto-created Krevon Music): %s", e)

    # The built-in channels' logos, for those that never had one
    # (krevon/system_logos.py). After the bootstraps above, so a fresh
    # server's new channels get theirs on its first start.
    try:
        if conf.get("role") in ("master", "standalone"):
            from krevon import system_logos
            system_logos.give_missing()
    except Exception as e:
        logger.info("Built-in channel logos skipped: %s", e)

    # Installed add-ons (krevon/addons.py): make sure their stations
    # exist. A failing one is logged and skipped inside.
    try:
        from krevon import addons
        addons.registry().provision_stations(conf)
    except Exception as e:
        logger.warning("Add-on stations could not be set up (continuing without them): %s", e)

    # A renumber a crash cut off: finish it (its database change
    # committed) or put every file back (wide review 2026-10-01, L3).
    try:
        if conf.get("role") in ("master", "standalone"):
            from krevon.episode_renumber import recover_interrupted
            recover_interrupted()
    except Exception as e:
        logger.warning("Renumber recovery failed: %s", e)

    # One-time sequence index rewind (2026-05-03). The new
    # airtime-gated sequence-advance contract requires that
    # named_sequences.current_index represents "next-to-air", driven
    # only by airtime_credit_agent. Before this contract landed,
    # generation advanced the index every time it placed an episode,
    # so existing DBs have indexes pointing N slots into the future
    # rather than at the next-to-air. Walk each station's future
    # blocks and rewind every sequence's current_index to the
    # earliest still-future block's episode position. Idempotent on
    # subsequent boots (the airtime agent will only have advanced
    # the index past blocks that actually aired, so the rewind is a
    # no-op when the schedule's earliest future block already
    # matches current_index).
    try:
        if conf.get("role") in ("master", "standalone"):
            from krevon.liquid_manager import LiquidManager
            from krevon.station_manager import StationManager
            lm = LiquidManager()
            for s in StationManager().stations:
                if s.get("network_type") in ("guide", "streaming"):
                    continue
                if not s.get("_has_schedule"):
                    continue
                try:
                    lm.reset_sequences(s)
                except Exception as _e:
                    logger.debug(
                        "Boot-time sequence rewind for %s skipped: %s",
                        s.get("network_name"), _e,
                    )
            logger.info("Boot-time sequence index rewind complete.")
    except Exception as e:
        logger.warning(
            "Boot-time sequence rewind failed (continuing — airtime "
            "agent will still self-correct on next aired block): %s", e,
        )

    # Boot-time schedule integrity audit. Walks every standard/loop
    # station's blocks once at startup and logs any drift inherited
    # from a previous code version (off-grid, gap/overlap, plan-
    # duration mismatch, cross-show sequence content). Doesn't fix
    # anything; just makes the invisible visible. Part of the
    # "harden it" pass 2026-05-03.
    try:
        if conf.get("role") in ("master", "standalone"):
            from krevon.schedule_integrity import (
                audit_schedule_integrity, log_audit_findings,
            )
            # Boot scope = the UPCOMING schedule only. Already-aired
            # blocks are history a restart can't change; re-warning on
            # them at every boot buries real findings (rule: no
            # warnings in the logs, ever). Full-history forensics stay
            # on POST /system/schedule-integrity-check.
            import datetime as _dt
            report = audit_schedule_integrity(since=_dt.datetime.now())
            log_audit_findings(report, context="boot")
    except Exception as e:
        logger.warning(
            "Boot-time schedule integrity audit failed (continuing): %s", e,
        )

    # Start the air-time credit agent. Periodically scans liquid_blocks
    # for past blocks that haven't had their catalog play counts
    # credited yet, looks up the played content, bumps catalog_entries
    # counts, marks the blocks credited. Replaces the old generation-
    # time count-bump path (was in LiquidSchedule._build) so counts
    # reflect what AIRED, not what was once planned.
    #
    # As of 2026-05-03 also advances named_sequences.current_index for
    # any block with a sequence_key whose start_time has passed —
    # that's the airtime half of the sequence-advance contract.
    try:
        from krevon import airtime_credit_agent
        airtime_credit_agent.start_singleton()
    except Exception as e:
        logger.warning("Failed to start air-time credit agent: %s", e)

    # Phase C migrated every in-browser playback path to on-the-fly
    # HLS via krevon.web_hls (segment-on-demand). The old web_variant
    # pre-transcode worker is no longer needed and its module has been
    # removed. The web_variants table is intentionally NOT dropped —
    # the schema sticks around as a no-op so a downgrade-and-rerun
    # situation doesn't have to re-create it.

    # Phase D.1: backfill TMDB images to local storage so Krevon
    # renders the show grid + episode cards even when the household's
    # internet is out. Master-only — players don't enrich library
    # metadata.
    try:
        from krevon import tmdb_image_cache_agent
        tmdb_image_cache_agent.start_singleton()
    except Exception as e:
        logger.warning("Failed to start TMDB image cache agent: %s", e)

    # Phase D.4: backfill TMDB genres into library_entries so the PPV
    # channel + Movies page can filter by genre. Movies-first; uses
    # the genre_ids/genres TMDB already returns (no extra API calls
    # beyond a cached search + detail lookup). Master-only.
    try:
        from krevon import genre_backfill_agent
        genre_backfill_agent.start_singleton()
    except Exception as e:
        logger.warning("Failed to start genre backfill agent: %s", e)

    # Media segments (intro/credits via chromaprint) — one season per
    # tick, feeds skip-intro + the credits-timed Up Next card. Master-
    # only like the other library agents.
    try:
        from krevon import media_segments_agent
        media_segments_agent.start_singleton()
    except Exception as e:
        logger.warning("Failed to start media segments agent: %s", e)

    # Library transcripts (Whisper on the GPU, subprocess batches) —
    # Phase 2 substrate for transcript-aware break judging. Optional:
    # idles quietly when faster-whisper isn't installed.
    try:
        from krevon import transcripts_agent
        transcripts_agent.start_singleton()
    except Exception as e:
        logger.warning("Failed to start transcripts agent: %s", e)

    # Break judgment (Phase 3 rung 1) — the local LLM reads the
    # transcript around each candidate break boundary and rules
    # ACT_BREAK / SCENE_SEAM / MID_SCENE; the schedule picker vetoes
    # confident MID_SCENE cuts and prefers proven act-outs. Trails
    # the transcripts agent; idles without the Ollama endpoint.
    try:
        from krevon import break_judge_agent
        break_judge_agent.start_singleton()
    except Exception as e:
        logger.warning("Failed to start break judge agent: %s", e)

    # English subtitles for foreign-language episodes — the local LLM
    # translates each one's Whisper transcript into <video>.en.srt
    # (2026-11-21, Russian shows). Same GPU manners as the judge.
    try:
        from krevon import subtitle_translate_agent
        subtitle_translate_agent.start_singleton()
    except Exception as e:
        logger.warning("Failed to start subtitle translate agent: %s", e)

    # Waiting work that is not getting done (a job that never gets its
    # turn looks idle and healthy from the inside — transcription stood
    # still for a week that way, 2026-11-21..28). Looks at the queues
    # from the outside and warns.
    try:
        from krevon import queue_watch
        queue_watch.start_singleton()
    except Exception as e:
        logger.warning("Failed to start queue watch: %s", e)

    # Content verification — proves title-less episode files are
    # numbered right by matching TMDB guest-character names against
    # their transcripts. CPU-only; trails the transcripts agent.
    try:
        from krevon import content_verify_agent
        content_verify_agent.start_singleton()
    except Exception as e:
        logger.warning("Failed to start content verify agent: %s", e)

    # Incoming queue — uploads in media/incoming are identified
    # (title, number, soundtrack vs the library, copy quality) and
    # queued for filing (docs/Krevon-Library-Import-Kickoff.md).
    try:
        from krevon import incoming_agent
        incoming_agent.start_singleton()
    except Exception as e:
        logger.warning("Failed to start incoming agent: %s", e)

    # Nightly library health pass (audit checks + incremental decode
    # check) → Library Admin → Health.
    try:
        from krevon import library_health_agent
        library_health_agent.start_singleton()
    except Exception as e:
        logger.warning("Failed to start library health agent: %s", e)

    # Phase D.2.2: auto-fetch subtitles from OpenSubtitles for files
    # with NO subs at all (no sidecar, no embedded text). Runs ahead
    # of the OCR agent in product priority — human-translated subs
    # beat OCR'd-from-bitmap quality. No-op when OpenSubtitles isn't
    # configured (Features → Subtitles).
    try:
        from krevon import subtitle_fetch_agent
        subtitle_fetch_agent.start_singleton()
    except Exception as e:
        logger.warning("Failed to start subtitle fetch agent: %s", e)

    # Phase D.2.1: OCR PGS subtitle tracks on image-only files into
    # .srt sidecars. Background, paced (per-tick cap; one PGS rip
    # can take a minute+ on a feature-length film). Master-only.
    try:
        from krevon import subtitle_ocr_agent
        subtitle_ocr_agent.start_singleton()
    except Exception as e:
        logger.warning("Failed to start subtitle OCR agent: %s", e)

    # "Coming Up Next" bumper: render the dynamic end-of-block promos
    # out-of-band for upcoming program boundaries on stations with the
    # per-station `coming_up_bumper` toggle. Idle unless that toggle is
    # set AND library_roots["Bumpers"] is configured — fully inert by
    # default. Master-only.
    try:
        from krevon import coming_up_bumper_agent
        coming_up_bumper_agent.start_singleton()
    except Exception as e:
        logger.warning("Failed to start coming-up bumper agent: %s", e)

    # Krevon's own on-TV screens (Station ID, Goodnight, Off-air,
    # Stand-by) rendered per station into runtime/screens/ for the TVs
    # to sync (release review 2026-11-28). Master-only; paced, niced,
    # never while the master is busy.
    try:
        from krevon import screens_agent
        screens_agent.start_singleton()
    except Exception as e:
        logger.warning("Failed to start screens agent: %s", e)

    # The Mac and Windows server apps start again when the computer's time
    # zone changes, so schedules and the Guide follow it (2026-12-03).
    try:
        from krevon import clock_watch
        clock_watch.start_singleton()
    except Exception as e:
        logger.warning("Failed to start the time zone watch: %s", e)

    # Mac player updates relayed from Krevon's release site, so the
    # household's Macs update from this server only (decision
    # 2026-11-28). Once a day at most; silent until a release location
    # is set, and while setup is unfinished.
    try:
        from krevon import mac_update_relay
        mac_update_relay.start_singleton()
    except Exception as e:
        logger.warning("Failed to start Mac update relay: %s", e)

    # The same for Windows TVs (2026-11-30): only the Windows build this
    # server release names (krevon/client_builds.py).
    try:
        from krevon import windows_update_relay
        windows_update_relay.start_singleton()
    except Exception as e:
        logger.warning("Failed to start Windows update relay: %s", e)

    # Is there a newer Krevon for this server? Servers never update
    # themselves; the owner is told (portal banner, TV notice) and runs
    # ./krevon-server update (2026-11-30). Once a day at most.
    try:
        from krevon import server_update_check
        server_update_check.start_singleton()
    except Exception as e:
        logger.warning("Failed to start server update check: %s", e)

    # Music-video info enricher — auto-tags music videos on stations with
    # the music_video_info toggle (IMVDb + MusicBrainz → MTV strap data).
    try:
        from krevon import music_video_enrich_agent
        music_video_enrich_agent.start_singleton()
    except Exception as e:
        logger.warning("Failed to start music-video enrich agent: %s", e)

    # v1.5 — Periodic library rescan agent. Walks library_roots on a
    # timer (default hourly), picks up new files + prunes deletions
    # automatically. Together with airtime_credit_agent these mean
    # the user never has to think about catalog/library maintenance —
    # files appear and disappear from the schedule on their own as
    # the disk changes.
    try:
        from krevon import library_agent
        library_agent.start_singleton()
    except Exception as e:
        logger.warning("Failed to start library rescan agent: %s", e)

    # 2026-05-11 — In-app scheduled-tasks framework. Heartbeat agent
    # ticks every 60s and dispatches due tasks registered via
    # `housekeeping_registry`. Schema lives in housekeeping_tasks;
    # see `krevon/housekeeping_io.py` + `krevon/housekeeping_agent.py`.
    #
    # First consumer: orphan_sequence_sweep — fires daily at 03:00
    # master-local time, cleaning up named_sequence rows that have no
    # corresponding day_block authoring AND aren't referenced by any
    # liquid_blocks (the safety guard added in `af30a5e`).
    try:
        from krevon import housekeeping_io, housekeeping_agent
        housekeeping_io.init_schema()
        # Import the registration module(s) so handlers register at
        # boot time. Each module that owns a task exports
        # `register_housekeeping_tasks()` to do its own setup. Each
        # gets its OWN try: one failing registration used to stop the
        # rest AND the agent — nightly DB maintenance silently never
        # ran (wide review 2026-10-01).
        import importlib
        for _mod in ("krevon.sequence_housekeeping", "krevon.exports.tvguide",
                     "krevon.transcode_quarantine", "krevon.db_maintenance"):
            try:
                importlib.import_module(_mod).register_housekeeping_tasks()
            except Exception as e:  # noqa: BLE001
                logger.warning("Housekeeping task registration failed for "
                               "%s (others continue): %s", _mod, e)
        housekeeping_agent.start_singleton()
    except Exception as e:
        logger.warning(
            "Failed to start housekeeping agent (continuing without "
            "scheduled tasks): %s", e,
        )

    # Start the daily auto-backup agent. Reads the configured hour
    # from main_config.json (key: backup_auto_hour, 0-23, default 3
    # = 03:00 local). Survives without the key — starts at default
    # silently. Disabled entirely by setting the key to a negative
    # number, for installs that handle backups out of band.
    try:
        from krevon.backup_auto_agent import BackupAutoAgent
        backup_hour = int(conf.get("backup_auto_hour", 3))
        if backup_hour < 0:
            logger.info("Daily auto-backup disabled by config (backup_auto_hour=%d)", backup_hour)
        else:
            backup_agent = BackupAutoAgent(hour=backup_hour)
            backup_agent.start()
    except Exception as e:
        logger.warning("Failed to start daily auto-backup agent: %s", e)

    # The web app itself. The master has no player of its own, so there
    # is no queue to send player commands to.
    from krevon.server.server import fapi, hide_status_polls_from_access_log
    from fastapi.staticfiles import StaticFiles
    import uvicorn

    fapi.state.player_command_queue = None
    hide_status_polls_from_access_log()

    # The portal's own files, and the guide videos straight from
    # runtime/ (made on a first start, when it is not there yet).
    guide_videos = os.path.join("runtime", "guide_videos")
    os.makedirs(guide_videos, exist_ok=True)
    # The portal's pages are shipped with the code, which the Mac and
    # Windows server apps keep apart from the folder the server runs in.
    from krevon.server.server import STATIC_DIR
    fapi.mount("/static", StaticFiles(directory=STATIC_DIR, html="true"), name="static")
    fapi.mount("/guide_videos", StaticFiles(directory=guide_videos), name="guide_videos")
    # Music channel album art (scanner + MusicBrainz enricher write
    # <sha1>.jpg files here). The /runtime/music_art/{filename}
    # route registered in server.py handles serving — it tries
    # the local file first, falls back to master-proxy on player
    # boxes. Just make sure the dir exists here so the scanner's
    # first write doesn't fail.
    os.makedirs("runtime/music_art", exist_ok=True)
    # Channel logos for the on-screen info banner. Operator uploads
    # land here via /system/channel_logos/upload; the existing
    # /runtime/<file> static route serves them. mkdir on boot so a
    # fresh install can accept the first upload without a 500.
    os.makedirs("runtime/channel_logos", exist_ok=True)

    host = args.host or conf.get("server_host", "0.0.0.0")
    port = args.port or conf.get("server_port", 7979)

    logger.info("Starting server at http://%s:%d", host, port)
    logger.info("Role: master (headless, no player)")
    logger.info("Web portal: http://%s:%d/", host, port)

    # A stop (SIGTERM from the Mac app, Ctrl-C) must still run the
    # finally below that stops the helper processes (supervisor_watch).
    from krevon import supervisor_watch
    supervisor_watch.exit_on_sigterm()
    stop_file = os.environ.get("KREVON_STOP_FILE")
    app_pid = supervisor_watch.supervisor_pid()
    if not stop_file and not app_pid:
        try:
            uvicorn.run(fapi, host=host, port=int(port),
                        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_S)
        finally:
            _stop_helpers()
        return
    # The Windows server app asks for a clean stop by creating the stop
    # file: its tray has no console to send the server a Ctrl-Break, and
    # killing it would cut off whatever it was writing (2026-11-30). And
    # either app gone (KREVON_SUPERVISOR_PID) stops the server too.
    import threading
    server = uvicorn.Server(uvicorn.Config(
        fapi, host=host, port=int(port),
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_S))
    if stop_file:
        try:
            os.remove(stop_file)
        except OSError:
            pass
    watch = supervisor_watch.SupervisorWatch(app_pid) if app_pid else None
    threading.Thread(target=supervisor_watch.watch_for_stop,
                     args=(server, stop_file, watch, logger),
                     name="Krevon-stop-watch", daemon=True).start()
    try:
        server.run()
    finally:
        _stop_helpers()


def _stop_helpers(grace: float = 5.0) -> None:
    """End the helper processes this server started when it stops
    (krevon/process_exit.py; on Windows a transcription batch outlived
    the server and held files the installer had to replace, 2026-12-02)."""
    from krevon import process_exit
    process_exit.stop_helpers(grace)


if __name__ == "__main__":
    main()
