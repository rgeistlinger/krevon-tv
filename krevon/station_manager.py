"""The station list every part of Krevon reads.

Every ``StationManager()`` shares one set of attributes, so whoever
creates one first loads everything and the rest see the same thing:

* ``stations`` — every station from confs/, sorted by channel number,
  prepared by StationIO (defaults, _has_catalog / _has_schedule) and,
  for standard stations, with each slot's tags carried into the
  following slots (SlotReader.smooth_tags);
* ``station_by_name`` / ``station_by_channel`` — lookups;
* ``server_conf`` — main_config.json checked by MainConfig, with the
  API keys from the environment or runtime/secrets.json laid over it;
* ``guide_config`` — the Guide station, if there is one;
* saving and removing a station, after which the list is reloaded.

A reload builds the new list on the side and swaps it in under
``_lock``, so a reader sees either the old list or the new one, never
half of each.
"""
import logging
import os
import sys
import threading

from krevon.slot_reader import SlotReader
from krevon.station_io import StationIO


def _log():
    return logging.getLogger("STATIONMANAGER")


def _smooth_standard_stations(stations):
    """Replace each standard station in ``stations`` (in place) by its
    copy with tags carried through slot boundaries."""
    for position, station in enumerate(stations):
        if station["network_type"] == "standard":
            stations[position] = SlotReader.smooth_tags(station)


