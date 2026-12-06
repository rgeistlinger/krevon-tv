"""Add-ons: optional channels that live outside this source tree.

An add-on is a Python package in the add-ons folder — ``addons/`` beside
``confs/`` and ``runtime/`` (or the folder ``KREVON_ADDONS_DIR`` names).
The package has one entry point::

    def register(api): ...

and ``api`` (an :class:`AddOnAPI`) is everything it may ask for:

  ``api.add_page(url, file)``     serve one of its files under ``/static/``
  ``api.add_station(conf, owns)`` a station the server makes sure exists,
                                  on a channel number kept for it
  ``api.add_feature(...)``        a switch on the Features page that hides
                                  the add-on's channels when off
  ``api.on_web_channel(...)``     Linux player: run a helper for as long
                                  as one of its web channels is tuned

Loading is safe by construction. With no add-ons folder nothing is
imported and nothing is logged. An add-on that cannot be imported, or
whose ``register`` raises, is skipped with ONE warning that names it —
whatever it had asked for before failing is discarded — and the server
or TV starts without it. See docs/add-ons.md.
"""
from __future__ import annotations

import importlib
import logging
import os
import sys
import threading
import types
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

_log = logging.getLogger("Krevon.addons")

ENV_DIR = "KREVON_ADDONS_DIR"
DEFAULT_DIR = "addons"
# Add-on packages are imported under this name, so one add-on's modules
# can import each other (`from . import receiver`) and none can shadow a
# module of Krevon's own.
_PACKAGE = "krevon_addons"
# Where stations are made. A TV that follows a master never makes any.
_SERVER_ROLES = ("master", "standalone")
_CORE_STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "server", "static")


@dataclass(frozen=True)
class Feature:
    """A switch an add-on puts on the Features page."""
    addon: str
    key: str                    # the key under main_config "features"
    name: str                   # card title
    description: str            # card text
    channel_hint: str = ""      # the small line under the text
    default: bool = False       # value while the config never mentions it
    channels: Tuple[int, ...] = ()   # stations at these numbers hide when off

    def card(self) -> Dict[str, str]:
        return {"key": self.key, "name": self.name, "desc": self.description,
                "channelHint": self.channel_hint}


@dataclass(frozen=True)
class Station:
    """A station an add-on wants to exist."""
    addon: str
    conf: Dict[str, Any]                    # its station_conf when first made
    owns: Callable[[dict], bool]            # is this station the add-on's?

    @property
    def channel(self) -> int:
        return int(self.conf["channel_number"])

    @property
    def name(self) -> str:
        return str(self.conf["network_name"])


@dataclass
class _Registrations:
    """What one add-on (or all of them together) has asked for."""
    pages: Dict[str, Tuple[str, str, bool]] = field(default_factory=dict)
    stations: Dict[int, Station] = field(default_factory=dict)
    features: Dict[str, Feature] = field(default_factory=dict)
    web_channels: List[Tuple[str, Callable[[dict], bool],
                             Callable[[dict, dict], Any]]] = \
        field(default_factory=list)


