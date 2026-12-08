"""Station files on disk.

Every channel is one JSON file in confs/ (``{"station_conf": {...}}``),
named after the station: lowercase, punctuation dropped, spaces and
dashes turned into "_". This module reads those files, fills in the
optional settings, checks a station before it is saved, writes it
safely (a .bak of the previous version first, then a private temp file
renamed into place) and removes it again. main_config.json lives in the
same folder and has its own locked read-modify-write here.

What the files look like is a contract with every TV and the Mac app,
which sync confs/ as they are: never change how a file is written.
"""
import glob
import json
import logging
import os
import re
import shutil
import tempfile
import threading

from krevon.config_processor import ConfigProcessor


# One writer at a time for main_config.json in this process; see
# StationIO.update_main_config.
_main_config_write_lock = threading.RLock()

# The two messages for a station file that cannot be read during a scan.
_VANISHED = ("Station config %s vanished between directory listing and "
             "open — skipping. Likely an NFS cache lag or a recent delete.")
_NOT_JSON_AT_START = ("Station config %s is not valid JSON: %s. Skipping — "
                      "fix the file and restart krevon (or re-save the "
                      "station from the portal).")
_NOT_JSON = "Station config %s is not valid JSON: %s. Skipping."


def _same_file(a, b):
    """Whether two paths name one file: on Windows "confs/x.json" and
    "confs\\x.json" do, and so do two spellings that differ only in
    capitals (a capitals-only station rename removed the file it had
    just written there, the native Windows run, 2026-11-30)."""
    if a == b:
        return True
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