class StationManager(object):
    # Every instance's __dict__ is this one dict (tests reset it, by this
    # name, to start from nothing).
    __we_are_all_one = {}
    _initialized = False
    # Two threads creating the first StationManager at start-up must not
    # both load: that doubled the work and could leave the indexes and
    # the list out of step (2026-05-03).
    _init_lock = threading.Lock()

    # Read from outside: keep.
    stations = []
    no_catalog = {"guide", "streaming", "web", "music", "emulator"}
    no_schedule = {"guide", "streaming", "web", "music", "emulator"}

    def __new__(cls, *args, **kwargs):
        instance = super(StationManager, cls).__new__(cls, *args, **kwargs)
        instance.__dict__ = cls.__we_are_all_one
        return instance

    def __init__(self):
        self.__dict__ = self.__we_are_all_one
        if self._initialized:
            return
        with self._init_lock:
            if self._initialized:
                return
            self._initialized = True
            # Taken by anything that changes stations and the two indexes
            # together (a reload's swap); a single read needs no lock.
            self._lock = threading.RLock()
            # A list put on the class beforehand is used as it is.
            if not len(self.stations):
                self._load_everything()
            self._finish_first_load()

    def _load_everything(self):
        self.station_io = StationIO()
        self.server_conf = {}   # filled by load_main_config
        self._name_index, self._number_index = {}, {}
        self.load_main_config()
        self.load_json_stations()

    def _finish_first_load(self):
        """Smooth the standard stations' tags and check the Guide.

        The indexes were built before the smoothing and keep pointing at
        the stations as loaded until the first reload; that has always
        been so and is kept."""
        self.guide_config = None
        for position, station in enumerate(self.stations):
            kind = station["network_type"]
            if kind == "standard":
                self.stations[position] = SlotReader.smooth_tags(station)
            elif kind == "guide":
                self.guide_config = station
                self._check_guide(station)

    def _check_guide(self, station):
        """A TV checks its Guide's settings once at start (the master has
        no screen and skips it). Only a Guide that cannot be drawn stops
        the start; missing pictures or music are warnings, because they
        often arrive with the next sync and the Guide skips them."""
        root = logging.getLogger()
        if os.environ.get("KREVON_HEADLESS"):
            root.info("Headless mode — skipping guide channel validation")
            return
        root.info("Loading and checking guide channel")
        from krevon.guide_settings import check_guide_settings

        fatal, warnings = check_guide_settings(station)
        # A new TV gets the Guide's pictures and music with its first
        # sync: missing until then is expected, not a warning (2026-11-29).
        note = root.warning
        try:
            from krevon import sync_progress
            # A player, or a TV not set up yet (no role): only a server
            # (master / standalone) has these files without syncing.
            if (self.server_conf.get("role") in (None, "", "player")
                    and not sync_progress.has_synced(self.server_conf.get("db_path"))):
                note = root.info
            # Nor before its setup is finished, whatever role the shipped
            # config names (2026-12-05: a fresh Windows TV warned about
            # jazz0.mp3 on every start until it was set up).
            from krevon import setup_state
            if setup_state.is_setup_required():
                note = root.info
        except Exception:  # noqa: BLE001
            pass
        for text in warnings:
            note("Guide channel config warning: %s", text)
        if fatal:
            root.error("Fatal errors in Guide Channel configuration:")
            for text in fatal:
                root.error(text)
            root.error("Please check your configuration and try again.")
            sys.exit(-1)
        if warnings:
            root.info("Guide channel checks completed (%d warning(s) — continuing)",
                      len(warnings))
        else:
            root.info("Guide channel checks completed.")

    # ---- lookups ---------------------------------------------------------

    def station_by_name(self, name):
        return self._name_index.get(name)

    def station_by_channel(self, channel_number):
        return self._number_index.get(channel_number)

    def index_from_channel(self, channel):
        """Position in ``stations`` of the first station on ``channel``."""
        return next((position for position, station in enumerate(self.stations)
                     if station["channel_number"] == channel), None)

    def get_day_parts(self):
        return self.server_conf["day_parts"]

    def load_main_config(self):
        """Load and validate confs/main_config.json via the pydantic
        ``MainConfig`` model, then populate ``self.server_conf``.

        Validation errors are logged with full detail and cause the
        process to exit (same behavior as the previous manual loader).
        Unknown keys trigger a WARNING but do not abort.

        After the config is loaded the TMDB API key precedence chain
        (env var > secrets file > main_config value) is applied so
        downstream callers can just read ``server_conf["tmdb_api_key"]``.
        """
        from krevon.main_config_schema import MainConfig
        from pydantic import ValidationError

        _l = logging.getLogger("STATIONMANAGER")
        raw = self.station_io.load_main_config()
        # What the file itself says about features, before the schema
        # fills in defaults — for an add-on's switch a TV needs to know
        # whether it was switched off or just never mentioned.
        self._file_features = (raw.get("features")
                               if isinstance(raw, dict) else None)

        try:
            if raw is not None:
                config = MainConfig.model_validate(raw)
            else:
                config = MainConfig()  # all defaults
                # A TV not set up yet listens on the players' port, so it
                # can start beside a server on 7979 (listen_port).
                from krevon import listen_port
                config.server_port = listen_port.default_port()

            # Warn on unknown keys (same behavior as before, but now
            # driven by pydantic's model_extra instead of a manual
            # whitelist loop).
            config.warn_unknown_keys(_l)

            # Log loaded title patterns (matches previous log output).
            if config.title_patterns:
                for tp in config.title_patterns:
                    desc = tp.description or tp.pattern
                    _l.info("Loaded custom title pattern: %s", desc)
                _l.info("Loaded %s custom title pattern(s)", len(config.title_patterns))

            # Build the server_conf dict that the rest of the codebase reads.
            previous = getattr(self, "server_conf", None) or {}
            self.server_conf = config.to_server_conf()
            # The library key a TV fetched from its master lives only in
            # this dict (krevon/media_secret_refresh.py) — never in the
            # config file. Every sync ends by reloading the config, which
            # used to drop it: the first sync after a start still had the
            # old dict in hand, every later one asked the master for the
            # user list without the key and got a 401 (found 2026-11-28 by
            # the clean-install test, confirmed on three TVs). Carry it
            # over, unless the TV now points at a different master.
            kept = (previous.get("cached_media_secret") or "").strip()
            if (kept and not (self.server_conf.get("cached_media_secret") or "").strip()
                    and (previous.get("master_url") or "") == (self.server_conf.get("master_url") or "")):
                self.server_conf["cached_media_secret"] = kept

        except ValidationError as e:
            _l.error("=" * 60)
            _l.error("main_config.json validation failed:")
            for err in e.errors():
                loc = " -> ".join(str(x) for x in err["loc"])
                _l.error("  %s: %s", loc, err["msg"])
            _l.error("=" * 60)
            exit(-1)
        except Exception as e:
            _l.exception("Error loading main config from %s: %s",
                         self.station_io.main_config_path, e)
            exit(-1)

        # TMDB API key precedence, highest wins:
        #   1. KREVON_TMDB_API_KEY env var (systemd EnvironmentFile case)
        #   2. runtime/secrets.json (UI-managed, not committed, 0600)
        #   3. tmdb_api_key in main_config.json (legacy)
        try:
            from krevon.secrets_store import get_tmdb_key as _get_tmdb_secret
            secrets_tmdb = _get_tmdb_secret()
        except Exception as _e:
            _l.warning("Could not read secrets store: %s", _e)
            secrets_tmdb = None

        env_tmdb = os.environ.get("KREVON_TMDB_API_KEY")
        main_config_tmdb = self.server_conf.get("tmdb_api_key")

        if env_tmdb:
            self.server_conf["tmdb_api_key"] = env_tmdb
            extras = []
            if secrets_tmdb and secrets_tmdb != env_tmdb:
                extras.append("overriding runtime/secrets.json")
            if main_config_tmdb and main_config_tmdb != env_tmdb:
                extras.append("overriding main_config.json")
            tail = (" (%s)" % "; ".join(extras)) if extras else ""
            _l.info("TMDB API key loaded from KREVON_TMDB_API_KEY env var%s", tail)
        elif secrets_tmdb:
            self.server_conf["tmdb_api_key"] = secrets_tmdb
            if main_config_tmdb and main_config_tmdb != secrets_tmdb:
                _l.info(
                    "TMDB API key loaded from runtime/secrets.json "
                    "(overriding main_config.json)"
                )
            else:
                _l.info("TMDB API key loaded from runtime/secrets.json")
        elif main_config_tmdb:
            _l.info("TMDB API key loaded from main_config.json")

        # IMVDb app key — same precedence as TMDB (env > secrets.json >
        # main_config). Used by the music-video info enricher.
        try:
            from krevon.secrets_store import get_imvdb_key as _get_imvdb_secret
            secrets_imvdb = _get_imvdb_secret()
        except Exception as _e:
            secrets_imvdb = None
        env_imvdb = os.environ.get("KREVON_IMVDB_API_KEY")
        if env_imvdb:
            self.server_conf["imvdb_api_key"] = env_imvdb
            _l.info("IMVDb API key loaded from KREVON_IMVDB_API_KEY env var")
        elif secrets_imvdb:
            self.server_conf["imvdb_api_key"] = secrets_imvdb
            _l.info("IMVDb API key loaded from runtime/secrets.json")
        elif self.server_conf.get("imvdb_api_key"):
            _l.info("IMVDb API key loaded from main_config.json")

        # Discogs token — same precedence (env > secrets.json > main_config).
        # PRIMARY album/label source for the music-video info enricher.
        try:
            from krevon.secrets_store import get_discogs_token as _get_discogs_secret
            secrets_discogs = _get_discogs_secret()
        except Exception as _e:
            secrets_discogs = None
        env_discogs = os.environ.get("KREVON_DISCOGS_TOKEN")
        if env_discogs:
            self.server_conf["discogs_token"] = env_discogs
            _l.info("Discogs token loaded from KREVON_DISCOGS_TOKEN env var")
        elif secrets_discogs:
            self.server_conf["discogs_token"] = secrets_discogs
            _l.info("Discogs token loaded from runtime/secrets.json")
        elif self.server_conf.get("discogs_token"):
            _l.info("Discogs token loaded from main_config.json")

        # TheTVDB v4 key — same precedence (env > secrets.json >
        # main_config). Third opinion in episode title matching.
        try:
            from krevon.secrets_store import get_tvdb_key as _get_tvdb_secret
            secrets_tvdb = _get_tvdb_secret()
        except Exception:
            secrets_tvdb = None
        env_tvdb = os.environ.get("KREVON_TVDB_API_KEY")
        if env_tvdb:
            self.server_conf["tvdb_api_key"] = env_tvdb
            _l.info("TVDB API key loaded from KREVON_TVDB_API_KEY env var")
        elif secrets_tvdb:
            self.server_conf["tvdb_api_key"] = secrets_tvdb
            _l.info("TVDB API key loaded from runtime/secrets.json")
        elif self.server_conf.get("tvdb_api_key"):
            _l.info("TVDB API key loaded from main_config.json")

    def load_json_stations(self):
        """Load every station, sorted by channel number, apply the feature
        switches and build the indexes. Not being able to load the list
        at all stops Krevon."""
        try:
            loaded = self.station_io.load_and_process_all_stations()
            self.stations = sorted(loaded, key=lambda station: station["channel_number"])
            # A switched-off feature hides its station(s); their channel
            # numbers stay reserved.
            self._apply_feature_hidden_overrides()
            # So does a web station whose page this server does not have.
            self._hide_web_stations_without_a_page()
            self._build_indexes()
        except Exception as e:
            _log().error("*" * 60)
            _log().error("Error loading station configurations")
            _log().exception(e)
            _log().error("*" * 60)
            sys.exit(-1)

    def _apply_feature_hidden_overrides(self, stations=None):
        """Apply server_conf.features toggles to per-station hidden flag.

        Reserved channel numbers stay claimed regardless — only the
        runtime `hidden` field changes. Re-enabling a feature later
        flips hidden back to false on the next config reload.

        Pass `stations` to operate on a snapshot list (used by
        `_reload_stations` BEFORE the atomic swap). Default operates
        on `self.stations` in place.

        IMPORTANT: also flips hidden BACK to false when the feature
        is enabled — if it was previously toggled off, the station's
        `hidden` flag stays in memory between reloads (because we
        don't reload the station_conf JSON, just re-process). Without
        the symmetric flip, re-enabling never un-hides.

        Per-feature mapping:
          ppv     → channel 3 (PPV browse + active rentals)
          games   → games_rentals.browse_channel + slot pool range
          music   → all stations with network_type == "music", and
                    Krevon Music (the on-demand music hub, channel 6)
          tvshows → channel 5 (TV Shows on-demand hub)

        Empty / missing `features` dict (legacy installs that predate
        this field) → all features enabled, no overrides applied.
        """
        _l = logging.getLogger("STATIONMANAGER")
        target = stations if stations is not None else self.stations
        features = (self.server_conf or {}).get("features") or {}
        if not isinstance(features, dict):
            return

        # Resolve channel numbers for the feature-bound reserved slots.
        ppv_channel = None
        try:
            from krevon.ppv_bootstrap import PPV_CHANNEL
            ppv_channel = int(PPV_CHANNEL)
        except Exception:  # noqa: BLE001
            pass
        tvshows_channel = None
        try:
            from krevon.tvshows_bootstrap import TVSHOWS_CHANNEL
            tvshows_channel = int(TVSHOWS_CHANNEL)
        except Exception:  # noqa: BLE001
            pass
        studio_channel = None
        try:
            from krevon.studio_bootstrap import STUDIO_CHANNEL
            studio_channel = int(STUDIO_CHANNEL)
        except Exception:  # noqa: BLE001
            pass
        # Krevon Music (ch 6) is a web station, so the network_type
        # test below never matched it: the Music switch named it on the
        # Features page but left it in the guide.
        try:
            from krevon.music_bootstrap import is_music_station as _is_music_hub
        except Exception:  # noqa: BLE001
            def _is_music_hub(_station):
                return False

        # Game channel range is configurable in main_config; pull from
        # the same place game_rentals_pool reads so we stay in sync.
        games_browse = None
        games_slot_lo = None
        games_slot_hi = None
        try:
            gr = (self.server_conf or {}).get("games_rentals") or {}
            games_browse = int(gr.get("browse_channel"))
            games_slot_lo = int(gr.get("slot_channel_base"))
            per_system = int(gr.get("max_slots_per_system") or 5)
            systems = gr.get("systems") or []
            games_slot_hi = games_slot_lo + (per_system * len(systems)) - 1
        except Exception:  # noqa: BLE001
            pass

        ppv_off = features.get("ppv") is False
        games_off = features.get("games") is False
        music_off = features.get("music") is False
        tvshows_off = features.get("tvshows") is False
        studio_off = features.get("studio") is False
        # Channels bound to an add-on's switch. On a master the switch
        # decides. A player's own main_config carries no features (the
        # master's toggles don't sync down), so there only an explicit
        # false IN THE FILE hides the channel: the schema fills an
        # unmentioned switch with its default, so the loaded features
        # can't tell "off" from "never set" (two TVs hid a channel that
        # way, 2026-11-21).
        addon_off = {}
        try:
            from krevon import addons
            addon_off = addons.registry().channels_switched_off(
                features, getattr(self, "_file_features", None),
                (self.server_conf or {}).get("role"))
        except Exception:  # noqa: BLE001
            pass

        flipped_off = 0
        flipped_on = 0
        for station in target:
            ch = station.get("channel_number")
            nt = (station.get("network_type") or "").strip().lower()

            # Is this station BOUND TO a feature toggle? (Adult-loop +
            # operator-hidden stations stay hidden regardless and
            # aren't bound to any of these toggles.)
            bound_off = False
            is_feature_bound = False
            # Game rental SLOT channels are a special case: their
            # hidden flag is managed dynamically by game_rentals_pool
            # (idle slots are hidden; only the slot with an active
            # checkout becomes visible). The features layer is allowed
            # to force-hide them when games is off, but must NEVER
            # auto-unhide them when games is on — that would expose
            # all idle slots in the guide. Tracked with a one-way flag.
            slot_one_way_hide_only = False
            if ppv_channel is not None and ch == ppv_channel:
                is_feature_bound = True
                bound_off = ppv_off
            elif tvshows_channel is not None and ch == tvshows_channel:
                is_feature_bound = True
                bound_off = tvshows_off
            elif studio_channel is not None and ch == studio_channel:
                is_feature_bound = True
                bound_off = studio_off
            elif ch in addon_off:
                is_feature_bound = True
                bound_off = addon_off[ch]
            elif games_browse is not None and ch == games_browse:
                is_feature_bound = True
                bound_off = games_off
            elif games_slot_lo is not None and games_slot_hi is not None \
                    and games_slot_lo <= (ch or -1) <= games_slot_hi:
                is_feature_bound = True
                bound_off = games_off
                slot_one_way_hide_only = True
            elif nt == "music" or _is_music_hub(station):
                is_feature_bound = True
                bound_off = music_off

            if not is_feature_bound:
                continue   # not our concern — leave hidden flag alone

            currently_hidden = bool(station.get("hidden"))
            if bound_off and not currently_hidden:
                station["hidden"] = True
                flipped_off += 1
                _l.info(
                    "feature-toggle hidden: ch=%s name=%s",
                    ch, station.get("network_name"),
                )
            elif not bound_off and currently_hidden and not slot_one_way_hide_only:
                # Feature re-enabled — un-hide. (We only auto-unhide
                # feature-bound stations; operator-set hidden=true on
                # non-feature stations stays untouched.)
                station["hidden"] = False
                flipped_on += 1
                _l.info(
                    "feature-toggle un-hidden: ch=%s name=%s",
                    ch, station.get("network_name"),
                )

        if flipped_off or flipped_on:
            _l.info(
                "feature-toggle: hid %d, un-hid %d stations",
                flipped_off, flipped_on,
            )

    # Stations already reported by _hide_web_stations_without_a_page —
    # one line per station per process, not one per reload.
    _pageless_reported: set = set()

    def _hide_web_stations_without_a_page(self, stations=None):
        """Hide a web station whose page this server does not have.

        A web station's ``web_url`` may name one of the server's own
        pages (``/static/...``). If that file is neither in the static
        folder nor served by an installed add-on, tuning the channel
        would show an error page — the usual cause is a station an
        add-on created on a server where the add-on is no longer
        installed. The station is hidden (the file is not touched; it
        still shows on the Stations page, where it can be deleted) and
        one INFO line says so. It comes back by itself when the page
        does.

        Only on a server that serves its own pages: a TV that follows
        a master gets every page from the master.
        """
        if (self.server_conf or {}).get("role") == "player":
            return
        target = stations if stations is not None else self.stations
        try:
            from krevon import addons
            reg = addons.registry()
        except Exception:  # noqa: BLE001
            return
        static_root = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   "server", "static")
        for station in target:
            if (station.get("network_type") or "").strip().lower() != "web":
                continue
            url = (station.get("web_url") or "").strip()
            if not url.startswith("/static/"):
                continue
            path = url.split("?", 1)[0].split("#", 1)[0]
            if ".." in path:
                continue
            if os.path.exists(os.path.join(static_root, path[len("/static/"):])) \
                    or reg.page_file(path):
                continue
            if not station.get("hidden"):
                station["hidden"] = True
            key = (station.get("network_name"), path)
            if key not in StationManager._pageless_reported:
                StationManager._pageless_reported.add(key)
                logging.getLogger("STATIONMANAGER").info(
                    "station %r (channel %s) shows %s, a page this server "
                    "does not have — hidden. It usually belongs to an "
                    "add-on that is not installed here; install the add-on "
                    "or delete the station.",
                    station.get("network_name"),
                    station.get("channel_number"), path)

    def _build_indexes(self):
        """By name and by channel number; a later station with the same
        key wins."""
        self._name_index = {s["network_name"]: s for s in self.stations}
        self._number_index = {s["channel_number"]: s for s in self.stations}

    # ---- saving and removing ----------------------------------------------

    def write_station_config(self, network_name, config_data, is_update=False):
        """Check and save a station (StationIO.save_station_config), then
        reload the list: ``(ok, message, file_path)``."""
        ok, message, file_path = self.station_io.save_station_config(
            network_name, config_data, self.stations, is_update)
        if ok:
            self._reload_stations()
        return ok, message, file_path

    def delete_station_config(self, network_name):
        """Remove a station: its database rows first, then its file, then
        reload, then sweep up any rows an agent added in between."""
        # Rows go while the file still exists: if their cleanup fails (a
        # locked database), the delete is refused and can be retried. The
        # file going first used to leave the rows behind for good, for a
        # new station of the same name to inherit (review 2026-10-03 P12).
        if self.station_by_name(network_name) is not None:
            failed = self._cleanup_station_data(network_name)
            if failed:
                return False, (
                    f"Couldn't remove {network_name}'s schedule data "
                    f"({', '.join(failed)}) — the station is still here; "
                    "try again in a minute.")

        ok, message = self.station_io.remove_station_config(network_name, self.stations)
        if ok:
            self._reload_stations()
            self._cleanup_station_data(network_name)
        return ok, message

    def _cleanup_station_data(self, network_name):
        """Remove all database rows belonging to a deleted station.

        The three IO classes (CatalogIO, LiquidIO, SequenceIO) auto-
        resolve their db_path from StationManager's server_conf in
        their no-arg __init__. An older signature took an explicit
        db_path positional arg — that was removed during the v1.5
        Universal Library refactor but the call sites here weren't
        updated until 2026-04-24. Until then, every station deletion
        silently fell through with three TypeError WARNINGs and left
        orphan catalog/schedule/sequence rows behind.

        Returns the names of the steps that failed (empty: all done).
        """
        from krevon import scheduler
        # Under the station's lock, like every schedule writer: a build
        # running alongside would otherwise write blocks back for a
        # station that is going away.
        with scheduler.station_lock(network_name):
            return self._cleanup_station_data_locked(network_name)

    def _cleanup_station_data_locked(self, network_name):
        _l = logging.getLogger("STATIONMANAGER")
        failed = []

        try:
            from krevon.catalog_io import CatalogIO
            cio = CatalogIO()
            cio.delete_all_entries_for_station(network_name)
            _l.info("Deleted catalog entries for station '%s'", network_name)
        except Exception as e:
            _l.warning("Failed to delete catalog entries for '%s': %s", network_name, e)
            failed.append("catalog")

        try:
            from krevon.liquid_io import LiquidIO
            lio = LiquidIO()
            lio.delete_liquid_blocks(network_name)
            _l.info("Deleted schedule blocks for station '%s'", network_name)
        except Exception as e:
            _l.warning("Failed to delete schedule blocks for '%s': %s", network_name, e)
            failed.append("schedule")

        try:
            from krevon.sequence_io import SequenceIO
            sio = SequenceIO()
            sio.delete_sequences_for_station(network_name)
            _l.info("Deleted sequences for station '%s'", network_name)
        except Exception as e:
            _l.warning("Failed to delete sequences for '%s': %s", network_name, e)
            failed.append("sequences")

        # All remaining station-keyed tables — dynamically discovered.
        # Replaces the static ROTATION_CASCADE list that historically
        # missed every new station-keyed table added since (most
        # recently schedule_decisions + liquid_blocks_shadow, traced
        # via a stale "Crime TV 2" orphan 2026-05-14 night).
        # The shared helper in ``krevon.station_cascade`` keeps the
        # delete + rename paths in sync — both walk the same dynamic
        # table list.
        try:
            from krevon.liquid_io import LiquidIO as _LiquidIO
            from krevon.db_util import connect_db as _connect_db
            from krevon.station_cascade import cascade_delete
            with _connect_db(_LiquidIO().db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    deleted = cascade_delete(conn, network_name)
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            if deleted:
                _l.info(
                    "Cascade delete for station '%s' touched %d table(s): %s",
                    network_name, len(deleted),
                    ", ".join(f"{t}={n}" for t, n in deleted.items()),
                )
        except Exception as e:
            _l.warning(
                "Failed to cascade station-keyed delete for '%s': %s",
                network_name, e,
            )
            failed.append("station tables")
        return failed

    def _reload_stations(self):
        """Read main_config.json and every station again and swap the new
        list in.

        The new list, smoothed and with the feature switches applied, and
        its indexes are built first; if anything fails the old list stays
        as it is. The swap itself happens under ``_lock``. Afterwards the
        schedules (LiquidManager) and, on a TV, the media folder map are
        refreshed, so a new station has a schedule entry right away and
        changed library folders apply without a restart."""
        _log().info("Reloading station configurations...")
        try:
            # The feature switches may have changed in main_config.json.
            self.load_main_config()
            fresh = sorted(self.station_io.load_and_process_all_stations(),
                           key=lambda s: s["channel_number"])
            _smooth_standard_stations(fresh)
            self._apply_feature_hidden_overrides(stations=fresh)
            self._hide_web_stations_without_a_page(stations=fresh)
            by_name = {s["network_name"]: s for s in fresh}
            by_number = {s["channel_number"]: s for s in fresh}
        except Exception as e:
            _log().exception("Failed to reload stations, keeping previous snapshot: %s", e)
            return

        with self._lock:
            self.stations = fresh
            self._name_index = by_name
            self._number_index = by_number
        _log().info("Reloaded %s station(s)", len(self.stations))

        # Imported here: liquid_manager imports this module.
        try:
            from krevon.liquid_manager import LiquidManager
            schedules = LiquidManager()
            schedules.reload_schedules()
        except Exception as e:
            _log().warning(
                "Reloaded stations but LiquidManager.reload_schedules() "
                "failed: %s. /summary may temporarily show stale data "
                "until next request that triggers a reload.",
                e,
            )
        try:
            from krevon import media_path
            media_path._refresh_index()
        except Exception:
            pass