class AddOnAPI:
    """Handed to an add-on's ``register``. Each call only records what
    the add-on asks for; nothing takes effect unless ``register``
    returns normally."""

    def __init__(self, name: str, path: str, taken: "_Registrations"):
        self.name = name            # the add-on's package name
        self.path = path            # its folder
        self._taken = taken         # what earlier add-ons hold
        self._mine = _Registrations()

    def add_page(self, url: str, file: str, on_tv: bool = False) -> None:
        """Serve ``file`` (a path inside the add-on's folder) at ``url``,
        which must be under ``/static/`` and not one of Krevon's own
        pages. ``on_tv=True`` marks a page a TV shows as a channel: it
        loads without a sign-in, like the built-in channel pages."""
        if not isinstance(url, str) or not url.startswith("/static/") \
                or ".." in url or "?" in url or "#" in url:
            raise ValueError(f"page url must be a path under /static/: {url!r}")
        path = file if os.path.isabs(file) else os.path.join(self.path, file)
        path = os.path.realpath(path)
        root = os.path.realpath(self.path)
        if not path.startswith(root + os.sep):
            raise ValueError(f"page file is outside the add-on's folder: {file!r}")
        if not os.path.isfile(path):
            raise FileNotFoundError(f"page file not found: {path}")
        if os.path.exists(os.path.join(_CORE_STATIC_DIR, url[len("/static/"):])):
            raise ValueError(f"{url} is one of Krevon's own pages")
        if url in self._taken.pages or url in self._mine.pages:
            raise ValueError(f"{url} is already served by an add-on")
        self._mine.pages[url] = (self.name, path, bool(on_tv))

    def add_station(self, station_conf: Dict[str, Any],
                    owns: Callable[[dict], bool]) -> None:
        """Make sure a station exists. ``station_conf`` is the station
        as it is first written (``network_name`` and ``channel_number``
        at least). Each time a server starts, if nothing is on that
        channel the station is created; if the station there is the
        add-on's — ``owns(station)`` is true — it is left exactly as it
        is, whatever its owner renamed it to; if something else is
        there, a warning says so and nothing is changed. The channel
        number is kept for the add-on: nobody can create another
        station on it or move this one off it."""
        if not callable(owns):
            raise TypeError("add_station needs an owns(station) function")
        conf = dict(station_conf)
        name = conf.get("network_name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("station_conf needs a network_name")
        channel = int(conf["channel_number"])
        conf["channel_number"] = channel
        if channel in self._taken.stations or channel in self._mine.stations:
            raise ValueError(f"channel {channel} is already kept by an add-on")
        self._mine.stations[channel] = Station(self.name, conf, owns)

    def add_feature(self, key: str, name: str, description: str, *,
                    channel_hint: str = "", default: bool = False,
                    channels: Tuple[int, ...] = ()) -> None:
        """Put a switch on the Features page, stored as
        ``features.<key>`` in main_config.json. Stations at ``channels``
        are hidden while it is off; their numbers stay kept."""
        from krevon.main_config_schema import CORE_FEATURE_DEFAULTS
        if not isinstance(key, str) or not key.isidentifier():
            raise ValueError(f"feature key must be a plain word: {key!r}")
        if key in CORE_FEATURE_DEFAULTS:
            raise ValueError(f"feature {key!r} is one of Krevon's own")
        if key in self._taken.features or key in self._mine.features:
            raise ValueError(f"feature {key!r} is already registered")
        self._mine.features[key] = Feature(
            addon=self.name, key=key, name=str(name),
            description=str(description), channel_hint=str(channel_hint),
            default=bool(default),
            channels=tuple(int(c) for c in channels))

    def on_web_channel(self, owns: Callable[[dict], bool],
                       session: Callable[[dict, dict], Any]) -> None:
        """Linux player. When a web station for which ``owns(station)``
        is true is tuned, ``session(station, server_conf)`` is called and
        may return an object with any of these methods (or None):

          ``page_params()``  extra query parameters for the page's URL
          ``start()``        the page is on screen
          ``poll()``         called many times a second while tuned —
                             return at once
          ``stop()``         the channel was left (always called once
                             ``start`` has been)
        """
        if not callable(owns) or not callable(session):
            raise TypeError("on_web_channel needs two functions")
        self._mine.web_channels.append((self.name, owns, session))


class WebChannelSession:
    """The tuner's handle on an add-on's helper for one visit to a web
    channel. Every call is guarded: the first failure is logged once
    with the add-on's name and the helper is left alone after that —
    except ``stop``, which is always attempted."""

    def __init__(self, addon: str, session: Any):
        self.addon = addon
        self._session = session
        self._failed = False

    def _call(self, method: str, default: Any = None, always: bool = False) -> Any:
        if self._failed and not always:
            return default
        fn = getattr(self._session, method, None)
        if fn is None:
            return default
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            if not self._failed:
                _log.warning("add-on %r: %s() failed on its channel — its "
                             "helper is off until the next tune: %s",
                             self.addon, method, e)
            self._failed = True
            return default

    def page_params(self) -> Dict[str, str]:
        params = self._call("page_params", {})
        return dict(params) if isinstance(params, dict) else {}

    def start(self) -> None:
        self._call("start")

    def poll(self) -> None:
        self._call("poll")

    def stop(self) -> None:
        self._call("stop", always=True)


def ensure_station(station_conf: Dict[str, Any],
                   owns: Callable[[dict], bool]) -> Dict[str, Any]:
    """Create the station if its channel is free; leave the add-on's own
    station alone; refuse (with a warning) when another station holds
    the channel. Safe to repeat. The same steps the built-in channels'
    bootstraps take."""
    from krevon.station_io import StationIO
    channel = int(station_conf["channel_number"])
    name = station_conf["network_name"]
    sio = StationIO()
    existing = sio.load_and_process_all_stations()
    occupant = None
    for s in existing:
        try:
            if int(s.get("channel_number")) == channel:
                occupant = s
                break
        except (TypeError, ValueError):
            continue

    if occupant is None:
        try:
            ok, msg, _ = sio.save_station_config(
                name, {"station_conf": dict(station_conf)}, existing,
                is_update=False)
        except Exception as e:  # noqa: BLE001
            _log.warning("could not create station %r on channel %d: %s",
                         name, channel, e)
            return {"status": "error", "error": str(e)}
        if not ok:
            return {"status": "error", "error": msg}
        _log.info("Created station %r on channel %d", name, channel)
        try:
            from krevon.station_manager import StationManager
            StationManager()._reload_stations()
        except Exception as e:  # noqa: BLE001
            _log.warning("station reload after creating %r failed: %s",
                         name, e)
        return {"status": "created", "channel": channel}

    if owns(occupant):
        return {"status": "ok", "channel": channel}

    _log.warning(
        "Cannot create %r on channel %d — the number is taken by %r "
        "(type=%s). Move that station and restart.",
        name, channel, occupant.get("network_name"),
        occupant.get("network_type"))
    return {"status": "channel_blocked", "channel": channel,
            "blocked_by": occupant.get("network_name")}


class Registry:
    """Everything the loaded add-ons asked for. Empty when there are
    none — every method then answers "nothing" without doing any work."""

    def __init__(self, registrations: Optional[_Registrations] = None,
                 names: Tuple[str, ...] = ()):
        self._r = registrations or _Registrations()
        self.names = tuple(names)

    def __bool__(self) -> bool:
        return bool(self.names)

    # -- stations ----------------------------------------------------

    def provision_stations(self, conf: Optional[dict]) -> None:
        """Server start: make sure every add-on station exists. Only
        where stations are made (never on a TV that follows a master)."""
        if not self._r.stations or (conf or {}).get("role") not in _SERVER_ROLES:
            return
        for station in self._r.stations.values():
            try:
                ensure_station(station.conf, station.owns)
            except Exception as e:  # noqa: BLE001
                _log.warning("add-on %r: could not set up its station %r "
                             "(the server carries on without it): %s",
                             station.addon, station.name, e)

    def reserved_channels(self) -> Dict[int, str]:
        return {ch: s.name for ch, s in self._r.stations.items()}

    # -- pages -------------------------------------------------------

    def page_file(self, url_path: str) -> Optional[str]:
        hit = self._r.pages.get(url_path)
        return hit[1] if hit else None

    def is_on_tv_page(self, url_path: str) -> bool:
        hit = self._r.pages.get(url_path)
        return bool(hit and hit[2])

    # -- features ----------------------------------------------------

    def feature_defaults(self) -> Dict[str, bool]:
        return {f.key: f.default for f in self._r.features.values()}

    def feature_cards(self) -> List[Dict[str, str]]:
        return [f.card() for f in self._r.features.values()]

    def channels_switched_off(self, features: Optional[dict],
                              file_features: Optional[dict],
                              role: Optional[str]) -> Dict[int, bool]:
        """{channel: is its switch off} for every channel an add-on's
        feature is bound to.

        On a master the switch decides (its default when the config
        never mentions it). A TV that follows a master has no switches
        of its own — the master's do not travel with a sync — so there
        only an explicit ``false`` in the TV's own file hides the
        channel; "never mentioned" must not read as "off"."""
        out: Dict[int, bool] = {}
        for f in self._r.features.values():
            if role == "player":
                off = isinstance(file_features, dict) \
                    and file_features.get(f.key) is False
            else:
                off = (features or {}).get(f.key, f.default) is not True
            for ch in f.channels:
                out[ch] = off
        return out

    # -- the Linux player --------------------------------------------

    def web_channel_session(self, station: dict,
                            conf: Optional[dict]) -> Optional[WebChannelSession]:
        for addon, owns, session in self._r.web_channels:
            try:
                if not owns(station):
                    continue
                made = session(station, conf or {})
            except Exception as e:  # noqa: BLE001
                _log.warning("add-on %r: could not start its helper for "
                             "channel %s (the page still shows): %s",
                             addon, station.get("channel_number"), e)
                return None
            return WebChannelSession(addon, made) if made is not None else None
        return None


# ---------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------

_EMPTY = Registry()
_registry: Optional[Registry] = None
_lock = threading.RLock()
_loading = False


def addons_dir() -> str:
    return os.environ.get(ENV_DIR) or DEFAULT_DIR


def _merge(into: _Registrations, mine: _Registrations) -> None:
    into.pages.update(mine.pages)
    into.stations.update(mine.stations)
    into.features.update(mine.features)
    into.web_channels.extend(mine.web_channels)


def _forget_modules(name: Optional[str] = None) -> None:
    prefix = f"{_PACKAGE}.{name}" if name else _PACKAGE
    for mod in [m for m in sys.modules
                if m == prefix or m.startswith(prefix + ".")]:
        del sys.modules[mod]


def load(folder: Optional[str] = None) -> Registry:
    """Import every add-on in ``folder`` and return what they asked for.
    Never raises; a failing add-on costs one warning and is skipped."""
    folder = folder or addons_dir()
    if not os.path.isdir(folder):
        return _EMPTY
    try:
        entries = sorted(os.listdir(folder))
    except OSError:
        return _EMPTY
    candidates = [e for e in entries
                  if not e.startswith((".", "_"))
                  and os.path.isfile(os.path.join(folder, e, "__init__.py"))]
    if not candidates:
        return _EMPTY

    folder = os.path.realpath(folder)
    # A fresh parent package each load, so a second load (tests) never
    # hands back modules imported from another folder.
    _forget_modules()
    package = types.ModuleType(_PACKAGE)
    package.__path__ = [folder]
    sys.modules[_PACKAGE] = package
    importlib.invalidate_caches()

    everything = _Registrations()
    loaded: List[str] = []
    for name in candidates:
        try:
            if not name.isidentifier():
                raise ValueError("its folder name is not a valid Python "
                                 "package name (letters, digits and _)")
            module = importlib.import_module(f"{_PACKAGE}.{name}")
            register = getattr(module, "register", None)
            if not callable(register):
                raise AttributeError("it has no register(api) function")
            api = AddOnAPI(name, os.path.join(folder, name), everything)
            register(api)
        except (Exception, SystemExit) as e:  # noqa: BLE001
            _forget_modules(name)
            _log.warning("add-on %r was skipped — it failed to load: %s: %s",
                         name, type(e).__name__, e)
            continue
        _merge(everything, api._mine)
        loaded.append(name)
    if not loaded:
        return _EMPTY
    _log.info("add-ons loaded: %s", ", ".join(loaded))
    return Registry(everything, tuple(loaded))


def registry() -> Registry:
    """The add-ons of this process, loaded on first use."""
    global _registry, _loading
    if _registry is None:
        with _lock:
            if _loading:
                # An add-on asked for the registry while registering
                # (through something it imported): nothing is in it yet.
                return _EMPTY
            if _registry is None:
                _loading = True
                try:
                    _registry = load()
                finally:
                    _loading = False
    return _registry