class StationIO:
    """Reads, checks, writes and removes the station files in confs/."""

    # Optional settings a station gets when its file leaves them out.
    # The order is the order they are added to a loaded station.
    STATION_DEFAULTS = {
        "network_type": "standard",
        "schedule_increment": 30,
        "break_strategy": "standard",
        "commercial_free": False,
        "commercial_pools_exclude_default": False,
        "break_duration": 120,
        "hidden": False,
        "media_filter": "video",
        # The "Coming Up Next" card at the end of a block; takes effect
        # at the station's next schedule regeneration.
        "coming_up_bumper": False,
        # The same card also opens each show's last mid-show break
        # (needs coming_up_bumper; next regeneration).
        "mid_show_promo": False,
        # Song / artist / director / label / year strap over the first
        # and last 15 s of items classified as music videos (others
        # show nothing).
        "music_video_info": False,
        # An episode a few minutes past its slot keeps it; the next show
        # starts a little late and makes it up out of its commercials
        # (scheduler_v2/bleed.py).
        "overrun_bleed": True,
        # When the credits start, TVs shrink them into a box with Up
        # Next around it.
        "squeeze_credits": False,
    }

    # Settings that name a file or folder that should exist.
    FILE_CHECKS = ["content_dir", "sign_off_video", "off_air_video",
                   "standby_image", "be_right_back_media"]

    # Kinds of station with nothing in confs worth scanning for a
    # catalog (unless the station names a content_dir anyway, as PPV
    # does), and kinds that are never laid into a schedule. playlist is
    # time-anchored, so it is scheduled; loop plays its folder in a
    # circle, so it has a catalog but no schedule.
    NO_CATALOG = {"guide", "streaming", "web", "music", "emulator", "playlist"}
    NO_SCHEDULE = {"guide", "streaming", "web", "music", "emulator", "loop"}

    # Kinds whose content_dir, when an old file still has one, is never
    # read, so a missing folder is not worth a warning.
    _CONTENT_DIR_UNUSED = ("web", "guide", "emulator", "music")

    def __init__(self):
        self._l = logging.getLogger("STATIONIO")
        self.confs_dir = "confs/"
        self.main_config_path = "confs/main_config.json"
        # Next to this module, not relative to the working folder: a
        # Windows player runs in its data folder, and the schema was never
        # found there (2026-11-29).
        self.schema_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                        "station_config_schema.json")
        # Files in confs/ that are Krevon's own settings, not stations.
        self._non_station_files = {
            os.path.normpath(p) for p in (self.main_config_path, "confs/genres.json")}

    # ---- names and paths -------------------------------------------------

    def _is_station_file(self, path):
        """False for main_config.json and genres.json."""
        return os.path.normpath(path) not in self._non_station_files

    def normalize_filename(self, network_name):
        """The file name (without .json) a station of this name gets."""
        kept = re.sub(r"[^\w\s-]", "", network_name.lower())
        return re.sub(r"[-\s]+", "_", kept).strip("_")

    def get_config_file_path(self, network_name):
        return self.confs_dir + self.normalize_filename(network_name) + ".json"

    def _listed_files(self):
        # Sorted: glob returns files in the folder's own order, which differs
        # between filesystems, so the station list came back in a different
        # order on GitHub's machines than in the server container (2026-11-29).
        return sorted(p for p in glob.glob(self.confs_dir + "*.json")
                      if self._is_station_file(p))

    # ---- reading -----------------------------------------------------------

    def load_schema(self):
        if not os.path.exists(self.schema_path):
            return None
        with open(self.schema_path) as f:
            return json.load(f)

    def load_main_config(self):
        """main_config.json as a dict, or None when there is none yet.
        A file that cannot be read is logged and the error raised."""
        if not os.path.exists(self.main_config_path):
            return None
        try:
            # UTF-8, as it is written, with or without the byte-order
            # mark Windows tools put in front: PowerShell's Set-Content
            # and older Notepad add one, and the player then read no
            # config at all and fell back to setup (2026-12-03). The
            # locale default (cp1252 on Windows) also misread any
            # non-ASCII path.
            with open(self.main_config_path, encoding="utf-8-sig") as handle:
                return json.load(handle)
        except Exception as problem:
            self._l.error("Error loading main config from %s", self.main_config_path)
            self._l.exception(problem)
            raise

    def update_main_config(self, mutator):
        """Read-modify-write `confs/main_config.json` safely.

        `mutator(cfg)` is called with the parsed dict and either
        returns a new dict (to replace cfg) or mutates `cfg` in place
        and returns None.

        Every page that changes a top-level setting goes through here:
        one lock for all of them in this process, a temp file of its own
        (mkstemp, so even two processes sharing the folder never share a
        temp name), an atomic replace, and the temp removed on failure.
        The lock is held while `mutator` runs, so do slow work (network
        calls) first and pass in the result.

        Nothing is written when the mutator leaves the settings as they
        were: the hourly sync asks on every run, and rewriting an
        unchanged file raced the player process's own settings saves
        (another process, so this lock doesn't cover it).
        """
        with _main_config_write_lock:
            cfg = self.load_main_config() or {}
            if not isinstance(cfg, dict):
                cfg = {}
            before = json.dumps(cfg, sort_keys=True, default=str)
            result = mutator(cfg)
            new_cfg = result if result is not None else cfg
            if json.dumps(new_cfg, sort_keys=True, default=str) == before:
                return new_cfg
            folder = os.path.dirname(self.main_config_path) or "."
            os.makedirs(folder, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(
                prefix=os.path.basename(self.main_config_path) + ".",
                suffix=".tmp", dir=folder)
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                    json.dump(new_cfg, f, indent=2, sort_keys=True)
                # mkstemp makes the file 0600; main_config.json has to stay
                # readable like every other file in confs/ (it kept coming
                # back root-only after a Settings save — 2026-09-30).
                os.chmod(tmp_path, 0o644)
                os.replace(tmp_path, self.main_config_path)
            except Exception:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
                raise
            return new_cfg

    def _read_station_files(self, at_start):
        """(path, parsed JSON) for every station file in confs/.

        A file that disappears between the listing and the read (NFS
        lag, a delete from the portal) and a file that is not JSON are
        skipped with a warning: one bad file must never stop the others
        from loading. Anything else is logged; when ``at_start`` it is
        also raised."""
        for path in self._listed_files():
            try:
                with open(path) as handle:
                    data = json.load(handle)
            except FileNotFoundError:
                self._l.warning(_VANISHED, path)
            except json.JSONDecodeError as problem:
                self._l.warning(_NOT_JSON_AT_START if at_start else _NOT_JSON, path, problem)
            except Exception as problem:
                self._l.error("Error loading station configuration: %s", path)
                self._l.exception(problem)
                if at_start:
                    raise
            else:
                yield path, data

    def load_all_station_configs(self):
        """Every station file as ``{"config": ..., "filename": ...}``."""
        return [{"config": data, "filename": path}
                for path, data in self._read_station_files(at_start=True)]

    def list_raw_station_configs(self):
        """Every station file's JSON exactly as it is on disk."""
        return [data for _path, data in self._read_station_files(at_start=False)]

    def find_config_by_network_name(self, network_name):
        """Path of the file whose station is called ``network_name`` (the
        file name need not match the name), or None."""
        for path in self._listed_files():
            try:
                with open(path) as handle:
                    data = json.load(handle)
                conf = data.get("station_conf") if isinstance(data, dict) else None
                if isinstance(conf, dict) and conf.get("network_name") == network_name:
                    self._l.info("Found configuration for '%s' in: %s", network_name, path)
                    return path
            except (OSError, json.JSONDecodeError, KeyError) as e:
                self._l.debug("Skipping %s during search: %s", path, e)
        return None

    def read_raw_station_config(self, network_name):
        """``(ok, data, error)`` for one station's file, unprocessed."""
        path = self.find_config_by_network_name(network_name)
        if path is None:
            return False, None, f"Station '{network_name}' not found"
        try:
            with open(path) as handle:
                return True, json.load(handle), None
        except Exception as problem:
            self._l.error("Error reading configuration file: %s", path)
            self._l.exception(problem)
            return False, None, "Failed to read configuration: " + str(problem)

    # ---- loading stations ------------------------------------------------

    def _content_dir_unused(self, station_conf):
        """A library station takes its programmes from the library, and
        some kinds never scan a folder: their content_dir is a leftover."""
        kind = (station_conf.get("network_type") or "").strip().lower()
        return bool(station_conf.get("uses_library")) or kind in self._CONTENT_DIR_UNUSED

    def _prepare_station(self, config_data, filename):
        """The station as the rest of Krevon sees it: settings
        normalised, defaults filled in, and the _has_catalog /
        _has_schedule flags added. Updates ``config_data`` in place."""
        conf = ConfigProcessor.preprocess(config_data["station_conf"])
        config_data["station_conf"] = conf

        # Date-range station loading was retired on 2026-04-23; the
        # Programming Overlay does seasonal content now.
        if conf.get("active_rules"):
            self._l.warning(
                "Station %s has 'active_rules' set — this field was sunsetted "
                "2026-04-23. The station now loads unconditionally. Use "
                "Programming Overlay (slot overrides + Pool Calendar) for "
                "seasonal content instead.", filename,
            )

        for key, value in self.STATION_DEFAULTS.items():
            if key not in conf:
                conf[key] = value
        # The three-way Commercials setting and the commercial_free flag
        # the rest of Krevon reads, agreeing (krevon/commercials_mode.py).
        # A file without the setting loads exactly as it always did.
        if "commercials" in conf:
            from krevon import commercials_mode
            commercials_mode.normalize(conf)

        # A missing file only gets a warning: the station must still load
        # (and stay editable) before its folder or media are in place.
        # On a TV, paths under /app/ are the master container's and are
        # translated when played, so they are not checked there.
        on_master = os.path.isdir("/app")
        skip_content_dir = self._content_dir_unused(conf)
        for key in self.FILE_CHECKS:
            if key not in conf or (key == "content_dir" and skip_content_dir):
                continue
            target = conf[key]
            in_container = isinstance(target, str) and target.startswith("/app/")
            if (on_master or not in_container) and not os.path.exists(target):
                self._l.warning(f"{filename}: '{key}' path does not exist yet: "
                                f"{target} (station will still load)")

        # A station with a content_dir has a catalog whatever its kind:
        # PPV is a web station but its movies must be taggable and
        # schedulable through the Programming Overlay.
        kind = conf["network_type"]
        conf["_has_catalog"] = kind not in self.NO_CATALOG or bool(conf.get("content_dir"))
        conf["_has_schedule"] = kind not in self.NO_SCHEDULE

        # uses_library is only ever set by the file itself; absent means
        # the station's own catalog.
        if "uses_library" in conf:
            conf["uses_library"] = bool(conf["uses_library"])
        return conf

    def load_and_process_all_stations(self):
        """Every station, prepared. A station that fails to prepare is
        logged and left out, so the others stay loaded and editable."""
        stations = []
        for item in self.load_all_station_configs():
            path = item["filename"]
            try:
                station = self._prepare_station(item["config"], path)
            except Exception as problem:
                rule = "*" * 60
                self._l.error(rule)
                self._l.error("Error loading station configuration: %s", path)
                self._l.error("Skipping this station - other stations will still load.")
                self._l.exception(problem)
                self._l.error(rule)
            else:
                if station:
                    stations.append(station)
        return stations

    # ---- checking and saving --------------------------------------------

    def validate_station_config(self, config_data):
        """``(ok, errors)`` for a station about to be saved: the wrapper,
        the two required settings and the JSON schema. Missing files are
        only logged."""
        if "station_conf" not in config_data:
            return False, ["Configuration must have a 'station_conf' top-level key"]
        conf = config_data["station_conf"]
        errors = [f"'{key}' is required"
                  for key in ("network_name", "channel_number") if key not in conf]

        errors += self._schema_problems(config_data)

        skip_content_dir = self._content_dir_unused(conf)
        for key in self.FILE_CHECKS:
            if key not in conf or (key == "content_dir" and skip_content_dir):
                continue
            if not os.path.exists(conf[key]):
                self._l.warning(f"File not found: {conf[key]} (referenced in '{key}')")

        return (False, errors) if errors else (True, [])

    def _schema_problems(self, config_data):
        """The first thing station_config_schema.json finds wrong with
        ``config_data`` (as a one-item list), or nothing. Without the
        jsonschema package no station can be saved."""
        try:
            import jsonschema
        except ImportError:
            message = (
                "The 'jsonschema' library is required for station configuration validation. "
                "Please install it by running the installer or: pip install jsonschema"
            )
            self._l.error(message)
            return [message]
        schema = self.load_schema()
        if not schema:
            self._l.warning("Could not load station_config_schema.json for validation")
            return []
        try:
            jsonschema.validate(config_data, schema)
        except jsonschema.ValidationError as problem:
            return ["Schema validation error: " + problem.message]
        except Exception as problem:
            self._l.error("Error during schema validation: %s", problem)
            return ["Schema validation error: " + str(problem)]
        return []

    def _check_uniqueness(self, channel_number, network_name, existing_stations, exclude_name=None):
        """``(ok, message)``: no other station may have this channel
        number or this name. ``exclude_name`` is the station being
        updated. A clash of numbers is reported before one of names."""
        others = [s for s in existing_stations
                  if not (exclude_name and s["network_name"] == exclude_name)]
        taken = next((s for s in others if s["channel_number"] == channel_number), None)
        if taken is not None:
            message = (f"Channel number {channel_number} is already used by "
                       f"station '{taken['network_name']}'")
        elif any(s["network_name"] == network_name for s in others):
            message = f"Network name '{network_name}' already exists"
        else:
            return True, None
        self._l.warning(message)
        return False, message

    def preflight_save(self, network_name, config_data, existing_stations, is_update=False):
        """Everything save_station_config checks, without writing:
        (ok, message, file_path, old_file_path). A rename runs this
        BEFORE its database cascade — the cascade used to commit first,
        and a save refused afterwards (a channel number already taken)
        left the rows under the new name and the config under the old:
        a station with no schedule, and a retry refused because the new
        name "already has rows" (review 2026-10-03)."""
        ok, errors = self.validate_station_config(config_data)
        if not ok:
            joined = "; ".join(errors)
            self._l.error("Validation failed for station '%s': %s", network_name, joined)
            return False, f"Validation failed: {joined}", None, None

        conf = config_data["station_conf"]
        ok, clash = self._check_uniqueness(
            conf["channel_number"], conf["network_name"], existing_stations,
            exclude_name=network_name if is_update else None)
        if not ok:
            return False, clash, None, None

        # An update writes back to the file the station already has, even
        # when its name no longer matches the file name; a rename moves it
        # to the new name's file.
        replaced = None
        if not is_update:
            target = self.get_config_file_path(network_name)
        else:
            target = (self.find_config_by_network_name(network_name)
                      or self.get_config_file_path(network_name))
            if conf["network_name"] != network_name:
                replaced, target = target, self.get_config_file_path(conf["network_name"])

        # Two names can squash to one file name ("Kids TV" and "Kids-TV"),
        # and "Main Config" would land on main_config.json (review
        # 2026-10-03): never write over a file that belongs to something
        # else.
        own_names = {conf["network_name"]} | ({network_name} if is_update else set())
        clash = self._path_belongs_to_another(target, own_names)
        if clash:
            self._l.warning(clash)
            return False, clash, None, None
        return True, None, target, replaced

    def _path_belongs_to_another(self, file_path, own_names):
        """Why `file_path` can't be written for this station, or None.
        `own_names`: the name being saved, and on an update the
        station's current name."""
        if not self._is_station_file(file_path):
            return (f"The name gives the file {os.path.basename(file_path)}, "
                    "which Krevon uses for its own settings — pick "
                    "another name")
        if not os.path.exists(file_path):
            return None
        try:
            with open(file_path) as f:
                holder = (json.load(f).get("station_conf") or {}).get(
                    "network_name")
        except (OSError, ValueError, AttributeError):
            holder = None
        if holder is not None and holder in own_names:
            return None
        return (f"That name is too close to "
                f"'{holder or os.path.basename(file_path)}' — both would be "
                f"saved as {os.path.basename(file_path)}. Pick a name that "
                "differs by more than punctuation or capitals")

    def save_station_config(self, network_name, config_data, existing_stations, is_update=False):
        """Check and write one station: ``(ok, message, file_path)``. On
        a rename the old file goes once the new one is written."""
        sc = config_data.get("station_conf") if isinstance(config_data, dict) else None
        if isinstance(sc, dict) and "commercials" in sc:
            # The file says both, agreeing (krevon/commercials_mode.py).
            from krevon import commercials_mode
            commercials_mode.normalize(sc)
        ok, message, path, replaced = self.preflight_save(
            network_name, config_data, existing_stations, is_update)
        if ok:
            ok, message = self.write_station_config(path, config_data)
        if not ok:
            return False, message, None
        if replaced and not _same_file(replaced, path) and os.path.exists(replaced):
            os.remove(replaced)
            self._l.info("Removed old configuration file: %s", replaced)
        return True, "Station configuration saved successfully", path

    def write_station_config(self, file_path, config_data):
        """Write ``config_data`` to ``file_path``: ``(ok, message)``.

        The previous version is kept as ``<file>.bak`` first (no backup,
        no write). The new text goes to a temp file of its own (two saves
        of one station at once must not share one) that is made rw-r--r--
        and renamed over the file, so a reader never sees half a file.
        """
        if os.path.exists(file_path):
            problem = self._keep_backup(file_path, "Created backup: %s", self._l.error)
            if problem is not None:
                return False, "Failed to create backup: " + str(problem)

        handle, scratch = tempfile.mkstemp(
            prefix=os.path.basename(file_path) + ".", suffix=".tmp",
            dir=os.path.dirname(file_path) or ".")
        try:
            with os.fdopen(handle, "w", newline="\n") as out:
                out.write(json.dumps(config_data, indent=2))
            os.chmod(scratch, 0o644)
            os.replace(scratch, file_path)   # rename() refuses an existing file on Windows
        except Exception as problem:
            self._l.error("Failed to write configuration: %s", problem)
            self._discard(scratch)
            return False, "Failed to write configuration: " + str(problem)
        self._l.info("Successfully wrote configuration to %s", file_path)
        return True, "Configuration file written successfully"

    def _keep_backup(self, path, done, complain):
        """Copy ``path`` to ``path.bak``; the exception if that failed
        (reported through ``complain``), else None."""
        backup = f"{path}.bak"
        try:
            shutil.copy2(path, backup)
        except Exception as problem:
            complain("Failed to create backup: %s", problem)
            return problem
        self._l.info(done, backup)
        return None

    def _discard(self, scratch):
        """Remove a temp file a failed write left behind."""
        if not os.path.exists(scratch):
            return
        try:
            os.remove(scratch)
        except OSError as cleanup_error:
            self._l.warning("Failed to clean up temp file %s: %s", scratch, cleanup_error)

    # ---- removing --------------------------------------------------------

    def delete_station_file(self, file_path):
        """Remove one station file, keeping a ``.bak`` copy when it can
        (a failed copy does not stop the removal): ``(ok, message)``."""
        if not os.path.exists(file_path):
            return False, f"Configuration file not found: {file_path}"
        self._keep_backup(file_path, "Created backup before deletion: %s", self._l.warning)
        try:
            os.remove(file_path)
        except Exception as problem:
            self._l.error("Failed to delete configuration: %s", problem)
            return False, "Failed to delete configuration: " + str(problem)
        self._l.info("Deleted configuration file: %s", file_path)
        return True, "Configuration file deleted successfully"

    def remove_station_config(self, network_name, existing_stations):
        """Remove a loaded station's file: ``(ok, message)``. A file
        renamed by hand is found by the name inside it."""
        if not any(s["network_name"] == network_name for s in existing_stations):
            message = f"Station '{network_name}' not found"
            self._l.warning(message)
            return False, message

        path = self.get_config_file_path(network_name)
        if not os.path.exists(path):
            self._l.warning("Expected file not found: %s", path)
            path = self.find_config_by_network_name(network_name)
        if path is None:
            message = f"Configuration file for '{network_name}' not found"
            self._l.error(message)
            return False, message

        ok, message = self.delete_station_file(path)
        if ok:
            return True, f"Station '{network_name}' deleted successfully"
        return False, message
